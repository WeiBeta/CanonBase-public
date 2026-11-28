"""CanonBase 统一命令行入口（init-project / serve / backup / assets / compile / token-gen / stdio-bridge）。"""
# SPDX-License-Identifier: AGPL-3.0-only

from __future__ import annotations

import argparse
import json
import secrets
import sys
from pathlib import Path
from typing import Any

from canonbase.core.backup import create_immutable_backup, verify_backup
from canonbase.core.config import GatewayConfig, hash_token, load_project_config, load_tokens_file
from canonbase.core.service import ProjectRuntime
from canonbase.core.storage.sqlite_repo import SQLiteCanonRepository


def _default_config_for(project: str) -> str:
    return f"configs/projects/{project}.yaml"


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="canonbase", description="大罗洞观（CanonBase）统一运维与网关 CLI")
    sub = p.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init-project", help="按项目 YAML 初始化独立 SQLite 实例及插件 Schema")
    p_init.add_argument("--config", required=True, help="项目配置 YAML 路径")

    p_serve = sub.add_parser("serve", help="启动单常驻 FastMCP Streamable HTTP 网关")
    p_serve.add_argument("--projects-dir", default="configs/projects", help="项目 YAML 目录")
    p_serve.add_argument("--tokens", default="configs/policies/tokens.local.yaml", help="Token 哈希文件")
    p_serve.add_argument("--web-dir", default="dist/web", help="角色隔离静态 Web 托管根目录")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=18765)
    p_serve.add_argument(
        "--audit-log",
        default="data/gateway.audit.jsonl",
        help="脱敏审计日志 JSONL 路径（传空字符串可禁用落盘）",
    )
    p_serve.add_argument(
        "--allow-remote-admin",
        action="store_true",
        help="允许通过远端中继/非回环地址使用写权限角色（默认关闭，仅放行只读角色）",
    )

    p_bk = sub.add_parser("backup", help="创建或演练校验 SQLite Online Backup 不可变快照")
    bk_sub = p_bk.add_subparsers(dest="bk_cmd", required=True)
    p_bk_create = bk_sub.add_parser("create", help="创建不可变快照并生成 manifest.sha256")
    p_bk_create.add_argument("--config", required=True, help="项目配置 YAML 路径")
    p_bk_create.add_argument("--backups-dir", default="backups")
    p_bk_create.add_argument("--trigger", default="manual")

    p_bk_verify = bk_sub.add_parser("verify", help="在隔离临时目录复核快照哈希与完整性")
    p_bk_verify.add_argument("--snapshot", required=True, help="快照目录路径")

    p_ast = sub.add_parser("assets", help="成品资产验签工具")
    ast_sub = p_ast.add_subparsers(dest="ast_cmd", required=True)
    p_ast_ver = ast_sub.add_parser("verify", help="全量验签 cb_assets 磁盘存在性与 SHA-256")
    p_ast_ver.add_argument("--project", required=True, help="目标项目 ID")
    p_ast_ver.add_argument("--config", default=None, help="项目配置 YAML（默认按 project 推导）")
    p_ast_ver.add_argument("--db", default=None, help="覆盖目标 SQLite 路径")

    p_comp = sub.add_parser("compile", help="单向确定性编译角色隔离离线静态 Web 站点")
    p_comp.add_argument("--project", required=True, help="目标项目 ID")
    p_comp.add_argument("--config", default=None, help="项目配置 YAML")
    p_comp.add_argument("--db", default=None, help="覆盖目标 SQLite 路径")
    p_comp.add_argument("--target", default="web", choices=["web"], help="编译产物类型（默认 web）")
    p_comp.add_argument(
        "--roles",
        default=None,
        help="逗号分隔的角色列表（省略时按项目配置中的全部角色分别编译）",
    )
    p_comp.add_argument("--out", default=None, help="输出根目录（默认 dist/web）")
    p_comp.add_argument("--zip", action="store_true", dest="make_zip", help="额外产出 Python UTF-8 安全离线 ZIP")

    p_tok = sub.add_parser("token-gen", help="生成随机 Bearer Token 并打印其 SHA-256 哈希")
    p_tok.add_argument("--prefix", default="cb")

    p_br = sub.add_parser("stdio-bridge", help="以标准 MCP Stdio 接入桌面客户端并透明转发至常驻 HTTP 网关")
    p_br.add_argument("--url", required=True, help="目标 Streamable HTTP 端点，如 http://127.0.0.1:18765/mcp/demo")
    p_br.add_argument("--token-env", default="CANONBASE_TOKEN", help="存放 Bearer Token 的环境变量名")
    p_br.add_argument("--timeout", type=float, default=120.0, help="单次工具调用超时（秒）")
    p_br.add_argument("--auto-start", action="store_true", help="若本机网关未运行，自动以跨进程锁冷启动唯一常驻实例")
    p_br.add_argument("--workdir", default=None, help="自动启动网关时的 CanonBase 仓库根目录")

    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)

    if args.command == "token-gen":
        raw = f"{args.prefix}_{secrets.token_urlsafe(32)}"
        print(json.dumps({"raw_token_save_once": raw, "token_sha256": hash_token(raw)}, indent=2))
        return 0

    if args.command == "init-project":
        cfg = load_project_config(Path(args.config).resolve())
        repo = SQLiteCanonRepository(cfg.db_path)
        rt = ProjectRuntime(cfg, repo)
        try:
            print(
                json.dumps(
                    {
                        "ok": True,
                        "project_id": cfg.project_id,
                        "plugin": cfg.plugin,
                        "db_path": str(Path(cfg.db_path).resolve()),
                    },
                    ensure_ascii=False,
                )
            )
        finally:
            rt.close()
        return 0

    if args.command == "backup":
        if args.bk_cmd == "create":
            cfg = load_project_config(Path(args.config).resolve())
            repo = SQLiteCanonRepository(cfg.db_path)
            try:
                repo.initialize()
                snap = create_immutable_backup(
                    repo,
                    backups_root=Path(args.backups_dir).resolve(),
                    project_id=cfg.project_id,
                    trigger=args.trigger,
                )
                print(json.dumps({"ok": True, "snapshot_dir": str(snap)}, ensure_ascii=False))
            finally:
                repo.close()
            return 0
        if args.bk_cmd == "verify":
            res = verify_backup(Path(args.snapshot).resolve())
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

    if args.command == "assets":
        from canonbase.core.assets import verify_project_assets

        cfg_path = Path(args.config or _default_config_for(args.project)).resolve()
        cfg = load_project_config(cfg_path)
        db_path = Path(args.db).resolve() if args.db else Path(cfg.db_path).resolve()
        repo = SQLiteCanonRepository(db_path)
        rt = ProjectRuntime(cfg, repo)
        try:
            if args.ast_cmd == "verify":
                res = verify_project_assets(rt)
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0 if res["verified"] else 1
        finally:
            rt.close()

    if args.command == "compile":
        from canonbase.compiler.web_builder import compile_static_web_for_role, package_web_zip

        cfg_path = Path(args.config or _default_config_for(args.project)).resolve()
        cfg = load_project_config(cfg_path)
        db_path = Path(args.db).resolve() if args.db else Path(cfg.db_path).resolve()
        repo = SQLiteCanonRepository(db_path)
        rt = ProjectRuntime(cfg, repo)
        try:
            out_root = Path(args.out or "dist/web").resolve()
            role_list = (
                [r.strip() for r in args.roles.split(",") if r.strip()]
                if args.roles
                else sorted(cfg.roles.keys())
            )
            web_results: dict[str, Any] = {}
            for role in role_list:
                site_dir = out_root / f"{cfg.project_id}-{role}"
                r_info = compile_static_web_for_role(rt, role=role, output_dir=site_dir)
                if args.make_zip:
                    zip_file = out_root / f"{cfg.project_id}_offline_web_{role}.zip"
                    r_info["zip"] = package_web_zip(
                        site_dir, zip_file, root_folder_name=f"{cfg.project_id}_{role}"
                    )
                web_results[role] = r_info
            print(
                json.dumps(
                    {"project": cfg.project_id, "target": "web", "roles": web_results},
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        finally:
            rt.close()

    if args.command == "stdio-bridge":
        from canonbase.mcp.stdio_bridge import run_stdio_bridge

        return run_stdio_bridge(
            args.url,
            token_env=args.token_env,
            timeout_sec=args.timeout,
            auto_start=args.auto_start,
            workdir=Path(args.workdir) if args.workdir else None,
        )

    if args.command == "serve":
        if sys.stdout is None or sys.stderr is None:
            log_dir = Path("data").resolve()
            log_dir.mkdir(parents=True, exist_ok=True)
            if sys.stdout is None:
                sys.stdout = (log_dir / "gateway.stdout.log").open("a", encoding="utf-8", buffering=1)
            if sys.stderr is None:
                sys.stderr = (log_dir / "gateway.stderr.log").open("a", encoding="utf-8", buffering=1)

        import uvicorn

        from canonbase.mcp.server import create_gateway_app

        proj_dir = Path(args.projects_dir).resolve()
        projects = {}
        for yp in sorted(proj_dir.glob("*.yaml")):
            cfg = load_project_config(yp)
            projects[cfg.project_id] = cfg
        tokens_path = Path(args.tokens).resolve()
        tokens = load_tokens_file(tokens_path) if tokens_path.exists() else []
        gw_cfg = GatewayConfig(host=args.host, port=args.port, projects=projects, tokens=tokens)
        audit_path = Path(args.audit_log).resolve() if args.audit_log else None
        app = create_gateway_app(
            gw_cfg,
            web_dist_root=Path(args.web_dir).resolve(),
            audit_log_path=audit_path,
            block_remote_admin=not args.allow_remote_admin,
        )
        uvicorn.run(app, host=args.host, port=args.port)
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())

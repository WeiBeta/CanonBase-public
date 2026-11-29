"""CanonBase 统一命令行入口（init-project / serve / backup / assets / compile / token-gen / stdio-bridge / sync / bundle-staff）。"""
# SPDX-License-Identifier: AGPL-3.0-only

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
from pathlib import Path
from typing import Any

from canonbase.core.backup import create_immutable_backup, verify_backup
from canonbase.core.config import (
    GatewayConfig,
    hash_token,
    load_capability_urls_file,
    load_project_config,
    load_tokens_file,
)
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
    p_serve.add_argument("--node-id", default="local-primary", help="当前网关节点标识")
    p_serve.add_argument(
        "--node-mode",
        choices=["primary", "replica_ro"],
        default="primary",
        help="节点运行模式：primary（主写节点）或 replica_ro（云端 24x7 只读副本节点）",
    )
    p_serve.add_argument("--replica-dir", default="data/replicas", help="副本状态、版本库与离线提案存储目录")
    p_serve.add_argument(
        "--sync-token-env",
        default="CANONBASE_SYNC_TOKEN",
        help="内部主从同步密钥环境变量名（存在值时自动启用 /internal/sync/* 接口）",
    )
    p_serve.add_argument("--sync-token-sha256", default=None, help="可选：直接传入同步密钥 SHA-256")
    p_serve.add_argument(
        "--allow-lease-promotion",
        action="store_true",
        help="Phase 2 预埋开关：允许显式升主交接写主权（默认关闭）",
    )
    p_serve.add_argument(
        "--disable-offline-proposals",
        action="store_true",
        help="在 replica_ro 节点上禁用离线提案收件箱（默认启用）",
    )
    p_serve.add_argument(
        "--allowed-origins",
        default="https://gemini.google.com",
        help="逗号分隔的浏览器 Origin 白名单（用于远程 MCP CORS 校验）",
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

    p_tok = sub.add_parser("token-gen", help="生成随机 Bearer Token 或免 OAuth 只读 Capability 密钥及 SHA-256")
    p_tok.add_argument("--prefix", default="cb")
    p_tok.add_argument(
        "--capability",
        action="store_true",
        help="生成 64 位高熵只读 Capability URL 密钥（用于无 OAuth 远程只读客户端）",
    )

    p_br = sub.add_parser("stdio-bridge", help="以标准 MCP Stdio 接入桌面客户端并透明转发至常驻 HTTP 网关")
    p_br.add_argument("--url", required=True, help="目标 Streamable HTTP 端点，如 http://127.0.0.1:18765/mcp/demo")
    p_br.add_argument("--token-env", default="CANONBASE_TOKEN", help="存放 Bearer Token 的环境变量名")
    p_br.add_argument("--timeout", type=float, default=120.0, help="单次工具调用超时（秒）")
    p_br.add_argument("--auto-start", action="store_true", help="若本机网关未运行，自动以跨进程锁冷启动唯一常驻实例")
    p_br.add_argument("--workdir", default=None, help="自动启动网关时的 CanonBase 仓库根目录")

    p_sync = sub.add_parser("sync", help="主从副本版本握手、单向热推、离线提案回收与灾备拉取")
    sync_sub = p_sync.add_subparsers(dest="sync_cmd", required=True)

    p_sy_st = sync_sub.add_parser("status", help="查询远端节点四元组版本状态（可选对比本地头状态）")
    p_sy_st.add_argument("--project", required=True)
    p_sy_st.add_argument("--remote", required=True, help="远端副本基地址，如 http://127.0.0.1:18765")
    p_sy_st.add_argument("--config", default=None)
    p_sy_st.add_argument("--db", default=None)
    p_sy_st.add_argument("--sync-token-env", default="CANONBASE_SYNC_TOKEN")

    p_sy_push = sync_sub.add_parser("push", help="握手校验、回收远端离线提案并单向原子推送热备快照至云端副本")
    p_sy_push.add_argument("--project", required=True)
    p_sy_push.add_argument("--remote", required=True, help="远端副本基地址")
    p_sy_push.add_argument("--config", default=None)
    p_sy_push.add_argument("--db", default=None)
    p_sy_push.add_argument("--web-dir", default="dist/web")
    p_sy_push.add_argument("--replica-dir", default="data/replicas")
    p_sy_push.add_argument("--node-id", default="local-primary")
    p_sy_push.add_argument("--sync-token-env", default="CANONBASE_SYNC_TOKEN")
    p_sy_push.add_argument("--no-assets", action="store_true", help="不同步物理资产文件")
    p_sy_push.add_argument("--no-web", action="store_true", help="不同步静态 Web 视图")
    p_sy_push.add_argument("--force", action="store_true", help="忽略相同哈希短路与版本回退保护强制推送")

    p_sy_pull = sync_sub.add_parser("backup-pull", help="从远端节点拉取 Online Backup 快照并做完整性校验")
    p_sy_pull.add_argument("--project", required=True)
    p_sy_pull.add_argument("--remote", required=True)
    p_sy_pull.add_argument("--out", default="backups/cloud-pull")
    p_sy_pull.add_argument("--sync-token-env", default="CANONBASE_SYNC_TOKEN")

    p_sy_prom = sync_sub.add_parser("promote-cloud", help="Phase 2 预埋：显式移交写主权至云端（要求云端已启用升主开关）")
    p_sy_prom.add_argument("--project", required=True)
    p_sy_prom.add_argument("--remote", required=True)
    p_sy_prom.add_argument("--config", default=None)
    p_sy_prom.add_argument("--db", default=None)
    p_sy_prom.add_argument("--replica-dir", default="data/replicas")
    p_sy_prom.add_argument("--sync-token-env", default="CANONBASE_SYNC_TOKEN")
    p_sy_prom.add_argument("--confirm-cutover", action="store_true", required=True, help="显式确认切主操作")

    p_bun = sub.add_parser("bundle-staff", help="为非技术员工生成免装 Python 的 Windows 桥接开箱即用 ZIP 交付包")
    p_bun.add_argument("--project", required=True, help="目标项目 ID")
    p_bun.add_argument("--role", required=True, help="员工角色名（仅建议只读角色）")
    p_bun.add_argument("--staff-name", required=True, help="员工标识/姓名（用于文件名与说明卡片）")
    p_bun.add_argument("--url", required=True, help="主 MCP Streamable HTTP 端点 URL")
    p_bun.add_argument("--fallback-url", default=None, help="可选：备用 MCP 端点 URL")
    p_bun.add_argument("--token", default=None, help="员工明文 Bearer Token（或通过 --token-env 提供）")
    p_bun.add_argument("--token-env", default=None, help="读取员工明文 Bearer Token 的环境变量名")
    p_bun.add_argument("--capability-url", default=None, help="可选：同步写入说明卡的只读 Capability URL")
    p_bun.add_argument("--bridge-exe", default="dist/bridge/canonbase-bridge.exe", help="预编译 Windows 桥接程序路径")
    p_bun.add_argument("--out", default=None, help="输出 ZIP 路径")
    p_bun.add_argument("--timeout", type=int, default=120)
    p_bun.add_argument("--allow-missing-exe", action="store_true", help="允许缺少 exe 时仅打包配置与说明")

    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)

    if args.command == "token-gen":
        if args.capability:
            raw_secret = secrets.token_hex(32)
            print(
                json.dumps(
                    {
                        "raw_capability_secret_save_once": raw_secret,
                        "secret_sha256": hash_token(raw_secret),
                        "example_path": f"/mcp/<project_id>/cap/{raw_secret}",
                        "note": "Capability URL 仅允许绑定 writable_zones 为空的只读角色；严禁在反代日志中记录明文路径。",
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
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

    if args.command == "sync":
        import httpx

        from canonbase.core.sync import (
            compute_db_head_state,
            load_primary_sync_state,
            sync_pull_cloud_backup,
            sync_push_project,
        )

        sync_token = os.environ.get(args.sync_token_env, "").strip()
        if not sync_token:
            print(
                json.dumps(
                    {"ok": False, "error": f"缺少同步密钥环境变量: {args.sync_token_env}"},
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
            return 2

        if args.sync_cmd == "status":
            with httpx.Client(timeout=30.0, trust_env=False) as client:
                r = client.get(
                    f"{args.remote.rstrip('/')}/internal/sync/{args.project}/status",
                    headers={"X-CanonBase-Sync-Token": sync_token},
                )
                r.raise_for_status()
                out: dict[str, Any] = {"remote": r.json()}
            if args.config or args.db:
                cfg_path = Path(args.config or _default_config_for(args.project)).resolve()
                cfg = load_project_config(cfg_path)
                db_path = Path(args.db).resolve() if args.db else Path(cfg.db_path).resolve()
                repo = SQLiteCanonRepository(db_path, read_only=True)
                try:
                    rev_id, head_sha = compute_db_head_state(repo)
                finally:
                    repo.close()
                out["local"] = {"project_id": args.project, "rev_id": rev_id, "head_sha256": head_sha}
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0

        if args.sync_cmd == "push":
            cfg_path = Path(args.config or _default_config_for(args.project)).resolve()
            cfg = load_project_config(cfg_path)
            db_path = Path(args.db).resolve() if args.db else Path(cfg.db_path).resolve()
            repo = SQLiteCanonRepository(db_path, read_only=False)
            rt = ProjectRuntime(cfg, repo)
            try:
                state_file = Path(args.replica_dir).resolve() / args.project / "primary_sync_state.json"
                res = sync_push_project(
                    rt,
                    remote_base_url=args.remote,
                    sync_token=sync_token,
                    state_file=state_file,
                    web_dist_root=None if args.no_web else Path(args.web_dir).resolve(),
                    include_non_admin_assets=not args.no_assets,
                    node_id=args.node_id,
                    force=args.force,
                )
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0
            finally:
                rt.close()

        if args.sync_cmd == "backup-pull":
            res = sync_pull_cloud_backup(
                project_id=args.project,
                remote_base_url=args.remote,
                sync_token=sync_token,
                backups_dir=Path(args.out).resolve(),
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.sync_cmd == "promote-cloud":
            cfg_path = Path(args.config or _default_config_for(args.project)).resolve()
            cfg = load_project_config(cfg_path)
            db_path = Path(args.db).resolve() if args.db else Path(cfg.db_path).resolve()
            repo = SQLiteCanonRepository(db_path, read_only=True)
            try:
                state_file = Path(args.replica_dir).resolve() / args.project / "primary_sync_state.json"
                local_st = load_primary_sync_state(
                    state_file,
                    project_id=args.project,
                    node_id="local-primary",
                )
                _, head_sha = compute_db_head_state(repo)
            finally:
                repo.close()
            with httpx.Client(timeout=60.0, trust_env=False) as client:
                r = client.post(
                    f"{args.remote.rstrip('/')}/internal/sync/{args.project}/lease/promote",
                    headers={"X-CanonBase-Sync-Token": sync_token},
                    json={
                        "expected_old_epoch": local_st.write_epoch,
                        "new_epoch": local_st.write_epoch + 1,
                        "expected_head_sha256": head_sha,
                    },
                )
                r.raise_for_status()
                print(json.dumps(r.json(), ensure_ascii=False, indent=2))
                return 0

    if args.command == "bundle-staff":
        from canonbase.mcp.bundle import build_staff_bundle

        raw_tok = args.token
        if not raw_tok and args.token_env:
            raw_tok = os.environ.get(args.token_env, "").strip()
        if not raw_tok:
            print(
                json.dumps({"ok": False, "error": "必须通过 --token 或 --token-env 提供员工 Bearer Token"}, ensure_ascii=False),
                file=sys.stderr,
            )
            return 2
        out_zip = (
            Path(args.out).resolve()
            if args.out
            else Path(f"dist/staff-bundles/{args.project}-mcp-{args.staff_name}.zip").resolve()
        )
        res = build_staff_bundle(
            project_id=args.project,
            role=args.role,
            staff_name=args.staff_name,
            url=args.url,
            token=raw_tok,
            output_zip=out_zip,
            bridge_exe=Path(args.bridge_exe).resolve() if args.bridge_exe else None,
            fallback_url=args.fallback_url,
            capability_url=args.capability_url,
            timeout_sec=args.timeout,
            allow_missing_exe=args.allow_missing_exe,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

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
        cap_urls = load_capability_urls_file(tokens_path) if tokens_path.exists() else []
        sync_sha = args.sync_token_sha256
        if not sync_sha:
            raw_sync = os.environ.get(args.sync_token_env, "").strip()
            if raw_sync:
                sync_sha = hash_token(raw_sync)
        origins = [o.strip() for o in args.allowed_origins.split(",") if o.strip()]
        gw_cfg = GatewayConfig(
            host=args.host,
            port=args.port,
            node_id=args.node_id,
            node_mode=args.node_mode,
            projects=projects,
            tokens=tokens,
            capability_urls=cap_urls,
            sync_token_sha256=sync_sha,
            allow_lease_promotion=args.allow_lease_promotion,
            enable_offline_proposals=not args.disable_offline_proposals,
            allowed_origins=origins,
        )
        audit_path = Path(args.audit_log).resolve() if args.audit_log else None
        app = create_gateway_app(
            gw_cfg,
            web_dist_root=Path(args.web_dir).resolve(),
            replica_root=Path(args.replica_dir).resolve(),
            audit_log_path=audit_path,
            block_remote_admin=not args.allow_remote_admin,
        )
        uvicorn.run(app, host=args.host, port=args.port)
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())

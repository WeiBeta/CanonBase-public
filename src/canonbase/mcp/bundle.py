"""面向非技术员工的开箱即用 Windows 桥接交付包（UTF-8 安全 ZIP）生成器。"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from typing import Any

from canonbase.core.backup import sha256_file


def _render_staff_readme(
    *,
    project_id: str,
    role: str,
    staff_name: str,
    url: str,
    fallback_url: str | None,
    capability_url: str | None,
) -> str:
    lines = [
        f"# CanonBase 员工一键接入包（项目：{project_id}｜角色：{role}｜成员：{staff_name}）",
        "",
        "> **保密提示**：本目录内的 `canonbase-bridge.json`（及下方可选链接）含个人专属凭据，严禁转发、截图上传或提交到任何网盘/代码仓。",
        "",
        "## 一、30 秒完成部署（免装 Python / Node）",
        "",
        "1. 将本压缩包完整解压至固定英文路径（例如 `C:/CanonBaseClient/`），确保 `canonbase-bridge.exe` 与 `canonbase-bridge.json` 位于同一文件夹；",
        "2. 如公司走 WireGuard 专线，请先开启 WireGuard 隧道；",
        "3. 双击运行 **`一键自检.bat`**，看到 `[OK] Connected` 与可见工具列表，即表示网络、鉴权与 MCP 握手全部通畅。",
        "",
        "## 二、各 AI 客户端零门槛配置模板",
        "",
        "将下方路径替换为你的实际解压路径（JSON 中路径反斜杠需双写或改用 `/`）：",
        "",
        "### 1. WorkBuddy / Antigravity / Claude Desktop / Cursor（`mcpServers` JSON）",
        "",
        "```json",
        json.dumps(
            {
                "mcpServers": {
                    f"canonbase_{project_id}": {
                        "command": r"C:\CanonBaseClient\canonbase-bridge.exe",
                        "args": [],
                    }
                }
            },
            ensure_ascii=False,
            indent=2,
        ),
        "```",
        "",
        "### 2. Codex CLI（`~/.codex/config.toml`）",
        "",
        "```toml",
        f"[mcp_servers.canonbase_{project_id}]",
        r"command = 'C:\CanonBaseClient\canonbase-bridge.exe'",
        "args = []",
        "```",
        "",
        "### 3. 连接信息摘要",
        "",
        f"- 主端点：`{url}`",
    ]
    if fallback_url:
        lines.append(f"- 备用端点：`{fallback_url}`")
    if capability_url:
        lines.extend(
            [
                "",
                "### 4. Gemini App（PC 桌面版 / 网页版，纯只读免 OAuth 接入）",
                "",
                "1. 前提确认：个人 Google 账号（非 Workspace 企业号）、美国出口网络、界面语言设为 **English**、开启 Gemini Apps Activity；",
                "2. 打开 Gemini → `Settings` → `Connected Apps` → `Add custom app`；",
                f"3. 名称填 `CanonBase-{project_id}`，**MCP Server URL** 填入下方专属只读链接，**Advanced 保持留空**，点击 Save：",
                "",
                f"   `{capability_url}`",
                "",
                "> 该链接仅拥有纯只读查询权限，无法修改知识库；若怀疑泄露请立即联系管理员轮换吊销。",
            ]
        )
    lines.extend(
        [
            "",
            "## 三、常见排障",
            "",
            "- **自检报连接超时**：确认已连接 WireGuard；若开启了系统代理/Clash，本桥接程序已自动强制直连不走代理，无需额外配置绕过。",
            "- **自检报 401/403**：凭据已停用或角色变更，请联系管理员重新签发交付包。",
            "- **需要提交修订建议**：向你的 AI 助手说明「请调用 `submit_handoff` 提交变更提案」，提案会自动排队等待管理员审核落库。",
            "",
        ]
    )
    return "\n".join(lines)


def _render_self_test_bat() -> str:
    return (
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        "echo ================================================\r\n"
        "echo   CanonBase MCP Bridge Self-Test\r\n"
        "echo ================================================\r\n"
        "\"%~dp0canonbase-bridge.exe\" --self-test\r\n"
        "echo.\r\n"
        "pause\r\n"
    )


def build_staff_bundle(
    *,
    project_id: str,
    role: str,
    staff_name: str,
    url: str,
    token: str,
    output_zip: Path,
    bridge_exe: Path | None = None,
    fallback_url: str | None = None,
    capability_url: str | None = None,
    timeout_sec: int = 120,
    allow_missing_exe: bool = False,
) -> dict[str, Any]:
    """生成含零依赖桥接程序、预填凭据配置、自检脚本与接入卡片的 UTF-8 安全 ZIP 包。"""
    exe_path = bridge_exe.resolve() if bridge_exe is not None else None
    has_exe = bool(exe_path and exe_path.is_file())
    if not has_exe and not allow_missing_exe:
        raise FileNotFoundError(
            f"未找到编译好的 Windows 桥接程序: {exe_path}（请先运行 tools/windows-bridge/build-bridge.ps1）"
        )

    out_path = output_zip.resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    safe_staff = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in staff_name.strip()) or "staff"
    root_folder = f"{project_id}-mcp-{safe_staff}"

    bridge_cfg = {
        "url": url.rstrip("/"),
        "fallback_url": fallback_url.rstrip("/") if fallback_url else "",
        "token": token,
        "timeout_sec": int(timeout_sec),
        "debug_log": "",
    }
    readme_text = _render_staff_readme(
        project_id=project_id,
        role=role,
        staff_name=staff_name,
        url=url,
        fallback_url=fallback_url,
        capability_url=capability_url,
    )
    bat_text = _render_self_test_bat()

    written_files: list[str] = []
    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        if has_exe and exe_path is not None:
            arc_exe = f"{root_folder}/canonbase-bridge.exe"
            zf.write(exe_path, arc_exe)
            written_files.append(arc_exe)

        arc_cfg = f"{root_folder}/canonbase-bridge.json"
        zf.writestr(arc_cfg, json.dumps(bridge_cfg, ensure_ascii=False, indent=2) + "\n")
        written_files.append(arc_cfg)

        arc_bat = f"{root_folder}/一键自检.bat"
        zf.writestr(arc_bat, bat_text.encode("utf-8"))
        written_files.append(arc_bat)

        arc_readme = f"{root_folder}/接入说明-README.md"
        zf.writestr(arc_readme, readme_text.encode("utf-8"))
        written_files.append(arc_readme)

    return {
        "ok": True,
        "zip_path": str(out_path),
        "sha256": sha256_file(out_path),
        "size_bytes": out_path.stat().st_size,
        "included_exe": has_exe,
        "files": written_files,
    }

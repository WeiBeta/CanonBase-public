"""Stdio ↔ Streamable HTTP（Bearer 鉴权）轻量 MCP 桥接器（支持跨进程双检锁自动拉起单常驻网关）。

用途：
- 对外向 Antigravity / Codex 暴露标准 MCP Stdio 接口；
- 对内将所有 JSON-RPC 流量带 `Authorization: Bearer` 透明转发至单常驻 CanonBase HTTP 网关
  （`http://127.0.0.1:18765/mcp/{project_id}`），完整保留单进程写锁、Bearer 哈希鉴权与 RBAC 隔离；
- 启用 `--auto-start` 后，当本地网关尚未启动（如客户端重启后）时，多个并发 bridge 会通过跨进程文件锁
  协同冷启动**唯一一个**常驻网关进程，等待 `/health` 就绪后再无感转发请求，彻底消除 `WinError 10061`。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx


def _parse_mcp_http_response(resp: httpx.Response) -> list[dict[str, Any]]:
    """解析 Streamable HTTP 返回的 application/json 或 text/event-stream 响应体。"""
    if resp.status_code == 202 or not resp.content:
        return []
    ctype = (resp.headers.get("content-type") or "").lower()
    if "text/event-stream" in ctype:
        messages: list[dict[str, Any]] = []
        for raw_line in resp.text.splitlines():
            line = raw_line.strip()
            if not line.startswith("data:"):
                continue
            data_str = line[5:].strip()
            if not data_str or data_str == "[DONE]":
                continue
            try:
                parsed = json.loads(data_str)
                if isinstance(parsed, dict):
                    messages.append(parsed)
            except json.JSONDecodeError:
                continue
        return messages
    parsed = resp.json()
    if isinstance(parsed, list):
        return [x for x in parsed if isinstance(x, dict)]
    if isinstance(parsed, dict):
        return [parsed]
    return []


def _base_url_and_host_port(url: str) -> tuple[str, str, int]:
    parsed = urlparse(url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return f"{parsed.scheme}://{host}:{port}", host, port


def _check_gateway_healthy(base_url: str, timeout: float = 1.5) -> bool:
    try:
        with httpx.Client(timeout=timeout, trust_env=False) as client:
            r = client.get(f"{base_url}/health")
        return r.status_code == 200 and r.json().get("service") == "canonbase"
    except Exception:
        return False


@contextmanager
def _interprocess_lock(lock_path: Path):
    """跨进程排他文件锁（Windows 使用 msvcrt，POSIX 使用 fcntl），防止多项目 bridge 重复拉起网关。"""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        import msvcrt

        fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o666)
        locked = False
        try:
            deadline = time.monotonic() + 25.0
            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"等待网关启动锁超时: {lock_path}") from None
                    time.sleep(0.1)
            yield
        finally:
            if locked:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            os.close(fd)
    else:
        import fcntl

        fh = lock_path.open("a+b")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            fh.close()


def ensure_local_gateway_running(
    url: str,
    *,
    workdir: Path,
    tokens_path: str = "configs/policies/tokens.local.yaml",
    projects_dir: str = "configs/projects",
    web_dir: str = "dist/web",
    wait_timeout_sec: float = 18.0,
) -> bool:
    """检查本地 CanonBase 网关是否健康；若未启动则以跨进程双检锁拉起唯一常驻实例。"""
    base_url, host, port = _base_url_and_host_port(url)
    if host not in ("127.0.0.1", "localhost"):
        return _check_gateway_healthy(base_url)

    if _check_gateway_healthy(base_url):
        return True

    lock_file = workdir / "data" / "gateway.autostart.lock"
    with _interprocess_lock(lock_file):
        # 双检锁：拿锁后再次探测，避免并发 bridge 重复拉起
        if _check_gateway_healthy(base_url):
            return True

        log_dir = workdir / "data"
        log_dir.mkdir(parents=True, exist_ok=True)
        out_fh = (log_dir / "gateway.stdout.log").open("ab")
        err_fh = (log_dir / "gateway.stderr.log").open("ab")

        # Windows 下改用 pythonw.exe（WINDOWS_GUI 子系统）+ CREATE_NO_WINDOW + SW_HIDE，
        # 彻底杜绝 venv 重定向器拉起 python.exe 时在桌面弹出空白 cmd/conhost 黑框。
        py_exec = Path(sys.executable)
        if os.name == "nt":
            pyw = py_exec.with_name("pythonw.exe")
            if pyw.is_file():
                py_exec = pyw

        cmd = [
            str(py_exec),
            "-m",
            "canonbase.cli",
            "serve",
            "--host",
            host,
            "--port",
            str(port),
            "--projects-dir",
            projects_dir,
            "--tokens",
            tokens_path,
            "--web-dir",
            web_dir,
        ]
        creationflags = 0
        startupinfo = None
        if os.name == "nt":
            # 注意：Win32 禁止同时传 DETACHED_PROCESS 与 CREATE_NO_WINDOW，后者单独使用才是真无窗
            creationflags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startupinfo.wShowWindow = subprocess.SW_HIDE
        try:
            subprocess.Popen(
                cmd,
                cwd=str(workdir),
                stdin=subprocess.DEVNULL,
                stdout=out_fh,
                stderr=err_fh,
                creationflags=creationflags,
                startupinfo=startupinfo,
                close_fds=(os.name != "nt"),
            )
        finally:
            out_fh.close()
            err_fh.close()

        deadline = time.monotonic() + wait_timeout_sec
        while time.monotonic() < deadline:
            if _check_gateway_healthy(base_url, timeout=0.6):
                return True
            time.sleep(0.25)
        return False


def forward_jsonrpc_message(
    client: httpx.Client,
    url: str,
    token: str,
    message: dict[str, Any],
    *,
    auto_start_workdir: Path | None = None,
) -> list[dict[str, Any]]:
    """将单条 JSON-RPC 消息转发至 CanonBase Streamable HTTP 端点并返回响应列表。"""
    has_id = "id" in message and message["id"] is not None
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }

    last_err: Exception | None = None
    for attempt in range(2):
        try:
            resp = client.post(url, headers=headers, json=message)
            break
        except httpx.HTTPError as exc:
            last_err = exc
            if attempt == 0 and auto_start_workdir is not None:
                if ensure_local_gateway_running(url, workdir=auto_start_workdir):
                    continue
            if not has_id:
                return []
            return [
                {
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "error": {
                        "code": -32000,
                        "message": f"无法连接 CanonBase 网关 ({url}): {last_err}",
                    },
                }
            ]
    else:
        return []

    if resp.status_code >= 400:
        if not has_id:
            return []
        detail = resp.text[:300]
        return [
            {
                "jsonrpc": "2.0",
                "id": message["id"],
                "error": {
                    "code": -32001 if resp.status_code in (401, 403) else -32002,
                    "message": f"CanonBase 网关拒绝请求 (HTTP {resp.status_code}): {detail}",
                },
            }
        ]

    return _parse_mcp_http_response(resp)


def run_stdio_bridge(
    url: str,
    *,
    token: str | None = None,
    token_env: str = "CANONBASE_TOKEN",
    timeout_sec: float = 120.0,
    auto_start: bool = False,
    workdir: Path | None = None,
) -> int:
    """运行 Stdio JSON-RPC 主循环（纯 UTF-8 字节流读写，支持按需自动拉起本机单常驻网关）。"""
    resolved_token = token or os.environ.get(token_env, "").strip()
    if not resolved_token:
        sys.stderr.write(f"[canonbase stdio-bridge] 缺少 Bearer Token（环境变量 {token_env} 为空）\n")
        return 2

    resolved_workdir = workdir.resolve() if workdir is not None else Path.cwd().resolve()
    auto_dir = resolved_workdir if auto_start else None

    if auto_dir is not None:
        ensure_local_gateway_running(url, workdir=auto_dir)

    in_buf = sys.stdin.buffer
    out_buf = sys.stdout.buffer

    _, host, _ = _base_url_and_host_port(url)
    use_env_proxy = host not in ("127.0.0.1", "localhost")

    with httpx.Client(timeout=timeout_sec, follow_redirects=True, trust_env=use_env_proxy) as client:
        for raw_bytes in in_buf:
            line = raw_bytes.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                sys.stderr.write(f"[canonbase stdio-bridge] 忽略非法 JSON 输入: {exc}\n")
                continue
            if not isinstance(msg, dict):
                continue

            responses = forward_jsonrpc_message(
                client, url, resolved_token, msg, auto_start_workdir=auto_dir
            )
            for r_obj in responses:
                payload = (json.dumps(r_obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
                out_buf.write(payload)
                out_buf.flush()
    return 0

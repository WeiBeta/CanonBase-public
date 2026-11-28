"""CanonBase 单常驻 FastMCP（Streamable HTTP）多项目网关。

核心纵深防线：
1. 路径路由隔离：每项目独立挂载 `/mcp/{project_id}`；
2. HTTP 层前置拦截：Token 校验 + `project_id` 防串库硬绑定（401 / 403 / 429）；
3. FastMCP Middleware 动态过滤 `tools/list` 与拦截 `tools/call`，确保只读角色协议层零写工具暴露；
4. 附带 `/health` 健康检查与 `/assets/{project_id}/{asset_id}/download` 角色受控只读资产下载。
"""

from __future__ import annotations

import functools
import inspect
import json
import logging
import time
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_headers
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import Tool
from mcp.types import TextContent
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.types import ASGIApp, Receive, Scope, Send

from canonbase.core.config import GatewayConfig
from canonbase.core.models import (
    ActorContext,
    CanonBaseError,
    DecisionRecord,
    EdgeRecord,
    ParamRecord,
    PatchRequest,
)
from canonbase.core.redaction import role_has_access
from canonbase.core.service import ProjectRuntime
from canonbase.core.storage.sqlite_repo import SQLiteCanonRepository
from canonbase.mcp.auth import TokenAuthenticator

_CURRENT_ACTOR: ContextVar[ActorContext | None] = ContextVar("canonbase_current_actor", default=None)


def _require_actor() -> ActorContext:
    actor = _CURRENT_ACTOR.get()
    if actor is None:
        raise ToolError("[UNAUTHORIZED] 缺少已鉴权的调用上下文")
    return actor


def _wrap_tool_error(exc: CanonBaseError) -> ToolError:
    return ToolError(f"[{exc.code}] {exc.message}")


def _guard_canon_errors(fn: Callable[..., Any]) -> Callable[..., Any]:
    """将业务预期异常 CanonBaseError 干净转换为 FastMCP ToolError，避免服务端打印冗余异常栈。"""
    if inspect.iscoroutinefunction(fn):

        @functools.wraps(fn)
        async def _async_wrapped(*args: Any, **kwargs: Any) -> Any:
            try:
                return await fn(*args, **kwargs)
            except CanonBaseError as exc:
                raise _wrap_tool_error(exc) from exc

        return _async_wrapped

    @functools.wraps(fn)
    def _sync_wrapped(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except CanonBaseError as exc:
            raise _wrap_tool_error(exc) from exc

    return _sync_wrapped


_AUDIT_LOGGER = logging.getLogger("canonbase.audit")


def _write_sanitized_audit(
    audit_log_path: Path | None,
    *,
    project_id: str,
    actor_id: str,
    role: str,
    tool: str,
    outcome: str,
    elapsed_ms: int,
    error_code: str | None = None,
) -> None:
    """记录脱敏工具审计日志（严禁写入明文 Token 或业务正文）。"""
    record: dict[str, Any] = {
        "ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "project_id": project_id,
        "actor_id": actor_id,
        "role": role,
        "tool": tool,
        "outcome": outcome,
        "elapsed_ms": elapsed_ms,
    }
    if error_code:
        record["error_code"] = error_code
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
    _AUDIT_LOGGER.info(line)
    if audit_log_path is not None:
        try:
            audit_log_path.parent.mkdir(parents=True, exist_ok=True)
            with audit_log_path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass


class RBACToolMiddleware(Middleware):
    """FastMCP 协议层中间件：动态按角色裁剪工具列表、校验工具调用权限并记录脱敏审计日志。"""

    def __init__(
        self,
        project_id: str,
        authenticator: TokenAuthenticator,
        *,
        audit_log_path: Path | None = None,
    ) -> None:
        self.project_id = project_id
        self.authenticator = authenticator
        self.audit_log_path = audit_log_path

    def _resolve_actor(self) -> ActorContext:
        headers = get_http_headers(include={"authorization"})
        auth_val = headers.get("authorization")
        # HTTPBearerGateASGI 已对该请求计入令牌桶，此处仅解析角色上下文避免重复扣减
        return self.authenticator.authenticate(
            auth_val, project_id=self.project_id, consume_rate_limit=False
        )

    async def on_list_tools(
        self, context: MiddlewareContext[Any], call_next: CallNext[Any, Sequence[Tool]]
    ) -> Sequence[Tool]:
        try:
            actor = self._resolve_actor()
        except CanonBaseError as exc:
            raise _wrap_tool_error(exc) from exc
        tools = await call_next(context)
        if "*" in actor.allowed_tools:
            return list(tools)
        return [t for t in tools if t.name in actor.allowed_tools]

    async def on_call_tool(
        self, context: MiddlewareContext[Any], call_next: CallNext[Any, Any]
    ) -> Any:
        t0 = time.monotonic()
        tool_name = context.message.name
        actor: ActorContext | None = None
        try:
            actor = self._resolve_actor()
            self.authenticator.assert_tool_allowed(actor, tool_name)
        except CanonBaseError as exc:
            _write_sanitized_audit(
                self.audit_log_path,
                project_id=self.project_id,
                actor_id=actor.actor_id if actor else "anonymous",
                role=actor.role if actor else "unknown",
                tool=tool_name,
                outcome="denied",
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                error_code=exc.code,
            )
            raise _wrap_tool_error(exc) from exc

        token = _CURRENT_ACTOR.set(actor)
        try:
            res = await call_next(context)
            # CB-07：空列表工具结果在 FastMCP 中默认产出 0 个 content block，补显式 "[]" 文本块防客户端空白误判
            if hasattr(res, "content") and isinstance(res.content, list) and len(res.content) == 0:
                res.content = [TextContent(type="text", text="[]")]
            _write_sanitized_audit(
                self.audit_log_path,
                project_id=self.project_id,
                actor_id=actor.actor_id,
                role=actor.role,
                tool=tool_name,
                outcome="ok",
                elapsed_ms=int((time.monotonic() - t0) * 1000),
            )
            return res
        except CanonBaseError as exc:
            _write_sanitized_audit(
                self.audit_log_path,
                project_id=self.project_id,
                actor_id=actor.actor_id,
                role=actor.role,
                tool=tool_name,
                outcome="error",
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                error_code=exc.code,
            )
            raise _wrap_tool_error(exc) from exc
        finally:
            _CURRENT_ACTOR.reset(token)


def _is_remote_relay_request(headers: dict[str, str], client_host: str | None) -> bool:
    """判断请求是否经由远端中继隧道进入（VPS 反代注入头或非回环来源）。"""
    ingress = headers.get("x-canonbase-ingress", "").strip().lower()
    if ingress == "remote-relay":
        return True
    if client_host and client_host not in ("127.0.0.1", "::1", "localhost", "testclient"):
        return True
    return False


def _enforce_remote_read_only(
    actor: ActorContext,
    *,
    headers: dict[str, str],
    client_host: str | None,
    block_remote_admin: bool,
) -> None:
    """当启用远端只读隔离时，禁止任何具备写权限的角色通过中继隧道访问。"""
    if not block_remote_admin:
        return
    if _is_remote_relay_request(headers, client_host) and actor.writable_zones:
        raise CanonBaseError(
            "REMOTE_WRITE_FORBIDDEN",
            f"角色 '{actor.role}' 拥有写权限，禁止通过远端中继接入（仅限本机 127.0.0.1 使用）",
            status_code=403,
        )


class HTTPBearerGateASGI:
    """挂载在每个 `/mcp/{project_id}` 前的纯 ASGI 门禁，返回精确 401/403/429 HTTP 状态码。"""

    def __init__(
        self,
        app: ASGIApp,
        *,
        project_id: str,
        authenticator: TokenAuthenticator,
        block_remote_admin: bool = True,
    ) -> None:
        self.app = app
        self.project_id = project_id
        self.authenticator = authenticator
        self.block_remote_admin = block_remote_admin

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = {k.decode("latin1").lower(): v.decode("latin1") for k, v in scope.get("headers", [])}
            client = scope.get("client")
            client_host = str(client[0]) if client else None
            try:
                actor = self.authenticator.authenticate(headers.get("authorization"), project_id=self.project_id)
                _enforce_remote_read_only(
                    actor,
                    headers=headers,
                    client_host=client_host,
                    block_remote_admin=self.block_remote_admin,
                )
            except CanonBaseError as exc:
                resp = JSONResponse(exc.to_dict(), status_code=exc.status_code)
                await resp(scope, receive, send)
                return
        await self.app(scope, receive, send)


class MCPPathSlashNormalizeASGI:
    """消除 Starlette Mount 对无尾斜杠 `/mcp/{pid}` 发出 307 重定向导致的客户端 POST/鉴权头丢失问题。"""

    def __init__(self, app: ASGIApp, *, project_ids: set[str]) -> None:
        self.app = app
        self._exact_paths = {f"/mcp/{pid}" for pid in project_ids}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope.get("path") in self._exact_paths:
            scope = dict(scope)
            scope["path"] = scope["path"] + "/"
            raw_path = scope.get("raw_path")
            if isinstance(raw_path, bytes) and not raw_path.endswith(b"/"):
                scope["raw_path"] = raw_path + b"/"
        await self.app(scope, receive, send)


def build_project_mcp(
    runtime: ProjectRuntime,
    authenticator: TokenAuthenticator,
    *,
    audit_log_path: Path | None = None,
) -> FastMCP:
    """为单个知识库项目构建独立 FastMCP 实例并注册全套内核工具。"""
    mcp = FastMCP(
        name=f"canonbase-{runtime.config.project_id}",
        instructions=f"大罗洞观（CanonBase）项目网关：{runtime.config.display_name}",
        middleware=[
            RBACToolMiddleware(
                runtime.config.project_id,
                authenticator,
                audit_log_path=audit_log_path,
            )
        ],
    )

    def register_tool(name: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def _decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            return mcp.tool(name=name)(_guard_canon_errors(fn))

        return _decorator

    @register_tool("get_index_brief")
    def get_index_brief(max_chars: int | None = None) -> dict[str, Any]:
        """获取按角色脱敏裁剪且受字符硬预算约束的全局热启动导读目录。"""
        actor = _require_actor()
        return runtime.get_index_brief(actor, max_chars=max_chars)

    @register_tool("search_knowledge")
    def search_knowledge(
        query: str,
        scope: str = "all",
        limit: int = 10,
        include_superseded: bool = False,
    ) -> list[dict[str, Any]]:
        """中文分词（jieba + FTS5）与编号精确检索；自动过滤密级并阻断旧口径串台。"""
        actor = _require_actor()
        hits = runtime.search_knowledge(
            actor, query=query, scope=scope, limit=limit, include_superseded=include_superseded
        )
        return [h.model_dump() for h in hits]

    @register_tool("get_section")
    def get_section(section_id: str) -> dict[str, Any]:
        """读取单个章节正文（自动剥离无权行内密级块；无权章节返回防脑补 STUB 占位）。"""
        actor = _require_actor()
        return runtime.get_section(actor, section_id)

    @register_tool("assemble_document")
    def assemble_document(doc_id: str, include_stubs: bool = True) -> dict[str, Any]:
        """按角色整篇拼装文档正文，保持长文上下文连贯并执行防爆窗字符保护。"""
        actor = _require_actor()
        return runtime.assemble_document(actor, doc_id, include_stubs=include_stubs)

    @register_tool("query_params")
    def query_params(
        category: str | None = None,
        key_prefix: str | None = None,
        keyword: str | None = None,
        include_superseded: bool = False,
        include_unbound: bool = True,
    ) -> list[dict[str, Any]]:
        """精确查询结构化业务参数（强制携带作用域 scope 与安全备询口径）。"""
        actor = _require_actor()
        rows = runtime.query_params(
            actor,
            category=category,
            key_prefix=key_prefix,
            keyword=keyword,
            include_superseded=include_superseded,
            include_unbound=include_unbound,
        )
        return [p.model_dump() for p in rows]

    @register_tool("get_decisions")
    def get_decisions(
        target_ref: str | None = None,
        decision_type: str | None = None,
        status: str | None = "active",
    ) -> list[dict[str, Any]]:
        """查询裁定、推翻对照与「有意为之、不要修正」反纠偏清单。"""
        actor = _require_actor()
        rows = runtime.get_decisions(
            actor, target_ref=target_ref, decision_type=decision_type, status=status
        )
        return [d.model_dump() for d in rows]

    @register_tool("trace_impact")
    def trace_impact(
        node_kind: str,
        node_id: str,
        direction: str = "both",
        depth: int = 2,
    ) -> dict[str, Any]:
        """沿因果/依赖图谱追踪修改某参数/章节的上下游受影响爆炸半径。"""
        actor = _require_actor()
        return runtime.trace_impact(
            actor, node_kind=node_kind, node_id=node_id, direction=direction, depth=depth
        )

    @register_tool("list_assets")
    def list_assets(category: str | None = None) -> list[dict[str, Any]]:
        """列出当前角色可见的成品文件资产指针（含 SHA-256、冻结态与受控下载链接）。"""
        actor = _require_actor()
        return runtime.list_assets(actor, category=category)

    @register_tool("get_asset_mirror")
    def get_asset_mirror(asset_id: str, max_chars: int = 20000, offset: int = 0) -> dict[str, Any]:
        """读取已登记成品文件的纯文本只读镜像（支持 offset 分页通读全文）。"""
        actor = _require_actor()
        return runtime.get_asset_mirror(actor, asset_id, max_chars=max_chars, offset=offset)

    @register_tool("lint_outgoing_draft")
    def lint_outgoing_draft(text: str, audience: str = "public") -> dict[str, Any]:
        """无副作用出稿硬检：扫描 20 类内部泄密词、法务违禁词、{{ }} 批注与未定稿占位符。"""
        actor = _require_actor()
        return runtime.lint_outgoing_draft(actor, text=text, audience=audience).model_dump()

    @register_tool("patch_section")
    async def patch_section(
        section_id: str,
        expected_revision: int,
        idempotency_key: str,
        replacement: str,
        mode: str = "replace_exact",
        target: str | None = None,
        reason: str = "",
    ) -> dict[str, Any]:
        """章节级局部 Patch（持异步写锁 + 乐观锁 + 幂等键 + 唯一锚点断言 + 写前 Linter 硬阻断）。"""
        actor = _require_actor()
        req = PatchRequest(
            section_id=section_id,
            expected_revision=expected_revision,
            idempotency_key=idempotency_key,
            mode=mode,  # type: ignore[arg-type]
            target=target,
            replacement=replacement,
            reason=reason,
        )
        res = await runtime.patch_section(actor, req)
        return res.model_dump()

    @register_tool("upsert_param")
    async def upsert_param(
        param_key: str,
        category: str,
        name: str,
        scope: str,
        idempotency_key: str,
        value_raw: str | None = None,
        value_scale: int = 0,
        unit: str = "",
        status: str = "active",
        fallback_wording: str = "",
        allowed_roles: list[str] | None = None,
        zone: str = "shared",
        source_section_id: str | None = None,
        notes: str = "",
        expected_revision: int | None = None,
        reason: str = "",
    ) -> dict[str, Any]:
        """新增或更新结构化业务参数（强制非空 scope，status='unbound' 时禁止填值）。"""
        actor = _require_actor()
        param = ParamRecord(
            param_key=param_key,
            category=category,
            name=name,
            scope=scope,
            value_raw=value_raw,
            value_scale=value_scale,
            unit=unit,
            status=status,  # type: ignore[arg-type]
            fallback_wording=fallback_wording,
            allowed_roles=allowed_roles or ["admin"],
            zone=zone,  # type: ignore[arg-type]
            source_section_id=source_section_id,
            notes=notes,
        )
        return await runtime.upsert_param(
            actor,
            param,
            expected_revision=expected_revision,
            idempotency_key=idempotency_key,
            reason=reason,
        )

    @register_tool("record_decision")
    async def record_decision(
        decision_id: str,
        decision_type: str,
        target_ref: str,
        title: str,
        summary: str,
        idempotency_key: str,
        status: str = "active",
        zone: str = "shared",
        old_claim: str = "",
        new_claim: str = "",
        confirmed_by: str = "",
        allowed_roles: list[str] | None = None,
        reason: str = "",
    ) -> dict[str, Any]:
        """登记裁定、推翻对照、防误纠有意设计或待办事项。"""
        actor = _require_actor()
        dec = DecisionRecord(
            decision_id=decision_id,
            decision_type=decision_type,  # type: ignore[arg-type]
            target_ref=target_ref,
            zone=zone,  # type: ignore[arg-type]
            status=status,  # type: ignore[arg-type]
            title=title,
            summary=summary,
            old_claim=old_claim,
            new_claim=new_claim,
            confirmed_by=confirmed_by,
            allowed_roles=allowed_roles or ["admin"],
        )
        return await runtime.record_decision(
            actor, dec, idempotency_key=idempotency_key, reason=reason
        )

    @register_tool("link_edge")
    async def link_edge(
        from_kind: str,
        from_id: str,
        to_kind: str,
        to_id: str,
        edge_type: str,
        action: str = "add",
    ) -> dict[str, Any]:
        """建立或删除有向因果/依赖边。"""
        actor = _require_actor()
        edge = EdgeRecord(
            from_kind=from_kind,  # type: ignore[arg-type]
            from_id=from_id,
            to_kind=to_kind,  # type: ignore[arg-type]
            to_id=to_id,
            edge_type=edge_type,  # type: ignore[arg-type]
        )
        return await runtime.link_edge(actor, edge, action=action)

    @register_tool("submit_handoff")
    async def submit_handoff(
        kind: str,
        to_role: str,
        title: str,
        body_md: str = "",
        payload: dict[str, Any] | None = None,
        zone: str = "C",
    ) -> dict[str, Any]:
        """提交跨 Harness 工单或待审批变更提案（change_proposal）。"""
        actor = _require_actor()
        rec = await runtime.submit_handoff(
            actor,
            kind=kind,
            to_role=to_role,
            title=title,
            body_md=body_md,
            payload=payload,
            zone=zone,
        )
        return rec.model_dump()

    @register_tool("list_handoff")
    def list_handoff(
        to_role: str | None = None,
        kind: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """列出跨 Harness 协同工单与待审批提案。"""
        actor = _require_actor()
        rows = runtime.list_handoffs(actor, to_role=to_role, kind=kind, status=status, limit=limit)
        return [r.model_dump() for r in rows]

    @register_tool("approve_proposal")
    async def approve_proposal(
        item_id: str,
        decision: str,
        idempotency_key: str,
        note: str = "",
    ) -> dict[str, Any]:
        """显式审批或结单工单/提案：decision 支持 approve_and_apply（自动合入 Patch）、mark_resolved（人工改库后闭环）或 reject。"""
        actor = _require_actor()
        return await runtime.approve_proposal(
            actor,
            item_id=item_id,
            decision=decision,
            idempotency_key=idempotency_key,
            note=note,
        )

    @register_tool("rollback_revision")
    async def rollback_revision(
        section_id: str,
        to_rev_id: int,
        expected_revision: int,
        idempotency_key: str,
        reason: str = "",
    ) -> dict[str, Any]:
        """Append-Only 一键回滚章节至指定历史审计流水 rev_id。"""
        actor = _require_actor()
        res = await runtime.rollback_section(
            actor,
            section_id=section_id,
            to_rev_id=to_rev_id,
            expected_revision=expected_revision,
            idempotency_key=idempotency_key,
            reason=reason,
        )
        return res.model_dump()

    if runtime.plugin is not None and hasattr(runtime.plugin, "register_mcp_tools"):
        runtime.plugin.register_mcp_tools(mcp, runtime, _require_actor, _guard_canon_errors)

    return mcp


def create_gateway_app(
    gateway_config: GatewayConfig,
    *,
    runtimes: dict[str, ProjectRuntime] | None = None,
    web_dist_root: Path | None = None,
    audit_log_path: Path | None = None,
    block_remote_admin: bool = True,
) -> Starlette:
    """构建单常驻多项目 FastMCP Streamable HTTP ASGI 网关应用。"""
    authenticator = TokenAuthenticator(gateway_config)
    web_root = (web_dist_root or Path("dist/web")).resolve()
    proj_runtimes: dict[str, ProjectRuntime] = {}
    if runtimes is not None:
        proj_runtimes.update(runtimes)
    else:
        for pid, pcfg in gateway_config.projects.items():
            repo = SQLiteCanonRepository(pcfg.db_path)
            proj_runtimes[pid] = ProjectRuntime(pcfg, repo)

    sub_apps: list[Any] = []
    routes: list[Any] = []

    async def health_endpoint(request: Request) -> JSONResponse:
        _ = request
        return JSONResponse(
            {
                "status": "ok",
                "service": "canonbase",
                "projects": sorted(proj_runtimes.keys()),
                "block_remote_admin": block_remote_admin,
            }
        )

    async def download_asset_endpoint(request: Request) -> Response:
        project_id = request.path_params["project_id"]
        asset_id = request.path_params["asset_id"]
        req_headers = {k.lower(): v for k, v in request.headers.items()}
        client_host = request.client.host if request.client else None
        try:
            actor = authenticator.authenticate(
                request.headers.get("authorization"), project_id=project_id
            )
            _enforce_remote_read_only(
                actor,
                headers=req_headers,
                client_host=client_host,
                block_remote_admin=block_remote_admin,
            )
        except CanonBaseError as exc:
            return JSONResponse(exc.to_dict(), status_code=exc.status_code)

        rt = proj_runtimes.get(project_id)
        if rt is None:
            return JSONResponse({"error": "PROJECT_NOT_FOUND"}, status_code=404)
        asset = rt.repo.get_asset(asset_id)
        if asset is None:
            return JSONResponse({"error": "NOT_FOUND", "message": "资产不存在"}, status_code=404)
        if not role_has_access(actor.role, asset.allowed_roles):
            return JSONResponse({"error": "FORBIDDEN", "message": "角色无权下载该资产"}, status_code=403)

        root_str = rt.config.asset_roots.get(asset.root_alias)
        if not root_str:
            return JSONResponse({"error": "ROOT_UNCONFIGURED"}, status_code=500)
        root_dir = Path(root_str).resolve()
        target_path = (root_dir / asset.rel_path).resolve()
        # 严防符号链接或路径穿越逃逸只读根目录
        if not target_path.is_relative_to(root_dir) or not target_path.is_file():
            return JSONResponse({"error": "ASSET_UNAVAILABLE"}, status_code=404)
        return FileResponse(path=str(target_path), media_type=asset.mime_type, filename=target_path.name)

    async def serve_static_web_endpoint(request: Request) -> Response:
        project_id = request.path_params["project_id"]
        target_role = request.path_params["role"]
        rel_sub = request.path_params.get("file_path") or "index.html"
        req_headers = {k.lower(): v for k, v in request.headers.items()}
        client_host = request.client.host if request.client else None
        try:
            actor = authenticator.authenticate(
                request.headers.get("authorization"), project_id=project_id
            )
            _enforce_remote_read_only(
                actor,
                headers=req_headers,
                client_host=client_host,
                block_remote_admin=block_remote_admin,
            )
        except CanonBaseError as exc:
            return JSONResponse(exc.to_dict(), status_code=exc.status_code)

        # 严格角色隔离：仅允许访问与自身角色一致的静态视图（admin / executive_full 可检阅各角色视图）
        if actor.role not in ("admin", "executive_full") and actor.role != target_role:
            return JSONResponse(
                {"error": "FORBIDDEN_WEB_ROLE", "message": f"角色 {actor.role} 无权浏览 {target_role} 视图"},
                status_code=403,
            )

        site_dir = (web_root / f"{project_id}-{target_role}").resolve()
        if not site_dir.is_relative_to(web_root) or not site_dir.is_dir():
            return JSONResponse({"error": "WEB_SITE_NOT_BUILT"}, status_code=404)
        target_file = (site_dir / rel_sub).resolve()
        if not target_file.is_relative_to(site_dir) or not target_file.is_file():
            return JSONResponse({"error": "WEB_FILE_NOT_FOUND"}, status_code=404)
        return FileResponse(path=str(target_file))

    routes.append(Route("/health", health_endpoint, methods=["GET"]))
    routes.append(
        Route("/assets/{project_id}/{asset_id}/download", download_asset_endpoint, methods=["GET"])
    )
    routes.append(
        Route("/web/{project_id}/{role}/{file_path:path}", serve_static_web_endpoint, methods=["GET"])
    )

    for pid, rt in proj_runtimes.items():
        mcp = build_project_mcp(rt, authenticator, audit_log_path=audit_log_path)
        sub_app = mcp.http_app(
            path="/",
            transport="streamable-http",
            stateless_http=True,
            json_response=True,
        )
        sub_apps.append(sub_app)
        gated_app = HTTPBearerGateASGI(
            sub_app,
            project_id=pid,
            authenticator=authenticator,
            block_remote_admin=block_remote_admin,
        )
        routes.append(Mount(f"/mcp/{pid}", app=gated_app))

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        _ = app
        async with AsyncExitStack() as stack:
            for sa in sub_apps:
                await stack.enter_async_context(sa.lifespan(sa))
            try:
                yield
            finally:
                for rt in proj_runtimes.values():
                    rt.close()

    app = Starlette(routes=routes, lifespan=lifespan)
    app.state.runtimes = proj_runtimes
    app.add_middleware(MCPPathSlashNormalizeASGI, project_ids=set(proj_runtimes.keys()))
    return app

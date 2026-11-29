"""多 Harness 与 Gemini App PC 协议卫生兼容层。

解决主流远程 MCP 客户端（Gemini App / WorkBuddy / Codex / IDE）接入 Streamable HTTP 时的协议分歧：
1. 自动补全缺失的 `Accept: application/json, text/event-stream` 头（消除 406 Not Acceptable）；
2. 精确处理 `OPTIONS` (204)、拒绝 `GET`/`DELETE` (405) 与 Origin 白名单校验（绝不回显 `*`）；
3. 递归清理 `tools/list` JSON Schema：内联剥离 `$defs`/`$ref`、拍平 Pydantic v2 `anyOf: [T, null]`、
   消除 `additionalProperties` 与 `default: null`、确保所有 `object` 节点声明 `properties: {}`；
4. 统一承接 Bearer Token（`/mcp/{project_id}`）与免 OAuth 高熵只读 Capability URL（`/mcp/{project_id}/cap/{secret}`，
   无效或越权一律返回 404 且不带 WWW-Authenticate，防止触发客户端 OAuth 死循环）。
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from contextvars import ContextVar
from typing import Any, Literal

from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from canonbase.core.models import ActorContext, CanonBaseError
from canonbase.mcp.auth import TokenAuthenticator, downgrade_actor_for_replica

_PREAUTH_ACTOR: ContextVar[ActorContext | None] = ContextVar("canonbase_preauth_actor", default=None)

DEFAULT_ALLOWED_ORIGINS = frozenset({"https://gemini.google.com"})
CORS_ALLOW_METHODS = "POST, OPTIONS"
CORS_ALLOW_HEADERS = "Authorization, Content-Type, Accept, Mcp-Session-Id, Mcp-Protocol-Version"
CORS_EXPOSE_HEADERS = "Mcp-Session-Id"


def get_preauth_actor() -> ActorContext | None:
    """获取已在 ASGI 网关层通过鉴权的 ActorContext（供 FastMCP Middleware 复用）。"""
    return _PREAUTH_ACTOR.get()


def is_remote_relay_request(headers: dict[str, str], client_host: str | None) -> bool:
    """判断请求是否经由远端中继隧道进入（反代注入头或非回环来源）。"""
    ingress = headers.get("x-canonbase-ingress", "").strip().lower()
    if ingress == "remote-relay":
        return True
    if client_host and client_host not in ("127.0.0.1", "::1", "localhost", "testclient"):
        return True
    return False


def enforce_remote_read_only(
    actor: ActorContext,
    *,
    headers: dict[str, str],
    client_host: str | None,
    block_remote_admin: bool,
) -> None:
    """当启用远端只读隔离时，禁止任何具备写权限的角色通过远端中继访问。"""
    if not block_remote_admin:
        return
    if is_remote_relay_request(headers, client_host) and actor.writable_zones:
        raise CanonBaseError(
            "REMOTE_WRITE_FORBIDDEN",
            f"角色 '{actor.role}' 拥有写权限，禁止通过远端中继接入（仅限本机 127.0.0.1 使用）",
            status_code=403,
        )


def is_origin_allowed(origin: str | None, allowed_origins: set[str] | frozenset[str]) -> bool:
    """校验浏览器的 Origin 请求头；无 Origin 头（非浏览器客户端）默认放行。"""
    if not origin:
        return True
    normalized = origin.strip().rstrip("/")
    allowed_norm = {o.strip().rstrip("/") for o in allowed_origins if o and o.strip()}
    if normalized in allowed_norm:
        return True
    # 放行本机回环调试来源
    if normalized.startswith(("http://127.0.0.1:", "http://localhost:", "http://[::1]:")):
        return True
    return False


def build_cors_headers(origin: str | None, allowed_origins: set[str] | frozenset[str]) -> dict[str, str]:
    """仅对命中的白名单 Origin 精确回显 CORS 头并附带 Vary: Origin（绝不返回 `*`）。"""
    if not origin or not is_origin_allowed(origin, allowed_origins):
        return {}
    return {
        "Access-Control-Allow-Origin": origin.strip(),
        "Vary": "Origin",
        "Access-Control-Allow-Methods": CORS_ALLOW_METHODS,
        "Access-Control-Allow-Headers": CORS_ALLOW_HEADERS,
        "Access-Control-Expose-Headers": CORS_EXPOSE_HEADERS,
    }


def _resolve_json_ref(ref: str, defs: dict[str, Any]) -> dict[str, Any] | None:
    for prefix in ("#/$defs/", "#/definitions/"):
        if ref.startswith(prefix):
            name = ref[len(prefix) :]
            target = defs.get(name)
            if isinstance(target, dict):
                return copy.deepcopy(target)
    return None


def _clean_schema_node(
    node: Any,
    defs: dict[str, Any],
    *,
    seen_refs: frozenset[str] = frozenset(),
) -> Any:
    if not isinstance(node, dict):
        return node

    # 1. 内联解析 $ref
    ref = node.get("$ref")
    if isinstance(ref, str) and ref not in seen_refs:
        resolved = _resolve_json_ref(ref, defs)
        if resolved is not None:
            merged = dict(resolved)
            for k, v in node.items():
                if k != "$ref":
                    merged[k] = v
            return _clean_schema_node(merged, defs, seen_refs=seen_refs | {ref})

    out: dict[str, Any] = {}
    for k, v in node.items():
        if k in ("$defs", "definitions", "$schema", "additionalProperties", "x-fastmcp-wrap-result"):
            continue
        out[k] = v

    # 2. 拍平 Pydantic v2 产出的 anyOf / oneOf 可空联合（如 [string, null] -> string）
    for union_key in ("anyOf", "oneOf"):
        variants = out.get(union_key)
        if isinstance(variants, list):
            non_null: list[dict[str, Any]] = []
            had_null = False
            for item in variants:
                cleaned = _clean_schema_node(item, defs, seen_refs=seen_refs)
                if isinstance(cleaned, dict) and cleaned.get("type") == "null":
                    had_null = True
                elif isinstance(cleaned, dict):
                    non_null.append(cleaned)
            out.pop(union_key, None)
            if non_null:
                chosen = non_null[0]
                for ck, cv in chosen.items():
                    if ck not in out:
                        out[ck] = cv
            if had_null and out.get("default") is None:
                out.pop("default", None)

    # 3. 剔除 default: None（严格函数声明编译器拒绝在非 null 类型上携带 null 默认值）
    if "default" in out and out["default"] is None:
        out.pop("default", None)

    # 4. 递归清理子节点
    if isinstance(out.get("properties"), dict):
        out["properties"] = {
            pk: _clean_schema_node(pv, defs, seen_refs=seen_refs)
            for pk, pv in out["properties"].items()
        }
    if "items" in out:
        if isinstance(out["items"], dict):
            out["items"] = _clean_schema_node(out["items"], defs, seen_refs=seen_refs)
        elif isinstance(out["items"], list):
            out["items"] = [_clean_schema_node(it, defs, seen_refs=seen_refs) for it in out["items"]]

    # 5. 确保任意 type=object 节点均显式声明 properties（防止空对象声明报错）
    if out.get("type") == "object" and "properties" not in out:
        out["properties"] = {}

    return out


def sanitize_tool_schema_for_gemini(schema: dict[str, Any]) -> dict[str, Any]:
    """将 FastMCP / Pydantic v2 自动生成的 JSON Schema 净化为严格跨端兼容格式。"""
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}
    raw = copy.deepcopy(schema)
    defs: dict[str, Any] = {}
    if isinstance(raw.get("$defs"), dict):
        defs.update(raw["$defs"])
    if isinstance(raw.get("definitions"), dict):
        defs.update(raw["definitions"])
    cleaned = _clean_schema_node(raw, defs)
    if not isinstance(cleaned, dict):
        return {"type": "object", "properties": {}}
    if "type" not in cleaned:
        cleaned["type"] = "object"
    if cleaned.get("type") == "object" and "properties" not in cleaned:
        cleaned["properties"] = {}
    return cleaned


def _ensure_streamable_accept_header(raw_headers: list[tuple[bytes, bytes]]) -> list[tuple[bytes, bytes]]:
    """若客户端省略或未完整声明 Accept: application/json, text/event-stream，则透明补齐避免 406。"""
    new_headers: list[tuple[bytes, bytes]] = []
    accept_seen = False
    for k, v in raw_headers:
        if k.lower() == b"accept":
            accept_seen = True
            val_lower = v.decode("latin1").lower()
            if "application/json" in val_lower and "text/event-stream" in val_lower:
                new_headers.append((k, v))
            else:
                new_headers.append((b"accept", b"application/json, text/event-stream"))
        else:
            new_headers.append((k, v))
    if not accept_seen:
        new_headers.append((b"accept", b"application/json, text/event-stream"))
    return new_headers


class MCPCompatAndAuthGateASGI:
    """挂载于每个 `/mcp/{project_id}` 前的综合 ASGI 协议兼容与双模鉴权门禁。

    支持两种接入路径：
    - `/mcp/{project_id}`（或 `/mcp/{project_id}/`）：标准 `Authorization: Bearer <token>` 鉴权；
    - `/mcp/{project_id}/cap/{secret}`：免 OAuth 高熵只读 Capability URL（校验失败统一返回 404）。
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        project_id: str,
        authenticator: TokenAuthenticator,
        node_mode: Literal["primary", "replica_ro"] = "primary",
        get_node_mode: Callable[[], Literal["primary", "replica_ro"]] | None = None,
        block_remote_admin: bool = True,
        enable_offline_proposals: bool = True,
        allowed_origins: set[str] | frozenset[str] = DEFAULT_ALLOWED_ORIGINS,
    ) -> None:
        self.app = app
        self.project_id = project_id
        self.authenticator = authenticator
        self.node_mode = node_mode
        self._get_node_mode = get_node_mode or (lambda: self.node_mode)
        self.block_remote_admin = block_remote_admin
        self.enable_offline_proposals = enable_offline_proposals
        self.allowed_origins = frozenset(allowed_origins)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = str(scope.get("method", "GET")).upper()
        full_path = str(scope.get("path", "/"))
        root_path = str(scope.get("root_path", "")).rstrip("/")
        if root_path and full_path.startswith(root_path):
            rel_path = full_path[len(root_path) :] or "/"
        else:
            rel_path = full_path
        raw_headers = list(scope.get("headers", []))
        headers = {k.decode("latin1").lower(): v.decode("latin1") for k, v in raw_headers}
        origin = headers.get("origin")

        # 1. 严格 Origin 白名单防线（拒绝未知浏览器来源，绝不回显 *）
        if origin and not is_origin_allowed(origin, self.allowed_origins):
            resp = JSONResponse(
                {"error": "FORBIDDEN_ORIGIN", "message": "Origin 不在允许列表内"},
                status_code=403,
            )
            await resp(scope, receive, send)
            return

        cors_headers = build_cors_headers(origin, self.allowed_origins)

        # 2. 识别路径类型：主入口 `/` vs 只读 Capability URL `/cap/{secret}`
        is_cap_route = rel_path == "/cap" or rel_path.startswith("/cap/")
        cap_secret: str | None = None
        if is_cap_route:
            remainder = rel_path[len("/cap/") :].strip("/") if rel_path.startswith("/cap/") else ""
            if not remainder or "/" in remainder:
                resp = JSONResponse(
                    {"error": "NOT_FOUND", "message": "Not Found"},
                    status_code=404,
                    headers=cors_headers,
                )
                await resp(scope, receive, send)
                return
            cap_secret = remainder
        elif rel_path not in ("", "/"):
            resp = JSONResponse(
                {"error": "NOT_FOUND", "message": "Not Found"},
                status_code=404,
                headers=cors_headers,
            )
            await resp(scope, receive, send)
            return

        # 3. 处理 OPTIONS 预检（204）与非 POST 动词（405）
        if method == "OPTIONS":
            if is_cap_route and cap_secret is not None:
                try:
                    self.authenticator.authenticate_capability(
                        cap_secret, project_id=self.project_id, consume_rate_limit=False
                    )
                except CanonBaseError:
                    resp = JSONResponse(
                        {"error": "NOT_FOUND", "message": "Not Found"},
                        status_code=404,
                        headers=cors_headers,
                    )
                    await resp(scope, receive, send)
                    return
            resp = Response(status_code=204, headers={"Allow": CORS_ALLOW_METHODS, **cors_headers})
            await resp(scope, receive, send)
            return

        if method != "POST":
            if is_cap_route and cap_secret is not None:
                try:
                    self.authenticator.authenticate_capability(
                        cap_secret, project_id=self.project_id, consume_rate_limit=False
                    )
                except CanonBaseError:
                    resp = JSONResponse(
                        {"error": "NOT_FOUND", "message": "Not Found"},
                        status_code=404,
                        headers=cors_headers,
                    )
                    await resp(scope, receive, send)
                    return
            resp = JSONResponse(
                {"error": "METHOD_NOT_ALLOWED", "message": "MCP 端点仅支持 POST 与 OPTIONS"},
                status_code=405,
                headers={"Allow": CORS_ALLOW_METHODS, **cors_headers},
            )
            await resp(scope, receive, send)
            return

        # 4. 执行对应模式的鉴权
        client = scope.get("client")
        client_host = str(client[0]) if client else None
        try:
            if is_cap_route and cap_secret is not None:
                actor = self.authenticator.authenticate_capability(
                    cap_secret, project_id=self.project_id, consume_rate_limit=True
                )
            else:
                actor = self.authenticator.authenticate(
                    headers.get("authorization"), project_id=self.project_id, consume_rate_limit=True
                )
                enforce_remote_read_only(
                    actor,
                    headers=headers,
                    client_host=client_host,
                    block_remote_admin=self.block_remote_admin,
                )
                if self._get_node_mode() == "replica_ro":
                    actor = downgrade_actor_for_replica(
                        actor, allow_offline_submit_handoff=self.enable_offline_proposals
                    )
        except CanonBaseError as exc:
            resp = JSONResponse(exc.to_dict(), status_code=exc.status_code, headers=cors_headers)
            await resp(scope, receive, send)
            return

        # 5. 重写 Capability URL 路径至挂载根并自动补全缺失的 Accept 头
        forwarded_scope = dict(scope)
        forwarded_scope["headers"] = _ensure_streamable_accept_header(raw_headers)
        if is_cap_route:
            target_root = f"{root_path}/" if root_path else "/"
            forwarded_scope["path"] = target_root
            forwarded_scope["raw_path"] = target_root.encode("latin1")

        async def send_with_cors(message: Message) -> None:
            if message["type"] == "http.response.start" and cors_headers:
                existing = list(message.get("headers", []))
                existing_keys = {k.lower() for k, _ in existing}
                for ck, cv in cors_headers.items():
                    if ck.lower().encode("latin1") not in existing_keys:
                        existing.append((ck.encode("latin1"), cv.encode("latin1")))
                message = {**message, "headers": existing}
            await send(message)

        token = _PREAUTH_ACTOR.set(actor)
        try:
            await self.app(forwarded_scope, receive, send_with_cors)
        finally:
            _PREAUTH_ACTOR.reset(token)

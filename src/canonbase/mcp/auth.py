"""Bearer Token 哈希鉴权、项目防串库硬绑定、工具白名单与令牌桶限流。"""

from __future__ import annotations

import hmac
import time
from collections import defaultdict, deque

from canonbase.core.config import CapabilityUrlSpec, GatewayConfig, TokenSpec, hash_token
from canonbase.core.models import ActorContext, CanonBaseError

ALL_READ_TOOLS = {
    "get_index_brief",
    "search_knowledge",
    "get_section",
    "assemble_document",
    "query_params",
    "get_decisions",
    "trace_impact",
    "list_assets",
    "get_asset_mirror",
    "lint_outgoing_draft",
}

MUTATING_CORE_TOOLS = {
    "patch_section",
    "upsert_param",
    "record_decision",
    "link_edge",
    "approve_proposal",
    "rollback_revision",
}

ALL_WRITE_TOOLS = MUTATING_CORE_TOOLS | {"submit_handoff", "list_handoff"}

ALL_TOOLS = ALL_READ_TOOLS | ALL_WRITE_TOOLS


def downgrade_actor_for_replica(
    actor: ActorContext,
    *,
    allow_offline_submit_handoff: bool = True,
) -> ActorContext:
    """在只读副本节点（replica_ro）物理降级上下文：清空可写区段并剔除全部落库写工具。"""
    if "*" in actor.allowed_tools:
        allowed = set(ALL_READ_TOOLS) | {"list_handoff"}
        if allow_offline_submit_handoff:
            allowed.add("submit_handoff")
    else:
        allowed = set(actor.allowed_tools) - MUTATING_CORE_TOOLS
        if not allow_offline_submit_handoff:
            allowed.discard("submit_handoff")
    return actor.model_copy(
        update={
            "allowed_tools": allowed,
            "writable_zones": set(),
        }
    )


class SlidingWindowRateLimiter:
    """按 actor_id 限流的轻量内存滑动窗口限流器（60 秒窗口）。"""

    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def check_and_record(self, actor_id: str, limit_per_min: int) -> None:
        if limit_per_min <= 0:
            return
        now = time.monotonic()
        q = self._hits[actor_id]
        cutoff = now - 60.0
        while q and q[0] < cutoff:
            q.popleft()
        if len(q) >= limit_per_min:
            raise CanonBaseError(
                "RATE_LIMITED",
                f"调用主体 {actor_id} 触发每分钟 {limit_per_min} 次速率上限",
                status_code=429,
            )
        q.append(now)


class TokenAuthenticator:
    """将 Authorization: Bearer <token> 映射为强绑定 (project_id, role, allowed_tools) 的 ActorContext。"""

    def __init__(self, gateway_config: GatewayConfig) -> None:
        self.gateway_config = gateway_config
        self._tokens: list[TokenSpec] = list(gateway_config.tokens)
        self._capability_urls: list[CapabilityUrlSpec] = list(gateway_config.capability_urls)
        self._limiter = SlidingWindowRateLimiter()

    def authenticate(
        self,
        authorization_header: str | None,
        *,
        project_id: str,
        consume_rate_limit: bool = True,
    ) -> ActorContext:
        if not authorization_header or not authorization_header.startswith("Bearer "):
            raise CanonBaseError(
                "UNAUTHORIZED",
                "缺少有效的 Authorization: Bearer <token> 请求头",
                status_code=401,
            )
        raw_token = authorization_header[len("Bearer ") :].strip()
        if not raw_token:
            raise CanonBaseError("UNAUTHORIZED", "Bearer Token 不能为空", status_code=401)

        digest = hash_token(raw_token)
        matched: TokenSpec | None = None
        for spec in self._tokens:
            if hmac.compare_digest(spec.token_sha256.lower(), digest.lower()):
                matched = spec
                break

        if matched is None or matched.disabled:
            raise CanonBaseError("UNAUTHORIZED", "Token 无效或已停用", status_code=401)

        # 硬红线：Token 与 project_id 强制绑定，协议层物理阻断跨项目串库
        if matched.project_id != project_id:
            raise CanonBaseError(
                "PROJECT_MISMATCH",
                f"Token 归属项目 '{matched.project_id}'，禁止访问项目 '{project_id}'",
                status_code=403,
            )

        proj_cfg = self.gateway_config.projects.get(project_id)
        if proj_cfg is None:
            raise CanonBaseError("PROJECT_NOT_FOUND", f"项目未注册: {project_id}", status_code=404)

        role_policy = proj_cfg.roles.get(matched.role)
        if role_policy is None:
            raise CanonBaseError(
                "ROLE_NOT_CONFIGURED",
                f"项目 {project_id} 未配置角色策略: {matched.role}",
                status_code=403,
            )

        allowed = (ALL_TOOLS | {"*"}) if "*" in role_policy.allowed_tools else set(role_policy.allowed_tools)
        actor = ActorContext(
            project_id=project_id,
            actor_id=matched.actor_id,
            role=matched.role,
            allowed_tools=allowed,
            writable_zones=set(role_policy.writable_zones),
            can_view_superseded=role_policy.can_view_superseded,
            max_assemble_chars=role_policy.max_assemble_chars,
            rate_limit_per_min=role_policy.rate_limit_per_min,
        )
        if consume_rate_limit:
            self._limiter.check_and_record(actor.actor_id, actor.rate_limit_per_min)
        return actor

    def authenticate_capability(
        self,
        raw_secret: str,
        *,
        project_id: str,
        consume_rate_limit: bool = True,
    ) -> ActorContext:
        """校验免 OAuth 高熵只读 Capability URL 路径密钥。

        安全铁律：
        1. 密钥不存在、已禁用、跨项目或绑定了带写权限角色时，一律返回 404（绝不返回 401 + WWW-Authenticate）；
        2. 仅允许绑定 writable_zones 为空的只读角色，且物理裁剪为纯读工具子集（不含 submit_handoff）。
        """
        secret = raw_secret.strip()
        if not secret or len(secret) < 32:
            raise CanonBaseError("CAPABILITY_NOT_FOUND", "Not Found", status_code=404)

        digest = hash_token(secret)
        matched: CapabilityUrlSpec | None = None
        for spec in self._capability_urls:
            if hmac.compare_digest(spec.secret_sha256.lower(), digest.lower()):
                matched = spec
                break

        if matched is None or matched.disabled or matched.project_id != project_id:
            raise CanonBaseError("CAPABILITY_NOT_FOUND", "Not Found", status_code=404)

        proj_cfg = self.gateway_config.projects.get(project_id)
        if proj_cfg is None:
            raise CanonBaseError("CAPABILITY_NOT_FOUND", "Not Found", status_code=404)

        role_policy = proj_cfg.roles.get(matched.role)
        if role_policy is None:
            raise CanonBaseError("CAPABILITY_NOT_FOUND", "Not Found", status_code=404)

        # 硬红线：禁止任何带写权限的角色绑定 Capability URL（避免路径泄露演变为写风险）
        if (
            role_policy.writable_zones
            or "*" in role_policy.allowed_tools
            or (set(role_policy.allowed_tools) & MUTATING_CORE_TOOLS)
        ):
            raise CanonBaseError("CAPABILITY_NOT_FOUND", "Not Found", status_code=404)

        pure_read_allowed = (set(role_policy.allowed_tools) - MUTATING_CORE_TOOLS) - {"submit_handoff"}
        actor = ActorContext(
            project_id=project_id,
            actor_id=matched.actor_id,
            role=matched.role,
            allowed_tools=pure_read_allowed,
            writable_zones=set(),
            can_view_superseded=role_policy.can_view_superseded,
            max_assemble_chars=role_policy.max_assemble_chars,
            rate_limit_per_min=role_policy.rate_limit_per_min,
        )
        if consume_rate_limit:
            self._limiter.check_and_record(actor.actor_id, actor.rate_limit_per_min)
        return actor

    @staticmethod
    def assert_tool_allowed(actor: ActorContext, tool_name: str) -> None:
        if "*" in actor.allowed_tools or tool_name in actor.allowed_tools:
            return
        raise CanonBaseError(
            "TOOL_FORBIDDEN",
            f"角色 '{actor.role}' 无权调用工具 '{tool_name}'",
            status_code=403,
            details={"role": actor.role, "tool": tool_name},
        )

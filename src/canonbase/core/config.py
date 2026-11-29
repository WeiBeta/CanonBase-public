"""CanonBase 声明式项目、角色权限、违禁词与网关配置加载器。"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field


class RolePolicy(BaseModel):
    """单个角色的工具权限、区段写权限与上下文限额策略。"""

    role: str
    description: str = ""
    allowed_tools: list[str] = Field(default_factory=list)
    writable_zones: list[str] = Field(default_factory=list)
    can_view_superseded: bool = False
    max_assemble_chars: int = 200_000
    rate_limit_per_min: int = 300


class LinterRuleSpec(BaseModel):
    """单条声明式 Linter 规则（支持正则阻断、受众过滤与改写建议）。"""

    rule_id: str
    category: str
    pattern: str
    severity: Literal["blocker", "warning"] = "blocker"
    audiences: list[str] = Field(default_factory=lambda: ["write", "public", "staff_general"])
    message: str
    suggestion: str = ""
    ignore_case: bool = False


class LinterPolicy(BaseModel):
    """项目级 Linter 规则集配置。"""

    forbid_meta_annotations: bool = True  # 强制拦截 {{ ... }} 交流批注残留
    forbid_tbd_placeholders_on_public: bool = True  # 对外/公开稿强制拦截 【待定/【待补充
    rules: list[LinterRuleSpec] = Field(default_factory=list)


class ProjectConfig(BaseModel):
    """单项目实例声明式配置（对应 configs/projects/<slug>.yaml）。"""

    project_id: str
    display_name: str
    db_path: str
    plugin: str | None = None
    index_budget_chars: int = 10_000
    keyframe_interval: int = 20
    custom_dict_words: list[str] = Field(default_factory=list)
    asset_roots: dict[str, str] = Field(default_factory=dict)  # alias -> 本地只读根路径
    roles_policy_path: str | None = None
    linter_policy_path: str | None = None
    roles: dict[str, RolePolicy] = Field(default_factory=dict)
    linter: LinterPolicy = Field(default_factory=LinterPolicy)


class TokenSpec(BaseModel):
    """Token 哈希与绑定身份条目（仅存 sha256 哈希，严禁明文入库）。"""

    actor_id: str
    project_id: str
    role: str
    token_sha256: str = Field(min_length=64, max_length=64)
    disabled: bool = False


class CapabilityUrlSpec(BaseModel):
    """免 OAuth 只读 Capability URL 密钥条目（高熵路径本身即凭据，物理限死仅可绑定只读角色）。"""

    actor_id: str
    project_id: str
    role: str
    secret_sha256: str = Field(min_length=64, max_length=64)
    disabled: bool = False


class GatewayConfig(BaseModel):
    """单常驻 FastMCP 网关配置。"""

    host: str = "127.0.0.1"
    port: int = 8765
    node_id: str = "local-primary"
    node_mode: Literal["primary", "replica_ro"] = "primary"
    projects: dict[str, ProjectConfig] = Field(default_factory=dict)
    tokens: list[TokenSpec] = Field(default_factory=list)
    capability_urls: list[CapabilityUrlSpec] = Field(default_factory=list)
    sync_token_sha256: str | None = None
    allow_lease_promotion: bool = False
    enable_offline_proposals: bool = True
    allowed_origins: list[str] = Field(default_factory=lambda: ["https://gemini.google.com"])


def hash_token(raw_token: str) -> str:
    """计算 Bearer Token 的 64 位 SHA-256 摘要。"""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def load_yaml_file(path: Path) -> dict:
    if not path.exists():
        raise FileNotFoundError(f"配置文件不存在: {path}")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


def load_project_config(config_path: Path, base_dir: Path | None = None) -> ProjectConfig:
    """加载单项目配置，并按需合并外链的 roles 与 linter YAML 文件。"""
    raw = load_yaml_file(config_path)
    cfg = ProjectConfig.model_validate(raw)
    root = base_dir or config_path.parent.parent.parent

    if cfg.roles_policy_path:
        rp = (root / cfg.roles_policy_path).resolve()
        roles_raw = load_yaml_file(rp)
        for item in roles_raw.get("roles", []):
            pol = RolePolicy.model_validate(item)
            cfg.roles[pol.role] = pol

    if cfg.linter_policy_path:
        lp = (root / cfg.linter_policy_path).resolve()
        cfg.linter = LinterPolicy.model_validate(load_yaml_file(lp))

    return cfg


def load_tokens_file(tokens_path: Path) -> list[TokenSpec]:
    """加载本地 Token 哈希配置（如 tokens.local.yaml）。"""
    raw = load_yaml_file(tokens_path)
    return [TokenSpec.model_validate(item) for item in raw.get("tokens", [])]


def load_capability_urls_file(tokens_path: Path) -> list[CapabilityUrlSpec]:
    """从 tokens.local.yaml 加载免 OAuth 只读 Capability URL 哈希配置（可选）。"""
    raw = load_yaml_file(tokens_path)
    return [CapabilityUrlSpec.model_validate(item) for item in raw.get("capability_urls", [])]

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


API_SCOPE_LABELS = {
    "api:read": "API 基本信息与接口文档",
    "products:read": "读取产品及目录含税单价",
    "products:write": "修改目录含税单价",
    "products:admin": "迁移 BLD 号及关联资料",
    "inquiries:run": "运行及导出询价（含税、未税和美金价）",
    "artifacts:read": "下载本密钥生成的结果文件",
    "quotes:read": "读取报价及查询客户名称",
    "quotes:write": "新增或修订报价、新增客户",
    "contracts:generate": "生成合同（预留）",
}
ALL_API_SCOPES = frozenset(API_SCOPE_LABELS)
DEFAULT_API_SCOPES = frozenset({"api:read"})
# Keys created before scopes existed retain their historical capabilities.
LEGACY_COMPATIBILITY_SCOPES = ALL_API_SCOPES


@dataclass(frozen=True, slots=True)
class ApiPrincipal:
    key_id: int | None
    integration_name: str
    scopes: frozenset[str]
    expires_at: datetime | None = None

    @property
    def subject(self) -> str:
        if self.key_id is not None:
            return f"key:{self.key_id}"
        return f"integration:{self.integration_name}"

    def has_scopes(self, required: set[str] | frozenset[str]) -> bool:
        return required.issubset(self.scopes)

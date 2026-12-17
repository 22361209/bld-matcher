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
    "contracts:generate": "生成手工合同（同时需 contracts:issue）",
}
LEGACY_COMPATIBILITY_SCOPES = frozenset(API_SCOPE_LABELS)
API_SCOPE_LABELS.update({
    "packaging:read": "查看产品重量和包装",
    "packaging:write": "修改产品重量和包装（需 packaging:read）",
    "codes:append": "追加目录 OE 号或品牌号（需 products:read）",
    "options:read": "读取双语基础选项及引用情况",
    "options:write": "批量维护双语选项和合并关系（需 options:read）",
    "materials:prices": "预览和确认冲压材料单价（需 costs:read）",
    "costs:read": "查看完整成本单和明细",
    "costs:write": "试算、修改、按来源更新成本（需 costs:read）",
    "parts:read": "查看零件、供应商抬头和采购报价",
    "parts:write": "维护零件、零件类别及采购报价（需 parts:read）",
    "suppliers:read": "查看成本供应商和联系方式",
    "suppliers:write": "新增和修改成本供应商（需 suppliers:read）",
    "tubes:read": "查看管件成本",
    "tubes:write": "修改管件成本及批量调价（需 tubes:read）",
    "contracts:issue": "确认开放手工合同生成（同时需 contracts:generate）",
})
ALL_API_SCOPES = frozenset(API_SCOPE_LABELS)
DEFAULT_API_SCOPES = frozenset({"api:read"})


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

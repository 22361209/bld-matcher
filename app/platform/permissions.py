from __future__ import annotations

from dataclasses import dataclass


ADMIN_ROLE_KEY = "admin"


@dataclass(frozen=True, slots=True)
class PermissionDefinition:
    key: str
    label: str
    description: str
    group: str
    assignable: bool = True
    active: bool = True
    requires: tuple[str, ...] = ()


PERMISSION_DEFINITIONS: tuple[PermissionDefinition, ...] = (
    PermissionDefinition(
        "manage_users",
        "账号与角色管理",
        "新增、停用和编辑账号，并维护角色权限。此权限固定由管理员持有。",
        "系统与审计",
        assignable=False,
    ),
    PermissionDefinition("view_logs", "查看操作日志", "查看操作日志和系统更新记录。", "系统与审计"),
    PermissionDefinition("view_products", "查看产品目录", "查看产品目录、产品详情和产品图片。", "产品目录"),
    PermissionDefinition("view_catalog_prices", "查看产品目录单价", "在产品目录、询价、合同选品及导出中查看目录单价。", "产品目录"),
    PermissionDefinition(
        "edit_catalog_prices", "修改产品目录单价", "可在产品维护、业务同步或询价改价时修改目录单价，自动包含查看单价。", "产品目录",
        requires=("view_catalog_prices",),
    ),
    PermissionDefinition("view_product_drawings", "查看产品图纸", "查看、预览和下载产品 PDF 图纸。", "产品目录"),
    PermissionDefinition("import_catalog", "规范产品品牌", "检查品牌规范并确认批量规范产品品牌。", "产品目录"),
    PermissionDefinition("export_catalog", "导出产品目录", "按当前筛选条件导出完整产品目录。", "产品目录"),
    PermissionDefinition("edit_products", "维护产品资料", "新增、编辑、停用产品及维护包装、图片和图纸。", "产品目录"),
    PermissionDefinition("rename_products", "迁移 BLD NO.", "迁移产品 BLD NO. 及其关联业务记录。", "产品目录"),
    PermissionDefinition("manage_product_options", "维护基础选项", "新增、翻译、合并、排序和停启用品牌、品名与状态。", "产品目录"),
    PermissionDefinition("manage_aliases", "添加目录号码", "需处理询价和查看目录，可将未命中号码追加为 OE 号或品牌号。", "产品目录",
                         requires=("generate_match", "view_products")),
    PermissionDefinition("generate_match", "处理询价", "运行号码或 Excel 匹配并下载匹配结果。", "询价、客户与报价"),
    PermissionDefinition(
        "view_customers",
        "查看客户信息",
        "查看客户档案、联系人、客户产品编码、客户产品图纸和客户资料文件。",
        "询价、客户与报价",
    ),
    PermissionDefinition("add_customers", "新增客户", "新增客户档案。", "询价、客户与报价"),
    PermissionDefinition(
        "edit_customers",
        "修正客户",
        "维护客户负责人、联系人、客户产品编码和图纸、客户资料文件，启用或停用客户；不含客户名称和编号变更。",
        "询价、客户与报价",
    ),
    PermissionDefinition(
        "change_customer_identity",
        "变更客户名称与编号",
        "变更客户名称和客户编号，并将名称同步到关联的报价历史。",
        "询价、客户与报价",
    ),
    PermissionDefinition(
        "delete_customers",
        "删除客户",
        "删除联系人、客户产品编码及其全部图纸版本，归档客户资料文件；客户主档保留停用历史。",
        "询价、客户与报价",
    ),
    PermissionDefinition(
        "view_customer_prices",
        "查看报价记录",
        "查看报价记录、报价金额及其关联的客户产品图纸版本。查看关联合同另需合同查看权限。",
        "询价、客户与报价",
    ),
    PermissionDefinition(
        "view_price_history", "查看历史报价汇总",
        "查看客户和产品的历史报价汇总及快捷查询。关闭后，有报价查看权限的账号仍能看到报价单内的金额。", "询价、客户与报价",
    ),
    PermissionDefinition(
        "add_customer_prices",
        "新增报价",
        "新增、导入报价并从询价结果写入报价；新增时可关联客户产品图纸版本。",
        "询价、客户与报价",
    ),
    PermissionDefinition(
        "edit_customer_prices",
        "修正报价",
        "修正已有报价、调整询价结果报价并维护报价行关联图纸。",
        "询价、客户与报价",
    ),
    PermissionDefinition("delete_customer_prices", "删除报价", "删除报价记录。", "询价、客户与报价"),
    PermissionDefinition("view_contracts", "查看合同", "查看采购、销售合同记录并下载合同文档。", "合同与生产"),
    PermissionDefinition("generate_contract", "生成合同", "生成采购、销售合同。", "合同与生产"),
    PermissionDefinition("generate_material_sheet", "生成生产料单", "查询并生成生产料单。", "合同与生产"),
    PermissionDefinition(
        "manage_material_items",
        "维护材料明细",
        "新增、编辑、停用材料明细，导入材料数据并上传、替换物料图纸。",
        "合同与生产",
    ),
    PermissionDefinition("view_material_drawings", "查看物料图纸", "查看、预览和下载物料图纸。", "合同与生产"),
    PermissionDefinition("manage_tube_items", "维护管件资料", "新增、编辑管件资料。", "合同与生产"),
    PermissionDefinition("view_development", "查看产品开发", "查看开发单、成品分支、组件、任务和工序。", "产品开发"),
    PermissionDefinition(
        "edit_development", "维护产品开发", "需有查看产品开发权限。维护开发单、组件、任务、供应商和工程文件，按负责人确认量产完成。",
        "产品开发", requires=("view_development",),
    ),
    PermissionDefinition(
        "view_development_files", "查看开发文件", "需有查看产品开发权限。查看开发图纸与工艺文件的修订历史、预览和下载。",
        "产品开发", requires=("view_development",),
    ),
    PermissionDefinition("view_costs", "查看成本列表（仅售价）", "可查询型号及其售价。", "成本核算"),
    PermissionDefinition(
        "view_cost_list_full", "查看完整成本列表", "需有仅售价列表权限，可查看成本列表中的全部汇总金额。", "成本核算",
        requires=("view_costs",),
    ),
    PermissionDefinition(
        "view_cost_details", "查看成本明细", "需有完整成本列表权限，可查看成本明细、修改记录、零件采购报价和管件成本。", "成本核算",
        requires=("view_costs", "view_cost_list_full"),
    ),
    PermissionDefinition(
        "manage_costs", "修改成本核算", "需有查看成本明细权限，可新建、修改、复制、更新成本单和维护冲压材料单价。成本类别管理和整账接入限管理员。", "成本核算",
        requires=("view_costs", "view_cost_list_full", "view_cost_details"),
    ),
    PermissionDefinition("manage_cost_parts", "维护零件与采购价", "需有查看成本明细权限。维护零件、零件类别和采购报价，选择已登记的供应商。", "成本核算",
                         requires=("view_costs", "view_cost_list_full", "view_cost_details")),
    PermissionDefinition("manage_cost_suppliers", "维护成本供应商", "需有查看成本明细权限。查看联系方式，新增、修改和删除成本供应商。", "成本核算",
                         requires=("view_costs", "view_cost_list_full", "view_cost_details")),
    PermissionDefinition("manage_tube_costs", "维护管件成本", "需有查看成本明细权限。修改单件成本和批量调整管材单价。", "成本核算",
                         requires=("view_costs", "view_cost_list_full", "view_cost_details")),
    PermissionDefinition(
        "sync_product_data",
        "业务数据同步",
        "跨设备同步的总开关。每类业务数据和图纸另查相应权限，混合包中任一类别缺少权限时整包不处理。",
        "数据管理",
    ),
)

PERMISSION_BY_KEY = {definition.key: definition for definition in PERMISSION_DEFINITIONS}
ALL_PERMISSION_KEYS = frozenset(PERMISSION_BY_KEY)
ASSIGNABLE_PERMISSION_KEYS = frozenset(
    definition.key for definition in PERMISSION_DEFINITIONS if definition.assignable
)
ADMIN_ONLY_PERMISSION_KEYS = ALL_PERMISSION_KEYS - ASSIGNABLE_PERMISSION_KEYS

LEGACY_ROLE_LABELS = {
    ADMIN_ROLE_KEY: "管理员",
    "editor": "编辑员",
    "user": "普通用户",
    "viewer": "只读用户",
}

LEGACY_ROLE_DESCRIPTIONS = {
    ADMIN_ROLE_KEY: "系统固定角色，始终拥有全部权限。",
    "editor": "维护产品和目录号码，并处理询价与生产料单。",
    "user": "处理询价并生成生产料单。",
    "viewer": "仅查看无需额外授权的业务资料。",
}

LEGACY_ROLE_PERMISSIONS = {
    ADMIN_ROLE_KEY: set(ALL_PERMISSION_KEYS),
    "editor": {
        "view_products",
        "view_product_drawings",
        "edit_products",
        "manage_aliases",
        "generate_match",
        "view_logs",
        "generate_material_sheet",
        "view_material_drawings",
    },
    "user": {
        "view_products",
        "view_product_drawings",
        "generate_match",
        "generate_material_sheet",
        "view_material_drawings",
    },
    "viewer": {"view_products", "view_product_drawings", "view_material_drawings"},
}


def permission_groups() -> tuple[tuple[str, tuple[PermissionDefinition, ...]], ...]:
    grouped: dict[str, list[PermissionDefinition]] = {}
    for definition in PERMISSION_DEFINITIONS:
        grouped.setdefault(definition.group, []).append(definition)
    return tuple((group, tuple(definitions)) for group, definitions in grouped.items())


def effective_permissions(
    role_key: str,
    role_permissions: set[str] | frozenset[str],
    overrides: dict[str, str] | None = None,
) -> frozenset[str]:
    if role_key == ADMIN_ROLE_KEY:
        return ALL_PERMISSION_KEYS
    overrides = overrides or {}
    allowed = {
        permission
        for permission in role_permissions
        if permission in ASSIGNABLE_PERMISSION_KEYS
    }
    allowed.update(
        permission
        for permission, effect in overrides.items()
        if effect == "allow" and permission in ASSIGNABLE_PERMISSION_KEYS
    )
    if "edit_catalog_prices" in allowed and overrides.get("edit_catalog_prices") != "deny":
        allowed.add("view_catalog_prices")
    allowed.difference_update(
        permission
        for permission, effect in overrides.items()
        if effect == "deny"
    )
    return frozenset(key for key in allowed if allowed.issuperset(PERMISSION_BY_KEY[key].requires))

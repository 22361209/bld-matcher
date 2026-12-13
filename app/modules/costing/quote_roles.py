"""Commercial scope of a saved cost line when pricing variants of one product."""
from __future__ import annotations

import re
from unicodedata import normalize

from .line_categories import CATEGORY_ROLES, group_of
from .line_identity import line_identity_changes


QUOTE_ROLES = {
    "weld": "焊接本体（材料及工费）",
    "ecoat": "本体表面处理（电泳等）",
    "assembly": "其余成品零件及装配（含球头、衬套）",
    "inner": "内包装及专用工费",
    "outer": "外包装及专用工费",
    "packing_shared": "任一包装都发生的工费",
    "packing_mixed": "未拆分的内外包装",
    "freight": "成品运费",
}

# Names can qualify a broadly labelled section in historical sheets. For
# example, an inner bag sometimes appears under the ball-joint section.
_BALL_CATEGORIES = {"球头", "球销", "球肖", "球座", "封板", "防尘罩", "球头总成"}
_WELD_CATEGORIES = {"焊接本体", "焊接组件", "焊接件", "冲压件", "冲压组件", "焊接工费", "冲压工费"}
_WELD_NAMES = {"主板", "副板", "加强板", "焊接管", "焊接工费", "冲压工费", "冲压制造费", "委外拉伸工费", "焊接工费委外"}
LEGACY_BUSHINGS = {"衬套", "胶套", "大衬套", "小衬套"}
_ASSEMBLY_CATEGORIES = {"装配", "成品装配", *LEGACY_BUSHINGS, "配件", "标准件", "紧固件"}
_COAT_NAMES = {"电泳", "电泳费", "电泳工费", "电泳加工费", "本体电泳", "电泳处理", "本体电泳费", "电泳加工"}
_OUTER_NAMES = {"外箱", "纸箱", "外箱分摊", "纸箱分摊"}
_INNER_NAMES = {"内袋", "内盒", "内箱", "内包装", "内衬", "内包装工费"}
PACKING_MATERIALS = ("包装袋", "打包带", "塑料袋", "泡沫", "木箱", "大箱", "纸盒", "气泡袋", "PE袋", "珍珠棉", "缠绕膜")
_PACKING_MATERIAL = re.compile("|".join(map(re.escape, PACKING_MATERIALS)), re.I)
_UNALLOCATED_PACKING = {"包装", "包装费", "包装合计", "包装总计", "包装工费", "包装制造费", "包装人工", "包装物料", "包装材料"}
_PACKING_SPEC = re.compile(r"\([^()]+\)|[0-9]+(?:[xX×*][0-9]+){1,2}(?:cm|mm)?|分摊")
_BOTH_PACKAGES = frozenset(("inner", "outer"))
_PACKING_LABOR = {"工费", "人工", "人工费", "加工费", "制造费", "公共工费", "共用工费"}
_OPTION_TERMS = {
    "包装(内外)": _BOTH_PACKAGES, "内外包装": _BOTH_PACKAGES, "内外箱": _BOTH_PACKAGES,
    **dict.fromkeys(("内包装", "内盒", "内箱", "内袋", "内衬"), ("inner",)),
    **dict.fromkeys(("外包装", "外箱", "纸箱"), ("outer",)),
    **dict.fromkeys(("成品运费", "运输费", "运费", "配送费", "物流费", "快递费", "邮费", "送货费"), ("freight",)),
    **dict.fromkeys(("本体表面处理", "表面处理", "电泳", "喷塑", "喷砂", "镀锌"), ("ecoat",)),
}
_OPTION_TERM = re.compile("|".join(map(re.escape, _OPTION_TERMS)))
_EXCLUDED_TERM = re.compile(rf"(?:不包含|不包括|不含|不带|未含)(?:{_OPTION_TERM.pattern}|{_PACKING_MATERIAL.pattern})", re.I)
_BUNDLE_WORDS = re.compile(r"(?:[+&/、,()（）]|及|和|与|含|包含|包括|带|费|合计|总计|费用|的)*")
_BODY_TERM = re.compile(r"主板|副板|加强板|球头|球销|球座|衬套|胶套|防尘罩|焊接管|焊接件|冲压件|本体|零件")
_COMBINED = re.compile(r"[+&/、,]|及|和|与|含|包括|带")
_BALL_TERM = re.compile("球头|球销|球肖|球座|球壳|防尘罩|封板")
_BUSHING_TERM = re.compile("衬套|胶套")
_FINAL_ASSEMBLY = re.compile("总装|成品装配")
_BODY_COMPONENT = re.compile("主板|副板|加强板|焊接管|焊接件|焊接组件|冲压件|本体")
_TOTAL = re.compile("合计|总计|合件|合价|打包价")
_CATEGORY_OPTION = {
    **{key: role for key, role in CATEGORY_ROLES.items() if role in ("inner", "outer", "freight", "ecoat")},
    "内包": "inner", "外包": "outer", "外箱": "outer", "纸箱": "outer",
    "运费": "freight", "运输费": "freight", "电泳": "ecoat",
}
_SHIPPING = {"运费", "运输费", "成品运费", "出货运费", "发货运费", "运费分摊"}
FREIGHT_WORDS = ("运费", "运输", "运杂", "配送", "货运", "转运", "提货", "快递", "物流", "邮费", "送货")
_DELIVERY = re.compile(r"(?:成品|出货|发货|客户)(?:运费|运输费|物流费|快递费|配送费|送货费)")
_BALL_INSTALL = re.compile(r"^(?:压装|安装|压入|装配|装|压)球头(?:总成)?(?:工费)?$")
_SURFACE = re.compile(r"电泳|镀锌|喷塑|喷砂|表面处理")


def _label(value):
    return "".join(normalize("NFKC", str(value or "")).split())


def quote_group(item: dict) -> str:
    """Resolve explicit legacy headings without changing the saved cost line."""
    group = group_of(item)
    if _label(group) not in LEGACY_BUSHINGS:
        return group
    # A conflicting component name makes an old heading insufficient to deduct.
    name = _label(item.get("name"))
    if _BALL_TERM.search(name) or _FINAL_ASSEMBLY.search(name):
        return group
    return "衬套组件"


def mixed_components(name: str, *, require_body: bool = False) -> bool:
    """Flag combined assemblies for review, never infer a deduction from text."""
    name = _label(name)
    ball, bushing = _BALL_TERM.search(name), _BUSHING_TERM.search(name)
    if ball and bushing and not require_body:
        return True
    # A single assembly can itself contain stamped or welded parts. A body
    # term alone in e.g. 衬套冲压焊接件 does not establish a combined price.
    other = _BODY_COMPONENT.search(name) or (not require_body and _FINAL_ASSEMBLY.search(name))
    return bool((ball or bushing) and other and (_COMBINED.search(name) or _TOTAL.search(name)))


def line_quote_role(item: dict) -> str | frozenset[str]:
    manual = item.get("quote_role")
    if manual in QUOTE_ROLES:
        return _BOTH_PACKAGES if manual == "packing_mixed" else manual
    name, category = _label(item.get("name")), _label(quote_group(item))
    category_role = CATEGORY_ROLES.get(category)
    mode = item.get("mode")
    # A total covering several optional charges cannot be assigned to just
    # the column it came from. Only a name made up of those charges and their
    # connectors can safely be dropped when all of them are omitted.
    original = name
    name = _EXCLUDED_TERM.sub("", name).replace("()", "")
    if name != original and name in _WELD_NAMES and category_role != "assembly":
        return "weld"
    terms = _OPTION_TERM.findall(name)
    options = frozenset(option for term in terms for option in _OPTION_TERMS[term])
    # A product together with even one optional charge cannot be apportioned by its section.
    material = _PACKING_MATERIAL.search(name)
    # Remove the full material name before looking for connectors (打包带 is
    # one material). Dimensions and specifications do not turn it into labour.
    charges = _PACKING_MATERIAL.sub("", name) if material else name
    remainder = _OPTION_TERM.sub("", charges)
    if ((options or material) and _COMBINED.search(charges) and not _BUNDLE_WORDS.fullmatch(remainder)
            or (options - {"ecoat"} or material or "包装" in name) and _BODY_TERM.search(remainder)):
        return "mixed_body"
    section = _CATEGORY_OPTION.get(category)
    if options and section and section not in options:
        return "unknown"
    if options - _BOTH_PACKAGES and (material or re.search("包装|打包", remainder)):
        return "unknown"
    if ((material or options & _BOTH_PACKAGES) and "freight" not in options
            and (any(word in name for word in FREIGHT_WORDS) or mode == "freight")):
        return "unknown"
    if material:
        if section and section not in _BOTH_PACKAGES:
            return "unknown"
        return section or "packing_unassigned"
    # 外包 can also mean subcontracting. Only apply a short heading when
    # the line itself supplies packaging evidence.
    if category in ("内包", "外包") and (name in _UNALLOCATED_PACKING or mode == "package"):
        return _CATEGORY_OPTION[category]
    # A named labour charge is shared only when explicitly assigned. Combined
    # materials and shipping totals still require the normal split checks.
    if (category_role == "packing_shared" and options <= _BOTH_PACKAGES
            and remainder.removeprefix("包装") in _PACKING_LABOR):
        return "packing_shared"
    if len(options) > 1:
        return options if _BUNDLE_WORDS.fullmatch(remainder) else "unknown"
    if (options and options <= _BOTH_PACKAGES
            and (remainder in {"费", "费用", "工费", "印刷费", "加工费"} or _PACKING_SPEC.fullmatch(remainder))):
        return next(iter(options))
    if name in _INNER_NAMES or category == "内包装":
        return "inner"
    if name in _OUTER_NAMES or line_identity_changes(item).get("name") == "纸箱":
        return "outer"
    if _DELIVERY.fullmatch(name) or (name in _SHIPPING and (not category or category in _SHIPPING)):
        return "freight"
    if name in _SHIPPING:
        # Older sheets sometimes have both a freight row inside 焊接组件
        # and a separate customer delivery row. Their scopes need confirmation.
        return "unknown"
    ball_section = category in _BALL_CATEGORIES or bool(re.fullmatch(r"球头[0-9]+", category))
    if ((ball_section or category in {"衬套组件", "球头组件"})
            and name.startswith(("本体", "控制臂本体", "焊接本体")) and _SURFACE.search(name)):
        return "unknown"
    if name in _COAT_NAMES:
        if ball_section or category in {"衬套组件", "球头组件"}:
            return "assembly"
        return "ecoat"
    if _BALL_INSTALL.fullmatch(name) or name in {"球头", "球头总成", "球销", "球座", "防尘罩"}:
        return "assembly"
    if category in _SHIPPING:
        # A charge for transport between processes is not customer delivery.
        upstream = ("委外", "来料", "采购", "进货", "原料", "原材料", "供应商", "电泳", "焊接", "转运", "提货")
        return "unknown" if any(word in name for word in upstream) else "freight"
    if mode == "freight":
        return "unknown" if name not in _SHIPPING else "freight"
    if category in {"外箱", "纸箱", "外包装"} or name == "外包装工费":
        return "outer"
    if name in _UNALLOCATED_PACKING or ("包装" in name and _TOTAL.search(name) and not options):
        return "packing_unassigned"
    if category_role == "packing_shared":
        return "unknown" if options or any(word in name for word in FREIGHT_WORDS) else "packing_shared"
    if category in {"包装", "包装工费"} or mode == "package":
        return "packing_unassigned"
    if any(word in name or word in category for word in FREIGHT_WORDS):
        return "unknown"
    if options & {"inner", "outer"} or "包装" in name:
        return "unknown"
    if category_role in ("assembly", "ecoat"):
        return category_role
    if ball_section:
        return "assembly"
    if _SURFACE.search(name) or category in {"表面处理", "表明处理", "电泳"}:
        return "unknown"
    if category in _WELD_CATEGORIES or name in _WELD_NAMES:
        return "weld"
    if category in _ASSEMBLY_CATEGORIES or name in {"衬套", "胶套"}:
        return "assembly"
    if category in {"安装", "安装工费"} or name in {"安装工费", "安装制造费"}:
        return "assembly"
    return "unknown"

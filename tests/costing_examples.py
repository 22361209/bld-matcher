"""Reviewed expectations in yuan. Never derive these values from the application."""
# Entries describe a business action, not a Python method or a required suite size.
# Changes here require the same review as changes to the underlying pricing rule.
EXAMPLES = {
    "本体10纸箱10装2同箱保留尺寸及换箱缺尺寸": ("5.65", "21.52", "5", "20.63"),
    # Whole-sheet cost, manufacturing cost and the arm's two-piece reference.
    "球头制造12.50加外箱1包装工费0.50运费2": ("16", "12.5", "25"),
    "只把运费改为3": ("17", "12.5", "25"),
    "球头交付全零": ("12.5", "12.5", "25"),
    "球头未列交付": ("12.5", "12.5", "25"),
    "球销10自身电泳4外箱1运费2": ("17", "14", "28"),
    "球销9加有制造来源的组件8": ("17", "17", "34"),
    "衬套制造13抵减0.5交付3.5": ("16", "12.5", "25"),
    "主板10外包装外购球座2.30改名后仍按外包装": ("12.3", "10", "16.92"),
    # Delivery charges, manufacturing cost and whole-sheet prices.
    "无编码暂估外箱1.20运费1.80搭配10元球销": ("13", "10", "17.88"),
    "共用包装工费1搭配10元球销": ("11", "10", "15.13"),
    "加强板10主板5总装2球头5的整件最低含税": ("22", "30.25"),
    "固定80加纸箱8装11只的最低含税": ("111", "0012", "40×30×20 cm", "11"),
    # Applied credit, net cost and minimum tax-inclusive price.
    "主板下料4.71净重3用量2原价5": ("5.84", "41.26", "56.74"),
    "主板下料4.71净重3用量2新价9": ("5.84", "78.94", "108.55"),
    "主板手动抵减0整件与制造价一致": ("0", "47.1", "47.1"),
    "制造95运费5整件最低含税与建议价": ("100", "137.5", "150"),
    "接入保留空值并按可计算行出价": ("137.5", "150", "150", "100", "137.5", "150"),
    "组件含交付13.60引用12.50父单交付一次": ("13.6", "12.5", "13.6"),
    "仅表面处理5可供父单取价": ("5", "10", "13.75"),
    "仅运费5按已录金额出最低价": ("ready", "6.88", "150"),
    "历史核定只留档并按明细同步": ("110", "100", "137.5", "137.5"),
    # The same code may legitimately denote three independently selected sources.
    "同码外购管件自制各7元三件": ("21", "21", "21"),
    "同码三种来源暂估5": ("5", "5", "5"),
    "同码三种来源暂估0": ("0", "0", "0"),
    "解除暂估恢复原来源": ("21", "21", "21"),
    "同码三种来源分别更新为8元9元10元": ("24", "27", "30"),
    # Preview and write must stop on the same invalid dependency.
    "子单2元三件后反向引用五件": ("6", "cost_source", "cost_source", 1),
    "制造类别改名停用后重新取重": ("3.56", "27.84", "38.28"),
    "父单沿用共同版本而子单后续分叉": (1, 1, "11", "10"),
    "复制无原价的组件和管件暂估": ("7", "7"),
    "目录数字格与纯文本价格": ("1234.56", "12.5", 0),
    "业务包非法金额不入库": (0, 0, "12.345", "8.12345"),
}


def check_sample(case, label, *values):
    """Record evidence only after comparing the real workflow with its reviewed result."""
    case.assertEqual(values, EXAMPLES[label], label)
    if not hasattr(case, "verified_samples"):
        case.verified_samples = set()
    case.verified_samples.add(label)

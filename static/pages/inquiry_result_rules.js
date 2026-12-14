// Keep all input digits. The numerator is expressed in cents, with no tolerance.
const parseCents = (text) => {
  const match = /^([+-]?)([0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:e([+-]?[0-9]+))?$/i.exec(text);
  if (!match) return null;
  const [whole, fraction = ""] = match[2].split(".");
  const digits = (whole + fraction).replace(/^0+/, "");
  if (!digits) return { numerator: 0n, denominator: 1n };
  const scale = fraction.length - Number(match[3] ?? 0);
  if (digits.length > 2048 || Math.abs(scale) > 2048) return null;
  const coefficient = BigInt(digits) * (match[1] === "-" ? -100n : 100n);
  return {
    numerator: coefficient * 10n ** BigInt(Math.max(0, -scale)),
    denominator: 10n ** BigInt(Math.max(0, scale)),
  };
};

const formatCents = (cents) => `${cents / 100n}.${String(cents % 100n).padStart(2, "0")}`;

export const formatCatalogPrice = (price) => {
  const ratio = parseCents(String(price).trim());
  if (!ratio || ratio.numerator < 0n) return "";
  const { numerator, denominator } = ratio;
  return formatCents((numerator + denominator / 2n) / denominator);
};

export const validateInquiryPrice = (rawValue, { allowBlank = false } = {}) => {
  const text = String(rawValue ?? "").trim();
  if (!text) {
    return allowBlank
      ? { valid: true, normalized: "", error: "" }
      : { valid: false, normalized: "", error: "请填写本次报价含税单价。" };
  }
  const ratio = parseCents(text);
  if (!ratio) {
    return { valid: false, normalized: "", error: "含税单价必须是有效数字。" };
  }
  const { numerator, denominator } = ratio;
  if (numerator < 0n || numerator > 9999999999n * denominator) {
    return {
      valid: false,
      normalized: "",
      error: "含税单价必须在 0 到 99999999.99 之间。",
    };
  }
  if (numerator % denominator !== 0n) {
    return { valid: false, normalized: "", error: "含税单价最多保留两位小数。" };
  }
  return { valid: true, normalized: formatCents(numerator / denominator), error: "" };
};

export const inquiryPriceAdjustment = (rawValue, catalogPrice, { allowBlank = false } = {}) => {
  const validation = validateInquiryPrice(rawValue, { allowBlank });
  if (!validation.valid) return { ...validation, override: undefined };
  if (!validation.normalized) return { ...validation, override: null };
  const catalogText = String(catalogPrice ?? "").trim();
  if (!catalogText) return { ...validation, override: validation.normalized };
  // A legacy price may have fractions of a cent. Keep the unrounded source
  // for conversion when the displayed tax-inclusive price was not changed.
  const override = formatCatalogPrice(catalogText) === validation.normalized
    ? null
    : validation.normalized;
  return { ...validation, override };
};

export const createInquiryRequestGate = () => {
  let sequence = 0;
  return {
    begin: () => ++sequence,
    invalidate: () => ++sequence,
    isCurrent: (candidate) => candidate === sequence,
  };
};

export const createInquiryInitializationGate = () => {
  const initializedRoots = new WeakSet();
  return {
    claim(root) {
      if ((typeof root !== "object" && typeof root !== "function") || root === null) return false;
      if (initializedRoots.has(root)) return false;
      initializedRoots.add(root);
      return true;
    },
  };
};

export const inquiryProductDisplay = (product = {}) => {
  const bldNo = String(product.bld_no || "").trim();
  const item = String(product.item || "").trim();
  const status = String(product.product_status || "").trim() || "产品状态未填写";
  const price = product.price_cny === null || product.price_cny === undefined || product.price_cny === ""
    ? "目录含税价未填写"
    : `目录含税价 ¥${formatCatalogPrice(product.price_cny)}`;
  return { bldNo, item, status, price };
};

export const inquiryTargetAdjustment = (targetBldNo, defaultBldNo) => {
  const target = String(targetBldNo || "").trim();
  const original = String(defaultBldNo || "").trim();
  if (!target || target.toUpperCase() === original.toUpperCase()) return null;
  return target;
};

export const inquiryBldSelectionState = (rawValue, currentBldNo, { confirmed = true } = {}) => {
  const value = String(rawValue || "").trim();
  const current = String(currentBldNo || "").trim();
  const valid = Boolean(confirmed && value && current && value.toUpperCase() === current.toUpperCase());
  return {
    valid,
    error: valid ? "" : "请从启用产品候选中选择 BLD NO.。",
  };
};

export const rankInquiryProducts = (products, rawQuery) => {
  const query = String(rawQuery || "").trim().toUpperCase();
  const score = (product) => {
    const bldNo = String(product?.bld_no || "").trim().toUpperCase();
    if (!query || !bldNo) return 3;
    if (bldNo === query) return 0;
    if (bldNo.startsWith(query)) return 1;
    if (bldNo.includes(query)) return 2;
    return 3;
  };
  return (Array.isArray(products) ? products : [])
    .map((product, index) => ({ product, index, score: score(product) }))
    .sort((left, right) => left.score - right.score || left.index - right.index)
    .map(({ product }) => product);
};

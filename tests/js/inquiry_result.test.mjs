import assert from "node:assert/strict";
import test from "node:test";

import {
  clearQuoteCustomerValidity,
  createInquiryInitializationGate,
  createInquiryRequestGate,
  findInquiryOption,
  inquiryAttachmentFilename,
  inquiryBldSelectionState,
  inquiryImageGallery,
  inquiryPriceAdjustment,
  inquiryProductDisplay,
  inquiryTargetAdjustment,
  parseInquiryRowOptions,
  rankInquiryProducts,
  validateInquiryPrice,
} from "../../static/pages/inquiry_result.js";

test("page initialization roots can only be claimed once", () => {
  const gate = createInquiryInitializationGate();
  const firstRoot = {};
  const secondRoot = {};
  assert.equal(gate.claim(firstRoot), true);
  assert.equal(gate.claim(firstRoot), false);
  assert.equal(gate.claim(secondRoot), true);
  assert.equal(gate.claim(null), false);
});

test("inquiry prices reject touched blanks, out-of-range values, and fractional cents", () => {
  assert.equal(validateInquiryPrice("").valid, false);
  assert.deepEqual(validateInquiryPrice("", { allowBlank: true }), {
    valid: true,
    normalized: "",
    error: "",
  });
  assert.equal(validateInquiryPrice("100000000").valid, false);
  assert.equal(validateInquiryPrice("80.001").valid, false);
  assert.deepEqual(validateInquiryPrice(" 80.5 "), {
    valid: true,
    normalized: "80.50",
    error: "",
  });
});

test("fractional cents have no tolerance even beyond binary float precision", () => {
  for (const text of ["80.0000000001", "1.00000000000000000001", "99999999.990000000001", "1e-99999"]) {
    assert.equal(validateInquiryPrice(text).valid, false);
  }
  assert.equal(validateInquiryPrice("99999999.990000").normalized, "99999999.99");
  assert.equal(validateInquiryPrice("1e-2").normalized, "0.01");
  assert.equal(inquiryPriceAdjustment("2.67", "2.67499999999999999999").override, null);
});

test("zero remains an explicit override when the catalog price is missing or nonzero", () => {
  assert.equal(inquiryPriceAdjustment("0", "").override, "0.00");
  assert.equal(inquiryPriceAdjustment("0.00", "58").override, "0.00");
  assert.equal(inquiryPriceAdjustment("58", "58.00").override, null);
  assert.equal(inquiryPriceAdjustment("", "", { allowBlank: true }).override, null);
});

test("a legacy price rounded for display is not an implicit quotation override", () => {
  assert.equal(inquiryPriceAdjustment("2.68", "2.675").override, null);
  assert.equal(inquiryPriceAdjustment("2.67", "2.675").override, "2.67");
  assert.equal(inquiryProductDisplay({ price_cny: 2.675 }).price, "目录含税价 ¥2.68");
});

test("stale product searches cannot replace the latest request", () => {
  const gate = createInquiryRequestGate();
  const first = gate.begin();
  const second = gate.begin();
  assert.equal(gate.isCurrent(first), false);
  assert.equal(gate.isCurrent(second), true);
  gate.invalidate();
  assert.equal(gate.isCurrent(second), false);
});

test("product candidates expose the status and catalog price needed to distinguish variants", () => {
  assert.deepEqual(
    inquiryProductDisplay({
      bld_no: "K8053LA",
      item: "Front Left Lower Control Arm",
      product_status: "2个衬套1个球头",
      price_cny: 80,
    }),
    {
      bldNo: "K8053LA",
      item: "Front Left Lower Control Arm",
      status: "2个衬套1个球头",
      price: "目录含税价 ¥80.00",
    },
  );
  assert.equal(inquiryProductDisplay({ bld_no: "X" }).price, "目录含税价未填写");
});

test("selecting the original product does not create a false product adjustment", () => {
  assert.equal(inquiryTargetAdjustment("K8053LB", "K8053LB"), null);
  assert.equal(inquiryTargetAdjustment(" k8053lb ", "K8053LB"), null);
  assert.equal(inquiryTargetAdjustment("K8053LA", "K8053LB"), "K8053LA");
});

test("BLD free text remains invalid until it matches the last selected catalog product", () => {
  assert.deepEqual(inquiryBldSelectionState(" k8053lb ", "K8053LB"), {
    valid: true,
    error: "",
  });
  assert.deepEqual(inquiryBldSelectionState("K8053LA", "K8053LB"), {
    valid: false,
    error: "请从启用产品候选中选择 BLD NO.。",
  });
  assert.equal(inquiryBldSelectionState("", "K8053LB").valid, false);
});

test("BLD candidates rank exact then prefix then contains matches without losing stable order", () => {
  const products = [
    { bld_no: "X-K8053L" },
    { bld_no: "K8053LA" },
    { bld_no: "K8053L" },
    { bld_no: "K8053LB" },
  ];
  assert.deepEqual(
    rankInquiryProducts(products, " k8053l ").map((product) => product.bld_no),
    ["K8053L", "K8053LA", "K8053LB", "X-K8053L"],
  );
});

test("image galleries accept arrays and reject malformed serialized values", () => {
  const gallery = [{ url: "/static/product.jpg", thumb: "/static/product-thumb.jpg" }];
  assert.equal(inquiryImageGallery(gallery), gallery);
  assert.deepEqual(inquiryImageGallery(JSON.stringify(gallery)), gallery);
  assert.deepEqual(inquiryImageGallery("not-json"), []);
  assert.deepEqual(inquiryImageGallery('{"url":"not-an-array"}'), []);
});

test("row option payloads parse safely and match BLD numbers case-insensitively", () => {
  const row = { dataset: { conflictCandidates: '[{"bld_no":"K8053LA"},{"bld_no":"K9999A"}]' } };
  const options = parseInquiryRowOptions(row, "conflictCandidates");
  assert.equal(options.length, 2);
  assert.equal(findInquiryOption(options, " k9999a ").bld_no, "K9999A");
  assert.equal(findInquiryOption(options, ""), null);
  assert.equal(findInquiryOption(options, "K8053LB"), null);
  assert.deepEqual(parseInquiryRowOptions({ dataset: {} }, "conflictCandidates"), []);
  assert.deepEqual(parseInquiryRowOptions({ dataset: { variantOptions: "not-json" } }, "variantOptions"), []);
  assert.deepEqual(parseInquiryRowOptions({ dataset: { variantOptions: '{"bld_no":"K1"}' } }, "variantOptions"), []);
});

test("quote attachment download rejects redirects and non-Excel responses", () => {  const response = (disposition, { ok = true, redirected = false } = {}) => ({
    ok,
    redirected,
    headers: { get: (name) => (name === "Content-Disposition" ? disposition : "") },
  });
  const encoded = "attachment; filename*=UTF-8''%E6%8A%A5%E4%BB%B7%E7%BB%93%E6%9E%9C.xlsx";

  assert.equal(inquiryAttachmentFilename(response(encoded)), "报价结果.xlsx");
  assert.equal(inquiryAttachmentFilename(response(encoded, { redirected: true })), null);
  assert.equal(inquiryAttachmentFilename(response("text/html")), null);
  assert.equal(inquiryAttachmentFilename(response("attachment; filename=error.html")), null);
});

test("download-only flow can clear a stale quote-customer validation error", () => {
  const messages = [];
  clearQuoteCustomerValidity({ setCustomValidity: (message) => messages.push(message) });
  assert.deepEqual(messages, [""]);
});

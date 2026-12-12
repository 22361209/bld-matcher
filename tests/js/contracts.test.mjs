import assert from "node:assert/strict";
import test from "node:test";

import { contractPreview } from "../../static/pages/contracts.js";

test("preview rounds half cents up per line and strips only insignificant price zeros", () => {
  const preview = contractPreview([
    { quantity: "2", unitPrice: "0.002500" },
    { quantity: "0.5", unitPrice: "2.0100" },
    { quantity: "1", unitPrice: "0.0000" },
    { quantity: "", unitPrice: "" },
  ]);
  assert.deepEqual(preview.lines.map((item) => item.unitPrice), ["0.0025", "2.01", "0", ""]);
  assert.deepEqual(preview.lines.map((item) => item.amount), ["0.01", "1.01", "0.00", ""]);
  assert.equal(preview.quantity, "3.5");
  assert.equal(preview.amount, "1.02");
  assert.equal(preview.upper, "壹元零贰分");
});

test("preview preserves large amounts, zero separators and foreign currencies", () => {
  const preview = contractPreview([
    { quantity: "1", unitPrice: "100,010,001.06" },
  ]);
  assert.equal(preview.upper, "壹亿零壹万零壹元零陆分");
  const foreign = contractPreview([
    { quantity: "1000", unitPrice: "999999999999.9999" },
  ], "USD");
  assert.equal(foreign.amount, "999,999,999,999,999.90");
  assert.equal(foreign.upper, "");
});

test("invalid or excessive prices cannot be silently included in a partial total", () => {
  for (const value of ["0.00001", "1e-5", "1.00001", "1.5x", "Infinity", "-1"]) {
    const preview = contractPreview([
      { quantity: "1", unitPrice: "1" },
      { quantity: "1", unitPrice: value },
    ]);
    assert.equal(preview.lines[1].unitPrice, value);
    assert.ok(preview.lines[1].priceError);
    assert.equal(preview.amount, "");
    assert.equal(preview.upper, "");
  }
  const overflow = contractPreview([
    { quantity: "1e7", unitPrice: "50000000" },
    { quantity: "1e7", unitPrice: "50000000" },
  ]);
  assert.match(overflow.lines[1].quantityError, /合计金额数值过大/);
  assert.equal(overflow.amount, "");
});

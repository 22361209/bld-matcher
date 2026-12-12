import test from "node:test";
import assert from "node:assert/strict";
import { setupCatalogControlChanges } from "../../static/pages/catalog_controls.js";

import {
  createProductCatalogRequestGate,
  productCatalogFragmentUrl,
  productCatalogHistoryUrl,
  productCatalogMutationUrl,
  productCatalogRequiresFullNavigation,
  productCatalogState,
} from "../../static/pages/product_catalog_navigation.js";

test("switching languages clears translated item choices before submitting the next search", () => {
  let change;
  let submitted;
  const selected = new Set(["左控制臂", "右控制臂"]);
  const form = {
    querySelectorAll(selector) {
      if (selector === "[data-catalog-language]") {
        return [{ addEventListener(event, run) { assert.equal(event, "change"); change = run; } }];
      }
      assert.equal(selector, "[data-products-filter-param][name='item']");
      return Array.from(selected, (value) => ({ remove: () => selected.delete(value) }));
    },
    requestSubmit() { submitted = [...selected]; },
  };
  setupCatalogControlChanges(form);
  change();
  assert.deepEqual(submitted, []);
});

test("fragment requests preserve repeated filters and drop the hash", () => {
  assert.equal(
    productCatalogFragmentUrl(
      "/products/fragment",
      "http://127.0.0.1:5055/products?brand=HONDA&brand=TOYOTA&page=2#products-results"
    ),
    "http://127.0.0.1:5055/products/fragment?brand=HONDA&brand=TOYOTA&page=2"
  );
});

test("fragment requests resolve server-provided relative catalog URLs", () => {
  assert.equal(
    productCatalogFragmentUrl(
      "/products/fragment",
      "/products?bld=K-CODEX-INLINE-ACCEPT#products-results",
      "http://localhost:5071/products?bld=K6001B"
    ),
    "http://localhost:5071/products/fragment?bld=K-CODEX-INLINE-ACCEPT"
  );
});

test("catalog state preserves blank and repeated filters", () => {
  assert.deepEqual(
    productCatalogState(
      "http://127.0.0.1:5055/products?bld=K8&status=all&brand=&brand=HONDA&item=Arm&page=3"
    ),
    {
      bld: "K8",
      oe: "",
      status: "all",
      language: "en",
      visibility: "all",
      page: 3,
      filters: { brand: ["", "HONDA"], item: ["Arm"], product_status: [] },
    }
  );
});

test("history URLs keep query state and normalize the results hash", () => {
  assert.equal(
    productCatalogHistoryUrl("http://127.0.0.1:5055/products?oe=54500#old"),
    "/products?oe=54500#products-results"
  );
});

test("creating a product keeps the chosen catalog language and management scope", () => {
  for (const visibility of ["all", "visible", "neither"]) {
    assert.equal(
      productCatalogMutationUrl(
        "/products?bld=NEW-PRODUCT",
        `http://127.0.0.1:5055/products?lang=zh&visibility=${visibility}&bld=OLD-PRODUCT`
      ),
      "http://127.0.0.1:5055/products?bld=NEW-PRODUCT&lang=zh&visibility=all"
    );
  }
});

test("brand preview state uses full navigation while ordinary catalog state stays inline", () => {
  const ordinary = "http://127.0.0.1:5055/products?brand=HONDA#products-results";
  const preview = "http://127.0.0.1:5055/products?brand=HONDA&brand_preview=1#products-results";
  const nextPage = "http://127.0.0.1:5055/products?brand=HONDA&page=2#products-results";

  assert.equal(productCatalogRequiresFullNavigation(ordinary, nextPage, false, true), false);
  assert.equal(productCatalogRequiresFullNavigation(ordinary, preview, false, true), true);
  assert.equal(productCatalogRequiresFullNavigation(preview, nextPage, false, true), true);
  assert.equal(productCatalogRequiresFullNavigation(nextPage, nextPage, true, true), true);
  assert.equal(productCatalogRequiresFullNavigation(preview, nextPage, false, false), false);
});

test("request generations reject stale responses", () => {
  const gate = createProductCatalogRequestGate();
  const first = gate.begin();
  const second = gate.begin();
  assert.equal(gate.isCurrent(first), false);
  assert.equal(gate.isCurrent(second), true);
});

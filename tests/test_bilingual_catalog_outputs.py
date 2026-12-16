from decimal import Decimal
from io import BytesIO
from pathlib import Path

from tests.test_web_inquiry_headerless import FormFields, exported_rows, source_workbook
from tests.web_app_test_base import WebAppTestBase


class BilingualCatalogOutputsTest(WebAppTestBase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from app.modules.products.factory import get_product_service
        from app.modules.products.option_labels import Option
        from app.modules.products.option_transfer import apply_option_rows
        from app.modules.products.persistence import upsert_product

        cls.products = get_product_service()
        with cls.web.connect(cls.web.DB_PATH) as connection:
            for index, status in enumerate(("2个衬套1个球头", "2 衬套 1球头")):
                upsert_product(connection, {
                    "bld_no": ("K9284LA", "K9284LB")[index],
                    "series": "PEUGEOT\nHONDA\nOLDHONDA" if not index else "OLDHONDA",
                    "item": "Test Arm", "item_zh": "历史译名", "product_status": status,
                    "oe_no_1": ("3521.23", "OE-9284")[index], "price_cny": 20,
                    "catalog_visible_zh": int(not index),
                }, actor="test")
            connection.commit()
        cls.before = cls.products.catalog()
        # Simulate changes made in another worker without calling invalidate_catalog().
        with cls.web.connect(cls.web.DB_PATH) as connection:
            options = [
                Option(0, "brand", "PEUGEOT", "LION", "狮牌"),
                Option(0, "brand", "HONDA", "HONDA", "本田"),
                Option(0, "brand", "OLDHONDA", "OLDHONDA", "旧本田", active=False, merged_into="HONDA"),
                Option(0, "item", "Test Arm", "New Arm", "新控制臂", confirmed=True),
                Option(0, "product_status", "2衬套1球头", "Twin bushes assembly", "双衬套总成", active=False),
            ]
            apply_option_rows(connection, [option.portable() for option in options])
            connection.commit()

    def test_only_component_lists_are_wrapped_in_exported_statuses(self):
        from app.modules.products.option_labels import Option, OptionLabels

        labels = OptionLabels([
            Option(0, "product_status", "2衬套1球头", "2 bushings 1 ball joint", "2个衬套 1个球头"),
            Option(0, "product_status", "定制", "With 2 bushings and a pad", "含2个衬套的总成"),
        ])
        for source in ("2个衬套1个球头", "2 衬套 1 球头"):
            self.assertEqual(labels.status(source, "zh"), "2个衬套\n1个球头")
            self.assertEqual(labels.status(source, "en"), "2 bushings\n1 ball joint")
        for multiline in (True, False):
            self.assertEqual(labels.status("定制", "zh", multiline=multiline), "含2个衬套的总成")
            self.assertEqual(labels.status("定制", "en", multiline=multiline), "With 2 bushings and a pad")

    def test_filter_values_and_counts_follow_labels_while_matching_uses_keys(self):
        catalog = self.products.catalog()
        self.assertIsNot(catalog, self.before)
        self.assertEqual(catalog.match("", "352123").row["BLD NO."], "K9284LA")
        self.assertEqual(catalog.bld_row("K9284LA")["ITEM"], "Test Arm")
        filters = {"bld": "K9284", "brand": "HONDA", "product_status": "2衬套1球头",
                   "lang": "zh", "item": "新控制臂"}
        result = self.products.search(filters)
        self.assertEqual(result.total, 2)
        first = result.records[0]
        self.assertEqual(first.display_series, "狮牌\n本田")
        self.assertEqual(first.display_item, "新控制臂")
        self.assertEqual(first.display_status, "双衬套总成")
        self.assertEqual(first.web_payload()["item"], "Test Arm")
        options = self.products.filter_options(filters)
        self.assertEqual({entry.label: entry.count for entry in options.brand}, {"本田": 2, "狮牌": 1})
        self.assertEqual([(entry.label, entry.count) for entry in options.product_status], [("双衬套总成", 2)])
        for query in ("双衬套总成", "Twin bushes", "新控制臂", "New Arm", "本田"):
            self.assertEqual(self.products.search({"q": query}).total, 2, query)
        self.assertEqual(self.products.search({"q": "未登记译名"}).total, 0)
        self.assertEqual(self.products.search({"series": "狮牌", "bld": "K9284"}).total, 1)
        self.login()
        selection = self.client.get("/products/lookup?q=K9284LA&details=1").get_json()[0]
        self.assertEqual((selection["series"], selection["item"], selection["product_status"]),
                         ("LION\nHONDA", "New Arm", "双衬套总成"))
        page = self.client.get("/products/fragment", query_string=filters)
        self.assertEqual(page.status_code, 200)
        for label in ("新控制臂", "狮牌", "双衬套总成"):
            self.assertIn(label, page.text)

    def test_catalog_exports_use_selected_language_and_source_keeps_keys(self):
        for layout in ("brand", "bld"):
            for language in ("en", "zh"):
                path = self.root / f"{layout}-{language}.xlsx"
                count = self.products.export_catalog(
                    path, filters={"lang": "zh", "item": "新控制臂"}, export_format=layout,
                    language=language, actor="test", include_price=False,
                )
                self.assertEqual(count, 1 if language == "zh" else 2)
                headers, *data = exported_rows(path.read_bytes(), ".xlsx")["产品目录"]
                row = next(dict(zip(headers, values)) for values in data if "K9284LA" in values)
                if language == "zh":
                    self.assertEqual(row["品牌"], "狮牌\n本田")
                    self.assertEqual(row["中文产品名称"], "新控制臂")
                    self.assertEqual(row["产品状态"], "双衬套总成")
                else:
                    self.assertEqual(row["SERIES" if layout == "brand" else "Brand"], "LION\nHONDA")
                    self.assertEqual(row["ITEM"], "New Arm")
                    self.assertEqual(row["Product Status"], "Twin bushes assembly")
        source = self.root / "restore.xlsx"
        with self.products.unit_of_work_factory() as unit:
            unit.repository.export_catalog_source(source)
        headers, *data = exported_rows(source.read_bytes(), ".xlsx")["产品目录"]
        row = next(dict(zip(headers, values)) for values in data if "K9284LA" in values)
        self.assertIn("Test Arm", row.values())
        self.assertIn("PEUGEOT\nHONDA\nOLDHONDA", row.values())

    def test_uploaded_workbooks_use_the_same_status_for_both_legacy_spellings(self):
        from app.excel_io import generate_excel_with_bld

        for suffix in (".xlsx", ".xls"):
            source = self.root / f"客户{suffix}"
            source.write_bytes(source_workbook(suffix, {
                "询价": [("OE号", "客户说明"), ("K9284LA", "客户原文"), ("K9284LB", "客户原文")],
            }))
            for mode in ("tax", "net", "usd", "none"):
                path = self.root / f"download-{mode}{suffix}"
                generate_excel_with_bld(source, path, self.products.catalog(), match_column=0,
                                        price_mode=mode, exchange_rate=Decimal("7.2"))
                _, *data = exported_rows(path.read_bytes(), suffix)["询价"]
                self.assertEqual(len(data), 2)
                for row in data:
                    self.assertEqual(row[1], "客户原文")
                    if mode == "none":
                        self.assertNotIn("双衬套总成", row)
                    else:
                        self.assertIn("Twin bushes assembly" if mode == "usd" else "双衬套总成", row)

    def test_inquiry_page_and_internal_api_use_current_labels(self):
        self.login()
        content = source_workbook(".xlsx", {"询价": [("OE号",), ("K9284LA",)]})
        response = self.client.post("/match", data={"inquiry": (BytesIO(content), "source.xlsx")})
        form = FormFields(response.text).forms["/match/column"]
        page = self.client.post("/match/column", data={**form, "match_columns": ["0"]})
        self.assertIn('data-default-status="双衬套总成"', page.text)
        token = self.create_internal_api_token(scopes=["inquiries:run"])
        for mode, status, name in (("usd", "Twin bushes assembly", "New Arm"), ("tax", "双衬套总成", "新控制臂")):
            response = self.client.post(
                "/api/internal/inquiry/numbers",
                json={"numbers": ["9284"], "price_mode": mode, "exchange_rate": "7.2",
                      "source_name": "双语号码", "export": True},
                headers={"Authorization": f"Bearer {token}"},
            )
            self.assertEqual(response.status_code, 200, response.text)
            payload = response.get_json()
            self.assertEqual(payload["matched_count"], 2)
            for row in payload["rows"]:
                self.assertEqual(row["product_status"], status)
                self.assertEqual(row["product"]["item"], "New Arm")
                self.assertFalse(any(key.startswith("display_") for key in row))
            path = Path(payload["output_path"])
            _, *data = exported_rows(path.read_bytes(), ".xlsx")["OpenClaw号码"]
            self.assertEqual([(row[3], row[5]) for row in data], [(status, name)] * 2)

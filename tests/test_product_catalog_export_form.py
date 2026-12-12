from __future__ import annotations

import io
import unittest
from html.parser import HTMLParser

from openpyxl import load_workbook
from werkzeug.datastructures import MultiDict

from tests.web_app_test_base import WebAppTestBase


class ExportFormParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.action = ""
        self.fields: list[tuple[str, str]] = []
        self._inside_export_form = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "form":
            action = attributes.get("action") or ""
            self._inside_export_form = action.endswith("/products/export")
            if self._inside_export_form:
                self.action = action
            return
        if tag != "input" or not self._inside_export_form:
            return
        name = attributes.get("name")
        if name:
            self.fields.append((name, attributes.get("value") or ""))

    def handle_endtag(self, tag: str) -> None:
        if tag == "form" and self._inside_export_form:
            self._inside_export_form = False


class ProductCatalogExportFormTest(WebAppTestBase):
    def test_chinese_item_counts_and_selection_follow_the_page_in_both_export_languages(self) -> None:
        from app.modules.products.factory import get_product_service

        service = get_product_service()
        for code, en, zh in (
            ("L", "Control Arm", "左控制臂"), ("R", "Control Arm", "右控制臂"),
            ("R2", "Right Arm", "右控制臂"), ("B", "Control Arm", ""),
        ):
            service.save({"bld_no": f"K7432-{code}", "item": en, "item_zh": zh, "series": code}, actor="test")
        filters = {"bld": "K7432-", "language": "zh"}
        options = service.filter_options(filters)
        self.assertEqual({option.value: option.count for option in options.item},
                         {"左控制臂": 1, "右控制臂": 2, "": 1})
        self.assertEqual({option.value for option in service.filter_options({**filters, "item": "右控制臂"}).brand},
                         {"R", "R2"})
        self.assertEqual(service.search({**filters, "item": ""}).total, 1)
        self.assertEqual(service.search({**filters, "language": "en", "item": "Control Arm"}).total, 3)
        self.client.post("/login", data={"username": "007", "password": "test-admin-pw", "next": "/"})
        page = self.client.get("/products", query_string={"bld": "K7432-", "lang": "zh", "item": "右控制臂"})
        html = page.get_data(as_text=True)
        self.assertIn("K7432-R2", html)
        self.assertNotIn("K7432-L", html)
        parser = ExportFormParser()
        parser.feed(html)
        for language in ("zh", "en"):
            form = MultiDict(parser.fields)
            form["export_language"] = language
            response = self.client.post(parser.action, data=form)
            self.assertEqual(response.status_code, 200)
            workbook = load_workbook(io.BytesIO(response.data), read_only=True, data_only=True)
            try:
                self.assertEqual([row[0] for row in workbook.worksheets[0].iter_rows(min_row=2, values_only=True)],
                                 ["K7432-R", "K7432-R2"])
            finally:
                workbook.close()
                response.close()

    def test_rendered_export_form_submits_current_multiselect_filters(self) -> None:
        from app.modules.products.persistence import upsert_product

        fixtures = (
            ("K-FORM-001", "FORM-A", "Rendered Form Arm", "1个衬套"),
            ("K-FORM-002", "FORM-B", "Rendered Form Arm", "1 个衬套"),
            ("K-FORM-003", "FORM-C", "Rendered Form Arm", "1个衬套"),
            ("K-FORM-004", "FORM-A", "Different Arm", "1个衬套"),
        )
        with self.web.connect(self.web.DB_PATH) as connection:
            for bld_no, series, item, product_status in fixtures:
                upsert_product(
                    connection,
                    {
                        "bld_no": bld_no,
                        "series": series,
                        "item": item,
                        "product_status": product_status,
                        "active": "1",
                    },
                    actor="catalog-export-form-test",
                )

        login = self.client.post(
            "/login",
            data={"username": "007", "password": "test-admin-pw", "next": "/"},
            follow_redirects=False,
        )
        self.assertEqual(login.status_code, 302)

        page = self.client.get(
            "/products",
            query_string={
                "bld": "K-FORM-",
                "brand": ["FORM-A", "FORM-B"],
                "item": ["Rendered Form Arm"],
                "product_status": ["1衬套"],
                "status": "active",
            },
        )
        self.assertEqual(page.status_code, 200)

        parser = ExportFormParser()
        parser.feed(page.get_data(as_text=True))
        form_data = MultiDict(parser.fields)

        self.assertEqual(parser.action, "/products/export")
        self.assertEqual(form_data.get("bld"), "K-FORM-")
        self.assertEqual(form_data.get("oe"), "")
        self.assertEqual(form_data.get("status"), "active")
        self.assertEqual(form_data.getlist("brand"), ["FORM-A", "FORM-B"])
        self.assertEqual(form_data.getlist("item"), ["Rendered Form Arm"])
        self.assertEqual(form_data.getlist("product_status"), ["1衬套"])

        form_data.setlist("export_format", ["bld"])
        exported_response = self.client.post(parser.action, data=form_data)
        self.assertEqual(exported_response.status_code, 200)

        workbook = load_workbook(io.BytesIO(exported_response.data), read_only=True, data_only=True)
        try:
            sheet = workbook["产品目录"]
            exported_bld_numbers = [row[0] for row in sheet.iter_rows(min_row=2, values_only=True)]
        finally:
            workbook.close()
            exported_response.close()

        self.assertEqual(exported_bld_numbers, ["K-FORM-001", "K-FORM-002"])


if __name__ == "__main__":
    unittest.main()

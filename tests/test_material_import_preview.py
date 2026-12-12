from __future__ import annotations

import io
import re

from openpyxl import Workbook, load_workbook

from tests.web_app_test_base import WebAppTestBase


class MaterialImportPreviewTests(WebAppTestBase):
    def setUp(self):
        from app.modules.materials.factory import get_material_service

        self.login()
        self.service = get_material_service()

    def upload(self, code, *, weight=None):
        book = Workbook()
        sheet = book.active
        sheet.title = "材料数据"
        sheet.append(["母件", "子件", "类别", "车型", "名称", "规格", "下料只数", "净重", "厚", "宽", "长"])
        sheet.append([f"W-{code}", f"KA-{code}", "", "", "主板", "", 4, weight, 3.5, 416, 126])
        buffer = io.BytesIO()
        book.save(buffer)
        book.close()
        buffer.seek(0)
        response = self.client.post("/materials/data", data={"material_data": (buffer, "材料.xlsx")})
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def preview(self, code):
        html = self.upload(code)
        self.assertIn("确认导入", html)
        form = html.split('action="/materials/data"', 1)[1].split("</form>", 1)[0]
        return dict(re.findall(r'name="([^"]+)" value="([^"]*)"', form))

    def confirm(self, form):
        response = self.client.post("/materials/data", data=form, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def source_bytes(self):
        path = self.service.source_path()
        return path.read_bytes() if path else None

    def test_old_tab_cannot_import_or_consume_the_newer_preview(self):
        original = self.source_bytes()
        first = self.preview("TAB-A")
        second = self.preview("TAB-B")
        self.assertIn("预览已失效", self.confirm(first))
        self.assertEqual(self.source_bytes(), original)
        parts = self.service.bom_page("", "all", 1, "library", "")["parts"]
        self.assertNotIn("KA-TAB-A", parts)
        self.assertNotIn("KA-TAB-B", parts)

        self.assertIn("材料数据已更新并导入数据库", self.confirm(second))
        parts = self.service.bom_page("", "all", 1, "library", "")["parts"]
        self.assertNotIn("KA-TAB-A", parts)
        self.assertIn("KA-TAB-B", parts)
        book = load_workbook(self.service.source_path(), read_only=True)
        try:
            self.assertEqual(book["材料数据"]["B2"].value, "KA-TAB-B")
        finally:
            book.close()

    def test_each_preview_is_unique_even_with_the_same_name_and_materials(self):
        first = self.preview("SAME")
        second = self.preview("SAME")
        self.assertNotEqual(first["preview_id"], second["preview_id"])
        self.assertIn("预览已失效", self.confirm(first))
        self.assertIn("材料数据已更新并导入数据库", self.confirm(second))
        self.assertIn("预览已失效", self.confirm(second))

    def test_missing_or_invalid_identifier_does_not_consume_the_current_preview(self):
        original = self.source_bytes()
        form = self.preview("CHECK")
        missing = {key: value for key, value in form.items() if key != "preview_id"}
        for invalid in (missing, {**form, "preview_id": "wrong"}):
            self.assertIn("预览已失效", self.confirm(invalid))
            self.assertEqual(self.source_bytes(), original)
        self.assertIn("材料数据已更新并导入数据库", self.confirm(form))

    def test_preview_without_importable_rows_invalidates_earlier_confirmation(self):
        self.assertIn("材料数据已更新并导入数据库", self.confirm(self.preview("EXISTING")))
        original = self.source_bytes()
        for weight, message in ((None, "已有 1 行"), (0.1, "净重不同")):
            first = self.preview("PENDING")
            html = self.upload("EXISTING", weight=weight)
            self.assertIn(message, html)
            self.assertNotIn("确认导入", html)
            self.assertIn("预览已失效", self.confirm(first))
            self.assertEqual(self.source_bytes(), original)

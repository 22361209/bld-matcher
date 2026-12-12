from __future__ import annotations

import os
import re
import time
from urllib.parse import unquote

from tests.web_app_test_base import WebAppTestBase


class ContractHistoryTest(WebAppTestBase):
    def _login_role(self, user, permissions):
        from app.modules.admin.persistence import save_role, save_user

        with self.web.connect(self.web.DB_PATH) as conn:
            role = save_role(conn, {"name": user}, permissions, actor="tester")
            uid = save_user(
                conn, {"username": user, "password": "fixture-test-pw", "role": role, "active": "1"}, actor="tester"
            )
        self.client.post("/login", data={"username": user, "password": "fixture-test-pw"})
        return uid

    def test_contract_staff_download_only_their_contracts_across_all_account_names(self):
        uid = self._login_role("contract-owner", ["view_contracts", "generate_contract"])
        for kind in ("purchase", "sales"):
            with self.client.post(f"/{kind}-contracts/generate", data={
                "contract_no": "TEST-" + kind, "supplier_name": "测试公司",
                "product_code[]": "K001", "quantity[]": "2", "unit_price[]": "10",
            }) as response:
                self.assertEqual(response.mimetype, "application/pdf")
        output = self.root / "outputs"
        owner = output / f"u{uid}-contract-owner"
        old = output / f"u{uid}-old-account" / "采购合同" / "测试公司" / "old.pdf"
        old.parent.mkdir(parents=True)
        old.write_bytes(b"%PDF-old")
        history = self.client.get("/contracts").get_data(as_text=True)
        links = re.findall(r'<a href="([^"]+)">下载</a>', history)
        self.assertEqual(len(links), 3)
        for link in links:
            with self.client.get(link) as pdf:
                self.assertEqual(pdf.status_code, 200)
                self.assertEqual(pdf.mimetype, "application/pdf")
                self.assertTrue(pdf.get_data().startswith(b"%PDF-"))

        # Different user, non-contract file, wrong suffix, and a symbolic link must not be served.
        other = output / f"u{uid}0-other" / "采购合同" / "测试公司" / "other.pdf"
        other.parent.mkdir(parents=True)
        unrelated = owner / "目录" / "other.pdf"
        unrelated.parent.mkdir()
        invalid = old.with_suffix(".xlsx")
        for path in (other, unrelated, invalid):
            path.write_bytes(b"unrelated")
        alias = old.with_name("alias.pdf")
        alias.symlink_to(other)
        for path in (other, unrelated, invalid, alias):
            endpoint = "/contracts/history/" + path.relative_to(output).as_posix() + "/download"
            self.assertEqual(self.client.get(endpoint).status_code, 404)

        self.client.post("/logout")
        self._login_role("match-role", ["generate_match"])
        for link in links:
            self.assertEqual(self.client.get(link, headers={"Accept": "application/json"}).status_code, 403)
        self.client.post("/logout")
        self.login()
        with self.client.get(links[0]) as pdf:
            self.assertEqual(pdf.status_code, 200)
        self.assertIn("合同", unquote(links[0]))

    def test_search_filters_before_applying_the_200_row_display_limit(self):
        uid = self._login_role("history-staff", ["view_contracts"])
        root = self.root / "outputs" / f"u{uid}-history-staff"
        for kind, folder in (("purchase", "采购合同"), ("sales", "销售合同")):
            directory = root / folder / "测试公司"
            directory.mkdir(parents=True)
            old = directory / "ONLY-ONCE.pdf"
            old.write_bytes(b"%PDF-old")
            for index in range(200):
                newer = directory / f"other-{index}.pdf"
                newer.write_bytes(b"%PDF-test")
                stamp = time.time() + index + 1
                os.utime(newer, (stamp, stamp))
            page = self.client.get("/contracts", query_string={"contract_type": kind}).get_data(as_text=True)
            self.assertNotIn(old.name, page)
            self.assertEqual(page.count(">下载</a>"), 200)
            filtered = self.client.get(
                "/contracts", query_string={"contract_type": kind, "contract_q": "ONLY-ONCE"}
            ).get_data(as_text=True)
            self.assertIn(old.name, filtered)
            self.assertEqual(filtered.count(">下载</a>"), 1)

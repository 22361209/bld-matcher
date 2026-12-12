from __future__ import annotations

import re
import shutil
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from werkzeug.datastructures import MultiDict

from app import purchase_contract as facade
from app.modules.contracts import form_parser, purchase_pdf, sales_pdf
from app.modules.contracts.document_values import _rmb_upper, _unit_price

try:
    from tests.node_test_helper import run_node_test
except ModuleNotFoundError:
    from node_test_helper import run_node_test


def purchase_form() -> MultiDict[str, str]:
    return MultiDict(
        [
            ("contract_no", "CG-BASELINE-001"),
            ("contract_date", "2026-07-11"),
            ("buyer_name", "玉环博莱德机械有限公司"),
            ("buyer_contact", "采购联系人"),
            ("buyer_phone", "0576-11111111"),
            ("supplier_name", "基准供应商"),
            ("supplier_contact", "供应联系人"),
            ("supplier_phone", "0576-22222222"),
            ("delivery_address", "浙江省玉环市基准仓库"),
            ("payment_terms", "月结 30 天"),
            ("quality_terms", "第一项质量要求\n第二项质量要求"),
            ("remark", "采购基准备注"),
            ("buyer_signature_address", "甲方地址"),
            ("supplier_signature_address", "乙方地址"),
            ("buyer_signature_phone", "0576-33333333"),
            ("supplier_signature_phone", "0576-44444444"),
            ("buyer_bank", "甲方银行"),
            ("supplier_bank", "乙方银行"),
            ("buyer_bank_account", "11112222"),
            ("supplier_bank_account", "33334444"),
            ("buyer_signature_date", "2026-07-12"),
            ("supplier_signature_date", "2026-07-13"),
            ("product_code[]", "K-BASE-001"),
            ("oe_no[]", "OE-BASE-001"),
            ("product_name[]", "基准控制臂"),
            ("models[]", "BASE MODEL"),
            ("quantity[]", "3"),
            ("unit_price[]", "88.80"),
            ("delivery_date[]", "2026-07-31"),
            ("item_note[]", "加急"),
        ]
    )


def sales_form() -> MultiDict[str, str]:
    return MultiDict(
        [
            ("contract_no", "XS-BASELINE-001"),
            ("contract_date", "2026-07-11"),
            ("seller_name", "玉环博莱德机械有限公司"),
            ("seller_contact", "销售联系人"),
            ("seller_phone", "0576-55555555"),
            ("customer_name", "基准销售客户"),
            ("customer_contact", "客户联系人"),
            ("customer_phone", "0576-66666666"),
            ("delivery_address", "客户基准仓库"),
            ("payment_terms", "月结 45 天"),
            ("quality_terms", "销售质量要求一\n销售质量要求二"),
            ("remark", "销售基准备注"),
            ("seller_credit_code", "SELLER-CREDIT"),
            ("customer_credit_code", "CUSTOMER-CREDIT"),
            ("seller_signature_address", "供方地址"),
            ("customer_signature_address", "需方地址"),
            ("seller_signature_phone", "0576-77777777"),
            ("customer_signature_phone", "0576-88888888"),
            ("seller_fax", "0576-70000001"),
            ("customer_fax", "0576-80000001"),
            ("seller_bank", "供方银行"),
            ("customer_bank", "需方银行"),
            ("seller_bank_account", "55556666"),
            ("customer_bank_account", "77778888"),
            ("seller_signature_date", "2026-07-14"),
            ("customer_signature_date", "2026-07-15"),
            ("product_code[]", "K-SALE-BASE-001"),
            ("customer_code[]", "CUST-BASE-001"),
            ("oe_no[]", "OE-SALE-BASE-001"),
            ("product_name[]", "销售基准控制臂"),
            ("models[]", "SALE MODEL"),
            ("quantity[]", "5"),
            ("unit_price[]", "99.50"),
            ("delivery_date[]", "2026-08-01"),
            ("item_note[]", "销售加急"),
        ]
    )


class ContractDocumentModuleTest(unittest.TestCase):
    def test_clearing_contract_terms_does_not_restore_defaults_in_pdf(self) -> None:
        for form, parse, module, generate in (
            (purchase_form(), form_parser.purchase_contract_from_form, purchase_pdf, purchase_pdf.generate_purchase_contract_pdf),
            (sales_form(), form_parser.sales_contract_from_form, sales_pdf, sales_pdf.generate_sales_contract_pdf),
        ):
            with self.subTest(kind=generate.__name__), tempfile.TemporaryDirectory() as directory:
                fields = ("price_note", "quality_terms", "delivery_address", "payment_terms")
                for field in fields:
                    form.pop(field, None)
                defaults = parse(form)
                self.assertTrue(defaults["payment_terms"])
                self.assertTrue(defaults["quality_terms"])
                for field in fields:
                    form[field] = "  "
                form["remark"] = "货到即付，送乙方提货点，未税"
                contract = parse(form)
                self.assertTrue(all(contract[field] == "" for field in fields))
                with patch.object(module, "_p", wraps=module._p) as paragraph:
                    generate(contract, Path(directory) / "contract.pdf")
                text = "\n".join(str(call.args[0]) for call in paragraph.call_args_list)
                self.assertIn(form["remark"], text)
                for field in fields:
                    if defaults[field]:
                        self.assertNotIn(defaults[field].splitlines()[0], text)

    @unittest.skipUnless(shutil.which("node"), "Node.js is unavailable.")
    def test_contract_preview(self) -> None:
        root = Path(__file__).resolve().parents[1]
        run_node_test(self, root / "tests" / "js" / "contracts.test.mjs", project_root=root)

    def test_quantities_times_four_decimal_prices_round_per_line_before_summing(self) -> None:
        for form, parse in (
            (purchase_form(), form_parser.purchase_contract_from_form),
            (sales_form(), form_parser.sales_contract_from_form),
        ):
            with self.subTest(kind=parse.__name__):
                form.setlist("product_code[]", ["A", "B", "C"])
                form.setlist("quantity[]", ["2", "0.5", "1"])
                form.setlist("unit_price[]", ["0.002500", "2.0100", "0"])
                contract = parse(form)
                rows = contract["items"]
                self.assertEqual([_unit_price(row["unit_price"]) for row in rows], ["0.0025", "2.01", "0"])
                self.assertEqual([row["amount"] for row in rows], [Decimal("0.01"), Decimal("1.01"), Decimal("0")])
                self.assertEqual(contract["total_amount"], Decimal("1.02"))
                self.assertEqual(contract["total_amount_upper"], "壹元零贰分")

                form.setlist("unit_price[]", ["0", "0.00251", "0"])
                with self.assertRaisesRegex(ValueError, "第 2 行单价最多保留 4 位小数"):
                    parse(form)

    def test_contract_rejects_ambiguous_comma_decimals_for_quantity_and_price(self) -> None:
        for form, parse in (
            (purchase_form(), form_parser.purchase_contract_from_form),
            (sales_form(), form_parser.sales_contract_from_form),
        ):
            form["quantity[]"] = "1,000"
            form["unit_price[]"] = "1,234.56"
            self.assertEqual(parse(form)["total_amount"], Decimal("1234560"))
            for field in ("quantity[]", "unit_price[]"):
                for invalid in ("12,50", "1,2,5", "1,234.5,6", "1,,000", ",100", "1e1,2"):
                    with self.subTest(field=field, invalid=invalid), self.assertRaisesRegex(ValueError, "千分位"):
                        bad = form.copy()
                        bad[field] = invalid
                        parse(bad)

    def test_uppercase_zero_between_sections_and_before_fen(self) -> None:
        for amount, expected in (
            ("0.01", "零元壹分"),
            ("1.01", "壹元零壹分"),
            ("10001", "壹万零壹元整"),
            ("11000", "壹万壹仟元整"),
            ("100010001.06", "壹亿零壹万零壹元零陆分"),
            ("100001000", "壹亿零壹仟元整"),
            ("1000000000001", "壹兆零壹元整"),
        ):
            with self.subTest(amount=amount):
                self.assertEqual(_rmb_upper(Decimal(amount)), expected)

    def test_pdf_price_is_not_formatted_as_a_two_decimal_amount(self) -> None:
        for form, parse, module, generate in (
            (purchase_form(), form_parser.purchase_contract_from_form, purchase_pdf, purchase_pdf.generate_purchase_contract_pdf),
            (sales_form(), form_parser.sales_contract_from_form, sales_pdf, sales_pdf.generate_sales_contract_pdf),
        ):
            with self.subTest(kind=generate.__name__), tempfile.TemporaryDirectory() as directory:
                form.setlist("quantity[]", ["1000"])
                form.setlist("unit_price[]", ["1.2345"])
                with patch.object(module, "_p", wraps=module._p) as paragraph:
                    generate(parse(form), Path(directory) / "contract.pdf")
                text = [call.args[0] for call in paragraph.call_args_list]
                self.assertIn("1.2345", text)
                self.assertEqual(text.count("1,234.50"), 2)

    def test_compatibility_facade_keeps_public_entrypoints(self) -> None:
        self.assertIs(facade.purchase_contract_from_form, form_parser.purchase_contract_from_form)
        self.assertIs(facade.sales_contract_from_form, form_parser.sales_contract_from_form)
        self.assertIs(facade.generate_purchase_contract_pdf, purchase_pdf.generate_purchase_contract_pdf)
        self.assertIs(facade.generate_sales_contract_pdf, sales_pdf.generate_sales_contract_pdf)

    def test_form_parsers_keep_totals_and_uppercase_amounts(self) -> None:
        purchase = form_parser.purchase_contract_from_form(purchase_form())
        sales = form_parser.sales_contract_from_form(sales_form())

        self.assertEqual(purchase["total_amount"], Decimal("266.40"))
        self.assertEqual(purchase["total_amount_upper"], "贰佰陆拾陆元肆角")
        self.assertEqual(sales["total_amount"], Decimal("497.50"))
        self.assertEqual(sales["total_amount_upper"], "肆佰玖拾柒元伍角")
        self.assertEqual(sales["items"][0]["customer_code"], "CUST-BASE-001")

    def test_purchase_and_sales_pdf_keep_two_page_structure(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            outputs = (
                (
                    root / "purchase.pdf",
                    purchase_pdf.generate_purchase_contract_pdf,
                    form_parser.purchase_contract_from_form(purchase_form()),
                ),
                (
                    root / "sales.pdf",
                    sales_pdf.generate_sales_contract_pdf,
                    form_parser.sales_contract_from_form(sales_form()),
                ),
            )
            for path, generate, contract in outputs:
                generate(contract, path)
                payload = path.read_bytes()
                self.assertTrue(payload.startswith(b"%PDF-"))
                self.assertEqual(len(re.findall(rb"/Type\s*/Page\b", payload)), 2)


if __name__ == "__main__":
    unittest.main()

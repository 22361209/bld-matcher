"""Release checks for exact commercial inputs, business calculations and settlements."""

from __future__ import annotations

import tempfile
import unittest
from decimal import Decimal, localcontext
from pathlib import Path

from flask import Flask
from openpyxl import Workbook

from app.database import connect
from app.modules.business_sync.infrastructure import BusinessSyncRepository
from app.modules.contracts.document_values import (
    _contract_line_amount,
    _contract_total_amount,
    _contract_total_quantity,
    _parse_unit_price,
    _quantity,
    _rmb_upper,
)
from app.modules.inquiry.domain import InquiryValidationError, PriceOptions, export_price, parse_price_options
from app.modules.inquiry.excel.pricing import xlsx_export_price
from app.modules.inquiry.schemas import InquiryAnalyzeRequest
from app.modules.inquiry.web_helpers import adjustments_from_request
from app.modules.products.catalog_import import CatalogImportStorage
from app.modules.products.domain import validated_price_value
from app.modules.products.repository import SQLiteProductUnitOfWork
from app.modules.products.schemas import ProductPriceUpdateRequest
from app.modules.products.service import ProductService
from app.modules.quotes.domain import QuoteValidationError, build_quote_draft
from app.modules.quotes.schemas import QuoteCreateRequest, QuotePatchRequest
from app.platform.api_schemas import parse_json
from tests.costing_examples import check_sample
from tests.test_business_sync_legacy_quotes import _numbered, _write


class CommercialImportTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.db = self.root / "target.sqlite3"
        connect(self.db).close()

    def test_catalog_price_separators_are_checked_before_import(self):
        service = ProductService(lambda: SQLiteProductUnitOfWork(self.db), lambda: None, lambda: {},
                                 CatalogImportStorage(self.root / "catalog.xlsx", self.root / "images", self.root / "thumbs"))
        service.save_option_value("brand", "TOYOTA", actor="test")
        service.save_option_value("item", "BALL JOINT", actor="test")
        path = self.root / "source.xlsx"

        def upload(price):
            workbook = Workbook()
            sheet = workbook.active
            sheet.append(["BLD NO.", "SERIES", "ITEM", "OE NO.1", "Models", "产品状态", "导入单价"])
            for code, value in [("K1", 1234.56), ("K2", price)]:
                sheet.append([code, "TOYOTA", "BALL JOINT", "43330", "CAMRY", "1 个球头", value])
            sheet["G2"].number_format = "#,##0.00"
            workbook.save(path)
            workbook.close()

        upload("12.50")
        preview = service.preview_catalog_import(path)
        self.assertEqual([row.price_cny for row in preview.new_rows], [1234.56, 12.5])
        for value in ("12,50", "￥0,125", "1,234.56", "¥ 1,234.56", "1.234,56", "1,,2", "1,23,456",
                      "1,234.5,6", "1,234", "1，234", "￥1.00", "1_000", "1e2", "1 234", "+1", ".5", "5.",
                      True, -1, 10000000.01):
            with self.subTest(value=value):
                upload(value)
                with self.assertRaisesRegex(ValueError, "第 3 行.*导入单价.*G3"):
                    service.preview_catalog_import(path)
                with self.assertRaisesRegex(ValueError, "第 3 行.*导入单价.*G3"):
                    service.apply_catalog_import(path, expected_digest=preview.digest, update_bld_nos=set(), actor="test")
        self.assertFalse((self.root / "catalog.xlsx").exists())
        with connect(self.db) as db:
            invalid_written_count = db.execute("SELECT count(*) FROM products").fetchone()[0]
        upload("12.50")
        service.apply_catalog_import(path, expected_digest=preview.digest, update_bld_nos=set(), actor="test")
        with connect(self.db) as db:
            numeric, text_price = [str(r[0]) for r in db.execute("SELECT price_cny FROM products ORDER BY bld_no")]
        check_sample(self, "目录数字格与纯文本价格", numeric, text_price, invalid_written_count)

    def test_business_package_rejects_invalid_prices_before_any_write(self):
        repo = BusinessSyncRepository(self.db)
        with connect(self.root / "source.sqlite3") as db:
            db.execute("INSERT INTO products(bld_no,created_at,updated_at) VALUES('K1','2026-12-01','2026-12-01')")
            product = dict(db.execute("SELECT * FROM products").fetchone())
        product.pop("id")
        product["price_cny"] = "12.345"
        quote = dict(_numbered(), tax_price="8.12345", net_price=None)
        rows = {"products": [product], "quotes": [quote]}
        preview = repo.preview(_write(self.root, 1, rows))

        def apply(path):
            repo.apply(path, backup_path=self.root / "backup.sqlite3", actor="test", expected_token=preview["token"],
                       selected_conflicts={}, customer_mappings={"CLIENT": None})

        for key, field, value in (("products", "price_cny", "12,50"), ("quotes", "tax_price", "null"),
                                  ("quotes", "net_price", "1,,2"), ("quotes", "net_price", False),
                                  ("products", "price_cny", "2.67500000000000001"), ("products", "price_cny", -1),
                                  ("quotes", "tax_price", -1.5), ("quotes", "tax_price", "1e12")):
            with self.subTest(field=field, value=value):
                bad = {**rows, key: [{**rows[key][0], field: value}]}
                path = _write(self.root, 1, bad)
                with self.assertRaisesRegex(ValueError, field):
                    repo.preview(path)
                with self.assertRaisesRegex(ValueError, field):
                    apply(path)
        with connect(self.db) as db:
            products = db.execute("SELECT count(*) FROM products").fetchone()[0]
            quotes = db.execute("SELECT count(*) FROM quote_records").fetchone()[0]
        path = _write(self.root, 1, rows)
        preview = repo.preview(path)
        apply(path)
        with connect(self.db) as db:
            price = db.execute("SELECT price_cny FROM products").fetchone()[0]
            tax, net = db.execute("SELECT tax_price, net_price FROM quote_records").fetchone()
        self.assertIsNone(net)
        check_sample(self, "业务包非法金额不入库", products, quotes, str(price), str(tax))


class ExactCommercialTest(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)

    def request_values(self, model, body):
        with self.app.test_request_context("/", method="POST", data=body, content_type="application/json"):
            return parse_json(model).model_dump(exclude_unset=True, mode="python")

    def test_raw_rate_survives_json_and_net_is_never_rounded_before_fx(self):
        for rate, price in (("8", 0.13), ("8.0000000000000001", 0.12), ("8." + "0" * 80 + "1", 0.12)):
            with self.subTest(rate=rate):
                payload = self.request_values(
                    InquiryAnalyzeRequest, '{"numbers":["A"],"price_mode":"usd","exchange_rate":' + rate + '}',
                )
                self.assertEqual(payload["exchange_rate"], Decimal(rate))
                options = parse_price_options(payload)
                self.assertEqual(export_price("1.10", options), price)
        self.assertEqual(export_price("1.65", PriceOptions("net")), 2)
        self.assertEqual(export_price("1.64" + "9" * 80, PriceOptions("net")), 1)
        self.assertEqual(export_price("1.65", PriceOptions("usd", Decimal(8))), 0.19)

    def test_only_xlsx_requires_the_serialized_numeric_cell_to_round_trip(self):
        options = PriceOptions("usd", Decimal("1.8e-15"))
        self.assertEqual(Decimal(str(export_price("1.10", options))), Decimal("555555555555555.56"))
        with self.assertRaisesRegex(InquiryValidationError, "XLSX 无法精确保存"):
            xlsx_export_price("1.10", options)
        self.assertEqual(xlsx_export_price("1.10", PriceOptions("usd", Decimal("1.00000000000001e-12"))),
                         999999999999.99)
        self.assertIsNone(xlsx_export_price(None, options))
        self.assertEqual(xlsx_export_price(0, options), 0)

    def test_catalog_and_quote_settle_once_at_their_own_precision(self):
        product = self.request_values(
            ProductPriceUpdateRequest, '{"price_cny":2.674999999999999999,"expected_updated_at":"v1"}',
        )
        quote = self.request_values(
            QuoteCreateRequest, '{"customer_name":"C","bld_no":"A","net_price":2.675049999999999999}',
        )
        patch = self.request_values(QuotePatchRequest, '{"tax_price":2.67505}')
        with localcontext() as ctx:
            ctx.prec = 2
            self.assertEqual(validated_price_value(product["price_cny"]), 2.67)
            self.assertEqual(validated_price_value("2.675"), 2.68)
            draft = build_quote_draft({**quote, **patch})
            self.assertEqual((draft.net_price, draft.tax_price), (2.675, 2.6751))
        with self.assertRaisesRegex(QuoteValidationError, "精确保存"):
            build_quote_draft({**quote, "net_price": "999999999999.9997"})

    def test_adjustments_reject_even_a_subcent_lost_by_binary_float_parsing(self):
        for value in ("1.0000000000000000001", "99999999.99000000001", "1e-99999999"):
            data = {"inquiry_adjustments": '{"A":{"expected_bld_no":"A","tax_price":' + value + '}}'}
            with self.subTest(value=value), self.app.test_request_context("/", method="POST", data=data):
                with self.assertRaises(ValueError):
                    adjustments_from_request()

    def test_precision_lost_before_storage_can_move_minimum_tax_price_by_a_cent(self):
        from app.modules.costing.domain import with_pricing
        from app.modules.costing.values import set_amount
        from app.modules.exact_money import exact_real
        from app.modules.materials.weights import _gross_weight
        from app.modules.tubes.costing import _unit_fraction

        def minimum(cost):
            row = {}
            set_amount(row, "net_cost", cost)
            return Decimal(with_pricing(row)["minimum_tax_price"])

        def tube(**values):
            return _unit_fraction({"material_attribute": "委外加工", "processing_fee": "0", **values})

        def stamp(**values):
            return _gross_weight(values) * 8

        for calculate, fields, key, precise, lossy in (
            (tube, dict(weight_kg="0.080000000000000001", raw_price="10"), "weight_kg", "1.11", "1.10"),
            (tube, dict(weight_mode="auto", weight_kg="12.33", raw_price="8", outer_diameter_mm="20.000000000000001",
                        inner_diameter_mm=0, weight_length_mm=5000, tolerance_mm=0, consumption_mm=0),
             "outer_diameter_mm", "135.64", "135.63"),
            (stamp, dict(thickness="2.0000000000000001", width=100, length=1000, pieces=1),
             "thickness", "17.28", "17.27"),
        ):
            with self.subTest(field=key):
                self.assertEqual(minimum(calculate(**fields)), Decimal(precise))
                self.assertEqual(minimum(calculate(**{**fields, key: float(fields[key])})), Decimal(lossy))
                with self.assertRaisesRegex(ValueError, "精确保存"):
                    exact_real(fields[key])

    def test_contract_lines_settle_to_cents_and_quantity_keeps_all_digits(self):
        below_half = Decimal("0.004" + "9" * 80)
        with localcontext() as ctx:
            ctx.prec = 2
            self.assertEqual(_contract_line_amount(below_half, Decimal(1), "A"), Decimal("0.00"))
            first = _contract_line_amount(Decimal("2"), _parse_unit_price("0.0025", "A"), "A")
            second = _contract_line_amount(Decimal("0.5"), _parse_unit_price("2.01", "B"), "B")
            self.assertEqual((first, second), (Decimal("0.01"), Decimal("1.01")))
            total = _contract_total_amount(first, second)
            self.assertEqual(total, Decimal("1.02"))
            self.assertEqual(_rmb_upper(total), "壹元零贰分")
            self.assertEqual(_quantity(_contract_total_quantity(Decimal(1), below_half)), "1.004" + "9" * 80)
        with self.assertRaises(ValueError):
            _contract_total_amount(first, Decimal("0.005"))
        with self.assertRaises(ValueError):
            _parse_unit_price("2.01000000000000000001", "A")

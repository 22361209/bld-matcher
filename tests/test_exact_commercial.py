"""Release checks for exact commercial inputs, business calculations and settlements."""

from __future__ import annotations

import unittest
from decimal import Decimal, localcontext

from flask import Flask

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
from app.modules.products.domain import validated_price_value
from app.modules.products.schemas import ProductPriceUpdateRequest
from app.modules.quotes.domain import QuoteValidationError, build_quote_draft
from app.modules.quotes.schemas import QuoteCreateRequest, QuotePatchRequest
from app.platform.api_schemas import parse_json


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

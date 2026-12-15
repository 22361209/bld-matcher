from __future__ import annotations

import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

from app.database import connect
from app.modules.tubes.domain import row_from_2026
from app.modules.tubes.repository import TubeRepository, TubeUnitOfWork
from app.modules.tubes.service import TubeService
from app.modules.tubes.weights import calculate_single_weight, normalize_weight_values
from app.platform.record_revision import EditConflict


def inputs(**changes):
    return {"code": "KE8001", "tube_type": "普通管", "spec_text": "ø41×34.5×41", "weight_mode": "auto",
            "outer_diameter_mm": "41", "inner_diameter_mm": "34.5", "weight_length_mm": "41.5",
            "tolerance_mm": "0.25", "consumption_mm": "3", **changes}


class TubeWeightCalculationTests(unittest.TestCase):
    def test_workbook_example_uses_mm_and_one_tube(self):
        self.assertAlmostEqual(calculate_single_weight(inputs()), 0.1353899503125, places=14)
        self.assertEqual(calculate_single_weight(inputs(purchase_base=2, quantity=3)), calculate_single_weight(inputs()))
        self.assertAlmostEqual(calculate_single_weight(inputs(weight_length_mm="83", tolerance_mm=0, consumption_mm=0)),
                               2 * calculate_single_weight(inputs(tolerance_mm=0, consumption_mm=0)), places=14)

    def test_missing_is_not_zero_and_zero_allowances_are_valid(self):
        for field in ("outer_diameter_mm", "inner_diameter_mm", "weight_length_mm", "tolerance_mm", "consumption_mm"):
            with self.subTest(field=field):
                self.assertIsNone(calculate_single_weight(inputs(**{field: ""})))
        self.assertGreater(calculate_single_weight(inputs(inner_diameter_mm=0, tolerance_mm=0, consumption_mm=0)), 0)

    def test_invalid_dimensions_never_produce_weight(self):
        for change in ({"outer_diameter_mm": "nan"}, {"consumption_mm": "Infinity"}, {"weight_length_mm": "0"},
                       {"outer_diameter_mm": "0"}, {"tolerance_mm": "-0.1"}, {"inner_diameter_mm": "41"},
                       {"inner_diameter_mm": "42"}, {"inner_diameter_mm": "-1"}, {"weight_length_mm": True},
                       {"outer_diameter_mm": "1e309"}, {"outer_diameter_mm": "1e308"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                calculate_single_weight(inputs(**change))

    def test_automatic_result_ignores_client_weight_and_manual_preserves_precision(self):
        result = normalize_weight_values(inputs(weight_kg="999"))
        self.assertAlmostEqual(result["weight_kg"], 0.1353899503125, places=14)
        old = {"weight_mode": "manual", "weight_length_mm": None, "weight_kg": 0.123456789012345}
        self.assertEqual(normalize_weight_values({}, old), old)
        self.assertIsNone(normalize_weight_values({"weight_kg": ""}, old)["weight_kg"])
        self.assertEqual(normalize_weight_values({"weight_kg": "0"}, old)["weight_kg"], 0)
        with self.assertRaisesRegex(ValueError, "计算方式"):
            normalize_weight_values(inputs(weight_mode="guess"))
        with self.assertRaises(ValueError):
            normalize_weight_values({"weight_kg": "nan"})

    def test_borrowed_automatic_row_does_not_calculate_independent_weight(self):
        self.assertIsNone(normalize_weight_values(inputs(borrowed_from="KE-ROOT", weight_kg="999"))["weight_kg"])

    def test_special_KG6028_requires_manual_without_changing_other_KG_codes(self):
        for code in ("KG6028", "kg6028", " KG6028 "):
            with self.subTest(code=code), self.assertRaisesRegex(ValueError, "KG6028.*手工"):
                normalize_weight_values(inputs(code=code))
        old = {"code": "KG6028", "weight_mode": "manual", "weight_length_mm": None,
               "weight_kg": 0.139480128}
        self.assertEqual(normalize_weight_values({}, old)["weight_kg"], 0.139480128)
        with self.assertRaisesRegex(ValueError, "KG6028.*手工"):
            normalize_weight_values({"weight_mode": "auto"}, old)
        self.assertEqual(normalize_weight_values(inputs(code="KG8097"))["weight_mode"], "auto")


class TubeWeightPersistenceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "tubes.sqlite3"
        with connect(self.path):
            pass
        self.service = TubeService(lambda: TubeUnitOfWork(self.path))

    def test_raw_inputs_that_would_change_price_at_the_real_boundary_do_not_write(self):
        item_id = self.service.save(inputs(), actor="fixture")
        before = self.service.get_item(item_id)
        for fields in (
            dict(weight_mode="manual", weight_kg="0.080000000000000001"),
            dict(outer_diameter_mm="20.000000000000001", inner_diameter_mm="0", weight_length_mm="5000",
                 tolerance_mm="0", consumption_mm="0"),
            dict(weight_length_mm="50.0000000000000001"),
            dict(weight_mode="manual", tolerance_mm="0.10000000000000001"),
        ):
            with self.subTest(fields=fields), self.assertRaisesRegex(ValueError, "精确保存"):
                self.service.save(inputs(id=item_id, **fields), actor="qa")
            self.assertEqual(self.service.get_item(item_id), before)

    def test_workbook_converts_metres_exactly_and_refuses_lossy_amounts(self):
        row = ["", "", "", "KE-TEST", "tube", "", "", "", "", "", "", "",
               40, 32, "0.1", "0.00003", 0, 1, "0.355104"]
        parsed = row_from_2026(row, 2)
        self.assertEqual(parsed.tolerance_mm, 0.03)
        self.assertEqual(parsed.consumption_mm, 0)
        for column, value in ((12, "40.000000000000001"), (18, "0.080000000000000001")):
            bad = row.copy()
            bad[column] = value
            with self.subTest(column=column), self.assertRaisesRegex(ValueError, "第 2 行 KE-TEST.*精确保存"):
                row_from_2026(bad, 2)

    def test_auto_recomputes_from_dimensions_even_if_display_weight_is_approximate(self):
        from fractions import Fraction
        from app.modules.tubes.costing import _unit_fraction

        dimensions = inputs(outer_diameter_mm="40.12345", inner_diameter_mm="30.98765",
                            weight_length_mm="100.1234", consumption_mm=0, tolerance_mm=0)
        item_id = self.service.save(dimensions, actor="qa")
        saved = self.service.get_item(item_id)
        cost = _unit_fraction({**saved, "material_attribute": "委外加工", "raw_price": "1", "processing_fee": "0"})
        self.assertEqual(cost, Fraction(20050382148349699809, 50000000000000000000))
        self.assertNotEqual(cost, Fraction(str(saved["weight_kg"])))
        # The legacy importer writes a manual snapshot, so it cannot safely use the projection.
        row = ["", "", "", "KE-TEST", "tube", "", "", "", "", "", "", "",
               "40.12345", "30.98765", "0.1001234", 0, 0, 1, None]
        with self.assertRaisesRegex(ValueError, "精确保存.*自动计重"):
            row_from_2026(row, 2)

    def test_concurrent_edits_with_one_revision_only_commit_once(self):
        item_id = self.service.save(inputs(), actor="fixture")
        revision = self.service.get_item(item_id, for_edit=True)["revision"]
        ready = Barrier(2, timeout=5)

        def save(note):
            ready.wait()
            try:
                self.service.save(inputs(id=item_id, note=note, borrowed_codes=note), actor="editor",
                                  expected_revision=revision)
            except EditConflict:
                return None
            return note

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(save, ["KE-A", "KE-B"]))
        self.assertEqual(results.count(None), 1)
        winner = next(note for note in results if note)
        record = self.service.get_item(item_id)
        self.assertEqual((record["note"], record["borrowed_codes"]), (winner, winner))

    def test_save_recalculates_then_switching_manual_preserves_selected_value(self):
        item_id = self.service.save(inputs(weight_kg="999"), actor="test")
        initial = self.service.get_item(item_id)
        self.assertEqual(initial["weight_mode"], "auto")
        self.assertAlmostEqual(initial["weight_kg"], 0.1353899503125)
        self.service.save({**initial, "weight_length_mm": "50", "weight_kg": "999"}, actor="test")
        updated = self.service.get_item(item_id)
        self.assertAlmostEqual(updated["weight_kg"], calculate_single_weight(inputs(weight_length_mm=50)))
        self.service.save({**updated, "weight_mode": "manual", "weight_kg": "0.123456789012345"}, actor="test")
        self.assertEqual(self.service.get_item(item_id)["weight_kg"], 0.123456789012345)

    def test_missing_input_clears_automatic_weight_instead_of_reusing_old_value(self):
        item_id = self.service.save(inputs(), actor="test")
        current = self.service.get_item(item_id)
        self.service.save({**current, "weight_length_mm": ""}, actor="test")
        self.assertIsNone(self.service.get_item(item_id)["weight_kg"])
        self.assertEqual(self.service.costing_candidates("KE8001"), [])

    def test_omitted_parameters_remain_consistent_with_saved_automatic_weight(self):
        item_id = self.service.save(inputs(), actor="test")
        self.service.save({"id": item_id, "code": "KE8001", "tube_type": "普通管", "spec_text": "ø41×34.5×41", "note": "核对"}, actor="test")
        current = self.service.get_item(item_id)
        self.assertEqual(current["outer_diameter_mm"], 41)
        self.assertAlmostEqual(current["weight_kg"], calculate_single_weight(current))

    def test_auto_source_never_converts_a_cache_to_a_manual_alias_weight(self):
        manual_id = self.service.save(inputs(code="KE-OLD", weight_mode="manual", weight_kg="0.123456789012345"),
                                      actor="qa")
        root_id = self.service.save(inputs(borrowed_codes="kg6028,KE-OLD,KE-NEW"), actor="qa")
        self.assertEqual(self.service.bom_detail("KG6028")["source_code"], "KE8001")
        self.service.save(inputs(id=root_id, borrowed_codes="", weight_length_mm="55"), actor="qa")
        rows = {row["code"]: row for row in self.service.list_items(filters={}, limit=10, offset=0)["records"]}
        self.assertEqual((rows["KG6028"]["weight_mode"], rows["KG6028"]["weight_kg"]), ("manual", None))
        self.assertEqual(self.service.get_item(manual_id)["weight_kg"], 0.123456789012345)
        self.assertEqual((rows["KE-NEW"]["weight_mode"], rows["KE-NEW"]["weight_length_mm"],
                          rows["KE-NEW"]["weight_kg"]), ("auto", 41.5, 0.1353899503125))

    def test_manual_source_retains_its_original_snapshot_for_a_new_alias(self):
        root_id = self.service.save(inputs(weight_mode="manual", weight_kg=".4321", borrowed_codes="KE-NEW"),
                                    actor="qa")
        self.service.save(dict(self.service.get_item(root_id), borrowed_codes="", weight_kg=".9"), actor="qa")
        self.assertEqual(self.service.bom_detail("KE-NEW")["weight_kg"], .4321)

    def test_borrowed_cost_weight_tracks_source_and_never_falls_back_to_stale_copy(self):
        source_id = self.service.save(inputs(), actor="test")
        self.service.save(inputs(code="KE-CHILD", borrowed_from="KE8001", weight_mode="manual", weight_kg=99), actor="test")
        self.assertAlmostEqual(float(self.service.costing_candidates("KE-CHILD")[0]["gross_weight"]), 0.1353899503125)
        source = self.service.get_item(source_id)
        self.service.save({**source, "weight_length_mm": 50}, actor="test")
        self.assertAlmostEqual(float(self.service.costing_candidates("KE-CHILD")[0]["gross_weight"]), calculate_single_weight(inputs(weight_length_mm=50)))
        self.service.save({**self.service.get_item(source_id), "active": "0"}, actor="test")
        self.assertEqual(self.service.costing_candidates("KE-CHILD"), [])

    def test_inactive_source_hides_borrowed_snapshot_from_list_and_weight_filters(self):
        source_id = self.service.save(inputs(), actor="test")
        child_id = self.service.save(inputs(code="KE-CHILD", borrowed_from="KE8001", weight_mode="manual", weight_kg=99), actor="test")
        self.service.save(inputs(code="KE-PLAIN", weight_mode="manual", weight_kg=99), actor="test")
        self.service.save({**self.service.get_item(source_id), "weight_length_mm": 50, "active": "0"}, actor="test")

        listing = self.service.list_items(filters={}, limit=100, offset=0)
        rows = {row["code"]: row for row in listing["records"]}
        self.assertEqual(listing["total"], 2)
        self.assertIsNone(rows["KE-CHILD"]["weight_kg"])
        self.assertEqual(self.service.get_item(child_id)["weight_kg"], 99)
        self.assertEqual(self.service.costing_candidates("KE-CHILD"), [])
        for filters in ({"weight_eq": 99}, {"weight_min": 1}, {"weight_max": 100}):
            with self.subTest(filters=filters):
                filtered = self.service.list_items(filters=filters, limit=100, offset=0)
                self.assertEqual(filtered["total"], 1)
                self.assertEqual([row["code"] for row in filtered["records"]], ["KE-PLAIN"])

    def test_excel_length_uses_numeric_O_and_cannot_overwrite_auto_record(self):
        values = [None] * 19
        values[3:7] = ["KE8001", "ø41×34.5×41", "ø41×34.5", "34.5-0.2"]
        values[8] = "41±0.1"
        values[9] = "焊接管"
        values[12:19] = [41, 34.5, .0415, .00025, .003, 1, .1353899503125]
        row = row_from_2026(values, 10)
        self.assertEqual(row.weight_length_mm, 41.5)
        self.assertEqual(row.blank_length_text, "41±0.1")
        with connect(self.path) as connection:
            repository = TubeRepository(connection)
            repository.import_rows([row], actor="test")
            connection.commit()
            record = dict(connection.execute("SELECT * FROM tube_items WHERE code='KE8001'").fetchone())
        self.assertEqual(record["weight_mode"], "manual")
        self.service.save({**record, "weight_mode": "auto"}, actor="test")
        with self.assertRaisesRegex(ValueError, "自动计重"):
            with TubeUnitOfWork(self.path) as unit:
                unit.repository.import_rows([row], actor="test")
                unit.commit()
        self.assertEqual(self.service.get_item(record["id"])["weight_mode"], "auto")

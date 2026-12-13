"""Run unittest discovery once and verify that the pricing checks actually ran."""
from __future__ import annotations

import argparse
import os
import shutil
import sys
import unittest


# All tests in these modules must pass. Pin the high-risk cases by name so that
# removing a check cannot be masked by a different test passing in its module.
PRICING_MODULES = {
    "tests.test_costing_domain": (
        "test_real_packaging_weight_piece_and_credit_rules_are_separate",
        "test_missing_is_not_zero_and_approved_zero_is_intentional",
        "test_weight_quantity_and_processing_fee_are_per_piece",
    ),
    "tests.test_costing_pricing": (
        "test_minimum_reserves_management_and_profit_then_applies_tax_multiplier",
        "test_minimum_uses_approved_cost_after_actual_scrap_credit",
        "test_exact_cent_boundary_survives_repeating_carton_fractions_without_hiding_real_overages",
        "test_multiple_cartons_are_summed_before_rounding_in_both_cost_and_supply_scope",
        "test_manual_price_survives_cost_changes_and_blank_returns_to_automatic",
        "test_unknown_and_negative_net_cost_have_no_automatic_sale_price",
    ),
    "tests.test_costing_material_prices": (
        "test_one_grade_crosses_component_codes_and_preserves_other_charges_and_overrides",
        "test_stale_master_or_cost_version_and_auditing_failure_roll_back_every_sheet",
        "test_authenticated_preview_csrf_signed_confirmation_and_real_write",
    ),
    "tests.test_costing_material_category_safety": (
        "test_same_code_updates_only_stamped_parts_across_standard_and_custom_groups",
        "test_mixed_pair_blocks_both_members_and_a_stale_preview_cannot_update_either_side",
        "test_transferred_rows_keep_identity_and_use_their_pricing_group_for_maintenance",
    ),
    "tests.test_costing_quote_scope_safety": (
        "test_legacy_section_conflicts_block_component_omission_and_copy",
        "test_aggregate_components_without_punctuation_require_review",
        "test_legacy_packaging_headings_follow_each_switch_on_a_converted_bushing",
        "test_unassigned_materials_with_sizes_and_shared_material_totals_are_not_labor",
    ),
    "tests.test_costing_shared_part_categories": (
        "test_editor_selection",
        "test_both_sides_drop_legacy_fees_without_changing_an_independent_component",
        "test_omitting_the_replacement_category_cannot_save_unrecognized_shared_fees",
    ),
    "tests.test_costing_editor_roundtrip": (
        "test_all_64_scopes_for_saved_builtin_and_renamed_custom_categories",
        "test_clear_original_override_even_after_reselecting_the_same_category",
        "test_carton_reference_clears_previous_inner_role_without_changing_outer_category",
        "test_disabled_category_cannot_enter_a_new_mirror_or_a_newly_linked_peer_row",
        "test_disabled_standard_category_cannot_silently_discard_a_manual_selection",
        "test_foreign_custom_category_cannot_inherit_local_homonym",
        "test_new_preview_validates_the_same_category_identity_and_version_as_save",
    ),
    "tests.test_costing_category_identity": (
        "test_reused_name_selects_new_identity_after_reload_and_changes_actual_quote",
        "test_stale_selection_or_wrong_version_cannot_mutate_either_side",
    ),
    "tests.test_costing_category_management_web": ("test_management_requires_admin_even_for_cost_editors",),
    "tests.test_costing_bushing_conversion": (
        "test_category_switches",
        "test_kind_only_converts_known_work_and_preserves_packaging_freight_and_unknown_lines",
    ),
    "tests.test_costing_line_categories": (
        "test_cannot_persist_unmatched_categories_even_when_skipping_browser_validation",
        "test_standalone_component_costs_do_not_need_an_extra_body_coating",
    ),
    "tests.test_costing_quote_category_regressions": (
        "test_shared_packaging_labor_follows_either_option_exactly_once",
        "test_copy_requires_review_only_if_removing_the_manual_role_changes_the_quote",
    ),
    "tests.test_costing_quote_scenarios": (
        "test_actual_scrap_only_follows_retained_components_and_old_blank_scrap",
        "test_all_32_combinations_and_full_sheet_approved_price",
        "test_component_quotes_include_general_assembly_and_follow_each_optional_charge",
    ),
    "tests.test_costing_js": ("test_costing_editor_state_helpers",),
    "tests.test_costing_gate": (
        "test_missing_price_case_cannot_be_replaced_by_an_unrelated_success",
        "test_empty_js_file_is_not_a_passing_test",
    ),
}


class PricingResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.covered: dict[str, set[str]] = {}
        self.checked = 0

    def addSuccess(self, test: unittest.TestCase) -> None:
        super().addSuccess(test)
        module = type(test).__module__
        if module in PRICING_MODULES:
            self.covered.setdefault(module, set()).add(test.id().rsplit(".", 1)[-1])
            self.checked += 1

    def omissions(self) -> list[str]:
        missing = [f"{module}.{method}" for module, methods in PRICING_MODULES.items()
                   for method in methods if method not in self.covered.get(module, set())]
        for test, reason in [*self.skipped, *self.expectedFailures]:
            if any(module + "." in test.id() for module in PRICING_MODULES):
                missing.append(f"{test.id()} ({reason})")
        return missing


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--costing", action="store_true")
    args = parser.parse_args()
    if os.environ.get("BLD_TEST_ISOLATION") != "1":
        raise SystemExit("请使用 uv run python scripts/verify.py 启动隔离测试。")
    if not shutil.which("node"):
        raise SystemExit("成本报价门禁需要 Node.js 执行编辑器检查，不能跳过。")
    loader = unittest.defaultTestLoader
    suite = (loader.loadTestsFromNames(list(PRICING_MODULES)) if args.costing
             else loader.discover("tests", top_level_dir="."))
    result = unittest.TextTestRunner(verbosity=2, resultclass=PricingResult).run(suite)
    assert isinstance(result, PricingResult)
    missing = result.omissions()
    if missing:
        print("成本报价门禁存在未通过或跳过的必测项", *missing, sep="\n", file=sys.stderr)
    if missing or not result.wasSuccessful():
        return 1
    print(f"成本报价门禁通过，{len(result.covered)} 个模块、{result.checked} 项测试，未跳过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

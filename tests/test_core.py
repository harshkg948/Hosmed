"""Unit tests for Hosmed deterministic math tools and guardrail evaluator."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from agents.orchestrator import run_orchestrator
from app import (
    approve_and_execute_plan,
    build_overview_payload,
    reset_live_state,
    toggle_outbreak_spike,
)
from core.evaluator import validate_transfer_proposal
from core.math_tools import (
    calculate_burn_velocity,
    calculate_donor_safe_surplus,
    compute_usable_expiry_cap,
    generate_split_transfer_plan,
    predict_days_to_stockout,
)

DATA_DIR = Path(__file__).resolve().parent.parent / "data"


def load_fixture_data() -> tuple[list[dict], list[dict]]:
    with (DATA_DIR / "hospitals.json").open("r", encoding="utf-8") as f:
        hospitals = json.load(f)
    with (DATA_DIR / "inventory_batches.json").open("r", encoding="utf-8") as f:
        batches = json.load(f)
    return hospitals, batches


class TestHosmedCore(unittest.TestCase):
    def setUp(self) -> None:
        self.hospitals, self.batches = load_fixture_data()
        self.hosp_map = {h["hospital_id"]: h for h in self.hospitals}

    def test_hosp_a_surge_velocity_and_sub_24h_stockout(self) -> None:
        usage_a = self.hosp_map["HOSP_A"]["medicine_usage"]["MED_X"]["last_7d_usage"]
        burn = calculate_burn_velocity(usage_a)

        self.assertTrue(burn["is_surging"])
        self.assertGreater(burn["trend_slope"], 1.5)
        self.assertGreater(burn["projected_daily_burn"], 12.0)

        runway = predict_days_to_stockout(12, burn["projected_daily_burn"])
        self.assertLess(runway, 1.0)

        steady_burn = calculate_burn_velocity([4, 4, 4, 4, 4, 4, 4])
        self.assertFalse(steady_burn["is_surging"])
        self.assertEqual(steady_burn["trend_slope"], 0.0)
        self.assertEqual(steady_burn["projected_daily_burn"], 4.0)

    def test_compute_usable_expiry_cap(self) -> None:
        self.assertEqual(compute_usable_expiry_cap(6, 4.5), 27)
        self.assertEqual(compute_usable_expiry_cap(6, 13.79), 82)
        self.assertEqual(compute_usable_expiry_cap(0, 10.0), 0)
        self.assertEqual(compute_usable_expiry_cap(10, 0.0), 0)

    def test_donor_safe_surplus_fefo_hosp_b(self) -> None:
        b_batches = [
            b
            for b in self.batches
            if b["hospital_id"] == "HOSP_B" and b["medicine_id"] == "MED_X"
        ]
        surplus = calculate_donor_safe_surplus(b_batches, daily_burn=5.0, safety_buffer_days=5)

        self.assertEqual(surplus["total_units"], 75)
        self.assertEqual(surplus["locked_safety_units"], 25)
        self.assertEqual(surplus["total_transferable_units"], 50)

        # FEFO order: 6-day batch (40) fully transferable first, 90-day batch holds the 25-unit lock.
        fefo = surplus["batches_fefo"]
        self.assertEqual(fefo[0]["batch_id"], "BATCH_B_X1")
        self.assertEqual(fefo[0]["transferable_units"], 40)
        self.assertEqual(fefo[1]["batch_id"], "BATCH_B_X2")
        self.assertEqual(fefo[1]["locked_units"], 25)
        self.assertEqual(fefo[1]["transferable_units"], 10)

    def test_split_transfer_plan_med_x_b_and_c_and_approved(self) -> None:
        plan = generate_split_transfer_plan("MED_X", self.hospitals, self.batches)

        # HOSP_A ranks ahead of HOSP_F due to critical <24h runway + 0.88 locality risk.
        ranked_ids = [r["hospital_id"] for r in plan["ranked_receivers"]]
        self.assertEqual(ranked_ids, ["HOSP_A", "HOSP_F"])
        self.assertEqual(plan["unfulfilled_demand"], {})

        # HOSP_A must be split-sourced from HOSP_B (50) and HOSP_C (7); D & E untouched.
        transfers_to_a = [t for t in plan["transfers"] if t["to_hospital_id"] == "HOSP_A"]
        donors_for_a = {t["from_hospital_id"] for t in transfers_to_a}
        self.assertEqual(donors_for_a, {"HOSP_B", "HOSP_C"})
        self.assertEqual(sum(t["units"] for t in transfers_to_a), 57)

        all_donors = {t["from_hospital_id"] for t in plan["transfers"]}
        self.assertNotIn("HOSP_D", all_donors)
        self.assertNotIn("HOSP_E", all_donors)

        # Before vs. After runway checks for every involved facility.
        comparison = plan["facility_runway_comparison"]
        self.assertEqual(set(comparison.keys()), {"HOSP_A", "HOSP_B", "HOSP_C", "HOSP_F"})
        self.assertLess(comparison["HOSP_A"]["before_runway_days"], 1.0)
        self.assertGreaterEqual(comparison["HOSP_A"]["after_runway_days"], 5.0)
        self.assertGreaterEqual(comparison["HOSP_B"]["after_runway_days"], 5.0)
        self.assertGreaterEqual(comparison["HOSP_C"]["after_runway_days"], 5.0)
        self.assertGreaterEqual(comparison["HOSP_F"]["after_runway_days"], 5.0)

        eval_result = validate_transfer_proposal(plan, self.hospitals, self.batches)
        self.assertTrue(eval_result["approved"])
        self.assertEqual(eval_result["violations"], [])
        self.assertEqual(eval_result["clearance_recommendations"], [])

    def test_med_y_flags_unallocated_near_expiry_for_clearance(self) -> None:
        plan = generate_split_transfer_plan("MED_Y", self.hospitals, self.batches)
        eval_result = validate_transfer_proposal(plan, self.hospitals, self.batches)

        self.assertTrue(eval_result["approved"])
        self.assertEqual(eval_result["violations"], [])
        self.assertGreaterEqual(len(eval_result["clearance_recommendations"]), 1)

        rec = eval_result["clearance_recommendations"][0]
        self.assertEqual(rec["batch_id"], "BATCH_B_Y1")
        self.assertEqual(rec["recommended_action"], "Vendor Return / Bulk Clearance")
        self.assertGreater(rec["clearance_units"], 0)

    def test_evaluator_blocks_hosp_d_buffer_violation(self) -> None:
        bad_plan = {
            "medicine_id": "MED_X",
            "transfers": [
                {
                    "from_hospital_id": "HOSP_D",
                    "to_hospital_id": "HOSP_A",
                    "batch_id": "BATCH_D_X1",
                    "medicine_id": "MED_X",
                    "units": 5,
                }
            ],
        }
        eval_result = validate_transfer_proposal(bad_plan, self.hospitals, self.batches)

        self.assertFalse(eval_result["approved"])
        self.assertTrue(
            any("HOSP_D" in v and "safety buffer" in v for v in eval_result["violations"])
        )

    def test_evaluator_blocks_expiry_cap_violation(self) -> None:
        # For MED_Y, HOSP_A burns ~4.09/day -> 6-day usable cap is 24 units, not 40.
        bad_expiry_plan = {
            "medicine_id": "MED_Y",
            "transfers": [
                {
                    "from_hospital_id": "HOSP_B",
                    "to_hospital_id": "HOSP_A",
                    "batch_id": "BATCH_B_Y1",
                    "medicine_id": "MED_Y",
                    "units": 40,
                }
            ],
        }
        eval_result = validate_transfer_proposal(bad_expiry_plan, self.hospitals, self.batches)

        self.assertFalse(eval_result["approved"])
        self.assertTrue(
            any("Expiry cap exceeded" in v and "BATCH_B_Y1" in v for v in eval_result["violations"])
        )

    def test_evaluator_blocks_cumulative_near_expiry_cap(self) -> None:
        # Two separate 6-day batches totaling 30 units exceed HOSP_A's 24-unit cap for MED_Y.
        extra_batches = list(self.batches) + [
            {
                "batch_id": "BATCH_C_Y_SHORT",
                "hospital_id": "HOSP_C",
                "medicine_id": "MED_Y",
                "medicine_name": "Medicine Y (Dengue NS1 Rapid Kit)",
                "units": 20,
                "expiry_days_remaining": 6,
            }
        ]
        bad_agg_plan = {
            "medicine_id": "MED_Y",
            "transfers": [
                {
                    "from_hospital_id": "HOSP_B",
                    "to_hospital_id": "HOSP_A",
                    "batch_id": "BATCH_B_Y1",
                    "medicine_id": "MED_Y",
                    "units": 15,
                },
                {
                    "from_hospital_id": "HOSP_C",
                    "to_hospital_id": "HOSP_A",
                    "batch_id": "BATCH_C_Y_SHORT",
                    "medicine_id": "MED_Y",
                    "units": 15,
                },
            ],
        }
        eval_result = validate_transfer_proposal(bad_agg_plan, self.hospitals, extra_batches)
        self.assertFalse(eval_result["approved"])
        self.assertTrue(any("Cumulative near-expiry cap exceeded" in v for v in eval_result["violations"]))

    def test_orchestrator_reasoning_and_hitl_execution_flow(self) -> None:
        orch = run_orchestrator("MED_X", self.hospitals, self.batches)
        self.assertTrue(orch["voucher_id"].startswith("VCH-MED_X"))
        self.assertGreaterEqual(len(orch["tool_trace"]), 4)
        just = orch["transfer_justification"]
        self.assertIn("HOSP_B", just["split_sourcing_reason"])
        self.assertIn("HOSP_C", just["split_sourcing_reason"])
        self.assertIn("HOSP_D", just["buffer_guardrail_reason"])

        reset_live_state()
        status, after_payload = approve_and_execute_plan("MED_X")
        self.assertEqual(status, 200)
        self.assertEqual(len(after_payload["audit_log"]), 1)
        med_x = after_payload["medicines"]["MED_X"]
        self.assertTrue(med_x["executed"])
        hosp_a_after = next(h for h in med_x["hospitals"] if h["hospital_id"] == "HOSP_A")
        self.assertEqual(hosp_a_after["before_units"], 69)
        self.assertGreaterEqual(hosp_a_after["before_runway_days"], 5.0)

        reset_payload = reset_live_state()
        hosp_a_reset = next(
            h for h in reset_payload["medicines"]["MED_X"]["hospitals"] if h["hospital_id"] == "HOSP_A"
        )
        self.assertEqual(hosp_a_reset["before_units"], 12)
        self.assertLess(hosp_a_reset["before_runway_days"], 1.0)

        # Toggle outbreak spike off -> baseline calm usage, then back on -> critical surge.
        calm_payload = toggle_outbreak_spike()
        self.assertFalse(calm_payload["outbreak_active"])
        hosp_a_calm = next(
            h for h in calm_payload["medicines"]["MED_X"]["hospitals"] if h["hospital_id"] == "HOSP_A"
        )
        self.assertGreaterEqual(hosp_a_calm["before_runway_days"], 2.0)

        spike_payload = toggle_outbreak_spike()
        self.assertTrue(spike_payload["outbreak_active"])
        hosp_a_spike = next(
            h for h in spike_payload["medicines"]["MED_X"]["hospitals"] if h["hospital_id"] == "HOSP_A"
        )
        self.assertLess(hosp_a_spike["before_runway_days"], 1.0)


if __name__ == "__main__":
    unittest.main()

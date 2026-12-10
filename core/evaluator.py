"""Deterministic guardrail evaluator for Hosmed transfer proposals."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from core.math_tools import (
    calculate_burn_velocity,
    compute_usable_expiry_cap,
    predict_days_to_stockout,
)

NEAR_EXPIRY_THRESHOLD_DAYS = 7


def _hospital_projected_burn(hospital: dict[str, Any], medicine_id: str) -> float:
    """Return projected daily burn for a hospital and medicine."""
    usage_entry = hospital.get("medicine_usage", {}).get(medicine_id)
    if not usage_entry:
        raise ValueError(
            f"Hospital '{hospital['hospital_id']}' missing medicine_usage for '{medicine_id}'."
        )
    return float(calculate_burn_velocity(usage_entry["last_7d_usage"])["projected_daily_burn"])


def validate_transfer_proposal(
    plan: dict[str, Any],
    hospitals: list[dict[str, Any]],
    batches: list[dict[str, Any]],
    near_expiry_days: int = NEAR_EXPIRY_THRESHOLD_DAYS,
) -> dict[str, Any]:
    """Validate donor safety buffers, usable expiry caps, and flag unallocated near-expiry stock."""
    hospital_map = {h["hospital_id"]: h for h in hospitals}
    batch_map = {b["batch_id"]: b for b in batches}
    transfers = plan.get("transfers", [])

    violations: list[str] = []
    batch_outgoing: dict[str, int] = defaultdict(int)
    batch_to_receiver: dict[tuple[str, str], int] = defaultdict(int)
    hosp_med_delta: dict[tuple[str, str], int] = defaultdict(int)
    donor_med_pairs: set[tuple[str, str]] = set()

    for idx, transfer in enumerate(transfers):
        donor_id = transfer.get("from_hospital_id")
        recv_id = transfer.get("to_hospital_id")
        batch_id = transfer.get("batch_id")
        units = int(transfer.get("units", 0))

        if units <= 0:
            violations.append(f"Transfer #{idx} has non-positive units ({units}).")
            continue
        if donor_id not in hospital_map:
            violations.append(f"Transfer #{idx} references unknown donor '{donor_id}'.")
            continue
        if recv_id not in hospital_map:
            violations.append(f"Transfer #{idx} references unknown receiver '{recv_id}'.")
            continue
        if donor_id == recv_id:
            violations.append(f"Transfer #{idx} has identical donor and receiver '{donor_id}'.")
            continue
        if batch_id not in batch_map:
            violations.append(f"Transfer #{idx} references unknown batch '{batch_id}'.")
            continue

        batch = batch_map[batch_id]
        med_id = transfer.get("medicine_id") or batch["medicine_id"]

        if batch["hospital_id"] != donor_id:
            violations.append(
                f"Transfer #{idx} donor '{donor_id}' does not own batch '{batch_id}' "
                f"(owned by '{batch['hospital_id']}')."
            )
            continue
        if batch["medicine_id"] != med_id:
            violations.append(
                f"Transfer #{idx} medicine '{med_id}' does not match batch '{batch_id}' "
                f"('{batch['medicine_id']}')."
            )
            continue
        if int(batch.get("expiry_days_remaining", 0)) <= 0:
            violations.append(
                f"Transfer #{idx} attempts to transfer expired batch '{batch_id}'."
            )
            continue

        batch_outgoing[batch_id] += units
        batch_to_receiver[(batch_id, recv_id)] += units
        hosp_med_delta[(donor_id, med_id)] -= units
        hosp_med_delta[(recv_id, med_id)] += units
        donor_med_pairs.add((donor_id, med_id))

    # 1. Verify no batch is over-allocated.
    for batch_id, out_units in sorted(batch_outgoing.items()):
        avail = int(batch_map[batch_id]["units"])
        if out_units > avail:
            violations.append(
                f"Batch '{batch_id}' over-allocated: proposed {out_units} units exceeds "
                f"available {avail} units."
            )

    # 2. Verify zero donors drop below safety_buffer_days post-transfer.
    hosp_med_stock: dict[tuple[str, str], int] = defaultdict(int)
    for b in batches:
        if int(b.get("expiry_days_remaining", 0)) > 0:
            hosp_med_stock[(b["hospital_id"], b["medicine_id"])] += int(b["units"])

    for donor_id, med_id in sorted(donor_med_pairs):
        donor = hospital_map[donor_id]
        safety_days = int(donor.get("safety_buffer_days", 5))
        daily_burn = _hospital_projected_burn(donor, med_id)
        before_units = hosp_med_stock[(donor_id, med_id)]
        post_units = before_units + hosp_med_delta[(donor_id, med_id)]
        post_runway = predict_days_to_stockout(post_units, daily_burn)

        if post_runway + 1e-9 < safety_days:
            violations.append(
                f"Donor '{donor_id}' safety buffer violation for '{med_id}': "
                f"post-transfer runway {post_runway:.2f} days ({post_units} units @ "
                f"{daily_burn:.2f}/day) drops below {safety_days}-day safety buffer."
            )

    # 3. Verify no batch transfer (or cumulative near-expiry allocation) exceeds receiver's usable expiry cap.
    receiver_expiring_allocs: dict[tuple[str, str], list[tuple[int, int, str]]] = defaultdict(list)
    for (batch_id, recv_id), units in sorted(batch_to_receiver.items()):
        batch = batch_map[batch_id]
        med_id = batch["medicine_id"]
        exp_days = int(batch["expiry_days_remaining"])
        recv_hosp = hospital_map[recv_id]
        recv_burn = _hospital_projected_burn(recv_hosp, med_id)
        cap = compute_usable_expiry_cap(exp_days, recv_burn)

        if units > cap:
            violations.append(
                f"Expiry cap exceeded for batch '{batch_id}' -> '{recv_id}': "
                f"proposed {units} units exceeds usable expiry cap of {cap} units "
                f"({exp_days} days * {recv_burn:.2f}/day)."
            )
        elif exp_days <= near_expiry_days:
            receiver_expiring_allocs[(recv_id, med_id)].append((exp_days, units, batch_id))

    for (recv_id, med_id), items in sorted(receiver_expiring_allocs.items()):
        if len(items) <= 1:
            continue
        recv_burn = _hospital_projected_burn(hospital_map[recv_id], med_id)
        max_exp = max(exp for exp, _, _ in items)
        total_near_expiry = sum(u for _, u, _ in items)
        agg_cap = compute_usable_expiry_cap(max_exp, recv_burn)
        if total_near_expiry > agg_cap:
            violations.append(
                f"Cumulative near-expiry cap exceeded for '{recv_id}' ({med_id}): "
                f"{total_near_expiry} units across {len(items)} batches exceed {agg_cap}u "
                f"consumable within {max_exp} days."
            )

    # 4. Flag unallocated near-expiry units that exceed local consumption before expiry.
    scoped_medicine_id = plan.get("medicine_id")
    clearance_recommendations: list[dict[str, Any]] = []
    for batch in sorted(batches, key=lambda b: (b["hospital_id"], b["batch_id"])):
        if scoped_medicine_id and batch["medicine_id"] != scoped_medicine_id:
            continue
        expiry_days = int(batch.get("expiry_days_remaining", 0))
        if not (0 < expiry_days <= near_expiry_days):
            continue

        allocated = batch_outgoing.get(batch["batch_id"], 0)
        unallocated = max(0, int(batch["units"]) - allocated)
        if unallocated <= 0:
            continue

        hosp_id = batch["hospital_id"]
        med_id = batch["medicine_id"]
        local_burn = _hospital_projected_burn(hospital_map[hosp_id], med_id)
        local_consumable = compute_usable_expiry_cap(expiry_days, local_burn)
        at_risk_units = unallocated - local_consumable

        if at_risk_units > 0:
            clearance_recommendations.append(
                {
                    "hospital_id": hosp_id,
                    "medicine_id": med_id,
                    "batch_id": batch["batch_id"],
                    "expiry_days_remaining": expiry_days,
                    "unallocated_units": unallocated,
                    "local_consumable_units": local_consumable,
                    "clearance_units": at_risk_units,
                    "recommended_action": "Vendor Return / Bulk Clearance",
                }
            )

    return {
        "approved": len(violations) == 0,
        "violations": violations,
        "clearance_recommendations": clearance_recommendations,
    }

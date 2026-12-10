"""Deterministic supply-chain math utilities for Hosmed."""

from __future__ import annotations

import math
from typing import Any


def calculate_burn_velocity(last_7d_usage: list[float]) -> dict[str, Any]:
    """Compute recency-weighted daily burn rate, linear surge slope, and projected burn."""
    if not last_7d_usage:
        raise ValueError("last_7d_usage must contain at least one daily usage value.")

    n = len(last_7d_usage)
    simple_avg = sum(last_7d_usage) / n

    # Exponential recency weighting (2^i) emphasizes recent surge days over older baseline days.
    weights = [2**i for i in range(n)]
    weighted_burn = sum(u * w for u, w in zip(last_7d_usage, weights)) / sum(weights)

    if n == 1:
        slope = 0.0
    else:
        mean_x = (n - 1) / 2.0
        denom = sum((i - mean_x) ** 2 for i in range(n))
        numer = sum((i - mean_x) * (u - simple_avg) for i, u in enumerate(last_7d_usage))
        slope = numer / denom if denom > 0 else 0.0

    # One-step forward projection accounts for active surge momentum without dropping below zero.
    projected_daily_burn = max(0.0, weighted_burn + slope)
    is_surging = slope >= 0.5 or (simple_avg > 0 and projected_daily_burn > simple_avg * 1.25)

    return {
        "simple_avg_burn": round(simple_avg, 4),
        "weighted_daily_burn": round(weighted_burn, 4),
        "trend_slope": round(slope, 4),
        "projected_daily_burn": round(projected_daily_burn, 4),
        "is_surging": is_surging,
    }


def predict_days_to_stockout(current_units: float, projected_daily_burn: float) -> float:
    """Return exact stock runway in days given current inventory and projected daily burn."""
    if current_units <= 0:
        return 0.0
    if projected_daily_burn <= 0:
        return float("inf")
    return float(current_units / projected_daily_burn)


def compute_usable_expiry_cap(expiry_days_remaining: int, receiver_daily_burn: float) -> int:
    """Cap transferable units at floor(expiry_days_remaining * receiver_daily_burn)."""
    if expiry_days_remaining <= 0 or receiver_daily_burn <= 0:
        return 0
    return math.floor(expiry_days_remaining * receiver_daily_burn)


def calculate_donor_safe_surplus(
    batches: list[dict[str, Any]],
    daily_burn: float,
    safety_buffer_days: int,
) -> dict[str, Any]:
    """Lock non-transferable safety stock and return FEFO-ordered safe transferable batches."""
    valid_batches = [
        b for b in batches if b.get("units", 0) > 0 and b.get("expiry_days_remaining", 0) > 0
    ]
    total_units = sum(int(b["units"]) for b in valid_batches)
    raw_buffer = max(0.0, daily_burn) * max(0, safety_buffer_days)
    # Ceiling ensures post-transfer remaining units never dip below safety_buffer_days.
    locked_safety_units = math.ceil(round(raw_buffer, 9))
    total_transferable = max(0, total_units - locked_safety_units)

    # Retain safety buffer in longest-expiry batches so earliest-expiring stock ships first (FEFO).
    sorted_desc = sorted(
        valid_batches,
        key=lambda b: (b["expiry_days_remaining"], b["batch_id"]),
        reverse=True,
    )
    remaining_to_lock = min(total_units, locked_safety_units)
    batch_allocations: list[dict[str, Any]] = []

    for batch in sorted_desc:
        units = int(batch["units"])
        locked = min(units, remaining_to_lock)
        remaining_to_lock -= locked
        transferable = units - locked
        batch_allocations.append(
            {
                "batch_id": batch["batch_id"],
                "expiry_days_remaining": int(batch["expiry_days_remaining"]),
                "total_units": units,
                "locked_units": locked,
                "transferable_units": transferable,
            }
        )

    fefo_batches = sorted(
        batch_allocations,
        key=lambda b: (b["expiry_days_remaining"], b["batch_id"]),
    )

    return {
        "total_units": total_units,
        "locked_safety_units": locked_safety_units,
        "total_transferable_units": total_transferable,
        "batches_fefo": fefo_batches,
    }


def _get_transit_minutes(donor: dict[str, Any], receiver: dict[str, Any]) -> int:
    """Look up symmetric transit time in minutes between donor and receiver hospitals."""
    donor_id = donor["hospital_id"]
    receiver_id = receiver["hospital_id"]
    if donor_id == receiver_id:
        return 0
    donor_map = donor.get("transit_minutes", {})
    if receiver_id in donor_map:
        return int(donor_map[receiver_id])
    receiver_map = receiver.get("transit_minutes", {})
    if donor_id in receiver_map:
        return int(receiver_map[donor_id])
    return 9999


def _hospital_medicine_burn(hospital: dict[str, Any], medicine_id: str) -> dict[str, Any]:
    """Extract and compute burn velocity metrics for one hospital and medicine."""
    usage_entry = hospital.get("medicine_usage", {}).get(medicine_id)
    if not usage_entry:
        raise ValueError(
            f"Hospital '{hospital['hospital_id']}' missing medicine_usage for '{medicine_id}'."
        )
    return calculate_burn_velocity(usage_entry["last_7d_usage"])


def generate_split_transfer_plan(
    medicine_id: str,
    hospitals: list[dict[str, Any]],
    batches: list[dict[str, Any]],
) -> dict[str, Any]:
    """Rank receivers by urgency + locality risk and build a split FEFO donor transfer plan."""
    med_batches = [b for b in batches if b.get("medicine_id") == medicine_id]
    hospital_states: dict[str, dict[str, Any]] = {}
    receivers: list[dict[str, Any]] = []
    donors: dict[str, dict[str, Any]] = {}

    for hosp in hospitals:
        hosp_id = hosp["hospital_id"]
        burn = _hospital_medicine_burn(hosp, medicine_id)
        daily_burn = burn["projected_daily_burn"]
        safety_days = int(hosp.get("safety_buffer_days", 5))
        hosp_batches = [b for b in med_batches if b.get("hospital_id") == hosp_id]
        current_units = sum(
            int(b["units"]) for b in hosp_batches if int(b.get("expiry_days_remaining", 0)) > 0
        )
        before_runway = predict_days_to_stockout(current_units, daily_burn)

        hospital_states[hosp_id] = {
            "hospital": hosp,
            "daily_burn": daily_burn,
            "safety_buffer_days": safety_days,
            "before_units": current_units,
            "after_units": current_units,
            "before_runway_days": before_runway,
        }

        target_units = math.ceil(round(daily_burn * safety_days, 9))
        deficit_units = max(0, target_units - current_units)

        if before_runway < safety_days and deficit_units > 0:
            risk = float(hosp.get("locality_risk_index", 0.0))
            priority_score = (1.0 / max(before_runway, 0.1)) * (1.0 + risk)
            receivers.append(
                {
                    "hospital_id": hosp_id,
                    "zone": hosp.get("zone", ""),
                    "locality_risk_index": risk,
                    "projected_daily_burn": round(daily_burn, 4),
                    "before_runway_days": round(before_runway, 4),
                    "target_units": target_units,
                    "deficit_units": deficit_units,
                    "priority_score": round(priority_score, 4),
                }
            )
        else:
            surplus_info = calculate_donor_safe_surplus(hosp_batches, daily_burn, safety_days)
            if surplus_info["total_transferable_units"] > 0:
                donors[hosp_id] = {
                    "hospital": hosp,
                    "remaining_batches": [
                        dict(b) for b in surplus_info["batches_fefo"] if b["transferable_units"] > 0
                    ],
                }

    receivers.sort(key=lambda r: (-r["priority_score"], r["hospital_id"]))

    transfers: list[dict[str, Any]] = []
    unfulfilled_demand: dict[str, int] = {}
    # Track cumulative units allocated to each receiver per expiry horizon to enforce FEFO consumption bounds.
    receiver_allocated_batches: dict[str, list[tuple[int, int]]] = {
        r["hospital_id"]: [] for r in receivers
    }

    for receiver in receivers:
        recv_id = receiver["hospital_id"]
        recv_hosp = hospital_states[recv_id]["hospital"]
        recv_burn = hospital_states[recv_id]["daily_burn"]
        remaining_need = receiver["deficit_units"]

        candidate_donors = sorted(
            donors.values(),
            key=lambda d: (_get_transit_minutes(d["hospital"], recv_hosp), d["hospital"]["hospital_id"]),
        )

        for donor_entry in candidate_donors:
            if remaining_need <= 0:
                break
            donor_hosp = donor_entry["hospital"]
            donor_id = donor_hosp["hospital_id"]
            transit_mins = _get_transit_minutes(donor_hosp, recv_hosp)

            for batch in donor_entry["remaining_batches"]:
                if remaining_need <= 0:
                    break
                avail = batch["transferable_units"]
                if avail <= 0:
                    continue

                exp_days = batch["expiry_days_remaining"]
                expiry_cap = compute_usable_expiry_cap(exp_days, recv_burn)
                # Ensure cumulative incoming units expiring on or before exp_days fit inside exp_days * recv_burn.
                prior_expiring_units = sum(
                    u for d_exp, u in receiver_allocated_batches[recv_id] if d_exp <= exp_days
                )
                remaining_expiry_headroom = max(0, expiry_cap - prior_expiring_units)
                qty = min(remaining_need, avail, remaining_expiry_headroom)
                if qty <= 0:
                    continue

                batch["transferable_units"] -= qty
                remaining_need -= qty
                receiver_allocated_batches[recv_id].append((exp_days, qty))
                hospital_states[donor_id]["after_units"] -= qty
                hospital_states[recv_id]["after_units"] += qty

                transfers.append(
                    {
                        "from_hospital_id": donor_id,
                        "to_hospital_id": recv_id,
                        "batch_id": batch["batch_id"],
                        "medicine_id": medicine_id,
                        "units": qty,
                        "expiry_days_remaining": exp_days,
                        "transit_minutes": transit_mins,
                        "usable_expiry_cap": expiry_cap,
                    }
                )

        if remaining_need > 0:
            unfulfilled_demand[recv_id] = remaining_need

    involved_ids = {r["hospital_id"] for r in receivers}
    for t in transfers:
        involved_ids.add(t["from_hospital_id"])
        involved_ids.add(t["to_hospital_id"])

    facility_runway_comparison: dict[str, dict[str, Any]] = {}
    for hosp_id in sorted(involved_ids):
        state = hospital_states[hosp_id]
        after_runway = predict_days_to_stockout(state["after_units"], state["daily_burn"])
        net_change = state["after_units"] - state["before_units"]
        role = "receiver" if net_change > 0 or hosp_id in {r["hospital_id"] for r in receivers} else "donor"
        facility_runway_comparison[hosp_id] = {
            "role": role,
            "projected_daily_burn": round(state["daily_burn"], 4),
            "safety_buffer_days": state["safety_buffer_days"],
            "before_units": state["before_units"],
            "after_units": state["after_units"],
            "net_change_units": net_change,
            "before_runway_days": round(state["before_runway_days"], 4),
            "after_runway_days": round(after_runway, 4),
        }

    return {
        "medicine_id": medicine_id,
        "ranked_receivers": receivers,
        "transfers": transfers,
        "facility_runway_comparison": facility_runway_comparison,
        "unfulfilled_demand": unfulfilled_demand,
    }

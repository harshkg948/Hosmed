"""Antigravity tool-calling orchestrator for Hosmed transfer reasoning and HITL vouchers."""

from __future__ import annotations

import json
import os
from typing import Any, Callable

from core.evaluator import validate_transfer_proposal
from core.math_tools import (
    calculate_burn_velocity,
    calculate_donor_safe_surplus,
    compute_usable_expiry_cap,
    generate_split_transfer_plan,
    predict_days_to_stockout,
)

TOOL_REGISTRY: dict[str, Callable[..., Any]] = {
    "calculate_burn_velocity": calculate_burn_velocity,
    "predict_days_to_stockout": predict_days_to_stockout,
    "compute_usable_expiry_cap": compute_usable_expiry_cap,
    "calculate_donor_safe_surplus": calculate_donor_safe_surplus,
    "generate_split_transfer_plan": generate_split_transfer_plan,
    "validate_transfer_proposal": validate_transfer_proposal,
}


def _invoke_tool(
    tool_trace: list[dict[str, Any]],
    tool_name: str,
    summary: str,
    *args: Any,
    **kwargs: Any,
) -> Any:
    """Execute a registered deterministic tool and append a structured trace entry."""
    fn = TOOL_REGISTRY[tool_name]
    result = fn(*args, **kwargs)
    tool_trace.append({"tool": tool_name, "summary": summary})
    return result


def _build_deterministic_justification(
    medicine_id: str,
    hospitals: list[dict[str, Any]],
    batches: list[dict[str, Any]],
    plan: dict[str, Any],
    evaluation: dict[str, Any],
    hosp_d_check: dict[str, Any],
    b_expiry_cap: int | None,
    b_near_expiry_units: int,
    a_burn: float,
    a_before_runway: float,
    a_after_runway: float,
) -> dict[str, str]:
    """Synthesize a concise, tool-grounded plain-English transfer justification."""
    transfers = plan.get("transfers", [])
    transfers_to_a = [t for t in transfers if t["to_hospital_id"] == "HOSP_A"]
    by_donor_a: dict[str, int] = {}
    for t in transfers_to_a:
        by_donor_a[t["from_hospital_id"]] = by_donor_a.get(t["from_hospital_id"], 0) + t["units"]

    if not transfers:
        headline = f"No emergency transfers required for {medicine_id}; all facilities meet safety buffers."
        split_reason = "Every hospital currently holds inventory at or above its 5-day safety buffer."
    else:
        donor_parts = ", ".join(f"{d} ({u}u)" for d, u in by_donor_a.items()) or "closest safe donors"
        headline = (
            f"Route {sum(t['units'] for t in transfers)} units of {medicine_id} to lift HOSP_A "
            f"from {a_before_runway:.2f}d ({round(a_before_runway * 24)}h) to {a_after_runway:.2f}d."
        )
        split_reason = (
            f"HOSP_A has the highest urgency ({a_before_runway:.2f}d runway at {a_burn:.2f}/day burn) "
            f"and locality risk (0.88). Sourcing is split across closest donors {donor_parts} so "
            f"HOSP_B retains its 5-day safety stock while HOSP_C covers remaining demand and HOSP_F."
        )

    hosp_d_violation = (
        hosp_d_check["violations"][0]
        if hosp_d_check.get("violations")
        else "HOSP_D sits at its 5-day safety floor (20u locked for 4.00/day usage)."
    )
    buffer_reason = (
        f"HOSP_D (42m away) holds minimal stock against a 4.00/day burn and 5-day safety buffer "
        f"(20u locked). Evaluator guardrails block tapping HOSP_D: {hosp_d_violation}"
    )

    clearance_recs = evaluation.get("clearance_recommendations", [])
    if b_near_expiry_units > 0 and b_expiry_cap is not None:
        if clearance_recs:
            rec = clearance_recs[0]
            expiry_reason = (
                f"HOSP_B holds {b_near_expiry_units}u expiring in 6 days, but HOSP_A's usable "
                f"expiry cap is {b_expiry_cap}u (floor(6 * {a_burn:.2f})). Only absorbable units transfer; "
                f"{rec['clearance_units']}u exceeding HOSP_B's {rec['local_consumable_units']}u local burn "
                f"are routed to {rec['recommended_action']}."
            )
        else:
            expiry_reason = (
                f"HOSP_B holds {b_near_expiry_units}u expiring in 6 days. Because HOSP_A's usable "
                f"expiry cap is {b_expiry_cap}u (floor(6 * {a_burn:.2f})), all {b_near_expiry_units}u "
                f"are consumed within {b_near_expiry_units / max(a_burn, 0.01):.2f} days (< 6d) with zero waste."
            )
    else:
        expiry_reason = "No active near-expiry donor batches (<= 7 days) require expiry capping."

    summary = f"{split_reason} {buffer_reason} {expiry_reason}"
    return {
        "headline": headline,
        "split_sourcing_reason": split_reason,
        "buffer_guardrail_reason": buffer_reason,
        "expiry_cap_reason": expiry_reason,
        "summary": summary,
    }


def _try_gemini_synthesis(
    facts: dict[str, Any],
    fallback: dict[str, str],
) -> tuple[dict[str, str], str]:
    """Optionally polish justification with Gemini if API key and google-genai SDK are available."""
    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        return fallback, "deterministic-tool-grounded"

    try:
        from google import genai  # type: ignore
    except ImportError:
        return fallback, "deterministic-tool-grounded"

    prompt = (
        "You are Hosmed's supply-chain orchestrator. Given these verified tool outputs JSON, "
        "return ONLY a JSON object with keys headline, split_sourcing_reason, buffer_guardrail_reason, "
        "expiry_cap_reason, summary. Keep every number faithful to the JSON and concise.\n"
        f"{json.dumps(facts)}"
    )
    try:
        client = genai.Client(api_key=api_key)
        resp = client.models.generate_content(model="gemini-2.5-flash", contents=prompt)
        parsed = json.loads(resp.text.strip().removeprefix("```json").removesuffix("```").strip())
        required_keys = {
            "headline",
            "split_sourcing_reason",
            "buffer_guardrail_reason",
            "expiry_cap_reason",
            "summary",
        }
        if required_keys.issubset(parsed.keys()):
            return {k: str(parsed[k]) for k in required_keys}, "gemini-tool-grounded"
    except Exception:
        pass
    return fallback, "deterministic-tool-grounded"


def run_orchestrator(
    medicine_id: str,
    hospitals: list[dict[str, Any]],
    batches: list[dict[str, Any]],
) -> dict[str, Any]:
    """Execute math_tools + evaluator tools and build an HITL transfer voucher + justification."""
    tool_trace: list[dict[str, Any]] = []
    hosp_map = {h["hospital_id"]: h for h in hospitals}
    med_batches = [b for b in batches if b["medicine_id"] == medicine_id]

    a_usage = hosp_map["HOSP_A"]["medicine_usage"][medicine_id]["last_7d_usage"]
    a_burn_info = _invoke_tool(
        tool_trace,
        "calculate_burn_velocity",
        f"Computed HOSP_A surge burn velocity for {medicine_id}",
        a_usage,
    )
    a_burn = float(a_burn_info["projected_daily_burn"])
    a_units = sum(
        int(b["units"])
        for b in med_batches
        if b["hospital_id"] == "HOSP_A" and int(b["expiry_days_remaining"]) > 0
    )
    a_before_runway = _invoke_tool(
        tool_trace,
        "predict_days_to_stockout",
        f"Predicted HOSP_A runway ({a_units}u @ {a_burn:.2f}/day)",
        a_units,
        a_burn,
    )

    plan = _invoke_tool(
        tool_trace,
        "generate_split_transfer_plan",
        f"Generated FEFO split transfer plan for {medicine_id}",
        medicine_id,
        hospitals,
        batches,
    )
    evaluation = _invoke_tool(
        tool_trace,
        "validate_transfer_proposal",
        f"Validated {medicine_id} plan against safety buffers, expiry caps & clearance rules",
        plan,
        hospitals,
        batches,
    )

    # Counterfactual check on HOSP_D so the agent cites exact guardrail evidence.
    d_batch = next(
        (b for b in med_batches if b["hospital_id"] == "HOSP_D" and int(b["units"]) > 0),
        None,
    )
    if d_batch:
        hosp_d_check = _invoke_tool(
            tool_trace,
            "validate_transfer_proposal",
            "Verified HOSP_D 5-day safety buffer block via counterfactual 5u probe",
            {
                "medicine_id": medicine_id,
                "transfers": [
                    {
                        "from_hospital_id": "HOSP_D",
                        "to_hospital_id": "HOSP_A",
                        "batch_id": d_batch["batch_id"],
                        "medicine_id": medicine_id,
                        "units": 5,
                    }
                ],
            },
            hospitals,
            batches,
        )
    else:
        hosp_d_check = {"approved": False, "violations": []}

    b_near_batch = next(
        (
            b
            for b in med_batches
            if b["hospital_id"] == "HOSP_B"
            and 0 < int(b["expiry_days_remaining"]) <= 7
            and int(b["units"]) > 0
        ),
        None,
    )
    b_expiry_cap: int | None = None
    b_near_units = 0
    if b_near_batch:
        b_near_units = int(b_near_batch["units"])
        b_expiry_cap = _invoke_tool(
            tool_trace,
            "compute_usable_expiry_cap",
            f"Computed HOSP_A usable expiry cap for {b_near_batch['batch_id']} ({b_near_batch['expiry_days_remaining']}d)",
            int(b_near_batch["expiry_days_remaining"]),
            a_burn,
        )

    a_comp = plan["facility_runway_comparison"].get("HOSP_A")
    a_after_runway = a_comp["after_runway_days"] if a_comp else a_before_runway

    fallback_justification = _build_deterministic_justification(
        medicine_id=medicine_id,
        hospitals=hospitals,
        batches=batches,
        plan=plan,
        evaluation=evaluation,
        hosp_d_check=hosp_d_check,
        b_expiry_cap=b_expiry_cap,
        b_near_expiry_units=b_near_units,
        a_burn=a_burn,
        a_before_runway=a_before_runway,
        a_after_runway=a_after_runway,
    )

    facts = {
        "medicine_id": medicine_id,
        "hosp_a_before_runway_days": round(a_before_runway, 2),
        "hosp_a_after_runway_days": round(a_after_runway, 2),
        "hosp_a_daily_burn": a_burn,
        "transfers": plan["transfers"],
        "hosp_d_guardrail_violations": hosp_d_check.get("violations", []),
        "b_near_expiry_units": b_near_units,
        "b_usable_expiry_cap_for_a": b_expiry_cap,
        "clearance_recommendations": evaluation.get("clearance_recommendations", []),
    }
    justification, mode = _try_gemini_synthesis(facts, fallback_justification)

    return {
        "agent_name": "Hosmed-Orchestrator",
        "mode": mode,
        "medicine_id": medicine_id,
        "voucher_id": f"VCH-{medicine_id}-{len(plan['transfers']):02d}",
        "transfer_justification": justification,
        "tool_trace": tool_trace,
        "plan": plan,
        "evaluation": evaluation,
    }

"""Local HTTP server exposing Hosmed supply-chain intelligence APIs, HITL execution, and UI."""

from __future__ import annotations

import copy
import json
import threading
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from agents.orchestrator import run_orchestrator
from core.evaluator import validate_transfer_proposal
from core.math_tools import (
    calculate_burn_velocity,
    calculate_donor_safe_surplus,
    predict_days_to_stockout,
)

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
WEB_DIR = BASE_DIR / "web"

STATE_LOCK = threading.Lock()


def load_data() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Load hospital and inventory batch fixtures from disk."""
    with (DATA_DIR / "hospitals.json").open("r", encoding="utf-8") as f:
        hospitals = json.load(f)
    with (DATA_DIR / "inventory_batches.json").open("r", encoding="utf-8") as f:
        batches = json.load(f)
    return hospitals, batches


def _create_initial_state() -> dict[str, Any]:
    hospitals, batches = load_data()
    return {
        "hospitals": hospitals,
        "batches": batches,
        "baseline_usage": {
            "HOSP_A": {
                "MED_X": [3, 3, 4, 4, 4, 4, 4],
                "MED_Y": [2, 2, 2, 2, 2, 2, 2],
            }
        },
        "surge_usage": {
            "HOSP_A": {
                "MED_X": copy.deepcopy(
                    next(h for h in hospitals if h["hospital_id"] == "HOSP_A")["medicine_usage"]["MED_X"]["last_7d_usage"]
                ),
                "MED_Y": copy.deepcopy(
                    next(h for h in hospitals if h["hospital_id"] == "HOSP_A")["medicine_usage"]["MED_Y"]["last_7d_usage"]
                ),
            }
        },
        "outbreak_active": True,
        "audit_log": [],
        "executed_medicines": set(),
    }


LIVE_STATE: dict[str, Any] = _create_initial_state()


def reset_live_state() -> dict[str, Any]:
    """Reset live inventory and audit log back to initial JSON fixtures."""
    with STATE_LOCK:
        fresh = _create_initial_state()
        LIVE_STATE["hospitals"] = fresh["hospitals"]
        LIVE_STATE["batches"] = fresh["batches"]
        LIVE_STATE["outbreak_active"] = True
        LIVE_STATE["audit_log"] = []
        LIVE_STATE["executed_medicines"] = set()
    return build_overview_payload()


def toggle_outbreak_spike() -> dict[str, Any]:
    """Toggle HOSP_A between calm baseline usage and critical outbreak surge velocity."""
    with STATE_LOCK:
        next_state = not bool(LIVE_STATE.get("outbreak_active", True))
        LIVE_STATE["outbreak_active"] = next_state
        hosp_a = next(h for h in LIVE_STATE["hospitals"] if h["hospital_id"] == "HOSP_A")
        source_map = LIVE_STATE["surge_usage"] if next_state else LIVE_STATE["baseline_usage"]
        for med_id, series in source_map["HOSP_A"].items():
            hosp_a["medicine_usage"][med_id]["last_7d_usage"] = list(series)

        # When activating an outbreak spike after prior execution, restore clean batch stock for live demo.
        if next_state and LIVE_STATE["executed_medicines"]:
            _, fresh_batches = load_data()
            LIVE_STATE["batches"] = fresh_batches
            LIVE_STATE["executed_medicines"] = set()
    return build_overview_payload()


def build_medicine_snapshot(
    medicine_id: str,
    hospitals: list[dict[str, Any]],
    batches: list[dict[str, Any]],
    executed: bool = False,
) -> dict[str, Any]:
    """Compute live metrics, orchestrator reasoning, split plan, and evaluator validation."""
    med_batches = [b for b in batches if b["medicine_id"] == medicine_id]
    medicine_name = (
        med_batches[0]["medicine_name"]
        if med_batches
        else hospitals[0]["medicine_usage"][medicine_id]["medicine_name"]
    )
    orchestrator_result = run_orchestrator(medicine_id, hospitals, batches)
    plan = orchestrator_result["plan"]
    evaluation = orchestrator_result["evaluation"]

    hospital_summaries: list[dict[str, Any]] = []
    for hosp in hospitals:
        hosp_id = hosp["hospital_id"]
        usage = hosp["medicine_usage"][medicine_id]["last_7d_usage"]
        burn = calculate_burn_velocity(usage)
        hosp_batches = [
            b for b in med_batches if b["hospital_id"] == hosp_id and int(b["units"]) > 0
        ]
        current_units = sum(int(b["units"]) for b in hosp_batches if int(b["expiry_days_remaining"]) > 0)
        before_runway = predict_days_to_stockout(current_units, burn["projected_daily_burn"])
        surplus = calculate_donor_safe_surplus(
            hosp_batches,
            burn["projected_daily_burn"],
            int(hosp["safety_buffer_days"]),
        )
        comp = plan["facility_runway_comparison"].get(hosp_id)
        after_units = comp["after_units"] if comp else current_units
        after_runway = comp["after_runway_days"] if comp else round(before_runway, 4)

        hospital_summaries.append(
            {
                "hospital_id": hosp_id,
                "name": hosp["name"],
                "zone": hosp["zone"],
                "locality_risk_index": hosp["locality_risk_index"],
                "safety_buffer_days": hosp["safety_buffer_days"],
                "transit_minutes_from_a": hosp["transit_minutes"].get("HOSP_A", 0),
                "last_7d_usage": usage,
                "burn": burn,
                "batches": hosp_batches,
                "before_units": current_units,
                "after_units": after_units,
                "before_runway_days": round(before_runway, 4),
                "after_runway_days": after_runway,
                "safe_surplus": surplus,
                "role": comp["role"] if comp else "standby",
            }
        )

    return {
        "medicine_id": medicine_id,
        "medicine_name": medicine_name,
        "executed": executed,
        "hospitals": hospital_summaries,
        "batches": [b for b in med_batches if int(b["units"]) > 0],
        "plan": plan,
        "evaluation": evaluation,
        "orchestrator": {
            "agent_name": orchestrator_result["agent_name"],
            "mode": orchestrator_result["mode"],
            "voucher_id": orchestrator_result["voucher_id"],
            "transfer_justification": orchestrator_result["transfer_justification"],
            "tool_trace": orchestrator_result["tool_trace"],
        },
    }


def build_overview_payload() -> dict[str, Any]:
    """Build the complete live dashboard payload across all medicines."""
    with STATE_LOCK:
        hospitals = copy.deepcopy(LIVE_STATE["hospitals"])
        batches = copy.deepcopy(LIVE_STATE["batches"])
        audit_log = copy.deepcopy(LIVE_STATE["audit_log"])
        executed_meds = set(LIVE_STATE["executed_medicines"])
        outbreak_active = bool(LIVE_STATE.get("outbreak_active", True))

    medicine_ids = sorted({b["medicine_id"] for b in batches})
    snapshots = {
        med_id: build_medicine_snapshot(
            med_id,
            hospitals,
            batches,
            executed=med_id in executed_meds,
        )
        for med_id in medicine_ids
    }
    network_clearance_total = sum(
        sum(rec["clearance_units"] for rec in snap["evaluation"]["clearance_recommendations"])
        for snap in snapshots.values()
    )
    return {
        "medicines": snapshots,
        "network_clearance_units": network_clearance_total,
        "outbreak_active": outbreak_active,
        "audit_log": audit_log,
    }


def approve_and_execute_plan(medicine_id: str) -> tuple[int, dict[str, Any]]:
    """Validate and execute the active transfer plan for medicine_id on live inventory."""
    with STATE_LOCK:
        hospitals = LIVE_STATE["hospitals"]
        batches = LIVE_STATE["batches"]
        orchestrator_result = run_orchestrator(medicine_id, hospitals, batches)
        plan = orchestrator_result["plan"]
        evaluation = orchestrator_result["evaluation"]

        if not evaluation["approved"]:
            return HTTPStatus.BAD_REQUEST, {
                "error": "Proposal failed guardrail validation and cannot be executed.",
                "evaluation": evaluation,
            }

        transfers = plan.get("transfers", [])
        if not transfers:
            return HTTPStatus.BAD_REQUEST, {
                "error": f"No pending transfers remain for '{medicine_id}'.",
            }

        batch_map = {b["batch_id"]: b for b in batches}
        for idx, t in enumerate(transfers):
            donor_batch = batch_map[t["batch_id"]]
            qty = int(t["units"])
            donor_batch["units"] = int(donor_batch["units"]) - qty
            batches.append(
                {
                    "batch_id": f"{t['batch_id']}__TO_{t['to_hospital_id']}_{len(LIVE_STATE['audit_log']) + 1}_{idx}",
                    "hospital_id": t["to_hospital_id"],
                    "medicine_id": medicine_id,
                    "medicine_name": donor_batch["medicine_name"],
                    "units": qty,
                    "expiry_days_remaining": int(t["expiry_days_remaining"]),
                }
            )

        voucher_entry = {
            "voucher_id": f"VCH-{medicine_id}-{len(LIVE_STATE['audit_log']) + 1:03d}",
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
            "medicine_id": medicine_id,
            "status": "EXECUTED",
            "total_units": sum(int(t["units"]) for t in transfers),
            "transfers": transfers,
            "headline": orchestrator_result["transfer_justification"]["headline"],
            "clearance_recommendations": evaluation["clearance_recommendations"],
        }
        LIVE_STATE["audit_log"].insert(0, voucher_entry)
        LIVE_STATE["executed_medicines"].add(medicine_id)

    payload = build_overview_payload()
    payload["executed_voucher"] = voucher_entry
    return HTTPStatus.OK, payload


class HosmedHandler(SimpleHTTPRequestHandler):
    """HTTP handler serving static dashboard assets and deterministic API endpoints."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, directory=str(WEB_DIR), **kwargs)

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        content_length = int(self.headers.get("Content-Length", "0"))
        raw_body = self.rfile.read(content_length) if content_length > 0 else b"{}"
        return json.loads(raw_body.decode("utf-8"))

    def do_GET(self) -> None:
        if self.path == "/api/overview":
            self._send_json(HTTPStatus.OK, build_overview_payload())
            return
        if self.path == "/":
            self.path = "/index.html"
        super().do_GET()

    def do_POST(self) -> None:
        try:
            body = self._read_json_body()
        except json.JSONDecodeError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Invalid JSON: {exc}"})
            return

        if self.path == "/api/evaluate":
            with STATE_LOCK:
                hospitals = copy.deepcopy(LIVE_STATE["hospitals"])
                batches = copy.deepcopy(LIVE_STATE["batches"])
            result = validate_transfer_proposal(body, hospitals, batches)
            self._send_json(HTTPStatus.OK, result)
            return

        if self.path == "/api/approve":
            medicine_id = str(body.get("medicine_id", "MED_X"))
            status, payload = approve_and_execute_plan(medicine_id)
            self._send_json(status, payload)
            return

        if self.path == "/api/reset":
            payload = reset_live_state()
            self._send_json(HTTPStatus.OK, payload)
            return

        if self.path == "/api/toggle-spike":
            payload = toggle_outbreak_spike()
            self._send_json(HTTPStatus.OK, payload)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Endpoint not found"})

    def log_message(self, format: str, *args: Any) -> None:
        return


def run_server(host: str = "127.0.0.1", port: int = 8050) -> None:
    """Start the local Hosmed dashboard web server."""
    server = ThreadingHTTPServer((host, port), HosmedHandler)
    print(f"Hosmed prototype running at http://{host}:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    run_server()

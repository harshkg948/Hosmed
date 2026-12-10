# Hosmed

Hosmed is a clinical supply-chain dashboard prototype for prioritizing medicine
transfers between hospitals. It combines deterministic inventory planning and
guardrail validation with an explicit pharmacist-in-the-loop (HITL) approval
step.

## Run locally

Requires Python 3.10 or later; the application uses only the Python standard
library at runtime.

```powershell
python app.py
```

Open [http://127.0.0.1:8050](http://127.0.0.1:8050). Run the core test suite
with:

```powershell
python -m unittest discover -s tests -v
```

## Deterministic math guardrails

Planning and validation use the functions in `core/math_tools.py` and
`core/evaluator.py`. Their calculations are deterministic for the same
hospital, usage, inventory, and proposal inputs:

- Daily burn uses an exponentially recency-weighted average of the recorded
  daily usage, plus a linear trend slope for a one-step projection. Projected
  burn is not allowed below zero.
- Stock runway is current unexpired stock divided by projected daily burn (or
  zero for no stock, and infinity for no projected burn).
- Donors retain a safety stock lock equal to the ceiling of projected daily
  burn multiplied by their configured safety-buffer days. Donor batches are
  prioritized so the longest-expiry inventory remains locked.
- The evaluator independently checks positive quantities, valid hospitals and
  batch ownership, medicine consistency, unexpired inventory, batch quantities,
  donor safety runways, and receiver expiry caps. A proposal with violations is
  not eligible for execution.

## Expiry-capped FEFO split planning

The planner ranks hospitals below their safety buffers by stockout urgency and
locality risk, then considers safe donors in transit-time order. Donor stock is
allocated by **first-expiry-first-out (FEFO)**, allowing a receiver's need to be
split across multiple donors and batches.

For each receiver and batch expiry horizon, usable incoming quantity is capped
at:

```text
floor(expiry days remaining * receiver projected daily burn)
```

Allocations with shorter expiries count toward the headroom of longer expiry
horizons, preventing the plan from assigning more stock than the receiver can
consume before it expires. The evaluator also checks cumulative near-expiry
allocations. Unallocated near-expiry inventory that exceeds local projected
consumption is reported as a vendor-return or bulk-clearance recommendation;
it does not turn a mathematically safe transfer proposal into an execution
approval failure.

## Pharmacist HITL approval

The dashboard presents the proposed split, its deterministic audit trail,
guardrail results, and any clearance recommendations in a transfer voucher.
The plan is a proposal: inventory is not changed until a pharmacist selects
**Approve & Execute Transfer**. The server validates the proposal before
committing it, subtracts units from donor batches, creates receiver batches
with the same expiry horizon, and records an execution voucher in the audit
log. Failed validation and proposals with no pending transfers are rejected.

The optional language-model synthesis can polish the explanation when a
configured Gemini API key and SDK are available; it does not calculate the
plan or replace deterministic validation.

## Dashboard controls

- Switch between MED-X and MED-Y.
- Toggle the outbreak spike or reset the in-memory simulation.
- Select hospital nodes to inspect batch expiry and safety-buffer details.
- Open the guardrail edge-case simulator to evaluate custom proposals.

The dashboard is designed to keep the command panels within a desktop 1080p
viewport. Long voucher and table content scrolls within its panel, keeping the
approval action available at the bottom of the voucher.

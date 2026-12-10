let overviewData = null;
let activeMedicineId = "MED_X";
let selectedNodeId = null;

const RUNWAY_SCALE_MAX = 15; // 5.0d safety threshold sits cleanly at 33.33%

// Precision 680x230 SVG layout: wide horizontal spread with zero zone/label overlap.
const ZONE_LAYOUT = [
  { zone: "WEST", x: 20, y: 18, w: 150, h: 92, lx: 30, ly: 32 },
  { zone: "SOUTH", x: 202, y: 18, w: 136, h: 198, lx: 212, ly: 32 },
  { zone: "NORTH", x: 378, y: 8, w: 134, h: 68, lx: 388, ly: 21 },
  { zone: "CENTRAL", x: 378, y: 82, w: 134, h: 74, lx: 388, ly: 95 },
  { zone: "EAST", x: 532, y: 98, w: 132, h: 90, lx: 542, ly: 112 },
];

const NODE_POS = {
  HOSP_F: { x: 95, y: 65 },
  HOSP_A: { x: 270, y: 65 },
  HOSP_B: { x: 270, y: 175 },
  HOSP_D: { x: 445, y: 38 },
  HOSP_C: { x: 445, y: 115 },
  HOSP_E: { x: 600, y: 145 },
};

function wasReplenished(hospId) {
  if (!overviewData || !overviewData.audit_log) return false;
  return overviewData.audit_log.some(
    (entry) =>
      entry.medicine_id === activeMedicineId &&
      entry.transfers.some((t) => t.to_hospital_id === hospId)
  );
}

function runwayClass(days) {
  if (days < 1.0) return "crit";
  if (days < 5.0) return "warn";
  return "ok";
}

function isBufferLocked(h) {
  return (
    h.hospital_id === "HOSP_D" &&
    h.safe_surplus.total_transferable_units <= 2 &&
    h.role !== "receiver"
  );
}

function topologyNodeClass(h) {
  if (h.before_runway_days < 1.0) return "node-crit";
  if (h.before_runway_days < 5.0) return "node-warn";
  if (wasReplenished(h.hospital_id)) return "node-ok";
  if (isBufferLocked(h)) return "node-warn";
  return "node-ok";
}

function formatRunway(days) {
  if (!Number.isFinite(days)) return "∞";
  if (days < 1.0) return `${days.toFixed(2)}d (${Math.round(days * 24)}h)`;
  return `${days.toFixed(2)}d`;
}

function barPct(days) {
  return Math.min(100, Math.max(2, (days / RUNWAY_SCALE_MAX) * 100));
}

function renderSpikeButton() {
  const btn = document.getElementById("btn-toggle-spike");
  const active = Boolean(overviewData && overviewData.outbreak_active);
  btn.className = active ? "btn btn-spike active" : "btn btn-spike";
  btn.textContent = active ? "Outbreak Spike: ON (HOSP_A)" : "Simulate Outbreak Spike";
}

function renderKPIs(snapshot) {
  const criticalCount = snapshot.hospitals.filter((h) => h.before_runway_days < 1.0).length;
  const totalRouted = snapshot.plan.transfers.reduce((acc, t) => acc + t.units, 0);
  const violations = snapshot.evaluation.violations.length;
  const clearanceUnits = snapshot.evaluation.clearance_recommendations.reduce(
    (acc, c) => acc + c.clearance_units,
    0
  );
  const networkClearance = overviewData.network_clearance_units || 0;

  let clearanceSub = "Zero at-risk waste units";
  if (clearanceUnits > 0) {
    clearanceSub = "Vendor Return / Bulk Clearance";
  } else if (networkClearance > 0 && activeMedicineId === "MED_X") {
    clearanceSub = `40u @ 6d absorbed (cap 82u) • ${networkClearance}u in MED-Y`;
  }

  document.getElementById("kpi-grid").innerHTML = `
    <div class="kpi-card ${criticalCount > 0 ? "accent-crimson" : "accent-emerald"}">
      <div class="kpi-label">Critical Stockout &lt;24h</div>
      <div class="kpi-value" style="color:${criticalCount > 0 ? "var(--crimson)" : "var(--emerald)"}">${criticalCount} ${criticalCount === 1 ? "Facility" : "Facilities"}</div>
      <div class="kpi-sub">${snapshot.executed ? "Live post-transfer state" : "Active surge velocity alert"}</div>
    </div>
    <div class="kpi-card accent-emerald">
      <div class="kpi-label">FEFO Split Units Routed</div>
      <div class="kpi-value" style="color:var(--emerald)">${totalRouted}u</div>
      <div class="kpi-sub">${snapshot.executed ? "Committed to live inventory" : `Across ${snapshot.plan.transfers.length} FEFO transfer legs`}</div>
    </div>
    <div class="kpi-card accent-amber">
      <div class="kpi-label">Near-Expiry Clearance</div>
      <div class="kpi-value" style="color:${clearanceUnits > 0 ? "var(--amber)" : "var(--text)"}">${clearanceUnits}u</div>
      <div class="kpi-sub">${clearanceSub}</div>
    </div>
    <div class="kpi-card ${violations > 0 ? "accent-crimson" : "accent-slate"}">
      <div class="kpi-label">Safety Buffer Guardrail</div>
      <div class="kpi-value" style="color:${violations > 0 ? "var(--crimson)" : "var(--slate-accent)"}">${violations}</div>
      <div class="kpi-sub">${violations === 0 ? "0 violations • donors >= 5.0d" : "Guardrail violations blocked"}</div>
    </div>
  `;
}

function renderNodeInspector(h) {
  const inspector = document.getElementById("topology-inspector");
  if (!h) {
    inspector.innerHTML =
      "<span>Click any hospital node above to highlight its batch breakdown and safety buffer lock.</span>";
    return;
  }
  const batchesHtml = h.batches
    .map((b) => {
      const near = b.expiry_days_remaining <= 7;
      return `<span class="pill ${near ? "pill-near-expiry" : ""}">${b.batch_id}: ${b.units}u (${b.expiry_days_remaining}d exp)</span>`;
    })
    .join("");
  inspector.innerHTML = `
    <div>
      <strong>${h.hospital_id}</strong> (${h.zone}) &bull;
      Runway: <span class="mono"><strong>${formatRunway(h.before_runway_days)}</strong></span> &bull;
      Lock: <span class="mono"><strong>${h.safe_surplus.locked_safety_units}u</strong></span>
      (${h.safe_surplus.total_transferable_units}u surplus)
    </div>
    <div class="batch-pills">${batchesHtml}</div>
  `;
}

function computeCorridorGeometry(fromId, toId) {
  const p1 = NODE_POS[fromId];
  const p2 = NODE_POS[toId];
  const dx = p2.x - p1.x;
  const dy = p2.y - p1.y;
  const dist = Math.hypot(dx, dy) || 1;
  const rPad = 21;
  const x1 = p1.x + (dx / dist) * rPad;
  const y1 = p1.y + (dy / dist) * rPad;
  const x2 = p2.x - (dx / dist) * rPad;
  const y2 = p2.y - (dy / dist) * rPad;

  // Unit perpendicular normal for clean badge separation.
  const nx = -dy / dist;
  const ny = dx / dist;

  let cx = (x1 + x2) / 2;
  let cy = (y1 + y2) / 2;
  let tBadge = 0.5;
  let normalOffset = 15;

  if (fromId === "HOSP_B" && toId === "HOSP_A") {
    // Vertical South corridor: bow left and offset badge away from HOSP_A/B labels.
    cx -= 34;
    normalOffset = -15;
  } else if (fromId === "HOSP_C" && toId === "HOSP_A") {
    // Diagonal corridor: gently bow upward into open space between South and Central.
    cx += nx * 18;
    cy += ny * 18;
    tBadge = 0.52;
    normalOffset = 14;
  } else if (fromId === "HOSP_C" && toId === "HOSP_F") {
    // Long cross-zone corridor: bow cleanly between HOSP_A and HOSP_B and place badge in Central-South gap.
    cx = 270;
    cy = 152;
    tBadge = 0.25;
    normalOffset = -16;
  } else {
    cx += nx * 16;
    cy += ny * 16;
  }

  const omt = 1 - tBadge;
  const ptX = omt * omt * x1 + 2 * omt * tBadge * cx + tBadge * tBadge * x2;
  const ptY = omt * omt * y1 + 2 * omt * tBadge * cy + tBadge * tBadge * y2;
  const labelX = ptX + nx * normalOffset;
  const labelY = ptY + ny * normalOffset;

  return { x1, y1, x2, y2, cx, cy, labelX, labelY };
}

function renderTopologyMap(snapshot) {
  const svg = document.getElementById("topology-map");
  const hospById = Object.fromEntries(snapshot.hospitals.map((h) => [h.hospital_id, h]));

  const corridors = new Map();
  snapshot.plan.transfers.forEach((t) => {
    const key = `${t.from_hospital_id}->${t.to_hospital_id}`;
    if (!corridors.has(key)) {
      corridors.set(key, {
        from: t.from_hospital_id,
        to: t.to_hospital_id,
        units: 0,
        transit: t.transit_minutes,
      });
    }
    corridors.get(key).units += t.units;
  });

  const defs = `
    <defs>
      <pattern id="dot-grid" width="16" height="16" patternUnits="userSpaceOnUse">
        <circle cx="2" cy="2" r="1" fill="#e2e8f0" />
      </pattern>
      <marker id="arrow-teal" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="5" markerHeight="5" orient="auto-start-reverse">
        <path d="M 0 1 L 10 5 L 0 9 z" fill="#0f766e"></path>
      </marker>
    </defs>
    <rect x="0" y="0" width="680" height="230" fill="url(#dot-grid)" />
  `;

  const zonesSvg = ZONE_LAYOUT.map(
    (z) => `
    <g>
      <rect class="zone-box" x="${z.x}" y="${z.y}" width="${z.w}" height="${z.h}" rx="8" />
      <text class="zone-label" x="${z.lx}" y="${z.ly}">${z.zone}</text>
    </g>`
  ).join("");

  const edgesSvg = Array.from(corridors.values())
    .map((c) => {
      const g = computeCorridorGeometry(c.from, c.to);
      const isDimmed =
        selectedNodeId && selectedNodeId !== c.from && selectedNodeId !== c.to ? "dimmed" : "";
      const label = `${c.transit}m · +${c.units}u`;
      const pillW = label.length * 5.9 + 12;

      return `
      <g class="flow-edge ${isDimmed}">
        <path class="transfer-flow-line ${isDimmed}" d="M ${g.x1.toFixed(1)} ${g.y1.toFixed(1)} Q ${g.cx.toFixed(1)} ${g.cy.toFixed(1)} ${g.x2.toFixed(1)} ${g.y2.toFixed(1)}" marker-end="url(#arrow-teal)" />
        <rect class="transit-badge-bg" x="${(g.labelX - pillW / 2).toFixed(1)}" y="${(g.labelY - 8).toFixed(1)}" width="${pillW.toFixed(1)}" height="16" rx="8" />
        <text class="transit-badge-text" x="${g.labelX.toFixed(1)}" y="${(g.labelY + 3.2).toFixed(1)}" text-anchor="middle">${label}</text>
      </g>`;
    })
    .join("");

  const nodesSvg = snapshot.hospitals
    .map((h) => {
      const pos = NODE_POS[h.hospital_id];
      const cls = topologyNodeClass(h);
      const isSelected = selectedNodeId === h.hospital_id ? "selected" : "";
      const isConnected =
        !selectedNodeId ||
        selectedNodeId === h.hospital_id ||
        Array.from(corridors.values()).some(
          (c) =>
            (c.from === selectedNodeId && c.to === h.hospital_id) ||
            (c.to === selectedNodeId && c.from === h.hospital_id)
        );
      const dimCls = isConnected ? "" : "dimmed";
      const runwayShort =
        h.before_runway_days < 1.0
          ? `${Math.round(h.before_runway_days * 24)}h`
          : `${h.before_runway_days.toFixed(2)}d`;

      return `
      <g class="hosp-node ${dimCls} ${isSelected}" data-hosp="${h.hospital_id}">
        <circle class="hosp-node-circle ${cls}" cx="${pos.x}" cy="${pos.y}" r="17" />
        <text class="node-id-text" x="${pos.x}" y="${pos.y + 3.5}" text-anchor="middle">${h.hospital_id.replace("HOSP_", "")}</text>
        <text class="node-sub-text" x="${pos.x}" y="${pos.y + 27}" text-anchor="middle">${h.hospital_id} · ${runwayShort}</text>
      </g>`;
    })
    .join("");

  svg.innerHTML = defs + zonesSvg + edgesSvg + nodesSvg;

  if (selectedNodeId && hospById[selectedNodeId]) {
    renderNodeInspector(hospById[selectedNodeId]);
  } else {
    renderNodeInspector(hospById["HOSP_A"]);
  }

  svg.querySelectorAll(".hosp-node").forEach((node) => {
    const id = node.dataset.hosp;
    node.addEventListener("click", () => {
      selectedNodeId = selectedNodeId === id ? null : id;
      renderTopologyMap(snapshot);
    });
  });
}

function renderHospitalTable(snapshot) {
  const tbody = document.getElementById("hospital-table-body");
  tbody.innerHTML = snapshot.hospitals
    .map((h) => {
      const beforeCls = runwayClass(h.before_runway_days);
      const afterCls = runwayClass(h.after_runway_days);
      const beforeWidth = barPct(h.before_runway_days).toFixed(1);
      const afterWidth = barPct(h.after_runway_days).toFixed(1);
      const thresholdPct = ((h.safety_buffer_days / RUNWAY_SCALE_MAX) * 100).toFixed(2);

      const statusPill =
        h.role === "receiver"
          ? `<span class="pill pill-receiver">Receiver</span>`
          : h.role === "donor"
          ? `<span class="pill pill-donor">Donor</span>`
          : wasReplenished(h.hospital_id)
          ? `<span class="pill pill-ok">Safe</span>`
          : isBufferLocked(h)
          ? `<span class="pill pill-near-expiry">Buffer-Locked</span>`
          : `<span class="pill">Healthy</span>`;

      return `
        <tr>
          <td>
            <div class="hosp-name">${h.hospital_id}</div>
            <div class="hosp-meta">${h.zone} &bull; Risk ${h.locality_risk_index.toFixed(2)}</div>
          </td>
          <td class="mono">
            <strong>${h.burn.projected_daily_burn.toFixed(2)}/d</strong>
            <div class="hosp-meta">${h.burn.is_surging ? `Surge +${h.burn.trend_slope.toFixed(2)}` : "Steady"}</div>
          </td>
          <td class="mono">
            <strong>${h.before_units}u</strong>
            <div class="hosp-meta">${h.safe_surplus.locked_safety_units}u lock</div>
          </td>
          <td class="runway-cell">
            <div class="runway-nums">
              <span style="color:var(--${beforeCls === "crit" ? "crimson" : beforeCls === "warn" ? "amber" : "emerald"})">${formatRunway(h.before_runway_days)}</span>
              <span>&rarr;</span>
              <span style="color:var(--${afterCls === "crit" ? "crimson" : afterCls === "warn" ? "amber" : "emerald"})">${formatRunway(h.after_runway_days)}</span>
            </div>
            <div class="runway-track">
              <div class="runway-before-ghost fill-${beforeCls}" style="width:${beforeWidth}%"></div>
              <div class="runway-fill fill-${afterCls}" style="width:${afterWidth}%"></div>
              <div class="safety-threshold-line" style="left:${thresholdPct}%" title="${h.safety_buffer_days}.0d Safety Buffer"></div>
            </div>
          </td>
          <td>${statusPill}</td>
        </tr>
      `;
    })
    .join("");
}

function renderVoucherPanel(snapshot) {
  const orch = snapshot.orchestrator;
  const just = orch.transfer_justification;
  const voucherStamp = document.getElementById("voucher-stamp");
  const approveBtn = document.getElementById("btn-approve-execute");
  const actionNote = document.getElementById("voucher-action-note");

  const executedEntry =
    overviewData.audit_log &&
    overviewData.audit_log.find((entry) => entry.medicine_id === activeMedicineId);

  document.getElementById("voucher-id-row").textContent = `${orch.voucher_id} • ${snapshot.medicine_name}`;

  const listEl = document.getElementById("transfer-list");
  const displayTransfers =
    snapshot.executed && executedEntry ? executedEntry.transfers : snapshot.plan.transfers;

  if (displayTransfers.length === 0) {
    listEl.innerHTML = `<div class="alert alert-ok">No emergency transfers required — all facilities meet their 5.0d safety buffer.</div>`;
  } else {
    listEl.innerHTML = displayTransfers
      .map(
        (t) => `
        <div class="transfer-item">
          <div>
            <div class="transfer-route">${t.from_hospital_id} &rarr; ${t.to_hospital_id}</div>
            <div class="transfer-meta">${t.batch_id} &bull; ${t.expiry_days_remaining}d exp &bull; ${t.transit_minutes}m transit</div>
          </div>
          <div class="transfer-qty">+${t.units}u</div>
        </div>`
      )
      .join("");
  }

  document.getElementById("agent-justification").innerHTML = `
    <ul>
      <li><strong>Split Sourcing:</strong> ${just.split_sourcing_reason}</li>
      <li><strong>Buffer Guardrail:</strong> ${just.buffer_guardrail_reason}</li>
      <li><strong>Expiry Cap:</strong> ${just.expiry_cap_reason}</li>
    </ul>
  `;

  document.getElementById("tool-trace-strip").innerHTML = orch.tool_trace
    .map((t) => `<span class="tool-pill">${t.tool}()</span>`)
    .join("");

  const clearanceEl = document.getElementById("clearance-banner");
  if (snapshot.evaluation.clearance_recommendations.length > 0) {
    clearanceEl.innerHTML = `<div class="alert alert-warn">
      <strong>Vendor Return / Bulk Clearance:</strong>
      ${snapshot.evaluation.clearance_recommendations
        .map(
          (c) =>
            `${c.hospital_id} <code>${c.batch_id}</code> (${c.expiry_days_remaining}d exp): <strong class="mono">${c.clearance_units}u</strong> unabsorbable above ${c.local_consumable_units}u local burn.`
        )
        .join(" ")}
    </div>`;
  } else {
    clearanceEl.innerHTML = "";
  }

  if (snapshot.executed && executedEntry) {
    voucherStamp.textContent = "APPROVED BY PHARMACIST";
    voucherStamp.className = "stamp stamp-approved";
    approveBtn.disabled = true;
    approveBtn.textContent = "Transfer Executed";
    actionNote.textContent = `Stamped ${executedEntry.timestamp} • Live inventory updated.`;
  } else if (snapshot.plan.transfers.length === 0) {
    voucherStamp.textContent = "BASELINE SAFE";
    voucherStamp.className = "stamp stamp-approved";
    approveBtn.disabled = true;
    approveBtn.textContent = "No Transfer Needed";
    actionNote.textContent = "Toggle Outbreak Spike to simulate a critical surge.";
  } else {
    voucherStamp.textContent = "PENDING HITL";
    voucherStamp.className = "stamp stamp-pending";
    approveBtn.disabled = !snapshot.evaluation.approved;
    approveBtn.textContent = "Approve & Execute Transfer";
    actionNote.textContent = "Commits FEFO transfer & stamps audit voucher.";
  }

  const auditWrap = document.getElementById("audit-log-wrap");
  if (overviewData.audit_log && overviewData.audit_log.length > 0) {
    auditWrap.innerHTML = overviewData.audit_log
      .map(
        (entry) => `
        <div class="audit-entry">
          <span class="mono"><strong>${entry.voucher_id}</strong></span> &bull; <strong>APPROVED BY PHARMACIST</strong> &bull; <span class="mono">${entry.timestamp}</span><br/>
          Executed <span class="mono">${entry.total_units}u</span> (${entry.medicine_id.replace("_", "-")}) across ${entry.transfers.length} legs.
        </div>`
      )
      .join("");
  } else {
    auditWrap.innerHTML = "";
  }
}

function renderEvaluatorOutput(result, contextTitle = "Optimal Plan") {
  const badge = document.getElementById("eval-status-badge");
  badge.textContent = result.approved ? "Approved" : "Blocked";
  badge.className = `badge ${result.approved ? "badge-approved" : "badge-rejected"}`;

  if (result.approved) {
    document.getElementById("eval-output").innerHTML = `<div class="alert alert-ok"><strong>${contextTitle}:</strong> Zero safety-buffer or expiry-cap violations.</div>`;
  } else {
    document.getElementById("eval-output").innerHTML = `
      <div class="alert alert-err">
        <strong>${contextTitle}: BLOCKED</strong>
        <ul>${result.violations.map((v) => `<li>${v}</li>`).join("")}</ul>
      </div>`;
  }
}

function populateSimulatorSelectors(snapshot) {
  document.getElementById("sim-batch").innerHTML = snapshot.batches
    .map(
      (b) =>
        `<option value="${b.batch_id}">${b.hospital_id} | ${b.batch_id} (${b.units}u, ${b.expiry_days_remaining}d)</option>`
    )
    .join("");
  const recvSelect = document.getElementById("sim-receiver");
  recvSelect.innerHTML = snapshot.hospitals
    .map((h) => `<option value="${h.hospital_id}">${h.hospital_id}</option>`)
    .join("");
  recvSelect.value = "HOSP_A";
}

async function runProposalEvaluation(proposal, title) {
  const resp = await fetch("/api/evaluate", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(proposal),
  });
  const result = await resp.json();
  renderEvaluatorOutput(result, title);
}

function renderActiveMedicine() {
  const snapshot = overviewData.medicines[activeMedicineId];
  renderSpikeButton();
  renderKPIs(snapshot);
  renderTopologyMap(snapshot);
  renderHospitalTable(snapshot);
  renderVoucherPanel(snapshot);
  populateSimulatorSelectors(snapshot);
  renderEvaluatorOutput(snapshot.evaluation, `${activeMedicineId.replace("_", "-")} Optimal Plan`);
}

async function init() {
  const resp = await fetch("/api/overview");
  overviewData = await resp.json();
  renderActiveMedicine();

  document.querySelectorAll(".med-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".med-tab").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      activeMedicineId = btn.dataset.med;
      selectedNodeId = null;
      renderActiveMedicine();
    });
  });

  document.getElementById("btn-toggle-spike").addEventListener("click", async () => {
    const resp = await fetch("/api/toggle-spike", { method: "POST" });
    if (resp.ok) {
      overviewData = await resp.json();
      renderActiveMedicine();
    }
  });

  document.getElementById("btn-approve-execute").addEventListener("click", async () => {
    const resp = await fetch("/api/approve", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ medicine_id: activeMedicineId }),
    });
    if (resp.ok) {
      overviewData = await resp.json();
      renderActiveMedicine();
      const sheet = document.getElementById("voucher-sheet");
      sheet.classList.add("executed-pulse");
      setTimeout(() => sheet.classList.remove("executed-pulse"), 1400);
    }
  });

  document.getElementById("btn-reset-demo").addEventListener("click", async () => {
    const resp = await fetch("/api/reset", { method: "POST" });
    if (resp.ok) {
      overviewData = await resp.json();
      selectedNodeId = null;
      renderActiveMedicine();
    }
  });

  document.getElementById("btn-reset-plan").addEventListener("click", () => {
    const snapshot = overviewData.medicines[activeMedicineId];
    renderEvaluatorOutput(snapshot.evaluation, `${activeMedicineId.replace("_", "-")} Optimal Plan`);
  });

  document.getElementById("btn-test-hosp-d").addEventListener("click", () => {
    const batchId = activeMedicineId === "MED_X" ? "BATCH_D_X1" : "BATCH_D_Y1";
    runProposalEvaluation(
      {
        medicine_id: activeMedicineId,
        transfers: [
          {
            from_hospital_id: "HOSP_D",
            to_hospital_id: "HOSP_A",
            batch_id: batchId,
            medicine_id: activeMedicineId,
            units: 5,
          },
        ],
      },
      "HOSP_D 5u Probe"
    );
  });

  document.getElementById("btn-test-expiry-trap").addEventListener("click", () => {
    runProposalEvaluation(
      {
        medicine_id: "MED_Y",
        transfers: [
          {
            from_hospital_id: "HOSP_B",
            to_hospital_id: "HOSP_A",
            batch_id: "BATCH_B_Y1",
            medicine_id: "MED_Y",
            units: 40,
          },
        ],
      },
      "MED-Y 40u Expiry Trap"
    );
  });

  document.getElementById("custom-eval-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const snapshot = overviewData.medicines[activeMedicineId];
    const batchId = document.getElementById("sim-batch").value;
    const recvId = document.getElementById("sim-receiver").value;
    const units = Number(document.getElementById("sim-units").value);
    const batch = snapshot.batches.find((b) => b.batch_id === batchId);

    runProposalEvaluation(
      {
        medicine_id: activeMedicineId,
        transfers: [
          {
            from_hospital_id: batch.hospital_id,
            to_hospital_id: recvId,
            batch_id: batchId,
            medicine_id: activeMedicineId,
            units,
          },
        ],
      },
      `Custom (${batch.hospital_id} → ${recvId}, ${units}u)`
    );
  });
}

init();

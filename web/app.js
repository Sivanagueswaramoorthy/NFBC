const state = {
  applicants: [],
  defaultPolicy: null,
  policyOverrides: null,
  selectedId: null,
  currentResult: null,
  filter: "all",
  search: "",
  kpis: null,
};

const fmtINR = (val) => {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return "—";
  const rounded = Math.round(Number(val));
  return "₹" + rounded.toLocaleString("en-IN");
};

const flagClass = (flag) => String(flag || "").replace(/\s+/g, "-");

const showToast = (msg) => {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.hidden = false;
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => {
    el.hidden = true;
  }, 2600);
};

async function api(url, opts = {}) {
  const resp = await fetch(url, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  const data = await resp.json();
  if (!resp.ok) throw new Error(data.error || "Request failed");
  return data;
}

function renderKpis(kpis) {
  state.kpis = kpis;
  document.getElementById("kpiFlagRate").textContent = `${kpis.flag_rate_pct}%`;
  document.getElementById("kpiDups").textContent = String(kpis.duplicates_caught);
  document.getElementById("kpiManual").textContent = `${kpis.manual_review_rate_pct}%`;
  document.getElementById("kpiAgreement").textContent =
    kpis.agreement_rate_pct !== null && kpis.agreement_rate_pct !== undefined
      ? `${kpis.agreement_rate_pct}%`
      : "—";
  document.getElementById("kpiFaith").textContent = `${kpis.numeric_faithfulness_pct}%`;

  const providerNames = {
    gemini: "LLM: Gemini API",
    ollama: "LLM: Local Ollama",
    openai: "LLM: OpenAI-compat",
    offline_verified: "LLM: Offline Verified",
  };
  document.getElementById("providerBadge").textContent =
    providerNames[kpis.llm_provider] || `LLM: ${kpis.llm_provider}`;
}

function renderApplicantList() {
  const listEl = document.getElementById("applicantList");
  const q = state.search.trim().toLowerCase();

  const filtered = state.applicants.filter((a) => {
    if (state.filter === "showcase" && !a.is_showcase) return false;
    if (["Eligible", "Refer", "Not eligible"].includes(state.filter) && a.flag !== state.filter)
      return false;
    if (q) {
      const hay = `${a.applicant_id} ${a.full_name} ${a.scenario_tag}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  if (!filtered.length) {
    listEl.innerHTML = `<div style="padding:14px;color:#5d6b82;font-size:12px;">No matching applicants.</div>`;
    return;
  }

  listEl.innerHTML = filtered
    .map((a) => {
      const selected = a.applicant_id === state.selectedId ? "selected" : "";
      const decTag = a.latest_decision
        ? `<span>✓ ${a.latest_decision.underwriter_decision}</span>`
        : `<span>${a.is_showcase ? "★ Showcase" : a.applicant_id}</span>`;
      return `
        <button class="app-item ${selected}" data-id="${a.applicant_id}">
          <div class="app-item-top">
            <span class="app-item-name">${a.full_name}</span>
            <span class="badge badge-sm badge-${flagClass(a.flag)}">${a.flag}</span>
          </div>
          <div class="app-item-sub">${a.scenario_tag}</div>
          <div class="app-item-foot">
            <span>Loan ${fmtINR(a.loan_amount)} · ${a.existing_active_loans} active</span>
            ${decTag}
          </div>
        </button>
      `;
    })
    .join("");

  listEl.querySelectorAll(".app-item").forEach((btn) => {
    btn.addEventListener("click", () => selectApplicant(btn.dataset.id));
  });
}

function populatePolicyInputs(policy) {
  document.getElementById("limDebt").value = policy.max_total_debt;
  document.getElementById("limEmi").value = policy.max_emi_share_pct;
  document.getElementById("limLoans").value = policy.max_active_loans;
  document.getElementById("limDpd").value = policy.max_dpd_allowed;
  document.getElementById("limOverdueFlag").value = policy.overdue_gt_limit_flag;
}

function dispositionLabel(disp) {
  const map = {
    counted: "Counted",
    duplicate_not_counted: "Duplicate, skipped",
    manual_review_name: "Manual review (name)",
    manual_review_duplicate: "Manual review (dedup)",
    closed_ignored: "Closed, ignored",
    derogatory_note: "Historical flag",
  };
  return map[disp] || disp;
}

function renderResult(res) {
  state.currentResult = res;
  const app = res.applicant;
  const m = res.metrics;
  const lim = res.limits_applied;

  document.getElementById("appName").textContent = `${app.full_name} (${app.applicant_id})`;
  const flagBadge = document.getElementById("flagBadge");
  flagBadge.textContent = res.flag;
  flagBadge.className = `badge badge-${flagClass(res.flag)}`;
  document.getElementById("scenarioChip").textContent = app.scenario_tag || app.product_requested;

  document.getElementById("appMeta").innerHTML = `
    <span><strong>PAN:</strong> ${app.pan_masked}</span>
    <span><strong>Phone:</strong> ${app.phone_masked}</span>
    <span><strong>DOB:</strong> ${app.dob || "MISSING"}</span>
    <span><strong>Income:</strong> ${app.monthly_income ? fmtINR(app.monthly_income) + "/mo" : "MISSING / ₹0"}</span>
    <span><strong>Requested:</strong> ${fmtINR(app.loan_amount)} · ${app.tenure_months}m @ ${app.interest_rate_pct}%</span>
  `;

  document.getElementById("warningsBar").innerHTML = (res.warnings || [])
    .map((w) => `<span class="warning-pill">⚠ ${w}</span>`)
    .join("");

  const decBox = document.getElementById("latestDecisionBox");
  if (res.latest_decision) {
    const d = res.latest_decision;
    decBox.hidden = false;
    decBox.innerHTML = `
      <strong>Last Decision: ${d.underwriter_decision}</strong>${d.is_override ? " (Override)" : ""}<br/>
      <span class="sub">${d.reviewer} · ${d.timestamp.replace("T", " ").replace("+00:00", " UTC")}</span>
      ${d.notes ? `<div style="margin-top:3px;">${d.notes}</div>` : ""}
    `;
  } else {
    decBox.hidden = true;
  }

  document.getElementById("policyVersionLabel").textContent = res.policy_version;

  document.getElementById("metricsGrid").innerHTML = `
    <div class="metric-box"><span>Existing Debt</span><strong>${fmtINR(m.existing_outstanding)}</strong></div>
    <div class="metric-box"><span>New Loan EMI</span><strong>${fmtINR(m.new_emi)}</strong></div>
    <div class="metric-box"><span>Existing EMI</span><strong>${fmtINR(m.existing_emi)}</strong></div>
    <div class="metric-box"><span>Max Affordable</span><strong>${fmtINR(m.max_affordable_loan)}</strong></div>
    <div class="metric-box"><span>Total Debt After</span><strong>${fmtINR(m.total_debt_after_loan)}</strong></div>
    <div class="metric-box"><span>EMI Share After</span><strong>${m.emi_share_pct.toFixed(1)}%</strong></div>
    <div class="metric-box"><span>Active Loans (Now → After)</span><strong>${m.existing_active_loans} → ${m.active_loans_after_loan}</strong></div>
    <div class="metric-box"><span>Dups / Manual / Overdue</span><strong>${m.duplicates_removed} / ${m.records_for_manual_review} / ${m.overdue_loans}</strong></div>
  `;

  const makeBar = (label, value, limit, textValue, textLimit, isWarnOnly = false) => {
    const pct = limit > 0 ? Math.min(100, (value / limit) * 100) : 100;
    const over = value > limit;
    const cls = over ? (isWarnOnly ? "bar-warn" : "bar-fail") : pct > 85 ? "bar-warn" : "bar-pass";
    return `
      <div class="bar-row">
        <div class="bar-label"><span>${label}</span><span><strong>${textValue}</strong> / ${textLimit}</span></div>
        <div class="bar-track"><div class="bar-fill ${cls}" style="width:${pct}%"></div></div>
      </div>
    `;
  };

  document.getElementById("limitBars").innerHTML =
    makeBar("Total Debt After Loan", m.total_debt_after_loan, lim.max_total_debt, fmtINR(m.total_debt_after_loan), fmtINR(lim.max_total_debt)) +
    makeBar("EMI Share of Income", m.emi_share_pct, lim.max_emi_share_pct, `${m.emi_share_pct.toFixed(1)}%`, `${lim.max_emi_share_pct.toFixed(1)}%`) +
    makeBar("Active Loans After Loan", m.active_loans_after_loan, lim.max_active_loans, `${m.active_loans_after_loan}`, `${lim.max_active_loans}`, true);

  document.getElementById("checksBody").innerHTML = res.checks
    .map(
      (c) => `
      <tr>
        <td>${c.name}</td>
        <td><strong>${c.value}</strong></td>
        <td>${c.limit}</td>
        <td><span class="badge badge-sm badge-${c.result}">${c.result}</span></td>
      </tr>
    `
    )
    .join("");

  document.getElementById("reasonsList").innerHTML = res.reasons
    .map((r) => `<div>• ${r}</div>`)
    .join("");

  document.getElementById("loansCountLabel").textContent = `${res.loans.length} record(s)`;
  if (!res.loans.length) {
    document.getElementById("loansBody").innerHTML = `
      <tr><td colspan="8" style="text-align:center;color:#5d6b82;padding:16px;">
        No matching bureau or internal loans found.
      </td></tr>`;
  } else {
    document.getElementById("loansBody").innerHTML = res.loans
      .map((ln) => {
        const statusCls = ln.loan_status === "overdue" ? "badge-overdue" : "badge-closed_ignored";
        return `
        <tr>
          <td><span class="badge badge-sm badge-${ln.source}">${ln.source}</span></td>
          <td>
            <strong>${ln.lender_name}</strong>
            <span class="cell-note">${ln.account_masked}${ln.record_name ? " · " + ln.record_name : ""}</span>
          </td>
          <td>
            ${ln.loan_type}
            ${ln.branch ? `<span class="cell-note">Branch: ${ln.branch}</span>` : ""}
          </td>
          <td>${fmtINR(ln.outstanding_amount)}</td>
          <td>${ln.monthly_emi !== null ? fmtINR(ln.monthly_emi) : "<em>Missing</em>"}</td>
          <td>
            <span class="badge badge-sm ${statusCls}">${ln.loan_status}</span>
            ${ln.days_past_due > 0 ? `<span class="cell-note">${ln.days_past_due} DPD</span>` : ""}
          </td>
          <td>${ln.match_method}<span class="cell-note">${Math.round(ln.match_score * 100)}%</span></td>
          <td>
            <span class="badge badge-sm badge-${ln.disposition}">${dispositionLabel(ln.disposition)}</span>
            <span class="cell-note">${ln.dedup_reason || ""}</span>
          </td>
        </tr>`;
      })
      .join("");
  }

  // LLM memo
  const memo = res.llm_memo || {};
  document.getElementById("memoText").textContent = memo.text || "";
  const vBadge = document.getElementById("verifyBadge");
  if (memo.numeric_check_passed) {
    vBadge.className = "verify-badge";
    vBadge.textContent = `✓ Verified (${memo.provider || "offline"})`;
  } else {
    vBadge.className = "verify-badge warn";
    vBadge.textContent = "⚠ Fallback Used (num check)";
  }

  // Workflow Trace
  document.getElementById("workflowTrace").innerHTML = res.workflow_trace
    .map(
      (st) => `
      <div class="trace-step ${st.status}">
        <span class="trace-dot"></span>
        <div>
          <strong>${st.label}</strong>
          <span>${st.detail}</span>
        </div>
      </div>
    `
    )
    .join("");
}

async function selectApplicant(appId, overrides = state.policyOverrides) {
  state.selectedId = appId;
  document.getElementById("chatLog").innerHTML = "";
  renderApplicantList();
  try {
    const res = await api("/api/check", {
      method: "POST",
      body: JSON.stringify({
        applicant_id: appId,
        policy_overrides: overrides,
        use_llm: true,
      }),
    });
    renderResult(res);
    const kpis = await api("/api/kpis");
    renderKpis(kpis);
  } catch (err) {
    showToast(`Error: ${err.message}`);
  }
}

async function askQuestion(question) {
  if (!state.selectedId || !question.trim()) return;
  const log = document.getElementById("chatLog");
  log.insertAdjacentHTML("beforeend", `<div class="chat-msg user">${question}</div>`);
  log.scrollTop = log.scrollHeight;
  try {
    const reply = await api("/api/chat", {
      method: "POST",
      body: JSON.stringify({
        applicant_id: state.selectedId,
        question,
        policy_overrides: state.policyOverrides,
        use_llm: true,
      }),
    });
    const tag = reply.numeric_check_passed
      ? `<span class="cell-note">✓ Numeric check passed · ${reply.provider}</span>`
      : `<span class="cell-note">⚠ Fallback template used (ungrounded number blocked)</span>`;
    log.insertAdjacentHTML("beforeend", `<div class="chat-msg bot">${reply.answer}${tag}</div>`);
    log.scrollTop = log.scrollHeight;
  } catch (err) {
    showToast(`Chat error: ${err.message}`);
  }
}

async function submitDecision(decision) {
  if (!state.currentResult) return;
  const reviewer = document.getElementById("reviewerInput").value.trim() || "Underwriter";
  const notes = document.getElementById("notesInput").value.trim();
  try {
    const resp = await api("/api/decision", {
      method: "POST",
      body: JSON.stringify({
        applicant_id: state.currentResult.application_id,
        module_flag: state.currentResult.flag,
        decision,
        reviewer,
        notes,
      }),
    });
    state.currentResult.latest_decision = resp.decision;
    renderResult(state.currentResult);
    renderKpis(resp.kpis);
    const appItem = state.applicants.find((a) => a.applicant_id === state.currentResult.application_id);
    if (appItem) appItem.latest_decision = resp.decision;
    renderApplicantList();
    document.getElementById("notesInput").value = "";
    showToast(`Logged: ${decision} for ${state.currentResult.applicant.full_name}`);
  } catch (err) {
    showToast(`Decision error: ${err.message}`);
  }
}

function openModal(title, htmlContent) {
  document.getElementById("modalTitle").textContent = title;
  document.getElementById("modalBody").innerHTML = htmlContent;
  document.getElementById("modalBackdrop").hidden = false;
}

async function init() {
  try {
    const [policy, appData, kpis] = await Promise.all([
      api("/api/policy"),
      api("/api/applicants"),
      api("/api/kpis"),
    ]);
    state.defaultPolicy = policy;
    state.applicants = appData.applicants;
    populatePolicyInputs(policy);
    renderKpis(kpis);
    renderApplicantList();

    // Select Ravi (showcase Refer example from PDF) first
    const initial =
      state.applicants.find((a) => a.applicant_id === "APP002")?.applicant_id ||
      state.applicants[0]?.applicant_id;
    if (initial) await selectApplicant(initial);
  } catch (err) {
    showToast(`Startup error: ${err.message}`);
  }

  document.getElementById("searchInput").addEventListener("input", (e) => {
    state.search = e.target.value;
    renderApplicantList();
  });

  document.querySelectorAll("#filterPills .pill").forEach((pill) => {
    pill.addEventListener("click", () => {
      document.querySelectorAll("#filterPills .pill").forEach((p) => p.classList.remove("active"));
      pill.classList.add("active");
      state.filter = pill.dataset.filter;
      renderApplicantList();
    });
  });

  document.getElementById("btnApplyPolicy").addEventListener("click", async () => {
    state.policyOverrides = {
      max_total_debt: Number(document.getElementById("limDebt").value),
      max_emi_share_pct: Number(document.getElementById("limEmi").value),
      max_active_loans: Number(document.getElementById("limLoans").value),
      max_dpd_allowed: Number(document.getElementById("limDpd").value),
      overdue_gt_limit_flag: document.getElementById("limOverdueFlag").value,
    };
    if (state.selectedId) {
      await selectApplicant(state.selectedId, state.policyOverrides);
      showToast("Re-evaluated with custom policy limits");
    }
  });

  document.getElementById("btnResetPolicy").addEventListener("click", async () => {
    state.policyOverrides = null;
    populatePolicyInputs(state.defaultPolicy);
    if (state.selectedId) {
      await selectApplicant(state.selectedId, null);
      showToast("Policy reset to sample-v1 defaults");
    }
  });

  document.getElementById("chatForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const input = document.getElementById("chatInput");
    const q = input.value.trim();
    if (!q) return;
    input.value = "";
    await askQuestion(q);
  });

  document.querySelectorAll("#quickPrompts .chip-btn").forEach((btn) => {
    btn.addEventListener("click", () => askQuestion(btn.dataset.q));
  });

  document.querySelectorAll(".action-controls .btn").forEach((btn) => {
    btn.addEventListener("click", () => submitDecision(btn.dataset.decision));
  });

  document.getElementById("btnExportJson").addEventListener("click", () => {
    if (!state.currentResult) return;
    openModal(
      `UC1 ModuleResult JSON · ${state.currentResult.application_id}`,
      `<pre>${JSON.stringify(state.currentResult, null, 2)}</pre>`
    );
  });

  document.getElementById("btnAuditLog").addEventListener("click", async () => {
    const kpis = await api("/api/kpis");
    renderKpis(kpis);
    const rows = (kpis.recent_decisions || [])
      .map(
        (d) => `
        <tr>
          <td>${d.timestamp.replace("T", " ").replace("+00:00", "")}</td>
          <td><strong>${d.application_id}</strong></td>
          <td>${d.module_flag}</td>
          <td><strong>${d.underwriter_decision}</strong>${d.is_override ? " (Override)" : ""}</td>
          <td>${d.reviewer}</td>
          <td>${d.notes || "—"}</td>
        </tr>`
      )
      .join("");
    openModal(
      "Audit Log · Human Underwriter Decisions",
      rows
        ? `<table class="data-table"><thead><tr><th>Time (UTC)</th><th>Applicant</th><th>Module Flag</th><th>Decision</th><th>Reviewer</th><th>Notes</th></tr></thead><tbody>${rows}</tbody></table>`
        : `<p style="color:#5d6b82;">No underwriter decisions logged yet. Use Approve, Refer, or Reject on any applicant to record an auditable decision.</p>`
    );
  });

  document.getElementById("btnCloseModal").addEventListener("click", () => {
    document.getElementById("modalBackdrop").hidden = true;
  });
  document.getElementById("modalBackdrop").addEventListener("click", (e) => {
    if (e.target.id === "modalBackdrop") e.target.hidden = true;
  });
}

init();

/* Teamvine dashboards — section loaders. Each loader only runs if its section exists on the page. */
(function () {
  "use strict";
  const {apiFetch, esc, fmtDate, fmtDateTime, fmtMoney, fmtNum, badge, loading, showError, toast, toastError,
         renderTable, formData, fillSelect, withButton} = TV;

  let me = TV.getUser() || {};
  const EID = () => me.employee_id;
  const ROLE_LEVEL = {employee: 1, manager: 2, hr: 3, executive: 4, admin: 5};
  const atLeast = (role) => (ROLE_LEVEL[me.role] || 0) >= ROLE_LEVEL[role];
  const has = (name) => !!document.querySelector(`.tv-section[data-section="${name}"]`);
  const $ = (sel) => document.querySelector(sel);
  const today = () => new Date().toISOString().slice(0, 10);
  const daysAgo = (n) => new Date(Date.now() - n * 864e5).toISOString().slice(0, 10);

  // ---------------------------------------------------------------- shared lookups (cached promises)
  const cache = {};
  function cached(key, fn) {
    if (!cache[key]) cache[key] = fn().catch(e => { delete cache[key]; throw e; });
    return cache[key];
  }
  const directory = () => cached("dir", () => apiFetch("/api/directory"));
  const departments = () => cached("depts", () => apiFetch("/api/departments"));
  const positions = () => cached("positions", () => apiFetch("/api/positions"));
  const trainingCatalog = () => cached("training", () => apiFetch("/api/training"));
  const invalidate = (...keys) => keys.forEach(k => delete cache[k]);

  async function nameMap() {
    try {
      const dir = await directory();
      return Object.fromEntries(dir.map(e => [e.id, e.name]));
    } catch (e) { return {}; }
  }
  const empName = (map, id) => id === null || id === undefined ? "–" : esc(map[id] || `#${id}`);

  function bindForm(selector, handler) {
    const form = $(selector);
    if (!form) return;
    form.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const btn = form.querySelector('[type="submit"]');
      await withButton(btn, async () => {
        try { await handler(form, formData(form)); }
        catch (e) { toastError(e); }
      });
    });
  }

  const splitList = (s) => String(s || "").split(",").map(x => x.trim()).filter(Boolean);

  // ================================================================ EMPLOYEE
  TV.register("overview", async () => {
    const hour = new Date().getHours();
    const greet = hour < 12 ? "Good morning" : hour < 18 ? "Good afternoon" : "Good evening";
    $("#ovGreeting").textContent = `${greet}, ${me.username || ""}`;
    const eid = EID();
    if (!eid) {
      $("#ovSubtitle").textContent = "Your account is not linked to an employee profile.";
      ["#ovLeave", "#ovPending", "#ovNetPay", "#ovRecog"].forEach(s => $(s).textContent = "n/a");
      $("#ovRecogList").innerHTML = '<div class="text-muted small">No employee profile.</div>';
      return;
    }
    const [emp, bal, reqs, slips, recs, names] = await Promise.allSettled([
      apiFetch(`/api/employees/${eid}`),
      apiFetch("/api/leave/balance"),
      apiFetch("/api/leave/requests", {query: {employee_id: eid}}),
      apiFetch("/api/payslips", {query: {employee_id: eid, limit: 1}}),
      apiFetch("/api/recognitions", {query: {receiver_id: eid, limit: 5}}),
      nameMap(),
    ]);
    if (emp.status === "fulfilled") {
      const e = emp.value;
      $("#ovGreeting").textContent = `${greet}, ${e.first_name}`;
      $("#ovSubtitle").textContent = [e.position_title, e.department_name].filter(Boolean).join(" · ");
    }
    if (bal.status === "fulfilled") {
      const annual = bal.value.find(b => b.leave_type === "annual");
      $("#ovLeave").textContent = annual ? `${fmtNum(annual.remaining_days)} days` : "–";
    } else $("#ovLeave").textContent = "unavailable";
    $("#ovPending").textContent = reqs.status === "fulfilled" ? reqs.value.filter(r => r.status === "pending").length : "unavailable";
    $("#ovNetPay").textContent = slips.status === "fulfilled"
      ? (slips.value[0] ? fmtMoney(slips.value[0].net_salary, slips.value[0].currency) : "No payslips") : "unavailable";
    const map = names.status === "fulfilled" ? names.value : {};
    if (recs.status === "fulfilled") {
      $("#ovRecog").textContent = recs.value.length;
      $("#ovRecogList").innerHTML = recs.value.length ? recs.value.map(r => `
        <div class="tv-recog"><div>${esc(r.message)}</div>
        <div class="meta"><i class="bi bi-person"></i> ${empName(map, r.giver_id)} · ${badge(r.category)} · ${fmtDate(r.created_at)}</div></div>`).join("")
        : '<div class="text-muted small">No recognitions yet — keep up the great work!</div>';
    } else {
      $("#ovRecog").textContent = "unavailable";
      showError("#ovRecogList", recs.reason);
    }
  });

  TV.register("profile", async () => {
    const eid = EID();
    if (!eid) { $("#profileDetails").innerHTML = '<div class="text-muted">No employee profile linked.</div>'; return; }
    loading("#profileDetails");
    loading("#profileBenefits");
    try {
      const e = await apiFetch(`/api/employees/${eid}`);
      const rows = [
        ["Name", `${esc(e.first_name)} ${esc(e.last_name)}`], ["Email", esc(e.email)], ["Phone", esc(e.phone || "–")],
        ["Department", esc(e.department_name || "–")], ["Position", esc(e.position_title || "–")],
        ["Manager", esc(e.manager_name || "–")], ["Hire date", fmtDate(e.hire_date)],
        ["Employment type", badge(e.employment_type)], ["Status", badge(e.status)],
        ["Date of birth", fmtDate(e.date_of_birth)], ["National ID", `<span class="tv-mono">${esc(e.national_id || "–")}</span>`],
        ["Address", esc(e.address || "–")],
      ];
      $("#profileDetails").innerHTML = `<dl class="tv-dl">${rows.map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join("")}</dl>`;
    } catch (e) { showError("#profileDetails", e); }
    try {
      const b = await apiFetch(`/api/employees/${eid}/benefits`);
      renderTable("#profileBenefits", b, [
        {key: "name", label: "Benefit"}, {label: "Category", render: r => badge(r.category)},
        {label: "Monthly", render: r => fmtMoney(r.monthly_cost)}, {label: "Status", render: r => badge(r.enrollment_status)},
      ], {empty: "Not enrolled in any benefits."});
    } catch (e) { showError("#profileBenefits", e); }
  });

  TV.register("leave", async () => {
    const eid = EID();
    if (!eid) { $("#leaveRequests").innerHTML = '<div class="tv-empty">No employee profile linked.</div>'; return; }
    loading("#leaveRequests");
    try {
      const bal = await apiFetch("/api/leave/balance");
      $("#leaveBalances").innerHTML = bal.map(b => `
        <div class="col-sm-4"><div class="tv-balance">
          <div class="label">${esc(b.leave_type)} leave</div>
          <div class="value">${fmtNum(b.remaining_days)} <small class="text-muted fs-6">/ ${fmtNum(b.entitled_days)} days</small></div>
          <div class="progress mt-2" style="height:6px"><div class="progress-bar" style="width:${b.entitled_days ? Math.max(0, 100 * b.remaining_days / b.entitled_days) : 0}%"></div></div>
        </div></div>`).join("");
    } catch (e) { showError("#leaveBalances", e); }
    try {
      const reqs = await apiFetch("/api/leave/requests", {query: {employee_id: eid}});
      renderTable("#leaveRequests", reqs, [
        {label: "Type", render: r => badge(r.leave_type)}, {label: "From", render: r => fmtDate(r.start_date)},
        {label: "To", render: r => fmtDate(r.end_date)}, {key: "days", label: "Days"},
        {key: "reason", label: "Reason"}, {label: "Status", render: r => badge(r.status)},
        {label: "", render: r => r.status === "pending"
          ? `<button class="btn btn-sm btn-outline-danger" data-cancel-leave="${r.id}">Cancel</button>` : ""},
      ], {empty: "You have not requested any leave yet."});
    } catch (e) { showError("#leaveRequests", e); }
  });

  bindForm("#leaveForm", async (form, d) => {
    if (d.end_date < d.start_date) throw new Error("End date must be on or after start date");
    await apiFetch("/api/leave/request", {method: "POST", body: d});
    toast("Leave request submitted — your manager has been notified.");
    form.reset();
    TV.reload("leave");
  });

  document.addEventListener("click", async (ev) => {
    const b = ev.target.closest("[data-cancel-leave]");
    if (!b || !confirm("Cancel this leave request?")) return;
    try {
      await apiFetch(`/api/leave/requests/${b.dataset.cancelLeave}`, {method: "PUT", body: {decision: "cancel"}});
      toast("Leave request cancelled");
      TV.reload("leave");
    } catch (e) { toastError(e); }
  });

  TV.register("payslips", async () => {
    const eid = EID();
    if (!eid) { $("#payslipsTable").innerHTML = '<div class="tv-empty">No employee profile linked.</div>'; return; }
    loading("#payslipsTable");
    try {
      const slips = await apiFetch("/api/payslips", {query: {employee_id: eid}});
      renderTable("#payslipsTable", slips, [
        {label: "Run", render: r => `#${esc(r.payroll_run_id)}`}, {label: "Issued", render: r => fmtDate(r.created_at)},
        {label: "Gross", render: r => fmtMoney(r.gross_salary, r.currency)}, {label: "Bonus", render: r => fmtMoney(r.bonus, r.currency)},
        {label: "Tax", render: r => fmtMoney(r.tax, r.currency)}, {label: "Social sec.", render: r => fmtMoney(r.social_security, r.currency)},
        {label: "Net", render: r => `<b>${fmtMoney(r.net_salary, r.currency)}</b>`},
        {label: "IBAN", render: r => `<span class="tv-mono">${esc(r.iban || "–")}</span>`},
      ], {empty: "No payslips yet."});
    } catch (e) { showError("#payslipsTable", e); }
  });

  TV.register("documents", async () => {
    const eid = EID();
    if (!eid) { $("#documentsTable").innerHTML = '<div class="tv-empty">No employee profile linked.</div>'; return; }
    loading("#documentsTable");
    try {
      const docs = await apiFetch("/api/documents", {query: {employee_id: eid}});
      renderTable("#documentsTable", docs, [
        {key: "title", label: "Title"}, {label: "Type", render: r => badge(r.doc_type)},
        {label: "File", render: r => `<span class="tv-mono">${esc(r.file_path || "–")}</span>`},
        {key: "uploaded_by", label: "Uploaded by"}, {label: "Date", render: r => fmtDate(r.created_at)},
      ], {empty: "No documents on file."});
    } catch (e) { showError("#documentsTable", e); }
  });

  bindForm("#documentForm", async (form, d) => {
    await apiFetch("/api/documents", {method: "POST", body: d});
    toast("Document saved");
    form.reset();
    TV.reload("documents");
  });

  TV.register("training", async () => {
    loading("#trainingCatalog");
    loading("#trainingMine");
    let catalog = [];
    try {
      catalog = await trainingCatalog();
    } catch (e) { showError("#trainingCatalog", e); showError("#trainingMine", e); return; }
    let mine = [];
    if (EID()) {
      try { mine = await apiFetch("/api/training/enrollments", {query: {employee_id: EID()}}); }
      catch (e) { showError("#trainingMine", e); }
    }
    const enrolled = new Set(mine.map(m => m.program_id));
    renderTable("#trainingCatalog", catalog, [
      {key: "title", label: "Program"}, {key: "category", label: "Category"}, {key: "provider", label: "Provider"},
      {label: "Hours", render: r => fmtNum(r.duration_hours)},
      {label: "", render: r => r.mandatory ? '<span class="tv-badge tv-badge-warning">mandatory</span>' : ""},
      {label: "", render: r => !EID() ? "" : enrolled.has(r.id) ? '<span class="text-success small"><i class="bi bi-check2"></i> Enrolled</span>'
        : `<button class="btn btn-sm btn-outline-primary" data-enroll="${r.id}">Enroll</button>`},
    ], {empty: "No training programs available."});
    const titles = Object.fromEntries(catalog.map(c => [c.id, c.title]));
    renderTable("#trainingMine", mine, [
      {label: "Program", render: r => esc(titles[r.program_id] || `#${r.program_id}`)},
      {label: "Status", render: r => badge(r.status)}, {label: "Score", render: r => fmtNum(r.score)},
      {label: "", render: r => r.status !== "completed" ? `<button class="btn btn-sm btn-outline-success" data-complete="${r.program_id}">Mark done</button>` : fmtDate(r.completed_at)},
    ], {empty: "You are not enrolled in any program."});
  });

  document.addEventListener("click", async (ev) => {
    const enroll = ev.target.closest("[data-enroll]");
    const done = ev.target.closest("[data-complete]");
    if (!enroll && !done) return;
    try {
      if (enroll) {
        await apiFetch(`/api/training/${enroll.dataset.enroll}/enroll`, {method: "POST", body: {}});
        toast("Enrolled! See you in class.");
      } else {
        await apiFetch(`/api/training/${done.dataset.complete}/complete`, {method: "POST", body: {}});
        toast("Training marked as completed");
      }
      TV.reload("training");
    } catch (e) { toastError(e); }
  });

  TV.register("recognitions", async () => {
    loading("#recognitionFeed");
    try {
      const dir = await directory();
      fillSelect('#recognitionForm [name="receiver_id"]', dir.filter(e => e.id !== EID()), "id",
        e => `${e.name}${e.department_name ? " — " + e.department_name : ""}`, "Choose a colleague…");
    } catch (e) { /* directory unavailable -> select stays empty */ }
    try {
      const [recs, map] = await Promise.all([apiFetch("/api/recognitions", {query: {limit: 30}}), nameMap()]);
      $("#recognitionFeed").innerHTML = recs.length ? recs.map(r => `
        <div class="tv-recog"><div><b>${empName(map, r.giver_id)}</b> <i class="bi bi-arrow-right"></i> <b>${empName(map, r.receiver_id)}</b>
          ${r.points ? `<span class="tv-badge tv-badge-info ms-1">+${esc(r.points)} pts</span>` : ""}</div>
          <div class="my-1">${esc(r.message)}</div>
          <div class="meta">${badge(r.category)} · ${fmtDate(r.created_at)}</div></div>`).join("")
        : '<div class="text-muted">No recognitions yet. Be the first!</div>';
    } catch (e) { showError("#recognitionFeed", e); }
  });

  bindForm("#recognitionForm", async (form, d) => {
    d.receiver_id = Number(d.receiver_id);
    await apiFetch("/api/recognitions", {method: "POST", body: d});
    toast("Recognition sent 🎉");
    form.reset();
    TV.reload("recognitions");
  });

  TV.register("surveys", async () => {
    const box = $("#surveyList");
    loading(box);
    try {
      const surveys = await apiFetch("/api/surveys", {query: {status: "active"}});
      if (!surveys.length) { box.innerHTML = '<div class="col-12"><div class="tv-empty">No active surveys right now.</div></div>'; return; }
      box.innerHTML = surveys.map(s => {
        const qs = (s.questions || []).map((q, i) => {
          const text = typeof q === "string" ? q : (q.text || q.question || `Question ${i + 1}`);
          const type = typeof q === "string" ? "text" : (q.type || "rating");
          const input = type === "rating"
            ? `<select class="form-select form-select-sm" name="q${i}" data-int required><option value="">Select…</option>
                ${[5, 4, 3, 2, 1].map(n => `<option value="${n}">${n} — ${["", "Very poor", "Poor", "Okay", "Good", "Excellent"][n]}</option>`).join("")}</select>`
            : `<textarea class="form-control form-control-sm" name="q${i}" rows="2"></textarea>`;
          return `<div class="mb-2"><label class="form-label small fw-semibold">${esc(text)}</label>${input}</div>`;
        }).join("");
        return `<div class="col-lg-6"><div class="card h-100"><div class="card-header">${esc(s.title)}</div>
          <form class="card-body" data-survey="${s.id}"><p class="small text-muted">${esc(s.description || "")}</p>${qs}
          <button class="btn btn-primary btn-sm" type="submit">Submit response</button></form></div></div>`;
      }).join("");
    } catch (e) { showError(box, e); }
  });

  document.addEventListener("submit", async (ev) => {
    const form = ev.target.closest("form[data-survey]");
    if (!form) return;
    ev.preventDefault();
    const answers = formData(form);
    try {
      await apiFetch(`/api/surveys/${form.dataset.survey}/respond`, {method: "POST", body: {answers}});
      toast("Thank you! Your response was recorded anonymously.");
      form.innerHTML = '<div class="text-success"><i class="bi bi-check-circle"></i> Response submitted.</div>';
    } catch (e) { toastError(e); }
  });

  // ================================================================ MANAGER
  async function myTeam() {
    if (!EID()) return [];
    const team = await apiFetch("/api/employees", {query: {manager_id: EID(), limit: 500}});
    return team.filter(e => e.id !== EID());
  }

  TV.register("team", async () => {
    loading("#teamTable");
    let team = [];
    try {
      team = await myTeam();
      $("#teamSize").textContent = team.length;
      renderTable("#teamTable", team, [
        {label: "Name", render: r => `<b>${esc(r.first_name)} ${esc(r.last_name)}</b>`},
        {key: "position_title", label: "Position"}, {key: "email", label: "Email"},
        {label: "Type", render: r => badge(r.employment_type)}, {label: "Hired", render: r => fmtDate(r.hire_date)},
        {label: "Status", render: r => badge(r.status)},
      ], {empty: "No direct reports."});
    } catch (e) { showError("#teamTable", e); $("#teamSize").textContent = "–"; }
    apiFetch("/api/leave/requests", {query: {status: "pending"}})
      .then(r => { $("#teamPending").textContent = r.filter(x => x.employee_id !== EID()).length; })
      .catch(() => { $("#teamPending").textContent = "–"; });
    apiFetch("/api/performance")
      .then(rows => {
        const ids = new Set(team.map(t => t.id));
        const ratings = rows.filter(r => ids.has(r.employee_id) && r.overall_rating).map(r => r.overall_rating);
        $("#teamRating").textContent = ratings.length ? fmtNum(ratings.reduce((a, b) => a + b, 0) / ratings.length, 2) : "–";
      }).catch(() => { $("#teamRating").textContent = "–"; });
  });

  TV.register("approvals", async () => {
    loading("#approvalLeave");
    loading("#approvalWorkflows");
    try {
      const reqs = (await apiFetch("/api/leave/requests", {query: {status: "pending"}})).filter(r => r.employee_id !== EID());
      renderTable("#approvalLeave", reqs, [
        {label: "Employee", render: r => `<b>${esc(r.first_name)} ${esc(r.last_name)}</b>`},
        {label: "Type", render: r => badge(r.leave_type)}, {label: "From", render: r => fmtDate(r.start_date)},
        {label: "To", render: r => fmtDate(r.end_date)}, {key: "days", label: "Days"}, {key: "reason", label: "Reason"},
        {label: "", className: "text-end text-nowrap", render: r => `
          <button class="btn btn-sm btn-success" data-leave-decide="approve" data-id="${r.id}"><i class="bi bi-check-lg"></i> Approve</button>
          <button class="btn btn-sm btn-outline-danger" data-leave-decide="reject" data-id="${r.id}"><i class="bi bi-x-lg"></i> Reject</button>`},
      ], {empty: "No pending leave requests. 🎉"});
    } catch (e) { showError("#approvalLeave", e); }
    try {
      const role = me.role === "manager" ? "manager" : "hr";
      const wfs = await apiFetch("/api/workflows", {query: {approver_role: role}});
      renderTable("#approvalWorkflows", wfs, [
        {key: "id", label: "#"}, {label: "Type", render: r => badge(r.type)},
        {label: "Requester", render: r => esc(r.requester_id ?? "–")},
        {label: "Details", render: r => `<span class="small text-muted">${esc(Object.entries(r.data || {}).slice(0, 4).map(([k, v]) => `${k}: ${v}`).join(", "))}</span>`},
        {label: "Step", render: r => `${esc(r.current_step)} / ${esc((r.steps || []).length)}`},
        {label: "Status", render: r => badge(r.status)},
        {label: "", className: "text-end text-nowrap", render: r => `
          <button class="btn btn-sm btn-success" data-wf-decide="approve" data-id="${r.id}">Approve</button>
          <button class="btn btn-sm btn-outline-danger" data-wf-decide="reject" data-id="${r.id}">Reject</button>`},
      ], {empty: "No workflows waiting for you."});
    } catch (e) { showError("#approvalWorkflows", e); }
  });

  document.addEventListener("click", async (ev) => {
    const lb = ev.target.closest("[data-leave-decide]");
    const wb = ev.target.closest("[data-wf-decide]");
    if (!lb && !wb) return;
    const btn = lb || wb;
    const decision = btn.dataset.leaveDecide || btn.dataset.wfDecide;
    const comment = decision === "reject" ? (prompt("Reason for rejection (optional):") ?? null) : null;
    if (decision === "reject" && comment === null) return;
    try {
      if (lb) await apiFetch(`/api/leave/requests/${btn.dataset.id}`, {method: "PUT", body: {decision, comment}});
      else await apiFetch(`/api/workflows/${btn.dataset.id}/decide`, {method: "PUT", body: {decision, comment}});
      toast(`Request ${decision === "approve" ? "approved" : "rejected"}`);
      TV.reload("approvals");
    } catch (e) { toastError(e); }
  });

  TV.register("team-performance", async () => {
    loading("#reviewTable");
    try {
      const people = me.role === "manager" ? (await myTeam()).map(e => ({id: e.id, name: `${e.first_name} ${e.last_name}`}))
                                           : (await directory()).filter(e => e.id !== EID());
      fillSelect('#reviewForm [name="employee_id"]', people, "id", e => e.name, "Choose…");
    } catch (e) { /* ignore */ }
    try {
      const [rows, map] = await Promise.all([apiFetch("/api/performance"), nameMap()]);
      renderTable("#reviewTable", rows.filter(r => r.employee_id !== EID() || r.reviewer_id !== EID()), [
        {label: "Employee", render: r => empName(map, r.employee_id)}, {key: "review_period", label: "Period"},
        {label: "Type", render: r => badge(r.type)},
        {label: "Rating", render: r => r.overall_rating ? `${"★".repeat(Math.round(r.overall_rating))}<span class="text-muted">${"★".repeat(5 - Math.round(r.overall_rating))}</span>` : "–"},
        {key: "strengths", label: "Strengths"}, {label: "Status", render: r => badge(r.status)},
      ], {empty: "No reviews yet."});
    } catch (e) { showError("#reviewTable", e); }
  });

  bindForm("#reviewForm", async (form, d) => {
    d.employee_id = Number(d.employee_id);
    await apiFetch("/api/performance", {method: "POST", body: d});
    toast("Review saved");
    form.reset();
    TV.reload("team-performance");
  });

  TV.register("team-attendance", async () => {
    loading("#attendanceTable");
    try {
      const [rows, map] = await Promise.all([apiFetch("/api/attendance", {query: {from: daysAgo(14), limit: 500}}), nameMap()]);
      renderTable("#attendanceTable", rows, [
        {label: "Employee", render: r => empName(map, r.employee_id)}, {label: "Date", render: r => fmtDate(r.date)},
        {key: "check_in", label: "In"}, {key: "check_out", label: "Out"}, {label: "Status", render: r => badge(r.status)},
        {key: "notes", label: "Notes"},
      ], {empty: "No attendance records in the last 14 days."});
    } catch (e) { showError("#attendanceTable", e); }
  });

  // ================================================================ HR
  let employeeModal = null;

  async function fillOrgSelects(root) {
    const [d, p, dir] = await Promise.allSettled([departments(), positions(), directory()]);
    if (d.status === "fulfilled") root.querySelectorAll('[name="department_id"]').forEach(s => fillSelect(s, d.value, "id", x => x.name, "—"));
    if (p.status === "fulfilled") root.querySelectorAll('[name="position_id"]').forEach(s => fillSelect(s, p.value, "id", x => x.title, "—"));
    if (dir.status === "fulfilled") root.querySelectorAll('[name="manager_id"]').forEach(s => fillSelect(s, dir.value, "id", x => x.name, "—"));
  }

  TV.register("employees", async () => {
    loading("#employeeTable");
    const q = $("#empSearchForm")?.q.value.trim();
    const status = $("#empStatusFilter")?.value;
    try {
      const rows = await apiFetch("/api/employees", {query: {q, status, limit: 500}});
      renderTable("#employeeTable", rows, [
        {key: "id", label: "#"}, {label: "Name", render: r => `<b>${esc(r.first_name)} ${esc(r.last_name)}</b>`},
        {key: "email", label: "Email"}, {key: "department_name", label: "Department"},
        {key: "position_title", label: "Position"}, {key: "manager_name", label: "Manager"},
        {label: "National ID", render: r => `<span class="tv-mono">${esc(r.national_id || "–")}</span>`},
        {label: "Status", render: r => badge(r.status)},
        {label: "", className: "text-end text-nowrap", render: r => `
          <button class="btn btn-sm btn-outline-primary" data-edit-emp="${r.id}" title="Edit"><i class="bi bi-pencil"></i></button>
          ${r.status !== "terminated" ? `<button class="btn btn-sm btn-outline-danger" data-term-emp="${r.id}" title="Terminate"><i class="bi bi-person-x"></i></button>` : ""}`},
      ], {empty: "No employees match your filters."});
    } catch (e) { showError("#employeeTable", e); }
  });

  if (has("employees")) {
    $("#empSearchForm").addEventListener("submit", (ev) => { ev.preventDefault(); TV.reload("employees"); });
    $("#empStatusFilter").addEventListener("change", () => TV.reload("employees"));
  }

  async function openEmployeeModal(id) {
    const form = $("#employeeForm");
    form.reset();
    form.id.value = id || "";
    $("#employeeModalTitle").textContent = id ? "Edit employee" : "Add employee";
    form.querySelectorAll(".tv-create-only").forEach(n => n.classList.toggle("d-none", !!id));
    form.querySelectorAll(".tv-edit-only").forEach(n => n.classList.toggle("d-none", !id));
    await fillOrgSelects(form);
    if (id) {
      try {
        const e = await apiFetch(`/api/employees/${id}`);
        ["first_name", "last_name", "email", "phone", "date_of_birth", "hire_date", "employment_type", "department_id",
         "position_id", "manager_id", "address", "status"].forEach(k => { if (form[k]) form[k].value = e[k] ?? ""; });
        form.national_id.value = e.national_id && !String(e.national_id).includes("*") ? e.national_id : "";
      } catch (e) { toastError(e); return; }
    } else {
      form.hire_date.value = today();
    }
    employeeModal = employeeModal || new bootstrap.Modal("#employeeModal");
    employeeModal.show();
  }

  document.addEventListener("click", async (ev) => {
    if (ev.target.closest('[data-action="new-employee"]')) { openEmployeeModal(null); return; }
    const edit = ev.target.closest("[data-edit-emp]");
    if (edit) { openEmployeeModal(edit.dataset.editEmp); return; }
    const term = ev.target.closest("[data-term-emp]");
    if (term) {
      const reason = prompt("Termination reason:");
      if (reason === null) return;
      try {
        await apiFetch(`/api/employees/${term.dataset.termEmp}/terminate`, {method: "POST", body: {reason}});
        toast("Employee terminated — their account will be disabled.", "warning");
        invalidate("dir");
        TV.reload("employees");
      } catch (e) { toastError(e); }
    }
  });

  bindForm("#employeeForm", async (form, d) => {
    const id = d.id;
    delete d.id;
    ["department_id", "position_id", "manager_id"].forEach(k => { if (form[k] && form[k].value === "") d[k] = null; });
    if (id) {
      delete d.salary;
      await apiFetch(`/api/employees/${id}`, {method: "PUT", body: d});
      toast("Employee updated");
    } else {
      delete d.status;
      await apiFetch("/api/employees", {method: "POST", body: d});
      toast("Employee created — onboarding and a user account are set up automatically.");
    }
    employeeModal?.hide();
    invalidate("dir");
    TV.reload("employees");
  });

  TV.register("org", async () => {
    loading("#deptTable");
    loading("#positionTable");
    invalidate("depts", "positions");
    try {
      const [depts, pos, map] = await Promise.all([departments(), positions(), nameMap()]);
      const deptName = Object.fromEntries(depts.map(d => [d.id, d.name]));
      renderTable("#deptTable", depts, [
        {key: "id", label: "#"}, {label: "Name", render: r => `<b>${esc(r.name)}</b>`},
        {label: "Head", render: r => empName(map, r.head_id)}, {label: "Parent", render: r => esc(deptName[r.parent_id] || "–")},
        {key: "employee_count", label: "Employees"},
      ]);
      renderTable("#positionTable", pos, [
        {key: "title", label: "Title"}, {label: "Department", render: r => esc(deptName[r.department_id] || "–")},
        {key: "level", label: "Level"}, {key: "headcount_budget", label: "HC budget"},
      ]);
      fillSelect('#positionForm [name="department_id"]', depts, "id", d => d.name, "Department");
    } catch (e) { showError("#deptTable", e); showError("#positionTable", e); }
  });

  bindForm("#deptForm", async (form, d) => {
    await apiFetch("/api/departments", {method: "POST", body: d});
    toast("Department created");
    form.reset();
    TV.reload("org");
  });
  bindForm("#positionForm", async (form, d) => {
    await apiFetch("/api/positions", {method: "POST", body: d});
    toast("Position created");
    form.reset();
    TV.reload("org");
  });

  let openReqs = [];
  let reqTitles = {};
  let candNames = {};
  TV.register("recruitment", async () => {
    loading("#reqTable");
    loading("#candTable");
    loading("#appTable");
    try {
      const d = await departments();
      fillSelect('#reqForm [name="department_id"]', d, "id", x => x.name, "—");
    } catch (e) { /* core HR may be down; recruitment still works */ }
    try {
      const reqs = await apiFetch("/api/requisitions");
      openReqs = reqs.filter(r => ["open", "in_progress", "draft"].includes(r.status));
      reqTitles = Object.fromEntries(reqs.map(r => [r.id, r.title]));
      renderTable("#reqTable", reqs, [
        {key: "id", label: "#"}, {label: "Title", render: r => `<b>${esc(r.title)}</b>`},
        {label: "Skills", render: r => (Array.isArray(r.required_skills) ? r.required_skills : []).map(s => `<span class="badge text-bg-light border">${esc(s)}</span>`).join(" ")},
        {key: "min_experience_years", label: "Min yrs"}, {label: "Status", render: r => badge(r.status)},
        {label: "Created", render: r => fmtDate(r.created_at)},
      ], {empty: "No requisitions yet."});
      fillSelect('#candForm [name="requisition_id"]', openReqs, "id", r => `#${r.id} ${r.title}`, "— none —");
    } catch (e) { showError("#reqTable", e); }
    try {
      const cands = await apiFetch("/api/candidates");
      candNames = Object.fromEntries(cands.map(c => [c.id, c.anonymized ? "anonymized" : `${c.first_name} ${c.last_name}`]));
      const reqOptions = openReqs.map(r => `<option value="${r.id}">#${r.id} ${esc(r.title)}</option>`).join("");
      renderTable("#candTable", cands, [
        {label: "Name", render: r => r.anonymized ? '<i class="text-muted">anonymized</i>' : `<b>${esc(r.first_name)} ${esc(r.last_name)}</b>`},
        {key: "email", label: "Email"}, {label: "Skills", render: r => esc((Array.isArray(r.skills) ? r.skills : []).join(", "))},
        {key: "experience_years", label: "Yrs"}, {label: "Status", render: r => badge(r.status)},
        {label: "CV screening", className: "text-nowrap", render: r => r.anonymized ? "" : `
          <div class="input-group input-group-sm" style="min-width:220px"><select class="form-select" data-screen-req="${r.id}">${reqOptions}</select>
          <button class="btn btn-outline-primary" data-screen="${r.id}"><i class="bi bi-cpu"></i> Screen</button></div>`},
      ], {empty: "No candidates yet."});
    } catch (e) { showError("#candTable", e); }
    try {
      const apps = await apiFetch("/api/applications");
      const stages = ["applied", "screened", "interview_scheduled", "interviewed", "offered", "hired", "rejected"];
      renderTable("#appTable", apps, [
        {key: "id", label: "#"}, {label: "Candidate", render: r => esc(candNames[r.candidate_id] || `#${r.candidate_id}`)},
        {label: "Requisition", render: r => esc(reqTitles[r.requisition_id] || `#${r.requisition_id}`)},
        {label: "CV match", render: r => r.cv_match_score !== null && r.cv_match_score !== undefined ? `${fmtNum(r.cv_match_score)}%` : "–"},
        {label: "Stage", render: r => `<select class="form-select form-select-sm" data-app-stage="${r.id}" ${["hired", "rejected"].includes(r.stage) ? "disabled" : ""}>
          ${stages.map(s => `<option value="${s}" ${s === r.stage ? "selected" : ""}>${s.replace(/_/g, " ")}</option>`).join("")}</select>`},
        {label: "Updated", render: r => fmtDate(r.updated_at)},
      ], {empty: "No applications yet."});
    } catch (e) { showError("#appTable", e); }
  });

  bindForm("#reqForm", async (form, d) => {
    d.required_skills = splitList(d.required_skills);
    await apiFetch("/api/requisitions", {method: "POST", body: d});
    toast("Requisition created");
    form.reset();
    TV.reload("recruitment");
  });
  bindForm("#candForm", async (form, d) => {
    d.skills = splitList(d.skills);
    if (!d.requisition_id) delete d.requisition_id;
    await apiFetch("/api/candidates", {method: "POST", body: d});
    toast("Candidate added");
    form.reset();
    TV.reload("recruitment");
  });

  document.addEventListener("click", async (ev) => {
    const b = ev.target.closest("[data-screen]");
    if (!b) return;
    const sel = document.querySelector(`[data-screen-req="${b.dataset.screen}"]`);
    if (!sel || !sel.value) { toast("Create an open requisition first", "warning"); return; }
    try {
      const r = await apiFetch(`/api/candidates/${b.dataset.screen}/screen`, {method: "POST", body: {requisition_id: Number(sel.value)}});
      const box = $("#screenResult");
      box.classList.remove("d-none");
      box.innerHTML = `<b>CV match score: ${fmtNum(r.match_score)}%</b> (advisory — a human decides)<br>
        <span class="small">Matched: ${esc((r.matched_skills || []).join(", ") || "none")} · Missing: ${esc((r.missing_skills || []).join(", ") || "none")}
        · Meets min. experience: ${r.meets_min_experience ? "yes" : "no"}</span>`;
    } catch (e) { toastError(e); }
  });

  document.addEventListener("change", async (ev) => {
    const s = ev.target.closest("[data-app-stage]");
    if (!s) return;
    if (s.value === "hired" && !confirm("Mark as hired? This creates an employee record in Core HR.")) { TV.reload("recruitment"); return; }
    try {
      await apiFetch(`/api/applications/${s.dataset.appStage}`, {method: "PUT", body: {stage: s.value}});
      toast(`Application moved to "${s.value.replace(/_/g, " ")}"`);
      if (s.value === "hired") invalidate("dir");
      TV.reload("recruitment");
    } catch (e) { toastError(e); TV.reload("recruitment"); }
  });

  TV.register("onboarding", async () => {
    try {
      const dir = await directory();
      fillSelect("#onbEmployee", dir, "id", e => `${e.name}${e.department_name ? " — " + e.department_name : ""}`, "Choose employee…");
    } catch (e) { showError("#onbTasks", e); }
  });

  async function loadOnboarding() {
    const id = $("#onbEmployee").value;
    if (!id) { toast("Choose an employee first", "warning"); return; }
    loading("#onbTasks");
    try {
      const r = await apiFetch(`/api/onboarding/${id}`, {query: {type: $("#onbType").value}});
      if (!r.tasks.length) { $("#onbTasks").innerHTML = '<div class="text-muted">No checklist yet — click "Generate checklist".</div>'; return; }
      $("#onbTasks").innerHTML = `
        <div class="d-flex justify-content-between small mb-1"><span>${r.completed} of ${r.total} tasks done</span><b>${fmtNum(r.progress_percent, 0)}%</b></div>
        <div class="progress mb-3" style="height:8px"><div class="progress-bar" style="width:${r.progress_percent}%"></div></div>
        <ul class="list-group">${r.tasks.map(t => `
          <li class="list-group-item d-flex align-items-center gap-2">
            <input class="form-check-input mt-0" type="checkbox" data-onb-task="${t.id}" ${t.completed ? "checked" : ""}>
            <div class="flex-grow-1 ${t.completed ? "text-decoration-line-through text-muted" : ""}">${esc(t.task || t.task_name || t.title)}</div>
            <span class="badge text-bg-light border">${esc(t.department || "")}</span>
            <span class="small text-muted">${t.due_date ? "due " + fmtDate(t.due_date) : ""}</span></li>`).join("")}</ul>`;
    } catch (e) { showError("#onbTasks", e); }
  }

  if (has("onboarding")) {
    $("#onbLoad").addEventListener("click", loadOnboarding);
    $("#onbType").addEventListener("change", () => $("#onbEmployee").value && loadOnboarding());
    $("#onbEmployee").addEventListener("change", loadOnboarding);
    $("#onbCreate").addEventListener("click", async () => {
      const id = $("#onbEmployee").value;
      if (!id) { toast("Choose an employee first", "warning"); return; }
      try {
        const r = await apiFetch(`/api/onboarding/${id}`, {method: "POST", body: {type: $("#onbType").value}});
        toast(r.created ? `Created ${r.created} tasks` : "Checklist already exists", r.created ? "success" : "info");
        loadOnboarding();
      } catch (e) { toastError(e); }
    });
    document.addEventListener("change", async (ev) => {
      const cb = ev.target.closest("[data-onb-task]");
      if (!cb) return;
      try {
        await apiFetch(`/api/onboarding/tasks/${cb.dataset.onbTask}`, {method: "PUT", body: {completed: cb.checked}});
        loadOnboarding();
      } catch (e) { toastError(e); cb.checked = !cb.checked; }
    });
  }

  TV.register("payroll", async () => {
    loading("#payrollRuns");
    const rk = $('#payrollForm [name="run_key"]');
    if (rk && !rk.value) rk.value = today().slice(0, 7);
    try {
      const runs = await apiFetch("/api/payroll/runs");
      renderTable("#payrollRuns", runs, [
        {label: "Period", render: r => `<b>${esc(r.run_key)}</b>`}, {label: "Status", render: r => badge(r.status)},
        {key: "employee_count", label: "Employees"}, {label: "Gross", render: r => fmtMoney(r.total_gross)},
        {label: "Net", render: r => fmtMoney(r.total_net)}, {key: "initiated_by", label: "By"},
        {label: "Completed", render: r => fmtDateTime(r.completed_at)},
        {label: "", className: "text-end text-nowrap", render: r => `
          <button class="btn btn-sm btn-outline-primary" data-run-slips="${r.id}" data-run-key="${esc(r.run_key)}">Payslips</button>
          ${["completed", "failed"].includes(r.status) ? `<button class="btn btn-sm btn-outline-danger" data-run-rollback="${r.id}">Rollback</button>` : ""}`},
      ], {empty: "No payroll runs yet."});
    } catch (e) { showError("#payrollRuns", e); }
  });

  bindForm("#payrollForm", async (form, d) => {
    const r = await apiFetch("/api/payroll/run", {method: "POST", body: d});
    toast(r.idempotent ? `Payroll ${r.run_key} already exists (idempotent — no double pay)` : `Payroll ${r.run_key} started`, r.idempotent ? "info" : "success");
    TV.reload("payroll");
    setTimeout(() => TV.reload("payroll"), 2500);
  });

  document.addEventListener("click", async (ev) => {
    const slips = ev.target.closest("[data-run-slips]");
    const rb = ev.target.closest("[data-run-rollback]");
    if (slips) {
      $("#payrollSlipsCard").classList.remove("d-none");
      $("#payrollSlipsTitle").textContent = `Payslips — ${slips.dataset.runKey}`;
      loading("#payrollSlips");
      try {
        const [rows, map] = await Promise.all([apiFetch(`/api/payroll/runs/${slips.dataset.runSlips}/payslips`), nameMap()]);
        renderTable("#payrollSlips", rows, [
          {label: "Employee", render: r => empName(map, r.employee_id)},
          {label: "Gross", render: r => fmtMoney(r.gross_salary, r.currency)}, {label: "Bonus", render: r => fmtMoney(r.bonus, r.currency)},
          {label: "Tax", render: r => fmtMoney(r.tax, r.currency)}, {label: "SS", render: r => fmtMoney(r.social_security, r.currency)},
          {label: "Net", render: r => `<b>${fmtMoney(r.net_salary, r.currency)}</b>`},
          {label: "IBAN", render: r => `<span class="tv-mono">${esc(r.iban || "–")}</span>`},
        ], {empty: "No payslips in this run."});
      } catch (e) { showError("#payrollSlips", e); }
    }
    if (rb && confirm("Roll back this payroll run? All its payslips will be deleted.")) {
      try {
        await apiFetch(`/api/payroll/runs/${rb.dataset.runRollback}/rollback`, {method: "POST", body: {}});
        toast("Payroll run rolled back", "warning");
        TV.reload("payroll");
      } catch (e) { toastError(e); }
    }
  });

  TV.register("benefits", async () => {
    loading("#benefitTable");
    try {
      const rows = await apiFetch("/api/benefits");
      renderTable("#benefitTable", rows, [
        {label: "Name", render: r => `<b>${esc(r.name)}</b>`}, {label: "Category", render: r => badge(r.category)},
        {label: "Monthly cost", render: r => fmtMoney(r.monthly_cost)}, {key: "description", label: "Description"},
      ], {empty: "No benefits defined."});
    } catch (e) { showError("#benefitTable", e); }
  });

  bindForm("#benefitForm", async (form, d) => {
    await apiFetch("/api/benefits", {method: "POST", body: d});
    toast("Benefit added");
    form.reset();
    TV.reload("benefits");
  });

  TV.register("training-admin", async () => {
    loading("#enrollmentTable");
    invalidate("training");
    try {
      const [catalog, rows, map] = await Promise.all([trainingCatalog(), apiFetch("/api/training/enrollments"), nameMap()]);
      const titles = Object.fromEntries(catalog.map(c => [c.id, c.title]));
      renderTable("#enrollmentTable", rows, [
        {label: "Employee", render: r => empName(map, r.employee_id)},
        {label: "Program", render: r => esc(titles[r.program_id] || `#${r.program_id}`)},
        {label: "Status", render: r => badge(r.status)}, {label: "Score", render: r => fmtNum(r.score)},
        {label: "Enrolled", render: r => fmtDate(r.enrolled_at || r.created_at)}, {label: "Completed", render: r => fmtDate(r.completed_at)},
      ], {empty: "No enrollments yet."});
    } catch (e) { showError("#enrollmentTable", e); }
  });

  bindForm("#programForm", async (form, d) => {
    await apiFetch("/api/training", {method: "POST", body: d});
    toast("Training program created");
    form.reset();
    invalidate("training");
    TV.reload("training-admin");
  });

  TV.register("ai-review", async () => {
    loading("#recoTable");
    loading("#surveyAdminTable");
    try {
      const recs = await apiFetch("/api/recommendations", {query: {status: "pending"}});
      renderTable("#recoTable", recs, [
        {label: "Type", render: r => badge(r.type)}, {key: "recommendation", label: "Recommendation"},
        {key: "reasoning", label: "Reasoning"}, {label: "Confidence", render: r => `${fmtNum(100 * (r.confidence || 0), 0)}%`},
        {label: "", className: "text-end text-nowrap", render: r => `
          <button class="btn btn-sm btn-success" data-reco="approve" data-id="${r.id}">Approve</button>
          <button class="btn btn-sm btn-outline-danger" data-reco="reject" data-id="${r.id}">Reject</button>`},
      ], {empty: "No pending recommendations."});
    } catch (e) { showError("#recoTable", e); }
    try {
      const surveys = await apiFetch("/api/surveys");
      renderTable("#surveyAdminTable", surveys, [
        {key: "id", label: "#"}, {label: "Title", render: r => `<b>${esc(r.title)}</b>`},
        {label: "Questions", render: r => (r.questions || []).length}, {label: "Status", render: r => badge(r.status)},
        {label: "", className: "text-end text-nowrap", render: r => `
          <button class="btn btn-sm btn-outline-primary" data-survey-results="${r.id}">Results</button>
          ${r.status === "draft" ? `<button class="btn btn-sm btn-outline-success" data-survey-status="active" data-id="${r.id}">Publish</button>` : ""}
          ${r.status === "active" ? `<button class="btn btn-sm btn-outline-secondary" data-survey-status="closed" data-id="${r.id}">Close</button>` : ""}`},
      ], {empty: "No surveys yet."});
    } catch (e) { showError("#surveyAdminTable", e); }
  });

  bindForm("#surveyForm", async (form, d) => {
    d.questions = String(d.questions || "").split("\n").map(l => l.trim()).filter(Boolean)
      .map(l => l.startsWith("*") ? {text: l.slice(1).trim(), type: "rating"} : {text: l, type: "text"});
    await apiFetch("/api/surveys", {method: "POST", body: d});
    toast("Survey created");
    TV.reload("ai-review");
  });

  document.addEventListener("click", async (ev) => {
    const rec = ev.target.closest("[data-reco]");
    const res = ev.target.closest("[data-survey-results]");
    const st = ev.target.closest("[data-survey-status]");
    try {
      if (rec) {
        await apiFetch(`/api/recommendations/${rec.dataset.id}`, {method: "PUT", body: {decision: rec.dataset.reco}});
        toast(`Recommendation ${rec.dataset.reco === "approve" ? "approved" : "rejected"}`);
        TV.reload("ai-review");
      } else if (res) {
        const r = await apiFetch(`/api/surveys/${res.dataset.surveyResults}/results`);
        if (r.note) toast(`${r.response_count} responses. ${r.note}`, "info");
        else toast(`${r.response_count} responses · avg sentiment ${fmtNum(r.average_sentiment, 2)} · ` +
          `👍 ${r.distribution.positive} / 😐 ${r.distribution.neutral} / 👎 ${r.distribution.negative}`, "info");
      } else if (st) {
        await apiFetch(`/api/surveys/${st.dataset.id}/status`, {method: "PUT", body: {status: st.dataset.surveyStatus}});
        toast(`Survey ${st.dataset.surveyStatus}`);
        TV.reload("ai-review");
      }
    } catch (e) { toastError(e); }
  });

  // ================================================================ EXECUTIVE
  const SUPPRESSED = '<span class="text-muted" title="Group smaller than 5 — suppressed for privacy"><i class="bi bi-eye-slash"></i> suppressed</span>';

  function kpiCard(label, value, sub, icon, cls = "") {
    return `<div class="col-sm-6 col-xl-4"><div class="tv-kpi ${cls}"><div class="tv-kpi-label">${esc(label)}</div>
      <div class="tv-kpi-value">${value}</div><div class="tv-kpi-sub">${sub || ""}</div><i class="bi ${icon} tv-kpi-icon"></i></div></div>`;
  }

  TV.register("kpis", async () => {
    loading("#kpiCards");
    try {
      const d = await apiFetch("/api/analytics/dashboard");
      const hc = d.headcount || {}, to = d.turnover || {}, ab = d.absenteeism || {}, lc = d.labor_costs || {}, pr = d.productivity || {};
      const v = (obj, fn) => obj.suppressed ? SUPPRESSED : fn();
      if (d.snapshot_date) $("#kpiSnapshot").textContent = `Snapshot ${d.snapshot_date} · pseudonymized aggregates · groups < ${d.min_group_size} suppressed`;
      $("#kpiCards").innerHTML = [
        kpiCard("Headcount", v(hc, () => fmtNum(hc.total, 0)), "active employees", "bi-people"),
        kpiCard("Turnover (12m)", v(to, () => `${fmtNum(to.rate_pct)}%`), to.leavers_suppressed ? "leaver count suppressed" : (to.leavers != null ? `${to.leavers} leavers` : ""), "bi-box-arrow-right", to.rate_pct > 15 ? "danger" : ""),
        kpiCard("Absenteeism", v(ab, () => `${fmtNum(ab.absenteeism_rate_pct, 2)}%`), v(ab, () => `${fmtNum(ab.avg_absence_days)} days avg`), "bi-calendar-x", "warn"),
        kpiCard("Monthly labor cost", v(lc, () => fmtMoney(lc.estimated_monthly_cost)), v(lc, () => `${fmtMoney(lc.avg_cost_per_employee)} / employee / yr`), "bi-cash-coin", "navy"),
        kpiCard("Avg. performance", v(pr, () => fmtNum(pr.avg_performance_rating, 2)), v(pr, () => pr.high_performer_pct != null ? `${fmtNum(pr.high_performer_pct)}% high performers` : ""), "bi-star"),
        kpiCard("Avg. training hours", v(pr, () => fmtNum(pr.avg_training_hours)), "per employee", "bi-mortarboard"),
      ].join("");
      renderTable("#kpiHeadcount", hc.by_department || [], [
        {label: "Department", render: r => esc(r.group)}, {label: "Headcount", render: r => r.suppressed ? SUPPRESSED : fmtNum(r.count, 0)},
      ], {empty: hc.suppressed ? "Suppressed: fewer than 5 employees." : "No data."});
      const merged = {};
      (lc.by_department || []).forEach(r => { merged[r.group] = {group: r.group, cost: r.suppressed ? null : r.estimated_monthly_cost, sup: r.suppressed}; });
      (pr.by_department || []).forEach(r => { merged[r.group] = Object.assign(merged[r.group] || {group: r.group}, {perf: r.suppressed ? null : r.avg_performance_rating, sup: r.suppressed}); });
      (to.by_department || []).forEach(r => { merged[r.group] = Object.assign(merged[r.group] || {group: r.group}, {turn: r.suppressed ? null : r.rate_pct}); });
      renderTable("#kpiDept", Object.values(merged), [
        {label: "Department", render: r => esc(r.group)},
        {label: "Monthly cost", render: r => r.sup ? SUPPRESSED : fmtMoney(r.cost)},
        {label: "Avg rating", render: r => r.sup ? "–" : fmtNum(r.perf, 2)},
        {label: "Turnover", render: r => r.turn != null ? `${fmtNum(r.turn)}%` : "–"},
      ], {empty: "No department data (or all groups suppressed)."});
    } catch (e) { showError("#kpiCards", e); $("#kpiHeadcount").innerHTML = ""; $("#kpiDept").innerHTML = ""; }
  });

  let forecastChart = null;
  TV.register("forecast", async () => {
    loading("#forecastTable");
    try {
      const f = await apiFetch("/api/analytics/forecast");
      if (f.suppressed || !f.history || !f.history.length) {
        $("#forecastMeta").textContent = f.suppressed ? "Forecast suppressed: not enough employees for privacy-safe aggregates." : "Not enough history to forecast yet.";
        $("#forecastTable").innerHTML = "";
        return;
      }
      const all = [...f.history.map(h => ({...h, kind: "actual"})), ...(f.forecast || []).map(p => ({...p, kind: "forecast"}))];
      $("#forecastMeta").textContent = `Method: ${f.method} · ${f.history_points} months of history · ${f.horizon_months}-month horizon`;
      if (window.Chart) {
        const labels = all.map(p => p.month);
        const hist = all.map(p => p.kind === "actual" ? p.headcount : null);
        const fc = all.map((p, i) => p.kind === "forecast" || i === f.history.length - 1 ? p.headcount : null);
        forecastChart?.destroy();
        forecastChart = new Chart($("#forecastChart"), {
          type: "line",
          data: {labels, datasets: [
            {label: "Headcount (actual)", data: hist, borderColor: "#0d9488", backgroundColor: "rgba(13,148,136,.12)", fill: true, tension: .3},
            {label: "Headcount (forecast)", data: fc, borderColor: "#0f2a44", borderDash: [6, 4], tension: .3},
          ]},
          options: {plugins: {legend: {position: "bottom"}}, scales: {y: {beginAtZero: false}}},
        });
      }
      renderTable("#forecastTable", all, [
        {key: "month", label: "Month"}, {label: "", render: r => badge(r.kind === "actual" ? "actual" : "forecast")},
        {label: "Headcount", render: r => fmtNum(r.headcount)}, {label: "Monthly labor cost", render: r => fmtMoney(r.labor_cost_monthly)},
        {label: "Attrition rate", render: r => r.attrition_rate_pct != null ? `${fmtNum(r.attrition_rate_pct)}%` : "–"},
      ]);
    } catch (e) { showError("#forecastTable", e); $("#forecastMeta").textContent = ""; }
  });

  TV.register("attrition", async () => {
    loading("#attritionTable");
    loading("#attritionModel");
    try {
      const a = await apiFetch("/api/analytics/attrition");
      const m = a.model || {};
      const coef = m.coefficients ? Object.entries(m.coefficients).map(([k, v]) =>
        `<tr><td class="small">${esc(k.replace(/_/g, " "))}</td><td class="text-end tv-mono ${v > 0 ? "text-danger" : "text-success"}">${fmtNum(v, 3)}</td></tr>`).join("") : "";
      $("#attritionModel").innerHTML = `<dl class="tv-dl mb-2"><dt>Model</dt><dd>${esc(m.type || "–")}</dd>
        <dt>Training rows</dt><dd>${esc(m.n_samples ?? "–")}</dd>
        <dt>Accuracy</dt><dd>${m.train_accuracy != null ? fmtNum(100 * m.train_accuracy) + "%" : "–"}</dd></dl>
        ${m.reason ? `<div class="small text-muted">${esc(m.reason)}</div>` : ""}
        ${coef ? `<table class="table table-sm mb-0"><thead><tr><th class="small">Feature</th><th class="small text-end">Weight</th></tr></thead><tbody>${coef}</tbody></table>` : ""}
        <p class="small text-muted mt-2 mb-0">Advisory only — no automated decisions.</p>`;
      renderTable("#attritionTable", a.predictions || [], [
        {label: "Pseudonym", render: r => `<span class="tv-mono">${esc(String(r.pseudonym).slice(0, 12))}…</span>`},
        {label: "Risk score", render: r => `<div class="d-flex align-items-center gap-2"><div class="progress flex-grow-1" style="height:6px;min-width:80px">
          <div class="progress-bar ${r.risk_level === "high" ? "bg-danger" : r.risk_level === "medium" ? "bg-warning" : ""}" style="width:${100 * r.risk_score}%"></div></div>
          <span class="small">${fmtNum(100 * r.risk_score, 0)}%</span></div>`},
        {label: "Level", render: r => badge(r.risk_level)},
      ], {empty: "No predictions available yet."});
    } catch (e) { showError("#attritionTable", e); $("#attritionModel").innerHTML = ""; }
  });

  const SCENARIO_FIELDS = {
    hiring: [["hires", "New hires *", 10], ["avg_salary", "Avg salary of hires", ""], ["months", "Period (months)", 12]],
    restructuring: [["reduction_pct", "Headcount reduction % *", 10], ["severance_months", "Severance (months)", 3]],
    compensation: [["raise_pct", "Raise % *", 5], ["affected_pct", "Employees affected %", 100]],
    attrition: [["change_pct", "Relative attrition change % (e.g. -20) *", -20]],
  };
  function renderScenarioFields() {
    const type = $("#scenarioType").value;
    $("#scenarioParams").innerHTML = SCENARIO_FIELDS[type].map(([k, label, def]) => `
      <div class="mb-2"><label class="form-label">${esc(label)}</label>
      <input class="form-control" type="number" step="any" name="p_${k}" value="${def}"></div>`).join("");
  }
  if (has("scenarios")) {
    renderScenarioFields();
    $("#scenarioType").addEventListener("change", renderScenarioFields);
  }

  const kv = (obj) => `<table class="table table-sm mb-0">${Object.entries(obj || {}).map(([k, v]) =>
    `<tr><td class="text-muted">${esc(k.replace(/_/g, " "))}</td><td class="text-end fw-semibold">${typeof v === "number" ? fmtNum(v, 2) : esc(v ?? "–")}</td></tr>`).join("")}</table>`;

  TV.register("scenarios", async () => {
    loading("#scenarioHistory");
    try {
      const r = await apiFetch("/api/analytics/scenarios");
      renderTable("#scenarioHistory", r.scenarios || [], [
        {label: "Name", render: s => `<b>${esc(s.name)}</b>`}, {label: "Type", render: s => badge(s.type)},
        {label: "Parameters", render: s => `<span class="small tv-mono">${esc(JSON.stringify(s.parameters))}</span>`},
        {label: "Created", render: s => fmtDateTime(s.created_at)},
      ], {empty: "No scenarios yet."});
    } catch (e) { showError("#scenarioHistory", e); }
  });

  bindForm("#scenarioForm", async (form, d) => {
    const parameters = {};
    Object.entries(d).forEach(([k, v]) => { if (k.startsWith("p_")) parameters[k.slice(2)] = v; });
    try {
      const r = await apiFetch("/api/analytics/scenario", {method: "POST", body: {name: d.name, type: d.type, parameters}});
      $("#scenarioResult").innerHTML = `<div class="row g-3"><div class="col-md-7"><h6 class="text-primary">Projected impact</h6>${kv(r.projected_impact)}</div>
        <div class="col-md-5"><h6 class="text-muted">Baseline</h6>${kv(r.baseline)}</div></div>`;
      TV.reload("scenarios");
    } catch (e) {
      showError("#scenarioResult", e);
    }
  });

  // ================================================================ ADMIN
  TV.register("audit", async () => {
    loading("#auditTable");
    try {
      const rows = await apiFetch("/api/audit", {query: {limit: 200}});
      renderTable("#auditTable", rows, [
        {key: "id", label: "#"}, {label: "Time", render: r => fmtDateTime(r.timestamp)},
        {key: "user_id", label: "User"}, {label: "Action", render: r => badge(r.action)},
        {key: "resource", label: "Resource"}, {key: "resource_id", label: "ID"},
        {label: "Details", render: r => `<span class="small tv-mono">${esc((r.details || "").slice(0, 90))}</span>`},
        {key: "ip_address", label: "IP"},
        {label: "Hash", render: r => `<span class="tv-mono" title="${esc(r.entry_hash)}">${esc(r.entry_hash.slice(0, 10))}…</span>`},
      ], {empty: "Audit log is empty."});
    } catch (e) { showError("#auditTable", e); }
  });

  if (has("audit")) {
    $("#auditVerify").addEventListener("click", async () => {
      try {
        const r = await apiFetch("/api/audit/verify");
        $("#auditVerifyResult").innerHTML = r.valid
          ? `<div class="alert alert-success"><i class="bi bi-shield-check"></i> Hash chain intact — ${r.entries} entries verified.</div>`
          : `<div class="alert alert-danger"><i class="bi bi-shield-exclamation"></i> Chain broken at entry #${r.first_invalid_id}: ${esc(r.reason)}</div>`;
      } catch (e) { toastError(e); }
    });
  }

  TV.register("users", async () => {
    loading("#userTable");
    try {
      const rows = await apiFetch("/api/users");
      renderTable("#userTable", rows, [
        {key: "id", label: "#"}, {label: "Username", render: r => `<b>${esc(r.username)}</b>`},
        {label: "Role", render: r => badge(r.role)}, {key: "employee_id", label: "Employee"},
        {label: "Dept scope", render: r => esc((r.department_scope || []).join(", ") || "all")},
        {label: "Active", render: r => badge(r.is_active ? "active" : "disabled")},
        {label: "Failed", render: r => esc(r.failed_attempts)},
        {label: "Locked", render: r => r.locked ? badge("locked") : ""},
        {label: "", className: "text-end text-nowrap", render: r => `
          ${r.locked || r.failed_attempts ? `<button class="btn btn-sm btn-outline-primary" data-user-unlock="${r.id}">Unlock</button>` : ""}
          ${r.username !== "admin" ? `<button class="btn btn-sm btn-outline-${r.is_active ? "danger" : "success"}" data-user-active="${r.is_active ? 0 : 1}" data-id="${r.id}">${r.is_active ? "Disable" : "Enable"}</button>` : ""}`},
      ]);
    } catch (e) { showError("#userTable", e); }
  });

  document.addEventListener("click", async (ev) => {
    const u = ev.target.closest("[data-user-unlock]");
    const a = ev.target.closest("[data-user-active]");
    try {
      if (u) { await apiFetch(`/api/users/${u.dataset.userUnlock}/unlock`, {method: "POST", body: {}}); toast("Account unlocked"); TV.reload("users"); }
      if (a) { await apiFetch(`/api/users/${a.dataset.id}`, {method: "PUT", body: {is_active: a.dataset.userActive === "1"}}); toast("Account updated"); TV.reload("users"); }
    } catch (e) { toastError(e); }
  });

  // ================================================================ start
  document.addEventListener("DOMContentLoaded", async () => {
    try {
      const r = await apiFetch("/api/auth/me");
      me = r.user;
      TV.setSession(TV.getToken(), me);
    } catch (e) { /* 401 handled by apiFetch */ }
    TV.start();
  });
})();

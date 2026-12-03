const routes = {
  authConfig: "/auth/config",
  settings: "/settings",
  presign: "/uploads/presign",
  casesFromS3: "/cases/from-s3",
  unmatched: "/packets/unmatched",
  cohorts: "/cohorts",
  cohortStudents: (id) => `/cohorts/${encodeURIComponent(id)}/students`,
  importPreview: (id) => `/cohorts/${encodeURIComponent(id)}/imports/preview`,
  importConfirm: (id, previewId) => `/cohorts/${encodeURIComponent(id)}/imports/${encodeURIComponent(previewId)}/confirm`,
  cases: "/cases",
  detail: (id) => `/cases/${encodeURIComponent(id)}`,
  courses: (id) => `/cases/${encodeURIComponent(id)}/courses`,
  attach: (id) => `/cases/${encodeURIComponent(id)}/attach`,
  attachS3: (id) => `/cases/${encodeURIComponent(id)}/attach-s3`,
  candidates: (id) => `/cases/${encodeURIComponent(id)}/candidates`,
  assign: (id) => `/cases/${encodeURIComponent(id)}/assign`,
  process: (id) => `/cases/${encodeURIComponent(id)}/process`,
  page: (id, n) => `/cases/${encodeURIComponent(id)}/pages/${n}.png`,
  correct: (id) => `/cases/${encodeURIComponent(id)}/corrections`,
  resolve: (id, index) => `/cases/${encodeURIComponent(id)}/issues/${index}/resolve`,
  match: (id) => `/cases/${encodeURIComponent(id)}/match`,
  linkIdentity: (id) => `/cases/${encodeURIComponent(id)}/link-identity`,
  participating: (id) => `/cases/${encodeURIComponent(id)}/participating`,
  context: (id) => `/cases/${encodeURIComponent(id)}/context`,
  participations: (id) => `/cases/${encodeURIComponent(id)}/participations`,
  approve: (id) => `/cases/${encodeURIComponent(id)}/approve`,
  reevaluateRules: (id) => `/cases/${encodeURIComponent(id)}/rules/reevaluate`,
  reopen: (id) => `/cases/${encodeURIComponent(id)}/reopen`,
  audit: (id) => `/cases/${encodeURIComponent(id)}/audit`,
  summary: (id) => `/cases/${encodeURIComponent(id)}/summary.pdf`,
  packet: (id) => `/cases/${encodeURIComponent(id)}/packet.pdf`,
};

const stateBadges = {
  present: ["✓", "Present", "positive"],
  missing: ["○", "Missing", "neutral"],
  redacted: ["▣", "Redacted", "neutral"],
  unreadable: ["?", "Unreadable", "attention"],
  conflicting: ["!", "Conflicting", "attention"],
  not_applicable: ["−", "Not applicable", "neutral"],
};

const ruleBadges = {
  met: ["✓", "Met", "positive"],
  not_met: ["×", "Not met", "negative"],
  unknown: ["?", "Unknown", "neutral"],
  needs_review: ["!", "Needs review", "attention"],
};

const eligibilityBadges = {
  eligible: ["✓", "Eligible", "positive"],
  not_eligible: ["×", "Not eligible", "negative"],
  needs_verification: ["!", "Needs verification", "attention"],
};

const severityBadges = {
  blocking: ["!", "Blocking", "negative"],
  warning: ["!", "Warning", "attention"],
  info: ["ⓘ", "Info", "neutral"],
};

const modeNotices = {
  fixture: ["FIXTURE EXTRACTION", "Values are ground-truth replays."],
  real: ["REAL EXTRACTION", "Values are machine-read and need review."],
  unknown: ["EXTRACTION MODE UNKNOWN", "The extraction mode was not recorded for this case."],
};

const $ = (id) => document.getElementById(id);
const view = {
  summary: null,
  mode: null,
  authMode: "local_dev",
  cognito: null,
  oidcManager: null,
  idToken: null,
  schoolId: null,
  asyncProcessing: false,
  presignedUploads: false,
  pageBlobUrl: null,
  filename: "",
  pages: [],
  page: null,
  selected: null,
  fields: new Map(),
  editor: null,
  filter: "all",
  cohorts: [],
  activeCohort: "",
  cohortFilter: "all",
  studentSearch: "",
  preview: null,
  busy: false,
};
let formNumber = 0;

function element(tag, text, className) {
  const result = document.createElement(tag);
  if (text != null) result.textContent = text;
  if (className) result.className = className;
  return result;
}

function button(text, click, className) {
  const result = element("button", text, className);
  result.type = "button";
  result.addEventListener("click", click);
  return result;
}

function link(text, target) {
  const result = element("a", text);
  result.href = target;
  return result;
}

function badge([icon, label, tone]) {
  const result = element("span", null, "badge " + tone);
  const symbol = element("span", icon);
  symbol.setAttribute("aria-hidden", "true");
  result.append(symbol, element("span", label));
  return result;
}

function title(value) {
  const words = value.replace(/[_.]/g, " ").replace(/\b(gpa|qpa|ssn|crn|id|msis)\b/gi, (word) => word.toUpperCase());
  return words.charAt(0).toUpperCase() + words.slice(1);
}

function count(number, singular, plural = singular + "s") {
  return number + " " + (number === 1 ? singular : plural);
}

function renderMode(mode) {
  const notice = $("extraction-mode");
  if (notice.dataset.mode === mode) return;
  const [label, explanation] = modeNotices[mode];
  notice.dataset.mode = mode;
  notice.replaceChildren(element("strong", label), " " + explanation);
}

const actor = $("actor");
actor.value = localStorage.getItem("dualpath.actor") || actor.value;
actor.addEventListener("input", () => localStorage.setItem("dualpath.actor", actor.value.trim()));

function authHeaders(extra = {}) {
  if (view.authMode === "cognito_jwt") {
    return view.idToken ? { Authorization: "Bearer " + view.idToken, ...extra } : { ...extra };
  }
  return { "X-Actor": actor.value.trim() || "counselor", ...extra };
}

async function requestResponse(path, options = {}) {
  const headers = authHeaders(options.headers);
  const response = await fetch(path, { ...options, headers, mode: "same-origin" });
  if (!response.ok) {
    const payload = await response.json().catch(() => ({}));
    throw new Error(typeof payload.detail === "string" ? payload.detail : "Request failed (" + response.status + ").");
  }
  return response;
}

async function request(path, options = {}) {
  return (await requestResponse(path, options)).json();
}

async function fetchBlob(path) {
  return (await requestResponse(path)).blob();
}

async function sha256Hex(buffer) {
  const digest = await crypto.subtle.digest("SHA-256", buffer);
  return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

async function uploadPacket(file, fields = {}, attachCaseId = null) {
  if (view.presignedUploads) {
    const buf = await file.arrayBuffer();
    const digest = await sha256Hex(buf);
    const contentType = file.type || (file.name.toLowerCase().endsWith(".png") ? "image/png" : "application/pdf");
    const signed = await post(routes.presign, { sha256: digest, content_type: contentType, filename: file.name });
    const put = await fetch(signed.url, { method: "PUT", headers: signed.headers, body: buf });
    if (!put.ok) throw new Error("Direct S3 upload failed (" + put.status + ").");
    if (attachCaseId) return post(routes.attachS3(attachCaseId), { blob_key: signed.key, filename: file.name });
    return post(routes.casesFromS3, { blob_key: signed.key, filename: file.name, ...fields });
  }
  const fd = new FormData();
  fd.append("file", file);
  for (const [k, v] of Object.entries(fields)) {
    if (v) fd.append(k, v);
  }
  return post(attachCaseId ? routes.attach(attachCaseId) : routes.cases, fd);
}

// Polls a queued job without holding view.busy, so the counselor can keep working; refreshes the case if it is open.
// ponytail: fixed 3 s poll for up to 10 min; push notifications if processing ever gets longer.
async function watchProcessing(caseId, done = "Packet processed.") {
  for (let i = 0; i < 200; i++) {
    await new Promise((resolve) => setTimeout(resolve, 3000));
    let s;
    try {
      s = await request(routes.detail(caseId));
    } catch {
      continue;
    }
    if (s.status === "processing") continue;
    if (view.summary?.case_id !== caseId || $("review").hidden) return;
    if (view.busy || view.editor) continue;
    view.summary = s;
    renderCase();
    $("status").textContent = s.status === "failed" ? "Processing failed. Review the issues or retry." : done;
    return;
  }
}

// Starts processing; queued (cloud) jobs finish in the background, local jobs return finished.
async function startProcessing(caseId, done) {
  const proc = await post(routes.process(caseId));
  if (proc.status === "processing") {
    watchProcessing(caseId, done);
    return "Processing in the background. This case updates when it finishes.";
  }
  return done;
}

function post(path, data) {
  const options = { method: "POST" };
  if (data instanceof FormData) options.body = data;
  else if (data !== undefined) {
    options.headers = { "Content-Type": "application/json" };
    options.body = JSON.stringify(data);
  }
  return request(path, options);
}

async function run(control, task, error = $("error")) {
  // A click during a short refresh waits for it instead of being dropped.
  for (let i = 0; view.busy && i < 100; i++) await new Promise((resolve) => setTimeout(resolve, 100));
  if (view.busy) {
    error.textContent = "Wait for the current action to finish.";
    return;
  }
  view.busy = true;
  if (control) control.disabled = true;
  error.textContent = "";
  $("status").textContent = "";
  try {
    await task();
  } catch (failure) {
    error.textContent = failure.message;
  } finally {
    if (control) control.disabled = false;
    view.busy = false;
  }
}

async function loadCohorts() {
  view.cohorts = await request(routes.cohorts);
  const select = $("cohort-select");
  const current = view.activeCohort;
  select.replaceChildren(element("option", "All standalone cases"));
  select.firstChild.value = "";
  for (const c of view.cohorts) {
    const opt = element("option", c.school_name + " · " + c.academic_year + " (" + c.student_count + " students)");
    opt.value = c.id;
    select.append(opt);
  }
  select.value = view.cohorts.some((c) => c.id === current) ? current : "";
  view.activeCohort = select.value;
}

function renderImportPreview() {
  const box = $("import-preview");
  const preview = view.preview;
  if (!preview) {
    box.hidden = true;
    box.replaceChildren();
    return;
  }
  box.hidden = false;
  box.replaceChildren();
  const card = element("div", null, "edit-form");
  card.append(
    element("h3", "Import preview: " + preview.filename + " (" + title(preview.kind) + ")"),
    element("p", count(preview.row_count, "row") + " · " + count(preview.student_count, "student")
      + " · " + preview.new_students.length + " new · " + preview.updated_students.length + " updated · "
      + preview.ambiguous_matches.length + " ambiguous", "metadata"),
  );
  if (preview.unmapped_headers.length) {
    card.append(element("p", "Unmapped columns preserved: " + preview.unmapped_headers.join(", "), "metadata"));
  }
  if (preview.duplicate_rows.length) {
    card.append(element("p", count(preview.duplicate_rows.length, "duplicate row") + " detected inside file.", "metadata"));
  }
  for (const warn of preview.warnings) card.append(element("p", warn, "error"));

  const selectors = [];
  if (preview.ambiguous_matches.length) {
    card.append(element("h4", "Ambiguous / name-only matches (review & confirm individually or in batch)"));
    const batchBar = element("div", null, "actions");
    const selectTopBtn = button("Select top candidate for all", () => {
      for (const entry of selectors) {
        if (entry.topCaseId) {
          entry.select.value = entry.topCaseId;
          entry.check.checked = true;
        }
      }
    });
    const clearAllBtn = button("Clear all selections", () => {
      for (const entry of selectors) {
        entry.select.value = "";
        entry.check.checked = false;
      }
    });
    batchBar.append(selectTopBtn, clearAllBtn);
    card.append(batchBar);

    const table = element("table", null, "case-list");
    const head = table.createTHead().insertRow();
    for (const h of ["Confirm", "Incoming record", "Incoming IDs / DOB", "Why flagged", "Candidate match"]) {
      const th = element("th", h);
      th.scope = "col";
      head.append(th);
    }
    const tbody = table.createTBody();
    for (const item of preview.ambiguous_matches) {
      const row = tbody.insertRow();
      const check = element("input");
      check.type = "checkbox";
      check.setAttribute("aria-label", "Confirm link for " + (item.name || item.secondary_key));
      row.insertCell().append(check);
      row.insertCell().textContent = item.name || item.secondary_key;
      const ids = Object.entries(item.identifiers || {}).map(([k, v]) => k + ": " + v).join(" · ");
      row.insertCell().textContent = ids || "—";
      row.insertCell().textContent = item.reasons.join(", ");
      const select = element("select");
      select.setAttribute("aria-label", "Match for " + (item.name || item.secondary_key));
      const sep = element("option", "Keep as separate student (do not auto-merge)");
      sep.value = "";
      select.append(sep);
      let topCaseId = "";
      for (const cand of item.candidates) {
        if (!cand.case_id) continue;
        if (!topCaseId) topCaseId = cand.case_id;
        const cids = Object.entries(cand.identifiers || {}).map(([k, v]) => k + ":" + v).join(" ");
        const opt = element("option", cand.student_name + (cids ? " [" + cids + "]" : "") + " (score " + cand.score + ")");
        opt.value = cand.case_id;
        select.append(opt);
      }
      select.addEventListener("change", () => { check.checked = Boolean(select.value); });
      selectors.push({ secondary_key: item.secondary_key, select, check, topCaseId });
      row.insertCell().append(select);
    }
    card.append(table);
  }
  const actions = element("div", null, "actions");
  const confirmBtn = button("Confirm import", () => run(confirmBtn, async () => {
    const link_decisions = selectors
      .filter(({ select, check }) => check.checked && select.value)
      .map(({ secondary_key, select }) => ({
        secondary_key, case_id: select.value, reason: "Counselor confirmed during roster import preview",
      }));
    const rec = await post(routes.importConfirm(preview.cohort_id, preview.preview_id), {
      link_decisions, create_unmatched: true, expected_sha256: preview.source_sha256 || preview.sha256,
    });
    view.preview = null;
    renderImportPreview();
    await loadQueue(false);
    $("status").textContent = "Roster imported: " + rec.students_created + " created, " + rec.students_updated + " updated.";
  }), "primary");
  actions.append(confirmBtn, button("Cancel", () => { view.preview = null; renderImportPreview(); }));
  card.append(actions);
  box.append(card);
}

async function renderCohortStudents(cohort, seq = null) {
  const ws = $("cohort-workspace");
  ws.hidden = false;
  $("cohort-meta").textContent = [
    cohort.school_name + " (" + cohort.school_id + ")",
    cohort.academic_year,
    cohort.partner_institution_id && "Partner: " + cohort.partner_institution_id,
    cohort.student_count + " enrolled",
    cohort.participating_count + " dual-credit",
    cohort.packet_count + " with packets",
    cohort.open_blocking_count + " blocked",
  ].filter(Boolean).join(" · ");

  const filterBar = $("cohort-filters");
  filterBar.replaceChildren();
  for (const [id, label] of [
    ["all", "All students"], ["participating", "Dual credit"], ["packet", "Has packet"], ["issues", "Needs review"],
  ]) {
    const btn = button(label, () => {
      view.cohortFilter = id;
      run(null, () => loadQueue(false));
    }, view.cohortFilter === id ? "filter-button active" : "filter-button");
    btn.setAttribute("aria-pressed", String(view.cohortFilter === id));
    filterBar.append(btn);
  }

  const params = new URLSearchParams();
  if (view.studentSearch.trim()) params.set("q", view.studentSearch.trim());
  if (view.cohortFilter === "participating") params.set("participating", "true");
  if (view.cohortFilter === "packet") params.set("has_packet", "true");
  if (view.cohortFilter === "issues") params.set("has_issues", "true");
  const qs = params.toString();
  const students = await request(routes.cohortStudents(cohort.id) + (qs ? "?" + qs : ""));
  if (seq !== null && seq !== searchSeq) return;
  const unmatchedBox = $("unmatched-panel");
  const unmatched = await request(routes.unmatched + "?cohort_id=" + encodeURIComponent(cohort.id));
  const unmatchedKey = unmatched.map((p) => p.case_id).join(",");
  // A background refresh must not collapse the panel or drop a candidate list the counselor is using.
  if (unmatched.length && unmatchedBox.dataset.key === unmatchedKey && unmatchedBox.childElementCount) {
    // unchanged: keep the open panel as it is
  } else if (unmatched.length) {
    unmatchedBox.dataset.key = unmatchedKey;
    unmatchedBox.hidden = false;
    unmatchedBox.replaceChildren();
    const det = element("details", null, "resolve");
    det.append(element("summary", "Unmatched packets (" + unmatched.length + ") — assign to an existing student"));
    for (const pkt of unmatched) {
      const card = element("div", null, "edit-form");
      card.append(element("strong", (pkt.filename || pkt.case_id) + " · " + (pkt.student_name || "Unknown student")));
      const picker = element("div");
      const candBtn = button("Find matching students", () => run(candBtn, async () => {
        const cands = await request(routes.candidates(pkt.case_id) + "?cohort_id=" + encodeURIComponent(cohort.id));
        const pick = element("select");
        for (const c of cands) {
          const opt = element("option", c.student_name + " (" + c.roster_id + (c.score ? ", score " + c.score : "") + ")");
          opt.value = c.case_id;
          pick.append(opt);
        }
        const reason = element("input");
        reason.type = "text"; reason.placeholder = "Assignment reason"; reason.value = "Verified packet belongs to roster student";
        const assignBtn = button("Assign packet", () => run(assignBtn, async () => {
          if (!pick.value) return;
          await post(routes.assign(pkt.case_id), { target_case_id: pick.value, reason: reason.value.trim() || "Verified match" });
          await loadQueue(false);
          $("status").textContent = "Unmatched packet assigned to student.";
        }), "primary");
        pick.setAttribute("aria-label", "Matching student");
        reason.setAttribute("aria-label", "Assignment reason");
        if (!cands.length) picker.replaceChildren(element("p", "No packetless roster students available in this cohort.", "metadata"));
        else picker.replaceChildren(pick, reason, assignBtn);
      }));
      card.append(candBtn, picker);
      det.append(card);
    }
    unmatchedBox.append(det);
  } else {
    unmatchedBox.hidden = true;
    unmatchedBox.replaceChildren();
    delete unmatchedBox.dataset.key;
  }
  const listing = $("case-list");
  listing.replaceChildren();
  if (!students.length) {
    listing.append(element("p", "No students match this filter. Import a SIS or ACT roster above to populate the cohort.", "empty"));
    return;
  }
  const table = element("table", null, "case-list");
  const header = table.createTHead().insertRow();
  for (const label of ["Student", "IDs", "Grade", "GPA (W / UW)", "ACT", "Dual credit", "Packet / Status", "Open issues"]) {
    const cell = element("th", label);
    cell.scope = "col";
    header.append(cell);
  }
  const tbody = table.createTBody();
  for (const s of students) {
    const row = tbody.insertRow();
    const open = button(s.student_name || s.case_id, () => run(open, () => openCase(s.case_id, s.filename || s.student_name)), "text-button");
    row.insertCell().append(open);
    row.insertCell().textContent = [s.student_id, s.local_student_id && "L:" + s.local_student_id, s.act_id && "ACT:" + s.act_id].filter(Boolean).join(" · ") || "—";
    row.insertCell().textContent = s.grade_level ?? "—";
    row.insertCell().textContent = (s.weighted_gpa ? "W " + s.weighted_gpa : "—") + " / " + (s.unweighted_gpa ? "UW " + s.unweighted_gpa : "—");
    row.insertCell().textContent = s.act_composite ?? "—";
    row.insertCell().textContent = s.dual_credit_participating ? "Yes" : "Enrolled only";
    row.insertCell().textContent = s.has_packet ? title(s.status) : "Roster only";
    row.insertCell().textContent = s.open_issue_count;
  }
  listing.append(table);
}

async function loadQueue(focus = true) {
  await loadCohorts();
  const selected = view.cohorts.find((c) => c.id === view.activeCohort);
  if (selected) {
    await renderCohortStudents(selected);
  } else {
    $("cohort-workspace").hidden = true;
    const cases = await request(routes.cases);
    const listing = $("case-list");
    listing.replaceChildren();
    if (cases.length === 0) listing.append(element("p", "No cases yet. Create a cohort to import a roster, or upload a synthetic packet to start.", "empty"));
    else {
      const table = element("table", null, "case-list");
      const header = table.createTHead().insertRow();
      for (const label of ["Packet", "Cohort", "Partner", "Status", "Open issues", "Roster ID"]) {
        const cell = element("th", label);
        cell.scope = "col";
        header.append(cell);
      }
      const rows = table.createTBody();
      for (const item of cases) {
        const row = rows.insertRow();
        const open = button(item.filename || item.roster_id || item.id, () => run(open, () => openCase(item.id, item.filename)), "text-button");
        row.insertCell().append(open);
        row.insertCell().textContent = item.cohort_id ?? "—";
        row.insertCell().textContent = item.institution_id ?? "—";
        row.insertCell().textContent = title(item.status);
        row.insertCell().textContent = item.open_issue_count;
        row.insertCell().textContent = item.roster_id ?? "Unmatched";
      }
      listing.append(table);
    }
  }
  $("review").hidden = true;
  $("queue").hidden = false;
  if (view.mode) renderMode(view.mode);
  if (focus) $("queue-heading").focus();
}

async function openCase(id, filename) {
  view.summary = await request(routes.detail(id));
  view.filename = filename;
  view.page = null;
  view.selected = null;
  view.filter = "all";
  $("zoom").value = "fit";
  $("page-stage").dataset.zoom = "fit";
  $("review-content").replaceChildren();
  $("queue").hidden = true;
  $("review").hidden = false;
  renderCase();
  $("case-heading").focus();
  if (view.summary.status === "processing") watchProcessing(id);
}

$("back").addEventListener("click", () => run($("back"), loadQueue));
$("cohort-select").addEventListener("change", (event) => {
  view.activeCohort = event.target.value;
  view.preview = null;
  renderImportPreview();
  run(null, () => loadQueue(false));
});
let searchSeq = 0;
$("student-search").addEventListener("input", async (event) => {
  view.studentSearch = event.target.value;
  const selected = view.cohorts.find((c) => c.id === view.activeCohort);
  if (!selected) return;
  const seq = ++searchSeq;
  try {
    await renderCohortStudents(selected, seq);
  } catch (failure) {
    if (seq === searchSeq) $("error").textContent = failure.message;
  }
});
$("create-cohort-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const data = Object.fromEntries(new FormData(form).entries());
  run(form.querySelector("button"), async () => {
    const created = await post(routes.cohorts, data);
    form.reset();
    $("new-cohort-details").open = false;
    view.activeCohort = created.id;
    await loadQueue(false);
    $("status").textContent = "Cohort ready: " + created.school_name + " (" + created.academic_year + ").";
  });
});
$("roster-import-form").addEventListener("submit", (event) => {
  event.preventDefault();
  if (!view.activeCohort) return;
  const form = event.currentTarget;
  const file = $("roster-file").files[0];
  if (!file) return;
  run(form.querySelector("button"), async () => {
    view.preview = await post(routes.importPreview(view.activeCohort), new FormData(form));
    form.reset();
    renderImportPreview();
    $("status").textContent = "Preview ready. Review any ambiguous matches before confirming.";
  });
});
$("upload").addEventListener("submit", (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const file = $("packet-file").files[0];
  if (!file) return;
  run(form.querySelector("button"), async () => {
    const cohortId = $("upload-cohort").value.trim() || view.activeCohort || undefined;
    const instId = $("upload-institution").value.trim() || undefined;
    const { id } = await uploadPacket(file, { cohort_id: cohortId, institution_id: instId, school_id: view.schoolId || undefined });
    form.reset();
    let message;
    try {
      message = await startProcessing(id, "Packet processed.");
    } catch (failure) {
      await openCase(id, file.name);
      throw new Error("Packet uploaded. Processing failed. " + failure.message);
    }
    await openCase(id, file.name);
    $("status").textContent = message;
  });
});

async function updateCase(path, data, message, focus) {
  await post(path, data);
  const id = view.summary.case_id;
  try {
    view.summary = await request(routes.detail(id));
  } catch (failure) {
    $("error").textContent = "Change saved. Return to All cases and reopen this case to refresh it.";
    return false;
  }
  renderCase();
  $("status").textContent = message;
  (focus?.() || $("case-heading")).focus();
  return true;
}

function actionForm(fields, submitText, submit, { onCancel, className } = {}) {
  const form = element("form", null, className || "edit-form");
  form.noValidate = true;
  const controls = element("div", null, "form-fields");
  const error = element("p", "", "feedback error");
  error.id = "form-error-" + ++formNumber;
  error.setAttribute("role", "alert");
  const inputs = fields.map(({ name, label, value = "", required = true }) => {
    const wrapper = element("label", label);
    const input = element("input");
    input.type = "text";
    input.name = name;
    input.value = value;
    input.required = required;
    input.setAttribute("aria-describedby", error.id);
    input.addEventListener("input", () => {
      input.removeAttribute("aria-invalid");
      error.textContent = "";
    });
    wrapper.append(input);
    controls.append(wrapper);
    return input;
  });
  const actions = element("div", null, "actions");
  const save = element("button", submitText, "primary");
  save.type = "submit";
  actions.append(save);
  if (onCancel) actions.append(button("Cancel", onCancel));
  form.append(controls, error, actions);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const empty = inputs.find((input) => input.required && !input.value.trim());
    if (empty) {
      error.textContent = empty.labels[0].firstChild.textContent + " is required.";
      empty.setAttribute("aria-invalid", "true");
      empty.focus();
      return;
    }
    const data = Object.fromEntries(inputs.map((input) =>
      [input.name, input.name === "new_raw" ? input.value : input.value.trim()]));
    await run(save, () => submit(data), error);
    if (form.isConnected && error.textContent) save.focus();
  });
  return form;
}

function renderCase() {
  const summary = view.summary;
  const { case_id: id, status, student, open_issues: issues } = summary;
  renderMode(summary.extraction_mode ?? "unknown");
  const name = [student.first_name?.raw, student.last_name?.raw].filter(Boolean).join(" ");
  $("case-heading").textContent = name || view.filename || id;
  const partner = [summary.cohort_id, summary.institution_id, summary.program_id, summary.rule_version && "v" + summary.rule_version].filter(Boolean).join(" / ");
  $("case-status").textContent = [title(status), count(issues.length, "open issue"), partner, name && view.filename].filter(Boolean).join(" · ");
  const actions = $("case-actions");
  actions.replaceChildren();
  if (status !== "uploaded" && status !== "roster_only" && status !== "processing") {
    if (view.authMode === "cognito_jwt") {
      for (const [label, url, suffix] of [
        ["Summary PDF", routes.summary(id), "-summary.pdf"],
        ["Packet PDF", routes.packet(id), "-packet.pdf"],
      ]) {
        const dl = button(label, () => run(dl, async () => {
          const blob = await fetchBlob(url);
          const obj = URL.createObjectURL(blob);
          const a = element("a");
          a.href = obj; a.download = id + suffix; a.click();
          setTimeout(() => URL.revokeObjectURL(obj), 1000);
        }));
        actions.append(dl);
      }
    } else {
      actions.append(
        link("Summary PDF", routes.summary(id)),
        link("Packet PDF", routes.packet(id)),
      );
    }
  }
  actions.append(button("Audit trail", openAudit));
  view.pages = [...new Set(summary.documents.flatMap((source) => source.pages))].sort((a, b) => a - b);
  const pageSelect = $("page-select");
  pageSelect.replaceChildren(...view.pages.map((page) => {
    const option = element("option", "Page " + page);
    option.value = page;
    return option;
  }));
  if (!view.pages.includes(view.page)) {
    view.page = view.pages[0] ?? null;
    view.selected = null;
  }
  renderPage();

  const content = $("review-content");
  const issuesOpen = $("issues")?.open;
  const selectedTerm = $("course-term")?.value;
  const coursePanel = element("section", null, "course-eligibility");
  const courseHeading = element("h2", "Dual-credit courses");
  courseHeading.id = "courses-heading";
  courseHeading.tabIndex = -1;
  coursePanel.setAttribute("aria-labelledby", courseHeading.id);
  const courseContent = element("div");
  coursePanel.append(courseHeading, courseContent);
  loadCourses(courseContent, id, selectedTerm);
  view.fields.clear();
  view.editor = null;
  if (status === "roster_only" || status === "uploaded" || status === "processing" || status === "failed") {
    const attach = element("form", null, "edit-form");
    const fileInput = element("input");
    fileInput.type = "file"; fileInput.name = "file"; fileInput.required = true;
    fileInput.accept = ".pdf,.png,.jpg,.jpeg,application/pdf,image/png,image/jpeg";
    const fileLabel = element("label", status === "roster_only" ? "Attach student packet (PDF, PNG, JPEG)" : "Replace uploaded packet");
    fileLabel.append(fileInput);
    const submitAttach = element("button", "Attach and process", "primary");
    submitAttach.type = "submit";
    attach.append(fileLabel, submitAttach);
    attach.addEventListener("submit", (event) => {
      event.preventDefault();
      if (!fileInput.files[0]) return;
      run(submitAttach, async () => {
        await uploadPacket(fileInput.files[0], {}, id);
        const message = await startProcessing(id, "Packet attached and processed.");
        view.summary = await request(routes.detail(id));
        renderCase();
        $("status").textContent = message;
      });
    });
    const parts = [renderValues(summary.values, issues, false), attach];
    if (status === "processing") {
      const refresh = button("Check processing status", () => run(refresh, async () => {
        view.summary = await request(routes.detail(id));
        renderCase();
      }), "primary");
      parts.unshift(element("p", "Packet is processing asynchronously in the background…", "empty"), refresh);
    } else if (status === "uploaded" || status === "failed") {
      const label = status === "failed" ? "Retry processing" : "Process packet";
      const process = button(label, () => run(process, async () => {
        const message = await startProcessing(id, "Packet processed.");
        view.summary = await request(routes.detail(id));
        renderCase();
        $("status").textContent = message;
      }), "primary");
      parts.unshift(element("p", status === "failed" ? "Previous processing attempt failed. Review issues or retry." : "Process this packet to review its values and source pages.", "empty"), process);
    } else {
      parts.unshift(element("p", "Enrolled via school roster. No packet attached yet — attach a scanned packet below when this student participates in dual credit.", "empty"));
    }
    content.replaceChildren(...parts, coursePanel, renderParticipations(summary));
    return;
  }
  const editable = status !== "approved";
  const values = renderValues(summary.values, issues, editable);
  const nav = element("nav", null, "jump-links");
  nav.setAttribute("aria-label", "Review sections");
  const issuesLink = link("Issues", "#issues-heading");
  issuesLink.addEventListener("click", () => { $("issues").open = true; });
  nav.append(issuesLink, link("Extracted values", "#values-heading"),
    link("Rule results", "#rules-heading"), link("Dual-credit courses", "#courses-heading"),
    link("Course lifecycle", "#lifecycle-heading"),
    link(editable ? "Approval" : "Reopen", "#approval-heading"));
  content.replaceChildren(nav, renderMatch(summary, editable), renderIssues(summary, editable, issuesOpen), values,
    renderRules(summary.rules, summary.rules_source_name), coursePanel, renderParticipations(summary), renderApproval(summary));
  markSelected();
}

function renderPage() {
  const page = view.page;
  const stage = $("page-stage");
  const image = $("page-image");
  const position = view.pages.indexOf(page);
  const source = view.summary.documents.find((doc) => doc.pages.includes(page));
  const selection = view.selected;
  $("page-controls").hidden = stage.hidden = page === null;
  $("prev-page").disabled = position <= 0;
  $("next-page").disabled = position >= view.pages.length - 1;
  $("page-select").value = page ?? "";
  $("return-value").hidden = !selection?.path;
  stage.classList.toggle("has-evidence", Boolean(selection));
  if (page === null) {
    image.removeAttribute("src");
    $("source-status").textContent = "Source pages appear after processing.";
    return;
  }
  const label = "Page " + page + (source ? " · " + title(source.label) : "");
  $("source-status").textContent = selection ? label + " · Evidence for " + selection.label : label;
  image.alt = "Source document, page " + page;
  const url = routes.page(view.summary.case_id, page);
  if (image.dataset.sourceUrl !== url) {
    image.dataset.sourceUrl = url;
    image.hidden = true;
    $("page-message").textContent = "Loading source page…";
    stage.scrollTo(0, 0);
    if (view.authMode === "cognito_jwt") {
      fetchBlob(url).then((blob) => {
        if (view.pageBlobUrl) URL.revokeObjectURL(view.pageBlobUrl);
        view.pageBlobUrl = URL.createObjectURL(blob);
        image.src = view.pageBlobUrl;
      }).catch(() => {
        image.hidden = true;
        $("page-message").textContent = "Could not load source page " + view.page + ".";
      });
    } else {
      image.src = url;
    }
  }
}

function changePage(page) {
  view.page = page;
  view.selected = null;
  renderPage();
  markSelected();
}

$("prev-page").addEventListener("click", () => changePage(view.pages[view.pages.indexOf(view.page) - 1]));
$("next-page").addEventListener("click", () => changePage(view.pages[view.pages.indexOf(view.page) + 1]));
$("page-select").addEventListener("change", (event) => changePage(Number(event.target.value)));
$("zoom").addEventListener("change", (event) => { $("page-stage").dataset.zoom = event.target.value; });
$("page-image").addEventListener("load", (event) => {
  $("page-message").textContent = "";
  event.target.hidden = false;
});
$("page-image").addEventListener("error", (event) => {
  event.target.hidden = true;
  $("page-message").textContent = "Could not load source page " + view.page + ".";
});
$("return-value").addEventListener("click", () => view.fields.get(view.selected?.path)?.heading.focus());

function markSelected() {
  for (const [path, field] of view.fields) field.row.classList.toggle("selected", view.selected?.path === path);
  $("return-value").hidden = !view.fields.has(view.selected?.path);
}

function selectEvidence(evidence, label, path, jump = false) {
  if (!view.pages.includes(evidence?.page)) return;
  view.page = evidence.page;
  view.selected = { label, path, evidence };
  renderPage();
  markSelected();
  if (jump && matchMedia("(max-width: 720px)").matches) $("source-heading").focus();
}

function sourceReference(evidence, label, path) {
  if (!evidence) return element("span", "Source unavailable", "metadata");
  const source = view.summary.documents.find((doc) =>
    (doc.id === evidence.document_id || doc.previous_ids?.includes(evidence.document_id)) &&
    (evidence.page == null || doc.pages.includes(evidence.page)));
  const parts = [source ? title(source.label) : evidence.document_id];
  if (evidence.method) parts.push("Method " + evidence.method);
  const reference = element("span", null, "source-reference");
  if (source && view.pages.includes(evidence.page)) {
    const jump = link("Page " + evidence.page, "#source-heading");
    jump.setAttribute("aria-label", "Page " + evidence.page + " for " + label);
    jump.addEventListener("click", (event) => {
      event.preventDefault();
      selectEvidence(evidence, label, path, true);
    });
    reference.append(jump);
  }
  if (parts.length) reference.append(element("span", parts.join(" · "), "metadata"));
  if (evidence.snippet) {
    const snippet = element("q", evidence.snippet, "metadata");
    reference.append(snippet);
  }
  return reference;
}

function needsAttention(value) {
  return value.needs_review || ["missing", "unreadable", "redacted", "conflicting"].includes(value.state);
}

function renderValues(values, issues, editable) {
  const section = element("section", null, "value-section");
  const header = element("div", null, "section-header");
  const heading = element("h2", "Extracted values");
  heading.id = "values-heading";
  header.append(heading);
  const groups = new Map(["Student", "Application", "Certification", "Transcript", "Tests", "Other values"]
    .map((group) => [group, new Map()]));
  const displayed = new Map(Object.entries(values));
  for (const issue of issues) {
    if (["missing", "unreadable", "redacted"].includes(issue.kind) && issue.path && !displayed.has(issue.path)) {
      displayed.set(issue.path, { path: issue.path, state: issue.kind, evidence: issue.evidence, candidates: [] });
    }
  }
  const attentionCount = [...displayed.values()].filter(needsAttention).length;
  if (displayed.size) {
    const controls = element("div", null, "filter-bar");
    for (const [id, label] of [["all", "All (" + displayed.size + ")"], ["attention", "Needs attention (" + attentionCount + ")"]]) {
      const toggle = button(label, () => {
        if (view.filter === id) return;
        view.filter = id;
        renderCase();
      }, view.filter === id ? "filter-button active" : "filter-button");
      toggle.setAttribute("aria-pressed", String(view.filter === id));
      controls.append(toggle);
    }
    header.append(controls);
  }
  section.append(header);
  let shownCount = 0;
  for (const [path, value] of displayed) {
    if (view.filter === "attention" && !needsAttention(value)) continue;
    shownCount++;
    const scalar = /^fields\.([^.]+)\.(.+)$/.exec(path);
    const term = /^terms\[([^\]]+)\]\.(?:courses\[([^\]]+)\]\.)?(.+)$/.exec(path);
    const test = /^tests\[([^\]]+)\]\.(?:scores\.)?(.+)$/.exec(path);
    const group = term ? "Transcript" : test ? "Tests" : title(scalar?.[1] ?? "");
    const blocks = groups.get(group) || groups.get("Other values");
    const key = term?.[1] ?? test?.[1] ?? "";
    if (!blocks.has(key)) blocks.set(key, new Map());
    const rows = blocks.get(key);
    const row = term?.[2] ?? "";
    if (!rows.has(row)) rows.set(row, []);
    rows.get(row).push([title(term?.[3] ?? test?.[2] ?? scalar?.[2] ?? path), value]);
  }
  for (const [group, blocks] of groups) {
    if (!blocks.size) continue;
    const band = element("section", null, "value-group");
    band.append(element("h3", group));
    for (const [key, rows] of blocks) {
      if (group === "Transcript" && key) {
        const year = key.replace(/^(\d{4})(\d{4}|\d{2})(?=$|[@#])/, "$1–$2").replace("@", " · ");
        const name = rows.get("")?.find(([, value]) => value.path.endsWith(".label"))?.[1].raw;
        band.append(element("h4", "Term " + year + (name && !key.includes("@") ? " · " + name : ""), "term-heading"));
      }
      if (group === "Tests") {
        const [test, date] = key.split("@");
        const when = date === "nodate" ? "" : date?.replace(/^((?:19|20)\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])$/, "$1-$2-$3");
        band.append(element("h4", test.toUpperCase() + (when ? " · " + when : ""), "term-heading"));
      }
      let courseNumber = 0;
      for (const [course, fields] of rows) {
        const block = element("div", null, course ? "course" : "field-list");
        if (course) {
          courseNumber++;
          const name = fields.find(([, value]) => value.path.endsWith(".name"))?.[1].raw;
          block.append(element("h5", name || "Course " + courseNumber));
        }
        for (const [label, value] of fields) block.append(renderField(value, label, editable));
        band.append(block);
      }
    }
    section.append(band);
  }
  if (!displayed.size) section.append(element("p", "No values were extracted.", "empty"));
  else if (!shownCount) section.append(element("p", "No fields need attention.", "empty"));
  return section;
}

function renderField(value, label, editable) {
  const { path, raw, state, evidence, candidates, corrected, original_raw: original } = value;
  const row = element("article", null, "field");
  const header = element("div", null, "field-header");
  const first = [...evidence, ...candidates.map((candidate) => candidate.evidence)]
    .find((item) => view.pages.includes(item?.page));
  const main = first ? button(label, () => selectEvidence(first, label, path, true), "text-button") : element("strong", label);
  main.id = "field-" + (view.fields.size + 1);
  if (!first) main.tabIndex = -1;
  header.append(main, badge(stateBadges[state]));
  if (evidence.some((item) => item.method === "roster")) header.append(badge(["R", "Roster", "neutral"]));
  if (value.needs_review && state === "present") header.append(badge(ruleBadges.needs_review));
  row.append(header, element("p", raw ?? "No value", raw == null ? "metadata" : "field-value"));
  if (corrected) row.append(element("p", "Corrected · Original value: " + (original ?? "No value"), "metadata corrected"));
  const sources = element("div", null, "sources");
  for (const item of evidence) sources.append(sourceReference(item, label, path));
  if (sources.childElementCount) row.append(sources);
  if (state === "conflicting" && candidates.length) {
    const list = element("ul", null, "candidates");
    for (const candidate of candidates) {
      const item = element("li");
      item.append(element("strong", candidate.raw ?? "No value"), badge(stateBadges[candidate.state]),
        sourceReference(candidate.evidence, label, path));
      list.append(item);
    }
    row.append(element("p", "Conflicting readings", "metadata"), list);
  }
  let edit = null;
  if (editable) {
    edit = button("Correct", () => {
      const selectedSource = (view.selected?.path === path && view.selected.evidence) || first;
      selectEvidence(selectedSource, label, path);
      openEditor(row, edit, { path, raw, evidence: selectedSource });
    }, "text-button edit-button");
    edit.setAttribute("aria-label", "Correct " + label);
    header.append(edit);
  }
  view.fields.set(path, { row, heading: main, edit, label, evidence: first });
  return row;
}

function openEditor(row, trigger, value) {
  if (view.busy) return;
  view.editor?.close(false);
  const editor = actionForm([
    { name: "new_raw", label: "Corrected value", value: value.raw ?? "" },
    { name: "reason", label: "Reason" },
  ], "Save correction", (data) => updateCase(routes.correct(view.summary.case_id), {
    path: value.path, ...data, evidence: value.evidence,
  }, "Correction saved.", () => view.fields.get(value.path)?.edit), { onCancel: () => close(true) });
  function close(focus) {
    if (view.busy && focus) return;
    editor.remove();
    trigger.hidden = false;
    view.editor = null;
    if (focus) trigger.focus();
  }
  editor.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      event.preventDefault();
      close(true);
    }
  });
  view.editor = { close };
  trigger.hidden = true;
  row.append(editor);
  editor.elements.new_raw.focus();
}

function renderMatch({ case_id: id, roster_id: roster, open_issues: issues }, editable) {
  const ambiguous = issues.some((issue) => issue.kind === "ambiguous_match");
  const section = element("section", null, "roster" + (ambiguous ? " ambiguous" : ""));
  const heading = element("h2", "Roster match");
  heading.tabIndex = -1;
  heading.id = "roster-heading";
  section.append(heading, element("p", ambiguous ? "Ambiguous roster match."
    : roster ? "Matched to " + roster : "No roster match."));
  if (ambiguous && editable) {
    const confirm = element("details", null, "resolve");
    confirm.append(element("summary", "Confirm roster ID"), actionForm([
      { name: "roster_id", label: "Roster ID", value: roster ?? "" },
      { name: "reason", label: "Reason" },
    ], "Save roster match", (data) => updateCase(routes.match(id), data, "Roster ID confirmed.", () => $("roster-heading"))));
    section.append(confirm);
  }
  return section;
}

function renderIssues({ case_id: id, open_issues: issues }, editable, wasOpen) {
  const details = element("details", null, "issues");
  details.id = "issues";
  const blocking = issues.filter((issue) => issue.severity === "blocking").length;
  const summary = element("summary", "Issues · " + issues.length + " open" + (blocking ? " · " + blocking + " blocking" : ""));
  summary.id = "issues-heading";
  details.append(summary);
  details.open = wasOpen ?? (blocking > 0);
  if (!issues.length) details.append(element("p", "No open issues.", "empty"));
  for (const issue of issues) {
    const item = element("article", null, "issue");
    const field = view.fields.get(issue.path);
    item.append(badge(severityBadges[issue.severity]), element("p", issue.message));
    const actions = element("div", null, "actions");
    if (field) {
      const jump = link("Go to " + field.label, "#" + field.heading.id);
      jump.addEventListener("click", (event) => {
        event.preventDefault();
        selectEvidence(issue.evidence.find((source) => view.pages.includes(source.page)) ?? field.evidence,
          field.label, issue.path);
        field.heading.focus();
      });
      actions.append(jump);
    }
    for (const evidence of issue.evidence) actions.append(sourceReference(evidence, field?.label ?? "issue", issue.path));
    item.append(actions);
    if (editable && !issue.requires_recovery) {
      const resolve = element("details", null, "resolve");
      resolve.append(element("summary", "Resolve issue"), actionForm([{ name: "note", label: "Resolution note" }],
        "Save resolution", (data) => updateCase(routes.resolve(id, issue.index), data, "Issue resolved.", () => $("issues-heading"))));
      item.append(resolve);
    }
    details.append(item);
  }
  return details;
}

function renderRules(rules, sourceName) {
  const section = element("section", null, "rules");
  const heading = element("h2", "Rule results");
  heading.id = "rules-heading";
  section.append(heading);
  if (sourceName) section.append(element("p", sourceName, "metadata"));
  if (!rules.length) section.append(element("p", "No rule results.", "empty"));
  for (const rule of rules) {
    const item = element("article", null, "rule");
    const header = element("div", null, "field-header");
    header.append(element("h3", rule.title), badge(ruleBadges[rule.outcome]));
    item.append(header, element("p", rule.reason));
    if (rule.source) item.append(element("p", rule.source, "metadata"));
    section.append(item);
  }
  return section;
}

async function loadCourses(content, id, term, picker) {
  content.setAttribute("aria-busy", "true");
  if (picker) picker.disabled = true;
  else content.append(element("p", "Loading course eligibility…", "metadata"));
  const query = term ? "?" + new URLSearchParams({ term }) : "";
  try {
    const result = await request(routes.courses(id) + query);
    if (!content.isConnected) return;
    if (result.configured) renderCourses(content, id, result);
    else content.replaceChildren(element("p", result.reason || "Course eligibility is unconfigured.", "metadata"));
  } catch {
    content.replaceChildren(element("p", "Course eligibility is unavailable.", "metadata"));
  } finally {
    content.removeAttribute("aria-busy");
    if (picker && content.isConnected && !$("review").hidden) {
      (content.querySelector("select") || $("courses-heading")).focus();
    }
  }
}

function appendProvisional(container, assumption) {
  const note = element("p", null, "metadata");
  note.append(badge(["!", "Provisional", "attention"]));
  if (assumption) note.append(" " + assumption);
  container.append(note);
}

function appendCourseRequirements(container, requirements) {
  for (const requirement of requirements) {
    const item = element("div", null, "rule");
    const header = element("div", null, "field-header");
    header.append(element("strong", requirement.title), badge(ruleBadges[requirement.outcome]));
    item.append(header, element("p", title(requirement.category), "metadata"));
    const evidence = requirement.evidence || [];
    if (evidence.length) {
      const list = element("dl", null, "course-evidence");
      for (const entry of evidence) list.append(element("dt", entry.label), element("dd", entry.value));
      item.append(element("p", "Student record", "metadata"), list);
    }
    item.append(element("p", "Why: " + requirement.reason));
    if (requirement.source) item.append(element("p", "Source: " + requirement.source, "metadata"));
    if (requirement.provisional) appendProvisional(item, requirement.assumption);
    const debug = element("details", null, "course-debug");
    debug.append(element("summary", "Technical details"),
      element("p", "Rule ID: " + requirement.id, "metadata"),
      element("p", "Fields read: " + ((requirement.inputs || []).join(", ") || "none"), "metadata"));
    item.append(debug);
    container.append(item);
  }
}

function renderCourses(content, id, result) {
  const header = element("div", null, "section-header");
  header.append(element("strong", result.term.label));
  if (result.terms.length > 1) {
    const label = element("label", "Term ");
    const select = element("select");
    select.id = "course-term";
    for (const term of result.terms) {
      const option = element("option", term.label);
      option.value = term.id;
      select.append(option);
    }
    select.value = result.term.id;
    select.addEventListener("change", () => loadCourses(content, id, select.value, select));
    label.append(select);
    header.append(label);
  }
  const versions = Object.entries(result.versions).map(([name, version]) => title(name) + " " + version);
  content.replaceChildren(header, element("p", versions.join(" · "), "metadata"), element("p", result.notice, "metadata"),
    element("h3", "Program standing"));
  for (const program of result.programs) {
    const standing = element("article", null, "course-standing");
    const heading = element("div", null, "field-header");
    heading.append(element("h4", program.program_type === "cte" ? "CTE" : "Academic"), badge(eligibilityBadges[program.status]));
    standing.append(heading);
    appendCourseRequirements(standing, program.requirements);
    content.append(standing);
  }

  const scroll = element("div", null, "course-table-scroll");
  scroll.tabIndex = 0;
  scroll.setAttribute("role", "region");
  scroll.setAttribute("aria-label", "Course table");
  const table = element("table", null, "case-list course-table");
  const heading = table.createTHead().insertRow();
  for (const label of ["Course", "Status", "Offered"]) {
    const cell = element("th", label);
    cell.scope = "col";
    heading.append(cell);
  }
  const rows = table.createTBody();
  for (const [index, course] of result.courses.entries()) {
    const row = rows.insertRow();
    const details = rows.insertRow();
    details.id = "course-details-" + index;
    details.hidden = true;
    const open = button(course.code, () => {
      details.hidden = !details.hidden;
      open.setAttribute("aria-expanded", String(!details.hidden));
    }, "text-button");
    open.setAttribute("aria-expanded", "false");
    open.setAttribute("aria-controls", details.id);
    open.setAttribute("aria-label", course.code + " " + course.title);
    const courseCell = element("th", null, "course-name");
    courseCell.scope = "row";
    courseCell.append(open, element("span", course.title));
    if (course.provisional) courseCell.append(badge(["!", "Provisional", "attention"]));
    row.append(courseCell);
    row.insertCell().append(badge(eligibilityBadges[course.status]));
    const offered = row.insertCell();
    if (course.offered) {
      for (const section of course.sections) offered.append(element("div", "CRN " + section.crn + " · " + section.delivery));
    } else offered.textContent = "Not offered this term";
    const body = details.insertCell();
    body.colSpan = 3;
    if (course.provisional) appendProvisional(body, course.assumption);
    body.append(element("h4", "Requirements"));
    appendCourseRequirements(body, course.requirements);
    body.append(element("h4", "Matched course history"));
    if (!course.history.length) body.append(element("p", "No matching course history.", "metadata"));
    for (const match of course.history) {
      const evidence = [match.name, match.term, match.final != null && "Final grade " + match.final, "Matched as " + match.matched_as];
      body.append(element("p", evidence.filter(Boolean).join(" · ")));
    }
    body.append(element("h4", "Crosswalk"));
    if (!course.crosswalk.length) body.append(element("p", "No crosswalk entries.", "metadata"));
    for (const mapping of course.crosswalk) {
      const reference = [mapping.msis_code && "MSIS " + mapping.msis_code, mapping.state_name, title(mapping.basis)];
      body.append(element("p", reference.filter(Boolean).join(" · ")));
      if (mapping.school_names.length) body.append(element("p", "School names: " + mapping.school_names.join(", ")));
      for (const alias of mapping.provisional_aliases) appendProvisional(body, alias.name + " — " + alias.assumption);
    }
  }
  scroll.append(table);
  if (result.courses.length) content.append(scroll);
  else content.append(element("p", "No catalog courses.", "metadata"));
}

function renderParticipations({ case_id: id, cohort_id: cohort, institution_id: institution, program_id: program, participations = [] }) {
  const section = element("section", null, "lifecycle");
  const heading = element("h2", "Course participation lifecycle");
  heading.id = "lifecycle-heading";
  heading.tabIndex = -1;
  section.append(
    heading,
    element("p", "Tracked separately from packet review and approval: applied, eligible, enrolled, in progress, completed, and credit confirmed.", "metadata"),
  );
  const contextDetails = element("details", null, "resolve");
  contextDetails.append(element("summary", "Update cohort or partner context"), actionForm([
    { name: "cohort_id", label: "Cohort", value: cohort ?? "", required: false },
    { name: "institution_id", label: "Partner institution", value: institution ?? "", required: false },
    { name: "program_id", label: "Program", value: program ?? "", required: false },
    { name: "reason", label: "Reason" },
  ], "Save context", (data) => updateCase(routes.context(id), data, "Case context updated.", () => $("lifecycle-heading"))));
  section.append(contextDetails);
  if (!participations.length) section.append(element("p", "No course participation statuses recorded yet.", "empty"));
  else {
    const list = element("ul", null, "candidates");
    for (const item of participations) {
      const li = element("li");
      li.append(element("strong", item.course_id + (item.title ? " — " + item.title : "")),
        badge(["•", title(item.status), item.status === "credit_confirmed" || item.status === "completed" ? "positive" : "neutral"]),
        item.term ? element("span", " · " + item.term, "metadata") : "");
      list.append(li);
    }
    section.append(list);
  }
  const update = element("details", null, "resolve");
  const form = element("form", null, "edit-form");
  form.noValidate = true;
  const fields = element("div", null, "form-fields");
  const error = element("p", "", "feedback error");
  error.setAttribute("role", "alert");
  const courseInput = element("input");
  courseInput.type = "text"; courseInput.name = "course_id"; courseInput.required = true;
  const courseLabel = element("label", "Course ID / name"); courseLabel.append(courseInput);
  const statusSelect = element("select");
  statusSelect.name = "status";
  for (const state of ["applied", "eligible", "enrolled", "in_progress", "completed", "credit_confirmed"]) {
    const opt = element("option", title(state)); opt.value = state; statusSelect.append(opt);
  }
  const statusLabel = element("label", "Lifecycle state"); statusLabel.append(statusSelect);
  const termInput = element("input"); termInput.type = "text"; termInput.name = "term";
  const termLabel = element("label", "Term (optional)"); termLabel.append(termInput);
  const reasonInput = element("input"); reasonInput.type = "text"; reasonInput.name = "reason"; reasonInput.required = true;
  const reasonLabel = element("label", "Reason / evidence"); reasonLabel.append(reasonInput);
  fields.append(courseLabel, statusLabel, termLabel, reasonLabel);
  const actions = element("div", null, "actions");
  const save = element("button", "Record status", "primary"); save.type = "submit";
  actions.append(save);
  form.append(fields, error, actions);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!courseInput.value.trim() || !reasonInput.value.trim()) {
      error.textContent = "Course ID and reason are required.";
      return;
    }
    await run(save, () => updateCase(routes.participations(id), {
      course_id: courseInput.value.trim(),
      status: statusSelect.value,
      term: termInput.value.trim() || null,
      reason: reasonInput.value.trim(),
    }, "Course participation updated.", () => $("lifecycle-heading")), error);
  });
  update.append(element("summary", "Record course lifecycle status"), form);
  section.append(update);
  return section;
}

function approvalSnapshot(summary) {
  return {
    expected_blockers: summary.open_issues.filter((issue) => issue.severity === "blocking"),
    expected_upload_sha256: summary.audit.findLast((event) => event.kind === "upload")?.detail.sha256,
  };
}

function renderApproval(summary) {
  const { case_id: id, status, rule_version_stale: rulesStale } = summary;
  const expected = approvalSnapshot(summary);
  const section = element("section", null, "approval");
  const heading = element("h2", status === "approved" ? "Reopen case" : "Approval");
  heading.id = "approval-heading";
  section.append(heading);
  const blocking = expected.expected_blockers.length;
  if (status === "approved") section.append(
    actionForm([{ name: "reason", label: "Reason" }], "Reopen for review",
      (data) => updateCase(routes.reopen(id), data, "Case reopened.")),
  );
  else if (rulesStale) section.append(
    element("p", "The rules changed since the packet was reviewed."),
    button("Evaluate current rules", () => updateCase(routes.reevaluateRules(id), {}, "Rule evaluation updated.")),
  );
  else if (blocking) {
    const explanation = element("p", "Approval is blocked by " + count(blocking, "open blocking issue") + ".");
    explanation.id = "approval-explanation";
    const approve = element("button", "Approve", "primary");
    approve.type = "button";
    approve.disabled = true;
    approve.setAttribute("aria-describedby", explanation.id);
    const actions = element("div", null, "actions");
    actions.append(approve, button("Override approval", () => openOverride(id, expected)));
    section.append(explanation, actions);
  } else section.append(
    actionForm([{ name: "note", label: "Approval note (optional)", required: false }], "Approve",
      (data) => updateCase(routes.approve(id), { ...data, ...expected }, "Case approved.")),
  );
  return section;
}

function openOverride(id, expected) {
  const dialog = $("override");
  const form = actionForm([{ name: "note", label: "Override note" }], "Confirm override", async (data) => {
    const saved = await updateCase(routes.approve(id), { ...data, ...expected, override: true }, "Case approved with an override.");
    dialog.close();
    (saved ? $("case-heading") : $("back")).focus();
  }, { onCancel: () => dialog.close() });
  form.querySelector("button:last-child").autofocus = true;
  $("override-form").replaceChildren(form);
  dialog.showModal();
}

async function openAudit() {
  const dialog = $("audit");
  const events = $("audit-events");
  const id = view.summary.case_id;
  dialog.showModal();
  events.replaceChildren(element("p", "Loading audit history…", "empty"));
  try {
    const history = await request(routes.audit(id));
    if (!history.length) {
      events.replaceChildren(element("p", "No audit events.", "empty"));
      return;
    }
    const list = element("ol", null, "audit-list");
    for (const event of history.toReversed()) {
      const item = element("li");
      const time = element("time", new Date(event.ts).toLocaleString());
      time.dateTime = event.ts;
      const metadata = element("p", null, "metadata");
      metadata.append(element("span", event.actor + " · "), time);
      item.append(element("h3", title(event.kind)), metadata);
      if (event.path) item.append(element("p", event.path));
      if (event.old != null) item.append(element("p", "Previous: " + event.old));
      if (event.new != null) item.append(element("p", "New: " + event.new));
      if (event.reason) item.append(element("p", event.reason));
      for (const evidence of event.evidence ?? []) {
        const source = evidence.page ? "Source page " + evidence.page : "Source " + evidence.document_id;
        item.append(element("p", [source, evidence.method, evidence.snippet].filter(Boolean).join(" · "), "metadata"));
      }
      if (Object.keys(event.detail).length) {
        const details = element("details");
        details.append(element("summary", "Event details"), element("pre", JSON.stringify(event.detail, null, 2)));
        item.append(details);
      }
      list.append(item);
    }
    events.replaceChildren(list);
  } catch (failure) {
    const error = element("p", failure.message, "error");
    error.setAttribute("role", "alert");
    events.replaceChildren(error);
  }
}

async function bootstrapCognito(cfg) {
  $("actor-wrap").hidden = true;
  $("dev-auth-notice").hidden = true;
  $("auth-bar").hidden = false;
  const memoryStore = new window.oidc.InMemoryWebStorage();
  const redirectUri = cfg.redirect_uri || new URL(".", location.origin).href;
  const mgr = new window.oidc.UserManager({
    authority: cfg.authority,
    client_id: cfg.client_id,
    redirect_uri: redirectUri,
    post_logout_redirect_uri: redirectUri,
    response_type: "code",
    scope: cfg.scope || "openid email profile",
    userStore: new window.oidc.WebStorageStateStore({ store: memoryStore }),
  });
  view.oidcManager = mgr;
  $("auth-signin").addEventListener("click", () => mgr.signinRedirect());
  $("auth-signout").addEventListener("click", () => {
    view.idToken = null;
    const logoutUrl = new URL("logout", cfg.domain);
    logoutUrl.searchParams.set("client_id", cfg.client_id);
    logoutUrl.searchParams.set("logout_uri", redirectUri);
    location.assign(logoutUrl.href);
  });

  let user = null;
  if (location.search.includes("code=") && location.search.includes("state=")) {
    user = await mgr.signinRedirectCallback();
    history.replaceState({}, document.title, location.pathname);
  } else {
    user = await mgr.getUser();
  }
  if (!user || user.expired || !user.id_token) {
    $("auth-signin").hidden = false;
    $("auth-signout").hidden = true;
    $("auth-user").textContent = "Sign in required";
    $("queue").hidden = true;
    $("status").textContent = "Sign in through Cognito Managed Login to view your school's cohorts.";
    return false;
  }
  view.idToken = user.id_token;
  $("auth-signin").hidden = true;
  $("auth-signout").hidden = false;
  return true;
}

run(null, async () => {
  const cfg = await fetch(routes.authConfig, { mode: "same-origin" }).then((r) => r.json());
  view.authMode = cfg.auth_mode || "local_dev";
  view.mode = cfg.extraction_mode;
  if (view.mode) renderMode(view.mode);
  if (view.authMode === "cognito_jwt" && cfg.cognito) {
    const signedIn = await bootstrapCognito(cfg.cognito);
    if (!signedIn) return;
  }
  const settings = await request(routes.settings);
  view.mode = settings.extraction_mode;
  view.schoolId = settings.school_id || null;
  view.asyncProcessing = Boolean(settings.async_processing);
  view.presignedUploads = Boolean(settings.presigned_uploads);
  if (view.authMode === "cognito_jwt") {
    $("auth-user").textContent = (settings.display_name || settings.actor) + (view.schoolId ? " · " + view.schoolId : "");
    if (view.schoolId) {
      $("cohort-school-id").value = view.schoolId;
      $("cohort-school-id").readOnly = true;
    }
  }
  renderMode(view.mode);
  await loadQueue(false);
});

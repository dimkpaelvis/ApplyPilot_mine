"use strict";

const byId = (id) => document.getElementById(id);
const token = document.querySelector('meta[name="applypilot-token"]').content;
let state;
let selectedRun;
let previewUrl;
let previewId;
let refreshing = false;
let busy = false;

function node(tag, text = "", className = "") {
  const element = document.createElement(tag);
  element.textContent = text;
  element.className = className;
  return element;
}

function label(value) {
  return (value || "Pending").replaceAll("_", " ");
}

function time(value) {
  return value ? new Date(value).toLocaleTimeString([], {hour12: false}) : "—";
}

async function api(path, body) {
  const headers = {"X-ApplyPilot-Token": token};
  const options = {headers};
  if (body) {
    options.method = "POST";
    headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  if (!response.ok) throw new Error((await response.json()).error);
  return response;
}

function error(message) {
  byId("message").textContent = message;
  byId("message").hidden = !message;
}

async function action(path, body) {
  if (busy) return;
  busy = true;
  try {
    const result = await (await api(path, body)).json();
    if (result.id) selectedRun = result.id;
    error("");
  } catch (failure) {
    error(failure.message);
  } finally {
    busy = false;
    await refresh();
  }
}

function listing(job) {
  const item = node("article", "", "job");
  const main = node("div");
  const title = node("h3", job.title || "Untitled role");
  if (/^https?:\/\//i.test(job.url)) {
    const link = node("a", title.textContent);
    link.href = job.url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    title.replaceChildren(link);
  }
  main.append(title, node("p", [job.company, job.location, job.employment_type,
    job.workplace_type, job.site].filter(Boolean).map(label).join(" · "), "meta"));
  item.append(main, node("span", job.fit_score == null ? "—" : `${job.fit_score}/10`, "score"));
  const facts = [job.score_reasoning, job.applicant_eligibility_reason,
    job.suitability_reason, job.needs_human_reason, job.score_error].filter(Boolean);
  if (facts.length) {
    const details = node("details");
    details.append(node("summary", "Match details"));
    for (const fact of facts) details.append(node("p", fact, "reason"));
    item.append(details);
  }
  const actions = node("div", "", "job-actions");
  const status = job.apply_status || job.review_decision || job.decision_route;
  actions.append(node("span", label(status), "badge"));
  if (job.reviewable) {
    const prepare = node("button", job.cv_ready ? "Review application" : "CV needed");
    prepare.disabled = !job.cv_ready || Boolean(state.active);
    prepare.onclick = () => {
      if (window.confirm("I have checked that my ApplyPilot profile is accurate. Prepare this employer form for review?")) {
        action("/api/run", {action: "Review application", url: job.url, profile_verified: true});
      }
    };
    actions.append(prepare);
  }
  item.append(actions);
  return item;
}

let jobsKey;
function showJobs() {
  const filter = byId("filter").value;
  const jobs = state.jobs.filter((job) => filter === "all" ||
    (filter === "review" && job.reviewable && job.cv_ready) ||
    (filter === "applied" && job.apply_status === "applied"));
  const key = JSON.stringify([filter, state.active, jobs]);
  if (key === jobsKey) return;
  jobsKey = key;
  byId("jobs").replaceChildren(...(jobs.length ? jobs.map(listing) : [
    node("p", filter === "all" ? "No jobs yet. Start a search to build your shortlist." : "No jobs match this view.", "empty")
  ]));
}

let activityKey;
function showActivity() {
  const key = JSON.stringify([selectedRun, state.runs, state.events]);
  if (key === activityKey) return;
  activityKey = key;
  const choice = byId("runs");
  choice.replaceChildren(...state.runs.map(run => new Option(
    `#${run.id} · ${run.action} · ${time(run.started_at)}`, run.id
  )));
  const active = state.runs.find(run => run.id === selectedRun);
  if (active) choice.value = selectedRun;
  choice.disabled = !state.runs.length;
  const status = byId("run-status");
  status.className = active ? "badge" : "";
  status.textContent = active ? label(active.status) : "";
  const rows = state.events.map(event => {
    const row = node("div", "", "log-row");
    const detail = node("div");
    detail.append(node("strong", `${event.stage} · ${event.level}`, event.level.toLowerCase()),
      node("p", event.message));
    row.append(node("time", time(event.at)), detail);
    return row;
  });
  const events = byId("events");
  const follow = events.scrollHeight - events.scrollTop - events.clientHeight < 25;
  events.replaceChildren(...(rows.length ? rows : [node("p", "Run events will appear here.", "empty")]));
  if (follow) events.scrollTop = events.scrollHeight;
}

async function showReview() {
  const review = state.review;
  const panel = byId("review");
  if (!review) {
    panel.hidden = true;
    previewId = null;
    if (previewUrl) URL.revokeObjectURL(previewUrl);
    previewUrl = null;
    return;
  }
  if (previewId === review.id) return;
  previewId = review.id;
  if (previewUrl) URL.revokeObjectURL(previewUrl);
  previewUrl = null;
  const submission = review.stage === "submit";
  panel.replaceChildren(node("h2", submission ? "Review the prepared form" : "Check the employer’s response"),
    node("p", review.url || ""),
    node("p", submission ? "Check the fields and uploaded CV. Approval sends this one application."
      : "Record it as submitted only if the employer confirms receipt."));
  try {
    const preview = await api(`/api/preview/${review.id}`);
    previewUrl = URL.createObjectURL(await preview.blob());
    const previewBox = node("div", "", "preview-scroll");
    const image = node("img");
    image.alt = submission ? "Prepared employer application form" : "Employer response after submission";
    image.src = previewUrl;
    previewBox.append(image);
    panel.append(previewBox);
  } catch {
    panel.append(node("p", "Check the employer page in the browser window."));
  }
  const approve = node("button", submission ? "Approve & submit" : "Confirmed received", "primary");
  const decline = node("button", submission ? "Cancel application" : "Leave on hold");
  approve.onclick = () => action("/api/review", {id: review.id, approved: true});
  decline.onclick = () => action("/api/review", {id: review.id, approved: false});
  panel.append(approve, decline);
  panel.hidden = false;
  panel.scrollIntoView({block: "nearest"});
  approve.focus({preventScroll: true});
}

async function refresh() {
  if (refreshing) return;
  refreshing = true;
  try {
    state = await (await api(selectedRun ? `/api/state/${selectedRun}` : "/api/state")).json();
    if (!selectedRun && state.runs.length) selectedRun = state.runs[0].id;
    for (const [key, count] of Object.entries(state.stats)) byId(key).textContent = count;
    for (const button of document.querySelectorAll(".task")) button.disabled = Boolean(state.active);
    byId("connection").textContent = state.active ? "Run active" : "Local workspace";
    byId("connection").className = "connection live";
    showJobs();
    showActivity();
    await showReview();
  } catch (failure) {
    byId("connection").textContent = "Disconnected";
    byId("connection").className = "connection";
    error(failure.message);
  } finally {
    refreshing = false;
  }
}

byId("filter").onchange = () => state && showJobs();
byId("runs").onchange = () => {
  selectedRun = Number(byId("runs").value);
  refresh();
};
for (const button of document.querySelectorAll(".task")) {
  button.onclick = () => action("/api/run", {action: button.dataset.action});
}
refresh();
setInterval(refresh, 2000);

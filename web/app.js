"use strict";
const $ = id => document.getElementById(id);
const token = document.querySelector('meta[name="local-collab-token"]').content;
const agents = {claude: ["Claude Code", "C"], codex: ["Codex", "O"], antigravity: ["Antigravity", "A"], hermes: ["Hermes", "H"]};
const team = ["claude", "codex", "antigravity"];
const phases = {planning: "Plan", critiques: "Critique", decision: "Decide", implementation: "Build",
  checks: "Checks", review: "Review", fixes: "Fix", delivery: "Deliver"};
const state = {projects: [], history: [], versions: {}, view: "home", run: null, tab: "Overview",
  events: [], after: 0, generation: 0, settings: {}, loaded: false, substitutes: {}};
const failureKinds = {quota: "Usage or rate limit", auth: "Sign-in needed", error: "Step failed"};

function el(tag, cls, ...children) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  for (const child of children.flat()) {
    if (child !== null && child !== undefined) node.append(child);
  }
  return node;
}
function button(label, cls, callback) {
  const node = el("button", cls, label);
  node.type = "button";
  node.addEventListener("click", callback);
  return node;
}
function badge(text) {
  return el("span", "badge " + String(text).toLowerCase().replaceAll(" ", "-"), text);
}
function pretty(value) {
  return typeof value === "string" ? value : JSON.stringify(value, null, 2);
}
function agentName(agent) { return agents[agent]?.[0] || "Coordinator"; }
function field(label, control) { return el("label", "", label, control); }
function labelStatus(status) {
  return ({waiting: "Needs your input", running: "In progress", completed: "Completed",
    cancelled: "Cancelled", paused: "Paused", queued: "Queued", blocked: "Needs attention",
    failed: "Failed", interrupted: "Interrupted", scheduled: "Retry scheduled", skipped: "Skipped"})[status] || status;
}
function names(list) { return list.map(agentName).join(", "); }
function clock(seconds) {
  return new Date(seconds * 1000).toLocaleString([], {weekday: "short", hour: "numeric", minute: "2-digit"});
}
function until(seconds) {
  const minutes = Math.max(0, Math.round((seconds * 1000 - Date.now()) / 60000));
  if (minutes < 1) return "now";
  const hours = Math.floor(minutes / 60), rest = minutes % 60;
  return "in " + [hours ? hours + " h" : "", rest ? rest + " min" : ""].filter(Boolean).join(" ");
}
function showError(error) {
  $("notice").textContent = error?.message || String(error);
  $("notice").hidden = false;
}
function clearError() { $("notice").hidden = true; }
async function api(path, body) {
  const options = {headers: {"X-Collab-Token": token}, cache: "no-store"};
  if (body !== undefined) {
    options.method = "POST";
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const response = await fetch("/api/" + path, options);
  const data = await response.json();
  if (!response.ok) throw Error(data.error || "Local Collab could not complete the request.");
  return data;
}
async function action(node, work) {
  node.disabled = true;
  clearError();
  try { await work(); }
  catch (error) { showError(error); }
  finally { node.disabled = false; }
}
function view(name) {
  state.view = name;
  for (const item of ["home", "run", "tools"]) $(item).hidden = name !== item;
  $("nav-workspace").classList.toggle("active", name !== "tools");
  $("nav-tools").classList.toggle("active", name === "tools");
  $("breadcrumb").textContent = name === "run" ? "Workspace / Run" : name === "tools" ? "Tools & instructions" : "Workspace";
  renderHistory();
}
function currentProject() { return $("project").value; }
function selectProject(path) {
  if (state.projects.some(project => project.path === path)) $("project").value = path;
}
function refreshProjects() {
  const saved = currentProject();
  $("project").replaceChildren(...(state.projects.length ? state.projects.map(project => {
    const option = el("option", "", project.name);
    option.value = project.path;
    return option;
  }) : [el("option", "", "Add a project")]));
  if (state.projects.length) selectProject(saved);
  else $("project").value = "";
}
function renderHistory() {
  $("history").replaceChildren(...(state.history.length ? state.history.map(run => {
    const item = button("", run.id === state.run?.id && state.view === "run" ? "selected" : "", () => {
      openRun(run.id).catch(showError);
    });
    item.append(el("span", "", run.title), el("small", "", labelStatus(run.status)));
    return item;
  }) : [el("p", "", "Your runs will appear here.")]));
}
function renderRoster() {
  $("roster").replaceChildren(...team.map(agent => {
    const status = state.versions[agent];
    return el("div", "agent-row", el("span", "agent-symbol " + agent, agents[agent][1]),
      el("div", "", el("b", "", agentName(agent)), el("small", "", status?.version || "")),
      el("span", "availability" + (status && !status.installed ? " missing" : ""),
        status ? status.installed ? "Installed" : "Missing" : "Checking"));
  }));
}
function details(title, content) {
  return el("details", "", el("summary", "", title), content);
}
function paragraphs(value) {
  return el("p", "copy", pretty(value));
}
function formatted(text) {
  const root = el("div", "formatted");
  let list = null;
  let code = null;
  const inline = line => line.split(/(\*\*[^*]+\*\*|`[^`]+`)/).map(part =>
    part.startsWith("**") && part.endsWith("**") && part.length > 4 ? el("strong", "", part.slice(2, -2)) :
    part.startsWith("`") && part.endsWith("`") && part.length > 2 ? el("code", "", part.slice(1, -1)) : part);
  for (const line of text.split("\n")) {
    if (line.startsWith("```")) {
      if (code) code = null;
      else { code = el("pre"); root.append(code); }
      list = null;
      continue;
    }
    if (code) { code.append(line + "\n"); continue; }
    const heading = line.match(/^#{1,6}\s+(.+)/);
    const bullet = line.match(/^\s*([-*+]|\d+[.)])\s+(.+)/);
    if (bullet) {
      const tag = /^\d/.test(bullet[1]) ? "ol" : "ul";
      if (!list || list.tagName.toLowerCase() !== tag) { list = el(tag); root.append(list); }
      list.append(el("li", "", inline(bullet[2])));
      continue;
    }
    list = null;
    if (heading) root.append(el("h4", "", inline(heading[1])));
    else if (line.trim()) root.append(el("p", "", inline(line)));
  }
  return root;
}
function statusBadge(status) {
  return el("span", "badge " + status, labelStatus(status));
}
function detail(title, value) {
  $("detail-title").textContent = title;
  $("detail-text").textContent = value;
  $("detail-dialog").showModal();
}
async function loadDiff() {
  const id = state.run.id, target = $("diff-output");
  if (!target) return;
  target.textContent = "Loading diff…";
  try {
    const diff = await api("runs/" + id + "/diff");
    target.textContent = (diff.text || "There are no integrated file changes.") +
      (diff.truncated ? "\n\nDiff shortened for display." : "");
  } catch (error) { target.textContent = error.message; }
}
function runAction(label, name, cls, body = {}) {
  return button(label, cls, event => action(event.currentTarget, async () => {
    const id = state.run.id;
    await api("runs/" + id + "/" + name, body);
    if (name === "pause" || name === "cancel") {
      setTimeout(() => poll().catch(showError), 500);
    } else {
      await poll();
    }
  }));
}
function renderRun() {
  const run = state.run;
  if (!run || state.view !== "run") return;
  const host = $("run");
  const previousOpen = new Set([...host.querySelectorAll("details[open][data-step]")].map(node => node.dataset.step));
  const answerDraft = $("answer")?.value;
  const failures = ["blocked", "scheduled"].includes(run.status) ? run.failures || [] : [];
  const actions = el("div", "run-actions", statusBadge(run.status));
  if (run.status === "running") actions.append(runAction("Pause", "pause", "secondary"), runAction("Cancel", "cancel", "quiet"));
  if (["paused", "blocked", "queued"].includes(run.status) && !failures.length) actions.append(
    runAction(run.status === "blocked" ? "Retry from here" : "Resume", "resume", "primary"), runAction("Cancel", "cancel", "quiet"));
  if (run.status === "waiting" || failures.length) actions.append(runAction("Cancel", "cancel", "quiet"));
  const heading = el("header", "run-heading", el("h1", "", run.title),
    el("p", "muted", run.project.split("/").pop() + " · " + run.ref + " · " + run.base.slice(0, 8)), actions);
  const phaseOrder = Object.keys(phases);
  const index = phaseOrder.indexOf(run.phase);
  const timeline = el("div", "timeline", phaseOrder.map((phase, i) => el("div",
    phase === run.phase ? "active" : i < index ? "done" : "", phases[phase])));
  const tabs = el("div", "tabs", ["Overview", "Plans & critiques", "Work", "Activity", "Diff"].map(tab =>
    button(tab, state.tab === tab ? "active" : "", () => { state.tab = tab; renderRun(); })));
  let blocker = null;
  if (run.pending) {
    const answer = el("textarea", "");
    answer.id = "answer";
    answer.rows = 3;
    answer.required = true;
    answer.maxLength = 4000;
    answer.setAttribute("aria-label", "Your answer");
    answer.value = answerDraft || "";
    const submit = el("button", "primary", "Send answer and resume");
    const form = el("form", "alert-card", el("h2", "", "The team needs your input"), paragraphs(run.pending), answer, submit);
    form.addEventListener("submit", event => {
      event.preventDefault();
      action(submit, async () => {
        await api("runs/" + run.id + "/answer", {answer: answer.value});
        await poll();
      });
    });
    blocker = form;
  } else if (failures.length) {
    blocker = el("div", "cards recovery-list", failures.map(failure => recoveryCard(run, failure)));
  } else if (run.error) {
    blocker = el("section", "alert-card", el("h2", "", "Run needs attention"), paragraphs(run.error));
  }
  const body = runTab(run);
  host.replaceChildren(heading, timeline, tabs, ...[blocker, body].filter(Boolean));
  for (const node of host.querySelectorAll("details[data-step]")) node.open = previousOpen.has(node.dataset.step);
  if (state.tab === "Diff") loadDiff();
}
function savedWork(run) {
  const counts = {}, labels = {planning: "plan", critiques: "critique", decision: "decision",
    implementation: "edit", checks: "check", review: "review", fixes: "repair"};
  for (const step of Object.values(run.steps)) {
    if (step.state === "completed" && labels[step.phase]) counts[labels[step.phase]] = (counts[labels[step.phase]] || 0) + 1;
  }
  return Object.entries(counts).map(([label, count]) => count + " " + label + (count > 1 ? "s" : "")).join(" · ");
}
function recover(node, run, body) {
  return action(node, async () => {
    state.run = await api("runs/" + run.id + "/recover", body);
    state.signature = "";
    await poll();
  });
}
function recoveryCard(run, failure) {
  const who = agentName(failure.agent), options = failure.options || {};
  const role = failure.role;
  const title = failure.kind === "quota" ? who + " reached a usage or rate limit" :
    failure.kind === "auth" ? who + " needs to sign in again" : who + " could not finish this step";
  const card = el("section", "alert-card recovery " + failure.kind,
    el("header", "", el("h2", "", title), badge(failureKinds[failure.kind] || "Step failed")),
    el("p", "", el("b", "", failure.label), " · " + (phases[failure.phase] || failure.phase) + " step · " +
      (role === "coordinator" ? "coordinator role" : role === "edit" ? "assigned edit" : who + "’s independent view")));
  if (failure.kind === "quota") {
    card.append(el("p", "muted", failure.reset_at ? "Provider reset time: " + clock(failure.reset_at) + " (" + until(failure.reset_at) + ")" :
      failure.reset_text ? "Provider says: “" + failure.reset_text + "”" : "The provider did not report a reset time."));
  }
  if (failure.kind === "auth" && failure.signin) card.append(formatted(failure.signin + " Then retry."));
  if (run.status === "scheduled" && run.retry_at) {
    card.append(el("p", "scheduled-note", "Automatic retry scheduled for " + clock(run.retry_at) + " (" + until(run.retry_at) + ")."));
  }
  const saved = savedWork(run);
  if (saved) card.append(el("p", "muted", "Saved and reused on recovery: " + saved));
  card.append(details("Provider message", paragraphs(failure.message)));
  const buttons = el("div", "recovery-actions");
  const step = failure.step;
  buttons.append(button("Retry now", failure.kind === "quota" ? "secondary" : "primary", event =>
    recover(event.currentTarget, run, {action: "retry", step})));
  if (options.retry_at_reset && run.status !== "scheduled") buttons.append(button("Retry at " + clock(failure.reset_at), "secondary",
    event => recover(event.currentTarget, run, {action: "retry", step, when: "reset"})));
  const substitutes = options.substitutes || [];
  let picker = null;
  if (substitutes.length && (options.reassign?.length || options.continue_two)) {
    const choices = options.reassign?.length ? options.reassign : substitutes;
    picker = el("select", "");
    for (const agent of choices) {
      const option = el("option", "", agentName(agent));
      option.value = agent;
      picker.append(option);
    }
    if (choices.includes(state.substitutes[step])) picker.value = state.substitutes[step];
    picker.addEventListener("change", () => { state.substitutes[step] = picker.value; });
  }
  if (options.reassign?.length) {
    buttons.append(field("Take over with", picker), button(role === "coordinator" ? "Hand off coordinator role" : "Reassign this edit",
      "primary", event => recover(event.currentTarget, run, {action: "reassign", step, agent: picker.value})));
  }
  const leads = run.coverage?.coordinator === failure.agent;
  const unfinished = (run.decision?.tasks || []).some(task => !run.integrated?.[task.id] &&
    (run.assignments?.["edit-" + task.id] || task.agent) === failure.agent);
  if (options.continue_two) {
    if (!options.reassign?.length && picker && (leads || unfinished)) buttons.append(field(leads ? "New coordinator" : "Takes over edits", picker));
    buttons.append(button("Continue with " + options.remaining.map(agentName).join(" + "), options.reassign?.length ? "secondary" : "primary",
      event => recover(event.currentTarget, run, {action: "continue_two", step, agent: picker?.value || substitutes[0]})));
  }
  card.append(buttons);
  const notes = [];
  if (options.continue_two) notes.push("Continuing with two agents keeps " + who + "’s completed work and skips its remaining plans, critiques, and reviews" +
    (leads ? "; the selected agent takes over the coordinator role and any unfinished edits." : unfinished ? "; its unfinished edits move to the selected agent." : "."));
  if (role === "perspective" && !options.reassign?.length) notes.push("Plans, critiques, and reviews are each agent’s own view, so they can be retried or dropped rather than reassigned.");
  if (!options.continue_two && !options.reassign?.length) notes.push("No other agent is available to take over. Retry when " + who + " is ready, or cancel the run.");
  if (notes.length) card.append(el("p", "muted small-print", notes.join(" ")));
  return card;
}
function coverageCard(run) {
  const c = run.coverage;
  if (!c || !(c.handoffs.length || c.excluded.length || c.reviewed)) return null;
  const list = el("ul", "coverage-list");
  const leadHandoff = c.handoffs.filter(h => h.role === "coordinator").at(-1);
  list.append(el("li", "", el("b", "", "Coordinator: "), agentName(c.coordinator) +
    (leadHandoff ? " (took over from " + agentName(leadHandoff.from) + ")" : "")));
  list.append(el("li", "", el("b", "", "Team: "), names(c.team) + (c.excluded.length ? " · " + names(c.excluded) + " left the run" : "")));
  if (c.planners.length) list.append(el("li", "", el("b", "", "Independent plans: "), names(c.planners)));
  if (c.critics.length) list.append(el("li", "", el("b", "", "Peer critiques: "), names(c.critics)));
  list.append(el("li", "", el("b", "", "Final review: "), c.reviewers.length ? names(c.reviewers) : "Not yet run"));
  if (c.checks) list.append(el("li", "", el("b", "", "Checks: "), labelStatus(c.checks.state) + " · " + c.checks.commands.join(" · ")));
  const card = el("article", "panel card", el("h2", "", "Team & review coverage"), list);
  if (c.edits.length) card.append(el("h3", "", "Edits and independent review"), el("ul", "coverage-list", c.edits.map(edit =>
    el("li", edit.substitute ? "substitute" : "", el("b", "", edit.title + ": "),
      agentName(edit.author) + (edit.substitute ? " in place of " + agentName(edit.assigned) : "") + " · " +
      (edit.reviewers.length ? "reviewed by " + names(edit.reviewers) : c.reviewed ? "no independent review" : "review pending")))));
  if (c.handoffs.length) card.append(details("Handoffs (" + c.handoffs.length + ")", el("ul", "coverage-list", c.handoffs.map(h =>
    el("li", "", new Date(h.at * 1000).toLocaleTimeString() + " · " + agentName(h.to) + " took over " + h.scope + " from " +
      agentName(h.from) + " · " + (failureKinds[h.reason] || h.reason))))));
  return card;
}
function agentStatus(run, agent) {
  if (run.excluded?.includes(agent)) return "Left the run";
  const out = run.unavailable?.[agent];
  if (out) return out.kind === "quota" ? "Usage limit" : "Sign-in needed";
  return "";
}
function runTab(run) {
  const steps = Object.values(run.steps);
  if (state.tab === "Plans & critiques") return el("div", "cards",
    ...["Independent plans", "Peer critiques"].map((title, i) => {
      const cards = steps.filter(step => step.phase === (i ? "critiques" : "planning")).map(stepCard);
      return el("section", "cards", el("h2", "", title),
        cards.length ? el("div", "cards grid-cards", cards) : el("p", "muted", "Waiting for agent responses."));
    }), run.decision ? decisionCard(run.decision) : null,
    steps.filter(step => step.phase === "decision" && step.state === "failed").map(stepCard));
  if (state.tab === "Work") {
    const work = steps.filter(step => ["implementation", "checks", "review", "fixes"].includes(step.phase));
    return el("div", "cards", run.decision ? decisionCard(run.decision) : null,
      work.length ? el("div", "cards grid-cards", work.map(stepCard)) : el("p", "muted", "Assignments and checks appear here when work begins."));
  }
  if (state.tab === "Activity") {
    const entries = state.events.filter(event => event.kind !== "reasoning").slice(-100).reverse();
    return el("div", "panel card", el("h2", "", "Live activity"),
      entries.length ? entries.map(event => el("div", "activity-row",
        el("time", "", new Date(event.at * 1000).toLocaleTimeString()), el("b", "", agentName(event.agent)),
        paragraphs(event.body))) : el("p", "muted", "Waiting for activity."));
  }
  if (state.tab === "Diff") {
    const output = el("pre", "diff", "Loading diff…");
    output.id = "diff-output";
    return el("div", "panel card", el("h2", "", "Integrated Git diff"), output);
  }
  return el("div", "cards",
    run.summary ? el("div", "panel card", el("h2", "", "Delivery"), formatted(run.summary)) : null,
    run.delivery ? el("div", "panel card", el("h2", "", "Integration branch"),
      paragraphs(run.delivery.branch + " · " + run.delivery.head.slice(0, 8)),
      el("small", "", run.delivery.workspace), run.delivery.stat ? el("pre", "", run.delivery.stat) : null,
      button("View diff", "secondary", () => { state.tab = "Diff"; renderRun(); })) : null,
    coverageCard(run),
    run.decision ? decisionCard(run.decision) : null,
    el("div", "panel card", el("h2", "", "Your request"), paragraphs(run.prompt),
      run.check ? el("p", "muted", "Verification: " + run.check) : null),
    el("div", "cards grid-cards", team.map(agent => {
      const latest = steps.filter(step => step.agent === agent).at(-1);
      const note = agentStatus(run, agent);
      return el("article", "panel card", el("div", "agent-row", el("span", "agent-symbol " + agent, agents[agent][1]),
        el("b", "", agentName(agent)), note ? badge(note) : null),
        latest ? el("p", "", latest.label + " · " + labelStatus(latest.state)) : el("p", "muted", "Waiting"));
    })));
}
function decisionCard(decision) {
  return el("article", "panel card",
    el("h2", "", decision.title), paragraphs(decision.rationale),
    decision.tasks.length ? details("Assignments (" + decision.tasks.length + ")", el("ul", "",
      decision.tasks.map(task => el("li", "", task.title + " · " + agentName(task.agent))))) : null);
}
function stepCard(step) {
  const card = el("article", "panel card",
    el("header", "", el("h3", "", step.agent ? agentName(step.agent) : step.label), statusBadge(step.state)));
  if (step.agent) card.append(el("small", "", step.label + (step.attempt > 1 ? " · attempt " + step.attempt : "")));
  if (step.took_over_from) card.append(el("p", "handoff-note", "Took over from " + agentName(step.took_over_from)));
  if (step.failure && step.state === "failed") card.append(badge(failureKinds[step.failure.kind]));
  if (step.error && step.state !== "skipped") card.append(paragraphs(step.error));
  if (step.invalid_reply) card.append(details("Agent reply", paragraphs(step.invalid_reply)));
  if (step.result) {
    if (Array.isArray(step.result)) {
      for (const check of step.result)
        card.append(el("p", "", check.command + " · exit " + check.code), check.output ? el("pre", "", check.output) : null);
    } else if (step.result.summary) {
      card.append(paragraphs(step.result.summary));
      for (const finding of step.result.findings || []) card.append(paragraphs(finding.severity + " · " + finding.detail));
    } else card.append(typeof step.result === "string" ? formatted(step.result) : paragraphs(step.result));
  }
  const trace = state.events.filter(event => event.step === step.key && event.kind === "reasoning").map(event => event.body).join("");
  if (trace) {
    const reasoning = details("Thinking", paragraphs(trace));
    reasoning.dataset.step = step.key;
    card.append(reasoning);
  }
  return card;
}
async function openRun(id) {
  state.generation++;
  const generation = state.generation;
  const run = await api("runs/" + id);
  if (generation !== state.generation) return;
  state.run = run;
  state.after = 0;
  state.events = [];
  state.tab = "Overview";
  state.signature = "";
  history.replaceState(null, "", "/?run=" + id);
  selectProject(run.project);
  view("run");
  renderRun();
  await poll();
}
let polling = false;
async function poll() {
  if (polling) return;
  polling = true;
  try {
    const history = await api("runs");
    if (JSON.stringify(history) !== JSON.stringify(state.history)) {
      state.history = history;
      renderHistory();
    }
    if (!state.run || state.view !== "run") return;
    const id = state.run.id, generation = state.generation;
    const [run, events] = await Promise.all([api("runs/" + id), api("runs/" + id + "/events?after=" + state.after)]);
    if (generation !== state.generation || state.view !== "run") return;
    state.run = run;
    if (events.length) {
      state.events = [...state.events, ...events].slice(-4000);
      state.after = events.at(-1).seq;
    }
    const signature = JSON.stringify(run);
    if (signature !== state.signature || (events.length && ["Plans & critiques", "Activity", "Work"].includes(state.tab))) {
      state.signature = signature;
      renderRun();
    }
  } finally { polling = false; }
}
function selections(project) {
  if (state.settings[project]) return state.settings[project];
  try { state.settings[project] = JSON.parse(localStorage.getItem("collab-tools:" + project) || "{}"); }
  catch { state.settings[project] = {}; }
  return state.settings[project];
}
function toolTable(project, inventory) {
  const selected = selections(project);
  return el("section", "panel card table-wrap", el("h2", "", "MCP servers"),
    el("p", "muted", "Configured servers come from local harness settings. Shared selections apply to new runs for this project."),
    el("table", "",
      el("thead", "", el("tr", "", ["Server", ...team.map(agentName), "Share"].map(col => el("th", "", col)))),
      el("tbody", "", inventory.mcps.map(row => {
        const cells = team.map(agent => {
          const configured = row.connections[agent];
          const active = row.choices.some(choice => selected[agent]?.includes(choice.id));
          const cell = el("td", "", badge(active ? "Selected" : configured?.status || "Missing"));
          if (configured?.source) cell.title = configured.source;
          return cell;
        });
        const share = row.choices.length ? details("Enable for…", el("div", "share-form", row.choices.map(choice => {
          const result = el("small", "", "");
          const check = button("Check connection", "secondary", event => action(event.currentTarget, async () => {
            const info = await api("inventory/probe", {project, id: choice.id});
            result.textContent = info.status + " · " + info.tools.length + " tools" + (info.tools.length ? ": " + info.tools.join(", ") : "");
          }));
          return el("div", "share-form", el("small", "", "From " + agentName(choice.agent)), team.map(target => {
            const box = el("input");
            box.type = "checkbox";
            box.checked = !!selected[target]?.includes(choice.id);
            box.addEventListener("change", () => {
              const chosen = new Set(selected[target] || []);
              if (box.checked) chosen.add(choice.id); else chosen.delete(choice.id);
              selected[target] = [...chosen];
              localStorage.setItem("collab-tools:" + project, JSON.stringify(selected));
              const i = team.indexOf(target);
              const hasShare = row.choices.some(item => selected[target]?.includes(item.id));
              cells[i].replaceChildren(badge(hasShare ? "Selected" : row.connections[target]?.status || "Missing"));
            });
            return field(agentName(target), box);
          }), check, result);
        }))) : el("small", "", row.name === "local_collab" ? "Built in" : "Native setup");
        return el("tr", "", el("td", "", row.name), cells, el("td", "", share));
      }))));
}
function profileCard(project, agent, profile, access) {
  return el("article", "panel card", el("h2", "", agentName(agent)),
    el("p", "muted", access || "Detected profile"),
    el("h3", "", "Instruction files"),
    profile.files.length ? profile.files.map(file => button(file.name + " · " + file.scope, "file-button", async () => {
      try {
        const result = await api("instruction?project=" + encodeURIComponent(project) + "&id=" + file.id);
        detail(file.name, result.path + "\n\n" + result.text + (result.truncated ? "\n… shortened" : ""));
      } catch (error) { showError(error); }
    })) : el("small", "", "None detected in the scanned locations."),
    details("Detected skills (" + profile.skills.length + ")", el("p", "copy short-list", profile.skills.join("\n") || "None detected")),
    details("Plugin packages (" + Object.keys(profile.plugins).length + ")", el("p", "copy short-list",
      Object.entries(profile.plugins).map(([name, status]) => name + " · " + status).join("\n") || "None detected")));
}
async function showTools() {
  const project = currentProject();
  state.generation++;
  const generation = state.generation;
  view("tools");
  const host = $("tools");
  const head = el("header", "tools-heading", el("h1", "", "Tools & instructions"));
  host.replaceChildren(head, el("p", "muted", project ? "Checking local configuration…" : "Add a Git project to see its tool inventory."));
  if (!project) return;
  try {
    const args = "?project=" + encodeURIComponent(project);
    const [data, ready] = await Promise.all([api("inventory" + args),
      api("readiness" + args + "&check=" + encodeURIComponent($("check").value))]);
    if (state.view !== "tools" || generation !== state.generation) return;
    const readyText = ready.ready ? "All three agent executables are on PATH. Sign-ins are verified during runs." : ready.warnings.join(" ");
    const readiness = el("section", "panel card",
      el("header", "", el("h2", "", "Project readiness"), badge(ready.ready ? "Available" : "Missing")),
      el("p", "muted", readyText), button("Refresh inventory", "secondary", showTools));
    const tools = el("section", "panel card table-wrap", el("h2", "", "Local CLI tools"),
      el("p", "muted", "Tools found on the dashboard’s PATH. Each harness applies its own execution permissions."),
      el("table", "", el("thead", "", el("tr", "", ["Tool", "Version", "Executable"].map(s => el("th", "", s)))),
        el("tbody", "", data.clis.filter(item => item.installed).map(item =>
          el("tr", "", el("td", "", item.name), el("td", "", item.version || "Detected"), el("td", "", item.path))))));
    const sdk = el("section", "panel card table-wrap", el("h2", "", "Project libraries & SDKs"),
      data.sdks.length ? el("table", "", el("thead", "", el("tr", "", ["Library", "Requirement", "Checkout"].map(s => el("th", "", s)))),
        el("tbody", "", data.sdks.map(item => el("tr", "", el("td", "", item.name),
          el("td", "", item.version), el("td", "", item.installed === true ? "Installed" : item.installed === false ? "Declared" : item.manifest))))) :
        el("p", "muted", "No supported dependency manifests were found."));
    const profiles = el("section", "cards grid-cards", Object.entries(data.profiles)
      .filter(([agent, profile]) => agent !== "hermes" || profile.files.length || profile.skills.length || Object.keys(profile.plugins).length)
      .map(([agent, profile]) => profileCard(project, agent, profile, data.shell[agent])));
    host.replaceChildren(head, el("div", "cards", readiness, toolTable(project, data), profiles, tools, sdk));
  } catch (error) { showError(error); }
}
$("show-options").addEventListener("click", event => {
  $("options").hidden = !$("options").hidden;
  event.currentTarget.setAttribute("aria-expanded", String(!$("options").hidden));
});
$("new-run").addEventListener("click", () => {
  state.generation++;
  history.replaceState(null, "", "/");
  view("home");
  $("request").focus();
});
$("nav-workspace").addEventListener("click", () => {
  if (state.run) { view("run"); renderRun(); poll().catch(showError); }
  else view("home");
});
$("nav-tools").addEventListener("click", showTools);
$("project").addEventListener("change", () => { if (state.view === "tools") showTools(); });
$("add-project").addEventListener("click", () => $("project-dialog").showModal());
document.querySelectorAll("[data-close]").forEach(node => node.addEventListener("click", () => $(node.dataset.close).close()));
$("project-form").addEventListener("submit", event => {
  event.preventDefault();
  action(event.submitter, async () => {
    const project = await api("projects", {path: $("project-path").value});
    state.projects = await api("projects");
    refreshProjects();
    selectProject(project.path);
    $("project-dialog").close();
    event.target.reset();
    if (state.view === "tools") await showTools();
  });
});
$("compose").addEventListener("submit", event => {
  event.preventDefault();
  action(event.submitter, async () => {
    if (!currentProject()) { $("project-dialog").showModal(); return; }
    const run = await api("runs", {project: currentProject(), prompt: $("request").value, base: $("base").value,
      check: $("check").value, tools: selections(currentProject())});
    await openRun(run.id);
  });
});
async function boot() {
  state.projects = await api("projects");
  refreshProjects();
  const saved = new URLSearchParams(location.search).get("run");
  if (saved) await openRun(saved);
  else await poll();
  state.versions = await api("agents");
  renderRoster();
  state.loaded = true;
}
renderRoster();
boot().catch(showError);
setInterval(() => {
  if (state.loaded) poll().catch(showError);
}, 1600);

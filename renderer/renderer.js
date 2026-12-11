(async () => {
const view = document.querySelector("#view");
const composer = document.querySelector("#composer");
const messageInput = document.querySelector("#message");
const screenTitle = document.querySelector("#screen-title");
const backButton = document.querySelector("#back");
const navChat = document.querySelector("#nav-chat");
const navCases = document.querySelector("#nav-cases");
const navHistory = document.querySelector("#nav-history");
const navBell = document.querySelector("#nav-bell");
const bellCount = document.querySelector("#bell-count");
const notices = document.querySelector("#notices");
const noticeList = document.querySelector("#notice-list");
const clearNotices = document.querySelector("#clear-notices");
const loader = document.querySelector("#loader");
const modelSwitch = document.querySelector("#model-switch");
const themeSwitch = document.querySelector("#theme-switch");
const themeKey = "system-helper-theme";
let modelState = null;
let activityTimer = null;
let activityMark = null;
let caseWatch = false;
let workGeneration = 0;
const popup = document.querySelector("#popup");
const popupForm = document.querySelector("#popup-form");
const popupTitle = document.querySelector("#popup-title");
const popupBody = document.querySelector("#popup-body");
const popupField = document.querySelector("#popup-field");
const popupLabel = document.querySelector("#popup-label");
const popupInput = document.querySelector("#popup-input");
const popupSecondary = document.querySelector("#popup-secondary");
const popupPrimary = document.querySelector("#popup-primary");

const state = {
  cases: [],
  screen: "chat",
  returnScreen: "cases",
  active: null,
  busy: false,
  activity: { phase: "Thinking", lines: [], terminal: [], caseId: null },
  notices: [],
  messages: [],
};

const titles = {
  chat: "Chat",
  cases: "Cases",
  history: "History",
  case: "Case",
};

const statusLabel = {
  fixed: "Fixed",
  waiting: "Waiting",
  stopped: "Stopped",
  failing: "Still failing",
  investigating: "Investigating",
};

const openStatuses = new Set(["investigating", "waiting"]);

const stepLabel = {
  investigating: "Investigation is running",
  review: "Findings are ready for review",
  approval: "Waiting for approval",
  resolving: "The repair is running",
  waiting: "Waiting for the hardware step",
  testing: "Waiting for a retest",
  closed: "Closed",
};

function formatDate(value) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return value || "";
  }
  return date.toLocaleDateString("en-GB", {
    day: "numeric",
    month: "short",
    year: "numeric",
  });
}

function saveError(error) {
  // Show the reason too. Without it a failure on another computer cannot be traced.
  const reason = String((error && error.message) || "")
    .replace(/^Error invoking remote method '[^']+': (Error: )?/, "")
    .trim()
    .slice(0, 600);
  addMessage({
    role: "assistant",
    text: reason
      ? `That change could not be saved on this computer.\n\nReason: ${reason}`
      : "That change could not be saved on this computer.",
  });
}

function pill(status) {
  const chip = document.createElement("span");
  chip.className = `pill ${status}`;
  chip.textContent = statusLabel[status] || status;
  return chip;
}

function placeActivity() {
  const mounted = document.querySelector(".case-actions [data-activity-term]");
  loader.hidden = !state.busy || Boolean(mounted);
  paintComposer();
}

function activityView() {
  const wrap = document.createElement("div");
  wrap.className = "activity";
  const row = document.createElement("p");
  row.className = "shimmer-row";
  const dot = document.createElement("span");
  dot.className = "live-dot";
  const label = document.createElement("span");
  label.className = "shimmer";
  label.dataset.activityLabel = "true";
  row.append(dot, label);
  const term = document.createElement("div");
  term.className = "agent-terminal";
  term.dataset.activityTerm = "true";
  wrap.append(row, term);
  return wrap;
}

function paintComposer() {
  const button = composer.querySelector("button");
  const working = state.busy || caseWatch;
  button.textContent = working ? "Cancel" : "Send";
  button.title = working ? "Cancel" : "Send";
  button.setAttribute("aria-label", working ? "Terminate" : "Send");
  button.disabled = false;
  composer.hidden = state.screen !== "chat" && !working;
}

function runningCaseId() {
  if (state.activity && state.activity.caseId) {
    return state.activity.caseId;
  }
  if (state.screen === "case" && state.active && state.active.id && (state.busy || caseWatch)) {
    return state.active.id;
  }
  return null;
}

function startWork() {
  workGeneration += 1;
  return workGeneration;
}

function finishWork(generation, apply) {
  if (generation !== workGeneration) {
    return;
  }
  workGeneration += 1;
  caseWatch = false;
  state.messages = state.messages.filter((message) => !message.loading);
  endWork();
  apply();
}

function termRow(text, cursor) {
  let kind = "out";
  if (text.startsWith("> ")) {
    kind = "cmd";
  } else if (text.startsWith("! ")) {
    kind = "err";
  }
  const line = document.createElement("div");
  line.className = `term-line ${kind}`;
  line.dataset.text = text;
  line.textContent = text;
  if (cursor) {
    const caret = document.createElement("span");
    caret.className = "term-cursor";
    line.append(caret);
  }
  return line;
}

function watchTerminalScroll(term) {
  if (term.dataset.bound) {
    return;
  }
  term.dataset.bound = "true";
  term.dataset.pinned = "true";
  term.addEventListener("scroll", () => {
    if (term.dataset.autoscroll === "true") {
      return;
    }
    const atBottom = pinnedToBottom(term.scrollTop, term.scrollHeight, term.clientHeight);
    term.dataset.pinned = atBottom ? "true" : "false";
  });
}

function paintTerminal(term, rows) {
  watchTerminalScroll(term);
  const existing = [...term.querySelectorAll(".term-line")];
  const prefix = existing.length <= rows.length && existing.every((node, index) => node.dataset.text === rows[index]);
  if (!prefix) {
    term.replaceChildren();
    rows.forEach((text, index) => term.append(termRow(text, index === rows.length - 1)));
    term.dataset.pinned = "true";
    term.dataset.autoscroll = "true";
    term.scrollTop = term.scrollHeight;
    term.dataset.autoscroll = "false";
    return;
  }
  if (existing.length === rows.length) {
    return;
  }
  const caret = term.querySelector(".term-cursor");
  if (caret) {
    caret.remove();
  }
  for (let index = existing.length; index < rows.length; index += 1) {
    term.append(termRow(rows[index], index === rows.length - 1));
  }
  if (term.dataset.pinned !== "false") {
    term.dataset.autoscroll = "true";
    term.scrollTop = term.scrollHeight;
    term.dataset.autoscroll = "false";
  }
}

function paintActivity() {
  const phase = state.activity.phase || "Thinking";
  const shown = activityLines(state.activity);
  for (const label of document.querySelectorAll("[data-activity-label]")) {
    label.textContent = phase;
  }
  for (const term of document.querySelectorAll("[data-activity-term]")) {
    paintTerminal(term, shown);
  }
  paintComposer();
}

function stopActivity() {
  if (activityTimer) {
    clearInterval(activityTimer);
    activityTimer = null;
  }
}

function caseIsLive(item, job) {
  if (job) {
    return true;
  }
  const step = item && item.step;
  return step === "resolving" || step === "investigating" || step === "testing";
}

function ensureActivityPoll() {
  if (activityTimer) {
    return;
  }
  activityTimer = setInterval(readActivity, 400);
  readActivity();
}

function mountLivePanel() {
  if (state.screen === "chat") {
    return;
  }
  if (state.screen !== "case") {
    return;
  }
  caseWatch = true;
  const actions = document.querySelector(".case-actions");
  if (actions && !actions.querySelector("[data-activity-term]")) {
    actions.prepend(activityView());
  }
}

async function readActivity() {
  if (!state.busy && !caseWatch) {
    return;
  }
  try {
    const snap = await window.systemHelper.api("GET", "/activity");
    if (!state.busy && !caseWatch) {
      return;
    }
    if (activityMark !== null && snap.generation === activityMark) {
      return;
    }
    state.activity = {
      phase: snap.phase || "Thinking",
      lines: snap.lines || [],
      terminal: snap.terminal || [],
      caseId: snap.caseId || state.activity.caseId || null,
    };
    paintActivity();
  } catch (error) {
    // The next poll tries again. A failed poll does not stop the panel.
  }
}

async function beginWork() {
  state.busy = true;
  messageInput.disabled = true;
  paintComposer();
  state.activity = { phase: "Thinking", lines: [], terminal: [], caseId: null };
  mountLivePanel();
  paintActivity();
  placeActivity();
  try {
    const before = await window.systemHelper.api("GET", "/activity");
    activityMark = before.generation;
  } catch (error) {
    activityMark = null;
  }
  stopActivity();
  activityTimer = setInterval(readActivity, 400);
  readActivity();
  if (modelState) {
    renderModelSwitch(modelState);
  }
}

function endWork() {
  state.busy = false;
  if (!caseWatch) {
    stopActivity();
  }
  messageInput.disabled = false;
  paintComposer();
  placeActivity();
  if (modelState) {
    renderModelSwitch(modelState);
  }
}

function updateChrome() {
  const onChat = state.screen === "chat";
  const onCase = state.screen === "case";
  screenTitle.textContent = onCase && state.active ? state.active.title : titles[state.screen];
  backButton.hidden = !onCase;
  navChat.classList.toggle("active", onChat);
  paintComposer();
  navCases.classList.toggle("active", state.screen === "cases");
  navHistory.classList.toggle("active", state.screen === "history");
  const unread = state.notices.filter((item) => !item.read).length;
  bellCount.hidden = unread === 0;
  bellCount.textContent = String(unread);
}

function setScreen(screen) {
  if (screen !== "case") {
    caseWatch = false;
    if (!state.busy) {
      stopActivity();
    }
  }
  state.screen = screen;
  if (screen === "cases" || screen === "history") {
    state.returnScreen = screen;
  }
  notices.hidden = true;
  updateChrome();
  if (screen === "chat") {
    showChat();
  } else if (screen === "cases") {
    showList("Cases", state.cases.filter((item) => openStatuses.has(item.status)));
  } else if (screen === "history") {
    showList("History", state.cases.filter((item) => !openStatuses.has(item.status)));
  }
  view.classList.remove("is-fading");
  void view.offsetWidth;
  view.classList.add("is-fading");
  placeActivity();
}

function showChat() {
  view.replaceChildren();
  if (!state.messages.length) {
    const start = document.createElement("p");
    start.className = "start-line";
    start.textContent = "Any issue? Describe it here.";
    view.append(start);
    if (!state.busy) {
      messageInput.focus();
    }
    return;
  }
  const thread = document.createElement("div");
  thread.className = "thread";
  for (const message of state.messages) {
    const bubble = document.createElement("article");
    bubble.className = `bubble ${message.role}`;
    if (message.loading) {
      bubble.classList.add("loading");
      bubble.append(activityView());
      thread.append(bubble);
      continue;
    }
    if (message.status) {
      bubble.append(pill(message.status));
    }
    appendMessageBody(bubble, message.text);
    if (message.evidence) {
      const list = document.createElement("ul");
      list.className = "evidence";
      for (const item of message.evidence) {
        const line = document.createElement("li");
        line.textContent = item;
        list.append(line);
      }
      bubble.append(list);
    }
    if (message.image) {
      const image = document.createElement("img");
      image.className = "proof";
      image.alt = "Repair proof";
      image.src = message.image;
      bubble.append(image);
    }
    if (message.actions) {
      const actions = document.createElement("div");
      actions.className = "actions";
      for (const action of message.actions) {
        actions.append(actionButton(action));
      }
      bubble.append(actions);
    }
    thread.append(bubble);
  }
  view.append(thread);
  paintActivity();
  view.scrollTop = view.scrollHeight;
  if (!state.busy) {
    messageInput.focus();
  }
}

function appendStructured(bubble, text) {
  const blocks = [];
  let steps = [];
  const flush = () => {
    if (!steps.length) {
      return;
    }
    blocks.push({ type: "steps", items: steps });
    steps = [];
  };
  for (const line of String(text || "").split(/\n+/)) {
    const cleaned = line.trim();
    if (!cleaned) {
      continue;
    }
    const match = cleaned.match(/^\d+[.)]\s+(.+)$/);
    if (match) {
      steps.push(match[1]);
    } else {
      flush();
      blocks.push({ type: "text", text: cleaned });
    }
  }
  flush();
  if (!blocks.some((block) => block.type === "steps")) {
    return false;
  }
  for (const block of blocks) {
    if (block.type === "text") {
      const node = document.createElement("p");
      node.className = "reply-line";
      node.textContent = block.text;
      bubble.append(node);
    } else {
      const list = document.createElement("ol");
      list.className = "reply-steps";
      for (const item of block.items) {
        const line = document.createElement("li");
        line.textContent = item;
        list.append(line);
      }
      bubble.append(list);
    }
  }
  return true;
}

function splitAppNames(list) {
  const text = String(list || "").trim().replace(/,\s+and\s+/i, ", ").replace(/\s+and\s+(?=[^,]+$)/i, ", ");
  return text.split(",").map((item) => item.trim()).filter(Boolean);
}

function appRoster(text) {
  const source = String(text || "");
  const match = source.match(/I found these apps:\s*([\s\S]+?)\.\s*(?:Some of them do not appear in Choose Application because they are installed in the vendor support folder\.\s*)?Should I remove these\?/);
  if (!match) {
    return null;
  }
  const names = splitAppNames(match[1]);
  if (names.length < 2) {
    return null;
  }
  return {
    names,
    after: source.slice(match.index + match[0].length).trim(),
  };
}

function appendMessageBody(bubble, text) {
  const roster = appRoster(text);
  if (!roster) {
    if (!appendStructured(bubble, text)) {
      const node = document.createElement("div");
      node.textContent = text;
      bubble.append(node);
    }
    return;
  }
  const lead = document.createElement("p");
  lead.className = "app-ask";
  lead.textContent = "I found these apps. Should I remove these?";
  const list = document.createElement("ul");
  list.className = "app-rows";
  for (const name of roster.names) {
    const row = document.createElement("li");
    row.textContent = name;
    list.append(row);
  }
  bubble.append(lead, list);
  if (roster.after) {
    const rest = document.createElement("div");
    rest.className = "app-rest";
    rest.textContent = roster.after;
    bubble.append(rest);
  }
}

function actionButton(action) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = action.label === "Approve" ? "approve" : (action.secondary ? "secondary" : "");
  button.textContent = action.label;
  button.addEventListener("click", action.onClick);
  return button;
}

function addMessage(message) {
  state.messages.push(message);
  if (state.screen === "chat") {
    showChat();
  }
}

function clearActions() {
  for (const message of state.messages) {
    delete message.actions;
    delete message.loading;
  }
}

function remember(saved) {
  const index = state.cases.findIndex((item) => item.id === saved.id);
  if (index === -1) {
    state.cases.push(saved);
  } else {
    state.cases[index] = saved;
  }
  state.active = saved;
  return saved;
}

function latestAgent2(record) {
  const jobs = (record && record.jobs) || [];
  for (let index = jobs.length - 1; index >= 0; index -= 1) {
    const payload = jobs[index].payload || {};
    if (payload.agent === "agent2" && payload.result) {
      return payload.result;
    }
  }
  return null;
}

function latestRepair(record) {
  const result = latestAgent2(record);
  return (result && result.result) || "";
}

function latestProof(record) {
  const result = latestAgent2(record);
  return (result && result.proof) || null;
}

function messageText(message) {
  const params = message && message.body && message.body.params;
  return (params && params.text) || "";
}

function liveNotices(cases) {
  const items = [];
  for (const item of cases) {
    let title = "";
    let body = item.title;
    if (item.step === "approval") {
      title = "Approval needed";
      body = item.action || item.title;
    } else if (item.step === "waiting") {
      title = "Hardware step waiting";
      body = item.advice || item.title;
    } else if (item.step === "testing") {
      title = "Retest needed";
      body = item.title;
    } else if (item.step === "review" && item.classification === "unknown") {
      title = "More evidence needed";
      body = item.title;
    }
    if (title) {
      items.push({ id: item.id, caseId: item.id, title, body, read: false });
    }
  }
  return items;
}

function followUp(item, job, record) {
  if (item.step === "approval") {
    const mixed = item.classification === "mixed" && item.advice ? `\n\n${item.advice}` : "";
    return {
      text: `Approve this action: ${item.action}. ${item.actionDetail}${mixed}`,
      actions: [
        { label: "Decline", secondary: true, onClick: declineFix },
        { label: "Approve", onClick: approveFix },
      ],
    };
  }
  if (item.step === "waiting") {
    return {
      status: "waiting",
      text: item.advice || item.outcome,
      actions: [{ label: "I completed this step", onClick: hardwareDone }],
    };
  }
  if (item.outcome && item.outcome.startsWith("Stopped.") && item.step !== "closed") {
    return { status: item.status, text: item.outcome };
  }
  if (job && job.task === "test") {
    const attempt = item.returnCount ? ` This is return ${item.returnCount} of 2.` : "";
    const repair = latestRepair(record);
    const proof = latestProof(record);
    const agent2 = latestAgent2(record) || {};
    const plan = agent2.plan ? `${agent2.plan}\n\n` : "";
    const fallback = agent2.fallbackPlan ? `\n\nIf that does not hold: ${agent2.fallbackPlan}` : "";
    return {
      live: true,
      text: `${plan}${repair || "The action was recorded."}${fallback}\n\nIs the original problem gone?${attempt}`,
      evidence: proof && proof.lines,
      image: proof && proof.image,
      actions: [
        { label: "The problem remains", secondary: true, onClick: () => finishTest(false) },
        { label: "The problem is gone", onClick: () => finishTest(true) },
      ],
    };
  }
  if (item.step === "review" && item.classification !== "unknown") {
    const note = item.correction ? `Your correction: ${item.correction}` : "";
    const parts = [item.summary, item.advice, `Classification: ${item.classification}`, note].filter(Boolean);
    return {
      text: parts.join("\n\n"),
      evidence: item.evidence,
      actions: [
        { label: "The findings are wrong", secondary: true, onClick: openCorrection },
        { label: "Accept findings", onClick: acceptFindings },
      ],
    };
  }
  if (item.step === "review") {
    return {
      status: "investigating",
      text: item.summary || item.outcome || "I could not identify the error yet. Tell me more about what you see.",
      evidence: item.evidence,
      actions: [{ label: "The findings are wrong", secondary: true, onClick: openCorrection }],
    };
  }
  if (item.step === "closed" && item.outcome) {
    return { status: item.status, text: item.outcome };
  }
  if (item.outcome) {
    return { status: item.status, text: item.outcome };
  }
  return null;
}

function present(item, job, record) {
  if (state.screen === "case") {
    showCase(item.id);
    return;
  }
  const follow = followUp(item, job, record);
  if (!follow) {
    return;
  }
  addMessage({ role: "assistant", ...follow });
}

function notifyFor(item, job) {
  if (item.step === "approval") {
    pushNotice(item.id, "Approval needed", item.action);
  } else if (item.step === "waiting") {
    pushNotice(item.id, "Hardware step waiting", item.title);
  } else if (job && job.task === "test") {
    pushNotice(item.id, "Retest needed", item.title);
  } else if (item.step === "review" && item.classification === "unknown") {
    pushNotice(item.id, "More evidence needed", item.title);
  } else if (item.step === "closed") {
    pushNotice(item.id, statusLabel[item.status] || "Case updated", item.title);
  }
}

async function sendEvent(event, extra = {}) {
  const result = await window.systemHelper.api("POST", `/orchestrator/cases/${state.active.id}`, {
    event,
    ...extra,
  });
  return {
    item: remember(result.case),
    job: result.job,
    jobs: result.jobs || [],
    messages: result.messages || [],
  };
}

function pushNotice(caseId, title, body) {
  const notice = {
    id: state.notices.reduce((max, item) => Math.max(max, item.id), 0) + 1,
    caseId,
    title,
    body,
    read: false,
  };
  state.notices.unshift(notice);
  updateChrome();
  renderNotices();
  window.systemHelper.notify(notice);
}

async function continueInvestigation(text) {
  const generation = startWork();
  addMessage({ role: "user", text });
  await beginWork();
  try {
    const result = await window.systemHelper.api("POST", `/orchestrator/cases/${state.active.id}`, {
      event: "correction",
      text,
    });
    finishWork(generation, () => {
      const item = remember(result.case);
      present(item, result.job, result);
      pushNotice(item.id, `Case ${item.id} needs review`, item.title);
    });
  } catch (error) {
    finishWork(generation, () => saveError(error));
  }
}

async function startCase(report) {
  const generation = startWork();
  addMessage({ role: "user", text: report });
  await beginWork();
  try {
    const result = await window.systemHelper.api("POST", "/orchestrator/open", { report });
    finishWork(generation, () => {
      const item = remember(result.case);
      present(item, result.job, result);
      pushNotice(item.id, `Case ${item.id} needs review`, item.title);
    });
  } catch (error) {
    finishWork(generation, () => saveError(error));
  }
}

async function stopTask() {
  if (!state.busy && !caseWatch) {
    return;
  }
  const generation = workGeneration;
  const caseId = runningCaseId();
  if (!caseId) {
    return;
  }
  state.activity = {
    phase: "Stopping",
    lines: state.activity.lines || [],
    terminal: state.activity.terminal || [],
    caseId,
  };
  paintActivity();
  try {
    const result = await window.systemHelper.api("POST", `/orchestrator/cases/${caseId}/stop`);
    finishWork(generation, () => {
      const item = remember(result.case);
      present(item, result.job, result);
    });
  } catch (error) {
    finishWork(generation, () => saveError(error));
  }
}

async function acceptFindings() {
  await runUserEvent("accept");
}

async function approveFix() {
  await runUserEvent("approve");
}

async function declineFix() {
  await runUserEvent("decline");
}

async function hardwareDone() {
  await runUserEvent("hardware_done");
}

async function finishTest(passed) {
  await runUserEvent("test", { passed });
}

async function runUserEvent(event, extra) {
  if (!state.active || state.busy) {
    return;
  }
  const generation = startWork();
  clearActions();
  await beginWork();
  try {
    const result = await sendEvent(event, extra);
    finishWork(generation, () => {
      present(result.item, result.job, result);
      notifyFor(result.item, result.job);
    });
  } catch (error) {
    finishWork(generation, () => saveError(error));
  }
}

function openCorrection() {
  openPopup({
    title: "Correct the findings",
    body: "Tell System Helper what is wrong. The note is saved with this case.",
    field: "What should be corrected?",
    secondary: "Cancel",
    primary: "Send correction",
    async onPrimary(text) {
      const generation = startWork();
      clearActions();
      addMessage({ role: "user", text });
      await beginWork();
      try {
        const result = await sendEvent("correction", { text });
        finishWork(generation, () => {
          present(result.item, result.job, result);
          pushNotice(result.item.id, `Case ${result.item.id} needs review`, result.item.title);
        });
      } catch (error) {
        finishWork(generation, () => saveError(error));
      }
    },
  });
}

function showList(title, items) {
  view.replaceChildren();
  const box = document.createElement("section");
  box.className = "panel";
  const heading = document.createElement("h2");
  heading.textContent = title;
  const lead = document.createElement("p");
  lead.className = "lead";
  lead.textContent = title === "Cases"
    ? "Open problems that still need a step."
    : "Finished and stopped problems.";
  box.append(heading, lead);
  if (items.length === 0) {
    const empty = document.createElement("p");
    empty.className = "lead";
    empty.textContent = "Nothing is in this list yet.";
    box.append(empty);
  } else {
    box.append(caseCards(items));
  }
  view.append(box);
}

function caseCards(items) {
  const list = document.createElement("div");
  list.className = "case-list";
  for (const item of [...items].sort((a, b) => b.id - a.id)) {
    const card = document.createElement("button");
    card.type = "button";
    card.className = "case-card";
    const copy = document.createElement("div");
    const name = document.createElement("strong");
    name.textContent = item.title;
    const outcome = document.createElement("span");
    outcome.className = "outcome";
    outcome.textContent = item.outcome || statusLabel[item.status] || item.status;
    copy.append(name, outcome);
    card.append(copy);
    card.addEventListener("click", () => showCase(item.id));
    list.append(card);
  }
  return list;
}

async function showCase(id) {
  const item = state.cases.find((entry) => entry.id === id);
  if (!item) {
    return;
  }
  state.active = item;
  state.screen = "case";
  notices.hidden = true;
  updateChrome();
  view.replaceChildren();
  const box = document.createElement("section");
  box.className = "panel";
  const heading = document.createElement("h2");
  heading.textContent = item.title;
  const lead = document.createElement("p");
  lead.className = "lead";
  lead.textContent = item.description;
  const meta = document.createElement("p");
  meta.className = "meta";
  meta.textContent = `${formatDate(item.createdAt)} · ${item.classification}`;
  box.append(heading, pill(item.status), lead, meta);
  if (item.report !== item.description) {
    box.append(detailLine("Report", item.report));
  }
  if (item.action) {
    box.append(detailLine("Proposed action", item.action));
  }
  if (item.plan) {
    box.append(detailLine("Plan", item.plan));
  }
  if (item.fallbackPlan) {
    box.append(detailLine("Fallback", item.fallbackPlan));
  }
  if (item.approval) {
    box.append(detailLine("Approval", item.approval));
  }
  if (item.advice) {
    box.append(detailLine("Advice", item.advice));
  }
  if (item.outcome) {
    box.append(detailLine("Outcome", item.outcome));
  }
  if (item.kernel) {
    box.append(detailLine("Kernel file", "This case keeps its own configuration file."));
  }
  if (item.step === "waiting" && item.classification === "software") {
    box.append(detailLine("Step", "Waiting for the manual step"));
  } else if (stepLabel[item.step]) {
    box.append(detailLine("Step", stepLabel[item.step]));
  }
  const historyLabel = document.createElement("p");
  historyLabel.className = "meta";
  historyLabel.textContent = "History";
  const history = document.createElement("ul");
  history.className = "history-list";
  const ticketLabel = document.createElement("p");
  ticketLabel.className = "meta";
  ticketLabel.textContent = "Jobs";
  const tickets = document.createElement("ul");
  tickets.className = "history-list";
  const actions = document.createElement("div");
  actions.className = "case-actions";
  const remove = document.createElement("button");
  remove.type = "button";
  remove.className = "danger";
  remove.textContent = "Delete case";
  remove.addEventListener("click", () => confirmDelete(item));
  actions.append(remove);
  box.append(historyLabel, history, ticketLabel, tickets, actions);
  view.append(box);
  if (state.busy || caseIsLive(item, null)) {
    caseWatch = true;
    actions.prepend(activityView());
    ensureActivityPoll();
    paintActivity();
    placeActivity();
  }
  try {
    const [entries, live] = await Promise.all([
      window.systemHelper.api("GET", `/history?caseId=${id}`),
      window.systemHelper.api("GET", `/orchestrator/cases/${id}`),
    ]);
    if (!state.active || state.active.id !== id) {
      return;
    }
    remember(live.case);
    fillHistory(history, entries);
    fillTickets(tickets, live.jobs || [], live.messages || []);
    const follow = followUp(state.active, live.job, live);
    const watching = state.busy || caseIsLive(state.active, live.job);
    const panel = actions.querySelector(".activity");
    if (watching) {
      caseWatch = true;
      if (!panel) {
        actions.prepend(activityView());
      }
      ensureActivityPoll();
      paintActivity();
    } else {
      caseWatch = false;
      if (panel) {
        panel.remove();
      }
      if (!state.busy) {
        stopActivity();
      }
    }
    placeActivity();
    if (follow && follow.actions) {
      const row = document.createElement("div");
      row.className = "actions";
      for (const action of follow.actions) {
        row.append(actionButton(action));
      }
      actions.prepend(row);
    }
  } catch (error) {
    fillHistory(history, null);
    fillTickets(tickets, null, null);
  }
}

function fillHistory(history, entries) {
  history.replaceChildren();
  if (!entries) {
    const failed = document.createElement("li");
    failed.textContent = "History could not be loaded.";
    history.append(failed);
    return;
  }
  if (entries.length === 0) {
    const empty = document.createElement("li");
    empty.textContent = "No history yet.";
    history.append(empty);
    return;
  }
  for (const entry of entries) {
    const line = document.createElement("li");
    const name = document.createElement("strong");
    name.textContent = entry.event;
    line.append(name, document.createTextNode(` · ${formatDate(entry.createdAt)}`));
    if (entry.detail) {
      const detail = document.createElement("div");
      detail.textContent = entry.detail;
      line.append(detail);
    }
    history.append(line);
  }
}

function fillTickets(tickets, jobs, messages) {
  tickets.replaceChildren();
  if (!jobs || !messages) {
    const failed = document.createElement("li");
    failed.textContent = "Jobs could not be loaded.";
    tickets.append(failed);
    return;
  }
  if (jobs.length === 0) {
    const empty = document.createElement("li");
    empty.textContent = "No jobs yet.";
    tickets.append(empty);
    return;
  }
  for (const job of jobs) {
    const payload = job.payload || {};
    const line = document.createElement("li");
    const name = document.createElement("strong");
    name.textContent = `#${job.id} ${payload.agent || ""} ${payload.task || ""}`.trim();
    line.append(name, document.createTextNode(` · ${job.status}`));
    const linked = messages.filter((message) => message.jobId === job.id);
    for (const message of linked) {
      const detail = document.createElement("div");
      detail.textContent = `${message.sender} to ${message.recipient}: ${messageText(message)}`;
      line.append(detail);
    }
    const proof = payload.result && payload.result.proof;
    if (proof) {
      for (const stat of proof.lines || []) {
        const detail = document.createElement("div");
        detail.textContent = stat;
        line.append(detail);
      }
      if (proof.image) {
        const image = document.createElement("img");
        image.className = "proof";
        image.alt = "Repair proof";
        image.src = proof.image;
        line.append(image);
      }
    }
    tickets.append(line);
  }
}

function confirmDelete(item) {
  openPopup({
    title: "Delete this case",
    body: "This removes the case, its history, and its jobs from this computer.",
    secondary: "Cancel",
    primary: "Delete",
    async onPrimary() {
      try {
        await window.systemHelper.api("DELETE", `/cases/${item.id}`);
      } catch (error) {
        saveError(error);
        return;
      }
      state.cases = state.cases.filter((entry) => entry.id !== item.id);
      if (state.active === item) {
        state.active = null;
      }
      setScreen(state.returnScreen);
    },
  });
}

function detailLine(label, value) {
  const block = document.createElement("p");
  const name = document.createElement("strong");
  name.textContent = `${label}: `;
  block.append(name, document.createTextNode(value));
  return block;
}

function renderNotices() {
  noticeList.replaceChildren();
  if (state.notices.length === 0) {
    const empty = document.createElement("p");
    empty.className = "lead";
    empty.textContent = "No notifications.";
    noticeList.append(empty);
    return;
  }
  for (const notice of state.notices) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = `notice${notice.read ? "" : " unread"}`;
    const title = document.createElement("strong");
    title.textContent = notice.title;
    const body = document.createElement("span");
    body.textContent = notice.body;
    button.append(title, body);
    button.addEventListener("click", () => openNotice(notice));
    noticeList.append(button);
  }
}

function openNotice(notice) {
  const stored = state.notices.find((item) => item.id === notice.id) || notice;
  stored.read = true;
  updateChrome();
  renderNotices();
  notices.hidden = true;
  const item = state.cases.find((entry) => entry.id === stored.caseId);
  state.returnScreen = item && openStatuses.has(item.status) ? "cases" : "history";
  showCase(stored.caseId);
}

function openPopup({ title, body, field, secondary, primary, onPrimary }) {
  popupTitle.textContent = title;
  popupBody.textContent = body;
  popupField.hidden = !field;
  popupLabel.textContent = field || "";
  popupInput.value = "";
  popupSecondary.textContent = secondary;
  popupSecondary.onclick = () => popup.close();
  popupPrimary.textContent = primary;
  popupForm.onsubmit = (event) => {
    event.preventDefault();
    if (field && popupInput.value.trim() === "") {
      popupInput.focus();
      return;
    }
    popup.close();
    onPrimary(popupInput.value.trim());
  };
  popup.showModal();
}

messageInput.addEventListener("keydown", (event) => {
  if (event.key !== "Enter") {
    return;
  }
  event.preventDefault();
  composer.requestSubmit();
});

composer.addEventListener("submit", (event) => {
  event.preventDefault();
  if (state.busy || caseWatch) {
    stopTask();
    return;
  }
  const report = messageInput.value.trim();
  if (report === "") {
    messageInput.focus();
    return;
  }
  messageInput.value = "";
  if (state.screen !== "chat") {
    setScreen("chat");
  }
  if (state.active && state.active.step === "review") {
    continueInvestigation(report);
    return;
  }
  startCase(report);
});

backButton.addEventListener("click", () => setScreen(state.returnScreen));
navChat.addEventListener("click", () => setScreen("chat"));
navCases.addEventListener("click", () => setScreen("cases"));
navHistory.addEventListener("click", () => setScreen("history"));
clearNotices.addEventListener("click", () => {
  state.notices = [];
  updateChrome();
  renderNotices();
});
navBell.addEventListener("click", () => {
  notices.hidden = !notices.hidden;
  if (!notices.hidden) {
    renderNotices();
  }
});
document.addEventListener("click", (event) => {
  if (event.target.closest("[data-stop]") && (state.busy || caseWatch)) {
    event.preventDefault();
    stopTask();
    return;
  }
  if (!notices.hidden && !event.target.closest(".bell-wrap")) {
    notices.hidden = true;
  }
});
function applyTheme(theme) {
  const choice = theme === "light" ? "light" : "dark";
  document.documentElement.dataset.theme = choice;
  try {
    localStorage.setItem(themeKey, choice);
  } catch (error) {
    // The switch still changes the current window when storage is blocked.
  }
  for (const button of themeSwitch.querySelectorAll("button")) {
    const active = button.dataset.themeChoice === choice;
    button.classList.toggle("active", active);
    button.setAttribute("aria-pressed", active ? "true" : "false");
  }
}

themeSwitch.addEventListener("click", (event) => {
  const button = event.target.closest("[data-theme-choice]");
  if (!button) {
    return;
  }
  applyTheme(button.dataset.themeChoice);
});
applyTheme(document.documentElement.dataset.theme || "dark");

function renderModelSwitch(payload) {
  modelState = payload;
  const models = payload.models || [];
  modelSwitch.replaceChildren();
  for (const item of models) {
    const option = document.createElement("option");
    option.value = item.id;
    const kind = item.kind === "live" ? "Live" : "Local";
    option.textContent = item.label;
    option.disabled = !item.configured && !item.active;
    option.title = item.configured ? `${item.model} · ${kind}` : `${item.label} is not configured`;
    modelSwitch.append(option);
  }
  const active = models.find((item) => item.active);
  if (active) {
    modelSwitch.value = active.id;
    const kind = active.kind === "live" ? "Live" : "Local";
    modelSwitch.title = active.configured ? `${active.model} · ${kind}` : `${active.label} is not configured`;
  }
  modelSwitch.disabled = state.busy || models.length === 0;
}

modelSwitch.addEventListener("change", () => {
  chooseModel(modelSwitch.value);
});

async function loadModelSwitch() {
  try {
    renderModelSwitch(await window.systemHelper.api("GET", "/model"));
  } catch (error) {
    modelSwitch.replaceChildren();
  }
}

async function chooseModel(id) {
  if (state.busy || (modelState && modelState.active === id)) {
    return;
  }
  try {
    renderModelSwitch(await window.systemHelper.api("POST", "/model", { model: id }));
  } catch (error) {
    if (modelState) {
      renderModelSwitch(modelState);
    }
    saveError(error);
  }
}

popupSecondary.addEventListener("click", () => popup.close());
window.systemHelper.onNotificationOpen((notice) => openNotice(notice));
try {
  state.cases = await window.systemHelper.api("GET", "/cases");
  state.notices = liveNotices(state.cases);
} catch (error) {
  state.messages.push({
    role: "assistant",
    text: "Cases could not be loaded from the database on this computer.",
  });
}
updateChrome();
renderNotices();
setScreen("chat");
loadModelSwitch();
})();

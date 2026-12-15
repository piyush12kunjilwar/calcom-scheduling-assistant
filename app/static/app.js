// Chat UI for the scheduling assistant. No framework, no build step.

const $ = (sel) => document.querySelector(sel);
const log = $("#log");
const input = $("#input");
const send = $("#send");
let sessionId = null;
let busy = false;

// --- tiny, safe markdown: escape first, then bold, links, bullet lists, paragraphs ---
function escapeHtml(s) {
  return s.replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
function inline(s) {
  return escapeHtml(s)
    .replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")
    .replace(/(https?:\/\/[^\s<]+)/g, '<a href="$1" target="_blank" rel="noopener">$1</a>');
}
function renderMarkdown(text) {
  const out = [];
  let list = null;
  for (const raw of text.split("\n")) {
    const line = raw.trimEnd();
    const item = line.match(/^\s*(?:[-*•]|\d+\.)\s+(.*)$/);
    if (item) {
      if (!list) { list = []; }
      list.push(`<li>${inline(item[1])}</li>`);
      continue;
    }
    if (list) { out.push(`<ul>${list.join("")}</ul>`); list = null; }
    if (line.trim()) out.push(`<p>${inline(line)}</p>`);
  }
  if (list) out.push(`<ul>${list.join("")}</ul>`);
  return out.join("");
}

// --- rendering ---
function scrollDown() { log.scrollTop = log.scrollHeight; }
function hideEmpty() { const e = $("#empty"); if (e) e.remove(); }

function addUser(text) {
  hideEmpty();
  const el = document.createElement("div");
  el.className = "msg user";
  el.textContent = text;
  log.appendChild(el);
  scrollDown();
}

function addTyping() {
  const el = document.createElement("div");
  el.className = "msg bot";
  el.innerHTML = '<div class="typing"><span></span><span></span><span></span></div>';
  log.appendChild(el);
  scrollDown();
  return el;
}

function cardRows(p) {
  return ["when", "with", "details"]
    .filter((k) => p[k])
    .map((k) => `<div class="row">${escapeHtml(p[k])}</div>`)
    .join("");
}

function proposalCard(p) {
  const card = document.createElement("div");
  card.className = "card";
  card.innerHTML = `<div class="t">${escapeHtml(p.title)}</div>${cardRows(p)}
    <div class="actions">
      <button class="primary small" data-act="confirm">Confirm</button>
      <button class="ghost small" data-act="dismiss">Not now</button>
    </div>`;
  card.querySelector('[data-act="confirm"]').onclick = () => act("confirm", p.action_id, card);
  card.querySelector('[data-act="dismiss"]').onclick = () => act("dismiss", p.action_id, card);
  return card;
}

function doneCard(p) {
  const card = document.createElement("div");
  card.className = "card done";
  const b = p.booking || {};
  const when = b.when || p.when;
  card.innerHTML = `<div class="t">${escapeHtml(p.title)}</div>
    <div class="row">${escapeHtml(when || "")}</div>
    <div class="state">Done in cal.com</div>`;
  return card;
}

function addBot(data, holder) {
  const el = holder || document.createElement("div");
  el.className = "msg bot";
  el.innerHTML = "";
  const bubble = document.createElement("div");
  bubble.className = "bubble";
  bubble.innerHTML = renderMarkdown(data.reply || "…");
  el.appendChild(bubble);
  for (const p of data.proposals || []) el.appendChild(proposalCard(p));
  for (const c of data.completed || []) el.appendChild(doneCard(c));
  if (data.trace && data.trace.length) {
    const t = document.createElement("div");
    t.className = "trace";
    t.textContent = [...new Set(data.trace)].join(" · ");
    el.appendChild(t);
  }
  if (data.error) {
    const e = document.createElement("div");
    e.className = "error";
    e.textContent = data.error;
    el.appendChild(e);
  }
  if (!holder) log.appendChild(el);
  scrollDown();
  if ((data.completed || []).length) loadUpcoming();
}

// --- network ---
async function post(path, body) {
  const res = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || `Request failed (${res.status})`);
  return data;
}

function setBusy(v) { busy = v; send.disabled = v; }

async function sendMessage(text) {
  if (busy || !text.trim()) return;
  addUser(text);
  input.value = "";
  autosize();
  setBusy(true);
  const holder = addTyping();
  try {
    const data = await post("/api/chat", { session_id: sessionId, message: text });
    sessionId = data.session_id;
    addBot(data, holder);
  } catch (err) {
    addBot({ reply: "Something went wrong talking to the server.", error: err.message }, holder);
  } finally {
    setBusy(false);
    input.focus();
  }
}

async function act(kind, actionId, card) {
  if (busy) return;
  setBusy(true);
  card.querySelectorAll("button").forEach((b) => (b.disabled = true));
  addUser(kind === "confirm" ? "Confirm" : "Not now");
  const holder = addTyping();
  try {
    const data = await post(`/api/${kind}`, { session_id: sessionId, action_id: actionId });
    card.classList.add("muted-card");
    card.querySelector(".actions").remove();
    addBot(data, holder);
  } catch (err) {
    card.querySelectorAll("button").forEach((b) => (b.disabled = false));
    addBot({ reply: "That didn't go through.", error: err.message }, holder);
  } finally {
    setBusy(false);
  }
}

async function loadUpcoming() {
  const ul = $("#upcoming");
  try {
    const res = await fetch("/api/upcoming");
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "error");
    ul.innerHTML = "";
    if (!data.bookings.length) { ul.innerHTML = '<li class="muted">Nothing booked.</li>'; return; }
    for (const b of data.bookings) {
      const li = document.createElement("li");
      const pending = b.status && b.status !== "accepted" ? `<span class="pill">${escapeHtml(b.status)}</span>` : "";
      li.innerHTML = `<div class="when">${escapeHtml(b.when)}${pending}</div>
        <div class="what">${escapeHtml(b.title || "")}</div>`;
      ul.appendChild(li);
    }
  } catch (err) {
    ul.innerHTML = `<li class="muted">Couldn't load bookings: ${escapeHtml(err.message)}</li>`;
  }
}

async function start() {
  try {
    const res = await fetch("/api/me");
    const me = await res.json();
    if (!res.ok) throw new Error(me.detail || "Could not connect");
    sessionId = me.session_id;
    $("#who").textContent = `${me.name || me.username} · ${me.time_zone}`;
  } catch (err) {
    $("#who").textContent = `Setup problem: ${err.message}`;
  }
  loadUpcoming();
}

// --- input handling ---
function autosize() { input.style.height = "auto"; input.style.height = Math.min(input.scrollHeight, 160) + "px"; }
input.addEventListener("input", autosize);
input.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); sendMessage(input.value); }
});
$("#composer").addEventListener("submit", (e) => { e.preventDefault(); sendMessage(input.value); });
$("#chips").addEventListener("click", (e) => { if (e.target.classList.contains("chip")) sendMessage(e.target.textContent); });
$("#refresh").addEventListener("click", loadUpcoming);
$("#new-chat").addEventListener("click", () => location.reload());

start();

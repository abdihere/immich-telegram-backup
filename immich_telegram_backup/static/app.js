"use strict";
const $ = id => document.getElementById(id);
const icons = {
  cloud: "M7 18H6a5 5 0 0 1-1-10 7 7 0 0 1 13 1 4.5 4.5 0 0 1 0 9h-1M12 21V11m-4 4 4-4 4 4",
  layers: "M2 7l10-5 10 5-10 5zM2 12l10 5 10-5M2 17l10 5 10-5",
  image: "M3 3h18v18H3zM3 17l5-5 5 5 4-4 4 4M15 8a2 2 0 1 0 .01 0",
  drive: "M2 14h20v6H2zM2 14l4-10h12l4 10M6 17h.1M10 17h.1",
  shield: "M12 2 3 6v5q0 7 9 11 9-4 9-11V6zM8 12l3 3 5-6",
  clock: "M12 2a10 10 0 1 0 .01 0M12 6v6l4 2",
  heart: "M3 12C-2 3 8 0 12 6c4-6 14-3 9 6l-9 10zM4 13h5l2-4 3 7 2-3h4"
};
for (const el of document.querySelectorAll("[data-icon]")) {
  el.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" stroke-linecap="round" aria-hidden="true"><path d="'+icons[el.dataset.icon]+'"/></svg>';
}
let state, sending = false, sequence = 0;
const bytes = n => {
  let unit = 0;
  while (n >= 1024 && unit < 4) { n /= 1024; unit++; }
  return n.toFixed(unit ? 1 : 0) + " " + ["B","KiB","MiB","GiB","TiB"][unit];
};
const date = (value, time = false) => new Date(value).toLocaleString(undefined,
  {month:"short",day:"numeric", ...(time ? {year:"numeric",hour:"2-digit",minute:"2-digit"} : {})});
const text = (id, value) => { $(id).textContent = value; };
function tag(el, label, style) {
  el.className = "tag " + style;
  el.textContent = label;
}
function render() {
  const route = location.hash.slice(1);
  const page = ["snapshots","recovery","activity"].includes(route) ? route : "overview";
  for (const a of document.querySelectorAll("nav a")) {
    a.classList.toggle("selected", a.hash === "#"+page);
    if (a.hash === "#"+page) text("heading", a.textContent);
  }
  for (const id of ["overview","snapshots","recovery","activity","tools"]) {
    $(id).hidden = !(id === page || page === "overview" && ["snapshots","tools"].includes(id)
      || id === "tools" && page === "recovery");
  }
  $("all").hidden = page !== "overview";
  text("tableTitle", page === "overview" ? "Recent snapshots" : "Snapshot history");
  const s = state;
  if (!s) return;
  const latest = s.snapshots.find(row => row.status === "complete");
  const unfinished = s.snapshots.some(row => row.status !== "complete");
  const flagged = s.snapshots.some(row => row.flagged);
  const p = s.progress;
  const paused = s.paused && (p || !s.busy);
  const percent = p && p.bytes ? Math.floor(100*p.done_bytes/p.bytes) : 0;
  tag($("connection"), s.connected ? "Service online" : "Connecting", s.connected ? "good" : "");
  text("label", s.queued ? s.queued.toUpperCase()+" QUEUED" : "BACKUP STATUS");
  const job = {scan:"Library scan",heal:"Repair",verify:"Verification",backup:"Backup",
    prune:"Pruning",restore:"Restore",upload:"Upload",snapshot:"Snapshot"}[s.job] || "Job";
  text("headline", paused ? "Uploads paused" : p ? "Uploading · "+percent+"%" :
    s.busy ? job+" in progress" : s.queued ? "Waiting to start" : flagged ? "Review flagged snapshots" :
    unfinished ? "Upload unfinished" : !latest ? "No backups yet" :
    latest.warnings ? "Backup completed with warnings" : "Backup complete");
  $("meter").hidden = !p;
  $("meter").value = percent/100;
  text("details", p ? p.done_files.toLocaleString()+" of "+p.files.toLocaleString()+" files · "+
    bytes(p.speed)+"/s"+(p.left ? " · "+Math.ceil(p.left/60)+" min left" : "") :
    s.queued ? (s.queued === "upload" ? "Waiting for the library." : "Waiting for Immich and the library.") :
    latest ? "Latest complete snapshot #"+latest.id+" · "+date(latest.created,true) :
    "Start a backup to protect your Immich library.");
  const transfer = $("transfer");
  transfer.hidden = !(p || s.paused || unfinished);
  transfer.dataset.action = s.paused ? "resume" : p ? "pause" : "upload";
  transfer.textContent = s.paused ? "Resume uploads" : p ? "Pause upload" : "Continue upload";
  text("count", s.snapshots.length.toLocaleString());
  text("files", latest ? latest.files.toLocaleString() : "—");
  text("size", latest ? bytes(latest.bytes) : "—");
  text("verified", s.verified ? date(s.verified) : "Never");
  text("health", "Immich "+(s.online == null ? "checking" : s.online ? "online" : "unreachable"));
  text("mode", s.snapshots.length ? s.encrypted ? "Encrypted media" : "Plain media" : "");
  text("log", s.logs.join("\n") || "Waiting for service activity…");
  text("result", s.result || (s.busy ? job+" in progress…" : ""));
  $("readonly").hidden = s.healEnabled;
  document.querySelector('[data-action="heal"]').hidden = !s.healToken;
  $("empty").hidden = !!s.snapshots.length;
  document.querySelector('[data-action="restore_latest"]').hidden = s.localIndex;
  const rows = page === "overview" ? s.snapshots.slice(0,5) : s.snapshots;
  const key = JSON.stringify(rows);
  if ($("rows").rendered !== key) {
    $("rows").replaceChildren();
    $("rows").rendered = key;
    for (const row of rows) {
      const tr = $("rows").insertRow();
      for (const value of ["#"+row.id,date(row.created,true),row.files.toLocaleString(),bytes(row.bytes)]) {
        tr.insertCell().textContent = value;
      }
      const badge = document.createElement("span");
      const warning = row.flagged || row.warnings;
      tag(badge, row.flagged ? "Flagged" : warning ? "Warnings" : row.status[0].toUpperCase()+row.status.slice(1),
          warning ? "warn" : row.status === "complete" ? "good" : "");
      tr.insertCell().append(badge);
      const actions = tr.insertCell();
      for (const action of [row.flagged ? "confirm" : warning && "warnings", row.status === "complete" && "restore"]) {
        if (!action) continue;
        const button = document.createElement("button");
        button.dataset.action = action;
        button.dataset.id = row.id;
        button.textContent = action === "restore" ? "Restore" : "Review";
        actions.append(button);
      }
    }
  }
  for (const b of document.querySelectorAll("button[data-action]")) {
    b.disabled = sending || !s.connected || (s.busy && !["pause","resume","warnings"].includes(b.dataset.action))
      || (!!s.queued && ["backup","upload"].includes(b.dataset.action));
  }
}
async function request(data) {
  const response = await fetch("/api", {headers:{"X-Backup":"dashboard","Content-Type":"application/json"},
    method:data ? "POST" : "GET",body:JSON.stringify(data)});
  const result = await response.json();
  if (!response.ok) throw Error(result.message || "Dashboard unavailable");
  return result;
}
function notice(message) {
  $("notice").hidden = !message;
  text("notice", message);
}
async function refresh() {
  const id = ++sequence;
  try {
    const next = await request();
    if (id !== sequence) return;
    if (!state || state.finished !== next.finished || state.queued && !next.queued) {
      notice(next.busy ? "" : next.last);
    }
    state = next;
    render();
  } catch (error) {
    tag($("connection"), "Disconnected","warn");
    notice(error.message);
    state = null;
  }
}
function ask(title, explanation, action) {
  const dialog = document.querySelector("dialog");
  text("question",title);
  text("explain",explanation);
  $("ok").hidden = !action;
  text("ok",action);
  dialog.returnValue = "";
  dialog.showModal();
  return new Promise(resolve => { dialog.onclose = () => resolve(dialog.returnValue === "ok"); });
}
document.addEventListener("click", async event => {
  const button = event.target.closest("[data-action]");
  if (!button || sending || !state) return;
  const action = button.dataset.action;
  const snapshot = Number(button.dataset.id);
  const row = state.snapshots.find(item => item.id === snapshot);
  sending = true;
  render();
  try {
    if (action === "warnings") return await ask("Snapshot warnings",row.warnings);
    if (action === "confirm" && !await ask("Allow pruning after #"+snapshot+"?",row.flagged,"Confirm")) return;
    if (action === "restore" && !await ask("Restore snapshot #"+snapshot+"?",
        "Download "+bytes(row.bytes)+" and the database dump to a new folder under STATE_DIR.","Restore")) return;
    if (action === "restore_latest" && !await ask("Restore from Telegram?",
        "Download the newest complete snapshot in the pinned index into a new folder under STATE_DIR. Make sure the entire library fits.","Restore")) return;
    let data = {action,snapshot};
    if (action === "preview") {
      const preview = await request(data);
      if (!await ask("Retention preview",preview.message,preview.token && "Prune now")) return;
      data = {action:"prune",token:preview.token};
    }
    if (action === "heal") {
      data.token = state.healToken;
      if (!await ask("Apply these repairs?",state.result,"Repair files")) return;
    }
    const result = await request(data);
    notice(result.message);
    if (["restore","restore_latest","scan","heal"].includes(action)) location.hash = "recovery";
  } catch (error) { notice(error.message); }
  finally { sending = false; await refresh(); }
});
window.onhashchange = () => { render(); window.scrollTo(0,0); };
render();
refresh();
setInterval(() => { if (!document.hidden && !sending) refresh(); },3000);

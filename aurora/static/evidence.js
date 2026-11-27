"use strict";
const $ = id => document.getElementById(id);

async function api(path, body, method) {
  try {
    const r = await fetch(path, {method: method || (body !== undefined ? "POST" : "GET"),
      headers: {"Content-Type": "application/json"},
      body: body !== undefined ? JSON.stringify(body) : undefined});
    return await r.json();
  } catch (e) { return {ok: false, error: "Cannot reach the AURORA server"}; }
}

function toast(text, cls) {
  if (!text) return;
  const box = $("toasts"); if (!box) return;
  const el = document.createElement("div");
  el.className = "toast " + (cls || "");
  const s = document.createElement("span"); s.textContent = text;
  el.append(s); box.append(el);
  while (box.children.length > 3) box.firstChild.remove();
  setTimeout(() => { el.classList.add("out"); setTimeout(() => el.remove(), 320); }, 4200);
}

function human(bytes) {
  if (bytes > 1073741824) return (bytes / 1073741824).toFixed(2) + " GB";
  if (bytes > 1048576) return (bytes / 1048576).toFixed(1) + " MB";
  if (bytes > 1024) return (bytes / 1024).toFixed(0) + " KB";
  return bytes + " B";
}

const CAT_NAME = {human_detections: "Human detection", firearm_detections: "Potential firearm",
  system_alerts: "System alert", event_clips: "Clip", "": "Legacy"};

async function loadSummary() {
  const s = await api("/api/evidence/summary");
  if (!s || s.count == null) return;
  $("evTotal").textContent = s.count;
  $("evSize").textContent = human(s.bytes);
  $("evAge").textContent = s.retention_days ? s.retention_days + " d" : "keep";
  $("evDb").textContent = s.db_available ? "SQLite" : "file scan";
  $("evDir").textContent = "Evidence folder: " + s.dir + (s.db_error ? " · " + s.db_error : "");
  const cats = s.by_category || {};
  const box = $("evCats"); box.innerHTML = "";
  Object.keys(CAT_NAME).forEach(k => {
    if (!cats[k]) return;
    const d = document.createElement("div");
    const b = document.createElement("b"); b.textContent = cats[k];
    const sp = document.createElement("span"); sp.textContent = CAT_NAME[k];
    d.append(b, sp); box.append(d);
  });
  if (!box.children.length) {
    const p = document.createElement("span"); p.className = "dim";
    p.textContent = "no evidence captured yet"; box.append(p);
  }
}

async function loadList() {
  const cat = $("evFilterCat").value;
  const days = $("evFilterDays").value;
  const grid = $("evGrid");
  grid.innerHTML = '<p class="dim">loading…</p>';
  let items = await api("/api/evidence" + (cat ? "?category=" + encodeURIComponent(cat) : ""));
  if (!Array.isArray(items)) items = [];
  if (days) {
    const cutoff = Date.now() / 1000 - Number(days) * 86400;
    items = items.filter(x => (x.mtime || 0) >= cutoff);
  }
  grid.innerHTML = "";
  if (!items.length) {
    grid.innerHTML = '<p class="dim">no captures match this filter</p>';
    return;
  }
  items.slice(0, 240).forEach(item => {
    const card = document.createElement("figure");
    card.className = "evcard";
    const isImage = /\.(jpe?g|png)$/i.test(item.name);
    const isVideo = /\.(mp4|avi|mov|mkv|webm)$/i.test(item.name);
    let media;
    if (isImage) {
      media = document.createElement("a");
      media.href = item.url; media.target = "_blank"; media.rel = "noopener";
      const img = document.createElement("img");
      img.src = item.url; img.loading = "lazy"; img.alt = item.name;
      media.append(img);
    } else {
      media = document.createElement("div");
      media.className = "evfile";
      media.textContent = isVideo ? "▶ VIDEO" : "FILE";
    }
    const cap = document.createElement("figcaption");
    const catName = document.createElement("b");
    catName.textContent = CAT_NAME[item.category || ""] || item.category || "Capture";
    const meta = document.createElement("small");
    const when = item.mtime ? new Date(item.mtime * 1000).toLocaleString() : "—";
    meta.textContent = when + " · " + human(item.size);
    const links = document.createElement("div");
    links.className = "evlinks";
    const open = document.createElement("a");
    open.href = item.url; open.target = "_blank"; open.rel = "noopener"; open.textContent = "Open";
    const dl = document.createElement("a");
    dl.href = item.url; dl.download = item.name; dl.textContent = "Export";
    links.append(open, dl);
    cap.append(catName, meta, links);
    card.append(media, cap);
    grid.append(card);
  });
}

function tick() {
  const d = new Date();
  $("clock").textContent = d.toLocaleTimeString();
}

$("btnEvRefresh").onclick = () => { loadSummary(); loadList(); };
$("evFilterCat").onchange = loadList;
$("evFilterDays").onchange = loadList;
setInterval(tick, 1000); tick();
loadSummary(); loadList();

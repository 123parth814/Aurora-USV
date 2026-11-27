"use strict";
const $ = id => document.getElementById(id);
let lastEv = 0, curTab = null, lastStatus = null, confTimer = null, draggingConf = false;
let sensTimer = null, draggingSens = false;
let prevPersons = 0, alarmOn = true;
let gunAt = 0, detAt = 0, recAt = 0, feedTries = 0, pollTimer = null, evTimer = null, titleTimer = null;
let tlFilter = "", tlTimer = null, sonarZoneSeen = "";
const seenText = {};

/* ---------------- sonar / device cards / timeline ---------------- */
const ZONE_CLASS = {NORMAL: "ok", CAUTION: "warn", WARNING: "warn", CRITICAL: "bad", UNKNOWN: "dim"};
const STATUS_CLASS = {ONLINE: "ok", STALE: "warn", OFFLINE: "bad", DISABLED: "dim",
  WAITING_FOR_ADDRESS: "warn", STARTING: "warn"};
const TYPE_LABEL = {detect: "HUMAN DETECTED", gun: "POTENTIAL FIREARM", firearm: "POTENTIAL FIREARM",
  aim: "OBJECT DETECTED", sonar: "SONAR", error: "SYSTEM", critical: "SYSTEM", connect: "DEVICE",
  system: "SYSTEM", startup: "SYSTEM", clear: "CLEAR", warn: "WARNING"};

function timeAgo(sec) {
  if (sec == null) return "—";
  if (sec < 2) return "just now";
  if (sec < 60) return Math.round(sec) + " s ago";
  if (sec < 3600) return Math.round(sec / 60) + " min ago";
  return Math.round(sec / 3600) + " h ago";
}

function drawSonarChart(history, th) {
  const c = $("sonChart"); if (!c) return;
  const dpr = window.devicePixelRatio || 1;
  const w = c.clientWidth || 280, h = 96;
  if (c.width !== Math.round(w * dpr) || c.height !== Math.round(h * dpr)) {
    c.width = Math.round(w * dpr); c.height = Math.round(h * dpr);
  }
  const ctx = c.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);
  const pts = (history || []).slice(-140);
  const caution = th.caution_cm || 200, warn = th.warn_cm || 100, crit = th.critical_cm || 50;
  const maxCm = Math.max(caution * 1.4, ...pts.map(p => p.cm), 100);
  const pad = 5;
  const x = i => pad + (w - pad * 2) * (pts.length <= 1 ? 1 : i / (pts.length - 1));
  const y = cm => h - pad - (h - pad * 2) * Math.min(1, cm / maxCm);
  const line = (cm, col) => { ctx.strokeStyle = col; ctx.setLineDash([3, 3]); ctx.beginPath();
    ctx.moveTo(0, y(cm)); ctx.lineTo(w, y(cm)); ctx.stroke(); ctx.setLineDash([]); };
  line(crit, "rgba(229,101,91,.55)");
  line(warn, "rgba(240,169,59,.5)");
  line(caution, "rgba(120,160,220,.35)");
  if (pts.length < 2) return;
  ctx.beginPath();
  pts.forEach((p, i) => i ? ctx.lineTo(x(i), y(p.cm)) : ctx.moveTo(x(i), y(p.cm)));
  ctx.strokeStyle = "#3d8bff"; ctx.lineWidth = 1.8; ctx.stroke();
  ctx.lineTo(x(pts.length - 1), h); ctx.lineTo(x(0), h); ctx.closePath();
  ctx.fillStyle = "rgba(61,139,255,.12)"; ctx.fill();
}

function renderSonar(sn) {
  if (!sn) return;
  const th = sn.thresholds || {};
  const cm = sn.distance_cm;
  const st = sn.status || "OFFLINE";
  const zone = sn.zone || "UNKNOWN";
  $("sonMode").textContent = sn.mode === "demo" ? "DEMO" : sn.mode === "off" ? "OFF" : "LIVE";
  $("sonMode").className = "chipmini " + (sn.simulated ? "warn" : sn.mode === "live" ? "ok" : "dim");
  $("sonDemo").classList.toggle("hidden", !sn.simulated);
  setText("sonCm", cm == null ? "--" : Number(cm).toFixed(0));
  setText("sonZone", cm == null ? "NO DATA" : (sn.stale ? zone + " · STALE" : zone));
  $("sonZone").className = ZONE_CLASS[zone] || "dim";
  setText("sonHealth", st);
  $("sonHealth").className = STATUS_CLASS[st] || "dim";
  setText("sonLast", sn.last_ok ? sn.last_ok.slice(11) + " · " + timeAgo(sn.last_ok_age_s) : "no data yet");
  setText("sonLatency", sn.latency_ms == null ? "—" : Number(sn.latency_ms).toFixed(0) + " ms");
  setText("sonSamples", sn.samples || 0);
  setText("thCrit", th.critical_cm != null ? th.critical_cm : "—");
  setText("thWarn", th.warn_cm != null ? th.warn_cm : "—");
  setText("thCau", th.caution_cm != null ? th.caution_cm : "—");
  const maxCm = Math.max((th.caution_cm || 200) * 1.4, 100);
  const frac = cm == null ? 0 : Math.max(0, Math.min(1, cm / maxCm));
  const arc = $("gaugeArc");
  if (arc) {
    arc.setAttribute("stroke-dasharray", (frac * 100).toFixed(1) + " 100");
    arc.setAttribute("class", "gauge-arc z-" + zone.toLowerCase());
  }
  // A last known reading may stay on screen, but it must look stale when no
  // fresh sample is arriving (offline, waiting for an address, disabled).
  const stale = !!sn.stale;
  $("sonCm").classList.toggle("stale", stale);
  if (arc) arc.classList.toggle("stale", stale);
  const err = $("sonError");
  err.classList.toggle("hidden", !sn.error || sn.mode === "off");
  err.textContent = sn.error ? "Sensor: " + sn.error : "";
  drawSonarChart(sn.history, th);
  if (sn.simulated) sonarZoneSeen = zone;
}

function renderDevices(s) {
  const cam = s.camera || {}, son = s.sonar || {}, sys = s.system || {};
  const camOn = !!cam.online;
  setText("camState", cam.configured ? (camOn ? "ONLINE" : (cam.state || "OFFLINE").toUpperCase()) : "NOT CONFIGURED");
  $("camState").className = camOn ? "ok" : cam.configured ? "bad" : "dim";
  $("camDot").className = "dot " + (camOn ? "on" : "off");
  setText("camIp", cam.ip || cam.host || "not configured");
  setText("camStream", camOn ? "receiving" : (cam.error ? "error" : "idle"));
  setText("camRes", cam.resolution || "—");
  setText("camFps", Number(cam.fps || 0).toFixed(1));
  setText("camBeat", cam.last_frame ? timeAgo(cam.last_frame_age_s) : "—");

  const sonOn = (son.status === "ONLINE");
  setText("sonState", son.status || "OFFLINE");
  $("sonState").className = STATUS_CLASS[son.status] || "dim";
  $("sonDot").className = "dot " + (sonOn ? (son.simulated ? "demo" : "on") : "off");
  setText("sonIp", son.ip || son.host || "not configured");
  setText("sonDevCm", son.distance_cm == null ? "—" : Number(son.distance_cm).toFixed(0) + " cm");
  setText("sonBeat", son.last_ok ? timeAgo(son.last_ok_age_s) : "—");

  const m = s.model || {};
  const aiReady = m.state === "ready" && s.ai_active;
  setText("aiState", s.detect_enabled ? (m.state === "ready" ? (aiReady ? "ACTIVE" : "STANDBY") : (m.state || "idle").toUpperCase()) : "DISABLED");
  $("aiState").className = aiReady ? "ok" : m.state === "error" ? "bad" : "warn";
  $("aiDot").className = "dot " + (m.state === "ready" ? "on" : m.state === "error" ? "off" : "warn");
  setText("aiModel", "YOLO11n" + (s.firearm && s.firearm.state === "ready" ? " + firearm" : ""));
  setText("aiFps", Number(s.fps || 0).toFixed(1) + " fps");
  setText("aiMs", s.inference_ms ? Number(s.inference_ms).toFixed(0) + " ms" : "—");
  const gpu = sys.gpu && sys.gpu !== "CPU only" ? sys.gpu : null;
  setText("aiCompute", gpu ? gpu : (sys.cpu_percent != null ? "CPU " + sys.cpu_percent + "%" : "CPU"));
  setText("devCount", (s.devices_online || 0) + "/3 ONLINE");
}

async function pollEvidenceSummary() {
  const sm = await api("/api/evidence/summary");
  if (!sm || sm.count == null) return;
  setText("evTotal", sm.count);
  setText("evSize", (sm.bytes / 1048576).toFixed(1) + " MB");
  setText("evAge", sm.retention_days + " d");
  const box = $("evCats"); if (!box) return;
  const cats = sm.by_category || {};
  const names = {human_detections: "Human", firearm_detections: "Firearm", system_alerts: "Alerts",
    event_clips: "Clips", legacy: "Legacy"};
  box.innerHTML = "";
  Object.keys(names).forEach(k => {
    if (!cats[k]) return;
    const d = document.createElement("div");
    const b = document.createElement("b"); b.textContent = cats[k];
    const sp = document.createElement("span"); sp.textContent = names[k];
    d.append(b, sp); box.append(d);
  });
  if (!box.children.length) { const p = document.createElement("span"); p.className = "dim"; p.textContent = "no captures yet"; box.append(p); }
}

function renderTimeline(rows) {
  const body = $("tlBody"); if (!body) return;
  body.innerHTML = "";
  if (!rows || !rows.length) {
    const tr = document.createElement("tr");
    const td = document.createElement("td"); td.colSpan = 6; td.className = "dim";
    td.textContent = "no events recorded yet";
    tr.append(td); body.append(tr); return;
  }
  for (const e of rows) {
    const tr = document.createElement("tr"); tr.className = "sev-" + (e.severity || "normal");
    const cells = [
      (e.ts || "").replace("T", " ").slice(5, 19),
      TYPE_LABEL[e.type] || String(e.type || "").toUpperCase(),
      e.source || "—",
      (e.severity || "normal").toUpperCase(),
      e.description || "",
      e.confidence == null ? "—" : Number(e.confidence).toFixed(2),
    ];
    cells.forEach((text, i) => {
      const td = document.createElement("td");
      td.textContent = text;
      if (i === 4) td.className = "desc";
      tr.append(td);
    });
    body.append(tr);
  }
}

async function pollTimeline() {
  const q = "/api/timeline?limit=120" + (tlFilter ? "&severity=" + tlFilter : "");
  const r = await api(q);
  if (r && Array.isArray(r.events)) {
    renderTimeline(r.events);
    setText("tlState", r.store ? "SQLite history" : "database unavailable");
  } else {
    setText("tlState", "cannot load history");
  }
}

async function api(path, body, method) {
  try {
    const r = await fetch(path, {method: method || (body !== undefined ? "POST" : "GET"),
      headers: {"Content-Type": "application/json"}, body: body !== undefined ? JSON.stringify(body) : undefined});
    return await r.json();
  } catch (e) { return {ok: false, error: "Cannot reach Aurora server (is it still running?)"}; }
}
/* Every action answers where the user is looking, not inside a panel that may
   be scrolled away or hidden on another tab. */
let lastToast = {text: "", at: 0};
function toast(text, cls) {
  if (!text) return;
  const now = Date.now();
  if (text === lastToast.text && now - lastToast.at < 1200) return;
  lastToast = {text, at: now};
  const box = $("toasts"); if (!box) return;
  const el = document.createElement("div");
  el.className = "toast " + (cls || "");
  const s = document.createElement("span"); s.textContent = text;
  el.append(s); box.append(el);
  while (box.children.length > 3) box.firstChild.remove();
  setTimeout(() => { el.classList.add("out"); setTimeout(() => el.remove(), 320); }, 4200);
}
function msg(text, cls) { const m = $("srcMsg"); m.textContent = text || ""; m.className = "srcmsg " + (cls || ""); if (text) toast(text, cls); }
/* Only touch the DOM when a value actually changed: a poll that rewrites every
   node 1.4 times a second is what made the console feel heavy. */
function setText(id, value) {
  const s = String(value);
  if (seenText[id] === s) return;
  seenText[id] = s;
  const el = $(id); if (el) el.textContent = s;
}
function showTab(t) {
  curTab = t;
  document.querySelectorAll(".tab").forEach(b => b.classList.toggle("on", b.dataset.t === t));
  document.querySelectorAll(".tabbody").forEach(b => b.classList.toggle("hidden", b.dataset.b !== t));
  if (t === "file") loadVideos();
}
document.querySelectorAll(".tab").forEach(b => b.onclick = () => showTab(b.dataset.t));

const STATE_TXT = {connected: ["CONNECTED", "ok"], connecting: ["CONNECTING…", "warn"], reconnecting: ["RECONNECTING…", "warn"],
  error: ["DISCONNECTED", "bad"], stopped: ["STOPPED", "dim"], ended: ["PLAYBACK ENDED", "warn"]};

/* ---------------- alert presentation ----------------
   The dashboard shows the server's ALERT state, never its raw per-frame
   detection: detection is deliberately jumpy, a notification is not. The
   looping klaxon is reconciled from the current level on every render instead
   of being fired on an edge, so a missed poll, a hidden tab or a dropped SSE
   event can no longer leave the siren running after the alert cleared. */
const ALERT_UI = {
  aim: {title: "ARM POINTED AT CAMERA", sub: "verify visually · heuristic, not weapon recognition"},
  gun: {title: "POSSIBLE WEAPON AIMED AT CAMERA", sub: "heuristic verdict · YOLO11n has no firearm class"},
};
let alertLevel = "none", alertSeenAt = 0;

function setBodyThreat(level) {
  document.body.classList.toggle("state-gun", level === "gun");
  document.body.classList.toggle("state-aim", level === "aim");
}

function applyAlert(a) {
  const level = (a && ALERT_UI[a.level]) ? a.level : "none";
  const ui = ALERT_UI[level];
  // An acknowledged alert stays visible on the video border and the threat
  // panel, but the side notification and the siren go quiet until the level
  // changes. That is what the operator asked for by pressing Acknowledge.
  const acked = !!(a && a.acknowledged);

  const note = $("alertNote");
  note.classList.toggle("hidden", !ui || acked);
  note.classList.toggle("aim", level === "aim");
  note.classList.toggle("gun", level === "gun");
  if (ui) {
    $("alertTitle").textContent = ui.title;
    $("alertSub").textContent = ui.sub + (a.since ? " · since " + a.since : "") +
      (acked ? " · acknowledged" : "");
  }
  if ($("btnAck")) $("btnAck").classList.toggle("hidden", !ui || acked);

  const tw = $("threatState");
  tw.className = "threat-state " + (level === "none" ? "clear" : level);
  tw.querySelector("span").textContent = ui ? ui.title : "SECURE — no pointing detected";
  $("threatBadge").classList.toggle("hidden", level !== "gun");
  setBodyThreat(level);

  // one-shot beeps answer a real state change; the loop answers the level
  if (level !== alertLevel && level === "aim" && alarmOn && !acked) AuroraSound.warn();
  if (level === "gun" && alarmOn && !acked) AuroraSound.startAlarm(); else AuroraSound.stopAlarm();

  if (level !== "none") alertSeenAt = Date.now();
  alertLevel = level;
  setTitle(acked ? "none" : level);
}

/* Aurora clears an alarm when its own evidence runs out. If we cannot hear
   from it at all - it exited, the tab slept, the stream hung - a siren would
   otherwise go on describing something nobody saw any more. */
function alertWatchdog() {
  if (alertLevel === "none") return;
  if (Date.now() - alertSeenAt > 6000) {
    applyAlert(null);
    toast("Alert reset: no status from Aurora", "warn");
  }
}

/* ---------------- gun tuning readout ---------------- */
const SENS_WORD = v => (v < 0.34 ? "strict" : v > 0.67 ? "high" : "balanced");

function renderSignature(s) {
  const sig = s.signature, tune = s.tune || {};
  const v = sig ? Math.max(0, Math.min(1, sig.score || 0)) : 0;
  const thr = tune.gun_min != null ? tune.gun_min : 0.56;
  $("sigFill").style.width = (v * 100).toFixed(1) + "%";
  $("sigThr").style.left = (thr * 100).toFixed(1) + "%";
  const bar = $("sigFill").parentElement;
  bar.classList.toggle("hot", s.gun_detect && v >= thr);
  bar.classList.toggle("warm", s.gun_detect && v < thr && v > 0);
  $("sigTxt").textContent = !s.gun_detect ? "gun detection is off"
    : !sig ? "no arm aimed at the camera"
    : "signature " + v.toFixed(2) + " / needs " + thr.toFixed(2);
  const bits = [];
  if (sig) {
    if (sig.veto) bits.push(sig.veto);
    else if (sig.score > 0) {
      bits.push(sig.kind || "mass");
      bits.push("contrast " + (sig.darkness || 0).toFixed(2));
      bits.push("edge " + (sig.edge || 0).toFixed(2));
      if (sig.skin_above != null) bits.push("skin " + Math.min(sig.skin_above, sig.skin_below).toFixed(2));
      if (sig.gate != null && sig.gate < 0.8) bits.push("soft shadow");
    } else if (sig.reason) bits.push(sig.reason);
  }
  $("sigWhy").textContent = bits.join(" · ");
}

function renderEvidence(s) {
  const e = s.evidence || {};
  if (Date.now() - recAt > 1200) $("recOn").checked = !!e.enabled;
  $("evLine").classList.toggle("hidden", !e.count);
  $("evCount").textContent = e.count + " capture" + (e.count === 1 ? "" : "s");
  if (e.last) {
    const a = $("evLink");
    a.href = e.last_url || ("/evidence/" + e.last + ".jpg");
    a.title = e.last + (e.clip_ready ? " — photo and clip on disk" : " — clip is still being written");
    a.textContent = e.last + (e.clip_ready ? " · photo + clip" : " · writing clip…");
  }
}

/* ---------------- main render ---------------- */
function render(s) {
  lastStatus = s;
  // Alert first: the siren and the notification must settle before anything
  // else can throw, and before a heavy panel rebuild.
  applyAlert(s.alert);
  const mb = $("modeBadge");
  mb.textContent = s.mode;
  mb.className = "badge " + (s.mode === "LIVE" ? "live" : s.mode.startsWith("PLAYBACK") ? "play" : "nosrc");

  const src = s.source, st = STATE_TXT[src.state] || [src.state, "dim"];
  const hasSrc = src.type !== "none";
  $("stCam").textContent = hasSrc ? st[0] : "NO SOURCE";
  $("stCam").className = hasSrc ? st[1] : "dim";
  const nm = {webcam: "Webcam " + src.value, stream: src.value, file: src.value.split(/[\\/]/).pop()}[src.type] || "—";
  $("stCamSub").textContent = nm;
  $("hudState").textContent = (hasSrc ? s.mode + " · " + st[0] : "NO CAMERA CONNECTED");

  const m = s.model;
  const mtxt = {ready: ["LOADED", "ok"], loading: ["LOADING…", "warn"], downloading: ["DOWNLOADING…", "warn"], error: ["FAILED", "bad"], idle: ["NOT LOADED", "dim"]}[m.state];
  $("stModel").textContent = s.ai_active ? "ACTIVE" : mtxt[0];
  $("stModel").className = s.ai_active ? "ok" : mtxt[1];
  $("stModelSub").textContent = m.state === "downloading" ? Math.round(m.progress * 100) + "% – " + m.message
    : (m.state === "ready" ? (s.detect_enabled ? "YOLO11n · CPU" : "detection switched off") : m.message);

  const p = s.pose || {state: "idle", message: ""};
  const fa = s.firearm || {};
  if (fa.enabled) {
    const ftxt = {ready: ["READY", "ok"], loading: ["LOADING…", "warn"],
      unavailable: ["UNAVAILABLE", "warn"], error: ["ERROR", "bad"], idle: ["OFF", "dim"]}[fa.state]
      || ["—", "dim"];
    $("stGun").textContent = ftxt[0];
    $("stGun").className = ftxt[1];
    $("stGunSub").textContent = (fa.model_name ? fa.model_name + " · " : "") + (fa.message || "");
  } else {
    const ptxt = {ready: ["READY", "ok"], loading: ["LOADING…", "warn"], downloading: ["FETCHING…", "warn"],
      error: ["UNAVAILABLE", "warn"], idle: ["standby", "dim"]}[p.state] || ["", ""];
    $("stGun").textContent = s.gun_detect ? ptxt[0] : "OFF";
    $("stGun").className = s.gun_detect ? ptxt[1] : "dim";
    $("stGunSub").textContent = s.gun_detect
      ? (p.state === "ready" ? "pose heuristic · not a weapon detector" : p.message)
      : "enable it in Threat monitor";
  }
  if (Date.now() - gunAt > 1200) $("gunOn").checked = !!s.gun_detect;

  setText("stPersons", s.persons);
  $("hudPersons").textContent = s.persons + (s.persons === 1 ? " person" : " persons");
  setText("stBest", s.persons ? "best " + s.best_confidence.toFixed(2) : "");
  setText("stFps", s.fps.toFixed(1));
  setText("stMs", s.inference_ms ? s.inference_ms.toFixed(0) + " ms detect" : "");
  const pm = s.pose_ms || 0;
  setText("stPose", pm ? pm.toFixed(0) + " ms" : "—");
  setText("stPoseSub", s.gun_detect
    ? (pm ? "pose · off the video path" : "starting…")
    : "disabled");
  setText("stLast", s.last_detection || "none yet");
  setText("clock", s.server_time);
  $("date").textContent = new Date().toLocaleDateString(undefined,
    {day: "2-digit", month: "short", year: "numeric"});

  // DEMO MODE + AI-annotated/original + device + sonar panels
  $("demoBadge").classList.toggle("hidden", !s.demo_mode);
  $("btnDemo").classList.toggle("on", !!s.demo_mode);
  $("btnDemo").textContent = s.demo_mode ? "DEMO ON" : "DEMO";
  $("aiViewLbl").textContent = s.overlay ? "AI VIEW" : "ORIGINAL";
  $("btnAiView").classList.toggle("on", !!s.overlay);
  if (!$("camHost").value && s.camera && s.camera.host && document.activeElement !== $("camHost")) $("camHost").value = s.camera.host;
  if (s.camera && s.camera.port && document.activeElement !== $("camPort")) $("camPort").value = s.camera.port;
  if (s.camera) $("camUrlHint").textContent = s.camera.stream_url || "http://CAMERA_IP:81/stream";
  renderDevices(s);
  renderSonar(s.sonar);

  // rotation
  $("rotBadge").textContent = "ROT " + s.rotation + "°";
  $("rotLbl").textContent = "ROTATE " + s.rotation + "°";

  if (!draggingConf) { $("conf").value = s.confidence; $("confVal").textContent = s.confidence.toFixed(2); }
  if (!draggingSens) {
    const v = s.gun_sensitivity != null ? s.gun_sensitivity : 0.45;
    $("sens").value = v; $("sensLbl").textContent = SENS_WORD(v);
    const t = s.tune || {};
    $("sensDetail").textContent = t.gun_min != null
      ? "signature ≥ " + t.gun_min.toFixed(2) + " · " + t.confirm_passes + " pass" + (t.confirm_passes === 1 ? "" : "es") : "";
    document.querySelectorAll(".preset").forEach(b =>
      b.classList.toggle("on", Math.abs(+b.dataset.sens - v) < 0.09));
  }
  renderSignature(s);
  renderEvidence(s);
  if (Date.now() - detAt > 1200) $("detOn").checked = s.detect_enabled;
  if (!$("piUrl").value && s.last_pi_url && document.activeElement !== $("piUrl")) $("piUrl").value = s.last_pi_url;
  if (curTab === null) showTab(src.type === "stream" ? (s.camera && s.camera.configured ? "esp32" : "stream")
    : src.type === "file" ? "file" : "webcam");

  $("btnStart").disabled = s.running || !hasSrc;
  $("btnStop").disabled = !s.running;
  $("btnReconnect").disabled = !hasSrc;

  // soft sonar ping the first moment a person shows up
  if (alarmOn && s.persons > 0 && prevPersons === 0 && alertLevel !== "gun") AuroraSound.ping();
  prevPersons = s.persons;

  // banner (rebuilt only when its content changes: the old code replaced the
  // Retry button on every 700 ms poll, which stole focus and flickered)
  const b = $("banner"); let text = "", bad = false;
  if (m.state === "error") { text = m.message + "  –  the dashboard still works; fix the cause and press Retry model."; bad = true; }
  else if (src.error && src.state !== "connected") { text = "Source problem: " + src.error + (src.info ? " (" + src.info + ")" : ""); bad = src.state === "error"; }
  else if (s.auto_note && src.type !== "none") { text = s.auto_note; }
  const bkey = text + "|" + bad;
  if (b.dataset.key !== bkey) {
    b.dataset.key = bkey;
    b.textContent = text;
    b.className = "banner" + (bad ? " bad" : "") + (text ? "" : " hidden");
    if (m.state === "error") {
      b.append(" "); const r = document.createElement("button");
      r.className = "btn"; r.style.cssText = "flex:none;margin-left:8px;padding:3px 10px";
      r.textContent = "Retry model"; r.onclick = () => api("/api/model/retry", {}); b.append(r);
    }
  }

  // overlay (same: rebuild only when the state it describes changes)
  const o = $("overlay");
  let okey, ohtml = "";
  if (!hasSrc) {
    okey = "nosrc";
    ohtml = "<h3>NO CAMERA CONNECTED</h3><p>No webcam was found and no sample clip is bundled. Choose a source on the right: pick a webcam, enter your Raspberry Pi address, or use <b>Browse for video…</b> to run the AI on an MP4 file.</p>";
  } else if (src.state === "reconnecting" || src.state === "error") {
    okey = src.state + "|" + (src.error || "");
    ohtml = "<h3>" + (src.state === "error" ? "SOURCE DISCONNECTED" : "SIGNAL LOST – RECONNECTING") + "</h3><p>" + (src.error || "") + "</p>";
  } else if (src.state === "connecting") {
    okey = "connecting|" + nm;
    ohtml = "<h3>CONNECTING…</h3><p>" + nm + "</p>";
  } else okey = "live";
  if (o.dataset.key !== okey) {
    o.dataset.key = okey;
    if (ohtml) { o.innerHTML = ohtml; o.classList.remove("hidden"); }
    else o.classList.add("hidden");
  }
}

function setTitle(level) {
  if (level === "gun") {
    if (titleTimer) return;
    let flip = false;
    titleTimer = setInterval(() => {
      flip = !flip;
      document.title = flip ? "⚠ ARMED — AURORA-USV" : "AURORA-USV · Console";
    }, 700);
  } else if (titleTimer) {
    clearInterval(titleTimer); titleTimer = null;
    document.title = "AURORA-USV · Console";
  }
}

async function pollStatus() {
  const s = await api("/api/status");
  if (s.app) { render(s); } else {
    // Server unreachable: whatever was armed no longer describes anything real.
    applyAlert(null);
    const b = $("banner"); b.textContent = "Lost connection to the Aurora server. If you pressed Exit, Aurora has stopped."; b.className = "banner bad";
  }
}

async function pollEvents() {
  const ev = await api("/api/events?since=" + lastEv);
  if (Array.isArray(ev) && ev.length) {
    const ul = $("log");
    for (const e of ev) {
      const li = document.createElement("li");
      li.innerHTML = '<span class="t"></span><span class="' + e.kind + '"></span>';
      li.children[0].textContent = e.time; li.children[1].textContent = e.msg;
      ul.prepend(li); lastEv = Math.max(lastEv, e.id);
    }
    while (ul.children.length > 150) ul.lastChild.remove();
  }
}

/* Server-sent events carry the full alert snapshot, so the siren both starts
   AND stops in about 30 ms even while this tab is in the background. Reading
   the level from the event instead of from a poll is what closes the hole where
   a hidden tab never learned that the alert had cleared and kept buzzing. */
let sse = null, sseUrgent = false;
function connectStream() {
  try { sse = new EventSource("/api/stream"); } catch (e) { return; }
  sse.onmessage = async (msg) => {
    let d; try { d = JSON.parse(msg.data); } catch (e) { return; }
    if (d.type === "threat") {
      applyAlert(d);
      if (sseUrgent) return;
      sseUrgent = true;
      await pollStatus();
      pollEvents();
      setTimeout(() => { sseUrgent = false; }, 120);
    } else if (d.type === "evidence") {
      $("evLine").classList.remove("hidden"); flashEvidence();
      pollStatus(); pollEvidenceSummary();
    } else if (d.type === "sonar") {
      pollStatus();
    } else if (d.type === "mode") {
      pollStatus();
    } else if (d.type === "firearm") {
      toast(d.message || "POTENTIAL FIREARM DETECTION - requires operator verification", "bad");
      pollStatus(); pollTimeline();
    }
  };
  sse.onerror = () => { if (sse) sse.close(); sse = null; setTimeout(connectStream, 2500); };
}
function flashEvidence() {
  const p = document.querySelector(".threat-panel");
  p.classList.remove("just-captured");
  void p.offsetWidth;                      // restart the animation
  p.classList.add("just-captured");
}
connectStream();
function startPolling() {
  clearInterval(pollTimer); clearInterval(evTimer);
  // An armed alert keeps polling even when hidden: a backgrounded tab that
  // stops listening is how a cleared alarm kept buzzing.
  pollTimer = setInterval(() => {
    if (!document.hidden || alertLevel !== "none") pollStatus();
    alertWatchdog();
  }, 700);
  evTimer = setInterval(() => { if (!document.hidden) pollEvents(); }, 1500);
}
document.addEventListener("visibilitychange", () => {
  if (document.hidden) return;
  pollStatus(); pollEvents(); feedReload();
});
startPolling();
pollStatus(); pollEvents(); pollTimeline(); pollEvidenceSummary();
clearInterval(tlTimer);
tlTimer = setInterval(() => { if (!document.hidden) pollTimeline(); }, 3000);
setInterval(() => { if (!document.hidden) pollEvidenceSummary(); }, 12000);

function feedReload() { $("feed").src = "/video_feed?t=" + Date.now(); }
feedReload();
$("feed").onload = () => { feedTries = 0; };
$("feed").onerror = () => {
  // Back off instead of hammering a server that is still starting up.
  feedTries = Math.min(feedTries + 1, 6);
  setTimeout(feedReload, Math.min(1000 * feedTries, 8000));
};

async function act(promise, okMsg) {
  const r = await promise;
  if (r.ok) msg(okMsg || "", "ok"); else msg(r.error || "Failed", "bad");
  if (r.ok) setTimeout(feedReload, 200);
  pollStatus(); return r;
}
$("btnStart").onclick = () => act(api("/api/start", {}), "");
$("btnStop").onclick = () => act(api("/api/stop", {}), "");
$("btnReconnect").onclick = () => act(api("/api/reconnect", {}), "Reconnecting…");
$("btnUseCam").onclick = () => act(api("/api/source", {type: "webcam", value: $("camSel").value}), "Webcam selected (LIVE)");
$("btnConnect").onclick = async () => {
  msg("Connecting…", "warn");
  const r = await act(api("/api/source", {type: "stream", value: $("piUrl").value}), "");
  if (r.ok) { $("piUrl").value = r.status.source.value; msg("Connecting to " + r.status.source.value + " – watch the Source card for the result.", "ok"); }
};

/* one-button rotation for the inverted Pi camera */
$("btnRotate").onclick = async () => {
  const r = await api("/api/rotate", {});
  if (r.ok) {
    toast("Video rotated to " + r.rotation + "°" + (r.rotation === 180 ? " (right side up)" : ""), "ok");
    $("rotBadge").textContent = "ROT " + r.rotation + "°";
    $("rotLbl").textContent = "ROTATE " + r.rotation + "°";
  } else toast(r.error || "Rotation failed", "bad");
};

$("btnBrowse").onclick = () => $("fileIn").click();
$("fileIn").onchange = async () => {
  const f = $("fileIn").files[0]; if (!f) return;
  msg("Copying " + f.name + " into Aurora's videos folder…", "warn");
  const fd = new FormData(); fd.append("file", f);
  try {
    const r = await (await fetch("/api/upload", {method: "POST", body: fd})).json();
    msg(r.ok ? "Playing " + f.name + " (PLAYBACK / DEMO)" : r.error, r.ok ? "ok" : "bad");
    if (r.ok) { loadVideos(); setTimeout(feedReload, 200); }
  } catch (e) { msg("Upload failed: " + e, "bad"); }
  $("fileIn").value = ""; pollStatus();
};
$("btnUseVid").onclick = () => { const v = $("vidSel").value; if (!v) return msg("Pick a video first or use Browse.", "warn"); act(api("/api/source", {type: "file", value: v}), "Playback started (PLAYBACK / DEMO)"); };
async function loadVideos() {
  const v = await api("/api/videos"); const sel = $("vidSel"); sel.innerHTML = '<option value="">— saved videos —</option>';
  (Array.isArray(v) ? v : []).forEach(x => { const o = document.createElement("option"); o.value = x.path; o.textContent = (x.group === "sample" ? "[sample] " : "") + x.name; sel.append(o); });
}
$("btnScan").onclick = async () => {
  msg("Scanning cameras…", "warn"); $("btnScan").disabled = true;
  const c = await api("/api/cameras"); $("btnScan").disabled = false;
  const sel = $("camSel"); sel.innerHTML = "";
  if (!Array.isArray(c) || !c.length) { msg("No cameras found. Check Windows Settings > Privacy > Camera, or close other apps using it.", "bad"); sel.innerHTML = '<option value="0">Camera 0</option>'; return; }
  c.forEach(x => { const o = document.createElement("option"); o.value = x.index; o.textContent = x.name; sel.append(o); });
  msg(c.length + " camera(s) found", "ok");
};
$("conf").oninput = () => { draggingConf = true; $("confVal").textContent = (+$("conf").value).toFixed(2);
  clearTimeout(confTimer); confTimer = setTimeout(async () => { await api("/api/settings", {confidence: +$("conf").value}); draggingConf = false; }, 250); };
$("detOn").onchange = () => { detAt = Date.now(); api("/api/settings", {detect_enabled: $("detOn").checked}); };
$("gunOn").onchange = () => {
  gunAt = Date.now();
  api("/api/settings", {gun_detect: $("gunOn").checked})
    .then(r => toast($("gunOn").checked ? "Gun-pointing detection on" : "Gun-pointing detection off",
                   $("gunOn").checked ? "ok" : "warn"));
};

/* one slider drives every gun threshold on the server (detector.tuning) */
$("sens").oninput = () => {
  draggingSens = true;
  const v = +$("sens").value;
  $("sensLbl").textContent = SENS_WORD(v);
  clearTimeout(sensTimer);
  sensTimer = setTimeout(async () => {
    const r = await api("/api/settings", {gun_sensitivity: v});
    draggingSens = false;
    if (r && r.status) render(r.status);
  }, 220);
};
$("recOn").onchange = () => {
  recAt = Date.now();
  api("/api/settings", {record_evidence: $("recOn").checked});
};

document.querySelectorAll(".preset").forEach(b => b.onclick = async () => {
  const v = +b.dataset.sens;
  $("sens").value = v;
  $("sensLbl").textContent = SENS_WORD(v);
  document.querySelectorAll(".preset").forEach(x => x.classList.toggle("on", x === b));
  const r = await api("/api/settings", {gun_sensitivity: v});
  if (r && r.status) render(r.status);
  toast("Gun sensitivity: " + SENS_WORD(v), "ok");
});
$("btnEvidence").onclick = async () => {
  const p = $("evPanel");
  if (!p.classList.contains("hidden")) { p.classList.add("hidden"); return; }
  const items = await api("/api/evidence");
  const ul = $("evList"); ul.innerHTML = "";
  const groups = {};
  (Array.isArray(items) ? items : []).forEach(x => {
    const b = x.name.replace(/\.[a-z0-9]+$/i, "");
    (groups[b] = groups[b] || []).push(x);
  });
  Object.keys(groups).sort().reverse().slice(0, 20).forEach(b => {
    const li = document.createElement("li");
    const t = document.createElement("span"); t.className = "t";
    t.textContent = b.replace(/^threat_/, ""); li.append(t);
    groups[b].forEach((x, i) => {
      if (i) li.append(document.createTextNode(" · "));
      const a = document.createElement("a");
      a.href = x.url; a.target = "_blank"; a.rel = "noopener";
      a.textContent = x.name.split(".").pop().toUpperCase();
      li.append(a);
    });
    ul.append(li);
  });
  if (!ul.children.length) ul.innerHTML = '<li><span class="clear">no captures on disk yet</span></li>';
  p.classList.remove("hidden");
};
function setSound(on) {
  alarmOn = !!on; $("alarmOn").checked = on; $("btnSound").textContent = on ? "🔊" : "🔇";
  // muting must silence everything, including the "all clear" chirp
  if (!on) AuroraSound.stopAlarm(true);
  toast(on ? "Alarm sounds on" : "Alarm sounds muted", on ? "ok" : "warn");
}
$("alarmOn").onchange = () => setSound($("alarmOn").checked);
$("btnSound").onclick = () => setSound(!alarmOn);
$("btnExit").onclick = async () => { if (confirm("Stop AURORA completely?")) { await api("/api/shutdown", {}); document.body.innerHTML = '<p style="padding:40px;font:16px Segoe UI;color:#9ab">AURORA has stopped. You can close this tab.</p>'; } };

/* ---------------- ESP32-CAM, demo mode, view mode, timeline filters ---------------- */
$("btnCamConnect").onclick = async () => {
  msg("Connecting to ESP32-CAM…", "warn");
  const r = await api("/api/camera/connect", {host: $("camHost").value, port: $("camPort").value || 81});
  if (r.ok) { msg("ESP32-CAM stream selected: " + r.url, "ok"); setTimeout(feedReload, 250); }
  else msg(r.error || "Camera connect failed", "bad");
  pollStatus();
};
$("btnAck").onclick = async () => {
  const r = await api("/api/alert/ack", {});
  if (r.ok) { toast("Alert acknowledged: notification silenced for this level", "warn"); pollStatus(); }
  else toast(r.error || "Acknowledge failed", "bad");
};
$("btnDemo").onclick = async () => {
  const on = !(lastStatus && lastStatus.demo_mode);
  const r = await api("/api/demo", {enabled: on});
  if (r.ok) {
    toast(on ? "DEMO MODE on: sonar readings are simulated and labelled"
             : "DEMO MODE off: live hardware only", on ? "warn" : "ok");
    pollStatus();
  } else toast(r.error || "Could not change DEMO MODE", "bad");
};
$("btnAiView").onclick = async () => {
  const on = !(lastStatus && lastStatus.overlay);
  const r = await api("/api/settings", {overlay: on});
  if (r && r.ok) { toast(on ? "AI-annotated video" : "Original video (no boxes)", "ok"); pollStatus(); }
};
function toggleFullscreen() {
  const box = $("feedbox");
  if (!box) return;
  if (document.fullscreenElement) document.exitFullscreen();
  else if (box.requestFullscreen) box.requestFullscreen();
  else toast("Full-screen is not available in this browser", "warn");
}
$("btnFull").onclick = toggleFullscreen;
$("btnVideoFull").onclick = toggleFullscreen;
document.querySelectorAll(".tlf").forEach(b => b.onclick = () => {
  tlFilter = b.dataset.sev || "";
  document.querySelectorAll(".tlf").forEach(x => x.classList.toggle("on", x === b));
  pollTimeline();
});

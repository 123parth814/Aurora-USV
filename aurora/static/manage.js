"use strict";
/* Shared logic for the Devices and Network pages. Both pages only touch the
   nodes they contain, so one script serves either document. */
const $ = id => document.getElementById(id);

async function api(path, body, method) {
  try {
    const r = await fetch(path, {method: method || (body !== undefined ? "POST" : "GET"),
      headers: {"Content-Type": "application/json"},
      body: body !== undefined ? JSON.stringify(body) : undefined});
    return await r.json();
  } catch (e) { return {ok: false, error: "Cannot reach the AURORA server (is it running?)"}; }
}

function toast(text, cls) {
  if (!text) return;
  const box = $("toasts"); if (!box) return;
  const el = document.createElement("div");
  el.className = "toast " + (cls || "");
  const s = document.createElement("span"); s.textContent = text;
  el.append(s); box.append(el);
  while (box.children.length > 3) box.firstChild.remove();
  setTimeout(() => { el.classList.add("out"); setTimeout(() => el.remove(), 320); }, 5000);
}

function result(id, data, ok) {
  const el = $(id); if (!el) return;
  el.classList.remove("hidden");
  el.className = "result " + (ok ? "ok" : "bad");
  el.textContent = typeof data === "string" ? data : JSON.stringify(data, null, 2);
}

function setText(id, value, cls) {
  const el = $(id); if (!el) return;
  el.textContent = value;
  if (cls !== undefined) el.className = cls;
}

let filled = false;

function fillDevices(s) {
  if (filled || !s) return;
  const cam = s.camera || {}, son = s.sonar || {}, fa = s.firearm || {};
  if ($("camHost")) {
    $("camHost").value = cam.host || "";
    $("camPort").value = cam.port || 81;
    $("camStreamPath").value = cam.stream_path || "/stream";
    $("camHealthPath").value = cam.health_path || "/health";
    $("sonHost").value = son.host || "";
    $("sonPort").value = son.port || 80;
    $("sonDistancePath").value = son.distance_path || "/distance";
    $("sonHealthPath").value = son.health_path || "/health";
    $("sonPoll").value = son.poll_ms || 500;
    $("sonTimeout").value = son.timeout_s || 2.5;
    $("sonCaution").value = son.thresholds ? son.thresholds.caution_cm : 200;
    $("sonWarn").value = son.thresholds ? son.thresholds.warn_cm : 100;
    $("sonCrit").value = son.thresholds ? son.thresholds.critical_cm : 50;
    $("sonMode").value = son.mode === "off" ? "off" : "live";
    $("sonEnabled").checked = son.enabled !== false;
    $("faPath").value = fa.model_path || "";
    $("faConf").value = fa.confidence || 0.5;
    $("faSize").value = String(fa.imgsz || 640);
    $("faEnabled").checked = !!fa.enabled;
    $("demoToggle").checked = !!s.demo_mode;
    filled = true;
  }
}

function fillEvidence(sum) {
  if (!sum || !$("evDays")) return;
  $("evDays").value = sum.retention_days;
  $("evMaxMb").value = sum.max_total_mb;
  $("evHuman").checked = !!sum.save_human;
  if (!$("evHumanCd").dataset.dirty) $("evHumanCd").value = 20;
}

async function loadStatus() {
  const s = await api("/api/status");
  if (!s || !s.app) return;
  $("modeBadge").textContent = s.demo_mode ? "DEMO MODE" : s.mode;
  $("modeBadge").className = "badge " + (s.demo_mode ? "play" : s.mode === "LIVE" ? "live" : "nosrc");
  if ($("demoBadge")) $("demoBadge").classList.toggle("hidden", !s.demo_mode);
  fillDevices(s);
  if ($("lastSonar")) {
    const son = s.sonar || {}, cam = s.camera || {};
    setText("lastSonar", son.distance_cm == null ? "no reading" : son.distance_cm + " cm (" + son.zone + ")");
    setText("lastSonarAt", son.last_ok || "never");
    setText("lastCam", cam.last_frame || "never");
    setText("lastCamState", cam.state || "—");
    setText("lastSonarErr", son.error || "none");
  }
  if ($("faStatus") && s.firearm) {
    const fa = s.firearm;
    const el = $("faStatus");
    el.className = "result " + (fa.state === "ready" ? "ok" : fa.state === "error" ? "bad" : "");
    el.textContent = fa.state.toUpperCase() + " · " + (fa.message || "") +
      (fa.classes && fa.classes.length ? "\nClasses: " + fa.classes.join(", ") : "");
  }
  const ev = await api("/api/evidence/summary");
  fillEvidence(ev);
}

function tick() {
  const el = $("clock"); if (el) el.textContent = new Date().toLocaleTimeString();
}

/* ---------------------------------------------------------------- devices page */
if ($("btnCamSave")) {
  $("btnCamSave").onclick = async () => {
    const cfg = await api("/api/camera/config", {
      host: $("camHost").value, port: $("camPort").value,
      stream_path: $("camStreamPath").value, health_path: $("camHealthPath").value});
    if (!cfg.ok) { result("camResult", cfg.error, false); toast(cfg.error, "bad"); return; }
    const r = await api("/api/camera/connect", {host: $("camHost").value, port: $("camPort").value,
      stream_path: $("camStreamPath").value});
    result("camResult", r.ok ? "Camera saved. Stream selected: " + r.url +
      "\nWatch the console for the connection state." : r.error, r.ok);
    toast(r.ok ? "ESP32-CAM configured and stream selected" : r.error, r.ok ? "ok" : "bad");
  };
  $("btnCamTest").onclick = async () => {
    const r = await api("/api/devices/test", {target: "camera", host: $("camHost").value, port: $("camPort").value});
    const res = r.result || r;
    result("camResult", res, !!res.reachable);
    toast(res.summary || res.error || "camera test finished", res.reachable ? "ok" : "bad");
  };
  $("btnSonSave").onclick = async () => {
    const r = await api("/api/sonar/config", {
      enabled: $("sonEnabled").checked, mode: $("sonMode").value, host: $("sonHost").value,
      port: $("sonPort").value, distance_path: $("sonDistancePath").value,
      health_path: $("sonHealthPath").value, poll_ms: $("sonPoll").value,
      timeout_s: $("sonTimeout").value, caution_cm: $("sonCaution").value,
      warn_cm: $("sonWarn").value, critical_cm: $("sonCrit").value});
    result("sonResult", r.ok ? "Saved. Polling " + (r.settings.host || "no address") +
      " every " + r.settings.poll_ms + " ms." : r.error, r.ok);
    toast(r.ok ? "Sonar settings saved" : r.error, r.ok ? "ok" : "bad");
    loadStatus();
  };
  $("btnSonTest").onclick = async () => {
    const r = await api("/api/devices/test", {target: "sonar", host: $("sonHost").value, port: $("sonPort").value});
    const res = r.result || r;
    result("sonResult", res, !!res.reachable);
    toast(res.summary || res.error || "sonar test finished", res.reachable ? "ok" : "bad");
  };
  $("btnFaSave").onclick = async () => {
    const r = await api("/api/firearm", {enabled: $("faEnabled").checked, model_path: $("faPath").value,
      confidence: $("faConf").value, imgsz: $("faSize").value});
    result("faStatus", r.ok ? "Applied.\n" + JSON.stringify(r.firearm, null, 2) : r.error, r.ok);
    toast(r.ok ? "Firearm model settings applied" : r.error, r.ok ? "ok" : "bad");
  };
  $("btnEvSave").onclick = async () => {
    const payload = {save_human: $("evHuman").checked, human_cooldown_s: $("evHumanCd").value,
      retention_days: $("evDays").value, max_total_mb: $("evMaxMb").value};
    const r = await api("/api/settings", {evidence: payload});
    result("evResult", r.ok ? "Evidence settings saved." : r.error, r.ok);
    toast(r.ok ? "Evidence settings saved" : r.error, r.ok ? "ok" : "bad");
  };
  $("btnEvPurge").onclick = async () => {
    const r = await api("/api/evidence/purge", {days: $("evDays").value, max_total_mb: $("evMaxMb").value});
    result("evResult", r.ok ? "Removed " + r.deleted + " file(s), freed " +
      (r.freed_bytes / 1048576).toFixed(1) + " MB." : r.error, r.ok);
    toast(r.ok ? "Retention applied" : r.error, r.ok ? "ok" : "bad");
  };
  $("demoToggle").onchange = async () => {
    const r = await api("/api/demo", {enabled: $("demoToggle").checked});
    toast(r.ok ? ($("demoToggle").checked ? "DEMO MODE on: simulated sonar, labelled everywhere"
      : "DEMO MODE off: live hardware only") : r.error, r.ok ? "warn" : "bad");
    loadStatus();
  };
  $("evHumanCd").addEventListener("input", () => { $("evHumanCd").dataset.dirty = "1"; });
}

/* ---------------------------------------------------------------- network page */
async function runDiagnostics() {
  const r = await api("/api/network/diagnostics");
  if (!r || !r.camera) { toast("Diagnostics failed", "bad"); return; }
  const cam = r.camera, son = r.sonar;
  const put = (id, value, cls) => setText(id, value, cls);
  put("dCamReach", cam.reachable ? "YES" : "NO", cam.reachable ? "ok" : "bad");
  put("dCamIp", cam.ip ? cam.ip + (cam.port ? ":" + cam.port : "") : "not configured");
  put("dCamMs", cam.latency_ms == null ? "—" : cam.latency_ms + " ms");
  put("dCamDev", cam.recognised ? "AURORA_CAM" : (cam.reachable ? "unknown responder" : "no reply"));
  setText("dCamErr", cam.summary || cam.error || "—");
  put("dSonReach", son.reachable ? "YES" : "NO", son.reachable ? "ok" : "bad");
  put("dSonIp", son.ip ? son.ip + (son.port ? ":" + son.port : "") : "not configured");
  put("dSonMs", son.latency_ms == null ? "—" : son.latency_ms + " ms");
  put("dSonDev", son.recognised ? "AURORA_SONAR" : (son.reachable ? "unknown responder" : "no reply"));
  setText("dSonErr", son.summary || son.error || "—");
  setText("dLocalIp", r.local_ip || "—");
  setText("dLocalAll", (r.local_addresses || []).join(", ") || "—");
  setText("dChecked", new Date(r.checked_at * 1000).toLocaleTimeString());
  setText("dElapsed", r.elapsed_ms + " ms");
  setText("dNotes", (r.notes || []).join(" "));
  const raw = $("diagRaw");
  raw.classList.remove("hidden");
  raw.className = "result";
  raw.textContent = JSON.stringify({camera: cam, sonar: son}, null, 2);
  toast(cam.reachable || son.reachable ? "Link check finished" :
    "Neither device answered - check the hotspot and IP addresses", cam.reachable || son.reachable ? "ok" : "bad");
  loadStatus();
}

async function runDiscovery() {
  toast("Scanning the local /24 for AURORA devices…", "warn");
  const r = await api("/api/devices/discover", {});
  const body = $("discBody");
  if (!body) return;
  body.innerHTML = "";
  const found = r.found || [];
  if (!found.length) {
    const tr = document.createElement("tr");
    const td = document.createElement("td"); td.colSpan = 6; td.className = "dim";
    td.textContent = "no AURORA devices answered (hotspot client isolation?)";
    tr.append(td); body.append(tr);
    toast("No AURORA devices found", "bad");
    return;
  }
  found.forEach(d => {
    const tr = document.createElement("tr");
    [d.device, d.name || "—", d.ip || d.host, d.port, (d.latency_ms || 0) + " ms",
      d.configured ? "configured" : "discovered"].forEach(v => {
      const td = document.createElement("td"); td.textContent = v; tr.append(td);
    });
    body.append(tr);
  });
  toast(found.length + " device(s) found", "ok");
}

if ($("btnDiag")) {
  $("btnDiag").onclick = runDiagnostics;
  $("btnDiscover").onclick = runDiscovery;
}

setInterval(tick, 1000); tick();
loadStatus();
setInterval(loadStatus, 3000);

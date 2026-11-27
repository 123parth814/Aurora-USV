"use strict";
/* Aurora-USV alarm sounds — pure Web Audio, no files needed.
 *  ping()  : soft sonar ping        (new person enters view)
 *  warn()  : double amber beep      (person pointing an arm at the camera)
 *  startAlarm(): looping two-tone klaxon  (gun aimed at the camera)
 *  stopAlarm() : fade the klaxon out
 * Browsers only allow audio after the user has interacted with the page;
 * the ctx is created on the first pointer event.
 */
const AuroraSound = (() => {
  let ctx = null, alarm = null, lastPing = 0;

  function ensure() {
    if (!ctx) {
      try { ctx = new (window.AudioContext || window.webkitAudioContext)(); }
      catch (e) { return null; }
    }
    if (ctx && ctx.state === "suspended") ctx.resume();
    return ctx;
  }

  function env(g, t0, vol, dur, attack = 0.005) {
    g.gain.setValueAtTime(0.0001, t0);
    g.gain.linearRampToValueAtTime(vol, t0 + attack);
    g.gain.exponentialRampToValueAtTime(0.0001, t0 + dur);
  }

  function tone(freq, dur, vol, type, delay = 0, freqEnd = null) {
    if (!ensure()) return;
    const t0 = ctx.currentTime + delay;
    const o = ctx.createOscillator(), g = ctx.createGain();
    o.type = type || "sine";
    o.frequency.setValueAtTime(freq, t0);
    if (freqEnd) o.frequency.exponentialRampToValueAtTime(freqEnd, t0 + dur);
    env(g, t0, vol, dur);
    o.connect(g).connect(ctx.destination);
    o.start(t0); o.stop(t0 + dur + 0.05);
  }

  /* soft sonar "presence" ping — throttled to 8 s */
  function ping() {
    const now = Date.now();
    if (now - lastPing < 8000) return;
    lastPing = now;
    tone(880, 0.34, 0.10, "sine", 0, 460);
    tone(1320, 0.22, 0.05, "sine", 0.03);
  }

  /* person pointing: two amber beeps */
  function warn() {
    tone(620, 0.14, 0.16, "square");
    tone(620, 0.14, 0.16, "square", 0.22);
  }

  /* klaxon: two low square tones alternating with a whoosh every cycle */
  function startAlarm() {
    if (!ensure() || alarm) return;
    const g = ctx.createGain();
    g.gain.value = 0.0001;
    const filt = ctx.createBiquadFilter();
    filt.type = "lowpass"; filt.frequency.value = 2400;
    g.connect(filt).connect(ctx.destination);

    const mk = (freq) => {
      const o = ctx.createOscillator(), og = ctx.createGain();
      o.type = "square";
      o.frequency.value = freq;
      // frequency LFO makes the classic alternating siren
      const lfo = ctx.createOscillator(), lg = ctx.createGain();
      lfo.type = "square"; lfo.frequency.value = 3.8;
      lg.gain.value = freq * 0.28;
      lfo.connect(lg).connect(o.frequency);
      og.gain.value = 0.5;
      o.connect(og).connect(g);
      o.start(); lfo.start();
      return [o, lfo];
    };
    const saw = mk(560), deep = mk(280);
    g.gain.linearRampToValueAtTime(0.075, ctx.currentTime + 0.3);
    alarm = { g, nodes: [...saw, ...deep] };
    // attention burst on top of the loop
    tone(980, 0.12, 0.2, "square");
    tone(740, 0.12, 0.2, "square", 0.16);
    tone(980, 0.12, 0.2, "square", 0.32);
  }

  /* stopAlarm is safe to call on every render: with nothing running it is
   * silent, so the klaxon can be reconciled from the current alert level
   * instead of from an edge that a missed poll could drop. */
  function stopAlarm(silent) {
    const a = alarm;
    alarm = null;
    if (!a) return;
    if (!ctx) { a.nodes.forEach(n => { try { n.stop(); } catch (e) {} }); return; }
    try {
      a.g.gain.linearRampToValueAtTime(0.0001, ctx.currentTime + 0.4);
      setTimeout(() => { a.nodes.forEach(n => { try { n.stop(); } catch (e) {} }); a.g.disconnect(); }, 600);
    } catch (e) { /* nothing */ }
    if (silent) return;
    // reassuring "secured" chirp, only when an alarm actually just stopped
    tone(520, 0.16, 0.12, "sine", 0.1);
    tone(780, 0.22, 0.10, "sine", 0.3);
  }

  function bindUserGesture() {
    const once = () => { ensure(); document.removeEventListener("pointerdown", once); };
    document.addEventListener("pointerdown", once);
  }

  return { ping, warn, startAlarm, stopAlarm, bindUserGesture,
           get ready() { return !!ctx; } };
})();
AuroraSound.bindUserGesture();

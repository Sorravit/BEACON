/* ── Beacon connection monitor ─────────────────────────────────────────────────
   Detects when the backend becomes unreachable (server died, restarted, network
   dropped, proxy timeout, mid-stream 404/5xx) and:
     • shows a persistent top banner with live status,
     • auto-retries GET /health with exponential backoff (forever),
     • exposes a manual "Reconnect now" button,
     • notifies registered listeners once the server is back so the UI can
       re-attach chat/task/event streams instead of staying stuck.

   Public API (window.BeaconConn):
     isOnline()            → bool
     ping(timeoutMs)       → Promise<bool>          one-shot /health probe
     notifyFailure(reason) → void                   a stream/request just failed
     notifySuccess()       → void                   a request just succeeded
     waitForServer(opts)   → Promise<bool>          resolves when /health is OK
     reconnectNow()        → Promise<bool>          manual retry (banner button)
     onReconnect(fn)       → void                   run fn after offline→online
   ─────────────────────────────────────────────────────────────────────────── */
(function () {
  'use strict';

  const HEALTH_URL       = '/health';
  const PING_TIMEOUT_MS  = 6000;
  const HEARTBEAT_MS     = 15000;   // idle liveness probe while online
  const BACKOFF_MS       = [1000, 2000, 4000, 8000, 15000, 15000, 30000];
  const FAILURES_TO_DROP = 1;       // consecutive failed probes before "offline"

  const state = {
    online: true,
    probing: false,        // reconnect loop currently running
    failures: 0,
    attempt: 0,
    lastReason: '',
    listeners: [],
    heartbeatTimer: null,
    countdownTimer: null,
  };

  // ── Banner UI ───────────────────────────────────────────────────────────────
  let bannerEl = null, msgEl = null, btnEl = null;

  function ensureBanner() {
    if (bannerEl) return bannerEl;
    bannerEl = document.createElement('div');
    bannerEl.id = 'beacon-conn-banner';
    bannerEl.setAttribute('role', 'status');
    bannerEl.style.cssText = [
      'position:fixed', 'top:0', 'left:0', 'right:0', 'z-index:99999',
      'display:none', 'align-items:center', 'justify-content:center', 'gap:12px',
      'padding:8px 16px', 'font-size:13px', 'font-weight:500',
      'font-family:inherit', 'color:#1a1a2e', 'background:#f9e2af',
      'box-shadow:0 2px 10px rgba(0,0,0,.35)',
    ].join(';');

    msgEl = document.createElement('span');
    msgEl.textContent = 'Disconnected from server';

    btnEl = document.createElement('button');
    btnEl.type = 'button';
    btnEl.textContent = '\u21bb Reconnect now';
    btnEl.style.cssText = [
      'background:#1a1a2e', 'color:#f9e2af', 'border:none', 'border-radius:6px',
      'padding:4px 12px', 'font-size:12px', 'font-weight:600', 'cursor:pointer',
    ].join(';');
    btnEl.addEventListener('click', () => { reconnectNow(); });

    const hideBtn = document.createElement('button');
    hideBtn.type = 'button';
    hideBtn.textContent = '\u2715';
    hideBtn.title = 'Dismiss (monitoring continues)';
    hideBtn.style.cssText =
      'background:transparent;border:none;color:#1a1a2e;cursor:pointer;font-size:13px;opacity:.6';
    hideBtn.addEventListener('click', () => { bannerEl.style.display = 'none'; });

    bannerEl.appendChild(msgEl);
    bannerEl.appendChild(btnEl);
    bannerEl.appendChild(hideBtn);
    (document.body || document.documentElement).appendChild(bannerEl);
    return bannerEl;
  }

  function showBanner(text, tone) {
    ensureBanner();
    const tones = {
      warn:    { bg: '#f9e2af', fg: '#1a1a2e' },
      error:   { bg: '#f38ba8', fg: '#1a1a2e' },
      success: { bg: '#a6e3a1', fg: '#1a1a2e' },
    };
    const t = tones[tone] || tones.warn;
    bannerEl.style.background = t.bg;
    bannerEl.style.color = t.fg;
    btnEl.style.color = t.bg;
    msgEl.textContent = text;
    bannerEl.style.display = 'flex';
  }

  function hideBanner() {
    if (bannerEl) bannerEl.style.display = 'none';
  }

  // ── Probe ───────────────────────────────────────────────────────────────────
  function ping(timeoutMs) {
    const ctrl = new AbortController();
    const t = setTimeout(() => ctrl.abort(), timeoutMs || PING_TIMEOUT_MS);
    return fetch(HEALTH_URL, { cache: 'no-store', signal: ctrl.signal })
      .then(r => r.ok)
      .catch(() => false)
      .finally(() => clearTimeout(t));
  }

  // ── State transitions ───────────────────────────────────────────────────────
  function goOffline(reason) {
    state.lastReason = reason || state.lastReason || 'connection lost';
    if (state.online) {
      state.online = false;
      document.dispatchEvent(new CustomEvent('beacon:offline', { detail: { reason: state.lastReason } }));
    }
    startReconnectLoop();
  }

  function goOnline() {
    const wasOffline = !state.online;
    state.online = true;
    state.failures = 0;
    state.attempt = 0;
    clearCountdown();
    if (wasOffline) {
      showBanner('\u2705 Reconnected \u2014 restoring streams\u2026', 'success');
      setTimeout(hideBanner, 2500);
      document.dispatchEvent(new CustomEvent('beacon:online'));
      const list = state.listeners.slice();
      for (const fn of list) {
        try { Promise.resolve(fn()).catch(e => console.warn('[BeaconConn] listener failed', e)); }
        catch (e) { console.warn('[BeaconConn] listener failed', e); }
      }
    } else {
      hideBanner();
    }
  }

  function clearCountdown() {
    if (state.countdownTimer) { clearInterval(state.countdownTimer); state.countdownTimer = null; }
  }

  function backoffFor(attempt) {
    return BACKOFF_MS[Math.min(attempt, BACKOFF_MS.length - 1)];
  }

  // ── Reconnect loop (runs until the server answers) ──────────────────────────
  async function startReconnectLoop() {
    if (state.probing) return;
    state.probing = true;
    try {
      while (!state.online) {
        state.attempt += 1;
        showBanner(
          `\u26a0\ufe0f Lost connection to server (${state.lastReason}) \u2014 retrying\u2026 (attempt ${state.attempt})`,
          'error'
        );
        const ok = await ping();
        if (ok) { goOnline(); break; }

        const wait = backoffFor(state.attempt);
        await countdown(wait);
      }
    } finally {
      state.probing = false;
    }
  }

  function countdown(ms) {
    clearCountdown();
    let left = Math.ceil(ms / 1000);
    return new Promise(resolve => {
      const tick = () => {
        if (state.online) { clearCountdown(); resolve(); return; }
        showBanner(
          `\u26a0\ufe0f Server unreachable (${state.lastReason}) \u2014 next retry in ${left}s`,
          'error'
        );
        if (left <= 0) { clearCountdown(); resolve(); return; }
        left -= 1;
      };
      tick();
      state.countdownTimer = setInterval(tick, 1000);
    });
  }

  async function reconnectNow() {
    clearCountdown();
    state.attempt = 0;
    showBanner('\u23f3 Reconnecting\u2026', 'warn');
    const ok = await ping();
    if (ok) { goOnline(); return true; }
    goOffline(state.lastReason || 'server not responding');
    return false;
  }

  // Resolves once the server answers /health again. Reuses the single global
  // reconnect loop instead of starting a competing probe loop per caller.
  function waitForServer(opts) {
    const o = opts || {};
    if (state.online) return Promise.resolve(true);
    goOffline(o.reason);           // make sure the loop + banner are running
    return new Promise(resolve => {
      let timer = null;
      const onUp = () => {
        document.removeEventListener('beacon:online', onUp);
        if (timer) clearTimeout(timer);
        resolve(true);
      };
      document.addEventListener('beacon:online', onUp);
      if (o.timeoutMs) {
        timer = setTimeout(() => {
          document.removeEventListener('beacon:online', onUp);
          resolve(false);
        }, o.timeoutMs);
      }
    });
  }

  // ── Failure / success reporting from stream code ────────────────────────────
  function notifyFailure(reason) {
    state.failures += 1;
    state.lastReason = reason || 'connection lost';
    if (state.failures >= FAILURES_TO_DROP) goOffline(state.lastReason);
  }

  function notifySuccess() {
    state.failures = 0;
    if (!state.online) goOnline();
  }

  // ── Heartbeat (catches a server that dies while the UI is idle) ─────────────
  function startHeartbeat() {
    if (state.heartbeatTimer) return;
    state.heartbeatTimer = setInterval(async () => {
      if (document.hidden || !state.online || state.probing) return;
      const ok = await ping();
      if (!ok) goOffline('server not responding');
    }, HEARTBEAT_MS);
  }

  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && !state.online) reconnectNow();
  });
  window.addEventListener('online',  () => { if (!state.online) reconnectNow(); });
  window.addEventListener('offline', () => goOffline('network offline'));

  // ── Export ──────────────────────────────────────────────────────────────────
  window.BeaconConn = {
    isOnline:      () => state.online,
    ping,
    notifyFailure,
    notifySuccess,
    waitForServer,
    reconnectNow,
    onReconnect:   fn => { if (typeof fn === 'function') state.listeners.push(fn); },
    showBanner,
    hideBanner,
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', startHeartbeat);
  } else {
    startHeartbeat();
  }
})();



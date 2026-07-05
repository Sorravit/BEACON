/**
 * brainstorm.js - BEACON Brainstorm Mode
 * Each model gets its own live card. Grafts onto app.js without modifying it.
 */
(function () {
  'use strict';

  function ready(fn) {
    if (document.readyState !== 'loading') fn();
    else document.addEventListener('DOMContentLoaded', fn);
  }

  ready(function () {

    /* ---- DOM refs ---------------------------------------------------- */
    var overlay      = document.getElementById('bs-overlay');
    var closeBtn     = document.getElementById('bs-close-btn');
    var openBtn      = document.getElementById('bs-open-btn');
    var stopBtn      = document.getElementById('bs-stop-btn');
    var sendBtn      = document.getElementById('bs-send-btn');
    var input        = document.getElementById('bs-input');
    var modelList    = document.getElementById('bs-model-list');
    var selAllBtn    = document.getElementById('bs-sel-all');
    var selNoneBtn   = document.getElementById('bs-sel-none');
    var selCount     = document.getElementById('bs-sel-count');
    var progressGrid = document.getElementById('bs-progress-grid');
    var statusBar    = document.getElementById('bs-status-bar');
    var warningBar   = document.getElementById('bs-warning-bar');

    var required = { overlay:overlay, closeBtn:closeBtn, openBtn:openBtn,
                     stopBtn:stopBtn, sendBtn:sendBtn, input:input,
                     modelList:modelList, progressGrid:progressGrid, statusBar:statusBar };
    var missing = Object.keys(required).filter(function(k){ return !required[k]; });
    if (missing.length) {
      console.error('[brainstorm] Missing DOM elements:', missing.join(', '));
      return;
    }

    /* ---- State ------------------------------------------------------- */
    var abortCtrl   = null;
    var isRunning   = false;
    var availModels = [];
    var selectedIds = {};   // {id: true}
    var cards       = {};   // {modelId: {el, badge, phase, body, reviews, scoreWrap, name}}
    var lastQuestion = '';

    /* ---- Open / Close ------------------------------------------------ */
    openBtn.addEventListener('click', openOverlay);
    closeBtn.addEventListener('click', closeOverlay);
    overlay.addEventListener('click', function(e){ if (e.target === overlay) closeOverlay(); });
    document.addEventListener('keydown', function(e){
      if (e.key === 'Escape' && overlay.classList.contains('active')) closeOverlay();
    });

    function openOverlay() {
      overlay.classList.add('active');
      fetchModels();
      input.focus();
    }
    function closeOverlay() {
      overlay.classList.remove('active');
    }

    /* ---- Model list -------------------------------------------------- */
    function fetchModels() {
      fetch('/models').then(function(r){ return r.json(); }).then(function(data){
        availModels = Array.isArray(data) ? data : (data.models || []);
        renderModelList();
      }).catch(function(e){ console.error('[brainstorm] fetchModels:', e); });
    }

    function renderModelList() {
      modelList.innerHTML = '';
      availModels.forEach(function(m) {
        var id   = m.id || m.model_id || m.name;
        var name = m.name || m.display_name || id;
        var prov = m.provider || '';
        var sel  = !!selectedIds[id];

        var row = document.createElement('div');
        row.className = 'bs-model-row' + (sel ? ' selected' : '');
        row.dataset.id = id;
        row.setAttribute('role', 'checkbox');
        row.setAttribute('aria-checked', sel ? 'true' : 'false');
        row.setAttribute('tabindex', '0');
        row.innerHTML =
          '<span class="bs-model-check">' + (sel ? '&#10003;' : '') + '</span>' +
          '<span class="bs-model-info">' +
            '<span class="bs-model-name">' + escHtml(name) + '</span>' +
            (prov ? '<span class="bs-model-prov">' + escHtml(prov) + '</span>' : '') +
          '</span>';

        function toggle() {
          if (selectedIds[id]) {
            delete selectedIds[id];
            row.classList.remove('selected');
            row.querySelector('.bs-model-check').innerHTML = '';
            row.setAttribute('aria-checked', 'false');
          } else {
            selectedIds[id] = true;
            row.classList.add('selected');
            row.querySelector('.bs-model-check').innerHTML = '&#10003;';
            row.setAttribute('aria-checked', 'true');
          }
          updateSelCount();
        }
        row.addEventListener('click', toggle);
        row.addEventListener('keydown', function(e){
          if (e.key === 'Enter' || e.key === ' '){ e.preventDefault(); toggle(); }
        });
        modelList.appendChild(row);
      });
      updateSelCount();
    }

    function updateSelCount() {
      if (!selCount) return;
      var n = Object.keys(selectedIds).length;
      selCount.textContent = n === 0 ? 'All models' : n + ' model' + (n > 1 ? 's' : '') + ' selected';
    }

    if (selAllBtn) selAllBtn.addEventListener('click', function(){
      availModels.forEach(function(m){ selectedIds[m.id || m.model_id || m.name] = true; });
      renderModelList();
    });
    if (selNoneBtn) selNoneBtn.addEventListener('click', function(){
      selectedIds = {};
      renderModelList();
    });

    /* ---- Card helpers ------------------------------------------------ */
    function getModelName(mid) {
      return (cards[mid] && cards[mid].name) || mid;
    }

    function ensureCard(mid, mname) {
      if (cards[mid]) return cards[mid];
      var el = document.createElement('div');
      el.className = 'bsc-card';
      el.innerHTML =
        '<div class="bsc-card-header">' +
          '<span class="bsc-card-name">' + escHtml(mname || mid) + '</span>' +
          '<span class="bsc-card-badge bsc-badge-waiting">waiting</span>' +
        '</div>' +
        '<div class="bsc-card-phase">Queued...</div>' +
        '<div class="bsc-card-body"></div>' +
        '<div class="bsc-card-reviews"></div>' +
        '<div class="bsc-card-score" style="display:none"></div>';
      progressGrid.appendChild(el);
      cards[mid] = {
        el:        el,
        badge:     el.querySelector('.bsc-card-badge'),
        phase:     el.querySelector('.bsc-card-phase'),
        body:      el.querySelector('.bsc-card-body'),
        reviews:   el.querySelector('.bsc-card-reviews'),
        scoreWrap: el.querySelector('.bsc-card-score'),
        name:      mname || mid
      };
      return cards[mid];
    }

    function cardPhase(mid, text, badgeCls) {
      var c = cards[mid]; if (!c) return;
      c.phase.textContent = text;
      c.badge.className   = 'bsc-card-badge ' + badgeCls;
      c.badge.textContent = badgeCls.replace('bsc-badge-', '');
    }

    function cardBody(mid, html) {
      var c = cards[mid]; if (!c) return;
      c.body.innerHTML = html;
    }

    function cardAddReview(mid, reviewerName, scorePct, band, critique) {
      var c = cards[mid]; if (!c) return;
      var cls = scorePct >= 70 ? 'high' : scorePct >= 40 ? 'mid' : 'low';
      var row = document.createElement('div');
      row.className = 'bsc-review-row';
      row.innerHTML =
        '<span class="bsc-reviewer">' + escHtml(reviewerName) + '</span>' +
        '<span class="bsc-rev-score bsc-score-' + cls + '">' + scorePct + '%</span>' +
        '<span class="bsc-rev-band bsc-band-' + cls + '">' + escHtml(band||'') + '</span>' +
        '<div class="bsc-critique">' + escHtml((critique||'').slice(0,140)) + (critique&&critique.length>140?'...':'') + '</div>';
      c.reviews.appendChild(row);
    }

    function cardScore(mid, score, band) {
      var c = cards[mid]; if (!c) return;
      var pct = Math.round((score || 0) * 100);
      var cls = pct >= 70 ? 'high' : pct >= 40 ? 'mid' : 'low';
      c.scoreWrap.style.display = '';
      c.scoreWrap.innerHTML =
        '<div class="bsc-score-label">Score: <strong>' + pct + '%</strong>' +
        ' <span class="bsc-band bsc-band-' + cls + '">' + escHtml(band||'') + '</span></div>' +
        '<div class="bsc-bar-wrap"><div class="bsc-bar bsc-bar-' + cls + '" style="width:' + pct + '%"></div></div>';
    }

    function cardWinner(mid) {
      var c = cards[mid]; if (!c) return;
      c.el.classList.add('bsc-card-winner');
      c.badge.className   = 'bsc-card-badge bsc-badge-winner';
      c.badge.textContent = 'winner';
    }

    function cardError(mid, msg) {
      var c = cards[mid]; if (!c) return;
      c.el.classList.add('bsc-card-error');
      c.badge.className   = 'bsc-card-badge bsc-badge-error';
      c.badge.textContent = 'error';
      c.body.innerHTML    = '<div class="bsc-error-msg">' + escHtml(msg) + '</div>';
    }

    /* ---- Send / Stop ------------------------------------------------- */
    sendBtn.addEventListener('click', sendBrainstorm);
    input.addEventListener('keydown', function(e){
      if (e.key === 'Enter' && !e.shiftKey){ e.preventDefault(); sendBrainstorm(); }
    });
    stopBtn.addEventListener('click', stopBrainstorm);

    function stopBrainstorm() {
      if (abortCtrl){ abortCtrl.abort(); abortCtrl = null; }
      var sid = getSessionId();
      if (sid) fetch('/brainstorm/cancel/' + sid, { method: 'DELETE' }).catch(function(){});
      setStatus('Stopped.', 'warn');
      setRunning(false);
    }

    function sendBrainstorm() {
      var question = input.value.trim();
      if (!question || isRunning) return;
      var sid = getSessionId();
      if (!sid) { setStatus('No active session - open a chat first.', 'warn'); return; }

      lastQuestion  = question;
      var modelIds  = Object.keys(selectedIds);

      // warn if > 5
      var total = availModels.length;
      var n     = modelIds.length === 0 ? total : modelIds.length;
      if (n > 5) {
        warningBar.textContent = 'Running ' + n + ' models - this may take several minutes.';
        warningBar.style.display = 'block';
      } else {
        warningBar.style.display = 'none';
      }

      cards = {};
      progressGrid.innerHTML = '';
      setStatus('Starting brainstorm...', 'info');
      setRunning(true);
      input.value = '';

      abortCtrl = new AbortController();

      fetch('/brainstorm/stream', {
        method : 'POST',
        headers: { 'Content-Type': 'application/json' },
        body   : JSON.stringify({ session_id: sid, question: question, model_ids: modelIds }),
        signal : abortCtrl.signal
      }).then(function(res) {
        if (!res.ok) {
          return res.text().then(function(txt){
            setStatus('Error ' + res.status + ': ' + txt.slice(0,120), 'error');
            setRunning(false);
          });
        }
        var reader  = res.body.getReader();
        var decoder = new TextDecoder();
        var buf     = '';

        function pump() {
          return reader.read().then(function(chunk) {
            if (chunk.done) { setRunning(false); return; }
            buf += decoder.decode(chunk.value, { stream: true });
            var parts = buf.split('\n\n');
            buf = parts.pop();
            parts.forEach(function(part) {
              var line = part.trim();
              if (!line || line.charAt(0) === ':') return;
              // strip SSE " " prefix if present
              if (line.slice(0,5) === '') line = line.slice(5).trim();
              try { handleEvent(JSON.parse(line)); } catch(e) {}
            });
            return pump();
          });
        }
        return pump();
      }).catch(function(err) {
        if (err.name !== 'AbortError') {
          setStatus('Connection error: ' + err.message, 'error');
        }
        setRunning(false);
      });
    }

    /* ---- Event handler ----------------------------------------------- */
    function handleEvent(evt) {
      if (!evt || !evt.type) return;

      switch (evt.type) {

        case 'bs_warning':
          warningBar.textContent = evt.message || '';
          warningBar.style.display = 'block';
          break;

        case 'bs_start': {
          var models = evt.models || [];
          setStatus('Running with ' + models.length + ' model' + (models.length !== 1 ? 's' : '') + '...', 'info');
          models.forEach(function(m) {
            var mid   = typeof m === 'string' ? m : (m.id || m.model_id || m);
            var mname = typeof m === 'string' ? m : (m.name || m.display_name || mid);
            ensureCard(mid, mname);
          });
          break;
        }

        case 'bs_phase':
          setStatus(evt.phase || '', 'info');
          break;

        case 'bs_generating': {
          var mid = evt.model_id;
          ensureCard(mid, evt.model_name || mid);
          cardPhase(mid, 'Generating...', 'bsc-badge-generating');
          break;
        }

        case 'bs_generated': {
          var mid = evt.model_id;
          ensureCard(mid, evt.model_name || mid);
          if (evt.error) {
            cardError(mid, evt.error);
          } else {
            cardPhase(mid, 'Generated', 'bsc-badge-done');
            var preview = (evt.answer || '').slice(0, 280).replace(/</g,'&lt;');
            cardBody(mid, '<div class="bsc-answer-preview">' + preview + (evt.answer && evt.answer.length > 280 ? '...' : '') + '</div>');
          }
          break;
        }

        case 'bs_crosscheck': {
          var reviewee = evt.reviewee;
          var reviewer = evt.reviewer;
          var score    = evt.score || 0;
          var pct      = typeof score === 'number' && score <= 1 ? Math.round(score * 100) : Math.round(score);
          if (cards[reviewee]) cardPhase(reviewee, 'Being reviewed...', 'bsc-badge-reviewing');
          ensureCard(reviewee, reviewee);
          cardAddReview(reviewee, getModelName(reviewer), pct, evt.band, evt.critique);
          break;
        }

        case 'bs_promoted':
        case 'bs_promote': {
          var winner = evt.winner;
          var scores = evt.scores || {};
          setStatus('Winner: ' + escHtml(getModelName(winner)), 'ok');
          Object.keys(scores).forEach(function(mid) {
            var s   = scores[mid];
            var sc  = s.score || 0;
            var pct = sc <= 1 ? Math.round(sc * 100) : Math.round(sc);
            ensureCard(mid, mid);
            cardScore(mid, sc <= 1 ? sc : sc / 100, s.band);
            cardPhase(mid, 'Scored: ' + pct + '%', 'bsc-badge-scored');
          });
          cardWinner(winner);
          break;
        }

        case 'bs_stabilise': {
          var round = evt.round || 1;
          var sim   = evt.similarity !== undefined ? Math.round(evt.similarity * 100) : null;
          var winner = evt.winner;
          if (evt.stable) {
            setStatus('Stable after ' + round + ' round' + (round !== 1 ? 's' : '') + (sim !== null ? ' (' + sim + '% match)' : ''), 'ok');
            if (winner && cards[winner]) cardPhase(winner, 'Stable (round ' + round + ')', 'bsc-badge-winner');
          } else {
            setStatus('Refining round ' + round + (sim !== null ? ' - ' + sim + '% similar' : '') + '...', 'info');
            if (winner && cards[winner]) cardPhase(winner, 'Refining... (round ' + round + ')', 'bsc-badge-generating');
          }
          break;
        }

        case 'bs_done': {
          var winner = evt.winner;
          var answer = evt.answer || evt.final_answer || '';
          setStatus('Done! Best answer from: ' + escHtml(getModelName(winner)), 'ok');
          injectIntoChat(answer, winner);
          setTimeout(closeOverlay, 1400);
          break;
        }

        case 'bs_cancelled':
          setStatus('Cancelled.', 'warn');
          break;

        case 'bs_error':
          setStatus('Error: ' + (evt.message || 'unknown'), 'error');
          break;

        default:
          console.log('[brainstorm] event:', evt.type, evt);
      }
    }

    /* ---- Inject into chat -------------------------------------------- */
    function injectIntoChat(answer, winner) {
      var container =
        (window._beaconGetMessagesEl && window._beaconGetMessagesEl()) ||
        document.getElementById('messages') ||
        document.querySelector('.messages-container');

      if (!container) { console.warn('[brainstorm] no messages container'); return; }

      // Build audit rows
      var auditRows = '';
      Object.keys(cards).forEach(function(mid) {
        var c = cards[mid];
        auditRows +=
          '<div class="bsc-audit-card">' +
            '<div class="bsc-audit-name">' + escHtml(c.name) + '</div>' +
            c.scoreWrap.outerHTML +
            c.reviews.outerHTML +
          '</div>';
      });

      var winnerName = getModelName(winner);
      var rendered   = safeRender(answer);

      var bubble = document.createElement('div');
      bubble.className = 'message assistant brainstorm-result';
      bubble.innerHTML =
        '<div class="bs-result-meta">' +
          '<span class="bs-result-badge">Brainstorm</span>' +
          '<span class="bs-result-winner">Best: ' + escHtml(winnerName) + '</span>' +
        '</div>' +
        '<div class="bs-result-body">' + rendered + '</div>' +
        '<details class="bs-audit-details">' +
          '<summary>Show model audit trail (' + Object.keys(cards).length + ' models)</summary>' +
          '<div class="bs-audit-grid">' + auditRows + '</div>' +
        '</details>';

      container.appendChild(bubble);
      setTimeout(function(){ bubble.scrollIntoView({ behavior:'smooth', block:'end' }); }, 50);
    }

    /* ---- Helpers ----------------------------------------------------- */
    function setStatus(text, cls) {
      statusBar.textContent = text;
      statusBar.className   = 'bs-status bs-status-' + (cls || 'info');
    }

    function setRunning(val) {
      isRunning = val;
      input.disabled = val;
      sendBtn.style.display = val ? 'none'        : 'inline-flex';
      stopBtn.style.display = val ? 'inline-flex' : 'none';
    }

    function getSessionId() {
      if (window._beaconSessionId) return window._beaconSessionId;
      try { if (typeof currentSessionId !== 'undefined' && currentSessionId) return currentSessionId; } catch(e) {}
      if (window.sessionId) return window.sessionId;
      var p = new URLSearchParams(window.location.search).get('session');
      return p || null;
    }

    function escHtml(str) {
      return String(str || '')
        .replace(/&/g,'&amp;').replace(/</g,'&lt;')
        .replace(/>/g,'&gt;').replace(/"/g,'&quot;');
    }

    function safeRender(text) {
      if (typeof window._beaconRenderText === 'function') return window._beaconRenderText(text);
      if (typeof window.renderMarkdown    === 'function') return window.renderMarkdown(text);
      return '<pre style="white-space:pre-wrap">' + escHtml(text) + '</pre>';
    }

    console.log('[brainstorm] loaded - per-model card mode');
  });

})();
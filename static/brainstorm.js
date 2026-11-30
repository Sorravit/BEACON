/**
 * brainstorm.js - BEACON Brainstorm Mode v3
 * Auto-select winner + optional override via dropdown
 */
(function () {
  'use strict';

  var STORAGE_KEY    = 'beacon_brainstorm_models';
  var TOGGLE_ID      = 'bs-mode-toggle';
  var MODEL_PANEL_ID = 'bs-model-panel';
  var LIVE_PANEL_ID  = 'bs-live-panel';

  var bsModeActive    = false;
  var isRunning       = false;
  var abortCtrl       = null;
  var availModels     = [];
  var selectedIds     = {};
  var cards           = {};
  var allAnswers      = {};
  var allLabels       = {};
  var lastQuestion    = '';
  var lastWinner      = '';
  var committedBubble = null;
  var committedMid    = '';
  var cardTokenBufs   = {};   // model_id -> accumulated token text for live display

  try {
    JSON.parse(localStorage.getItem(STORAGE_KEY) || '[]')
      .forEach(function(id){ selectedIds[id] = true; });
  } catch(e) {}

  function ready(fn) {
    if (document.readyState !== 'loading') fn();
    else document.addEventListener('DOMContentLoaded', fn);
  }

  ready(function () {
    ['bs-overlay','bs-open-btn','bs-answer-panel'].forEach(function(id){
      var el = document.getElementById(id);
      if (el) el.remove();
    });
    injectToggle();
    injectModelPanel();
    injectLivePanel();
    interceptSend();
    loadModels();
    console.log('[brainstorm] v3 loaded');
  });

  /* --- Toggle button --- */
  function injectToggle() {
    var sendBtn = getSendBtn();
    if (!sendBtn) { setTimeout(injectToggle, 500); return; }
    if (document.getElementById(TOGGLE_ID)) return;
    var btn = document.createElement('button');
    btn.id        = TOGGLE_ID;
    btn.type      = 'button';
    btn.title     = 'Brainstorm - multiple models tackle the same question';
    btn.innerHTML = 'BRAIN';
    btn.textContent = String.fromCodePoint(0x1F9E0);
    btn.style.cssText = 'width:44px;height:44px;background:transparent;border:1.5px solid #44446a;border-radius:10px;color:#888;cursor:pointer;font-size:18px;flex-shrink:0;display:flex;align-items:center;justify-content:center;transition:all .2s;padding:0';
    btn.addEventListener('mouseenter', function(){ if (!bsModeActive) btn.style.background='rgba(99,179,237,.15)'; });
    btn.addEventListener('mouseleave', function(){ if (!bsModeActive) btn.style.background='transparent'; });
    btn.addEventListener('click', toggleBsMode);
    var agentBtn = document.getElementById('agent-mode-toggle');
    if (agentBtn) agentBtn.parentNode.insertBefore(btn, agentBtn);
    else sendBtn.parentNode.insertBefore(btn, sendBtn);
  }

  function toggleBsMode() {
    bsModeActive = !bsModeActive;
    var btn = document.getElementById(TOGGLE_ID);
    if (btn) {
      btn.style.background  = bsModeActive ? '#63b3ed' : 'transparent';
      btn.style.borderColor = bsModeActive ? '#63b3ed' : '#44446a';
      btn.style.color       = bsModeActive ? '#fff'    : '#888';
    }
    var panel = document.getElementById(MODEL_PANEL_ID);
    if (panel) panel.style.display = bsModeActive ? 'flex' : 'none';
    var ta = getTextarea();
    if (ta) ta.placeholder = bsModeActive
      ? String.fromCodePoint(0x1F9E0) + ' Brainstorm - all selected models will tackle this together...'
      : 'Ask me anything... (Enter to send, Shift+Enter for new line)';
    appStatus(bsModeActive ? 'thinking' : 'idle', bsModeActive ? (String.fromCodePoint(0x1F9E0) + ' Brainstorm active - ' + selLabel()) : '');
  }

  /* --- Model panel --- */
  function injectModelPanel() {
    if (document.getElementById(MODEL_PANEL_ID)) return;
    var inputArea = getInputArea();
    if (!inputArea) { setTimeout(injectModelPanel, 500); return; }
    var panel = document.createElement('div');
    panel.id = MODEL_PANEL_ID;
    panel.style.cssText = 'display:none;flex-direction:column;gap:8px;padding:10px 14px;background:#13151f;border-top:1px solid #2e3144;border-bottom:1px solid #2e3144;flex-shrink:0;max-height:220px;overflow:hidden';
    panel.innerHTML =
      '<div style="display:flex;align-items:center;justify-content:space-between;flex-shrink:0">'
      + '<div style="font-size:12px;font-weight:600;color:#94a3b8">🧠 BRAINSTORM MODELS</div>'
      + '<div style="display:flex;gap:6px;align-items:center">'
      + '<button id="bs-sel-all" style="' + miniBtn() + '">✓ All</button>'
      + '<button id="bs-sel-none" style="' + miniBtn() + '">✕ None</button>'
      + '<span id="bs-sel-count" style="font-size:11px;color:#64748b;min-width:100px;text-align:right"></span>'
      + '</div></div>'
      + '<div id="bs-chips" style="display:flex;flex-wrap:wrap;gap:6px;overflow-y:auto;max-height:140px;padding-right:4px"></div>';
    inputArea.parentNode.insertBefore(panel, inputArea);
    document.getElementById('bs-sel-all').addEventListener('click', function(){
      availModels.forEach(function(m){ selectedIds[mid(m)] = true; });
      persist(); renderChips();
    });
    document.getElementById('bs-sel-none').addEventListener('click', function(){
      selectedIds = {}; persist(); renderChips();
    });
  }

  function miniBtn() {
    return 'padding:3px 8px;background:#1e2130;border:1px solid #2e3144;border-radius:6px;color:#94a3b8;font-size:11px;cursor:pointer';
  }

  function renderChips() {
    var container = document.getElementById('bs-chips');
    if (!container) return;
    container.innerHTML = '';
    availModels.forEach(function(m) {
      var id  = mid(m);
      var nm  = mname(m);
      var sel = !!selectedIds[id];
      var chip = document.createElement('div');
      chip.style.cssText = 'display:flex;align-items:center;gap:5px;padding:5px 10px;border-radius:8px;cursor:pointer;font-size:12px;user-select:none;border:1px solid ' + (sel ? '#63b3ed' : '#2e3144') + ';background:' + (sel ? 'rgba(99,179,237,.15)' : '#1a1d27') + ';color:' + (sel ? '#e2e8f0' : '#64748b');
      chip.innerHTML = '<span style="font-size:10px;color:' + (sel ? '#63b3ed' : '#44446a') + '">' + (sel ? '●' : '○') + '</span>' + escHtml(nm);
      chip.addEventListener('click', function(){
        if (selectedIds[id]) delete selectedIds[id]; else selectedIds[id] = true;
        persist(); renderChips();
        if (bsModeActive) appStatus('thinking', String.fromCodePoint(0x1F9E0) + ' Brainstorm active - ' + selLabel());
      });
      container.appendChild(chip);
    });
    var cnt = document.getElementById('bs-sel-count');
    if (cnt) cnt.textContent = selLabel();
  }

  function selLabel() {
    var n = Object.keys(selectedIds).length;
    return n === 0 ? 'All models (' + availModels.length + ')' : n + ' model' + (n > 1 ? 's' : '') + ' selected';
  }

  function persist() {
    try { localStorage.setItem(STORAGE_KEY, JSON.stringify(Object.keys(selectedIds))); } catch(e) {}
  }

  /* --- Live progress panel --- */
  function injectLivePanel() {
    if (document.getElementById(LIVE_PANEL_ID)) return;
    var anchor = document.getElementById(MODEL_PANEL_ID) || getInputArea();
    if (!anchor) { setTimeout(injectLivePanel, 600); return; }
    var panel = document.createElement('div');
    panel.id = LIVE_PANEL_ID;
    panel.style.cssText = 'display:none;flex-direction:column;gap:8px;padding:12px 14px;background:#0f1119;border-top:1px solid #2e3144;flex-shrink:0;max-height:40vh;overflow-y:auto;z-index:10';
    panel.innerHTML =
      '<div style="display:flex;align-items:center;justify-content:space-between;flex-shrink:0">'
      + '<div id="bs-live-status" style="font-size:12px;color:#63b3ed;font-weight:600">Starting...</div>'
      + '<button id="bs-stop-btn" style="' + miniBtn() + ';color:#f87171;border-color:#7f1d1d;display:none">■ Stop</button>'
      + '</div>'
      + '<div id="bs-cards-grid" style="display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:8px"></div>';
    anchor.parentNode.insertBefore(panel, anchor);
    document.getElementById('bs-stop-btn').addEventListener('click', stopBrainstorm);
  }

  /* --- Intercept send --- */
  function interceptSend() {
    document.addEventListener('keydown', function(e) {
      if (!bsModeActive || isRunning || e.key !== 'Enter' || e.shiftKey) return;
      var ta = getTextarea();
      if (document.activeElement === ta) {
        e.preventDefault(); e.stopImmediatePropagation();
        var q = ta.value.trim();
        if (q) { ta.value = ''; ta.style.height = ''; sendBrainstorm(q); }
      }
    }, true);
    document.addEventListener('click', function(e) {
      if (!bsModeActive || isRunning) return;
      var sb = getSendBtn();
      if (sb && (e.target === sb || sb.contains(e.target))) {
        e.preventDefault(); e.stopImmediatePropagation();
        var ta = getTextarea();
        if (ta) { var q = ta.value.trim(); if (q) { ta.value=''; ta.style.height=''; sendBrainstorm(q); } }
      }
    }, true);
  }

  /* --- Load models --- */
  function loadModels() {
    fetch('/models').then(function(r){ return r.json(); }).then(function(data){
      availModels = Array.isArray(data) ? data : (data.models || []);
      var valid = {};
      availModels.forEach(function(m){ valid[mid(m)] = true; });
      Object.keys(selectedIds).forEach(function(id){ if (!valid[id]) delete selectedIds[id]; });
      renderChips();
    }).catch(function(e){ console.error('[brainstorm] loadModels:', e); });
  }

  /* --- Chat context --- */
  function getChatContext() {
    var cache = [];
    try {
      if (typeof _sessionMsgCache !== 'undefined' && Array.isArray(_sessionMsgCache)) cache = _sessionMsgCache;
      else if (window._beaconMsgCache && Array.isArray(window._beaconMsgCache)) cache = window._beaconMsgCache;
    } catch(e) {}
    return cache
      .filter(function(m){ return m && m.role && m.content; })
      .map(function(m){ return { role: m.role, content: m.content }; });
  }

  /* --- Send brainstorm --- */
  function sendBrainstorm(question) {
    if (!question || isRunning) return;
    var sid = getSessionId();
    if (!sid) {
      // Draft chat: create the server session on first use, then retry.
      if (typeof window._beaconEnsureSession === 'function') {
        window._beaconEnsureSession().then(function(){ sendBrainstorm(question); })
          .catch(function(){ liveStatus('Could not create session', 'error'); });
      } else { liveStatus('No active session', 'error'); }
      return;
    }
    cards = {}; allAnswers = {}; allLabels = {}; cardTokenBufs = {}; lastQuestion = question;
    lastWinner = ''; committedBubble = null; committedMid = '';
    appendUserBubble(question);
    var context = getChatContext();
    var grid = document.getElementById('bs-cards-grid');
    if (grid) grid.innerHTML = '';
    showLive(true);
    liveStatus('Starting brainstorm...', 'info');
    setRunning(true);
    abortCtrl = new AbortController();
    fetch('/brainstorm/stream', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: sid, question: question, model_ids: Object.keys(selectedIds), context: context }),
      signal: abortCtrl.signal,
    }).then(function(res) {
      if (!res.ok) return res.text().then(function(t){ liveStatus('Error ' + res.status + ': ' + t.slice(0,120), 'error'); setRunning(false); });
      var reader = res.body.getReader();
      var decoder = new TextDecoder();
      var buf = '';
      function pump() {
        return reader.read().then(function(chunk) {
          if (chunk.done) { setRunning(false); return; }
          buf += decoder.decode(chunk.value, { stream: true });
          var parts = buf.split('\n\n');
          buf = parts.pop();
          parts.forEach(function(part) {
            var line = part.trim();
            if (!line || line[0] === ':') return;
            if (line.slice(0,5) === 'data:') line = line.slice(5).trim();
            try { handleEvent(JSON.parse(line)); }
            catch(ex) { console.warn('[brainstorm] parse:', ex.message, line.slice(0,60)); }
          });
          return pump();
        });
      }
      return pump();
    }).catch(function(err) {
      if (err.name !== 'AbortError') liveStatus('Connection error: ' + err.message, 'error');
      setRunning(false);
    });
  }

  function stopBrainstorm() {
    if (abortCtrl) { abortCtrl.abort(); abortCtrl = null; }
    var sid = getSessionId();
    if (sid) fetch('/brainstorm/cancel/' + sid, { method: 'DELETE' }).catch(function(){});
    liveStatus('Stopped.', 'warn');
    setRunning(false);
  }

  /* --- SSE event handler --- */
  function handleEvent(evt) {
    if (!evt || !evt.type) return;
    switch (evt.type) {
      case 'bs_start': {
        var models = evt.models || [];
        liveStatus('⚡ Generating with ' + models.length + ' model' + (models.length!==1?'s':'') + '...', 'info');
        models.forEach(function(m) {
          var id = typeof m==='string' ? m : (m.id||m.model_id||m.name||m);
          var nm = typeof m==='string' ? m : (m.label||m.name||m.display_name||id);
          ensureCard(id, nm);
        });
        break;
      }
      case 'bs_phase':
        liveStatus(phaseLabel(evt.phase), 'info');
        break;
      case 'bs_token': {
        var id = evt.model_id;
        var tok = evt.token || '';
        if (!cardTokenBufs[id]) cardTokenBufs[id] = '';
        cardTokenBufs[id] += tok;
        ensureCard(id, id);
        var c = cards[id];
        if (c) {
          // Update live text area inside card body
          var liveEl = c.body.querySelector('.bsc-live-text');
          if (!liveEl) {
            c.body.innerHTML = '<div class="bsc-live-text" style="font-size:11px;color:#94a3b8;line-height:1.5;white-space:pre-wrap;word-break:break-word;max-height:120px;overflow-y:auto"></div>';
            liveEl = c.body.querySelector('.bsc-live-text');
          }
          if (liveEl) {
            liveEl.textContent = cardTokenBufs[id];
            liveEl.scrollTop = liveEl.scrollHeight;
          }
        }
        break;
      }
      case 'bs_generating': {
        var id = evt.model_id;
        ensureCard(id, evt.model_name||evt.model_label||id);
        cardPhase(id, 'Generating...', 'generating');
        break;
      }
      case 'bs_generated': {
        var id = evt.model_id;
        ensureCard(id, evt.model_name||evt.model_label||id);
        if (evt.error) { cardError(id, evt.error); }
        else {
          cardPhase(id, 'Done ✓', 'done');
          // Show full streamed text (already in cardTokenBufs) or fallback to answer slice
          var finalText = cardTokenBufs[id] || (evt.answer||'').slice(0, 200);
          var showEllipsis = !cardTokenBufs[id] && evt.answer && evt.answer.length > 200;
          cardBody(id, '<div class="bsc-live-text" style="font-size:11px;color:#94a3b8;line-height:1.5;white-space:pre-wrap;word-break:break-word;max-height:120px;overflow-y:auto">' + escHtml(finalText) + (showEllipsis ? '...' : '') + '</div>');
        }
        break;
      }
      case 'bs_crosscheck': {
        var reviewee = evt.reviewee;
        var reviewer = evt.reviewer;
        var pct = evt.score <= 1 ? Math.round(evt.score*100) : Math.round(evt.score||0);
        ensureCard(reviewee, reviewee);
        cardPhase(reviewee, 'Being reviewed...', 'reviewing');
        cardAddReview(reviewee, getModelName(reviewer), pct, evt.band, evt.critique);
        break;
      }
      case 'bs_promoted':
      case 'bs_promote': {
        var winner = evt.winner;
        var scores = evt.scores || {};
        lastWinner = winner;
        liveStatus('🏆 Winner: ' + escHtml(getModelName(winner)), 'ok');
        Object.keys(scores).forEach(function(id) {
          var s = scores[id];
          var sc = s.score || 0;
          var pct = sc <= 1 ? Math.round(sc*100) : Math.round(sc);
          ensureCard(id, id);
          cardScore(id, sc<=1?sc:sc/100, s.band);
          cardPhase(id, pct+'%', 'scored');
        });
        cardWinner(winner);
        break;
      }
      case 'bs_stabilise': {
        var round = evt.round || 1;
        var sim = evt.similarity !== undefined ? Math.round(evt.similarity*100) : null;
        if (evt.stable) {
          liveStatus('✓ Stable after ' + round + ' round' + (round>1?'s':'') + (sim!==null?' ('+sim+'% similarity)':''), 'ok');
          if (evt.winner && cards[evt.winner]) cardPhase(evt.winner, 'Stable ✓', 'winner');
        } else {
          liveStatus('🔄 Refining round ' + round + (sim!==null?' - '+sim+'% similar':'') + '...', 'info');
          if (evt.winner && cards[evt.winner]) cardPhase(evt.winner, 'Refining r'+round+'...', 'generating');
        }
        break;
      }
      case 'bs_done': {
        var winner = evt.winner;
        var answer = evt.answer || evt.final_answer || '';
        var allAns = evt.all_answers || {};
        lastWinner = winner;
        allAnswers  = allAns;
        if (answer && winner && !allAnswers[winner]) allAnswers[winner] = answer;
        liveStatus('✓ Done! Best: ' + escHtml(getModelName(winner)) + ' — select an answer below', 'ok');
        setRunning(false);
        // Show compare panel instead of auto-committing immediately
        setTimeout(function() { showComparePanel(); }, 400);
        break;
      }
      case 'bs_warning': liveStatus('⚠ ' + (evt.message||''), 'warn'); break;
      case 'bs_cancelled': liveStatus('Cancelled.', 'warn'); setRunning(false); break;
      case 'bs_error': liveStatus('Error: ' + (evt.message||'unknown'), 'error'); setRunning(false); break;
      default: console.log('[brainstorm] unhandled:', evt.type);
    }
  }

  /* --- Compare Panel --- */
  var comparePanel = null;

  function showComparePanel() {
    if (comparePanel) comparePanel.remove();
    var modelIds = Object.keys(allAnswers);
    if (!modelIds.length) { autoCommitAnswer(lastWinner, allAnswers[lastWinner] || ''); return; }

    // Sort: winner first
    modelIds.sort(function(a,b){ return a===lastWinner?-1:b===lastWinner?1:0; });

    var panel = document.createElement('div');
    panel.id = 'bs-compare-panel';
    panel.style.cssText = 'background:#0a0f1a;border-top:2px solid #63b3ed;flex-shrink:0;display:flex;flex-direction:column;max-height:55vh;overflow:hidden;z-index:20';

    // Header
    var hdr = document.createElement('div');
    hdr.style.cssText = 'display:flex;align-items:center;justify-content:space-between;padding:8px 14px;background:#0f1119;border-bottom:1px solid #2e3144;flex-shrink:0';
    hdr.innerHTML = '<span style="font-size:12px;font-weight:600;color:#e2e8f0">📊 Compare all answers — click a card to use it</span>'
      + '<div style="display:flex;gap:8px">'
      + '<button id="bscp-dismiss-btn" style="background:#1e2130;color:#94a3b8;border:1px solid #2e3144;border-radius:6px;padding:5px 10px;font-size:12px;cursor:pointer">✕</button>'
      + '</div>';
    panel.appendChild(hdr);

    // Cards grid
    var grid = document.createElement('div');
    grid.style.cssText = 'display:flex;flex-direction:row;gap:10px;padding:10px 14px;overflow-x:auto;overflow-y:hidden;flex:1';

    var selectedCompareMid = lastWinner;

    modelIds.forEach(function(id) {
      var ans = allAnswers[id];
      var rawAnswer = (typeof ans === 'object' && ans !== null) ? (ans.answer || '') : (ans || '');
      var score = (typeof ans === 'object' && ans !== null) ? ans.score : null;
      var label = getModelName(id);
      var isWin = id === lastWinner;
      var pct = score != null ? (score <= 1 ? Math.round(score*100) : Math.round(score)) : null;
      var scoreColor = pct != null ? (pct>=70?'#10b981':pct>=40?'#f59e0b':'#ef4444') : '#64748b';

      var card = document.createElement('div');
      card.dataset.mid = id;
      card.style.cssText = 'flex:0 0 300px;max-width:340px;display:flex;flex-direction:column;background:#13151f;border:2px solid '+(isWin?'#f59e0b':'#2e3144')+';border-radius:10px;cursor:pointer;transition:border-color .15s,box-shadow .15s;overflow:hidden';
      if (id === selectedCompareMid) card.style.borderColor = '#63b3ed';

      var cardHdr = document.createElement('div');
      cardHdr.style.cssText = 'display:flex;align-items:center;gap:6px;padding:7px 10px;background:#1a1d27;flex-shrink:0;flex-wrap:wrap';
      cardHdr.innerHTML = '<span style="font-size:12px;font-weight:600;color:#e2e8f0;flex:1">' + escHtml(label) + '</span>'
        + (isWin ? '<span style="background:#d97706;color:#000;font-size:10px;font-weight:700;padding:2px 6px;border-radius:4px">🏆 Winner</span>' : '')
        + (pct != null ? '<span style="font-size:11px;font-weight:700;color:'+scoreColor+'">'+pct+'%</span>' : '');

      var cardBody = document.createElement('div');
      cardBody.style.cssText = 'flex:1;padding:8px 10px;font-size:12px;color:#94a3b8;overflow-y:auto;max-height:280px;line-height:1.6;white-space:pre-wrap;word-break:break-word';
      cardBody.textContent = rawAnswer || '(no answer)';

      card.appendChild(cardHdr);
      card.appendChild(cardBody);

      card.addEventListener('click', function() {
        // Single-click selects the preferred answer, commits it, and dismisses
        // the compare panel so the multiple-selection window disappears.
        var rawAnswer = allAnswers[id];
        var finalAnswer = (typeof rawAnswer === 'object' && rawAnswer !== null) ? (rawAnswer.answer || '') : (rawAnswer || '');
        hideComparePanel();
        autoCommitAnswer(id, finalAnswer);
      });

      if (id === selectedCompareMid) {
        card.style.boxShadow = '0 0 0 3px rgba(99,179,237,.25)';
      }

      grid.appendChild(card);
    });

    panel.appendChild(grid);

    // Wire buttons
    panel.querySelector('#bscp-dismiss-btn').addEventListener('click', function() {
      var rawAnswer = allAnswers[lastWinner];
      var finalAnswer = (typeof rawAnswer === 'object' && rawAnswer !== null) ? (rawAnswer.answer || '') : (rawAnswer || '');
      hideComparePanel();
      autoCommitAnswer(lastWinner, finalAnswer);
    });

    // Insert before live panel
    var livePanel = document.getElementById('bs-live-panel');
    if (livePanel && livePanel.parentNode) {
      livePanel.parentNode.insertBefore(panel, livePanel);
    } else {
      var inputArea = getInputArea();
      if (inputArea && inputArea.parentNode) inputArea.parentNode.insertBefore(panel, inputArea);
    }
    comparePanel = panel;
    panel.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  }

  function hideComparePanel() {
    if (comparePanel) { comparePanel.remove(); comparePanel = null; }
  }

  /* --- Auto-commit + Change Answer --- */
  function autoCommitAnswer(winner, answer) {
    committedMid = winner;
    // Hide the live "process" panel — once an answer is committed to the chat,
    // the progress/cards window is no longer needed. It is re-shown and reset
    // by the next brainstorm run via showLive(true).
    showLive(false);
    // Save FIRST - get server ts back - THEN inject bubble with correct ts
    saveToSession(winner, answer, function(ok, serverTs) {
      committedBubble = injectBubble(winner, answer, true, serverTs);
      attachChangeBar(committedBubble, winner);
      if (!ok) console.error('[brainstorm] autoCommit save failed');
    });
  }

  function saveToSession(selectedMid, answer, cb) {
    var sid = getSessionId();
    var labels = {};
    Object.keys(allAnswers).forEach(function(id) { labels[id] = getModelName(id); });
    fetch('/brainstorm/select', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        session_id:     sid,
        question:       lastQuestion,
        answer:         answer,
        winner:         lastWinner,
        selected_model: selectedMid,
        model_label:    getModelName(selectedMid),
        all_answers:    allAnswers,
        all_labels:     labels,
      }),
    }).then(function(r){ return r.json(); }).then(function(data){
      if (data.status === 'saved') {
        if (typeof loadSessions === 'function') loadSessions();
        cb(true, data.message_ts || null);
      } else { cb(false, null); }
    }).catch(function(e){ console.error('[brainstorm] save:', e); cb(false, null); });
  }

  function injectBubble(selectedMid, answer, isAuto, serverTs) {
    var container = getMessagesEl();
    if (!container) return null;
    var isWin = selectedMid === lastWinner;
    var nm    = getModelName(selectedMid);
    var cnt   = Object.keys(allAnswers).length;
    var auditRows = '';
    Object.keys(cards).forEach(function(id) {
      var c = cards[id];
      auditRows += '<div style="display:flex;align-items:center;gap:8px;padding:6px 10px;background:#13151f;border:1px solid ' + (id===lastWinner?'#f59e0b':'#2e3144') + ';border-radius:8px">'
        + '<span style="font-size:11px;color:#e2e8f0;flex:1">' + (id===lastWinner?'🏆 ':'') + escHtml(c.name) + '</span>'
        + '</div>';
    });
    var bubble = document.createElement('div');
    bubble.className = 'msg assistant';
    bubble.dataset.bsBubble = '1';
    var _bsTs = serverTs || new Date().toISOString();
    bubble.dataset.bsTs = _bsTs;
    bubble.style.cssText = 'border-left:3px solid ' + (isWin?'#f59e0b':'#63b3ed') + ';position:relative';
    bubble.innerHTML =
      '<div class="avatar" style="color:#63b3ed">🧠</div>'
      + '<div class="content">'
      + '<div class="bs-bubble-header" style="display:flex;align-items:center;gap:8px;margin-bottom:8px;flex-wrap:wrap">'
      + '<span style="font-size:11px;font-weight:700;background:#1e3a5f;color:#63b3ed;padding:2px 8px;border-radius:10px">🧠 Brainstorm</span>'
      + '<span class="bs-bubble-model" style="font-size:11px;color:#94a3b8">Answer by: <strong style="color:' + (isWin?'#f59e0b':'#63b3ed') + '">' + escHtml(nm) + '</strong>' + (isWin?' 🏆':' (manual pick)') + '</span>'
      + (cnt>1 ? '<span style="font-size:11px;color:#44446a">' + cnt + ' models compared</span>' : '')
      + '</div>'
      + '<div class="bs-bubble-body">' + safeRender(answer) + '</div>'
      + (cnt>1 ? '<details style="margin-top:10px"><summary style="font-size:11px;color:#64748b;cursor:pointer;list-style:none;padding:3px 0">▶ Show model scores &amp; audit</summary><div style="display:flex;flex-wrap:wrap;gap:6px;margin-top:8px">' + auditRows + '</div></details>' : '')
      + '</div>';
    container.appendChild(bubble);
    scrollBottom();
    return bubble;
  }

  function attachChangeBar(bubble, currentMid) {
    if (!bubble) return;
    var old = bubble.querySelector('.bs-change-bar');
    if (old) old.remove();
    var modelIds = Object.keys(allAnswers);
    if (modelIds.length < 2) return;
    modelIds.sort(function(a,b){ return a===lastWinner?-1:b===lastWinner?1:0; });
    var bar = document.createElement('div');
    bar.className = 'bs-change-bar';
    bar.style.cssText = 'margin-top:10px;padding:8px 12px;background:#0d1117;border:1px solid #2e3144;border-radius:8px;display:flex;align-items:center;gap:10px;flex-wrap:wrap';
    var label = document.createElement('span');
    label.style.cssText = 'font-size:11px;color:#64748b;flex-shrink:0';
    label.textContent = 'Answer from:';
    var select = document.createElement('select');
    select.style.cssText = 'background:#1a1d27;border:1px solid #2e3144;border-radius:6px;color:#e2e8f0;font-size:12px;padding:4px 8px;cursor:pointer;flex:1;min-width:0';
    modelIds.forEach(function(id) {
      var opt = document.createElement('option');
      opt.value = id;
      opt.textContent = getModelName(id) + (id===lastWinner?' \u{1F3C6}':'');
      if (id === currentMid) opt.selected = true;
      select.appendChild(opt);
    });
    var status = document.createElement('span');
    status.style.cssText = 'font-size:11px;color:#10b981;flex-shrink:0';
    status.textContent = currentMid===lastWinner ? '\u2713 Auto-selected winner' : '\u2713 Manual pick';
    select.addEventListener('change', function() {
      var newMid    = select.value;
      var newAnswer = allAnswers[newMid];
      if (!newAnswer || newMid === committedMid) return;
      var _bsTs2 = bubble.dataset && bubble.dataset.bsTs;
      committedMid = newMid;
      status.style.color = '#f59e0b';
      status.textContent = 'Switching...';
      select.disabled = true;
      // Manual pick: call update_selection directly - no new session message
      if (!_bsTs2) { status.style.color='#ef4444'; status.textContent='\u2717 No ts'; select.disabled=false; return; }
      fetch('/brainstorm/update_selection', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ session_id: getSessionId(), message_ts: _bsTs2, selected_model: newMid, answer: newAnswer }),
      }).then(function(r){ return r.json(); }).then(function(data) {
        select.disabled = false;
        if (data.status === 'updated') {
          committedMid = newMid;
          updateBubble(bubble, newMid, newAnswer);
          status.style.color = '#10b981';
          status.textContent = '\u2713 ' + (newMid===lastWinner ? 'Winner' : 'Manual pick');
          attachChangeBar(bubble, newMid);
          if (typeof loadSessions === 'function') loadSessions();
        } else {
          status.style.color = '#ef4444';
          status.textContent = '\u2717 Failed: ' + (data.message||'unknown');
        }
      }).catch(function(e) {
        select.disabled = false;
        status.style.color = '#ef4444';
        status.textContent = '\u2717 Connection error';
        console.error('[brainstorm] update_selection error:', e);
      });
    });
    bar.appendChild(label);
    bar.appendChild(select);
    bar.appendChild(status);
    var content = bubble.querySelector('.content');
    if (content) content.appendChild(bar);
  }

  function updateBubble(bubble, selectedMid, answer) {
    if (!bubble) return;
    var isWin = selectedMid === lastWinner;
    var nm    = getModelName(selectedMid);
    bubble.style.cssText = 'border-left:3px solid ' + (isWin?'#f59e0b':'#63b3ed') + ';position:relative';
    var modelBadge = bubble.querySelector('.bs-bubble-model');
    if (modelBadge) modelBadge.innerHTML = 'Answer by: <strong style="color:' + (isWin?'#f59e0b':'#63b3ed') + '">' + escHtml(nm) + '</strong>' + (isWin?' \u{1F3C6}':' (manual pick)');
    var body = bubble.querySelector('.bs-bubble-body');
    if (body) body.innerHTML = safeRender(answer);
  }

  /* --- Card helpers --- */
  var BADGE_COLOR = { waiting:'#44446a', generating:'#3b82f6', reviewing:'#f59e0b', done:'#10b981', scored:'#8b5cf6', winner:'#f59e0b', error:'#ef4444' };

  function ensureCard(id, nm) {
    if (cards[id]) return cards[id];
    var grid = document.getElementById('bs-cards-grid');
    if (!grid) return null;
    var el = document.createElement('div');
    el.style.cssText = 'background:#13151f;border:1px solid #2e3144;border-radius:10px;padding:10px 12px;display:flex;flex-direction:column;gap:6px;transition:border-color .3s,box-shadow .3s;min-width:0';
    el.innerHTML =
      '<div style="display:flex;align-items:center;justify-content:space-between;gap:6px">'
      + '<div class="bsc-name" style="font-size:12px;font-weight:600;color:#e2e8f0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">' + escHtml(nm||id) + '</div>'
      + '<div class="bsc-badge" style="font-size:10px;font-weight:600;padding:2px 7px;border-radius:10px;background:#44446a;color:#fff;flex-shrink:0">waiting</div>'
      + '</div>'
      + '<div class="bsc-phase" style="font-size:11px;color:#64748b">Queued...</div>'
      + '<div class="bsc-body"></div>'
      + '<div class="bsc-reviews"></div>'
      + '<div class="bsc-score" style="display:none"></div>';
    grid.appendChild(el);
    cards[id] = { el:el, badge:el.querySelector('.bsc-badge'), phase:el.querySelector('.bsc-phase'), body:el.querySelector('.bsc-body'), reviews:el.querySelector('.bsc-reviews'), score:el.querySelector('.bsc-score'), name:nm||id };
    return cards[id];
  }

  function cardPhase(id, text, key) { var c=cards[id]; if(!c) return; c.phase.innerHTML=escHtml(text); c.badge.innerHTML=escHtml(key); c.badge.style.background=BADGE_COLOR[key]||'#44446a'; }
  function cardBody(id, html) { var c=cards[id]; if(!c) return; c.body.innerHTML=html; }

  function cardAddReview(id, reviewerName, pct, band, critique) {
    var c = cards[id]; if (!c) return;
    var color = pct>=70?'#10b981':pct>=40?'#f59e0b':'#ef4444';
    var row = document.createElement('div');
    row.style.cssText = 'border-top:1px solid #1e2130;padding-top:5px;margin-top:4px;font-size:11px';
    row.innerHTML = '<div style="display:flex;align-items:center;gap:6px;margin-bottom:3px">'
      + '<span style="color:#94a3b8;flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">' + escHtml(reviewerName) + '</span>'
      + '<span style="color:' + color + ';font-weight:700">' + pct + '%</span>'
      + (band?'<span style="color:'+color+';opacity:.7">'+escHtml(band)+'</span>':'')
      + '</div>'
      + (critique?'<div style="color:#64748b;font-size:10px;line-height:1.4">' + escHtml((critique||'').slice(0,120)) + (critique.length>120?'...':'') + '</div>':'');
    c.reviews.appendChild(row);
  }

  function cardScore(id, score, band) {
    var c = cards[id]; if (!c) return;
    var pct   = Math.round((score||0)*100);
    var color = pct>=70?'#10b981':pct>=40?'#f59e0b':'#ef4444';
    c.score.style.display = '';
    c.score.innerHTML = '<div style="font-size:11px;color:#94a3b8;margin-bottom:4px">Score: <strong style="color:'+color+'">' + pct + '%</strong>' + (band?'<span style="color:'+color+';opacity:.7"> '+escHtml(band)+'</span>':'') + '</div>'
      + '<div style="height:4px;background:#1e2130;border-radius:2px;overflow:hidden"><div style="height:4px;width:'+pct+'%;background:'+color+';border-radius:2px;transition:width .6s"></div></div>';
  }

  function cardWinner(id) { var c=cards[id]; if(!c) return; c.el.style.borderColor='#f59e0b'; c.el.style.boxShadow='0 0 12px rgba(245,158,11,.25)'; c.badge.textContent='winner'; c.badge.style.background='#d97706'; }
  function cardError(id, msg) { var c=cards[id]; if(!c) return; c.el.style.borderColor='#7f1d1d'; c.badge.textContent='error'; c.badge.style.background='#ef4444'; c.body.innerHTML='<div style="font-size:11px;color:#f87171">'+escHtml(msg)+'</div>'; }

  function getModelName(id) {
    if (cards[id] && cards[id].name) return cards[id].name;
    for (var i=0;i<availModels.length;i++) { var m=availModels[i]; if (mid(m)===id) return mname(m); }
    return id;
  }

  /* --- UI helpers --- */
  function showLive(visible) { var p=document.getElementById(LIVE_PANEL_ID); if(p) p.style.display=visible?'flex':'none'; }

  function liveStatus(text, cls) {
    var el = document.getElementById('bs-live-status');
    if (!el) return;
    var colors = { info:'#63b3ed', ok:'#10b981', warn:'#f59e0b', error:'#ef4444' };
    el.innerHTML = escHtml(text);
    el.style.color  = colors[cls] || '#63b3ed';
  }

  function setRunning(val) {
    isRunning = val;
    var sb = document.getElementById('bs-stop-btn');
    if (sb) sb.style.display = val ? 'inline-flex' : 'none';
    var ta = getTextarea(); if (ta) ta.disabled = val;
    var btn = getSendBtn(); if (btn) btn.style.opacity = val ? '0.4' : '1';
  }

  function appStatus(state, text) {
    if (typeof setStatus === 'function') { try { setStatus(state, text); } catch(e) {} }
    var dot  = document.getElementById('status-dot');
    var span = document.getElementById('status-text');
    if (dot)       dot.className   = 'status-dot ' + (state==='thinking'?'active':'');
    if (span&&text) span.textContent = text;
  }

  function appendUserBubble(question) {
    var container = getMessagesEl(); if (!container) return;
    var empty = container.querySelector('.empty-state'); if (empty) empty.style.display = 'none';
    var b = document.createElement('div');
    b.className = 'msg user';
    b.innerHTML = '<div class="avatar">👤</div><div class="content">' + escHtml(question) + '</div>';
    container.appendChild(b);
    scrollBottom();
  }

  function phaseLabel(p) {
    return {generate:'⚡ Generating answers...', crosscheck:'🔍 Cross-checking models...', promote:'🏆 Selecting best answer...', stabilise:'🔄 Stabilising...'}[p] || ('Phase: '+p);
  }

  function getInputArea()  { return document.querySelector('.input-area') || document.querySelector('#input-area'); }
  function getTextarea()   { return document.getElementById('user-input') || document.querySelector('textarea'); }
  function getMessagesEl() { return document.getElementById('messages') || document.querySelector('.messages'); }
  function getSendBtn()    { return document.getElementById('send-btn') || document.querySelector('.send-btn') || document.querySelector('button[type="submit"]'); }

  function getSessionId() {
    try { if (typeof currentSessionId !== 'undefined' && currentSessionId) return currentSessionId; } catch(e) {}
    if (window._beaconSessionId) return window._beaconSessionId;
    if (window.sessionId)        return window.sessionId;
    return new URLSearchParams(window.location.search).get('session') || null;
  }

  function scrollBottom() { var el=getMessagesEl(); if(el) setTimeout(function(){ el.scrollTop=el.scrollHeight; },50); }
  function mid(m)   { return m.id||m.model_id||m.name||m; }
  function mname(m) { return m.label||m.display_name||m.name||mid(m); }
  function escHtml(s) { return String(s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;'); }

  function safeRender(text) {
    if (typeof window._beaconRenderText === 'function') return window._beaconRenderText(text);
    if (typeof window.renderMarkdown    === 'function') return window.renderMarkdown(text);
    try { if (typeof renderMarkdown     === 'function') return renderMarkdown(text); } catch(e) {}
    return '<pre style="white-space:pre-wrap;font-size:13px">' + escHtml(text) + '</pre>';
  }

})();

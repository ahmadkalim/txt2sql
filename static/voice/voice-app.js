/* Voice Analyst UI integration for SQL & Analytics Console v2 */
(function () {
  const SESSION_ID = 'voice_' + Math.random().toString(36).slice(2, 10);
  let selectedModel = 'auto';
  let selectedTts = 'auto';
  let selectedLang = 'auto';
  let localOnly = !navigator.onLine;
  let lastSql = '';
  let lastFillerIdx = -1;
  let fillersCache = { en: [], ar: [] };
  let activeAudio = null;
  let activeAbort = null;
  let audioQueue = [];
  let isSpeaking = false;
  let isRecording = false;
  let liveCallMode = false;
  let turnCompleted = false;
  let hudVisible = false;
  let currentLang = 'en';
  let fillerScheduled = false;

  function esc(v) {
    return String(v == null ? '' : v).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  }

  function showToast(msg) {
    const el = document.createElement('div');
    el.className = 'va-toast';
    el.textContent = msg;
    document.body.appendChild(el);
    setTimeout(() => el.remove(), 3500);
  }

  function injectUI() {
    const header = document.querySelector('header');
    const aside = document.querySelector('aside');
    const main = document.querySelector('main');
    if (!header || !aside || !main) return;

    // Header buttons
    const btnVoice = document.createElement('button');
    btnVoice.className = 'btn primary';
    btnVoice.id = 'btn-voice-toggle';
    btnVoice.textContent = '🎙️ Voice Analyst';

    const btnHealth = document.createElement('button');
    btnHealth.className = 'btn';
    btnHealth.id = 'btn-voice-health';
    btnHealth.textContent = '🩺 Demo Health Check';

    const spacer = header.querySelector('.spacer');
    header.insertBefore(btnVoice, spacer ? spacer.nextSibling : null);
    header.insertBefore(btnHealth, btnVoice.nextSibling);

    // Sidebar: ONE unified Voice & Model selector + Language selector
    const sideSec = document.createElement('div');
    sideSec.innerHTML = `
      <div class="sec-title">Voice &amp; Model</div>
      <select id="va-unified-select">
        <option value="auto|auto">Auto (Gemini / Groq + ElevenLabs)</option>
        <option value="gemini_flash|elevenlabs">Gemini 2.5 Flash + ElevenLabs Voice</option>
        <option value="gemini_flash|edge_tts">Gemini 2.5 Flash + Edge-TTS / OS</option>
        <option value="groq_qwen|elevenlabs">Groq Qwen 3.8 27B + ElevenLabs Voice</option>
        <option value="groq_gpt_oss_120b|elevenlabs">Groq GPT-OSS 120B + ElevenLabs Voice</option>
        <option value="groq_gpt_oss_20b|edge_tts">Groq GPT-OSS 20B + Edge-TTS / OS</option>
        <option value="openrouter_free|edge_tts">OpenRouter Free + Edge-TTS / OS</option>
        <option value="gemini_flash|vapi">Vapi Live Call Bridge (Gemini)</option>
        <option value="auto|os_voice">Local OS / Browser Voice Only</option>
      </select>
      <div class="va-model-list" id="va-model-list"></div>
      <div style="margin-top:8px;">
        <div class="sec-title">Voice Language</div>
        <select id="va-lang-select">
          <option value="auto" selected>Auto (Whisper EN/AR)</option>
          <option value="en">English (EN)</option>
          <option value="ar">العربية (MSA / Gulf)</option>
        </select>
      </div>
    `;
    aside.insertBefore(sideSec, aside.firstChild);

    // Voice Panel inside <main>
    const panel = document.createElement('section');
    panel.className = 'va-panel';
    panel.id = 'va-panel';
    panel.innerHTML = `
      <div class="va-offline-banner" id="va-offline-banner">
        ⚠️ Network connection lost — switched automatically to local-only mode (contains_data &amp; local STT/TTS).
      </div>
      <div class="va-top-row">
        <div class="va-orb-wrap">
          <canvas class="va-orb-canvas" id="va-orb" width="120" height="120"></canvas>
          <span class="va-state-badge" id="va-state-badge">idle</span>
        </div>
        <div class="va-controls">
          <div class="va-btn-row">
            <button class="va-ptt-btn" id="va-ptt">🎙️ Click to Speak / Click to Send</button>
            <button class="btn" id="va-call-btn">📞 Hands-Free Loop: OFF</button>
            <button class="btn" id="va-wake-btn">👂 Wake Word: OFF ("Hey Analyst" / "يا محلل")</button>
            <button class="btn" id="va-stop-btn">⏹ Stop / Barge-in</button>
            <button class="btn" id="va-hud-btn">⏱️ Latency HUD (L)</button>
            <span class="pill" id="va-active-pill">🧠 Auto | 🔊 Auto</span>
          </div>
          <div class="va-transcript" id="va-transcript">Ready. Press Push-to-Talk, say "Hey Analyst" / "يا محلل", or type below.</div>
          <div class="va-type-row">
            <input id="va-type-input" type="text" placeholder="Type a question or correction, then press Enter…" autocomplete="off">
            <button class="btn" id="va-type-send">Ask</button>
          </div>
          <div class="va-chips" id="va-chips"></div>
        </div>
      </div>
      <div class="va-grid">
        <div class="va-card">
          <h4>SQL &amp; Line-by-Line Explanation</h4>
          <pre class="sql" id="va-sql" style="margin:0;">--</pre>
          <div id="va-sql-notes" style="display:flex;flex-direction:column;gap:4px;"></div>
        </div>
        <div class="va-card">
          <h4>Executive Explanation &amp; Results</h4>
          <div id="va-explanation" style="font-size:13px;line-height:1.6;"></div>
          <div id="va-narration" style="font-size:12.5px;color:var(--green);font-weight:600;"></div>
          <div class="tbl-wrap" id="va-table-wrap"></div>
          <canvas id="va-chart" width="600" height="220" style="display:none;width:100%;max-height:220px;background:#0b0f14;border-radius:8px;"></canvas>
        </div>
      </div>
    `;
    main.insertBefore(panel, main.firstChild);

    // Latency HUD & Health Modal
    const hud = document.createElement('div');
    hud.className = 'va-hud';
    hud.id = 'va-hud';
    hud.textContent = 'STT: 0ms | LLM: 0ms | SQL: 0ms | TTS: 0ms';
    document.body.appendChild(hud);

    const modal = document.createElement('div');
    modal.className = 'modal-backdrop';
    modal.id = 'va-health-modal';
    modal.innerHTML = `
      <div class="mbox">
        <div class="mhdr">
          <span>🩺 Demo Health Check</span>
          <button class="btn" id="va-health-close">✕</button>
        </div>
        <div class="mbody" id="va-health-body">Running checks…</div>
      </div>
    `;
    document.body.appendChild(modal);

    // Wire components
    const orb = new window.VoiceOrb(document.getElementById('va-orb'), document.getElementById('va-state-badge'));
    const audioCtrl = new window.VoiceAudioController(orb, {
      onToast: showToast,
      onBargeIn: () => {
        stopPlaybackAndCancel();
        showToast('Barge-in detected — listening…');
        startPTT();
      },
      onWakeTriggered: () => {
        showToast('Wake word detected!');
        panel.classList.add('open');
        startPTT();
      },
    });
    audioCtrl.setIsSpeakingFn(() => isSpeaking);

    btnVoice.onclick = () => panel.classList.toggle('open');
    document.getElementById('va-hud-btn').onclick = () => {
      hudVisible = !hudVisible;
      hud.classList.toggle('show', hudVisible);
    };
    document.addEventListener('keydown', (e) => {
      if (e.key.toLowerCase() === 'l' && document.activeElement.tagName !== 'TEXTAREA' && document.activeElement.tagName !== 'INPUT') {
        hudVisible = !hudVisible;
        hud.classList.toggle('show', hudVisible);
      }
    });

    document.getElementById('va-lang-select').onchange = (e) => {
      selectedLang = e.target.value;
      panel.setAttribute('dir', selectedLang === 'ar' ? 'rtl' : 'ltr');
    };
    document.getElementById('va-unified-select').onchange = (e) => {
      const [m, t] = (e.target.value || 'auto|auto').split('|');
      selectedModel = m || 'auto';
      selectedTts = t || 'auto';
      const pill = document.getElementById('va-active-pill');
      if (pill) pill.textContent = `🧠 ${selectedModel} | 🔊 ${selectedTts}`;
    };

    const callBtn = document.getElementById('va-call-btn');
    callBtn.onclick = () => {
      liveCallMode = !liveCallMode;
      callBtn.classList.toggle('primary', liveCallMode);
      callBtn.textContent = liveCallMode ? '📞 Hands-Free Loop: ON' : '📞 Hands-Free Loop: OFF';
    };

    const wakeBtn = document.getElementById('va-wake-btn');
    wakeBtn.onclick = () => {
      if (audioCtrl.wakeActive) {
        audioCtrl.stopWakeWord();
        wakeBtn.textContent = '👂 Wake Word: OFF ("Hey Analyst" / "يا محلل")';
      } else {
        if (audioCtrl.startWakeWord(selectedLang)) {
          wakeBtn.textContent = '👂 Wake Word: ON (listening…)';
        }
      }
    };

    document.getElementById('va-stop-btn').onclick = () => {
      stopPlaybackAndCancel();
      orb.setState('idle');
    };

    const typeInput = document.getElementById('va-type-input');
    function submitTyped() {
      const q = (typeInput.value || '').trim();
      if (!q) return;
      typeInput.value = '';
      submitVoiceQuestion(q, 0);
    }
    document.getElementById('va-type-send').onclick = submitTyped;
    typeInput.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); submitTyped(); }
    });

    const pttBtn = document.getElementById('va-ptt');
    async function startPTT() {
      if (isRecording) return;
      isRecording = true;
      pttBtn.classList.add('recording');
      pttBtn.textContent = '⏹ Click to Send';
      const res = await audioCtrl.startListening({ lang: selectedLang, localOnly });
      if (res && !res.recording) {
        isRecording = false;
        pttBtn.classList.remove('recording');
        pttBtn.textContent = '🎙️ Click to Speak / Click to Send';
        if (res.ok && res.text) {
          submitVoiceQuestion(res.text, res.stt_ms || 0);
        } else {
          orb.setState('error');
          showToast(res.error || 'Speech recognition failed');
        }
      }
    }

    pttBtn.onclick = async () => {
      if (!isRecording) {
        await startPTT();
      } else {
        isRecording = false;
        pttBtn.classList.remove('recording');
        pttBtn.textContent = '🎙️ Click to Speak / Click to Send';
        const sttRes = await audioCtrl.stopRecordingAndTranscribe({ lang: selectedLang, localOnly });
        if (sttRes && sttRes.ok && sttRes.text) {
          submitVoiceQuestion(sttRes.text, sttRes.latency_ms || 0);
        } else if (sttRes && !sttRes.ok) {
          orb.setState('error');
          showToast(sttRes.error || 'Transcription failed');
        }
      }
    };

    // Network loss handling
    function syncOnlineState() {
      localOnly = !navigator.onLine;
      document.getElementById('va-offline-banner').classList.toggle('show', localOnly);
    }
    window.addEventListener('online', syncOnlineState);
    window.addEventListener('offline', syncOnlineState);
    syncOnlineState();

    // Health check modal
    document.getElementById('va-health-close').onclick = () => modal.classList.remove('show');
    btnHealth.onclick = async () => {
      modal.classList.add('show');
      const body = document.getElementById('va-health-body');
      body.innerHTML = 'Checking mic, STT, TTS, and all configured models…';
      let micOk = false;
      try {
        await audioCtrl.ensureMic();
        micOk = true;
      } catch (_) {}
      const r = await fetch('/api/voice/health-check', { method: 'POST' });
      const data = await r.json();
      let html = `<div class="test-row"><span>Microphone</span><span style="color:${micOk ? 'var(--green)' : 'var(--red)'}">${micOk ? 'GREEN (Ready)' : 'RED (Blocked/Missing)'}</span></div>`;
      Object.entries(data.stt || {}).forEach(([k, v]) => {
        html += `<div class="test-row"><span>STT: ${esc(k)}</span><span style="color:${v.available ? 'var(--green)' : 'var(--red)'}">${v.available ? 'GREEN' : 'RED'}</span></div>`;
      });
      Object.entries(data.tts || {}).forEach(([k, v]) => {
        html += `<div class="test-row"><span>TTS: ${esc(k)}</span><span style="color:${v.available ? 'var(--green)' : 'var(--red)'}">${v.available ? 'GREEN' : 'RED'}</span></div>`;
      });
      (data.models || []).forEach((m) => {
        const ok = m.ok;
        html += `<div class="test-row"><span>${esc(m.label)}</span><span style="color:${ok ? 'var(--green)' : 'var(--red)'}">${ok ? 'GREEN (' + esc(m.latency_ms) + 'ms)' : 'RED (' + esc(m.status || 'fail') + ')'}</span></div>`;
      });
      body.innerHTML = html;
    };

    let audioUnlocked = false;
    function unlockAudio() {
      if (audioUnlocked) return;
      audioUnlocked = true;
      try {
        const AC = window.AudioContext || window.webkitAudioContext;
        if (AC) {
          const ctx = new AC();
          if (ctx.resume) ctx.resume();
        }
      } catch (_) {}
      try {
        if (window.speechSynthesis) window.speechSynthesis.getVoices();
      } catch (_) {}
    }
    document.addEventListener('pointerdown', unlockAudio, { once: true });

    function stopPlaybackAndCancel() {
      audioQueue = [];
      isSpeaking = false;
      if (activeAudio) {
        try { activeAudio.pause(); } catch (_) {}
        activeAudio = null;
      }
      if (window.speechSynthesis) window.speechSynthesis.cancel();
      if (activeAbort) {
        activeAbort.abort();
        activeAbort = null;
      }
      fetch('/api/voice/cancel', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ session_id: SESSION_ID }),
      }).catch(() => {});
    }

    function pickBestVoice(voices, targetLang, scope) {
      const pool = (voices || []).filter((v) => {
        if (scope === 'contains_data' && !v.localService) return false;
        return (v.lang || '').toLowerCase().startsWith(targetLang);
      });
      if (!pool.length) return null;
      const score = (v) => {
        const n = (v.name || '').toLowerCase();
        let s = 0;
        if (v.localService) s += 5;
        if (scope === 'schema_only' && /(natural|neural|enhanced)/.test(n)) s += 4;
        if (/(aria|jenny|guy|emil|ava|andrew|brian|zira|david|hoda|salma|amal|moaz|amira|shakir)/.test(n)) s += 2;
        if ((v.lang || '').toLowerCase() === (targetLang === 'ar' ? 'ar-qa' : 'en-us')) s += 1;
        return s;
      };
      pool.sort((a, b) => score(b) - score(a));
      return pool[0];
    }

    function playNextAudio() {
      if (isSpeaking || audioQueue.length === 0) {
        if (!isSpeaking && audioQueue.length === 0 && orb.state === 'speaking') {
          orb.setState('idle');
          if (liveCallMode && turnCompleted && !isRecording && panel.classList.contains('open')) {
            setTimeout(() => { if (liveCallMode && turnCompleted && !isSpeaking && !isRecording) startPTT(); }, 450);
          }
        }
        return;
      }
      const item = audioQueue.shift();
      isSpeaking = true;
      orb.setState('speaking');

      if (item.tts && item.tts.mode === 'audio' && item.tts.audio_b64) {
        const audio = new Audio(`data:${item.tts.mime};base64,${item.tts.audio_b64}`);
        activeAudio = audio;
        orb.connectAudioElement(audio);
        let fellBack = false;
        const fallbackToOs = () => {
          if (fellBack) return;
          fellBack = true;
          isSpeaking = false;
          activeAudio = null;
          speakWithOsVoice(item);
        };
        audio.onended = () => {
          isSpeaking = false;
          activeAudio = null;
          playNextAudio();
        };
        audio.onerror = fallbackToOs;
        const playPromise = audio.play();
        if (playPromise && playPromise.catch) playPromise.catch(fallbackToOs);
        return;
      }

      speakWithOsVoice(item);
    }

    function speakWithOsVoice(item) {
      // Local OS voice fallback (contains_data strictly filters to localService === true!)
      if (!window.speechSynthesis || !item.text || (item.tts && item.tts.mode === 'text_only')) {
        isSpeaking = false;
        playNextAudio();
        return;
      }
      const utter = new SpeechSynthesisUtterance(item.text);
      const voices = window.speechSynthesis.getVoices() || [];
      const targetLang = (item.lang || 'en').startsWith('ar') ? 'ar' : 'en';
      const voice = pickBestVoice(voices, targetLang, item.scope);
      if (item.scope === 'contains_data' && !voice) {
        // No local OS voice -> on-screen text only
        isSpeaking = false;
        playNextAudio();
        return;
      }
      if (voice) utter.voice = voice;
      utter.lang = targetLang === 'ar' ? 'ar-QA' : 'en-US';
      utter.rate = 0.98;
      utter.pitch = 1.0;
      utter.onend = () => { isSpeaking = false; playNextAudio(); };
      utter.onerror = () => { isSpeaking = false; playNextAudio(); };
      try {
        if (window.speechSynthesis.paused) window.speechSynthesis.resume();
        window.speechSynthesis.speak(utter);
      } catch (_) {
        isSpeaking = false;
        playNextAudio();
      }
    }

    function playFiller(lang) {
      const pool = fillersCache[lang === 'ar' ? 'ar' : 'en'] || [];
      if (!pool.length) return;
      let idx = Math.floor(Math.random() * pool.length);
      if (pool.length > 1 && idx === lastFillerIdx) idx = (idx + 1) % pool.length;
      lastFillerIdx = idx;
      const f = pool[idx];
      audioQueue.push({ text: f.text, lang, scope: 'schema_only', tts: f });
      playNextAudio();
    }

    async function submitVoiceQuestion(question, sttMs) {
      stopPlaybackAndCancel();
      turnCompleted = false;
      fillerScheduled = false;
      panel.classList.add('open');
      orb.setState('thinking');
      document.getElementById('va-transcript').textContent = question;
      document.getElementById('va-explanation').textContent = '';
      document.getElementById('va-narration').textContent = '';
      document.getElementById('va-chips').innerHTML = '';

      const isCorrection = Boolean(lastSql) && /^(no|actually|instead|exclude|group by|change|لا|بل|عدل|استبعد)/i.test(question.trim());
      const detailLevel = /more detail|تفصيل أكثر/i.test(question) ? 'more_detail' : (/shorter|باختصار/i.test(question) ? 'shorter' : 'standard');
      const questionLang = /[\u0600-\u06FF]/.test(question) ? 'ar' : 'en';

      let gotFirstContent = false;
      const fillerTimer = setTimeout(() => {
        if (!gotFirstContent && !fillerScheduled) {
          fillerScheduled = true;
          playFiller(questionLang);
        }
      }, 700);

      activeAbort = new AbortController();
      try {
        const resp = await fetch('/api/voice/stream', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          signal: activeAbort.signal,
          body: JSON.stringify({
            question,
            session_id: SESSION_ID,
            model_id: selectedModel,
            tts_engine: selectedTts,
            lang: selectedLang,
            detail_level: detailLevel,
            prior_sql: lastSql,
            is_correction: isCorrection,
            local_only: localOnly,
            stt_ms: sttMs,
          }),
        });

        if (!resp.ok) {
          let detail = `Server error (${resp.status})`;
          try {
            const j = await resp.json();
            if (j && j.detail) detail = typeof j.detail === 'string' ? j.detail : JSON.stringify(j.detail);
          } catch (_) {}
          throw new Error(detail);
        }

        const reader = resp.body.getReader();
        const dec = new TextDecoder();
        let buf = '';
        let curEvent = 'message';

        while (true) {
          const { value, done } = await reader.read();
          if (done) break;
          buf += dec.decode(value, { stream: true });
          const lines = buf.split('\n');
          buf = lines.pop() || '';
          for (const ln of lines) {
            if (ln.startsWith('event:')) {
              curEvent = ln.slice(6).trim();
            } else if (ln.startsWith('data:')) {
              const payload = JSON.parse(ln.slice(5).trim() || '{}');
              gotFirstContent = true;
              clearTimeout(fillerTimer);
              if (curEvent === 'switch') {
                showToast(`Switched to ${payload.to_label}`);
              } else if (curEvent === 'hold_filler') {
                // The client already plays its own filler after 700 ms; do not play two.
                if (!fillerScheduled) {
                  fillerScheduled = true;
                  audioQueue.push({ text: payload.text, lang: payload.lang || currentLang, scope: payload.scope, tts: payload.tts });
                  playNextAudio();
                }
              } else if (curEvent === 'sql_result') {
                lastSql = payload.sql || '';
                currentLang = payload.lang || currentLang;
                const pill = document.getElementById('va-active-pill');
                if (pill) pill.textContent = `🧠 ${payload.model_used || selectedModel} | 🔊 ${selectedTts}`;
                const trEl = document.getElementById('va-transcript');
                trEl.textContent = payload.corrected_question || question;
                const corrList = payload.stt_corrections || [];
                trEl.title = corrList.map((c) => `${c.heard} → ${c.matched}`).join('\n');
                if (corrList.length) {
                  showToast('Corrected: ' + corrList.slice(0, 3).map((c) => `${c.heard} → ${c.matched}`).join(', '));
                }
                panel.setAttribute('dir', payload.lang === 'ar' ? 'rtl' : 'ltr');
                document.getElementById('va-sql').textContent = payload.sql || '--';
                const chips = document.getElementById('va-chips');
                (payload.grounding?.tables || []).forEach((t) => {
                  const s = document.createElement('span');
                  s.className = 'va-chip';
                  s.textContent = t;
                  chips.appendChild(s);
                });
                const notes = document.getElementById('va-sql-notes');
                notes.innerHTML = (payload.sql_annotations || []).map((a) =>
                  `<div class="va-sql-line"><code>${esc(a.line)}</code><span>${esc(a.note)}</span></div>`
                ).join('');
                renderResultTable(payload.columns || [], payload.rows || []);
                if (payload.chart && window.renderChartCanvas) {
                  const cvs = document.getElementById('va-chart');
                  cvs.style.display = 'block';
                  window.renderChartCanvas(cvs, payload.chart);
                }
                refreshModels();
              } else if (curEvent === 'sentence') {
                const segLang = payload.lang || currentLang;
                const pill = document.getElementById('va-active-pill');
                if (pill && payload.tts && payload.tts.engine) {
                  pill.textContent = pill.textContent.replace(/🔊 .+$/, `🔊 ${payload.tts.engine}`);
                }
                document.getElementById('va-explanation').textContent += (payload.text + ' ');
                audioQueue.push({ text: payload.text, lang: segLang, scope: payload.scope, tts: payload.tts });
                playNextAudio();
              } else if (curEvent === 'warning') {
                showToast('⚠️ ' + (payload.message || 'Model warning'));
              } else if (curEvent === 'narration') {
                document.getElementById('va-narration').textContent = payload.text;
                audioQueue.push({ text: payload.text, lang: payload.lang || currentLang, scope: payload.scope, tts: payload.tts });
                playNextAudio();
              } else if (curEvent === 'done') {
                turnCompleted = true;
                const l = payload.latencies || {};
                hud.textContent = `STT: ${l.stt_ms || 0}ms | LLM: ${l.llm_ms || 0}ms | SQL: ${l.sql_ms || 0}ms | TTS: ${l.tts_ms || 0}ms`;
              }
            }
          }
        }
      } catch (err) {
        clearTimeout(fillerTimer);
        if (err.name !== 'AbortError') {
          orb.setState('error');
          showToast('Voice request error: ' + err.message);
        }
      }
    }

    function renderResultTable(cols, rows) {
      const wrap = document.getElementById('va-table-wrap');
      if (!cols.length) { wrap.innerHTML = ''; return; }
      const thead = '<tr>' + cols.map((c) => `<th>${esc(c)}</th>`).join('') + '</tr>';
      const tbody = rows.slice(0, 50).map((r) => '<tr>' + r.map((v) => `<td>${esc(v)}</td>`).join('') + '</tr>').join('');
      wrap.innerHTML = `<table><thead>${thead}</thead><tbody>${tbody}</tbody></table>`;
    }

    async function refreshModels() {
      try {
        const r = await fetch('/api/voice/models');
        const data = await r.json();
        const list = document.getElementById('va-model-list');
        list.innerHTML = data.models.map((m) => `
          <div class="va-model-item">
            <span class="va-dot ${esc(m.status)}"></span>
            <span style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(m.label)}</span>
            <span style="color:var(--text3);font-family:var(--mono);">${m.last_latency_ms ? esc(m.last_latency_ms) + 'ms' : esc(m.status)}</span>
          </div>
        `).join('');
      } catch (_) {}
    }

    async function warmFillers() {
      try {
        const [enR, arR] = await Promise.all([
          fetch('/api/voice/fillers?lang=en').then((r) => r.json()),
          fetch('/api/voice/fillers?lang=ar').then((r) => r.json()),
        ]);
        fillersCache.en = enR.fillers || [];
        fillersCache.ar = arR.fillers || [];
      } catch (_) {}
    }

    refreshModels();
    warmFillers();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', injectUI);
  } else {
    injectUI();
  }
})();

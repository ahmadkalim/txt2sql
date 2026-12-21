/* Client-side VAD (barge-in), echo-cancelled mic capture, wake-word listener, and STT router */
window.VoiceAudioController = class VoiceAudioController {
  constructor(orb, callbacks) {
    this.orb = orb;
    this.cb = callbacks || {};
    this.stream = null;
    this.mediaRecorder = null;
    this.chunks = [];
    this.wakeActive = false;
    this.wakePhrases = ['hey analyst', 'يا محلل'];
    this._wakeRec = null;
    this._vadTimer = null;
    this._speakingCheck = () => false;
    this._speechFrames = 0;
  }

  async ensureMic() {
    if (this.stream && this.stream.active) return this.stream;
    this.stream = await navigator.mediaDevices.getUserMedia({
      audio: {
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
      },
    });
    if (this.orb) this.orb.connectMicStream(this.stream);
    this._startBargeInMonitor();
    return this.stream;
  }

  setIsSpeakingFn(fn) {
    this._speakingCheck = fn;
  }

  _startBargeInMonitor() {
    if (this._vadTimer || !this.orb) return;
    try {
      const AC = window.AudioContext || window.webkitAudioContext;
      const ctx = this.orb.audioCtx || new AC();
      const src = ctx.createMediaStreamSource(this.stream);
      const analyser = ctx.createAnalyser();
      analyser.fftSize = 512;
      src.connect(analyser);
      const buf = new Float32Array(analyser.fftSize);

      this._vadTimer = setInterval(() => {
        if (!this._speakingCheck()) {
          this._speechFrames = 0;
          return;
        }
        analyser.getFloatTimeDomainData(buf);
        let sq = 0;
        for (let i = 0; i < buf.length; i++) sq += buf[i] * buf[i];
        const rms = Math.sqrt(sq / buf.length);
        if (rms > 0.045) {
          this._speechFrames++;
          if (this._speechFrames >= 3) {
            this._speechFrames = 0;
            if (this.cb.onBargeIn) this.cb.onBargeIn();
          }
        } else {
          this._speechFrames = 0;
        }
      }, 70);
    } catch (_) {}
  }

  startWakeWord(lang) {
    const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!SR) {
      if (this.cb.onToast) this.cb.onToast('Wake word requires browser SpeechRecognition; use Push-to-Talk.');
      return false;
    }
    this.stopWakeWord();
    this.wakeActive = true;
    this.orb.setState('wake-listening');
    const rec = new SR();
    rec.continuous = true;
    rec.interimResults = true;
    rec.lang = lang === 'ar' ? 'ar-QA' : 'en-US';
    rec.onresult = (ev) => {
      for (let i = ev.resultIndex; i < ev.results.length; i++) {
        const txt = (ev.results[i][0].transcript || '').toLowerCase();
        if (this.wakePhrases.some((p) => txt.includes(p))) {
          this.stopWakeWord();
          if (this.cb.onWakeTriggered) this.cb.onWakeTriggered();
          return;
        }
      }
    };
    rec.onerror = () => {
      if (this.wakeActive) setTimeout(() => this.wakeActive && this.startWakeWord(lang), 800);
    };
    rec.onend = () => {
      if (this.wakeActive) setTimeout(() => this.wakeActive && this.startWakeWord(lang), 400);
    };
    try {
      rec.start();
      this._wakeRec = rec;
      return true;
    } catch (_) {
      return false;
    }
  }

  stopWakeWord() {
    this.wakeActive = false;
    if (this._wakeRec) {
      try { this._wakeRec.stop(); } catch (_) {}
      this._wakeRec = null;
    }
    if (this.orb && this.orb.state === 'wake-listening') {
      this.orb.setState('idle');
    }
  }

  async startListening({ lang, localOnly }) {
    const t0 = performance.now();
    await this.ensureMic();
    this.orb.setState('listening');

    const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
    if ((lang === 'en' || lang === 'ar') && SR && !localOnly && navigator.onLine) {
      return new Promise((resolve) => {
        const rec = new SR();
        rec.lang = lang === 'ar' ? 'ar-QA' : 'en-US';
        rec.interimResults = false;
        rec.maxAlternatives = 1;
        let done = false;
        rec.onresult = (ev) => {
          done = true;
          const text = ev.results[0][0].transcript || '';
          resolve({ ok: true, text, lang, engine: 'web_speech', stt_ms: Math.round(performance.now() - t0) });
        };
        rec.onerror = () => {
          if (!done) {
            done = true;
            resolve({ ok: false, error: 'Web Speech failed; try Auto mode or text input.' });
          }
        };
        rec.onend = () => {
          if (!done) {
            done = true;
            resolve({ ok: false, error: 'No speech detected.' });
          }
        };
        this._activeRec = rec;
        rec.start();
      });
    }

    // Auto mode or offline -> MediaRecorder -> /api/voice/stt (Groq Whisper -> faster-whisper)
    this.chunks = [];
    this.mediaRecorder = new MediaRecorder(this.stream);
    this.mediaRecorder.ondataavailable = (e) => {
      if (e.data && e.data.size > 0) this.chunks.push(e.data);
    };
    this.mediaRecorder.start();
    this._recStart = t0;
    return { ok: true, recording: true };
  }

  async stopRecordingAndTranscribe({ lang, localOnly }) {
    if (this._activeRec) {
      try { this._activeRec.stop(); } catch (_) {}
      this._activeRec = null;
      return null;
    }
    if (!this.mediaRecorder || this.mediaRecorder.state === 'inactive') return null;
    return new Promise((resolve) => {
      this.mediaRecorder.onstop = async () => {
        const blob = new Blob(this.chunks, { type: 'audio/webm' });
        const fd = new FormData();
        fd.append('audio', blob, 'utterance.webm');
        fd.append('lang', lang || 'auto');
        fd.append('local_only', localOnly ? 'true' : 'false');
        try {
          const resp = await fetch('/api/voice/stt', { method: 'POST', body: fd });
          const data = await resp.json();
          resolve(data);
        } catch (err) {
          resolve({ ok: false, error: String(err) });
        }
      };
      this.mediaRecorder.stop();
    });
  }
};

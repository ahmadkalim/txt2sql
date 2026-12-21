/* Animated Web Audio AnalyserNode orb for mic & TTS audio */
window.VoiceOrb = class VoiceOrb {
  constructor(canvas, badgeEl) {
    this.canvas = canvas;
    this.ctx = canvas.getContext('2d');
    this.badgeEl = badgeEl;
    this.state = 'idle';
    this.audioCtx = null;
    this.analyser = null;
    this.data = null;
    this._phase = 0;
    this._raf = null;
    this._startLoop();
  }

  setState(next) {
    this.state = next || 'idle';
    if (this.badgeEl) {
      this.badgeEl.textContent = this.state;
    }
  }

  _ensureCtx() {
    if (!this.audioCtx) {
      const AC = window.AudioContext || window.webkitAudioContext;
      this.audioCtx = new AC();
      this.analyser = this.audioCtx.createAnalyser();
      this.analyser.fftSize = 128;
      this.data = new Uint8Array(this.analyser.frequencyBinCount);
    }
    if (this.audioCtx.state === 'suspended') {
      this.audioCtx.resume().catch(() => {});
    }
  }

  connectMicStream(stream) {
    try {
      this._ensureCtx();
      const src = this.audioCtx.createMediaStreamSource(stream);
      src.connect(this.analyser);
    } catch (_) {}
  }

  connectAudioElement(audioEl) {
    try {
      if (audioEl._vaConnected) return;
      this._ensureCtx();
      const src = this.audioCtx.createMediaElementSource(audioEl);
      src.connect(this.analyser);
      this.analyser.connect(this.audioCtx.destination);
      audioEl._vaConnected = true;
    } catch (_) {}
  }

  _energy() {
    if (!this.analyser || !this.data) return 0;
    this.analyser.getByteFrequencyData(this.data);
    let sum = 0;
    for (let i = 0; i < this.data.length; i++) sum += this.data[i];
    return sum / (this.data.length * 255);
  }

  _colorForState() {
    switch (this.state) {
      case 'wake-listening': return '#a855f7';
      case 'listening': return '#22c55e';
      case 'thinking': return '#f59e0b';
      case 'speaking': return '#3b82f6';
      case 'error': return '#ef4444';
      default: return '#64748b';
    }
  }

  _startLoop() {
    const draw = () => {
      const { canvas, ctx } = this;
      const w = canvas.width, h = canvas.height;
      ctx.clearRect(0, 0, w, h);
      this._phase += this.state === 'thinking' ? 0.09 : 0.04;
      const energy = this._energy();
      const pulse = this.state === 'idle' ? 0.02 : (0.06 + energy * 0.45);
      const baseR = Math.min(w, h) * 0.28;
      const r = baseR * (1 + pulse + Math.sin(this._phase) * 0.04);
      const color = this._colorForState();

      // Outer glow
      const grad = ctx.createRadialGradient(w / 2, h / 2, r * 0.3, w / 2, h / 2, r * 1.65);
      grad.addColorStop(0, color);
      grad.addColorStop(1, 'rgba(0,0,0,0)');
      ctx.fillStyle = grad;
      ctx.beginPath();
      ctx.arc(w / 2, h / 2, r * 1.65, 0, Math.PI * 2);
      ctx.fill();

      // Inner waveform ring
      ctx.strokeStyle = color;
      ctx.lineWidth = 2.5;
      ctx.beginPath();
      const pts = 48;
      for (let i = 0; i <= pts; i++) {
        const ang = (i / pts) * Math.PI * 2;
        const amp = (this.state === 'listening' || this.state === 'speaking')
          ? Math.sin(ang * 6 + this._phase * 2) * (4 + energy * 18)
          : Math.sin(ang * 3 + this._phase) * 2.5;
        const x = w / 2 + Math.cos(ang) * (r + amp);
        const y = h / 2 + Math.sin(ang) * (r + amp);
        if (i === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      }
      ctx.closePath();
      ctx.stroke();

      this._raf = requestAnimationFrame(draw);
    };
    this._raf = requestAnimationFrame(draw);
  }
};

// AudioWorkletProcessor: resamples between browser sampleRate (e.g. 48kHz)
// and modem 8kHz 16-bit signed LE mono PCM (160 samples = 320 bytes / 20ms).

class PcmBridgeProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.targetRate = 8000;
    this.inRate = sampleRate;
    this.ratio = this.inRate / this.targetRate;

    // Downsample state (mic -> 8kHz PCM -> WebSocket)
    this.txPhase = 0;
    this.txBuf = new Int16Array(160);
    this.txIdx = 0;
    this.muted = false;

    // Upsample ring buffer (WebSocket 8kHz PCM -> speaker)
    this.rxRing = new Float32Array(8000); // 1 second capacity
    this.rxRead = 0;
    this.rxWrite = 0;
    this.rxCount = 0;
    this.rxFrac = 0;
    this.rxLast = 0;
    this.rxCurr = 0;
    this.rxPrimed = false;

    this.port.onmessage = (ev) => {
      const msg = ev.data;
      if (msg && msg.type === 'mute') {
        this.muted = !!msg.muted;
        return;
      }
      if (msg && msg.type === 'clear') {
        this.rxRead = 0;
        this.rxWrite = 0;
        this.rxCount = 0;
        this.rxPrimed = false;
        return;
      }
      if (msg instanceof ArrayBuffer) {
        const view = new Int16Array(msg);
        for (let i = 0; i < view.length; i++) {
          if (this.rxCount >= this.rxRing.length) {
            this.rxRead = (this.rxRead + 1) % this.rxRing.length;
            this.rxCount--;
          }
          this.rxRing[this.rxWrite] = view[i] / 32768.0;
          this.rxWrite = (this.rxWrite + 1) % this.rxRing.length;
          this.rxCount++;
        }
      }
    };
  }

  _popRxSample() {
    if (this.rxCount <= 0) return 0;
    const s = this.rxRing[this.rxRead];
    this.rxRead = (this.rxRead + 1) % this.rxRing.length;
    this.rxCount--;
    return s;
  }

  process(inputs, outputs) {
    // 1. Capture microphone and downsample to 8kHz Int16 frames (160 samples = 20ms)
    const input = inputs[0] && inputs[0][0];
    if (input) {
      let sumSq = 0;
      for (let i = 0; i < input.length; i++) {
        const s = this.muted ? 0 : input[i];
        sumSq += s * s;
        this.txPhase += 1;
        if (this.txPhase >= this.ratio) {
          this.txPhase -= this.ratio;
          const clamped = Math.max(-1, Math.min(1, s));
          this.txBuf[this.txIdx++] = clamped < 0 ? clamped * 32768 : clamped * 32767;
          if (this.txIdx >= 160) {
            const copy = new Int16Array(this.txBuf);
            this.port.postMessage(copy.buffer, [copy.buffer]);
            this.txIdx = 0;
          }
        }
      }
    }

    // 2. Upsample 8kHz PCM ring buffer to native output sampleRate
    const output = outputs[0] && outputs[0][0];
    if (output) {
      // Wait for ~40ms (320 samples at 8kHz) before starting playback to smooth jitter
      if (!this.rxPrimed) {
        if (this.rxCount >= 320) {
          this.rxPrimed = true;
          this.rxLast = this._popRxSample();
          this.rxCurr = this._popRxSample();
        } else {
          output.fill(0);
          return true;
        }
      }
      const step = this.targetRate / this.inRate;
      for (let i = 0; i < output.length; i++) {
        this.rxFrac += step;
        while (this.rxFrac >= 1.0) {
          this.rxFrac -= 1.0;
          this.rxLast = this.rxCurr;
          if (this.rxCount > 0) {
            this.rxCurr = this._popRxSample();
          } else {
            this.rxCurr = 0;
            this.rxPrimed = false;
          }
        }
        output[i] = this.rxLast + (this.rxCurr - this.rxLast) * this.rxFrac;
      }
    }
    return true;
  }
}

registerProcessor('pcm-bridge', PcmBridgeProcessor);

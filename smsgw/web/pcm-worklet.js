// AudioWorkletProcessor: resamples between browser sampleRate (e.g. 48kHz)
// and modem 8kHz 16-bit signed LE mono PCM (160 samples = 320 bytes / 20ms).
// Supports software mic/speaker gain (0.2x - 2.5x) and RMS level reporting.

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
    this.micGain = 1.0;
    this.spkGain = 1.0;

    // RMS level metering (posted every ~5 TX frames ≈ 100ms)
    this.txSumSq = 0;
    this.txCount = 0;
    this.rxSumSq = 0;
    this.rxMeterCount = 0;
    this.levelFrameCounter = 0;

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
      if (msg && msg.type === 'gain') {
        if (typeof msg.micGain === 'number') {
          this.micGain = Math.max(0.2, Math.min(2.5, msg.micGain));
        }
        if (typeof msg.spkGain === 'number') {
          this.spkGain = Math.max(0.2, Math.min(2.5, msg.spkGain));
        }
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
      for (let i = 0; i < input.length; i++) {
        const raw = this.muted ? 0 : input[i] * this.micGain;
        const clamped = Math.max(-1, Math.min(1, raw));
        this.txSumSq += clamped * clamped;
        this.txCount++;
        this.txPhase += 1;
        if (this.txPhase >= this.ratio) {
          this.txPhase -= this.ratio;
          this.txBuf[this.txIdx++] = clamped < 0 ? clamped * 32768 : clamped * 32767;
          if (this.txIdx >= 160) {
            const copy = new Int16Array(this.txBuf);
            this.port.postMessage(copy.buffer, [copy.buffer]);
            this.txIdx = 0;
            this.levelFrameCounter++;
            if (this.levelFrameCounter >= 5) {
              const micRms = this.txCount > 0 ? Math.sqrt(this.txSumSq / this.txCount) : 0;
              const spkRms = this.rxMeterCount > 0 ? Math.sqrt(this.rxSumSq / this.rxMeterCount) : 0;
              this.port.postMessage({
                type: 'levels',
                mic: Math.min(1, micRms * 3.5),
                spk: Math.min(1, spkRms * 3.5),
              });
              this.txSumSq = 0;
              this.txCount = 0;
              this.rxSumSq = 0;
              this.rxMeterCount = 0;
              this.levelFrameCounter = 0;
            }
          }
        }
      }
    }

    // 2. Upsample 8kHz PCM ring buffer to native output sampleRate
    const output = outputs[0] && outputs[0][0];
    if (output) {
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
        const sample = (this.rxLast + (this.rxCurr - this.rxLast) * this.rxFrac) * this.spkGain;
        const outSample = Math.max(-1, Math.min(1, sample));
        output[i] = outSample;
        this.rxSumSq += outSample * outSample;
        this.rxMeterCount++;
      }
    }
    return true;
  }
}

registerProcessor('pcm-bridge', PcmBridgeProcessor);

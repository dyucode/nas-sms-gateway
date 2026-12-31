// NAS Remote Phone — Cross-platform Web Phone & SMS App

const $ = (id) => document.getElementById(id);

const state = {
  modem: {},
  call: { state: 'idle' },
  threads: [],
  selectedPeer: '',
  messages: [],
  calls: [],
  muted: false,
  eventsWs: null,
  eventsGen: 0,
  eventsReconnectTimer: null,
  audioWs: null,
  audioCtx: null,
  micStream: null,
  workletNode: null,
  audioGen: 0,
  audioInitPromise: null,
  audioReconnectTimer: null,
  audioDisplaced: false,
  timerInterval: null,
  ringInterval: null,
};

function toast(msg, ms = 3000) {
  const el = $('toast');
  el.textContent = msg;
  el.classList.remove('hidden');
  clearTimeout(toast._t);
  toast._t = setTimeout(() => el.classList.add('hidden'), ms);
}

async function api(path, opts = {}) {
  const res = await fetch(path, {
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json', ...(opts.headers || {}) },
    ...opts,
  });
  const data = await res.json().catch(() => ({}));
  if (res.status === 401) {
    showAuth();
    throw new Error('需要重新登录');
  }
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

function showAuth() {
  stopAudioBridge();
  stopEvents();
  $('app').classList.add('hidden');
  $('auth-screen').classList.remove('hidden');
  $('token-input').focus();
}

function showApp() {
  $('auth-screen').classList.add('hidden');
  $('app').classList.remove('hidden');
}

// --- Web Audio DTMF feedback & Ringtone ---
let uiAudioCtx = null;
function getUiAudio() {
  if (!uiAudioCtx) {
    const Ctx = window.AudioContext || window.webkitAudioContext;
    if (Ctx) uiAudioCtx = new Ctx();
  }
  if (uiAudioCtx && uiAudioCtx.state === 'suspended') uiAudioCtx.resume().catch(() => {});
  return uiAudioCtx;
}

const DTMF_FREQS = {
  '1': [697, 1209], '2': [697, 1336], '3': [697, 1477],
  '4': [770, 1209], '5': [770, 1336], '6': [770, 1477],
  '7': [852, 1209], '8': [852, 1336], '9': [852, 1477],
  '*': [941, 1209], '0': [941, 1336], '#': [941, 1477],
};

function playDtmfBeep(key) {
  const pair = DTMF_FREQS[key];
  const ctx = getUiAudio();
  if (!pair || !ctx) return;
  const now = ctx.currentTime;
  const gain = ctx.createGain();
  gain.gain.setValueAtTime(0.08, now);
  gain.gain.exponentialRampToValueAtTime(0.001, now + 0.12);
  gain.connect(ctx.destination);
  for (const freq of pair) {
    const osc = ctx.createOscillator();
    osc.frequency.value = freq;
    osc.connect(gain);
    osc.start(now);
    osc.stop(now + 0.13);
  }
}

function startRingtone() {
  if (state.ringInterval) return;
  const burst = () => {
    const ctx = getUiAudio();
    if (!ctx) return;
    const now = ctx.currentTime;
    const gain = ctx.createGain();
    gain.gain.setValueAtTime(0.12, now);
    gain.gain.exponentialRampToValueAtTime(0.001, now + 0.65);
    gain.connect(ctx.destination);
    for (const freq of [440, 480]) {
      const osc = ctx.createOscillator();
      osc.frequency.value = freq;
      osc.connect(gain);
      osc.start(now);
      osc.stop(now + 0.65);
    }
  };
  burst();
  state.ringInterval = setInterval(burst, 2200);
}

function stopRingtone() {
  if (state.ringInterval) {
    clearInterval(state.ringInterval);
    state.ringInterval = null;
  }
}

// --- Full-Duplex 8kHz PCM Audio Bridge (generation-guarded, zero leaks) ---
function isCallAudioState(s) {
  return s === 'dialing' || s === 'alerting' || s === 'active';
}

function cleanupAudioResources(stream, ctx, worklet, ws) {
  if (ws) { try { ws.close(); } catch {} }
  if (worklet) { try { worklet.disconnect(); } catch {} }
  if (stream) { stream.getTracks().forEach((t) => t.stop()); }
  if (ctx) { ctx.close().catch(() => {}); }
}

function startAudioBridge() {
  if (!isCallAudioState(state.call.state)) return Promise.resolve();
  if (state.audioWs && (state.audioWs.readyState === WebSocket.OPEN || state.audioWs.readyState === WebSocket.CONNECTING)) {
    return Promise.resolve();
  }
  if (state.audioInitPromise) return state.audioInitPromise;

  clearTimeout(state.audioReconnectTimer);
  state.audioReconnectTimer = null;
  const gen = ++state.audioGen;

  const p = (async () => {
    let stream = null;
    let ctx = null;
    let worklet = null;
    let ws = null;
    $('audio-status').textContent = '正在请求麦克风并建立语音通道...';
    try {
      if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
        throw new Error('浏览器禁止麦克风访问（请确认使用 HTTPS 打开）');
      }
      stream = await navigator.mediaDevices.getUserMedia({
        audio: {
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
          channelCount: 1,
        },
      });
      if (gen !== state.audioGen || !isCallAudioState(state.call.state)) {
        cleanupAudioResources(stream, null, null, null);
        return;
      }

      const Ctx = window.AudioContext || window.webkitAudioContext;
      ctx = new Ctx();
      await ctx.audioWorklet.addModule('/pcm-worklet.js');
      if (gen !== state.audioGen || !isCallAudioState(state.call.state)) {
        cleanupAudioResources(stream, ctx, null, null);
        return;
      }

      const source = ctx.createMediaStreamSource(stream);
      worklet = new AudioWorkletNode(ctx, 'pcm-bridge');
      worklet.port.postMessage({ type: 'mute', muted: state.muted });
      source.connect(worklet);
      worklet.connect(ctx.destination);

      const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
      ws = new WebSocket(`${proto}//${location.host}/ws/audio`);
      ws.binaryType = 'arraybuffer';

      ws.onopen = () => {
        if (gen !== state.audioGen) {
          cleanupAudioResources(stream, ctx, worklet, ws);
          return;
        }
        $('audio-status').textContent = '🎙️ 双向语音已连接 (8kHz PCM · AEC)';
      };
      ws.onmessage = (ev) => {
        if (gen === state.audioGen && ev.data instanceof ArrayBuffer && state.workletNode) {
          state.workletNode.port.postMessage(ev.data, [ev.data]);
        }
      };
      ws.onclose = (ev) => {
        if (gen !== state.audioGen) return;
        cleanupAudioResources(state.micStream, state.audioCtx, state.workletNode, null);
        state.micStream = null;
        state.audioCtx = null;
        state.workletNode = null;
        state.audioWs = null;
        if (ev.code === 4001) {
          state.audioDisplaced = true;
          $('audio-status').textContent = '语音已被另一个标签页接管';
          return;
        }
        if (isCallAudioState(state.call.state) && !$('app').classList.contains('hidden')) {
          $('audio-status').textContent = '语音通道断开，正在重连...';
          state.audioReconnectTimer = setTimeout(() => {
            if (gen === state.audioGen && isCallAudioState(state.call.state)) {
              startAudioBridge();
            }
          }, 1500);
        }
      };

      worklet.port.onmessage = (ev) => {
        if (gen === state.audioGen && ev.data instanceof ArrayBuffer && ws.readyState === WebSocket.OPEN) {
          ws.send(ev.data);
        }
      };

      state.micStream = stream;
      state.audioCtx = ctx;
      state.workletNode = worklet;
      state.audioWs = ws;
      $('btn-mute').classList.toggle('active', state.muted);
      $('btn-mute').textContent = state.muted ? '🔇 已静音' : '🎤 静音';
    } catch (err) {
      cleanupAudioResources(stream, ctx, worklet, ws);
      if (gen === state.audioGen) {
        $('audio-status').textContent = `语音初始化失败: ${err.message}`;
        toast(err.message, 4500);
      }
    } finally {
      if (state.audioInitPromise === p) {
        state.audioInitPromise = null;
      }
    }
  })();

  state.audioInitPromise = p;
  return p;
}

function stopAudioBridge() {
  state.audioGen++;
  clearTimeout(state.audioReconnectTimer);
  state.audioReconnectTimer = null;
  state.audioInitPromise = null;
  cleanupAudioResources(state.micStream, state.audioCtx, state.workletNode, state.audioWs);
  state.audioWs = null;
  state.workletNode = null;
  state.micStream = null;
  state.audioCtx = null;
}

// --- Rendering ---
function renderModemStatus(m) {
  state.modem = m || {};
  const dot = $('modem-dot');
  dot.className = `dot ${m.connected ? 'online' : 'offline'}`;
  $('sim-badge').classList.toggle('hidden', !m.simulated);
  $('btn-sim-call').classList.toggle('hidden', !m.simulated);
  $('btn-sim-sms').classList.toggle('hidden', !m.simulated);
  if (!m.connected) {
    $('net-pill').textContent = '模块离线';
    $('volte-pill').classList.add('hidden');
    $('sig-pill').textContent = '信号 --';
    return;
  }
  $('net-pill').textContent = m.operator ? `${m.operator} ${m.rat || ''}`.trim() : '已连接';
  $('volte-pill').classList.toggle('hidden', !m.volte);
  $('sig-pill').textContent = m.rssi_dbm != null ? `${m.rssi_dbm} dBm` : '信号 --';
}

function formatDuration(sec) {
  const m = String(Math.floor(sec / 60)).padStart(2, '0');
  const s = String(sec % 60).padStart(2, '0');
  return `${m}:${s}`;
}

function renderCallState(c) {
  const prev = state.call.state;
  state.call = c || { state: 'idle' };
  const s = state.call.state;

  if (s === 'ringing') {
    $('incoming-peer').textContent = state.call.peer || '未知号码';
    $('incoming-banner').classList.remove('hidden');
    startRingtone();
  } else {
    $('incoming-banner').classList.add('hidden');
    stopRingtone();
  }

  const active = isCallAudioState(s) || s === 'ending';
  $('dialer-idle').classList.toggle('hidden', active);
  $('dialer-active').classList.toggle('hidden', !active);

  if (active) {
    const labels = {
      dialing: '正在呼叫...',
      alerting: '对方振铃中...',
      active: '通话中',
      ending: '正在挂断...',
    };
    $('active-state-label').textContent = labels[s] || s;
    $('active-peer').textContent = state.call.peer || '--';
    if (isCallAudioState(s)) {
      if (!state.audioDisplaced) startAudioBridge();
    } else {
      stopAudioBridge();
    }

    clearInterval(state.timerInterval);
    const updateTimer = () => {
      if (state.call.state === 'active' && state.call.answered_at) {
        const sec = Math.max(0, Math.floor(Date.now() / 1000 - state.call.answered_at));
        $('active-timer').textContent = formatDuration(sec);
      } else {
        $('active-timer').textContent = '00:00';
      }
    };
    updateTimer();
    state.timerInterval = setInterval(updateTimer, 500);
  } else {
    clearInterval(state.timerInterval);
    state.muted = false;
    state.audioDisplaced = false;
    if (prev !== 'idle') stopAudioBridge();
  }
}

function renderCalls(calls) {
  state.calls = calls || [];
  const el = $('call-list');
  if (!state.calls.length) {
    el.innerHTML = '<div class="empty">暂无通话记录</div>';
    return;
  }
  el.innerHTML = state.calls.map((c) => {
    const icon = c.direction === 'in' ? (c.status === 'missed' ? '↙️ 未接' : '↙️ 来电') : '↗️ 去电';
    const dt = new Date(c.started_at * 1000).toLocaleString();
    const dur = c.duration_sec > 0 ? formatDuration(c.duration_sec) : c.status;
    return `
      <div class="row-item" data-call-peer="${escapeHtml(c.peer)}">
        <div>
          <div class="row-title">${escapeHtml(c.peer)}</div>
          <div class="row-sub">${icon} · ${dur}</div>
        </div>
        <div class="row-meta">${dt}</div>
      </div>`;
  }).join('');
  el.querySelectorAll('.row-item').forEach((row) => {
    row.addEventListener('click', () => {
      $('dial-input').value = row.dataset.callPeer;
    });
  });
}

function renderThreads(threads) {
  state.threads = threads || [];
  const el = $('thread-list');
  if (!state.threads.length) {
    el.innerHTML = '<div class="empty">暂无短信</div>';
    return;
  }
  el.innerHTML = state.threads.map((t) => {
    const sel = t.peer === state.selectedPeer ? ' selected' : '';
    const prefix = t.last_direction === 'out' ? '我: ' : '';
    const dt = t.last_at ? new Date(t.last_at * 1000).toLocaleString() : t.last_ts;
    return `
      <div class="row-item${sel}" data-peer="${escapeHtml(t.peer)}">
        <div>
          <div class="row-title">${escapeHtml(t.peer)}</div>
          <div class="row-sub">${escapeHtml(prefix + t.last_text)}</div>
        </div>
        <div class="row-meta">${dt}</div>
      </div>`;
  }).join('');
  el.querySelectorAll('.row-item').forEach((row) => {
    row.addEventListener('click', () => selectThread(row.dataset.peer));
  });
}

function renderMessages(msgs) {
  state.messages = msgs || [];
  const el = $('message-list');
  if (!state.messages.length) {
    el.innerHTML = '<div class="empty">暂无消息，在下方输入内容即可发送</div>';
    return;
  }
  el.innerHTML = state.messages.map((m) => `
    <div class="bubble ${m.direction === 'out' ? 'out' : 'in'}">
      <div>${escapeHtml(m.text)}</div>
      <div class="bubble-time">${escapeHtml((m.ts || '').replace('T', ' ').slice(0, 19))}</div>
    </div>`).join('');
  el.scrollTop = el.scrollHeight;
}

function escapeHtml(s) {
  return String(s ?? '').replace(/[&<>"']/g, (ch) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]
  ));
}

async function selectThread(peer) {
  state.selectedPeer = peer;
  $('sms-peer-input').value = peer;
  renderThreads(state.threads);
  const res = await api(`/api/messages?peer=${encodeURIComponent(peer)}`);
  renderMessages(res.messages);
}

async function refreshAll() {
  const [st, calls, threads] = await Promise.all([
    api('/api/status'),
    api('/api/calls'),
    api('/api/threads'),
  ]);
  renderModemStatus(st.modem);
  renderCallState(st.call);
  renderCalls(calls.calls);
  renderThreads(threads.threads);
  if (state.selectedPeer) {
    const res = await api(`/api/messages?peer=${encodeURIComponent(state.selectedPeer)}`);
    renderMessages(res.messages);
  }
}

function stopEvents() {
  state.eventsGen++;
  clearTimeout(state.eventsReconnectTimer);
  state.eventsReconnectTimer = null;
  if (state.eventsWs) {
    try { state.eventsWs.close(); } catch {}
    state.eventsWs = null;
  }
}

function connectEvents(isReconnect = false) {
  stopEvents();
  const gen = state.eventsGen;
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  const ws = new WebSocket(`${proto}//${location.host}/ws/events`);
  ws.onopen = () => {
    if (gen === state.eventsGen && isReconnect) {
      refreshAll().catch(() => {});
    }
  };
  ws.onmessage = (ev) => {
    if (gen !== state.eventsGen) return;
    try {
      const msg = JSON.parse(ev.data);
      if (msg.type === 'status') {
        renderModemStatus(msg.data.modem);
        renderCallState(msg.data.call);
      } else if (msg.type === 'call.state') {
        renderCallState(msg.data);
      } else if (msg.type === 'call.history') {
        renderCalls(msg.data.calls);
      } else if (msg.type === 'sms.new') {
        toast(`新短信 (${msg.data.peer})`);
        api('/api/threads').then((r) => renderThreads(r.threads)).catch(() => {});
        if (state.selectedPeer === msg.data.peer) {
          selectThread(msg.data.peer).catch(() => {});
        }
      }
    } catch {}
  };
  ws.onclose = (ev) => {
    if (gen !== state.eventsGen || ev.code === 4000) return;
    state.eventsReconnectTimer = setTimeout(() => {
      if (gen === state.eventsGen && !$('app').classList.contains('hidden')) {
        connectEvents(true);
      }
    }, 3000);
  };
  state.eventsWs = ws;
}

// --- Event Listeners ---
$('login-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  $('auth-error').textContent = '';
  try {
    await api('/api/login', {
      method: 'POST',
      body: JSON.stringify({ token: $('token-input').value.trim() }),
    });
    $('token-input').value = '';
    showApp();
    await refreshAll();
    connectEvents(false);
  } catch (err) {
    $('auth-error').textContent = err.message;
  }
});

$('btn-logout').addEventListener('click', async () => {
  await api('/api/logout', { method: 'POST' }).catch(() => {});
  showAuth();
});

document.querySelectorAll('.tab').forEach((btn) => {
  btn.addEventListener('click', () => {
    document.querySelectorAll('.tab').forEach((b) => b.classList.remove('active'));
    btn.classList.add('active');
    const tab = btn.dataset.tab;
    $('view-phone').classList.toggle('hidden', tab !== 'phone');
    $('view-messages').classList.toggle('hidden', tab !== 'messages');
  });
});

$('main-keypad').querySelectorAll('button').forEach((btn) => {
  btn.addEventListener('click', () => {
    const k = btn.dataset.key;
    $('dial-input').value += k;
    playDtmfBeep(k);
  });
});

$('btn-plus').addEventListener('click', () => { $('dial-input').value += '+'; });
$('btn-backspace').addEventListener('click', () => {
  const v = $('dial-input').value;
  $('dial-input').value = v.slice(0, -1);
});

$('btn-dial-sms').addEventListener('click', () => {
  const num = $('dial-input').value.trim();
  document.querySelector('.tab[data-tab="messages"]').click();
  if (num) {
    state.selectedPeer = num;
    $('sms-peer-input').value = num;
    selectThread(num).catch(() => {});
  }
  $('sms-text').focus();
});

$('btn-call').addEventListener('click', async () => {
  const number = $('dial-input').value.trim();
  if (!number) return toast('请先输入号码');
  try {
    getUiAudio();
    const res = await api('/api/call/dial', { method: 'POST', body: JSON.stringify({ number }) });
    renderCallState(res.call);
  } catch (err) {
    toast(`拨号失败: ${err.message}`, 4000);
  }
});

$('btn-answer').addEventListener('click', async () => {
  try {
    getUiAudio();
    const res = await api('/api/call/answer', { method: 'POST' });
    renderCallState(res.call);
  } catch (err) {
    toast(`接听失败: ${err.message}`);
  }
});

$('btn-decline').addEventListener('click', async () => {
  await api('/api/call/hangup', { method: 'POST' }).catch((e) => toast(e.message));
});

$('btn-hangup').addEventListener('click', async () => {
  await api('/api/call/hangup', { method: 'POST' }).catch((e) => toast(e.message));
});

$('btn-mute').addEventListener('click', () => {
  state.muted = !state.muted;
  if (state.workletNode) state.workletNode.port.postMessage({ type: 'mute', muted: state.muted });
  $('btn-mute').classList.toggle('active', state.muted);
  $('btn-mute').textContent = state.muted ? '🔇 已静音' : '🎤 静音';
});

$('btn-toggle-dtmf').addEventListener('click', () => {
  $('incall-dtmf').classList.toggle('hidden');
});

$('incall-dtmf').querySelectorAll('button').forEach((btn) => {
  btn.addEventListener('click', async () => {
    const digit = btn.dataset.dtmf;
    playDtmfBeep(digit);
    await api('/api/call/dtmf', { method: 'POST', body: JSON.stringify({ digit }) })
      .catch((e) => toast(`DTMF 失败: ${e.message}`));
  });
});

$('btn-refresh-calls').addEventListener('click', () => {
  api('/api/calls').then((r) => renderCalls(r.calls)).catch(() => {});
});

$('btn-new-sms').addEventListener('click', () => {
  state.selectedPeer = '';
  $('sms-peer-input').value = '';
  $('message-list').innerHTML = '<div class="empty">输入上方号码并编写短信</div>';
  $('sms-peer-input').focus();
});

$('btn-call-peer').addEventListener('click', () => {
  const peer = $('sms-peer-input').value.trim();
  if (!peer) return toast('请先输入号码');
  $('dial-input').value = peer;
  document.querySelector('.tab[data-tab="phone"]').click();
  $('btn-call').click();
});

let previewTimer = null;
$('sms-text').addEventListener('input', () => {
  clearTimeout(previewTimer);
  previewTimer = setTimeout(async () => {
    try {
      const info = await api('/api/sms/preview', {
        method: 'POST',
        body: JSON.stringify({ text: $('sms-text').value }),
      });
      $('sms-counter').textContent = `${info.encoding} · ${info.units}/${info.max_single} (${info.segments} 条)`;
    } catch {}
  }, 150);
});

$('sms-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const to = $('sms-peer-input').value.trim();
  const text = $('sms-text').value;
  if (!to) return toast('请输入收件人号码');
  if (!text) return toast('请输入短信内容');
  $('btn-send-sms').disabled = true;
  try {
    const res = await api('/api/sms/send', { method: 'POST', body: JSON.stringify({ to, text }) });
    $('sms-text').value = '';
    $('sms-counter').textContent = 'GSM-7 · 0/160 (1 条)';
    toast('短信已发送');
    const peer = (res.message && res.message.peer) || to;
    await selectThread(peer);
    const th = await api('/api/threads');
    renderThreads(th.threads);
  } catch (err) {
    toast(`发送失败: ${err.message}`, 4000);
  } finally {
    $('btn-send-sms').disabled = false;
  }
});

// Simulator helpers
$('btn-sim-call').addEventListener('click', async () => {
  await api('/api/sim/incoming', { method: 'POST', body: JSON.stringify({ kind: 'call', peer: '+14155550199' }) })
    .catch((e) => toast(e.message));
});
$('btn-sim-sms').addEventListener('click', async () => {
  await api('/api/sim/incoming', {
    method: 'POST',
    body: JSON.stringify({ kind: 'sms', peer: '+14155550199', text: '模拟短信：您的验证码是 648291（5分钟有效）' }),
  }).catch((e) => toast(e.message));
});

// Boot
(async function boot() {
  try {
    const auth = await api('/api/auth');
    if (auth.has_ca_cert) $('ca-hint').classList.remove('hidden');
    if (auth.authenticated) {
      showApp();
      await refreshAll();
      connectEvents(false);
    } else {
      showAuth();
    }
  } catch {
    showAuth();
  }
})();

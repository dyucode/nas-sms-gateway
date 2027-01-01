// NAS Remote Phone — Apple/macOS-style Dual-Theme Dashboard (v1.2.0 Multi-SIM + i18n)

import {
  applyDomI18n,
  getLangPref,
  getLocaleTag,
  LANG_LABELS,
  resolveSystemLang,
  setLangPref,
  t,
} from './i18n.js';

const $ = (id) => document.getElementById(id);

const state = {
  authenticated: false,
  view: 'overview',
  subtab: 'phone',
  modems: [],
  selectedModemId: 'all', // 'all' or specific modem id
  activeLineId: 'default', // specific modem used for Dial / SMS / WS Audio
  modem: {},
  call: { state: 'idle' },
  incomingCall: null,
  health: {},
  latestOtp: null,
  signalHistory: [],
  stats: {},
  contacts: [],
  contactMap: {},
  threads: [],
  selectedPeer: '',
  selectedPeerModem: '',
  messages: [],
  calls: [],
  debugMode: false,
  logLevel: 'ALL',
  notifyLang: 'auto',
  notifyLangEffective: 'en',
  muted: false,
  micGain: parseFloat(localStorage.getItem('rp_mic_gain') || '1.0'),
  spkGain: parseFloat(localStorage.getItem('rp_spk_gain') || '1.0'),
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
  ownsActiveCall: false,
  lastNotifiedCallId: null,
  msgReqGen: 0,
  searchReqGen: 0,
  timerInterval: null,
  ringInterval: null,
  lastSmsCounterInfo: null,
  lastLogs: [],
};

function escapeHtml(s) {
  return String(s ?? '').replace(/[&<>"']/g, (ch) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]
  ));
}

function toast(msg, ms = 2800) {
  const el = $('toast');
  el.textContent = msg;
  el.classList.remove('hidden');
  clearTimeout(toast._t);
  toast._t = setTimeout(() => el.classList.add('hidden'), ms);
}

function copyText(text, label = t('common.copied')) {
  if (!text) return;
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(() => toast(`${label}: ${text}`)).catch(() => fallbackCopy(text, label));
  } else {
    fallbackCopy(text, label);
  }
}

function fallbackCopy(text, label) {
  const ta = document.createElement('textarea');
  ta.value = text;
  document.body.appendChild(ta);
  ta.select();
  try { document.execCommand('copy'); toast(`${label}: ${text}`); } catch {}
  document.body.removeChild(ta);
}

function contactName(peer) {
  return state.contactMap[peer] || '';
}

function modemById(id) {
  return state.modems.find((m) => m.id === id) || null;
}

function modemLabel(id) {
  const m = modemById(id);
  if (m) return m.label || m.operator || m.id;
  return id || 'default';
}

function hasMultiModem() {
  return state.modems.length > 1;
}

function resolveLineId(preferred) {
  if (preferred && modemById(preferred)) return preferred;
  if (state.selectedModemId !== 'all' && modemById(state.selectedModemId)) return state.selectedModemId;
  if (state.activeLineId && modemById(state.activeLineId)) return state.activeLineId;
  if (state.modems.length) return state.modems[0].id;
  return 'default';
}

function formatDuration(sec) {
  const m = String(Math.floor(sec / 60)).padStart(2, '0');
  const s = String(sec % 60).padStart(2, '0');
  return `${m}:${s}`;
}

function signalQuality(dbm) {
  if (dbm == null) return { level: 0, pct: 0, text: t('signal.unknown') };
  if (dbm >= -85) return { level: 4, pct: 95, text: t('signal.excellent') };
  if (dbm >= -95) return { level: 3, pct: 72, text: t('signal.good') };
  if (dbm >= -105) return { level: 2, pct: 46, text: t('signal.fair') };
  return { level: 1, pct: 22, text: t('signal.weak') };
}

// --- Language / i18n ---
function syncLangSelects() {
  const pref = getLangPref();
  const sysName = LANG_LABELS[resolveSystemLang()] || 'English';
  const autoLabel = t('lang.autoOption', { lang: sysName });

  ['auth-lang-select', 'topbar-lang-select', 'pref-lang-select'].forEach((id) => {
    const sel = $(id);
    if (!sel) return;
    const autoOpt = sel.querySelector('option[value="auto"]');
    if (autoOpt) autoOpt.textContent = autoLabel;
    sel.value = pref;
  });

  const nSel = $('pref-notify-lang');
  if (nSel) {
    const effName = LANG_LABELS[state.notifyLangEffective] || LANG_LABELS.en;
    const autoOpt = nSel.querySelector('option[value="auto"]');
    if (autoOpt) autoOpt.textContent = t('lang.autoOption', { lang: effName });
    nSel.value = state.notifyLang || 'auto';
  }
}

function updateViewMeta() {
  const view = state.view || 'overview';
  $('page-title').textContent = t(`view.${view}.title`);
  if (view === 'overview') {
    const m = state.modem || {};
    if (m.connected) {
      $('page-subtitle').textContent = t('view.overview.subtitleOnline', {
        operator: m.operator || t('common.unknownOperator'),
        mode: m.volte ? t('view.overview.subtitleOnlineVoice') : t('view.overview.subtitleOnlineSms'),
      });
    } else {
      $('page-subtitle').textContent = t('view.overview.subtitleOffline');
    }
  } else {
    $('page-subtitle').textContent = t(`view.${view}.subtitle`);
  }
}

function refreshAllLocalized() {
  applyDomI18n(document);
  syncLangSelects();
  if (!state.authenticated) return;
  updateViewMeta();
  renderModemSwitcher();
  renderMultiSimStrip();
  renderLineSelectors();
  renderModemsSettings();
  renderModemStatus(state.modem);
  renderCallState(state.call, { allowAutoAudio: false });
  renderOtpCard(state.latestOtp);
  renderSignalChart(state.signalHistory);
  renderStats(state.stats);
  renderDiagnostics();
  renderCalls(state.calls);
  renderThreads(state.threads);
  if (state.messages.length) renderMessages(state.messages);
  renderContacts();
  applyDebugMode(state.debugMode);
  updateNotifStatus();
  updateDialHint();
  renderSmsCounter();
  if (state.lastLogs.length) renderLogs(state.lastLogs);
  if ($('btn-mute')) $('btn-mute').textContent = state.muted ? t('phone.muted') : t('phone.mute');
}

function applyLanguagePref(pref) {
  setLangPref(pref);
  refreshAllLocalized();
}

// --- Theme ---
function applyTheme(theme) {
  const tMode = theme === 'dark' ? 'dark' : 'light';
  document.documentElement.setAttribute('data-theme', tMode);
  localStorage.setItem('rp_theme', tMode);
  $('theme-icon-sun').classList.toggle('hidden', tMode === 'dark');
  $('theme-icon-moon').classList.toggle('hidden', tMode !== 'dark');
}

// --- Desktop Notifications (privacy-safe by default: no SMS plaintext) ---
function maybeNotify(title, body) {
  if (typeof Notification === 'undefined' || Notification.permission !== 'granted') return;
  if (!document.hidden) return;
  try { new Notification(title, { body, icon: '/icon.svg' }); } catch {}
}

function updateNotifStatus() {
  const el = $('notif-status-text');
  const btn = $('btn-enable-notif');
  if (typeof Notification === 'undefined') {
    el.textContent = t('settings.notifUnsupported');
    btn.disabled = true;
    btn.textContent = t('settings.notifBlockedBtn');
    return;
  }
  if (Notification.permission === 'granted') {
    el.textContent = t('settings.notifGranted');
    btn.textContent = t('settings.notifEnabledBtn');
    btn.disabled = true;
  } else if (Notification.permission === 'denied') {
    el.textContent = t('settings.notifDenied');
    btn.textContent = t('settings.notifBlockedBtn');
    btn.disabled = true;
  } else {
    el.textContent = t('settings.notifPrompt');
    btn.textContent = t('settings.notifEnableBtn');
    btn.disabled = false;
  }
}

// --- API ---
async function api(path, opts = {}) {
  const res = await fetch(path, {
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json', ...(opts.headers || {}) },
    ...opts,
  });
  const data = await res.json().catch(() => ({}));
  if (res.status === 401 && !opts.skipAuthRedirect) {
    showAuth();
    throw new Error(t('auth.reloginError'));
  }
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

function clearSensitiveState() {
  state.modems = [];
  state.modem = {};
  state.call = { state: 'idle' };
  state.incomingCall = null;
  state.health = {};
  state.latestOtp = null;
  state.signalHistory = [];
  state.stats = {};
  state.contacts = [];
  state.contactMap = {};
  state.threads = [];
  state.selectedPeer = '';
  state.selectedPeerModem = '';
  state.messages = [];
  state.calls = [];
  state.lastLogs = [];
  state.ownsActiveCall = false;
  state.lastNotifiedCallId = null;
  state.msgReqGen++;
  state.searchReqGen++;
  clearInterval(state.timerInterval);
  stopRingtone();
  if ($('message-list')) $('message-list').innerHTML = '';
  if ($('thread-list')) $('thread-list').innerHTML = '';
  if ($('call-list')) $('call-list').innerHTML = '';
  if ($('contacts-list')) $('contacts-list').innerHTML = '';
  if ($('log-viewer')) $('log-viewer').textContent = '';
  if ($('debug-at-output')) $('debug-at-output').textContent = '';
  if ($('debug-action-output')) {
    $('debug-action-output').textContent = '';
    $('debug-action-output').classList.add('hidden');
  }
  if ($('incoming-banner')) $('incoming-banner').classList.add('hidden');
  if ($('otp-code-display')) $('otp-code-display').innerHTML = '<span>—</span>'.repeat(6);
  if ($('otp-source')) $('otp-source').textContent = '';
  if ($('otp-preview')) $('otp-preview').textContent = '';
  if ($('sms-text')) $('sms-text').value = '';
  if ($('sms-peer-input')) $('sms-peer-input').value = '';
  if ($('dial-input')) $('dial-input').value = '';
  if ($('contact-peer')) $('contact-peer').value = '';
  if ($('contact-name')) $('contact-name').value = '';
  if ($('contact-note')) $('contact-note').value = '';
  if ($('modems-list')) $('modems-list').innerHTML = '';
  if ($('active-peer')) $('active-peer').textContent = '--';
  if ($('active-peer-number')) $('active-peer-number').textContent = '';
  state.authGen = (state.authGen || 0) + 1;
}

function showAuth() {
  state.authenticated = false;
  stopAudioBridge();
  stopEvents();
  clearSensitiveState();
  $('app').classList.add('hidden');
  $('auth-screen').classList.remove('hidden');
  $('token-input').focus();
}

function showApp() {
  state.authenticated = true;
  $('auth-screen').classList.add('hidden');
  $('app').classList.remove('hidden');
}

// --- View Routing ---
function switchView(view) {
  state.view = view;
  document.querySelectorAll('#main-nav .nav-item').forEach((b) => {
    b.classList.toggle('active', b.dataset.view === view);
  });
  ['overview', 'comms', 'diagnostics', 'settings'].forEach((v) => {
    $(`view-${v}`).classList.toggle('hidden', v !== view);
  });
  window.scrollTo({ top: 0 });
  updateViewMeta();
  if (view === 'diagnostics') {
    loadLogs().catch(() => {});
    renderDiagnostics();
  } else if (view === 'settings') {
    updateNotifStatus();
    renderContacts();
    renderModemsSettings();
  } else if (view === 'comms') {
    const q = modemQuery();
    api(`/api/threads${q}`).then((r) => renderThreads(r.threads)).catch(() => {});
    api(`/api/calls${q}`).then((r) => renderCalls(r.calls)).catch(() => {});
  }
}

function switchSubtab(tab) {
  state.subtab = tab;
  document.querySelectorAll('.sub-tab').forEach((b) => b.classList.toggle('active', b.dataset.subtab === tab));
  $('pane-phone').classList.toggle('hidden', tab !== 'phone');
  $('pane-sms').classList.toggle('hidden', tab !== 'sms');
}

function modemQuery() {
  if (state.selectedModemId && state.selectedModemId !== 'all') {
    return `?modem_id=${encodeURIComponent(state.selectedModemId)}`;
  }
  return '';
}

function selectModem(modemId) {
  state.selectedModemId = modemId || 'all';
  if (state.selectedModemId !== 'all') state.activeLineId = state.selectedModemId;
  renderModemSwitcher();
  renderMultiSimStrip();
  renderLineSelectors();
  refreshAll().catch(() => {});
}

// --- Web Audio DTMF & Ringtone ---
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
    gain.gain.setValueAtTime(0.11, now);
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

// --- Full-Duplex 8kHz PCM Audio Bridge (generation-guarded, explicit ownership) ---
function isCallAudioState(s) {
  return s === 'dialing' || s === 'alerting' || s === 'active';
}

function cleanupAudioResources(stream, ctx, worklet, ws) {
  if (ws) { try { ws.close(); } catch {} }
  if (worklet) { try { worklet.disconnect(); } catch {} }
  if (stream) { stream.getTracks().forEach((t) => t.stop()); }
  if (ctx) { ctx.close().catch(() => {}); }
}

function syncWorkletGain() {
  if (state.workletNode) {
    state.workletNode.port.postMessage({ type: 'gain', micGain: state.micGain, spkGain: state.spkGain });
  }
}

function syncGainControls() {
  const micPct = Math.round(state.micGain * 100);
  const spkPct = Math.round(state.spkGain * 100);
  ['call-mic-gain', 'pref-mic-gain'].forEach((id) => { const el = $(id); if (el) el.value = String(micPct); });
  ['call-spk-gain', 'pref-spk-gain'].forEach((id) => { const el = $(id); if (el) el.value = String(spkPct); });
  ['call-mic-gain-val', 'pref-mic-gain-val'].forEach((id) => { const el = $(id); if (el) el.textContent = `${micPct}%`; });
  ['call-spk-gain-val', 'pref-spk-gain-val'].forEach((id) => { const el = $(id); if (el) el.textContent = `${spkPct}%`; });
  syncWorkletGain();
}

function startAudioBridge(targetModemId) {
  if (!state.authenticated || !isCallAudioState(state.call.state)) return Promise.resolve();
  if (state.audioWs && (state.audioWs.readyState === WebSocket.OPEN || state.audioWs.readyState === WebSocket.CONNECTING)) {
    return Promise.resolve();
  }
  if (state.audioInitPromise) return state.audioInitPromise;

  state.ownsActiveCall = true;
  state.audioDisplaced = false;
  clearTimeout(state.audioReconnectTimer);
  state.audioReconnectTimer = null;
  const gen = ++state.audioGen;
  const callModem = targetModemId || state.call.modem_id || resolveLineId();

  const p = (async () => {
    let stream = null;
    let ctx = null;
    let worklet = null;
    let ws = null;
    $('audio-status').textContent = t('phone.audioRequesting');
    if ($('btn-join-audio')) $('btn-join-audio').classList.add('hidden');
    try {
      if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
        throw new Error(t('phone.audioHttpsError'));
      }
      stream = await navigator.mediaDevices.getUserMedia({
        audio: {
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
          channelCount: 1,
        },
      });
      if (gen !== state.audioGen || !state.authenticated || !isCallAudioState(state.call.state)) {
        cleanupAudioResources(stream, null, null, null);
        return;
      }

      const Ctx = window.AudioContext || window.webkitAudioContext;
      ctx = new Ctx();
      await ctx.audioWorklet.addModule('/pcm-worklet.js');
      if (gen !== state.audioGen || !state.authenticated || !isCallAudioState(state.call.state)) {
        cleanupAudioResources(stream, ctx, null, null);
        return;
      }

      const source = ctx.createMediaStreamSource(stream);
      worklet = new AudioWorkletNode(ctx, 'pcm-bridge');
      worklet.port.postMessage({ type: 'mute', muted: state.muted });
      worklet.port.postMessage({ type: 'gain', micGain: state.micGain, spkGain: state.spkGain });
      source.connect(worklet);
      worklet.connect(ctx.destination);

      const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
      const qs = callModem ? `?modem_id=${encodeURIComponent(callModem)}` : '';
      ws = new WebSocket(`${proto}//${location.host}/ws/audio${qs}`);
      ws.binaryType = 'arraybuffer';

      ws.onopen = () => {
        if (gen !== state.audioGen) {
          cleanupAudioResources(stream, ctx, worklet, ws);
          return;
        }
        $('audio-status').textContent = t('phone.audioConnected');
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
        $('meter-mic').style.width = '0%';
        $('meter-spk').style.width = '0%';
        if (ev.code === 4001) {
          state.audioDisplaced = true;
          state.ownsActiveCall = false;
          $('audio-status').textContent = t('phone.audioDisplaced');
          if ($('btn-join-audio')) $('btn-join-audio').classList.remove('hidden');
          return;
        }
        if (state.ownsActiveCall && isCallAudioState(state.call.state) && state.authenticated) {
          $('audio-status').textContent = t('phone.audioReconnecting');
          state.audioReconnectTimer = setTimeout(() => {
            if (gen === state.audioGen && state.ownsActiveCall && isCallAudioState(state.call.state)) {
              startAudioBridge(callModem);
            }
          }, 1500);
        }
      };

      worklet.port.onmessage = (ev) => {
        if (gen !== state.audioGen) return;
        if (ev.data && ev.data.type === 'levels') {
          $('meter-mic').style.width = `${Math.round(ev.data.mic * 100)}%`;
          $('meter-spk').style.width = `${Math.round(ev.data.spk * 100)}%`;
          return;
        }
        if (ev.data instanceof ArrayBuffer && ws.readyState === WebSocket.OPEN) {
          ws.send(ev.data);
        }
      };

      state.micStream = stream;
      state.audioCtx = ctx;
      state.workletNode = worklet;
      state.audioWs = ws;
      $('btn-mute').classList.toggle('active', state.muted);
      $('btn-mute').textContent = state.muted ? t('phone.muted') : t('phone.mute');
    } catch (err) {
      cleanupAudioResources(stream, ctx, worklet, ws);
      if (gen === state.audioGen) {
        $('audio-status').textContent = t('phone.audioInitFail', { err: err.message });
        if ($('btn-join-audio')) $('btn-join-audio').classList.remove('hidden');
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
  if ($('meter-mic')) $('meter-mic').style.width = '0%';
  if ($('meter-spk')) $('meter-spk').style.width = '0%';
}

// --- Multi-SIM Rendering ---
function renderModemSwitcher() {
  const el = $('modem-switcher');
  if (!el) return;
  if (!hasMultiModem()) {
    el.classList.add('hidden');
    el.innerHTML = '';
    return;
  }
  el.classList.remove('hidden');
  const allActive = state.selectedModemId === 'all' ? ' active' : '';
  const allOnline = state.modems.filter((m) => m.connected).length;
  const rows = [
    `<button type="button" class="modem-chip${allActive}" data-select-modem="all">
       <span class="modem-chip-left"><span class="dot ${allOnline ? 'online' : 'offline'}"></span><span class="modem-chip-name">${escapeHtml(t('sim.allSims'))}</span></span>
       <span class="muted-xs">${allOnline}/${state.modems.length}</span>
     </button>`,
  ];
  state.modems.forEach((m) => {
    const act = state.selectedModemId === m.id ? ' active' : '';
    const dbm = m.rsrp != null ? m.rsrp : m.rssi_dbm;
    rows.push(
      `<button type="button" class="modem-chip${act}" data-select-modem="${escapeHtml(m.id)}">
         <span class="modem-chip-left"><span class="dot ${m.connected ? 'online' : 'offline'}"></span><span class="modem-chip-name">${escapeHtml(m.label || m.operator || m.id)}</span></span>
         <span class="muted-xs">${dbm != null ? `${dbm}` : '--'}</span>
       </button>`
    );
  });
  el.innerHTML = rows.join('');
  el.querySelectorAll('[data-select-modem]').forEach((b) => {
    b.addEventListener('click', () => selectModem(b.dataset.selectModem));
  });
}

function renderMultiSimStrip() {
  const el = $('multi-sim-strip');
  if (!el) return;
  if (!hasMultiModem()) {
    el.classList.add('hidden');
    el.innerHTML = '';
    return;
  }
  el.classList.remove('hidden');
  el.innerHTML = state.modems.map((m) => {
    const act = state.selectedModemId === m.id ? ' active' : '';
    const dbm = m.rsrp != null ? m.rsrp : m.rssi_dbm;
    return `
      <button type="button" class="sim-card${act}" data-strip-modem="${escapeHtml(m.id)}">
        <div class="sim-card-top">
          <div class="sim-card-title">
            <span class="dot ${m.connected ? 'online' : 'offline'}"></span>
            <span>${escapeHtml(m.label || m.operator || m.id)}</span>
          </div>
          ${m.volte && m.connected ? `<span class="pill blue">${escapeHtml(t('hero.volteReady'))}</span>` : ''}
        </div>
        <div class="sim-card-meta">
          <span>${escapeHtml([m.operator || t('common.offline'), m.band || m.rat].filter(Boolean).join(' · '))}</span>
          <strong>${dbm != null ? `${dbm} dBm` : '--'}</strong>
        </div>
      </button>`;
  }).join('');
  el.querySelectorAll('[data-strip-modem]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const next = btn.dataset.stripModem;
      selectModem(state.selectedModemId === next ? 'all' : next);
    });
  });
}

function renderLineSelectors() {
  const show = hasMultiModem();
  const lineId = resolveLineId(state.activeLineId);
  state.activeLineId = lineId;

  const optsHtml = state.modems.map((m) => (
    `<option value="${escapeHtml(m.id)}">${escapeHtml(m.label || m.id)}${m.operator ? ` · ${escapeHtml(m.operator)}` : ''}</option>`
  )).join('');

  $('dial-modem-row').classList.toggle('hidden', !show);
  if ($('dial-modem-select')) {
    $('dial-modem-select').innerHTML = optsHtml;
    $('dial-modem-select').value = lineId;
  }
  $('sms-modem-select').classList.toggle('hidden', !show);
  if ($('sms-modem-select')) {
    $('sms-modem-select').innerHTML = optsHtml;
    const lockedMid = (state.selectedPeer && state.selectedPeerModem && modemById(state.selectedPeerModem))
      ? state.selectedPeerModem
      : '';
    $('sms-modem-select').value = lockedMid || lineId;
    $('sms-modem-select').disabled = !!lockedMid;
  }
}

function renderModemsSettings() {
  const list = $('modems-list');
  const count = $('modems-count');
  if (!list || !count) return;
  count.textContent = String(state.modems.length);
  if (!state.modems.length) {
    list.innerHTML = `<div class="empty">${escapeHtml(t('sim.noModems'))}</div>`;
    return;
  }
  list.innerHTML = state.modems.map((m) => {
    const meta = [
      m.port_path ? t('sim.portPrefix', { port: m.port_path }) : '',
      m.operator || '',
      m.iccid_tail ? t('sim.iccidTail', { tail: m.iccid_tail }) : '',
      m.imei_tail ? t('sim.imeiTail', { tail: m.imei_tail }) : '',
    ].filter(Boolean).join(' · ');
    return `
      <form class="modem-edit-row" data-modem-form="${escapeHtml(m.id)}">
        <div class="modem-edit-head">
          <span><span class="dot ${m.connected ? 'online' : 'offline'}"></span> <strong>${escapeHtml(m.id)}</strong></span>
          <span>${escapeHtml(meta || t('common.offline'))}</span>
        </div>
        <input name="label" type="text" value="${escapeHtml(m.label || '')}" placeholder="${escapeHtml(t('sim.labelPlaceholder'))}" />
        <input name="phone_number" type="tel" value="${escapeHtml(m.phone_number || '')}" placeholder="${escapeHtml(t('sim.numberPlaceholder'))}" />
        <button type="submit" class="btn primary sm">${escapeHtml(t('sim.saveBtn'))}</button>
      </form>`;
  }).join('');
  list.querySelectorAll('[data-modem-form]').forEach((form) => {
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      const mid = form.dataset.modemForm;
      const label = form.elements.label.value.trim();
      const phone_number = form.elements.phone_number.value.trim();
      try {
        const res = await api(`/api/modems/${encodeURIComponent(mid)}`, {
          method: 'POST',
          body: JSON.stringify({ label, phone_number }),
        });
        state.modems = res.modems || state.modems;
        toast(t('sim.savedToast'));
        renderModemSwitcher();
        renderMultiSimStrip();
        renderLineSelectors();
        renderModemsSettings();
      } catch (err) {
        toast(t('sim.saveFail', { err: err.message }));
      }
    });
  });
}

// --- Rendering ---
function renderModemStatus(m) {
  state.modem = m || {};
  const online = !!m.connected;
  const dbm = m.rsrp != null ? m.rsrp : m.rssi_dbm;
  const q = signalQuality(dbm);

  $('modem-dot').className = `dot ${online ? 'online' : 'offline'}`;
  $('top-status-pill').className = `status-pill ${online ? 'online' : 'offline'}`;
  $('top-status-text').textContent = online ? t('topbar.modemOnline') : t('topbar.modemOffline');
  $('mini-dot').className = `dot ${online ? 'online' : 'offline'}`;
  $('mini-operator').textContent = online ? (m.label || m.operator || t('common.connected')) : t('topbar.modemOffline');
  $('mini-sub').textContent = online
    ? `${m.operator || m.rat || t('common.cellular')}${m.volte ? ' · ' + t('hero.volteReady') : ''}`
    : t('sidebar.waitingReconnect');
  $('mini-bar-fill').style.width = `${online ? q.pct : 0}%`;
  $('mini-dbm').textContent = online && dbm != null ? `${dbm} dBm` : '-- dBm';

  updateViewMeta();

  $('hero-rat-pill').textContent = online ? [m.rat || '4G', m.duplex].filter(Boolean).join(' · ') : t('common.offline');
  $('hero-rat-pill').className = `pill ${online ? 'green' : 'red'}`;
  $('hero-volte-pill').classList.toggle('hidden', !(online && m.volte));
  $('hero-headline').textContent = online ? t('hero.connected') : t('hero.offline');
  $('hero-desc').textContent = online
    ? `${m.operator || t('common.cellular')} · ${q.text}${m.reg_state === 'roaming' ? t('hero.roaming') : (m.reg_state === 'home' ? t('hero.home') : '')}`
    : (m.last_error || t('hero.offlineHint'));

  document.querySelectorAll('#hero-signal-bars .bar').forEach((bar, i) => {
    bar.classList.toggle('on', online && i < q.level);
  });

  $('metric-rsrp').textContent = online && dbm != null ? dbm : '--';
  $('metric-band').textContent = online ? (m.band || m.rat || '--') : '--';
  $('metric-mode').textContent = online ? (m.volte ? t('hero.modeVolte') : t('hero.modeSmsOnly')) : t('common.offline');

  const me = (m.storage && m.storage.ME) || [0, 0];
  const sm = (m.storage && m.storage.SM) || [0, 0];
  const used = me[0] || 0;
  const total = me[1] || 0;
  const free = Math.max(0, total - used);
  const pct = total > 0 ? Math.min(100, Math.round((used / total) * 100)) : 0;
  $('storage-free-num').textContent = total > 0 ? String(free) : '--';
  $('storage-detail').textContent = `ME ${me[0]}/${me[1]} · SM ${sm[0]}/${sm[1]}`;
  $('storage-pct').textContent = `${pct}%`;
  const circ = 251.2;
  $('storage-arc').style.strokeDashoffset = String(circ * (1 - pct / 100));
  const sPill = $('storage-health-pill');
  if (pct >= 80) { sPill.className = 'pill red'; sPill.textContent = t('storage.tight'); }
  else if (pct >= 50) { sPill.className = 'pill amber'; sPill.textContent = t('storage.half'); }
  else { sPill.className = 'pill green'; sPill.textContent = t('storage.sufficient'); }

  const ch = m.channels || {};
  $('pill-chat').textContent = ch.chat ? t('storage.chatOn') : t('storage.chatOff');
  $('pill-chat').className = `pill ${ch.chat ? 'green' : 'neutral'}`;
  $('pill-tg').textContent = ch.telegram ? t('storage.tgOn') : t('storage.tgOff');
  $('pill-tg').className = `pill ${ch.telegram ? 'green' : 'neutral'}`;

  renderChecklist(m);
}

function renderChecklist(m) {
  const online = !!m.connected;
  const dbm = m.rsrp != null ? m.rsrp : m.rssi_dbm;
  const ch = m.channels || {};
  const items = [
    { label: t('checklist.modem'), ok: online, val: online ? t('common.connected') : t('common.offline') },
    { label: t('checklist.sim'), ok: !!m.sim_ready, val: m.sim_ready ? 'READY' : (online ? t('checklist.detecting') : '--') },
    {
      label: t('checklist.reg'),
      ok: m.reg_state === 'home' || m.reg_state === 'roaming',
      val: m.reg_state === 'roaming'
        ? t('checklist.regRoaming')
        : (m.reg_state === 'home' ? t('checklist.regHome') : (online ? t('checklist.regSearching') : '--')),
    },
    { label: t('checklist.volte'), ok: !!m.volte, val: m.volte ? t('checklist.imsReady') : t('checklist.imsInactive') },
    { label: t('checklist.signal'), ok: online && dbm != null && dbm > -105, warn: online && dbm != null && dbm <= -105, val: dbm != null ? `${dbm} dBm` : '--' },
    {
      label: t('checklist.notify'),
      ok: !!(ch.chat || ch.telegram),
      warn: !(ch.chat || ch.telegram),
      val: [ch.chat && 'Chat', ch.telegram && 'Telegram'].filter(Boolean).join(' + ') || t('checklist.webOnly'),
    },
  ];
  const allOk = items.slice(0, 4).every((it) => it.ok);
  const badge = $('checklist-badge');
  badge.textContent = allOk ? t('checklist.allOk') : (online ? t('checklist.warn') : t('checklist.error'));
  badge.className = `pill ${allOk ? 'green' : (online ? 'amber' : 'red')}`;

  $('health-checklist').innerHTML = items.map((it) => {
    const cls = it.ok ? 'ok' : (it.warn ? 'warn' : 'bad');
    const sym = it.ok ? '✓' : (it.warn ? '!' : '×');
    return `
      <div class="check-row">
        <div class="check-left"><span class="check-ico ${cls}">${sym}</span><span>${escapeHtml(it.label)}</span></div>
        <span class="check-val">${escapeHtml(it.val)}</span>
      </div>`;
  }).join('');
}

function renderOtpCard(otp) {
  state.latestOtp = otp || null;
  const slots = $('otp-code-display');
  const btn = $('btn-copy-otp');
  if (!otp || !otp.code) {
    $('otp-badge').textContent = t('otp.noneBadge');
    $('otp-badge').className = 'pill neutral';
    slots.classList.add('empty');
    slots.innerHTML = '<span>—</span>'.repeat(6);
    $('otp-source').textContent = t('otp.emptySource');
    $('otp-preview').textContent = t('otp.emptyPreview');
    btn.disabled = true;
    btn.textContent = t('otp.copyBtn');
    return;
  }
  const badgeParts = [otp.source || t('otp.autoDetected')];
  if (hasMultiModem() && otp.modem_label) badgeParts.push(otp.modem_label);
  $('otp-badge').textContent = badgeParts.join(' · ');
  $('otp-badge').className = 'pill blue';
  slots.classList.remove('empty');
  slots.innerHTML = otp.code.split('').map((d) => `<span>${escapeHtml(d)}</span>`).join('');
  const who = otp.contact_name || otp.peer || '';
  const dt = otp.created_at ? new Date(otp.created_at * 1000).toLocaleString(getLocaleTag()) : '';
  $('otp-source').textContent = [who, dt].filter(Boolean).join(' · ');
  $('otp-preview').textContent = otp.text || '';
  btn.disabled = false;
  btn.textContent = t('otp.copyBtnWithCode', { code: otp.code });
}

function renderStats(stats) {
  state.stats = stats || {};
  const inT = stats.in_today || 0;
  const outT = stats.out_today || 0;
  $('stat-sms-today').textContent = String(inT + outT);
  $('stat-sms-breakdown').textContent = t('stats.breakdown', { inCount: inT, outCount: outT });
  $('stat-calls-today').textContent = String(stats.calls_today || 0);
  $('stat-total-meta').textContent = t('stats.totalMeta', {
    msgs: stats.total_messages || 0,
    calls: stats.total_calls || 0,
  });
}

function renderSignalChart(history) {
  state.signalHistory = history || [];
  const svg = $('signal-chart-svg');
  const empty = $('chart-empty');
  const hasRsrp = state.signalHistory.some((p) => p.rsrp != null);
  const vals = state.signalHistory
    .map((p) => ({ ts: p.ts, v: hasRsrp ? p.rsrp : p.rssi_dbm }))
    .filter((p) => p.v != null);

  if (!vals.length) {
    svg.innerHTML = '';
    empty.classList.remove('hidden');
    $('chart-mean').textContent = '-- dBm';
    $('chart-curr-pill').textContent = t('chart.current', { val: '-- dBm' });
    $('diag-points-count').textContent = t('diag.pointsCount', { count: 0 });
    return;
  }
  empty.classList.add('hidden');
  const metric = hasRsrp ? 'RSRP' : 'RSSI';
  const mean = Math.round(vals.reduce((a, b) => a + b.v, 0) / vals.length);
  const curr = vals[vals.length - 1].v;
  $('chart-mean').textContent = `${metric} ${mean} dBm`;
  $('chart-curr-pill').textContent = t('chart.current', { val: `${metric} ${curr} dBm` });
  $('diag-points-count').textContent = t('diag.pointsCount', { count: vals.length });

  const W = 600, H = 160, padY = 16;
  const minV = Math.min(-115, ...vals.map((p) => p.v)) - 3;
  const maxV = Math.max(-65, ...vals.map((p) => p.v)) + 3;
  const minT = vals[0].ts;
  const maxT = vals[vals.length - 1].ts;
  const spanT = Math.max(1, maxT - minT);
  const mapX = (ts) => (vals.length === 1 ? W / 2 : ((ts - minT) / spanT) * W);
  const mapY = (v) => padY + ((maxV - v) / (maxV - minV)) * (H - padY * 2);

  const pts = vals.map((p) => `${mapX(p.ts).toFixed(1)},${mapY(p.v).toFixed(1)}`);
  const area = `M ${mapX(vals[0].ts).toFixed(1)},${H} L ${pts.join(' L ')} L ${mapX(maxT).toFixed(1)},${H} Z`;
  const weakY = mapY(-100).toFixed(1);
  const lastX = mapX(maxT).toFixed(1);
  const lastY = mapY(curr).toFixed(1);

  svg.innerHTML = `
    <defs>
      <linearGradient id="sigArea" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" stop-color="var(--chart-stroke)" stop-opacity="0.22"/>
        <stop offset="100%" stop-color="var(--chart-stroke)" stop-opacity="0.01"/>
      </linearGradient>
    </defs>
    <line x1="0" y1="${weakY}" x2="${W}" y2="${weakY}" stroke="var(--muted)" stroke-dasharray="5 5" stroke-opacity="0.45" stroke-width="1.2"/>
    <path d="${area}" fill="url(#sigArea)"/>
    <polyline points="${pts.join(' ')}" fill="none" stroke="var(--chart-stroke)" stroke-width="2.4" stroke-linejoin="round" stroke-linecap="round"/>
    <circle cx="${lastX}" cy="${lastY}" r="4.5" fill="var(--chart-stroke)" stroke="var(--surface)" stroke-width="2"/>
  `;
}

function renderDiagnostics() {
  const m = state.modem || {};
  const h = state.health || {};
  $('diag-grid').innerHTML = [
    [t('diag.healthStatus'), h.ok ? t('diag.statusOk') : t('diag.statusDegraded')],
    [t('diag.mainLoop'), h.loop_alive ? t('diag.loopRunning') : t('diag.loopStopped')],
    [t('diag.reconnects'), String(h.reconnects ?? 0)],
    [t('diag.pendingOutbox'), String(h.pending_outbox ?? 0)],
    [t('diag.droppedRx'), String(h.dropped_audio_rx ?? 0)],
    [t('diag.droppedTx'), String(h.pcm_dropped_tx ?? 0)],
  ].map(([k, v]) => `<div class="kv-item"><span>${escapeHtml(k)}</span><strong>${escapeHtml(v)}</strong></div>`).join('');

  $('diag-rf-summary').innerHTML = [
    ['RSRP', m.rsrp != null ? `${m.rsrp} dBm` : '--'],
    ['RSRQ', m.rsrq != null ? `${m.rsrq} dB` : '--'],
    ['RSSI', m.rssi_dbm != null ? `${m.rssi_dbm} dBm` : '--'],
    [t('diag.band'), m.band || '--'],
    [t('diag.duplex'), m.duplex || '--'],
    ['VoLTE IMS', m.volte ? t('diag.volteActive') : t('diag.volteInactive')],
  ].map(([k, v]) => `<div class="kv-item"><span>${escapeHtml(k)}</span><strong>${escapeHtml(v)}</strong></div>`).join('');
}

function showIncomingBanner(c) {
  state.incomingCall = c;
  const alias = contactName(c.peer);
  const lineTag = hasMultiModem() && c.modem_id ? t('sim.ringingOn', { line: modemLabel(c.modem_id) }) : '';
  $('incoming-peer').textContent = alias || c.peer || t('common.unknownNumber');
  $('incoming-number').textContent = [alias ? c.peer : '', lineTag].filter(Boolean).join(' · ');
  $('incoming-banner').classList.remove('hidden');
  startRingtone();
  if (c.call_id !== state.lastNotifiedCallId) {
    state.lastNotifiedCallId = c.call_id;
    maybeNotify(t('incoming.notifyTitle'), alias || c.peer || t('common.unknownNumber'));
  }
}

function hideIncomingBanner() {
  state.incomingCall = null;
  $('incoming-banner').classList.add('hidden');
  stopRingtone();
}

function renderCallState(c, opts = {}) {
  if (!state.authenticated) return;
  const incoming = c || { state: 'idle' };
  const isDifferentActiveModem = (
    isCallAudioState(state.call.state) &&
    incoming.modem_id &&
    state.call.modem_id &&
    incoming.modem_id !== state.call.modem_id
  );
  // Never let ANY event from another modem (idle OR ringing) kill the active call's audio!
  if (isDifferentActiveModem) {
    if (incoming.state === 'ringing') {
      showIncomingBanner(incoming);
    } else if (state.incomingCall && state.incomingCall.modem_id === incoming.modem_id && incoming.state === 'idle') {
      hideIncomingBanner();
    }
    return;
  }
  const allowAutoAudio = opts.allowAutoAudio === true;
  const prev = state.call.state;
  state.call = incoming;
  const s = state.call.state;

  if (s === 'ringing') {
    showIncomingBanner(state.call);
  } else if (!state.incomingCall || state.incomingCall.modem_id === state.call.modem_id) {
    hideIncomingBanner();
  }

  const active = isCallAudioState(s) || s === 'ending';
  $('dialer-idle').classList.toggle('hidden', active);
  $('dialer-active').classList.toggle('hidden', !active);

  if (active) {
    const labels = {
      dialing: t('phone.calling'),
      alerting: t('phone.alerting'),
      active: t('phone.active'),
      ending: t('phone.ending'),
    };
    const alias = contactName(state.call.peer);
    const lineInfo = hasMultiModem() && state.call.modem_id ? t('sim.callingVia', { line: modemLabel(state.call.modem_id) }) : '';
    $('active-state-label').textContent = [labels[s] || s, lineInfo].filter(Boolean).join(' · ');
    $('active-peer').textContent = alias || state.call.peer || '--';
    $('active-peer-number').textContent = alias ? state.call.peer : '';
    if (isCallAudioState(s)) {
      if ((allowAutoAudio || state.ownsActiveCall) && !state.audioDisplaced) {
        if ($('btn-join-audio')) $('btn-join-audio').classList.add('hidden');
        startAudioBridge(state.call.modem_id);
      } else if (!state.audioWs) {
        $('audio-status').textContent = t('phone.takeoverAudio');
        if ($('btn-join-audio')) $('btn-join-audio').classList.remove('hidden');
      }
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
    state.ownsActiveCall = false;
    if ($('btn-join-audio')) $('btn-join-audio').classList.add('hidden');
    if (prev !== 'idle') stopAudioBridge();
  }
}

function renderCalls(calls) {
  state.calls = calls || [];
  const el = $('call-list');
  if (!state.calls.length) {
    el.innerHTML = `<div class="empty">${escapeHtml(t('phone.noCalls'))}</div>`;
    return;
  }
  el.innerHTML = state.calls.map((c) => {
    const icon = c.direction === 'in'
      ? (c.status === 'missed' ? t('phone.dirMissed') : t('phone.dirIn'))
      : t('phone.dirOut');
    const dt = new Date(c.started_at * 1000).toLocaleString(getLocaleTag());
    const dur = c.duration_sec > 0 ? formatDuration(c.duration_sec) : c.status;
    const title = c.contact_name || contactName(c.peer) || c.peer;
    const tag = hasMultiModem() && (c.modem_label || c.modem_id)
      ? `<span class="line-tag">${escapeHtml(c.modem_label || modemLabel(c.modem_id))}</span>`
      : '';
    return `
      <div class="row-item" data-call-peer="${escapeHtml(c.peer)}" data-call-modem="${escapeHtml(c.modem_id || '')}">
        <div>
          <div class="row-title">${escapeHtml(title)}${tag}</div>
          <div class="row-sub">${escapeHtml(icon)} · ${escapeHtml(dur)}${c.contact_name ? ' · ' + escapeHtml(c.peer) : ''}</div>
        </div>
        <div class="row-meta">${escapeHtml(dt)}</div>
      </div>`;
  }).join('');
  el.querySelectorAll('.row-item').forEach((row) => {
    row.addEventListener('click', () => {
      $('dial-input').value = row.dataset.callPeer;
      if (row.dataset.callModem && modemById(row.dataset.callModem)) {
        state.activeLineId = row.dataset.callModem;
        renderLineSelectors();
      }
      updateDialHint();
    });
  });
}

function renderThreads(threads) {
  state.threads = threads || [];
  const el = $('thread-list');
  if (!state.threads.length) {
    el.innerHTML = `<div class="empty">${escapeHtml(t('sms.noThreads'))}</div>`;
    return;
  }
  el.innerHTML = state.threads.map((th) => {
    const mid = th.modem_id || 'default';
    const sel = (th.peer === state.selectedPeer && (!state.selectedPeerModem || state.selectedPeerModem === mid)) ? ' selected' : '';
    const prefix = th.last_direction === 'out' ? t('sms.mePrefix') : '';
    const dt = th.last_at ? new Date(th.last_at * 1000).toLocaleDateString(getLocaleTag()) : (th.last_ts || '').slice(0, 10);
    const title = th.contact_name || contactName(th.peer) || th.peer;
    const tag = hasMultiModem() && (th.modem_label || mid)
      ? `<span class="line-tag">${escapeHtml(th.modem_label || modemLabel(mid))}</span>`
      : '';
    return `
      <div class="row-item${sel}" data-peer="${escapeHtml(th.peer)}" data-modem="${escapeHtml(mid)}">
        <div>
          <div class="row-title">${escapeHtml(title)}${tag}</div>
          <div class="row-sub">${escapeHtml(prefix + th.last_text)}</div>
        </div>
        <div class="row-meta">${escapeHtml(dt)}</div>
      </div>`;
  }).join('');
  el.querySelectorAll('.row-item').forEach((row) => {
    row.addEventListener('click', () => selectThread(row.dataset.peer, row.dataset.modem));
  });
}

function renderMessages(msgs) {
  state.messages = msgs || [];
  const el = $('message-list');
  if (!state.messages.length) {
    el.innerHTML = `<div class="empty">${escapeHtml(t('sms.emptyThread'))}</div>`;
    return;
  }
  el.innerHTML = state.messages.map((m) => {
    const otpBtn = (m.otp && m.otp.code)
      ? `<button type="button" class="bubble-otp-btn" data-code="${escapeHtml(m.otp.code)}">${escapeHtml(t('sms.copyOtpBtn', { code: m.otp.code }))}</button>`
      : '';
    return `<div class="bubble ${m.direction === 'out' ? 'out' : 'in'}">${escapeHtml(m.text)}${otpBtn}<div class="bubble-time">${escapeHtml((m.ts || '').replace('T', ' ').slice(0, 19))}</div></div>`;
  }).join('');
  el.querySelectorAll('.bubble-otp-btn').forEach((b) => {
    b.addEventListener('click', () => copyText(b.dataset.code, t('common.otpCopied')));
  });
  el.scrollTop = el.scrollHeight;
}

function renderContacts() {
  $('contacts-count').textContent = t('settings.contactsCount', { count: state.contacts.length });
  const el = $('contacts-list');
  if (!state.contacts.length) {
    el.innerHTML = `<div class="empty">${escapeHtml(t('settings.noContacts'))}</div>`;
    return;
  }
  el.innerHTML = state.contacts.map((c) => `
    <div class="row-item">
      <div>
        <div class="row-title">${escapeHtml(c.name)}</div>
        <div class="row-sub">${escapeHtml(c.peer)}${c.note ? ' · ' + escapeHtml(c.note) : ''}</div>
      </div>
      <div style="display:flex;gap:6px;">
        <button class="btn soft sm" data-edit-peer="${escapeHtml(c.peer)}">${escapeHtml(t('common.edit'))}</button>
        <button class="btn red sm" data-del-peer="${escapeHtml(c.peer)}">${escapeHtml(t('common.delete'))}</button>
      </div>
    </div>`).join('');
  el.querySelectorAll('[data-edit-peer]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const found = state.contacts.find((c) => c.peer === btn.dataset.editPeer);
      if (found) {
        $('contact-peer').value = found.peer;
        $('contact-name').value = found.name;
        $('contact-note').value = found.note || '';
      }
    });
  });
  el.querySelectorAll('[data-del-peer]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      await api(`/api/contacts/${encodeURIComponent(btn.dataset.delPeer)}`, { method: 'DELETE' });
      toast(t('settings.contactDeleted'));
      await refreshOverview();
    });
  });
}

function renderSmsCounter() {
  const el = $('sms-counter');
  if (!el) return;
  const info = state.lastSmsCounterInfo;
  if (!info) {
    el.textContent = t('sms.counterDefault');
    return;
  }
  el.textContent = t('sms.counterFmt', info);
}

function updateDialHint() {
  const num = $('dial-input').value.trim();
  const n = contactName(num);
  $('dial-contact-hint').textContent = n ? t('phone.contactPrefix', { name: n }) : '';
}

async function selectThread(peer, modemId = '') {
  const reqGen = ++state.msgReqGen;
  state.selectedPeer = peer;
  state.selectedPeerModem = modemId || (state.selectedModemId !== 'all' ? state.selectedModemId : '');
  if (state.selectedPeerModem && modemById(state.selectedPeerModem)) {
    state.activeLineId = state.selectedPeerModem;
    renderLineSelectors();
  }
  $('sms-peer-input').value = peer;
  renderThreads(state.threads);
  const midQs = state.selectedPeerModem ? `&modem_id=${encodeURIComponent(state.selectedPeerModem)}` : '';
  const res = await api(`/api/messages?peer=${encodeURIComponent(peer)}${midQs}`);
  if (reqGen !== state.msgReqGen || state.selectedPeer !== peer) return;
  renderMessages(res.messages);
}

function applyDebugMode(enabled) {
  state.debugMode = !!enabled;
  const on = state.debugMode;
  $('debug-badge').classList.toggle('hidden', !on);
  $('debug-off-banner').classList.toggle('hidden', on);
  $('debug-toolbox').classList.toggle('hidden', !on);
  $('btn-clear-logs').classList.toggle('hidden', !on);
  const pill = $('debug-setting-pill');
  pill.textContent = on ? t('common.enabled') : t('common.disabled');
  pill.className = `pill ${on ? 'amber' : 'neutral'}`;
  const btn = $('btn-toggle-debug');
  btn.textContent = on ? t('settings.debugDisableBtn') : t('settings.debugEnableBtn');
  btn.className = `btn ${on ? 'red' : 'soft'} sm`;
}

function renderLogs(logs) {
  state.lastLogs = logs || [];
  const lines = state.lastLogs.map((l) => {
    const dt = new Date(l.ts * 1000).toLocaleTimeString(getLocaleTag());
    return `${dt} [${l.level}] ${l.logger}: ${l.message}`;
  });
  $('log-viewer').textContent = lines.length ? lines.join('\n') : t('diag.logsEmpty');
}

async function loadLogs() {
  const lvl = state.logLevel && state.logLevel !== 'ALL' ? `?level=${encodeURIComponent(state.logLevel)}` : '';
  const res = await api(`/api/logs${lvl}`);
  renderLogs(res.logs || []);
}

async function refreshOverview() {
  const authGen = state.authGen || 0;
  const ov = await api(`/api/overview${modemQuery()}`);
  if (!state.authenticated || authGen !== (state.authGen || 0)) return;
  state.modems = ov.modems || [];
  state.contacts = ov.contacts || [];
  state.contactMap = {};
  state.contacts.forEach((c) => { state.contactMap[c.peer] = c.name; });
  state.health = ov.health || {};
  state.notifyLang = ov.notify_lang || 'auto';
  state.notifyLangEffective = ov.notify_lang_effective || 'en';
  syncLangSelects();
  renderModemSwitcher();
  renderMultiSimStrip();
  renderLineSelectors();
  renderModemsSettings();
  applyDebugMode(ov.debug_mode);
  renderModemStatus(ov.modem);
  renderCallState(ov.call, { allowAutoAudio: false });
  renderOtpCard(ov.latest_otp);
  renderSignalChart(ov.signal_history);
  renderStats(ov.stats);
  renderContacts();
  renderDiagnostics();
  updateDialHint();
  if (ov.has_ca_cert) $('ca-hint').classList.remove('hidden');
}

async function refreshAll() {
  const q = modemQuery();
  const [, calls, threads] = await Promise.all([
    refreshOverview(),
    api(`/api/calls${q}`),
    api(`/api/threads${q}`),
  ]);
  renderCalls(calls.calls);
  renderThreads(threads.threads);
  if (state.selectedPeer) {
    const reqGen = ++state.msgReqGen;
    const midQs = state.selectedPeerModem ? `&modem_id=${encodeURIComponent(state.selectedPeerModem)}` : '';
    const res = await api(`/api/messages?peer=${encodeURIComponent(state.selectedPeer)}${midQs}`);
    if (reqGen === state.msgReqGen) renderMessages(res.messages);
  }
  if (state.view === 'diagnostics') {
    await loadLogs().catch(() => {});
  }
}

// --- WebSocket Events ---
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
    if (gen !== state.eventsGen || !state.authenticated) return;
    try {
      const msg = JSON.parse(ev.data);
      if (msg.type === 'modems.changed') {
        state.modems = (msg.data && msg.data.modems) || [];
        renderModemSwitcher();
        renderMultiSimStrip();
        renderLineSelectors();
        renderModemsSettings();
      } else if (msg.type === 'status') {
        if (msg.data.modems) {
          state.modems = msg.data.modems;
          renderModemSwitcher();
          renderMultiSimStrip();
          renderLineSelectors();
          renderModemsSettings();
        }
        const evMid = msg.data.modem_id || (msg.data.modem && msg.data.modem.id);
        if (state.selectedModemId === 'all' || !evMid || evMid === state.selectedModemId) {
          renderModemStatus(msg.data.modem);
          renderCallState(msg.data.call, { allowAutoAudio: false });
        }
      } else if (msg.type === 'call.state') {
        renderCallState(msg.data, { allowAutoAudio: false });
      } else if (msg.type === 'call.history') {
        api(`/api/calls${modemQuery()}`).then((r) => renderCalls(r.calls)).catch(() => {});
      } else if (msg.type === 'debug.mode') {
        applyDebugMode(msg.data && msg.data.enabled);
        if (state.view === 'diagnostics') loadLogs().catch(() => {});
      } else if (msg.type === 'sms.new') {
        const isIncoming = msg.data.direction === 'in';
        if (isIncoming) {
          const who = contactName(msg.data.peer) || msg.data.peer;
          toast(t('sms.newSmsToast', { who }));
          maybeNotify(t('sms.newSmsNotifySafe'), '');
        }
        refreshOverview().catch(() => {});
        api(`/api/threads${modemQuery()}`).then((r) => renderThreads(r.threads)).catch(() => {});
        if (state.selectedPeer === msg.data.peer) {
          selectThread(msg.data.peer, state.selectedPeerModem || msg.data.modem_id).catch(() => {});
        }
      }
    } catch {}
  };
  ws.onclose = (ev) => {
    if (gen !== state.eventsGen) return;
    if (ev.code === 4000) {
      showAuth();
      return;
    }
    state.eventsReconnectTimer = setTimeout(() => {
      if (gen === state.eventsGen && state.authenticated) {
        connectEvents(true);
      }
    }, 3000);
  };
  state.eventsWs = ws;
}

// --- Boot Init ---
applyDomI18n(document);
syncLangSelects();
applyTheme(localStorage.getItem('rp_theme') || 'light');
syncGainControls();

['auth-lang-select', 'topbar-lang-select', 'pref-lang-select'].forEach((id) => {
  const sel = $(id);
  if (sel) sel.addEventListener('change', (e) => applyLanguagePref(e.target.value));
});

$('dial-modem-select').addEventListener('change', (e) => {
  state.activeLineId = e.target.value;
  renderLineSelectors();
});
$('sms-modem-select').addEventListener('change', (e) => {
  state.activeLineId = e.target.value;
  renderLineSelectors();
});

$('pref-notify-lang').addEventListener('change', async (e) => {
  const next = e.target.value;
  try {
    const res = await api('/api/settings/lang', {
      method: 'POST',
      body: JSON.stringify({ notify_lang: next }),
    });
    state.notifyLang = res.notify_lang;
    state.notifyLangEffective = res.notify_lang_effective || state.notifyLangEffective;
    syncLangSelects();
    toast(t('settings.notifyLangSaved'));
  } catch (err) {
    toast(t('settings.notifyLangFail', { err: err.message }));
    syncLangSelects();
  }
});

window.addEventListener('languagechange', () => {
  if (getLangPref() === 'auto') refreshAllLocalized();
});

$('btn-theme').addEventListener('click', () => {
  const cur = document.documentElement.getAttribute('data-theme') || 'light';
  applyTheme(cur === 'dark' ? 'light' : 'dark');
});

$('btn-refresh').addEventListener('click', () => {
  refreshAll().then(() => toast(t('common.refreshed'))).catch((e) => toast(e.message));
});

document.querySelectorAll('#main-nav .nav-item').forEach((btn) => {
  btn.addEventListener('click', () => switchView(btn.dataset.view));
});
document.querySelectorAll('[data-goto]').forEach((btn) => {
  btn.addEventListener('click', () => switchView(btn.dataset.goto));
});
document.querySelectorAll('.sub-tab').forEach((btn) => {
  btn.addEventListener('click', () => switchSubtab(btn.dataset.subtab));
});

$('login-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  $('auth-error').textContent = '';
  try {
    await api('/api/login', {
      method: 'POST',
      skipAuthRedirect: true,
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

$('btn-copy-otp').addEventListener('click', () => {
  if (state.latestOtp && state.latestOtp.code) {
    copyText(state.latestOtp.code, t('common.otpCopied'));
  }
});

// Dialer & Call
$('dial-input').addEventListener('input', updateDialHint);
$('dial-input').addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && $('dial-input').value.trim()) {
    e.preventDefault();
    $('btn-call').click();
  }
});
$('main-keypad').querySelectorAll('button').forEach((btn) => {
  btn.addEventListener('click', () => {
    const k = btn.dataset.key;
    $('dial-input').value += k;
    updateDialHint();
    playDtmfBeep(k);
  });
});
$('btn-plus').addEventListener('click', () => { $('dial-input').value += '+'; updateDialHint(); });
$('btn-backspace').addEventListener('click', () => {
  $('dial-input').value = $('dial-input').value.slice(0, -1);
  updateDialHint();
});
$('btn-dial-sms').addEventListener('click', () => {
  const num = $('dial-input').value.trim();
  switchSubtab('sms');
  if (num) selectThread(num, resolveLineId()).catch(() => {});
  $('sms-text').focus();
});

$('btn-call').addEventListener('click', async () => {
  const number = $('dial-input').value.trim();
  if (!number) return toast(t('phone.enterNumberToast'));
  const lineId = resolveLineId($('dial-modem-select') ? $('dial-modem-select').value : state.activeLineId);
  try {
    getUiAudio();
    const res = await api('/api/call/dial', {
      method: 'POST',
      body: JSON.stringify({ number, modem_id: lineId }),
    });
    renderCallState(res.call, { allowAutoAudio: true });
  } catch (err) {
    toast(t('phone.dialFail', { err: err.message }), 4000);
  }
});

$('btn-answer').addEventListener('click', async () => {
  const target = state.incomingCall || state.call;
  const lineId = target.modem_id || resolveLineId();
  try {
    getUiAudio();
    const res = await api('/api/call/answer', {
      method: 'POST',
      body: JSON.stringify({ modem_id: lineId }),
    });
    hideIncomingBanner();
    state.call = { state: 'idle' };
    renderCallState(res.call, { allowAutoAudio: true });
    switchView('comms');
    switchSubtab('phone');
  } catch (err) {
    toast(t('phone.answerFail', { err: err.message }));
  }
});
$('btn-join-audio').addEventListener('click', () => {
  getUiAudio();
  startAudioBridge(state.call.modem_id);
});
$('btn-decline').addEventListener('click', () => {
  const target = state.incomingCall || state.call;
  api('/api/call/hangup', {
    method: 'POST',
    body: JSON.stringify({ modem_id: target.modem_id || undefined }),
  }).then(() => hideIncomingBanner()).catch((e) => toast(e.message));
});
$('btn-hangup').addEventListener('click', () => api('/api/call/hangup', {
  method: 'POST',
  body: JSON.stringify({ modem_id: state.call.modem_id || undefined }),
}).catch((e) => toast(e.message)));

$('btn-mute').addEventListener('click', () => {
  state.muted = !state.muted;
  if (state.workletNode) state.workletNode.port.postMessage({ type: 'mute', muted: state.muted });
  $('btn-mute').classList.toggle('active', state.muted);
  $('btn-mute').textContent = state.muted ? t('phone.muted') : t('phone.mute');
});
$('btn-toggle-dtmf').addEventListener('click', () => $('incall-dtmf').classList.toggle('hidden'));
$('incall-dtmf').querySelectorAll('button').forEach((btn) => {
  btn.addEventListener('click', async () => {
    const digit = btn.dataset.dtmf;
    playDtmfBeep(digit);
    await api('/api/call/dtmf', {
      method: 'POST',
      body: JSON.stringify({ digit, modem_id: state.call.modem_id || undefined }),
    }).catch((e) => toast(t('phone.dtmfFail', { err: e.message })));
  });
});
$('btn-refresh-calls').addEventListener('click', () => api(`/api/calls${modemQuery()}`).then((r) => renderCalls(r.calls)).catch(() => {}));

['call-mic-gain', 'pref-mic-gain'].forEach((id) => {
  $(id).addEventListener('input', (e) => {
    state.micGain = Number(e.target.value) / 100;
    localStorage.setItem('rp_mic_gain', String(state.micGain));
    syncGainControls();
  });
});
['call-spk-gain', 'pref-spk-gain'].forEach((id) => {
  $(id).addEventListener('input', (e) => {
    state.spkGain = Number(e.target.value) / 100;
    localStorage.setItem('rp_spk_gain', String(state.spkGain));
    syncGainControls();
  });
});

document.addEventListener('keydown', (e) => {
  if (!state.authenticated || e.repeat) return;
  const tag = (e.target && e.target.tagName) || '';
  if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || e.metaKey || e.ctrlKey || e.altKey) return;
  if (state.view !== 'comms' || state.subtab !== 'phone') return;

  if (state.call.state === 'active' || state.call.state === 'dialing' || state.call.state === 'alerting') {
    if (/^[0-9*#]$/.test(e.key)) {
      playDtmfBeep(e.key);
      api('/api/call/dtmf', {
        method: 'POST',
        body: JSON.stringify({ digit: e.key, modem_id: state.call.modem_id || undefined }),
      }).catch(() => {});
    } else if (e.key === 'Escape') {
      $('btn-hangup').click();
    }
    return;
  }
  if (/^[0-9*#+]$/.test(e.key)) {
    $('dial-input').value += e.key;
    updateDialHint();
    if (/^[0-9*#]$/.test(e.key)) playDtmfBeep(e.key);
  } else if (e.key === 'Backspace') {
    $('dial-input').value = $('dial-input').value.slice(0, -1);
    updateDialHint();
  } else if (e.key === 'Enter' && $('dial-input').value.trim()) {
    $('btn-call').click();
  }
});

// SMS Search (POST JSON body so query never enters HTTP access logs) & Compose
let searchTimer = null;
$('sms-search-input').addEventListener('input', () => {
  clearTimeout(searchTimer);
  const q = $('sms-search-input').value.trim();
  const reqGen = ++state.searchReqGen;
  searchTimer = setTimeout(async () => {
    if (!q) {
      const th = await api(`/api/threads${modemQuery()}`);
      if (reqGen === state.searchReqGen) renderThreads(th.threads);
      return;
    }
    const res = await api('/api/messages/search', {
      method: 'POST',
      body: JSON.stringify({
        q,
        modem_id: state.selectedModemId !== 'all' ? state.selectedModemId : undefined,
      }),
    });
    if (reqGen !== state.searchReqGen) return;
    const el = $('thread-list');
    if (!res.messages.length) {
      el.innerHTML = `<div class="empty">${escapeHtml(t('sms.noSearchMatch'))}</div>`;
      return;
    }
    el.innerHTML = res.messages.map((m) => `
      <div class="row-item" data-peer="${escapeHtml(m.peer)}" data-modem="${escapeHtml(m.modem_id || 'default')}">
        <div>
          <div class="row-title">${escapeHtml(m.contact_name || m.peer)}${hasMultiModem() ? `<span class="line-tag">${escapeHtml(modemLabel(m.modem_id))}</span>` : ''}</div>
          <div class="row-sub">${escapeHtml(m.text)}</div>
        </div>
        <div class="row-meta">${escapeHtml((m.ts || '').slice(0, 10))}</div>
      </div>`).join('');
    el.querySelectorAll('.row-item').forEach((row) => {
      row.addEventListener('click', () => selectThread(row.dataset.peer, row.dataset.modem));
    });
  }, 200);
});

$('btn-new-sms').addEventListener('click', () => {
  state.msgReqGen++;
  state.selectedPeer = '';
  state.selectedPeerModem = '';
  $('sms-peer-input').value = '';
  $('message-list').innerHTML = `<div class="empty">${escapeHtml(t('sms.emptyNew'))}</div>`;
  renderLineSelectors();
  $('sms-peer-input').focus();
});

$('btn-save-peer-contact').addEventListener('click', () => {
  const peer = $('sms-peer-input').value.trim();
  if (!peer) return toast(t('sms.selectPeerFirst'));
  const existing = state.contacts.find((c) => c.peer === peer);
  $('contact-peer').value = peer;
  $('contact-name').value = existing ? existing.name : '';
  $('contact-note').value = existing ? (existing.note || '') : '';
  switchView('settings');
  $('contact-name').focus();
});

$('btn-call-peer').addEventListener('click', () => {
  const peer = $('sms-peer-input').value.trim();
  if (!peer) return toast(t('phone.enterNumberToast'));
  $('dial-input').value = peer;
  updateDialHint();
  switchSubtab('phone');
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
      state.lastSmsCounterInfo = info;
      renderSmsCounter();
    } catch {}
  }, 150);
});

$('sms-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const to = $('sms-peer-input').value.trim();
  const text = $('sms-text').value;
  // Bind reply to the opened conversation's modem (never silently switch SIMs)
  const lineId = (state.selectedPeer === to && state.selectedPeerModem && modemById(state.selectedPeerModem))
    ? state.selectedPeerModem
    : resolveLineId($('sms-modem-select') ? $('sms-modem-select').value : state.activeLineId);
  if (!to) return toast(t('sms.needPeer'));
  if (!text) return toast(t('sms.needText'));
  $('btn-send-sms').disabled = true;
  try {
    const res = await api('/api/sms/send', {
      method: 'POST',
      body: JSON.stringify({ to, text, modem_id: lineId }),
    });
    if ($('sms-text').value === text) {
      $('sms-text').value = '';
      state.lastSmsCounterInfo = null;
      renderSmsCounter();
    }
    toast(t('sms.sentToast'));
    const peer = (res.message && res.message.peer) || to;
    if (!state.selectedPeer || (state.selectedPeer === peer && (!state.selectedPeerModem || state.selectedPeerModem === lineId))) {
      await selectThread(peer, lineId);
    }
    const th = await api(`/api/threads${modemQuery()}`);
    renderThreads(th.threads);
  } catch (err) {
    toast(t('sms.sendFail', { err: err.message }), 4000);
  } finally {
    $('btn-send-sms').disabled = false;
  }
});

// Diagnostics
$('btn-refresh-logs').addEventListener('click', () => loadLogs().then(() => toast(t('diag.logsRefreshed'))).catch((e) => toast(e.message)));
$('btn-reconnect-usb').addEventListener('click', async () => {
  const btn = $('btn-reconnect-usb');
  btn.disabled = true;
  try {
    await api('/api/modem/reconnect', {
      method: 'POST',
      body: JSON.stringify({ modem_id: state.selectedModemId !== 'all' ? state.selectedModemId : undefined }),
    });
    toast(t('diag.reconnectedToast'));
    await refreshOverview();
    await loadLogs();
  } catch (err) {
    toast(t('diag.reconnectFail', { err: err.message }), 4000);
  } finally {
    btn.disabled = false;
  }
});

// Contacts
$('contact-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  try {
    await api('/api/contacts', {
      method: 'POST',
      body: JSON.stringify({
        peer: $('contact-peer').value.trim(),
        name: $('contact-name').value.trim(),
        note: $('contact-note').value.trim(),
      }),
    });
    $('contact-peer').value = '';
    $('contact-name').value = '';
    $('contact-note').value = '';
    toast(t('settings.contactSaved'));
    await refreshAll();
  } catch (err) {
    toast(t('settings.contactSaveFail', { err: err.message }));
  }
});

// Desktop Notifications
$('btn-enable-notif').addEventListener('click', async () => {
  if (typeof Notification === 'undefined') return;
  try {
    await Notification.requestPermission();
    updateNotifStatus();
  } catch {}
});

// Debug Mode Controls
async function setDebugMode(enabled) {
  try {
    const res = await api('/api/debug/toggle', {
      method: 'POST',
      body: JSON.stringify({ enabled: !!enabled }),
    });
    applyDebugMode(res.debug_mode);
    toast(res.debug_mode ? t('settings.debugOnToast') : t('settings.debugOffToast'));
    if (state.view === 'diagnostics') await loadLogs().catch(() => {});
  } catch (err) {
    toast(t('settings.debugToggleFail', { err: err.message }));
  }
}

$('debug-badge').addEventListener('click', () => switchView('diagnostics'));
$('btn-goto-debug-setting').addEventListener('click', () => switchView('settings'));
$('btn-toggle-debug').addEventListener('click', () => setDebugMode(!state.debugMode));
$('btn-debug-disable').addEventListener('click', () => setDebugMode(false));

$('debug-at-chips').querySelectorAll('.chip').forEach((chip) => {
  chip.addEventListener('click', () => {
    $('debug-at-input').value = chip.dataset.at;
    $('debug-at-form').requestSubmit();
  });
});

$('debug-at-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const cmd = $('debug-at-input').value.trim();
  if (!cmd) return;
  const out = $('debug-at-output');
  const btn = $('btn-debug-at-send');
  btn.disabled = true;
  out.textContent = `> ${cmd}\n${t('diag.atRunning')}`;
  try {
    const res = await api('/api/debug/at', {
      method: 'POST',
      body: JSON.stringify({
        cmd,
        modem_id: state.selectedModemId !== 'all' ? state.selectedModemId : undefined,
      }),
    });
    const lines = (res.lines || []).length ? res.lines.join('\n') : t('diag.atNoOutput');
    out.textContent = `> ${res.cmd}\n${lines}`;
  } catch (err) {
    out.textContent = `> ${cmd}\n${t('diag.atErrorPrefix')} ${err.message}`;
  } finally {
    btn.disabled = false;
  }
});

function showDebugActionResult(title, data) {
  const out = $('debug-action-output');
  out.classList.remove('hidden');
  out.textContent = `=== ${title} ===\n${JSON.stringify(data, null, 2)}`;
}

$('btn-debug-usb').addEventListener('click', async () => {
  try {
    const res = await api('/api/debug/usb');
    showDebugActionResult(t('diag.usbResultTitle'), res.usb);
  } catch (err) {
    toast(t('diag.usbScanFail', { err: err.message }));
  }
});

document.querySelectorAll('[data-debug-action]').forEach((btn) => {
  btn.addEventListener('click', async () => {
    const action = btn.dataset.debugAction;
    btn.disabled = true;
    try {
      const res = await api('/api/debug/action', {
        method: 'POST',
        body: JSON.stringify({
          action,
          modem_id: state.selectedModemId !== 'all' ? state.selectedModemId : undefined,
        }),
      });
      showDebugActionResult(t('diag.actionResultTitle', { action }), res);
      toast(action === 'scan_modems' ? t('sim.scanDone', { count: res.count ?? 0 }) : t('diag.actionDone', { action }));
      await refreshOverview().catch(() => {});
      await loadLogs().catch(() => {});
    } catch (err) {
      showDebugActionResult(t('diag.actionFailedTitle', { action }), { error: err.message });
      toast(t('diag.actionFail', { err: err.message }), 4000);
    } finally {
      btn.disabled = false;
    }
  });
});

$('btn-debug-snapshot').addEventListener('click', async () => {
  try {
    const res = await api(`/api/debug/snapshot${modemQuery()}`);
    const text = JSON.stringify(res.snapshot, null, 2);
    showDebugActionResult(t('diag.snapshotTitle'), res.snapshot);
    const blob = new Blob([text], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `nas-remote-phone-snapshot-${Date.now()}.json`;
    a.click();
    URL.revokeObjectURL(url);
    toast(t('diag.snapshotExported'));
  } catch (err) {
    toast(t('diag.snapshotFail', { err: err.message }));
  }
});

$('log-level-chips').querySelectorAll('.chip').forEach((chip) => {
  chip.addEventListener('click', () => {
    state.logLevel = chip.dataset.level;
    $('log-level-chips').querySelectorAll('.chip').forEach((c) => c.classList.toggle('active', c === chip));
    loadLogs().catch((e) => toast(e.message));
  });
});

$('btn-clear-logs').addEventListener('click', async () => {
  try {
    await api('/api/debug/logs/clear', { method: 'POST' });
    toast(t('diag.logsCleared'));
    await loadLogs();
  } catch (err) {
    toast(t('diag.clearLogsFail', { err: err.message }));
  }
});

// Boot
(async function boot() {
  try {
    const auth = await api('/api/auth', { skipAuthRedirect: true });
    if (auth.has_ca_cert) $('ca-hint').classList.remove('hidden');
    if (auth.authenticated) {
      applyDebugMode(auth.debug_mode);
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

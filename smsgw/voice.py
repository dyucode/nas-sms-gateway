"""Voice call, SMS send/receive, delivery supervision, and USB PCM audio controller.

Supports both real hardware (pyusb iface 2 for AT, iface 1 for 8kHz 16-bit LE
PCM via ``AT+QPCMV=1,2``) and a full-featured simulator (``SIMULATE_MODEM=1``)
for testing the Web Phone UI without using real SIM credit.
"""

from __future__ import annotations

import logging
import math
import queue
import re
import struct
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from .chat import ChatClient, format_message
from .errors import DeliveryError
from .main import Channel, Config, NotReady, UNDECODABLE_TEXT, mask, parse_cmgl_entries, parse_cpms
from .pdu import Sms, decode
from .pdu_submit import encode_submit, normalize_phone
from .store import Store
from .telegram import TelegramClient
from .usbat import AtChannel, AtError, Transport, UsbError, UsbPcmStream, UsbTransport

log = logging.getLogger("smsgw.voice")

PCM_RATE = 8000
PCM_FRAME_SAMPLES = 160  # 20ms at 8kHz
PCM_FRAME_BYTES = PCM_FRAME_SAMPLES * 2  # 320 bytes (16-bit signed LE mono)
MAX_SMS_SEGMENTS = 10

_CLIP_RE = re.compile(r'^\+CLIP:\s*"([^"]*)"')
_CSQ_RE = re.compile(r"^\+CSQ:\s*(\d+)\s*,\s*(\d+)")
_COPS_RE = re.compile(r'^\+COPS:\s*\d+\s*,\s*\d+\s*,\s*"([^"]*)"(?:\s*,\s*(\d+))?')
_IMS_RE = re.compile(r'^\+QCFG:\s*"ims"\s*,\s*(\d+)\s*,\s*(\d+)')
_CLCC_RE = re.compile(r'^\+CLCC:\s*(\d+),(\d+),(\d+),(\d+),(\d+)(?:,"([^"]*)")?')
_DTMF_RE = re.compile(r"^[0-9\*#A-D]$")

_RAT_NAMES = {
    0: "2G", 1: "2G", 2: "3G", 3: "2G EDGE",
    4: "3G", 5: "3G", 6: "3G", 7: "4G LTE",
}


@dataclass
class CallState:
    state: str = "idle"  # idle | dialing | alerting | ringing | active | ending
    direction: str = ""  # in | out
    peer: str = ""
    call_id: Optional[int] = None
    started_at: Optional[float] = None
    answered_at: Optional[float] = None
    audio_active: bool = False

    def to_dict(self) -> Dict:
        return {
            "state": self.state,
            "direction": self.direction,
            "peer": self.peer,
            "call_id": self.call_id,
            "started_at": self.started_at,
            "answered_at": self.answered_at,
            "audio_active": self.audio_active,
        }


@dataclass
class ModemStatus:
    connected: bool = False
    simulated: bool = False
    operator: str = ""
    rat: str = ""
    volte: bool = False
    csq: Optional[int] = None
    rssi_dbm: Optional[int] = None
    storage: Dict[str, List[int]] = field(default_factory=dict)
    last_error: str = ""

    def to_dict(self) -> Dict:
        return {
            "connected": self.connected,
            "simulated": self.simulated,
            "operator": self.operator,
            "rat": self.rat,
            "volte": self.volte,
            "csq": self.csq,
            "rssi_dbm": self.rssi_dbm,
            "storage": {k: list(v) for k, v in self.storage.items()},
            "last_error": self.last_error,
        }


class DeliveryWorker:
    """Independent worker for Chat/Telegram outbox delivery, call alerts, and DB retention."""

    CHAT_BIT, PUSH_BIT = 1, 2

    def __init__(
        self,
        store: Store,
        retention_days: int = 30,
        chat: Optional[ChatClient] = None,
        telegram: Optional[TelegramClient] = None,
        failed_channel_mask: int = 0,
        cfg: Optional[Config] = None,
    ):
        self.store = store
        self.cfg = cfg or Config(retention_days=retention_days)
        self.retention_days = retention_days
        self._failed_channel_mask = failed_channel_mask
        self._channels: List[Channel] = []
        if chat is not None:
            self._channels.append(
                Channel(
                    "Chat",
                    self.CHAT_BIT,
                    lambda m: chat.post(format_message(m.sender, m.ts, m.text, m.incomplete)),
                    chat.post,
                )
            )
        if telegram is not None:
            self._channels.append(
                Channel(
                    "Telegram",
                    self.PUSH_BIT,
                    lambda m: telegram.post(
                        (
                            ("⚠️ 长短信缺少部分分段\n" if m.incomplete else "")
                            + (f"{m.ts.replace('T', ' ')}\n{m.text}" if m.ts else m.text)
                        ),
                        f"\U0001F4E9 {m.sender or '(unknown sender)'}",
                    ),
                    lambda text: telegram.post(text, "NAS Remote Phone"),
                )
            )
        self._alerts: queue.Queue[str] = queue.Queue(maxsize=64)
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.last_prune_at: float = 0.0
        self._last_heartbeat: float = 0.0
        self._modem_ok: bool = False
        self._last_modem_ok_at: float = 0.0
        self._problem_since: Optional[float] = None
        self._modem_alerted: bool = False
        self._problem_why: str = ""
        self._storage_usage: Dict[str, Tuple[int, int]] = {}
        self._sup_lock = threading.Lock()

    @property
    def full_mask(self) -> int:
        return sum(ch.bit for ch in self._channels) | self._failed_channel_mask

    def start(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="delivery-worker", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3.0)

    def trigger(self) -> None:
        self._wake.set()

    def enqueue_alert(self, text: str) -> None:
        if not self._channels:
            return
        try:
            self._alerts.put_nowait(text)
            self._wake.set()
        except queue.Full:
            log.warning("alert queue full; dropping alert")

    def note_modem_ok(self, now: Optional[float] = None) -> None:
        t = time.time() if now is None else now
        with self._sup_lock:
            was_alerted = self._modem_alerted
            self._modem_ok = True
            self._last_modem_ok_at = t
            self._problem_since = None
            self._modem_alerted = False
            self._problem_why = ""
        if was_alerted:
            self.enqueue_alert("✅ 远程电话网关已恢复正常")

    def note_modem_problem(self, why: str, now: Optional[float] = None) -> None:
        t = time.time() if now is None else now
        with self._sup_lock:
            self._modem_ok = False
            if self._problem_since is None:
                self._problem_since = t
            self._problem_why = why
        self._wake.set()

    def update_storage_usage(self, storage: str, used: int, total: int) -> None:
        with self._sup_lock:
            self._storage_usage[storage] = (used, total)

    def _send_notice(self, text: str, now: float) -> int:
        delivered = 0
        for ch in self._channels:
            if not ch.available(now):
                continue
            try:
                ch.send_notice(text)
            except DeliveryError as e:
                ch.failed(now, e)
                log.warning("%s notice not delivered: %s", ch.name.lower(), e)
            else:
                ch.succeeded()
                delivered += 1
        return delivered

    def send_startup_notice(self, version: str, now: Optional[float] = None) -> bool:
        if not self.cfg.startup_notice or not self._channels:
            return False
        t = time.time() if now is None else now
        last = self.store.get_meta("startup_notice_at")
        if last is None or t - float(last) >= self.cfg.startup_notice_gap:
            if self._send_notice(f"\U0001F7E2 NAS Remote Phone 已启动 (v{version})，支持语音通话与双向短信", t) > 0:
                self.store.set_meta("startup_notice_at", str(t))
                return True
        return False

    def _alert_condition(
        self,
        key: str,
        active: bool,
        now: float,
        alert_text: Callable[[], str],
        clear_text: str,
    ) -> None:
        last = self.store.get_meta(key)
        seen = self.store.get_meta(f"{key}_seen")
        if active:
            if seen is None:
                self.store.set_meta(f"{key}_seen", str(now))
            if (last is None or now - float(last) >= self.cfg.alert_repeat) and self._send_notice(alert_text(), now) > 0:
                self.store.set_meta(key, str(now))
        elif (last is not None or seen is not None) and self._send_notice(clear_text, now) > 0:
            self.store.del_meta(key)
            self.store.del_meta(f"{key}_seen")

    def _delivery_overdue(self, now: float) -> bool:
        oldest = self.store.oldest_pending()
        return oldest is not None and now - oldest >= self.cfg.delivery_alert_after

    def _supervise(self, now: float) -> None:
        if not self._channels and not self.cfg.heartbeat_url:
            return
        with self._sup_lock:
            modem_ok = self._modem_ok
            last_modem_ok_at = self._last_modem_ok_at
            problem_since = self._problem_since
            modem_alerted = self._modem_alerted
            problem_why = self._problem_why
            storage_snap = dict(self._storage_usage)

        # 1. Modem/SIM unavailable alert (same as original smsgw ALERT_AFTER)
        if not modem_ok and problem_since is not None and not modem_alerted:
            if now - problem_since >= self.cfg.alert_after:
                minutes = int(self.cfg.alert_after // 60)
                if self._send_notice(f"⚠️ 远程电话网关异常已持续 {minutes} 分钟以上:{problem_why}", now) > 0:
                    with self._sup_lock:
                        self._modem_alerted = True

        # 2. Delivery overdue alert (DELIVERY_ALERT_AFTER)
        if self._channels:
            def _deliv_text() -> str:
                minutes = int(self.cfg.delivery_alert_after // 60)
                states = ";".join(f"{ch.name}:{ch.last_error or '正常'}" for ch in self._channels)
                return f"⚠️ 短信转发异常:{self.store.pending_count()} 条短信超过 {minutes} 分钟未送达({states})"

            self._alert_condition("delivery_alert_at", self._delivery_overdue(now), now, _deliv_text, "✅ 积压的短信已送达")

            # 3. Storage nearly full alert (STORAGE_ALERT_PCT) — require every alerted storage to report healthy
            if storage_snap:
                full = {
                    s: u for s, u in storage_snap.items()
                    if u[1] > 0 and u[0] * 100 >= u[1] * self.cfg.storage_alert_pct
                }
                if full:
                    prev_raw = self.store.get_meta("storage_alert_storages") or ""
                    tracked = {x for x in prev_raw.split(",") if x} | set(full.keys())
                    self.store.set_meta("storage_alert_storages", ",".join(sorted(tracked)))

                    def _stor_text() -> str:
                        states = ",".join(f"{s} 已用 {u[0]}/{u[1]}" for s, u in full.items())
                        return f"⚠️ 短信存储快满了({states})。存满后可能收不到新短信,请清理 SIM 卡上的旧短信。"

                    self._alert_condition("storage_alert_at", True, now, _stor_text, "✅ 短信存储空间已恢复")
                else:
                    prev_raw = self.store.get_meta("storage_alert_storages") or ""
                    tracked = {x for x in prev_raw.split(",") if x}
                    all_verified_healthy = bool(storage_snap) and tracked.issubset(storage_snap.keys())
                    if all_verified_healthy:
                        self._alert_condition("storage_alert_at", False, now, lambda: "", "✅ 短信存储空间已恢复")
                        if self.store.get_meta("storage_alert_at") is None and self.store.get_meta("storage_alert_at_seen") is None:
                            self.store.del_meta("storage_alert_storages")

        # 4. External dead-man's-switch heartbeat (HEARTBEAT_URL) — requires fresh modem OK
        fresh_window = max(120.0, self.cfg.poll_interval * 6)
        modem_fresh = modem_ok and last_modem_ok_at > 0 and (now - last_modem_ok_at) < fresh_window
        if (
            self.cfg.heartbeat_url
            and modem_fresh
            and not self._delivery_overdue(now)
            and now - self._last_heartbeat >= self.cfg.heartbeat_interval
        ):
            self._last_heartbeat = now
            try:
                with urllib.request.urlopen(self.cfg.heartbeat_url, timeout=10) as resp:
                    resp.read(64)
            except Exception as e:  # noqa: BLE001
                log.warning("heartbeat failed: %s", type(e).__name__)

    def tick_once(self, now: Optional[float] = None) -> int:
        t = time.time() if now is None else now
        # 1. Deliver queued async alerts (e.g. incoming call notifications)
        while True:
            try:
                text = self._alerts.get_nowait()
            except queue.Empty:
                break
            for ch in self._channels:
                if not ch.available(t):
                    continue
                try:
                    ch.send_notice(text)
                except DeliveryError as e:
                    ch.failed(t, e)
                    log.warning("%s alert failed: %s", ch.name.lower(), e)
                else:
                    ch.succeeded()

        # 2. Flush SMS outbox (only finalize in local-only mode when NO channel failed init)
        sent = 0
        mask_val = self.full_mask
        if mask_val == 0 and self._failed_channel_mask == 0:
            # Explicit local-only mode: no external Chat/Telegram channels configured.
            self.store.finalize(0, now=t)
        elif self._channels:
            self.store.finalize(mask_val, now=t)
            active_mask = sum(ch.bit for ch in self._channels)
            refused = set()
            for m in self.store.due(now=t, channels=active_mask):
                done = m.done
                for ch in self._channels:
                    if self._stop.is_set() or (done & ch.bit) or ch.bit in refused or not ch.available(t):
                        continue
                    try:
                        ch.send_message(m)
                    except DeliveryError as e:
                        ch.failed(t, e)
                        log.warning("%s delivery failed: %s", ch.name.lower(), e)
                        if not e.transient:
                            refused.add(ch.bit)
                            self.store.mark_failed(m.id, now=t)
                    else:
                        ch.succeeded()
                        done |= ch.bit
                        self.store.mark_channel(m.id, ch.bit, mask_val, now=t)
                if (done & mask_val) == mask_val:
                    sent += 1

        # 3. Supervision alerts (modem outage, delivery overdue, storage full, heartbeat)
        self._supervise(t)

        # 4. Periodic retention pruning (independent of modem availability)
        if t - self.last_prune_at >= 3600.0:
            try:
                self.store.prune(self.retention_days, now=t)
                self.last_prune_at = t
            except Exception as e:  # noqa: BLE001
                log.warning("retention prune failed: %s", e)
        return sent

    def _run(self) -> None:
        self.store.reset_retries()
        try:
            from . import __version__
            self.send_startup_notice(__version__)
        except Exception as e:  # noqa: BLE001
            log.warning("startup notice failed: %s", e)
        while not self._stop.is_set():
            try:
                self.tick_once()
            except Exception as e:  # noqa: BLE001
                log.exception("delivery worker error: %s", e)
            self._wake.wait(timeout=5.0)
            self._wake.clear()


class _PcmSession:
    """Self-contained PCM audio session bound to one call lifecycle."""

    def __init__(
        self,
        stream: UsbPcmStream,
        on_rx: Callable[[bytes], None],
        on_failure: Callable[["_PcmSession", Exception], None],
    ):
        self.stream = stream
        self._on_rx = on_rx
        self._on_failure = on_failure
        self._stop = threading.Event()
        self._failed = threading.Event()
        self._tx_queue: queue.Queue[bytes] = queue.Queue(maxsize=25)
        self._rx_thread = threading.Thread(target=self._rx_loop, name="pcm-rx", daemon=True)
        self._tx_thread = threading.Thread(target=self._tx_loop, name="pcm-tx", daemon=True)
        self.last_rx_at: float = 0.0
        self.last_tx_at: float = 0.0
        self.dropped_tx: int = 0
        self._closed = False
        self._close_lock = threading.Lock()

    def start(self) -> None:
        self._rx_thread.start()
        self._tx_thread.start()

    def push_tx(self, pcm_bytes: bytes) -> None:
        if self._stop.is_set() or not pcm_bytes:
            return
        try:
            self._tx_queue.put_nowait(pcm_bytes)
        except queue.Full:
            self.dropped_tx += 1
            try:
                self._tx_queue.get_nowait()
                self._tx_queue.put_nowait(pcm_bytes)
            except queue.Empty:
                pass

    def _signal_failure(self, err: Exception) -> None:
        self._stop.set()
        if not self._failed.is_set():
            self._failed.set()
            try:
                self._on_failure(self, err)
            except Exception:  # noqa: BLE001
                pass

    def _rx_loop(self) -> None:
        while not self._stop.is_set():
            try:
                data = self.stream.read_pcm(timeout_ms=40)
                if data:
                    self.last_rx_at = time.time()
                    self._on_rx(data)
            except UsbError as e:
                log.warning("PCM RX failed: %s", e)
                self._signal_failure(e)
                return
            except Exception as e:  # noqa: BLE001
                log.debug("PCM RX callback error: %s", e)

    def _tx_loop(self) -> None:
        while not self._stop.is_set():
            try:
                chunk = self._tx_queue.get(timeout=0.04)
            except queue.Empty:
                continue
            if self._stop.is_set():
                return
            try:
                self.stream.write_pcm(chunk)
                self.last_tx_at = time.time()
            except UsbError as e:
                log.warning("PCM TX failed: %s", e)
                self._signal_failure(e)
                return

    def stop(self) -> None:
        self._stop.set()
        cur = threading.current_thread()
        if self._rx_thread.is_alive() and cur is not self._rx_thread:
            self._rx_thread.join(timeout=1.5)
        if self._tx_thread.is_alive() and cur is not self._tx_thread:
            self._tx_thread.join(timeout=1.5)
        with self._close_lock:
            if not self._closed:
                self._closed = True
                try:
                    self.stream.close()
                except Exception:  # noqa: BLE001
                    pass


class PhoneController:
    """Thread-safe controller combining SMS gateway, voice calling, and PCM audio."""

    def __init__(
        self,
        cfg: Config,
        store: Store,
        on_event: Optional[Callable[[str, Dict], None]] = None,
        on_audio_rx: Optional[Callable[[bytes], None]] = None,
        delivery: Optional[DeliveryWorker] = None,
        transport_factory: Optional[Callable[[], Transport]] = None,
        pcm_factory: Optional[Callable[[], UsbPcmStream]] = None,
        pcm_iface: int = 1,
    ):
        self.cfg = cfg
        self.store = store
        self._on_event = on_event or (lambda _t, _d: None)
        self._on_audio_rx = on_audio_rx or (lambda _b: None)
        self.delivery = delivery or DeliveryWorker(store, retention_days=cfg.retention_days)
        self._factory = transport_factory or (lambda: UsbTransport(cfg.vid, cfg.pid, cfg.iface))
        self._pcm_factory = pcm_factory or (lambda: UsbPcmStream(cfg.vid, cfg.pid, pcm_iface))
        self._pcm_iface = pcm_iface

        self._modem_lock = threading.RLock()
        self._state_lock = threading.Lock()
        self._transport: Optional[Transport] = None
        self._at: Optional[AtChannel] = None
        self._pcm_session: Optional[_PcmSession] = None

        self.call = CallState()
        self.status = ModemStatus(simulated=False)
        self._snapshot: Dict = {"modem": self.status.to_dict(), "call": self.call.to_dict()}

        self._stop = threading.Event()
        self._loop_thread: Optional[threading.Thread] = None
        self._last_sms_poll = 0.0
        self._last_net_poll = 0.0
        self._last_clcc_poll = 0.0
        self._last_pcm_retry = 0.0
        self._last_at_ok = 0.0
        self._last_sms_ok = 0.0
        self._reconnects = 0
        self._incoming_notified_id: Optional[int] = None
        self._qpcmv_enabled = False

    def _publish_snapshot(self) -> Dict:
        snap = {"modem": self.status.to_dict(), "call": self.call.to_dict()}
        with self._state_lock:
            self._snapshot = snap
        return snap

    def get_state(self) -> Dict:
        """Non-blocking state snapshot safe to call from the aiohttp event loop."""
        with self._state_lock:
            return {
                "modem": dict(self._snapshot["modem"]),
                "call": dict(self._snapshot["call"]),
            }

    def get_health(self) -> Dict:
        st = self.get_state()
        sess = self._pcm_session
        now = time.time()
        loop_alive = self._loop_thread is None or self._loop_thread.is_alive()
        at_fresh = (self._last_at_ok > 0 and (now - self._last_at_ok) < 120.0)
        healthy = bool(st["modem"]["connected"] and loop_alive and at_fresh)
        return {
            "ok": healthy,
            "modem_connected": st["modem"]["connected"],
            "simulated": st["modem"]["simulated"],
            "loop_alive": loop_alive,
            "call_state": st["call"]["state"],
            "audio_active": st["call"]["audio_active"],
            "pending_outbox": self.store.pending_count(),
            "last_at_ok": self._last_at_ok,
            "last_sms_ok": self._last_sms_ok,
            "last_prune_at": self.delivery.last_prune_at,
            "reconnects": self._reconnects,
            "pcm_dropped_tx": sess.dropped_tx if sess else 0,
            "last_error": st["modem"]["last_error"],
        }

    # -- lifecycle --------------------------------------------------------
    def start(self) -> None:
        self.delivery.start()
        if self._loop_thread is None or not self._loop_thread.is_alive():
            self._stop.clear()
            self._loop_thread = threading.Thread(target=self._run_loop, name="phone-modem", daemon=True)
            self._loop_thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._stop_pcm(disable_qpcmv=False)
        if self._loop_thread and self._loop_thread.is_alive():
            self._loop_thread.join(timeout=3.0)
        self.delivery.stop()
        if self._modem_lock.acquire(timeout=2.0):
            try:
                self._close_at()
            finally:
                self._modem_lock.release()

    def _open_at(self) -> AtChannel:
        if self._at is not None:
            return self._at
        tr = self._factory()
        at = AtChannel(
            tr,
            allow_delete=self.cfg.delete_delivered,
            allow_voice=True,
            allow_send_sms=True,
        )
        try:
            at.command("ATE0")
            at.command("AT+CMGF=0")
            for init_cmd in ("AT+CLIP=1", "AT+CRC=0", "AT+COLP=1"):
                try:
                    at.command(init_cmd)
                except AtError as e:
                    log.debug("optional voice init %s failed: %s", init_cmd, e)
        except Exception:
            tr.close()
            raise
        self._transport = tr
        self._at = at
        self._last_at_ok = time.time()
        self.status.connected = True
        self.status.last_error = ""
        log.info("phone AT channel ready (voice + SMS)")
        # Reconcile any surviving call immediately on fresh session attach
        self._reconcile_clcc(at)
        self._emit("status", self._publish_snapshot())
        return self._at

    def _close_at(self) -> None:
        if self._transport is not None:
            try:
                self._transport.close()
            except Exception:  # noqa: BLE001
                pass
        self._transport = None
        self._at = None
        self._qpcmv_enabled = False
        if self.status.connected:
            self.status.connected = False
            self.status.operator = ""
            self.status.rat = ""
            self.status.volte = False
            self.status.csq = None
            self.status.rssi_dbm = None
            self._emit("status", self._publish_snapshot())

    def _emit(self, event_type: str, payload: Dict) -> None:
        try:
            self._on_event(event_type, payload)
        except Exception as e:  # noqa: BLE001
            log.debug("event callback failed: %s", e)

    # -- PCM audio session management -------------------------------------
    def _on_pcm_failed(self, session: _PcmSession, err: Exception) -> None:
        should_emit = False
        if self._pcm_session is session:
            self._pcm_session = None
            self.call.audio_active = False
            self._publish_snapshot()
            should_emit = True
        threading.Thread(target=session.stop, name="pcm-cleanup", daemon=True).start()
        if should_emit:
            log.warning("PCM session terminated unexpectedly: %s", err)
            self._emit("call.state", self.call.to_dict())

    def _start_pcm(self) -> bool:
        with self._modem_lock:
            if self._pcm_session is not None:
                return True
            try:
                at = self._open_at()
                at.command("AT+QPCMV=1,2")
                self._qpcmv_enabled = True
            except (AtError, UsbError) as e:
                log.warning("failed to enable AT+QPCMV=1,2: %s", e)
                return False
            stream = self._pcm_factory()
            try:
                stream.open()
            except UsbError as e:
                log.warning("failed to open USB PCM iface %d: %s", self._pcm_iface, e)
                try:
                    at.command("AT+QPCMV=0")
                    self._qpcmv_enabled = False
                except Exception:  # noqa: BLE001
                    pass
                return False
            sess = _PcmSession(stream, self._on_audio_rx, self._on_pcm_failed)
            self._pcm_session = sess
            self.call.audio_active = True
            self._publish_snapshot()
            sess.start()
            log.info("USB PCM voice stream started on iface %d", self._pcm_iface)
            return True

    def _stop_pcm(self, disable_qpcmv: bool = True) -> None:
        sess = self._pcm_session
        self._pcm_session = None
        if sess is not None:
            sess.stop()
        if disable_qpcmv and self._qpcmv_enabled:
            with self._modem_lock:
                if self._at is not None:
                    try:
                        self._at.command("AT+QPCMV=0", timeout=4.0)
                    except Exception:  # noqa: BLE001
                        pass
                self._qpcmv_enabled = False
        if self.call.audio_active:
            self.call.audio_active = False
            self._publish_snapshot()

    def push_audio_tx(self, pcm_bytes: bytes) -> None:
        """Queue 8kHz 16-bit LE mono PCM audio from browser mic to modem."""
        sess = self._pcm_session
        if sess is not None and pcm_bytes:
            sess.push_tx(pcm_bytes)

    # -- public voice & SMS commands --------------------------------------
    def dial(self, number: str) -> Dict:
        cleaned = normalize_phone(number)
        with self._modem_lock:
            at = self._open_at()
            if self.call.state != "idle":
                raise AtError(f"cannot dial while call state is {self.call.state}")
            at.command(f"ATD{cleaned};", timeout=15.0)
            self._last_at_ok = time.time()
            now = time.time()
            call_id = self.store.start_call("out", cleaned, "dialing", now=now)
            self.call = CallState(
                state="dialing",
                direction="out",
                peer=cleaned,
                call_id=call_id,
                started_at=now,
            )
            self._publish_snapshot()
            self._start_pcm()
            state = self.call.to_dict()
        self._emit("call.state", state)
        self._emit("call.history", {"calls": self.store.list_calls(50)})
        return state

    def answer(self) -> Dict:
        with self._modem_lock:
            if self.call.state != "ringing":
                raise AtError("no incoming call to answer")
            at = self._open_at()
            at.command("ATA", timeout=10.0)
            self._last_at_ok = time.time()
            now = time.time()
            self.call.state = "active"
            self.call.answered_at = now
            if self.call.call_id is not None:
                self.store.mark_call_answered(self.call.call_id, now=now)
            self._publish_snapshot()
            self._start_pcm()
            state = self.call.to_dict()
        self._emit("call.state", state)
        return state

    def hangup(self) -> Dict:
        self._stop_pcm(disable_qpcmv=True)
        with self._modem_lock:
            if self.call.state == "idle":
                return self.call.to_dict()
            self.call.state = "ending"
            self._publish_snapshot()

            at = self._open_at()
            last_err: Optional[Exception] = None
            for cmd in ("AT+CHUP", "ATH"):
                try:
                    at.command(cmd, timeout=8.0)
                    self._last_at_ok = time.time()
                    break
                except AtError as e:
                    last_err = e

            # Always confirm termination via AT+CLCC (even after CHUP/ATH OK)
            confirmed_ended = False
            for _ in range(2):
                try:
                    voice_calls = self._query_clcc_voice(at)
                    self._last_at_ok = time.time()
                    if len(voice_calls) == 0:
                        confirmed_ended = True
                        break
                except AtError as e:
                    last_err = e
                time.sleep(0.1)

            if not confirmed_ended:
                self._emit("call.state", self.call.to_dict())
                raise AtError(f"hangup not confirmed by modem: {last_err or 'call still active in CLCC'}")

            self._finalize_call("ended")
            state = self.call.to_dict()
        self._emit("call.state", state)
        self._emit("call.history", {"calls": self.store.list_calls(50)})
        return state

    def send_dtmf(self, digit: str) -> None:
        d = digit.strip().upper()
        if not _DTMF_RE.match(d):
            raise ValueError(f"invalid DTMF digit: {digit!r}")
        with self._modem_lock:
            if self.call.state not in ("active", "dialing", "alerting"):
                raise AtError("no active call for DTMF")
            at = self._open_at()
            at.command(f'AT+VTS="{d}"', timeout=5.0)
            self._last_at_ok = time.time()

    def send_sms(self, destination: str, text: str) -> Dict:
        cleaned = normalize_phone(destination)
        if not text:
            raise ValueError("SMS text cannot be empty")
        pdus = encode_submit(cleaned, text)
        if len(pdus) > MAX_SMS_SEGMENTS:
            raise ValueError(f"SMS too long ({len(pdus)} segments, max {MAX_SMS_SEGMENTS})")
        with self._modem_lock:
            at = self._open_at()
            if self.call.state != "idle":
                raise AtError("cannot send SMS while a voice call is in progress")
            for idx, (tpdu_len, pdu_hex) in enumerate(pdus):
                if self.call.state != "idle":
                    raise AtError(f"SMS interrupted by incoming call after {idx}/{len(pdus)} segments")
                at.send_sms_pdu(tpdu_len, pdu_hex, timeout=30.0)
                self._last_at_ok = time.time()
                extra = at.poll_urc(timeout_ms=0)
                if extra:
                    self._handle_urcs(extra)
        msg = self.store.add_outgoing_sms(cleaned, text, status="sent")
        self._emit("sms.new", msg)
        return msg

    # -- background modem loop & reconciliation ---------------------------
    def _finalize_call(self, end_status: str) -> None:
        if self.call.call_id is not None:
            final_status = end_status
            if self.call.direction == "in" and self.call.answered_at is None and end_status == "ended":
                final_status = "missed"
            self.store.end_call(self.call.call_id, status=final_status)
        self.call = CallState()
        self._incoming_notified_id = None
        self._publish_snapshot()

    def _notify_incoming_once(self, peer: str) -> None:
        if self.call.call_id != self._incoming_notified_id:
            self._incoming_notified_id = self.call.call_id
            self.delivery.enqueue_alert(f"📞 来电: {peer}")

    def _handle_urcs(self, lines: List[str]) -> None:
        now = time.time()
        changed = False
        for line in lines:
            if line == "RING":
                if self.call.state == "idle":
                    call_id = self.store.start_call("in", "(unknown)", "ringing", now=now)
                    self.call = CallState(
                        state="ringing",
                        direction="in",
                        peer="(unknown)",
                        call_id=call_id,
                        started_at=now,
                    )
                    changed = True
                # If CLIP never arrives within 1.5s, still alert with (unknown)
                if self.call.started_at and now - self.call.started_at >= 1.5:
                    self._notify_incoming_once(self.call.peer)
            elif line.startswith("+CLIP:"):
                m = _CLIP_RE.match(line)
                if m and m.group(1):
                    peer = m.group(1)
                    if self.call.state == "idle":
                        call_id = self.store.start_call("in", peer, "ringing", now=now)
                        self.call = CallState(
                            state="ringing",
                            direction="in",
                            peer=peer,
                            call_id=call_id,
                            started_at=now,
                        )
                        changed = True
                    elif self.call.state == "ringing" and self.call.peer != peer:
                        self.call.peer = peer
                        if self.call.call_id is not None:
                            self.store.update_call_peer(self.call.call_id, peer)
                        changed = True
                    self._notify_incoming_once(peer)
            elif line.startswith(("NO CARRIER", "BUSY", "NO ANSWER", "NO DIALTONE")):
                if self.call.state != "idle":
                    self._stop_pcm(disable_qpcmv=True)
                    self._finalize_call("missed" if self.call.state == "ringing" else "ended")
                    changed = True
            elif line.startswith("+CMTI:"):
                self._last_sms_poll = 0.0
        if changed:
            self._publish_snapshot()
            self._emit("call.state", self.call.to_dict())
            self._emit("call.history", {"calls": self.store.list_calls(50)})

    @staticmethod
    def _query_clcc_voice(at: AtChannel) -> List[tuple[int, int, str]]:
        lines = at.command("AT+CLCC", timeout=4.0)
        voice_calls = []
        for line in lines:
            m = _CLCC_RE.match(line)
            if m and int(m.group(4)) == 0:  # mode 0 = voice
                voice_calls.append((int(m.group(2)), int(m.group(3)), m.group(6) or ""))
        return voice_calls

    def _reconcile_clcc(self, at: AtChannel) -> None:
        try:
            voice_calls = self._query_clcc_voice(at)
            self._last_at_ok = time.time()
        except AtError as e:
            log.debug("AT+CLCC reconciliation failed: %s", e)
            return

        now = time.time()
        if not voice_calls:
            if self.call.state != "idle":
                # Give newly dialed/ringing calls a brief 2.5s grace period unless ending
                if self.call.state == "ending" or not self.call.started_at or now - self.call.started_at > 2.5:
                    self._stop_pcm(disable_qpcmv=True)
                    self._finalize_call("ended")
                    self._emit("call.state", self.call.to_dict())
                    self._emit("call.history", {"calls": self.store.list_calls(50)})
            return

        direction_code, stat, num = voice_calls[0]
        direction = "in" if direction_code == 1 else "out"
        # stat: 0=active, 1=held, 2=dialing, 3=alerting, 4=incoming, 5=waiting
        stat_map = {0: "active", 1: "active", 2: "dialing", 3: "alerting", 4: "ringing", 5: "ringing"}
        new_state = stat_map.get(stat, "active")

        if self.call.state == "idle":
            # Reconstruct a surviving call discovered on the modem (e.g. after reconnect/restart)
            call_id = self.store.start_call(direction, num or "(unknown)", new_state, now=now)
            self.call = CallState(
                state=new_state,
                direction=direction,
                peer=num or "(unknown)",
                call_id=call_id,
                started_at=now,
                answered_at=now if new_state == "active" else None,
            )
            if new_state == "active":
                self.store.mark_call_answered(call_id, now=now)
                self._start_pcm()
            elif new_state == "ringing":
                self._notify_incoming_once(self.call.peer)
            self._publish_snapshot()
            self._emit("call.state", self.call.to_dict())
            self._emit("call.history", {"calls": self.store.list_calls(50)})
            return

        old_state = self.call.state
        old_audio = self.call.audio_active
        if new_state == "active" and self.call.state != "active":
            self.call.state = "active"
            self.call.answered_at = self.call.answered_at or now
            if self.call.call_id is not None:
                self.store.mark_call_answered(self.call.call_id, now=now)
            self._start_pcm()
        elif new_state == "alerting" and self.call.state == "dialing":
            self.call.state = "alerting"
        elif self.call.state == "active" and not self.call.audio_active and now - self._last_pcm_retry >= 3.0:
            # Retry PCM if it failed mid-call while the call is still active
            self._last_pcm_retry = now
            self._start_pcm()

        if num and self.call.peer in ("", "(unknown)"):
            self.call.peer = num
            if self.call.call_id is not None:
                self.store.update_call_peer(self.call.call_id, num)

        if self.call.state != old_state or self.call.audio_active != old_audio:
            self._publish_snapshot()
            self._emit("call.state", self.call.to_dict())

    def _poll_network(self, at: AtChannel) -> None:
        try:
            for line in at.command("AT+CSQ", timeout=4.0):
                m = _CSQ_RE.match(line)
                if m:
                    csq = int(m.group(1))
                    self.status.csq = csq
                    self.status.rssi_dbm = (-113 + 2 * csq) if 0 <= csq <= 31 else None
            self._last_at_ok = time.time()
        except AtError:
            self.status.csq = None
            self.status.rssi_dbm = None
        try:
            for line in at.command("AT+COPS?", timeout=4.0):
                m = _COPS_RE.match(line)
                if m:
                    self.status.operator = m.group(1)
                    if m.group(2) is not None:
                        self.status.rat = _RAT_NAMES.get(int(m.group(2)), f"RAT-{m.group(2)}")
        except AtError:
            pass
        try:
            for line in at.command('AT+QCFG="ims"', timeout=4.0):
                m = _IMS_RE.match(line)
                if m:
                    self.status.volte = m.group(2) == "1"
        except AtError:
            self.status.volte = False
        self._emit("status", self._publish_snapshot())

    def _poll_sms(self, at: AtChannel) -> None:
        pin = at.command("AT+CPIN?")
        if not any(l.replace(" ", "").upper() == "+CPIN:READY" for l in pin):
            raise NotReady("SIM not ready")
        before_id = self.store.max_message_id()
        first_run = self.store.get_meta("initialized") is None
        notify = not (first_run and self.cfg.first_run_backlog == "skip")
        read_any = False
        for storage in self.cfg.storages:
            try:
                at.command(f'AT+CPMS="{storage}"')
                lines = at.command("AT+CMGL=4", timeout=20.0)
            except AtError as e:
                log.debug("storage %s skipped: %s", storage, e)
                continue
            read_any = True
            entries = parse_cmgl_entries(lines)
            for _idx, pdu in entries:
                if self.store.seen(pdu):
                    continue
                try:
                    sms = decode(pdu)
                except Exception:  # noqa: BLE001
                    sms = Sms(sender="", timestamp="", text=UNDECODABLE_TEXT, concat=None)
                if sms.kind != "deliver":
                    self.store.add(pdu, sms, notify=False)
                    continue
                keep = sms.text == UNDECODABLE_TEXT and sms.timestamp == ""
                if self.store.add(pdu, sms, notify=notify, keep=keep):
                    log.info("new SMS from %s (%d chars)", mask(sms.sender), len(sms.text))
            if self.cfg.delete_delivered:
                for idx, pdu in entries:
                    if idx is not None and self.store.can_delete(pdu):
                        try:
                            at.command(f"AT+CMGD={idx}")
                        except AtError:
                            break
            try:
                usage = parse_cpms(at.command("AT+CPMS?"))
                if usage:
                    self.status.storage[storage] = list(usage)
                    self.delivery.update_storage_usage(storage, usage[0], usage[1])
            except AtError:
                pass
        if not read_any:
            raise AtError("no SMS storage could be read")
        if first_run:
            self.store.set_meta("initialized", "1")
        self.store.flush_incomplete(self.cfg.incomplete_timeout)
        self._last_sms_ok = time.time()
        self._last_at_ok = self._last_sms_ok
        fresh_msgs = self.store.list_messages_since(before_id)
        if fresh_msgs:
            self.delivery.trigger()
            for msg in fresh_msgs:
                self._emit("sms.new", msg)

    def step_once(self, now_mono: Optional[float] = None) -> None:
        """Execute one poll/reconcile iteration (also directly testable)."""
        now = time.monotonic() if now_mono is None else now_mono
        with self._modem_lock:
            at = self._open_at()
            urcs = at.poll_urc(timeout_ms=60)
            if urcs:
                self._handle_urcs(urcs)
            clcc_interval = 1.0 if self.call.state != "idle" else 15.0
            if now - self._last_clcc_poll >= clcc_interval:
                self._reconcile_clcc(at)
                self._last_clcc_poll = now
            if self.call.state == "idle" and now - self._last_sms_poll >= self.cfg.poll_interval:
                self._poll_sms(at)
                self._last_sms_poll = now
            if self.call.state == "idle" and now - self._last_net_poll >= 30.0:
                self._poll_network(at)
                self._last_net_poll = now
            # Drain any URCs queued during AT commands above
            extra_urcs = at.poll_urc(timeout_ms=0)
            if extra_urcs:
                self._handle_urcs(extra_urcs)

    def _run_loop(self) -> None:
        backoff = 2.0
        while not self._stop.is_set():
            try:
                self.step_once()
                self.delivery.note_modem_ok()
                backoff = 2.0
                self._stop.wait(0.12)
            except (UsbError, AtError, NotReady, OSError) as e:
                log.warning("modem loop error: %s (retry in %.0fs)", e, backoff)
                self.delivery.note_modem_problem(type(e).__name__)
                self._stop_pcm(disable_qpcmv=False)
                with self._modem_lock:
                    self._reconnects += 1
                    self.status.last_error = str(e)
                    self._close_at()
                self._stop.wait(backoff)
                backoff = min(backoff * 2.0, 30.0)
            except Exception as e:  # noqa: BLE001
                log.exception("unexpected error in modem loop: %s", e)
                self._stop.wait(2.0)


class SimulatedPhoneController:
    """In-memory simulated EG25-G controller for testing Web Phone & audio without a real SIM."""

    def __init__(
        self,
        store: Store,
        on_event: Optional[Callable[[str, Dict], None]] = None,
        on_audio_rx: Optional[Callable[[bytes], None]] = None,
    ):
        self.store = store
        self._on_event = on_event or (lambda _t, _d: None)
        self._on_audio_rx = on_audio_rx or (lambda _b: None)
        self._lock = threading.RLock()
        self.call = CallState()
        self.status = ModemStatus(
            connected=True,
            simulated=True,
            operator="T-Mobile (Sim)",
            rat="4G LTE",
            volte=True,
            csq=24,
            rssi_dbm=-65,
            storage={"ME": [0, 23], "SM": [0, 50]},
        )
        self._audio_stop = threading.Event()
        self._audio_thread: Optional[threading.Thread] = None
        self._echo_buf: queue.Queue[bytes] = queue.Queue(maxsize=40)
        self._dial_timer: Optional[threading.Timer] = None
        self.dtmf_log: List[str] = []

    def start(self) -> None:
        pass

    def stop(self) -> None:
        self._stop_audio()
        if self._dial_timer:
            self._dial_timer.cancel()

    def _emit(self, event_type: str, payload: Dict) -> None:
        try:
            self._on_event(event_type, payload)
        except Exception:  # noqa: BLE001
            pass

    def get_state(self) -> Dict:
        with self._lock:
            return {"modem": self.status.to_dict(), "call": self.call.to_dict()}

    def get_health(self) -> Dict:
        st = self.get_state()
        return {
            "ok": True,
            "modem_connected": True,
            "simulated": True,
            "call_state": st["call"]["state"],
            "audio_active": st["call"]["audio_active"],
            "pending_outbox": self.store.pending_count(),
        }

    def _start_audio(self) -> None:
        self._audio_stop.clear()
        self.call.audio_active = True
        self._audio_thread = threading.Thread(target=self._sim_audio_loop, name="sim-pcm", daemon=True)
        self._audio_thread.start()

    def _stop_audio(self) -> None:
        self._audio_stop.set()
        if self._audio_thread and self._audio_thread.is_alive():
            self._audio_thread.join(timeout=1.0)
        self._audio_thread = None
        self.call.audio_active = False

    def _sim_audio_loop(self) -> None:
        phase = 0.0
        while not self._audio_stop.is_set():
            state = self.call.state
            if state in ("dialing", "alerting"):
                t_mod = time.monotonic() % 4.0
                amp = 4500 if t_mod < 1.2 else 0
                samples = []
                for _ in range(PCM_FRAME_SAMPLES):
                    val = int(amp * math.sin(phase))
                    phase += 2.0 * math.pi * 440.0 / PCM_RATE
                    samples.append(val)
                self._on_audio_rx(struct.pack(f"<{PCM_FRAME_SAMPLES}h", *samples))
                time.sleep(0.02)
            elif state == "active":
                try:
                    chunk = self._echo_buf.get(timeout=0.02)
                    self._on_audio_rx(chunk)
                except queue.Empty:
                    self._on_audio_rx(b"\x00" * PCM_FRAME_BYTES)
            else:
                break

    def push_audio_tx(self, pcm_bytes: bytes) -> None:
        if self.call.state == "active" and pcm_bytes:
            try:
                self._echo_buf.put_nowait(pcm_bytes)
            except queue.Full:
                pass

    def dial(self, number: str) -> Dict:
        cleaned = normalize_phone(number)
        with self._lock:
            if self.call.state != "idle":
                raise AtError(f"cannot dial while call state is {self.call.state}")
            now = time.time()
            call_id = self.store.start_call("out", cleaned, "dialing", now=now)
            self.call = CallState(state="dialing", direction="out", peer=cleaned, call_id=call_id, started_at=now)
            self._start_audio()
            state = self.call.to_dict()
        self._emit("call.state", state)
        self._emit("call.history", {"calls": self.store.list_calls(50)})

        def _auto_answer() -> None:
            with self._lock:
                if self.call.state == "dialing" and self.call.call_id == call_id:
                    now2 = time.time()
                    self.call.state = "active"
                    self.call.answered_at = now2
                    self.store.mark_call_answered(call_id, now=now2)
                    s2 = self.call.to_dict()
                else:
                    return
            self._emit("call.state", s2)

        self._dial_timer = threading.Timer(1.5, _auto_answer)
        self._dial_timer.daemon = True
        self._dial_timer.start()
        return state

    def trigger_incoming_call(self, peer: str = "+14155550199") -> Dict:
        cleaned = normalize_phone(peer)
        with self._lock:
            if self.call.state != "idle":
                raise AtError("already in a call")
            now = time.time()
            call_id = self.store.start_call("in", cleaned, "ringing", now=now)
            self.call = CallState(state="ringing", direction="in", peer=cleaned, call_id=call_id, started_at=now)
            state = self.call.to_dict()
        self._emit("call.state", state)
        self._emit("call.history", {"calls": self.store.list_calls(50)})
        return state

    def trigger_incoming_sms(self, peer: str = "+14155550199", text: str = "测试短信：验证码 829401") -> Dict:
        cleaned = normalize_phone(peer)
        msg = self.store.add_incoming_sms_direct(cleaned, text)
        self._emit("sms.new", msg)
        return msg

    def answer(self) -> Dict:
        with self._lock:
            if self.call.state != "ringing":
                raise AtError("no incoming call to answer")
            now = time.time()
            self.call.state = "active"
            self.call.answered_at = now
            if self.call.call_id is not None:
                self.store.mark_call_answered(self.call.call_id, now=now)
            self._start_pcm_or_audio()
            state = self.call.to_dict()
        self._emit("call.state", state)
        return state

    def _start_pcm_or_audio(self) -> None:
        self._start_audio()

    def hangup(self) -> Dict:
        if self._dial_timer:
            self._dial_timer.cancel()
        self._stop_audio()
        with self._lock:
            if self.call.call_id is not None:
                st = "missed" if (self.call.direction == "in" and self.call.answered_at is None) else "ended"
                self.store.end_call(self.call.call_id, status=st)
            self.call = CallState()
            state = self.call.to_dict()
        self._emit("call.state", state)
        self._emit("call.history", {"calls": self.store.list_calls(50)})
        return state

    def send_dtmf(self, digit: str) -> None:
        d = digit.strip().upper()
        if not _DTMF_RE.match(d):
            raise ValueError(f"invalid DTMF digit: {digit!r}")
        with self._lock:
            if self.call.state not in ("active", "dialing", "alerting"):
                raise AtError("no active call for DTMF")
            self.dtmf_log.append(d)

    def send_sms(self, destination: str, text: str) -> Dict:
        cleaned = normalize_phone(destination)
        if not text:
            raise ValueError("SMS text cannot be empty")
        pdus = encode_submit(cleaned, text)
        if len(pdus) > MAX_SMS_SEGMENTS:
            raise ValueError(f"SMS too long ({len(pdus)} segments, max {MAX_SMS_SEGMENTS})")
        msg = self.store.add_outgoing_sms(cleaned, text, status="sent")
        self._emit("sms.new", msg)
        return msg

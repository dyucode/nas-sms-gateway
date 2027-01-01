"""Voice call, SMS send/receive, delivery supervision, and USB PCM audio controller.

Talks directly to real hardware via pyusb (iface 2 for AT, iface 1 for 8kHz
16-bit LE PCM via ``AT+QPCMV=1,2``).
"""

from __future__ import annotations

import logging
import queue
import re
import threading
import time
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Deque, Dict, List, Optional, Tuple

from . import i18n
from .atguard import ForbiddenCommand
from .chat import ChatClient, format_message
from .errors import DeliveryError
from .main import Channel, Config, NotReady, UNDECODABLE_TEXT, mask, parse_cmgl_entries, parse_cpms
from .pdu import Sms, decode
from .pdu_submit import encode_submit, normalize_phone
from .store import Store
from .telegram import TelegramClient
from .usbat import AtChannel, AtError, Transport, UsbError, UsbOwnershipError, UsbPcmStream, UsbTransport

log = logging.getLogger("smsgw.voice")

PCM_RATE = 8000
PCM_FRAME_SAMPLES = 160  # 20ms at 8kHz
PCM_FRAME_BYTES = PCM_FRAME_SAMPLES * 2  # 320 bytes (16-bit signed LE mono)
MAX_SMS_SEGMENTS = 10

_CLIP_RE = re.compile(r'^\+CLIP:\s*"([^"]*)"')
_CSQ_RE = re.compile(r"^\+CSQ:\s*(\d+)\s*,\s*(\d+)")
_COPS_RE = re.compile(r'^\+COPS:\s*\d+\s*,\s*\d+\s*,\s*"([^"]*)"(?:\s*,\s*(\d+))?')
_CEREG_RE = re.compile(r"^\+CEREG:\s*\d+\s*,\s*(\d+)")
_IMS_RE = re.compile(r'^\+QCFG:\s*"ims"\s*,\s*(\d+)\s*,\s*(\d+)')
_CLCC_RE = re.compile(r'^\+CLCC:\s*(\d+),(\d+),(\d+),(\d+),(\d+)(?:,"([^"]*)")?')
_DTMF_RE = re.compile(r"^[0-9\*#A-D]$")

_RAT_NAMES = {
    0: "2G", 1: "2G", 2: "3G", 3: "2G EDGE",
    4: "3G", 5: "3G", 6: "3G", 7: "4G LTE",
}

_REG_MAP = {
    1: "home",
    2: "searching",
    3: "denied",
    5: "roaming",
}

_DEBUG_READONLY_AT = frozenset({
    "AT",
    "ATI",
    "AT+CPIN?",
    "AT+CSQ",
    "AT+CREG?",
    "AT+CEREG?",
    "AT+COPS?",
    "AT+GSN",
    "AT+QCCID",
    'AT+QCFG="ims"',
    'AT+QENG="servingcell"',
    "AT+CLCC",
    "AT+CPMS?",
    "AT+QAUDMOD?",
})


def _classify_urc(line: str) -> str:
    """Return a privacy-safe URC event kind (never raw line text or caller numbers)."""
    u = (line or "").strip().upper()
    if u == "RING":
        return "RING"
    if u.startswith("+CLIP:"):
        return "+CLIP"
    if u.startswith("+CRING:"):
        return "+CRING"
    if u.startswith("+CMTI:"):
        return "+CMTI"
    if u.startswith("+CMT:"):
        return "+CMT"
    if u.startswith(("NO CARRIER", "BUSY", "NO ANSWER", "NO DIALTONE")):
        return "CALL_END"
    return "OTHER"


def _sanitize_error_label(err_text: str) -> str:
    """Keep diagnostic error labels coarse without leaking arbitrary payload text."""
    s = (err_text or "").strip()
    if not s:
        return ""
    for token in ("UsbOwnershipError", "UsbError", "AtError", "NotReady", "OSError", "TimeoutError"):
        if token in s:
            return token
    low = s.lower()
    if "not found" in low:
        return "device_not_found"
    if "kernel driver" in low or "cannot claim" in low:
        return "device_busy"
    if "sim not ready" in low:
        return "sim_not_ready"
    if "timeout" in low:
        return "timeout"
    if "error" in low:
        return "modem_error"
    return "error"


class RecentLogBuffer(logging.Handler):
    """In-memory ring buffer capturing recent gateway log entries (no secrets/SMS bodies)."""

    def __init__(self, maxlen: int = 300):
        super().__init__()
        self._entries: Deque[Dict] = deque(maxlen=maxlen)
        self._buf_lock = threading.Lock()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            entry = {
                "ts": record.created,
                "level": record.levelname,
                "logger": record.name,
                "message": record.getMessage()[:300],
            }
            with self._buf_lock:
                self._entries.append(entry)
        except Exception:  # noqa: BLE001
            pass

    def clear(self) -> None:
        with self._buf_lock:
            self._entries.clear()

    def get_entries(self, limit: int = 120, level: Optional[str] = None) -> List[Dict]:
        lvl = (level or "").strip().upper()
        with self._buf_lock:
            items = list(self._entries)
        if lvl and lvl != "ALL":
            items = [e for e in items if e.get("level") == lvl]
        return items[-limit:]


def parse_servingcell(lines: List[str]) -> Optional[Dict]:
    """Parse Quectel EG25-G ``AT+QENG="servingcell"`` LTE output defensively."""
    for line in lines:
        if not line.startswith('+QENG:'):
            continue
        if '"LTE"' not in line.upper():
            continue
        parts = [p.strip().strip('"') for p in line.split(":", 1)[1].split(",")]
        # +QENG: "servingcell","<state>","LTE","<FDD|TDD>",mcc,mnc,cellid,pcid,earfcn,band,ul_bw,dl_bw,tac,rsrp,rsrq,...
        if len(parts) < 15:
            continue
        duplex = parts[3].upper() if parts[3].upper() in ("FDD", "TDD") else ""
        band_raw = parts[9]
        band = f"B{band_raw}" if band_raw.isdigit() else ""
        try:
            rsrp: Optional[int] = int(parts[13])
            if not (-160 <= rsrp <= -30):
                rsrp = None
        except (ValueError, IndexError):
            rsrp = None
        try:
            rsrq: Optional[int] = int(parts[14])
            if not (-40 <= rsrq <= 5):
                rsrq = None
        except (ValueError, IndexError):
            rsrq = None
        return {"duplex": duplex, "band": band, "rsrp": rsrp, "rsrq": rsrq}
    return None


@dataclass
class CallState:
    state: str = "idle"  # idle | dialing | alerting | ringing | active | ending
    direction: str = ""  # in | out
    peer: str = ""
    call_id: Optional[int] = None
    started_at: Optional[float] = None
    answered_at: Optional[float] = None
    audio_active: bool = False
    modem_id: str = "default"

    def to_dict(self) -> Dict:
        return {
            "state": self.state,
            "direction": self.direction,
            "peer": self.peer,
            "call_id": self.call_id,
            "started_at": self.started_at,
            "answered_at": self.answered_at,
            "audio_active": self.audio_active,
            "modem_id": self.modem_id,
        }


@dataclass
class ModemStatus:
    connected: bool = False
    id: str = "default"
    label: str = ""
    phone_number: str = ""
    port_path: str = ""
    iccid_tail: str = ""
    imei_tail: str = ""
    sim_ready: bool = False
    reg_state: str = ""
    operator: str = ""
    rat: str = ""
    duplex: str = ""
    band: str = ""
    volte: bool = False
    csq: Optional[int] = None
    rssi_dbm: Optional[int] = None
    rsrp: Optional[int] = None
    rsrq: Optional[int] = None
    storage: Dict[str, List[int]] = field(default_factory=dict)
    channels: Dict[str, bool] = field(default_factory=lambda: {"chat": False, "telegram": False})
    last_error: str = ""

    def to_dict(self) -> Dict:
        return {
            "connected": self.connected,
            "id": self.id,
            "label": self.label,
            "phone_number": self.phone_number,
            "port_path": self.port_path,
            "iccid_tail": self.iccid_tail,
            "imei_tail": self.imei_tail,
            "sim_ready": self.sim_ready,
            "reg_state": self.reg_state,
            "operator": self.operator,
            "rat": self.rat,
            "duplex": self.duplex,
            "band": self.band,
            "volte": self.volte,
            "csq": self.csq,
            "rssi_dbm": self.rssi_dbm,
            "rsrp": self.rsrp,
            "rsrq": self.rsrq,
            "storage": {k: list(v) for k, v in self.storage.items()},
            "channels": dict(self.channels),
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
                    lambda m: chat.post(
                        format_message(
                            m.sender,
                            m.ts,
                            m.text,
                            m.incomplete,
                            label=self._modem_label(m.modem_id),
                            lang=self._lang(),
                        )
                    ),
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
                            (i18n.msg(self._lang(), "incomplete_prefix") if m.incomplete else "")
                            + (f"{m.ts.replace('T', ' ')}\n{m.text}" if m.ts else m.text)
                        ),
                        (
                            f"\U0001F4E9 "
                            + (f"[{self._modem_label(m.modem_id)}] " if self._modem_label(m.modem_id) else "")
                            + f"{m.sender or '(unknown sender)'}"
                        ),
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
        self._modem_states: Dict[str, Dict] = {}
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

    def _lang(self) -> str:
        raw = self.store.get_meta("notify_lang") or self.cfg.notify_lang
        return i18n.normalize_lang(raw)

    def _modem_label(self, modem_id: str) -> str:
        m = self.store.get_modem(modem_id or "default")
        if m and m.get("label"):
            return m["label"]
        return "" if (not modem_id or modem_id == "default") else modem_id

    def _get_modem_sup(self, modem_id: str) -> Dict:
        st = self._modem_states.get(modem_id)
        if st is None:
            st = {
                "ok": False,
                "last_ok_at": 0.0,
                "problem_since": None,
                "alerted": False,
                "why": "",
            }
            self._modem_states[modem_id] = st
        return st

    def note_modem_ok(self, now: Optional[float] = None, modem_id: str = "default") -> None:
        t = time.time() if now is None else now
        with self._sup_lock:
            st = self._get_modem_sup(modem_id)
            was_alerted = st["alerted"]
            st["ok"] = True
            st["last_ok_at"] = t
            st["problem_since"] = None
            st["alerted"] = False
            st["why"] = ""
        if was_alerted:
            lbl = self._modem_label(modem_id)
            prefix = f"[{lbl}] " if lbl else ""
            self.enqueue_alert(prefix + i18n.msg(self._lang(), "modem_recovered"))

    def note_modem_problem(self, why: str, now: Optional[float] = None, modem_id: str = "default") -> None:
        t = time.time() if now is None else now
        with self._sup_lock:
            st = self._get_modem_sup(modem_id)
            st["ok"] = False
            if st["problem_since"] is None:
                st["problem_since"] = t
            st["why"] = why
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
            if self._send_notice(i18n.msg(self._lang(), "startup_notice", version=version), t) > 0:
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
            modem_snaps = {mid: dict(st) for mid, st in self._modem_states.items()}
            storage_snap = dict(self._storage_usage)

        # 1. Per-modem/SIM unavailable alerts (one healthy modem never clears another's outage)
        lang = self._lang()
        for mid, st in modem_snaps.items():
            if not st["ok"] and st["problem_since"] is not None and not st["alerted"]:
                if now - st["problem_since"] >= self.cfg.alert_after:
                    minutes = int(self.cfg.alert_after // 60)
                    lbl = self._modem_label(mid)
                    prefix = f"[{lbl}] " if lbl else ""
                    if self._send_notice(prefix + i18n.msg(lang, "modem_outage", minutes=minutes, why=st["why"]), now) > 0:
                        with self._sup_lock:
                            if mid in self._modem_states:
                                self._modem_states[mid]["alerted"] = True

        # 2. Delivery overdue alert (DELIVERY_ALERT_AFTER)
        if self._channels:
            def _deliv_text() -> str:
                minutes = int(self.cfg.delivery_alert_after // 60)
                ok_word = i18n.msg(lang, "channel_ok")
                states = ";".join(f"{ch.name}:{ch.last_error or ok_word}" for ch in self._channels)
                return i18n.msg(lang, "delivery_overdue", count=self.store.pending_count(), minutes=minutes, states=states)

            self._alert_condition("delivery_alert_at", self._delivery_overdue(now), now, _deliv_text, i18n.msg(lang, "delivery_recovered"))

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
                        states = ",".join(i18n.msg(lang, "storage_item", s=s, used=u[0], total=u[1]) for s, u in full.items())
                        return i18n.msg(lang, "storage_full", states=states)

                    self._alert_condition("storage_alert_at", True, now, _stor_text, i18n.msg(lang, "storage_recovered"))
                else:
                    prev_raw = self.store.get_meta("storage_alert_storages") or ""
                    tracked = {x for x in prev_raw.split(",") if x}
                    all_verified_healthy = bool(storage_snap) and tracked.issubset(storage_snap.keys())
                    if all_verified_healthy:
                        self._alert_condition("storage_alert_at", False, now, lambda: "", i18n.msg(lang, "storage_recovered"))
                        if self.store.get_meta("storage_alert_at") is None and self.store.get_meta("storage_alert_at_seen") is None:
                            self.store.del_meta("storage_alert_storages")

        # 4. External dead-man's-switch heartbeat (HEARTBEAT_URL) — requires ALL tracked modems fresh
        fresh_window = max(120.0, self.cfg.poll_interval * 6)
        modem_fresh = bool(modem_snaps) and all(
            st["ok"] and st["last_ok_at"] > 0 and (now - st["last_ok_at"]) < fresh_window
            for st in modem_snaps.values()
        )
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
        modem_id: str = "default",
        port_path: Optional[str] = None,
        label: str = "",
        phone_number: str = "",
    ):
        self.cfg = cfg
        self.store = store
        self.modem_id = modem_id or "default"
        self.port_path = port_path or ""
        self._on_event = on_event or (lambda _t, _d: None)
        self._on_audio_rx = on_audio_rx or (lambda _b: None)
        self.delivery = delivery or DeliveryWorker(store, retention_days=cfg.retention_days)
        self._factory = transport_factory or (
            lambda: UsbTransport(cfg.vid, cfg.pid, cfg.iface, port_path=self.port_path or None)
        )
        self._is_real_usb = transport_factory is None
        self._pcm_factory = pcm_factory or (
            lambda: UsbPcmStream(cfg.vid, cfg.pid, pcm_iface, port_path=self.port_path or None)
        )
        self._pcm_iface = pcm_iface

        self._modem_lock = threading.RLock()
        self._state_lock = threading.Lock()
        self._transport: Optional[Transport] = None
        self._at: Optional[AtChannel] = None
        self._pcm_session: Optional[_PcmSession] = None

        self.call = CallState(modem_id=self.modem_id)
        self.status = ModemStatus(
            id=self.modem_id,
            label=label,
            phone_number=phone_number,
            port_path=self.port_path,
            channels={
                "chat": any(c.name == "Chat" for c in self.delivery._channels),
                "telegram": any(c.name == "Telegram" for c in self.delivery._channels),
            },
        )
        self._snapshot: Dict = {"modem": self.status.to_dict(), "call": self.call.to_dict()}
        self._recent_urcs: Deque[Dict] = deque(maxlen=60)

        self._stop = threading.Event()
        self._loop_thread: Optional[threading.Thread] = None
        self._last_sms_poll = 0.0
        self._last_net_poll = 0.0
        self._last_signal_record = 0.0
        self._last_clcc_poll = 0.0
        self._last_pcm_retry = 0.0
        self._last_at_ok = 0.0
        self._last_sms_ok = 0.0
        self._reconnects = 0
        self._consecutive_usb_errors = 0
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

    # -- debug mode diagnostics (read-only AT & safe actions) -------------
    def debug_at(self, cmd: str) -> List[str]:
        """Run a strictly read-only AT command under ``_modem_lock``."""
        if any(ch in cmd for ch in "\r\n\x00\x1a\x1b"):
            raise ForbiddenCommand("control characters are not allowed in AT commands")
        norm = cmd.strip()
        if norm not in _DEBUG_READONLY_AT:
            raise ForbiddenCommand(f"AT command not allowed in debug read-only mode: {norm.split('=')[0][:24]}")
        with self._modem_lock:
            at = self._open_at()
            lines = at.command(norm, timeout=6.0)
            self._last_at_ok = time.time()
            return lines

    def debug_usb_info(self) -> Dict:
        """Return structured read-only USB interface info for ``cfg.vid:cfg.pid``."""
        info: Dict = {
            "found": False,
            "vid": f"{self.cfg.vid:04x}",
            "pid": f"{self.cfg.pid:04x}",
            "interfaces": [],
        }
        try:
            import usb.core

            dev = usb.core.find(idVendor=self.cfg.vid, idProduct=self.cfg.pid)
            if dev is None:
                return info
            info["found"] = True
            cfg_desc = dev.get_active_configuration()
            for intf in cfg_desc:
                eps = []
                for ep in intf:
                    addr = int(ep.bEndpointAddress)
                    eps.append({
                        "address": f"0x{addr:02x}",
                        "dir": "IN" if (addr & 0x80) else "OUT",
                    })
                info["interfaces"].append({
                    "number": int(intf.bInterfaceNumber),
                    "class": int(intf.bInterfaceClass),
                    "endpoints": eps,
                })
        except Exception as e:  # noqa: BLE001
            info["error"] = str(e)
        return info

    def debug_action(self, action: str) -> Dict:
        """Trigger a safe background diagnostic action."""
        if action == "poll_network":
            with self._modem_lock:
                at = self._open_at()
                self._poll_network(at)
                self._last_net_poll = time.monotonic()
            return {"ok": True, "action": action, "state": self.get_state()}
        if action == "poll_sms":
            with self._modem_lock:
                at = self._open_at()
                self._poll_sms(at)
                self._last_sms_poll = time.monotonic()
            return {"ok": True, "action": action, "state": self.get_state()}
        if action == "flush_outbox":
            self.delivery.trigger()
            return {"ok": True, "action": action, "pending_outbox": self.store.pending_count()}
        if action == "test_notify":
            self.delivery.enqueue_alert(i18n.msg(self.delivery._lang(), "debug_test_notify"))
            return {"ok": True, "action": action, "channels": dict(self.status.channels)}
        if action == "reconnect_usb":
            st = self.reconnect_usb()
            return {"ok": True, "action": action, "state": st}
        raise ValueError(f"unknown debug action: {action}")

    def debug_snapshot(self) -> Dict:
        """Return strictly allow-listed sanitized diagnostic snapshot (no secrets/PII/SMS bodies)."""
        st = self.get_state()
        m = st["modem"]
        c = st["call"]
        h = self.get_health()
        with self.delivery._sup_lock:
            storage_usage = {k: list(v) for k, v in self.delivery._storage_usage.items()}
        with self._state_lock:
            urcs = list(self._recent_urcs)
        return {
            "modem": {
                "id": m.get("id", self.modem_id),
                "connected": bool(m.get("connected")),
                "port_path": m.get("port_path", ""),
                "sim_ready": bool(m.get("sim_ready")),
                "reg_state": m.get("reg_state", ""),
                "operator": m.get("operator", ""),
                "rat": m.get("rat", ""),
                "duplex": m.get("duplex", ""),
                "band": m.get("band", ""),
                "volte": bool(m.get("volte")),
                "csq": m.get("csq"),
                "rssi_dbm": m.get("rssi_dbm"),
                "rsrp": m.get("rsrp"),
                "rsrq": m.get("rsrq"),
                "storage": dict(m.get("storage") or {}),
                "channels": dict(m.get("channels") or {}),
                "last_error": _sanitize_error_label(m.get("last_error", "")),
            },
            "call": {
                "modem_id": c.get("modem_id", self.modem_id),
                "state": c.get("state", "idle"),
                "direction": c.get("direction", ""),
                "peer": "[redacted]" if c.get("peer") else "",
                "audio_active": bool(c.get("audio_active")),
                "started_at": c.get("started_at"),
                "answered_at": c.get("answered_at"),
            },
            "health": {
                "ok": bool(h.get("ok")),
                "modem_connected": bool(h.get("modem_connected")),
                "loop_alive": bool(h.get("loop_alive")),
                "call_state": h.get("call_state", "idle"),
                "audio_active": bool(h.get("audio_active")),
                "pending_outbox": int(h.get("pending_outbox", 0)),
                "reconnects": int(h.get("reconnects", 0)),
                "pcm_dropped_tx": int(h.get("pcm_dropped_tx", 0)),
                "last_error": _sanitize_error_label(h.get("last_error", "")),
            },
            "recent_urcs": [{"ts": u.get("ts"), "kind": u.get("kind", "OTHER")} for u in urcs],
            "delivery_channels": dict(m.get("channels") or {}),
            "storage_usage": storage_usage,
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
        if hasattr(tr, "port_path") and getattr(tr, "port_path", ""):
            self.port_path = tr.port_path
            self.status.port_path = tr.port_path
        # Best-effort masked hardware/SIM identity tails (never expose full IMEI/ICCID)
        for id_cmd, attr in (("AT+GSN", "imei_tail"), ("AT+QCCID", "iccid_tail")):
            try:
                id_lines = at.command(id_cmd, timeout=3.0)
                digits = "".join(ch for ch in "".join(id_lines) if ch.isdigit())
                if len(digits) >= 8:
                    setattr(self.status, attr, digits[-4:])
            except AtError:
                pass
        log.info("phone AT channel ready (modem=%s, voice + SMS)", self.modem_id)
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
            self.status.sim_ready = False
            self.status.reg_state = ""
            self.status.operator = ""
            self.status.rat = ""
            self.status.duplex = ""
            self.status.band = ""
            self.status.volte = False
            self.status.csq = None
            self.status.rssi_dbm = None
            self.status.rsrp = None
            self.status.rsrq = None
            self._emit("status", self._publish_snapshot())

    def reconnect_usb(self, force: bool = False) -> Dict:
        """Tear down AT/PCM sessions, attempt USB soft-reset, and reopen immediately."""
        with self._modem_lock:
            if self.call.state != "idle" and not force:
                raise AtError("cannot reconnect USB while a call is in progress")
            self._stop_pcm(disable_qpcmv=False)
            self._close_at()
            if self._is_real_usb:
                UsbTransport.reset_device(self.cfg.vid, self.cfg.pid, port_path=self.port_path or None)
                time.sleep(1.0)
            self._last_net_poll = 0.0
            self._last_sms_poll = 0.0
            try:
                at = self._open_at()
                self._poll_network(at)
                self._last_net_poll = time.monotonic()
                self.delivery.note_modem_ok(modem_id=self.modem_id)
            except (UsbError, AtError, NotReady, OSError) as e:
                self.status.last_error = str(e)
                self._publish_snapshot()
                self._emit("status", self.get_state())
                raise
            return self.get_state()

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
            call_id = self.store.start_call("out", cleaned, "dialing", now=now, modem_id=self.modem_id)
            self.call = CallState(
                state="dialing",
                direction="out",
                peer=cleaned,
                call_id=call_id,
                started_at=now,
                modem_id=self.modem_id,
            )
            self._publish_snapshot()
            self._start_pcm()
            state = self.call.to_dict()
        self._emit("call.state", state)
        self._emit("call.history", {"modem_id": self.modem_id, "calls": self.store.list_calls(50, modem_id=self.modem_id)})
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
        self._emit("call.history", {"modem_id": self.modem_id, "calls": self.store.list_calls(50, modem_id=self.modem_id)})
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
        msg = self.store.add_outgoing_sms(cleaned, text, status="sent", modem_id=self.modem_id)
        self._emit("sms.new", msg)
        return msg

    # -- background modem loop & reconciliation ---------------------------
    def _finalize_call(self, end_status: str) -> None:
        if self.call.call_id is not None:
            final_status = end_status
            if self.call.direction == "in" and self.call.answered_at is None and end_status == "ended":
                final_status = "missed"
            self.store.end_call(self.call.call_id, status=final_status)
        self.call = CallState(modem_id=self.modem_id)
        self._incoming_notified_id = None
        self._publish_snapshot()

    def _notify_incoming_once(self, peer: str) -> None:
        if self.call.call_id != self._incoming_notified_id:
            self._incoming_notified_id = self.call.call_id
            prefix = f"[{self.status.label}] " if self.status.label else ""
            self.delivery.enqueue_alert(prefix + i18n.msg(self.delivery._lang(), "incoming_call", peer=peer))

    def _handle_urcs(self, lines: List[str]) -> None:
        now = time.time()
        changed = False
        for line in lines:
            with self._state_lock:
                self._recent_urcs.append({"ts": now, "kind": _classify_urc(line)})
            if line == "RING":
                if self.call.state == "idle":
                    call_id = self.store.start_call("in", "(unknown)", "ringing", now=now, modem_id=self.modem_id)
                    self.call = CallState(
                        state="ringing",
                        direction="in",
                        peer="(unknown)",
                        call_id=call_id,
                        started_at=now,
                        modem_id=self.modem_id,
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
                        call_id = self.store.start_call("in", peer, "ringing", now=now, modem_id=self.modem_id)
                        self.call = CallState(
                            state="ringing",
                            direction="in",
                            peer=peer,
                            call_id=call_id,
                            started_at=now,
                            modem_id=self.modem_id,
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
            self._emit("call.history", {"modem_id": self.modem_id, "calls": self.store.list_calls(50, modem_id=self.modem_id)})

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
                    self._emit("call.history", {"modem_id": self.modem_id, "calls": self.store.list_calls(50, modem_id=self.modem_id)})
            return

        direction_code, stat, num = voice_calls[0]
        direction = "in" if direction_code == 1 else "out"
        # stat: 0=active, 1=held, 2=dialing, 3=alerting, 4=incoming, 5=waiting
        stat_map = {0: "active", 1: "active", 2: "dialing", 3: "alerting", 4: "ringing", 5: "ringing"}
        new_state = stat_map.get(stat, "active")

        if self.call.state == "idle":
            # Reconstruct a surviving call discovered on the modem (e.g. after reconnect/restart)
            call_id = self.store.start_call(direction, num or "(unknown)", new_state, now=now, modem_id=self.modem_id)
            self.call = CallState(
                state=new_state,
                direction=direction,
                peer=num or "(unknown)",
                call_id=call_id,
                started_at=now,
                answered_at=now if new_state == "active" else None,
                modem_id=self.modem_id,
            )
            if new_state == "active":
                self.store.mark_call_answered(call_id, now=now)
                self._start_pcm()
            elif new_state == "ringing":
                self._notify_incoming_once(self.call.peer)
            self._publish_snapshot()
            self._emit("call.state", self.call.to_dict())
            self._emit("call.history", {"modem_id": self.modem_id, "calls": self.store.list_calls(50, modem_id=self.modem_id)})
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
            for line in at.command("AT+CEREG?", timeout=4.0):
                m = _CEREG_RE.match(line)
                if m:
                    self.status.reg_state = _REG_MAP.get(int(m.group(1)), "")
        except AtError:
            pass
        try:
            for line in at.command('AT+QCFG="ims"', timeout=4.0):
                m = _IMS_RE.match(line)
                if m:
                    self.status.volte = m.group(2) == "1"
        except AtError:
            self.status.volte = False
        try:
            cell = parse_servingcell(at.command('AT+QENG="servingcell"', timeout=4.0))
            if cell:
                self.status.duplex = cell["duplex"]
                self.status.band = cell["band"]
                self.status.rsrp = cell["rsrp"]
                self.status.rsrq = cell["rsrq"]
            else:
                self.status.duplex = ""
                self.status.band = ""
                self.status.rsrp = None
                self.status.rsrq = None
        except AtError:
            self.status.duplex = ""
            self.status.band = ""
            self.status.rsrp = None
            self.status.rsrq = None
        now_t = time.time()
        if (self.status.rssi_dbm is not None or self.status.rsrp is not None) and (
            self._last_signal_record == 0.0 or now_t - self._last_signal_record >= 300.0
        ):
            self.store.record_signal(
                rssi_dbm=self.status.rssi_dbm,
                rsrp=self.status.rsrp,
                rsrq=self.status.rsrq,
                band=self.status.band,
                rat=self.status.rat,
                now=now_t,
                modem_id=self.modem_id,
            )
            self._last_signal_record = now_t
        self._emit("status", self._publish_snapshot())

    def _poll_sms(self, at: AtChannel) -> None:
        pin = at.command("AT+CPIN?")
        if not any(l.replace(" ", "").upper() == "+CPIN:READY" for l in pin):
            self.status.sim_ready = False
            raise NotReady("SIM not ready")
        self.status.sim_ready = True
        before_id = self.store.max_message_id()
        init_key = "initialized" if self.modem_id == "default" else f"initialized:{self.modem_id}"
        first_run = self.store.get_meta(init_key) is None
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
                if self.store.seen(pdu, modem_id=self.modem_id):
                    continue
                try:
                    sms = decode(pdu)
                except Exception:  # noqa: BLE001
                    sms = Sms(sender="", timestamp="", text=UNDECODABLE_TEXT, concat=None)
                if sms.kind != "deliver":
                    self.store.add(pdu, sms, notify=False, modem_id=self.modem_id)
                    continue
                keep = sms.text == UNDECODABLE_TEXT and sms.timestamp == ""
                if self.store.add(pdu, sms, notify=notify, keep=keep, modem_id=self.modem_id):
                    log.info("new SMS on %s from %s (%d chars)", self.modem_id, mask(sms.sender), len(sms.text))
            if self.cfg.delete_delivered:
                for idx, pdu in entries:
                    if idx is not None and self.store.can_delete(pdu, modem_id=self.modem_id):
                        try:
                            at.command(f"AT+CMGD={idx}")
                        except AtError:
                            break
            try:
                usage = parse_cpms(at.command("AT+CPMS?"))
                if usage:
                    self.status.storage[storage] = list(usage)
                    self.delivery.update_storage_usage(
                        storage if self.modem_id == "default" else f"{self.modem_id}:{storage}",
                        usage[0],
                        usage[1],
                    )
            except AtError:
                pass
        if not read_any:
            raise AtError("no SMS storage could be read")
        if first_run:
            self.store.set_meta(init_key, "1")
        self.store.flush_incomplete(self.cfg.incomplete_timeout, modem_id=self.modem_id)
        self._last_sms_ok = time.time()
        self._last_at_ok = self._last_sms_ok
        fresh_msgs = self.store.list_messages_since(before_id, modem_id=self.modem_id)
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
                self.delivery.note_modem_ok(modem_id=self.modem_id)
                self._consecutive_usb_errors = 0
                backoff = 2.0
                self._stop.wait(0.12)
            except (UsbError, AtError, NotReady, OSError) as e:
                log.warning("modem loop error (%s): %s (retry in %.0fs)", self.modem_id, e, backoff)
                self.delivery.note_modem_problem(type(e).__name__, modem_id=self.modem_id)
                self._stop_pcm(disable_qpcmv=False)
                with self._modem_lock:
                    self._reconnects += 1
                    self.status.last_error = str(e)
                    self._close_at()
                    if isinstance(e, UsbError) and not isinstance(e, UsbOwnershipError) and self._is_real_usb:
                        self._consecutive_usb_errors += 1
                        if self._consecutive_usb_errors >= 3 and self._consecutive_usb_errors % 3 == 0:
                            UsbTransport.reset_device(self.cfg.vid, self.cfg.pid, port_path=self.port_path or None)
                self._stop.wait(backoff)
                backoff = min(backoff * 2.0, 30.0)
            except Exception as e:  # noqa: BLE001
                log.exception("unexpected error in modem loop: %s", e)
                self._stop.wait(2.0)

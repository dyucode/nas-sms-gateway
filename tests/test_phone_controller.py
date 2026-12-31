"""Comprehensive unit tests for real PhoneController, AT URC framing, PCM sessions,
USB recovery, SMS delivery worker, and Store pagination/retention.
"""

from __future__ import annotations

import time
from collections import deque
from typing import Callable, Dict, List

import pytest

from smsgw.main import Config
from smsgw.pdu_submit import encode_submit
from smsgw.store import Store
from smsgw.usbat import AtChannel, AtError, UsbError, UsbPcmStream
from smsgw.voice import DeliveryWorker, PhoneController
from tests.pdu_encode import deliver as deliver_pdu


class ScriptedAtTransport:
    """Deterministic fake USB AT transport for testing AtChannel and PhoneController."""

    def __init__(self, handlers: Dict[str, Callable[[str], bytes]] | None = None):
        self.handlers = handlers or {}
        self.writes: List[str] = []
        self.rx: deque[bytes] = deque()
        self.closed = False

    def feed(self, *chunks: bytes) -> None:
        for c in chunks:
            self.rx.append(c)

    def write(self, data: bytes) -> None:
        if self.closed:
            raise UsbError("transport closed")
        text = data.decode("ascii", "replace")
        self.writes.append(text)
        cmd = text.strip()
        for key, fn in self.handlers.items():
            if cmd == key or cmd.startswith(key):
                resp = fn(cmd)
                if resp:
                    self.rx.append(resp)
                return
        # Default OK for standard init/control commands
        if cmd in ("ATE0", "AT+CMGF=0", "AT+CLIP=1", "AT+CRC=0", "AT+COLP=1", "AT+QPCMV=1,2", "AT+QPCMV=0"):
            self.rx.append(b"\r\nOK\r\n")
        elif cmd == "AT+CPIN?":
            self.rx.append(b"\r\n+CPIN: READY\r\n\r\nOK\r\n")
        elif cmd == "AT+CLCC":
            self.rx.append(b"\r\nOK\r\n")
        elif cmd == "AT+CSQ":
            self.rx.append(b"\r\n+CSQ: 22,99\r\n\r\nOK\r\n")
        elif cmd == "AT+COPS?":
            self.rx.append(b'\r\n+COPS: 0,0,"T-Mobile",7\r\n\r\nOK\r\n')
        elif cmd == 'AT+QCFG="ims"':
            self.rx.append(b'\r\n+QCFG: "ims",0,1\r\n\r\nOK\r\n')
        elif cmd.startswith('AT+CPMS="'):
            self.rx.append(b"\r\n+CPMS: 0,23,0,23,0,23\r\n\r\nOK\r\n")
        elif cmd == "AT+CPMS?":
            self.rx.append(b'\r\n+CPMS: "ME",0,23,"ME",0,23,"ME",0,23\r\n\r\nOK\r\n')
        elif cmd == "AT+CMGL=4":
            self.rx.append(b"\r\nOK\r\n")
        else:
            self.rx.append(b"\r\nOK\r\n")

    def read(self, timeout_ms: int) -> bytes:
        if self.closed:
            raise UsbError("transport closed")
        return self.rx.popleft() if self.rx else b""

    def close(self) -> None:
        self.closed = True


class FakePcmTransport:
    def __init__(self, chunks: List[bytes] | None = None, fail_after_reads: int | None = None):
        self.rx: deque[bytes] = deque(chunks or [])
        self.tx: List[bytes] = []
        self.closed = False
        self._reads = 0
        self._fail_after = fail_after_reads

    def write(self, data: bytes) -> None:
        if self.closed:
            raise UsbError("pcm closed")
        self.tx.append(data)

    def read(self, timeout_ms: int) -> bytes:
        if self.closed:
            raise UsbError("pcm closed")
        self._reads += 1
        if self._fail_after is not None and self._reads >= self._fail_after:
            raise UsbError("simulated PCM disconnect")
        if self.rx:
            return self.rx.popleft()
        time.sleep(0.01)
        return b""

    def close(self) -> None:
        self.closed = True


# --- 1. Unified AT Stream & URC Routing Tests ---
def test_ring_after_ok_survives_same_usb_read():
    tr = ScriptedAtTransport({"AT+CSQ": lambda _c: b"+CSQ: 21,99\r\nOK\r\nRING\r\n"})
    ch = AtChannel(tr, allow_voice=True)
    assert ch.command("AT+CSQ") == ["+CSQ: 21,99"]
    assert "RING" in ch.poll_urc()


def test_urc_interleaved_before_ok_is_not_swallowed():
    tr = ScriptedAtTransport({
        "AT+CSQ": lambda _c: b'+CSQ: 20,99\r\nRING\r\n+CLIP: "+14155550199",145\r\nOK\r\n',
    })
    ch = AtChannel(tr, allow_voice=True)
    assert ch.command("AT+CSQ") == ["+CSQ: 20,99"]
    urcs = ch.poll_urc()
    assert "RING" in urcs
    assert '+CLIP: "+14155550199",145' in urcs


def test_split_urc_across_reads_reassembled():
    tr = ScriptedAtTransport()
    ch = AtChannel(tr, allow_voice=True)
    tr.feed(b"RI")
    assert ch.poll_urc() == []
    tr.feed(b"NG\r\n")
    assert ch.poll_urc() == ["RING"]


def test_no_carrier_during_csq_routed_to_urc():
    tr = ScriptedAtTransport({"AT+CSQ": lambda _c: b"+CSQ: 18,99\r\nNO CARRIER\r\nOK\r\n"})
    ch = AtChannel(tr, allow_voice=True)
    assert ch.command("AT+CSQ") == ["+CSQ: 18,99"]
    assert "NO CARRIER" in ch.poll_urc()


# --- 2. PCM Framing & Worker Failure Tests ---
def test_usb_pcm_odd_length_read_reassembled():
    fake = FakePcmTransport([b"\x01\x02\x03", b"\x04\x05\x06"])
    stream = UsbPcmStream(0x2CA3, 0x4006, 1, transport_factory=lambda: fake)
    stream.open()
    assert stream.read_pcm() == b"\x01\x02"
    assert stream.read_pcm() == b"\x03\x04\x05\x06"
    stream.close()


def test_pcm_failure_propagates_and_marks_audio_inactive():
    store = Store(":memory:")
    events = []
    tr = ScriptedAtTransport()
    pcm_tr = FakePcmTransport(fail_after_reads=2)
    ctrl = PhoneController(
        Config(),
        store,
        on_event=lambda t, d: events.append((t, d)),
        transport_factory=lambda: tr,
        pcm_factory=lambda: UsbPcmStream(0x2CA3, 0x4006, 1, transport_factory=lambda: pcm_tr),
    )
    ctrl.dial("+14155550199")
    assert ctrl.call.audio_active is True
    # Wait briefly for the PCM RX thread to hit simulated disconnect
    deadline = time.monotonic() + 2.0
    while ctrl.call.audio_active and time.monotonic() < deadline:
        time.sleep(0.02)
    assert ctrl.call.audio_active is False
    assert ctrl._pcm_session is None
    ctrl.stop()
    store.close()


# --- 3. Real PhoneController Lifecycle & Safety Tests ---
def test_real_controller_init_failure_closes_transport():
    store = Store(":memory:")
    tr = ScriptedAtTransport({"ATE0": lambda _c: b"\r\nERROR\r\n"})
    ctrl = PhoneController(Config(), store, transport_factory=lambda: tr)
    with pytest.raises(AtError):
        ctrl._open_at()
    assert tr.closed is True
    assert ctrl._at is None
    store.close()


def test_real_controller_dial_dtmf_and_hangup():
    store = Store(":memory:")
    tr = ScriptedAtTransport()
    pcm_tr = FakePcmTransport()
    ctrl = PhoneController(
        Config(),
        store,
        transport_factory=lambda: tr,
        pcm_factory=lambda: UsbPcmStream(0x2CA3, 0x4006, 1, transport_factory=lambda: pcm_tr),
    )
    st = ctrl.dial("+1 (415) 555-0199")
    assert st["state"] == "dialing"
    assert st["peer"] == "+14155550199"
    assert "ATD+14155550199;\r" in tr.writes
    assert "AT+QPCMV=1,2\r" in tr.writes

    # Reject SMS send while call is active
    with pytest.raises(AtError):
        ctrl.send_sms("+14155550199", "hello")

    ctrl.send_dtmf("5")
    assert 'AT+VTS="5"\r' in tr.writes

    ended = ctrl.hangup()
    assert ended["state"] == "idle"
    assert "AT+QPCMV=0\r" in tr.writes
    assert "AT+CHUP\r" in tr.writes
    assert len(store.list_calls()) == 1
    ctrl.stop()
    store.close()


def test_hangup_fails_when_modem_refuses_and_clcc_still_active():
    store = Store(":memory:")
    tr = ScriptedAtTransport({
        "AT+CHUP": lambda _c: b"\r\nERROR\r\n",
        "ATH": lambda _c: b"\r\nERROR\r\n",
        "AT+CLCC": lambda _c: b'\r\n+CLCC: 1,0,0,0,0,"+14155550199",145\r\n\r\nOK\r\n',
    })
    pcm_tr = FakePcmTransport()
    ctrl = PhoneController(
        Config(),
        store,
        transport_factory=lambda: tr,
        pcm_factory=lambda: UsbPcmStream(0x2CA3, 0x4006, 1, transport_factory=lambda: pcm_tr),
    )
    ctrl._open_at()  # discovers active call via CLCC
    assert ctrl.call.state == "active"
    with pytest.raises(AtError, match="hangup not confirmed"):
        ctrl.hangup()
    assert ctrl.call.state == "ending"  # Must NOT falsely report idle!
    ctrl.stop()
    store.close()


def test_clcc_discovers_surviving_call_while_idle():
    store = Store(":memory:")
    tr = ScriptedAtTransport({
        "AT+CLCC": lambda _c: b'\r\n+CLCC: 1,1,0,0,0,"+8613800138000",145\r\n\r\nOK\r\n',
    })
    pcm_tr = FakePcmTransport()
    ctrl = PhoneController(
        Config(),
        store,
        transport_factory=lambda: tr,
        pcm_factory=lambda: UsbPcmStream(0x2CA3, 0x4006, 1, transport_factory=lambda: pcm_tr),
    )
    ctrl._open_at()
    assert ctrl.call.state == "active"
    assert ctrl.call.peer == "+8613800138000"
    assert ctrl.call.audio_active is True
    ctrl.stop()
    store.close()


def test_ring_clip_answer_and_remote_hangup():
    store = Store(":memory:")
    tr = ScriptedAtTransport()
    pcm_tr = FakePcmTransport()
    ctrl = PhoneController(
        Config(),
        store,
        transport_factory=lambda: tr,
        pcm_factory=lambda: UsbPcmStream(0x2CA3, 0x4006, 1, transport_factory=lambda: pcm_tr),
    )
    ctrl._open_at()
    ctrl._handle_urcs(["RING", '+CLIP: "+14155550199",145', "RING"])
    assert ctrl.call.state == "ringing"
    assert ctrl.call.peer == "+14155550199"
    assert len(store.list_calls()) == 1  # Repeated RING must not duplicate call

    ans = ctrl.answer()
    assert ans["state"] == "active"
    assert "ATA\r" in tr.writes

    ctrl._handle_urcs(["NO CARRIER"])
    assert ctrl.call.state == "idle"
    calls = store.list_calls()
    assert calls[0]["status"] == "ended"
    ctrl.stop()
    store.close()


# --- 4. SMS Storage Failure, Multi-Message Events, Delivery & Pagination ---
def test_poll_sms_raises_when_all_storages_fail():
    store = Store(":memory:")
    tr = ScriptedAtTransport({"AT+CPMS=": lambda _c: b"\r\n+CMS ERROR: 500\r\n"})
    ctrl = PhoneController(Config(), store, transport_factory=lambda: tr)
    at = ctrl._open_at()
    with pytest.raises(AtError, match="no SMS storage could be read"):
        ctrl._poll_sms(at)
    assert store.get_meta("initialized") is None
    ctrl.stop()
    store.close()


def test_poll_sms_emits_each_new_message_and_delivery_worker_flushes():
    store = Store(":memory:")
    pdu1 = deliver_pdu("+14155550101", "First message")
    pdu2 = deliver_pdu("+14155550102", "Second message")
    cmgl_resp = f"\r\n+CMGL: 1,1,,0\r\n{pdu1}\r\n+CMGL: 2,1,,0\r\n{pdu2}\r\n\r\nOK\r\n".encode()
    tr = ScriptedAtTransport({
        'AT+CPMS="ME"': lambda _c: b"\r\n+CPMS: 2,23,2,23,2,23\r\n\r\nOK\r\n",
        "AT+CMGL=4": lambda _c: cmgl_resp,
    })

    class _FakeChat:
        def __init__(self):
            self.posts = []

        def post(self, text: str) -> None:
            self.posts.append(text)

    chat = _FakeChat()
    worker = DeliveryWorker(store, retention_days=14, chat=chat)
    events = []
    ctrl = PhoneController(
        Config(storages=("ME",), delete_delivered=True),
        store,
        on_event=lambda t, d: events.append((t, d)),
        delivery=worker,
        transport_factory=lambda: tr,
    )
    at = ctrl._open_at()
    ctrl._poll_sms(at)
    sms_events = [d for t, d in events if t == "sms.new"]
    assert len(sms_events) == 2
    assert {m["peer"] for m in sms_events} == {"+14155550101", "+14155550102"}

    # Before Chat delivery, messages cannot be deleted from modem
    assert store.can_delete(pdu1) is False
    assert worker.tick_once() == 2
    assert len(chat.posts) == 2
    assert store.can_delete(pdu1) is True
    assert store.can_delete(pdu2) is True
    ctrl.stop()
    store.close()


def test_store_list_messages_returns_newest_200_chronologically():
    store = Store(":memory:")
    for i in range(250):
        store.add_outgoing_sms("+14155550199", f"msg-{i}", now=1000.0 + i)
    msgs = store.list_messages(peer="+14155550199", limit=200)
    assert len(msgs) == 200
    assert msgs[0]["text"] == "msg-50"
    assert msgs[-1]["text"] == "msg-249"
    store.close()


def test_pdu_submit_boundaries():
    # Exact 160 GSM-7 septets -> 1 part; 161 -> 2 parts
    assert len(encode_submit("+14155550199", "A" * 160)) == 1
    assert len(encode_submit("+14155550199", "A" * 161)) == 2
    # Exact 70 UCS-2 chars -> 1 part; 71 -> 2 parts
    assert len(encode_submit("+8613800138000", "测" * 70)) == 1
    assert len(encode_submit("+8613800138000", "测" * 71)) == 2
    # Emoji surrogate pair across boundary never splits cleanly
    emoji_msg = "测" * 66 + "😀" + "测" * 5
    parts = encode_submit("+8613800138000", emoji_msg, ref=0x55)
    assert len(parts) == 2


# --- 5. Round 2 Regression Tests (zero-timeout, delivery safety, CLCC hangup, USB recovery) ---
def test_poll_urc_zero_timeout_never_calls_transport_read():
    class _ForbiddenReadTransport:
        def write(self, data: bytes) -> None:
            pass

        def read(self, timeout_ms: int) -> bytes:
            raise AssertionError(f"transport.read({timeout_ms}) must not be called when timeout_ms<=0")

        def close(self) -> None:
            pass

    ch = AtChannel(_ForbiddenReadTransport(), allow_voice=True)
    ch._record_urc("RING")
    assert ch.poll_urc(timeout_ms=0) == ["RING"]
    assert ch.poll_urc(timeout_ms=0) == []


def test_failed_notification_channel_prevents_premature_deletion():
    store = Store(":memory:")
    pdu = deliver_pdu("+14155550199", "Important OTP 123456")
    from smsgw.pdu import decode
    store.add(pdu, decode(pdu), notify=True)
    assert store.can_delete(pdu) is False

    # Chat failed initialization -> failed_channel_mask != 0 -> must NOT finalize(0)!
    worker = DeliveryWorker(store, retention_days=14, chat=None, telegram=None,
                            failed_channel_mask=DeliveryWorker.CHAT_BIT)
    worker.tick_once()
    assert store.pending_count() == 1
    assert store.can_delete(pdu) is False
    store.close()


def test_hangup_confirms_clcc_even_after_chup_ok():
    store = Store(":memory:")
    tr = ScriptedAtTransport({
        "AT+CHUP": lambda _c: b"\r\nOK\r\n",
        "AT+CLCC": lambda _c: b'\r\n+CLCC: 1,0,0,0,0,"+14155550199",145\r\n\r\nOK\r\n',
    })
    pcm_tr = FakePcmTransport()
    ctrl = PhoneController(
        Config(),
        store,
        transport_factory=lambda: tr,
        pcm_factory=lambda: UsbPcmStream(0x2CA3, 0x4006, 1, transport_factory=lambda: pcm_tr),
    )
    ctrl._open_at()  # discovers active call via CLCC
    assert ctrl.call.state == "active"
    with pytest.raises(AtError, match="hangup not confirmed"):
        ctrl.hangup()
    assert ctrl.call.state == "ending"
    ctrl.stop()
    store.close()


def test_usb_disconnect_and_reconnect_recovers_surviving_call():
    store = Store(":memory:")
    tr1 = ScriptedAtTransport()
    tr2 = ScriptedAtTransport({
        "AT+CLCC": lambda _c: b'\r\n+CLCC: 1,0,0,0,0,"+14155550199",145\r\n\r\nOK\r\n',
    })
    transports = iter([tr1, tr2])
    pcm_instances = []

    def _make_pcm():
        fp = FakePcmTransport()
        pcm_instances.append(fp)
        return UsbPcmStream(0x2CA3, 0x4006, 1, transport_factory=lambda: fp)

    ctrl = PhoneController(
        Config(),
        store,
        transport_factory=lambda: next(transports),
        pcm_factory=_make_pcm,
    )
    ctrl.dial("+14155550199")
    assert ctrl.call.audio_active is True

    # Simulate USB disconnect on Device A
    ctrl._stop_pcm(disable_qpcmv=False)
    ctrl._close_at()
    assert ctrl.status.connected is False
    assert ctrl.call.audio_active is False

    # Reconnect on Device B -> AT+CLCC reconciles active call and restarts PCM
    ctrl._open_at()
    assert ctrl.status.connected is True
    assert ctrl.call.state == "active"
    assert ctrl.call.audio_active is True
    assert len(pcm_instances) == 2
    ctrl.stop()
    store.close()


# --- 6. Migrated smsgw Supervision & Heartbeat Tests ---
class _FakeNoticeChannel:
    def __init__(self, fail: bool = False):
        self.posts: List[str] = []
        self.fail = fail

    def post(self, text: str, title: str = "") -> None:
        if self.fail:
            from smsgw.errors import DeliveryError
            raise DeliveryError("channel down", transient=True)
        self.posts.append(text)


def test_delivery_worker_startup_notice_respects_gap():
    store = Store(":memory:")
    chat = _FakeNoticeChannel()
    cfg = Config(startup_notice=True, startup_notice_gap=3600.0)
    worker = DeliveryWorker(store, chat=chat, cfg=cfg)

    assert worker.send_startup_notice("0.3.0", now=1000.0) is True
    assert len(chat.posts) == 1
    assert "NAS Remote Phone 已启动 (v0.3.0)" in chat.posts[0]

    # Within gap -> suppressed
    assert worker.send_startup_notice("0.3.0", now=1500.0) is False
    assert len(chat.posts) == 1

    # Past gap -> sent again
    assert worker.send_startup_notice("0.3.0", now=4600.0) is True
    assert len(chat.posts) == 2

    # Disabled via config
    worker_off = DeliveryWorker(store, chat=chat, cfg=Config(startup_notice=False))
    assert worker_off.send_startup_notice("0.3.0", now=10000.0) is False
    store.close()


def test_delivery_worker_modem_problem_and_recovery_alert():
    store = Store(":memory:")
    chat = _FakeNoticeChannel()
    cfg = Config(alert_after=300.0)
    worker = DeliveryWorker(store, chat=chat, cfg=cfg)

    worker.note_modem_problem("UsbError", now=1000.0)
    worker.tick_once(now=1200.0)
    assert chat.posts == []  # below alert_after threshold

    worker.tick_once(now=1300.0)
    assert len(chat.posts) == 1
    assert "UsbError" in chat.posts[0]
    assert "5 分钟" in chat.posts[0]

    # Repeated ticks while still down should not spam
    worker.tick_once(now=1400.0)
    assert len(chat.posts) == 1

    # Recovery queues and delivers recovery notice
    worker.note_modem_ok()
    worker.tick_once(now=1500.0)
    assert len(chat.posts) == 2
    assert "恢复正常" in chat.posts[1]
    store.close()


def test_delivery_worker_delivery_overdue_and_storage_alerts():
    from smsgw.pdu import decode

    store = Store(":memory:")
    chat = _FakeNoticeChannel(fail=True)
    tg = _FakeNoticeChannel(fail=False)
    cfg = Config(delivery_alert_after=900.0, alert_repeat=86400.0, storage_alert_pct=80)
    worker = DeliveryWorker(store, chat=chat, telegram=tg, cfg=cfg)

    # Add a pending SMS created at t=1000
    pdu = deliver_pdu("+14155550199", "Overdue test")
    store.add(pdu, decode(pdu), notify=True, now=1000.0)

    # Storage nearly full triggers alert on healthy Telegram channel
    worker.update_storage_usage("ME", 20, 23)
    worker.tick_once(now=1100.0)
    assert any("存储快满了" in p and "ME 已用 20/23" in p for p in tg.posts)
    assert not any("转发异常" in p for p in tg.posts)

    # Once delivery exceeds 15 min, overdue alert fires (chat is failing, tg is healthy)
    worker.tick_once(now=1901.0)
    assert any("转发异常" in p and "15 分钟" in p for p in tg.posts)

    # Recovery of storage & delivery emits clear messages
    worker.update_storage_usage("ME", 5, 23)
    chat.fail = False
    worker.tick_once(now=2500.0)
    assert any("存储空间已恢复" in p for p in tg.posts)
    assert any("积压的短信已送达" in p for p in tg.posts)
    store.close()


def test_delivery_worker_heartbeat_ping(monkeypatch):
    import urllib.request

    hits: List[str] = []

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, n=-1):
            return b"ok"

    def _fake_urlopen(url, timeout=10):
        hits.append(url)
        return _FakeResp()

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)

    store = Store(":memory:")
    chat = _FakeNoticeChannel(fail=True)
    cfg = Config(heartbeat_url="https://hc.example/ping/abc", heartbeat_interval=300.0)
    worker = DeliveryWorker(store, chat=chat, cfg=cfg)

    # Modem not yet ok -> no ping
    worker.tick_once(now=1000.0)
    assert hits == []

    # Modem ok -> ping fires
    worker.note_modem_ok(now=1000.0)
    worker.tick_once(now=1000.0)
    assert hits == ["https://hc.example/ping/abc"]

    # Within interval -> no ping
    worker.tick_once(now=1200.0)
    assert len(hits) == 1

    # Stale modem OK (no refresh for >120s) -> heartbeat suppressed!
    worker.tick_once(now=1300.0)
    assert len(hits) == 1

    # Fresh modem OK + past interval -> ping fires again
    worker.note_modem_ok(now=1300.0)
    worker.tick_once(now=1300.0)
    assert len(hits) == 2

    # Overdue pending SMS suppresses heartbeat
    from smsgw.pdu import decode
    pdu = deliver_pdu("+14155550199", "Stuck SMS")
    store.add(pdu, decode(pdu), notify=True, now=1000.0)
    worker.note_modem_ok(now=2000.0)
    worker.tick_once(now=2000.0)
    assert len(hits) == 2
    store.close()


def test_delivery_worker_does_not_clear_storage_alert_before_first_reading():
    store = Store(":memory:")
    tg = _FakeNoticeChannel(fail=False)
    worker = DeliveryWorker(store, telegram=tg, cfg=Config())
    store.set_meta("storage_alert_at", "1000.0")
    store.set_meta("storage_alert_at_seen", "1000.0")

    # Empty _storage_usage after restart must NOT falsely clear persisted storage alert
    worker.tick_once(now=1100.0)
    assert store.get_meta("storage_alert_at") == "1000.0"
    assert tg.posts == []

    # Partial reading (ME healthy, previously alerted SM still unread) must NOT clear alert
    store.set_meta("storage_alert_storages", "SM")
    worker.update_storage_usage("ME", 2, 23)
    worker.tick_once(now=1105.0)
    assert store.get_meta("storage_alert_at") == "1000.0"
    assert tg.posts == []

    # Real low-usage reading for alerted SM clears the alert and tracked storages
    worker.update_storage_usage("SM", 5, 50)
    worker.tick_once(now=1110.0)
    assert store.get_meta("storage_alert_at") is None
    assert store.get_meta("storage_alert_storages") is None
    assert any("恢复" in p for p in tg.posts)
    store.close()

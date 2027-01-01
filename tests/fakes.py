"""Test doubles: a fake modem (Transport) and a fake Synology Chat webhook."""
import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer


class FakeModem:
    def __init__(self):
        self.storages = {"ME": [], "SM": []}
        self.cur = "ME"
        self.sim = "READY"
        self.sent = []          # every command received
        self._out = []
        self.closed = False
        self.capacity = 50
        self.usage_supported = True
        self.delete_error = False

    def add(self, storage, pdu):
        """Store like a real modem: first free slot, and a full storage refuses the message."""
        slots = self.storages[storage]
        for i, p in enumerate(slots):
            if p is None:
                slots[i] = pdu
                return True
        if len(slots) >= self.capacity:
            return False
        slots.append(pdu)
        return True

    def delete(self, index, storage=None):
        self.storages[storage or self.cur][index] = None

    def write(self, data):
        cmd = data.decode().strip()
        self.sent.append(cmd)
        r = "OK"
        if cmd == "AT+CPIN?":
            r = f"+CPIN: {self.sim}\r\n\r\nOK"
        elif cmd == "AT+CPMS?":
            used = sum(p is not None for p in self.storages[self.cur])
            t = f'"{self.cur}",{used},{self.capacity}'
            r = f"+CPMS: {t},{t},{t}\r\n\r\nOK" if self.usage_supported else "+CMS ERROR: 500"
        elif cmd.startswith("AT+CPMS="):
            s = cmd.split('"')[1]
            if s not in self.storages:
                r = "+CMS ERROR: 302"
            else:
                self.cur = s
        elif cmd == "AT+CMGL=4":
            parts = []
            for i, p in enumerate(self.storages[self.cur]):
                if p is not None:
                    parts.append(f"+CMGL: {i},1,,{len(p)//2-8}\r\n{p}")
            r = ("\r\n".join(parts) + "\r\n\r\nOK") if parts else "OK"
        elif cmd.startswith("AT+CMGD="):
            index = int(cmd.split("=")[1])
            slots = self.storages[self.cur]
            if self.delete_error or index >= len(slots) or slots[index] is None:
                r = "+CMS ERROR: 321"
            else:
                slots[index] = None
        self._out.append((r + "\r\n").encode())

    def read(self, timeout_ms):
        return self._out.pop(0) if self._out else b""

    def close(self):
        self.closed = True


class FakeChat:
    """Local HTTP server that mimics the Synology Chat incoming webhook."""

    def __init__(self, fail=0, reject=False):
        self.messages = []
        self.fail = fail        # next N requests -> HTTP 500
        self.reject = reject    # reply {"success": false}
        self.reject_next = 0    # next N requests -> {"success": false} with reject_code
        self.reject_code = 117
        self.flaky_every = 0    # every Nth request -> HTTP 500
        self.requests = 0
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers["Content-Length"])
                form = urllib.parse.parse_qs(self.rfile.read(n).decode())
                outer.requests += 1
                if outer.flaky_every and outer.requests % outer.flaky_every == 0:
                    self.send_response(500); self.end_headers(); return
                if outer.fail > 0:
                    outer.fail -= 1
                    self.send_response(500); self.end_headers(); return
                if outer.reject_next > 0:
                    outer.reject_next -= 1
                    body = json.dumps({"success": False, "error": {"code": outer.reject_code}}).encode()
                    self.send_response(200); self.end_headers(); self.wfile.write(body); return
                outer.messages.append(json.loads(form["payload"][0])["text"])
                body = json.dumps({"success": not outer.reject}).encode()
                self.send_response(200); self.end_headers(); self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        self.url = (f"http://127.0.0.1:{self.srv.server_port}/webapi/entry.cgi?"
                    "api=SYNO.Chat.External&method=incoming&version=2&token=SECRETTOKEN")
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()


class FakeTelegram:
    """Local HTTP server that mimics the Telegram Bot API (sendMessage, getUpdates)."""

    TOKEN = "123456789:" + "A" * 35
    CHAT = "424242"

    def __init__(self, fail=0, reject=False, updates=None):
        self.messages = []      # (title-less) full text sent
        self.bodies = []
        self.paths = []
        self.fail = fail
        self.reject = reject
        self.updates = updates or []
        self.status = 500       # HTTP status used for "fail"
        self.flaky_every = 0    # every Nth request -> HTTP 500
        self.requests = 0
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers["Content-Length"])
                form = {k: v[0] for k, v in urllib.parse.parse_qs(self.rfile.read(n).decode()).items()}
                outer.paths.append(self.path)
                outer.requests += 1
                if outer.flaky_every and outer.requests % outer.flaky_every == 0:
                    self.send_response(500); self.end_headers(); return
                if outer.fail > 0:
                    outer.fail -= 1
                    self.send_response(outer.status); self.end_headers(); return
                if self.path.endswith("/getUpdates"):
                    body = {"ok": True, "result": outer.updates}
                else:
                    outer.bodies.append(form)
                    outer.messages.append(form["text"])
                    body = {"ok": not outer.reject}
                self.send_response(200); self.end_headers(); self.wfile.write(json.dumps(body).encode())

            def log_message(self, *a):
                pass

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_port}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()


class FakePhoneController:
    """In-memory test double for PhoneController (never shipped in smsgw/)."""

    def __init__(
        self,
        store,
        on_event=None,
        on_audio_rx=None,
        modem_id="default",
        port_path="",
        label="",
        phone_number="",
        operator="Test Carrier",
        band="B66",
        rsrp=-86,
    ):
        import math
        import queue
        import struct
        import time as _time
        from smsgw.voice import CallState, ModemStatus

        self._math = math
        self._queue = queue
        self._struct = struct
        self._time = _time
        self.store = store
        self.modem_id = modem_id
        self.port_path = port_path
        self._on_event = on_event or (lambda _t, _d: None)
        self._on_audio_rx = on_audio_rx or (lambda _b: None)
        self._lock = threading.RLock()
        self.call = CallState(modem_id=modem_id)
        self.status = ModemStatus(
            connected=True,
            id=modem_id,
            label=label,
            phone_number=phone_number,
            port_path=port_path,
            sim_ready=True,
            reg_state="roaming",
            operator=operator,
            rat="4G LTE",
            duplex="FDD",
            band=band,
            volte=True,
            csq=24,
            rssi_dbm=rsrp + 21,
            rsrp=rsrp,
            rsrq=-9,
            storage={"ME": [2, 23], "SM": [0, 50]},
            channels={"chat": True, "telegram": True},
        )
        self._seed_signal_history()
        self._audio_stop = threading.Event()
        self._audio_thread = None
        self._echo_buf = queue.Queue(maxsize=40)
        self._dial_timer = None
        self.dtmf_log = []
        self.debug_actions_log = []

    def _seed_signal_history(self):
        if self.store.list_signal_history(hours=24, modem_id=self.modem_id):
            return
        now = self._time.time()
        base = self.status.rsrp if self.status.rsrp is not None else -86
        for i in range(96, 0, -1):
            ts = now - i * 900.0
            wave = self._math.sin(i * 0.25) * 4.0 + self._math.cos(i * 0.7) * 2.2
            rsrp = int(round(base + wave))
            self.store.record_signal(
                rssi_dbm=rsrp + 18,
                rsrp=rsrp,
                rsrq=-9,
                band=self.status.band or "B66",
                rat="4G LTE",
                now=ts,
                modem_id=self.modem_id,
            )

    def reconnect_usb(self, force=False):
        return self.get_state()

    def start(self):
        pass

    def stop(self):
        self._stop_audio()
        if self._dial_timer:
            self._dial_timer.cancel()

    def _emit(self, event_type, payload):
        try:
            self._on_event(event_type, payload)
        except Exception:  # noqa: BLE001
            pass

    def get_state(self):
        with self._lock:
            return {"modem": self.status.to_dict(), "call": self.call.to_dict()}

    def get_health(self):
        st = self.get_state()
        return {
            "ok": True,
            "modem_connected": True,
            "loop_alive": True,
            "call_state": st["call"]["state"],
            "audio_active": st["call"]["audio_active"],
            "pending_outbox": self.store.pending_count(),
            "reconnects": 0,
            "pcm_dropped_tx": 0,
        }

    def debug_at(self, cmd):
        from smsgw.voice import _DEBUG_READONLY_AT
        from smsgw.atguard import ForbiddenCommand

        if any(ch in cmd for ch in "\r\n\x00\x1a\x1b"):
            raise ForbiddenCommand("control characters are not allowed in AT commands")
        norm = cmd.strip()
        if norm not in _DEBUG_READONLY_AT:
            raise ForbiddenCommand(f"AT command not allowed in debug read-only mode: {norm.split('=')[0][:24]}")
        canned = {
            "AT": ["OK"],
            "ATI": ["Quectel", "EG25-G", "Revision: TEST"],
            "AT+CPIN?": ["+CPIN: READY"],
            "AT+CSQ": ["+CSQ: 24,99"],
            "AT+CREG?": ["+CREG: 0,5"],
            "AT+CEREG?": ["+CEREG: 0,5"],
            "AT+COPS?": ['+COPS: 0,0,"Test Carrier",7'],
            'AT+QCFG="ims"': ['+QCFG: "ims",1,1'],
            'AT+QENG="servingcell"': ['+QENG: "servingcell","NOCONN","LTE","FDD",310,260,1A2B,10,66986,66,3,3,12,-86,-9,-65,12'],
            "AT+CLCC": [],
            "AT+CPMS?": ['+CPMS: "ME",2,23,"SM",0,50,"ME",2,23'],
            "AT+QAUDMOD?": ["+QAUDMOD: 0"],
        }
        return list(canned.get(norm, []))

    def debug_usb_info(self):
        return {
            "found": True,
            "vid": "2ca3",
            "pid": "4006",
            "interfaces": [
                {"number": 1, "class": 255, "endpoints": [{"address": "0x82", "dir": "IN"}, {"address": "0x01", "dir": "OUT"}]},
                {"number": 2, "class": 255, "endpoints": [{"address": "0x84", "dir": "IN"}, {"address": "0x02", "dir": "OUT"}]},
            ],
        }

    def debug_action(self, action):
        valid = {"poll_network", "poll_sms", "flush_outbox", "test_notify", "reconnect_usb"}
        if action not in valid:
            raise ValueError(f"unknown debug action: {action}")
        self.debug_actions_log.append(action)
        return {"ok": True, "action": action, "state": self.get_state()}

    def debug_snapshot(self):
        st = self.get_state()
        return {
            "modem": st["modem"],
            "call": st["call"],
            "health": self.get_health(),
            "recent_urcs": [],
            "delivery_channels": dict(self.status.channels),
            "storage_usage": dict(self.status.storage),
        }

    def _start_audio(self):
        self._audio_stop.clear()
        self.call.audio_active = True
        self._audio_thread = threading.Thread(target=self._sim_audio_loop, name="fake-pcm", daemon=True)
        self._audio_thread.start()

    def _stop_audio(self):
        self._audio_stop.set()
        if self._audio_thread and self._audio_thread.is_alive():
            self._audio_thread.join(timeout=1.0)
        self._audio_thread = None
        self.call.audio_active = False

    def _sim_audio_loop(self):
        from smsgw.voice import PCM_FRAME_BYTES, PCM_FRAME_SAMPLES, PCM_RATE

        phase = 0.0
        while not self._audio_stop.is_set():
            state = self.call.state
            if state in ("dialing", "alerting"):
                t_mod = self._time.monotonic() % 4.0
                amp = 4500 if t_mod < 1.2 else 0
                samples = []
                for _ in range(PCM_FRAME_SAMPLES):
                    val = int(amp * self._math.sin(phase))
                    phase += 2.0 * self._math.pi * 440.0 / PCM_RATE
                    samples.append(val)
                self._on_audio_rx(self._struct.pack(f"<{PCM_FRAME_SAMPLES}h", *samples))
                self._time.sleep(0.02)
            elif state == "active":
                try:
                    chunk = self._echo_buf.get(timeout=0.02)
                    self._on_audio_rx(chunk)
                except self._queue.Empty:
                    self._on_audio_rx(b"\x00" * PCM_FRAME_BYTES)
            else:
                break

    def push_audio_tx(self, pcm_bytes):
        if self.call.state == "active" and pcm_bytes:
            try:
                self._echo_buf.put_nowait(pcm_bytes)
            except self._queue.Full:
                pass

    def dial(self, number):
        from smsgw.pdu_submit import normalize_phone
        from smsgw.usbat import AtError
        from smsgw.voice import CallState

        cleaned = normalize_phone(number)
        with self._lock:
            if self.call.state != "idle":
                raise AtError(f"cannot dial while call state is {self.call.state}")
            now = self._time.time()
            call_id = self.store.start_call("out", cleaned, "dialing", now=now, modem_id=self.modem_id)
            self.call = CallState(state="dialing", direction="out", peer=cleaned, call_id=call_id, started_at=now, modem_id=self.modem_id)
            self._start_audio()
            state = self.call.to_dict()
        self._emit("call.state", state)
        self._emit("call.history", {"calls": self.store.list_calls(50)})

        def _auto_answer():
            with self._lock:
                if self.call.state == "dialing" and self.call.call_id == call_id:
                    now2 = self._time.time()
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

    def trigger_incoming_call(self, peer="+14155550199"):
        from smsgw.pdu_submit import normalize_phone
        from smsgw.usbat import AtError
        from smsgw.voice import CallState

        cleaned = normalize_phone(peer)
        with self._lock:
            if self.call.state != "idle":
                raise AtError("already in a call")
            now = self._time.time()
            call_id = self.store.start_call("in", cleaned, "ringing", now=now, modem_id=self.modem_id)
            self.call = CallState(state="ringing", direction="in", peer=cleaned, call_id=call_id, started_at=now, modem_id=self.modem_id)
            state = self.call.to_dict()
        self._emit("call.state", state)
        self._emit("call.history", {"modem_id": self.modem_id, "calls": self.store.list_calls(50, modem_id=self.modem_id)})
        return state

    def trigger_incoming_sms(self, peer="+14155550199", text="Test SMS: code 829401"):
        from smsgw.pdu_submit import normalize_phone

        cleaned = normalize_phone(peer)
        msg = self.store.add_incoming_sms_direct(cleaned, text, modem_id=self.modem_id)
        self._emit("sms.new", msg)
        return msg

    def answer(self):
        from smsgw.usbat import AtError

        with self._lock:
            if self.call.state != "ringing":
                raise AtError("no incoming call to answer")
            now = self._time.time()
            self.call.state = "active"
            self.call.answered_at = now
            if self.call.call_id is not None:
                self.store.mark_call_answered(self.call.call_id, now=now)
            self._start_audio()
            state = self.call.to_dict()
        self._emit("call.state", state)
        return state

    def hangup(self):
        from smsgw.voice import CallState

        if self._dial_timer:
            self._dial_timer.cancel()
        self._stop_audio()
        with self._lock:
            if self.call.call_id is not None:
                st = "missed" if (self.call.direction == "in" and self.call.answered_at is None) else "ended"
                self.store.end_call(self.call.call_id, status=st)
            self.call = CallState(modem_id=self.modem_id)
            state = self.call.to_dict()
        self._emit("call.state", state)
        self._emit("call.history", {"modem_id": self.modem_id, "calls": self.store.list_calls(50, modem_id=self.modem_id)})
        return state

    def send_dtmf(self, digit):
        from smsgw.usbat import AtError
        from smsgw.voice import _DTMF_RE

        d = digit.strip().upper()
        if not _DTMF_RE.match(d):
            raise ValueError(f"invalid DTMF digit: {digit!r}")
        with self._lock:
            if self.call.state not in ("active", "dialing", "alerting"):
                raise AtError("no active call for DTMF")
            self.dtmf_log.append(d)

    def send_sms(self, destination, text):
        from smsgw.pdu_submit import encode_submit, normalize_phone
        from smsgw.voice import MAX_SMS_SEGMENTS

        cleaned = normalize_phone(destination)
        if not text:
            raise ValueError("SMS text cannot be empty")
        pdus = encode_submit(cleaned, text)
        if len(pdus) > MAX_SMS_SEGMENTS:
            raise ValueError(f"SMS too long ({len(pdus)} segments, max {MAX_SMS_SEGMENTS})")
        msg = self.store.add_outgoing_sms(cleaned, text, status="sent", modem_id=self.modem_id)
        self._emit("sms.new", msg)
        return msg

"""Tests for Remote Phone voice control, SMS-SUBMIT PDU encoding, Root CA TLS, and Web/WS server."""

from __future__ import annotations

import asyncio
import json

import pytest
from aiohttp.test_utils import TestClient, TestServer
from cryptography import x509

from smsgw import atguard
from smsgw.pdu import PduError
from smsgw.pdu_submit import encode_submit, normalize_phone, segment_info
from smsgw.store import Store
from smsgw.usbat import AtChannel
from smsgw.web_server import COOKIE_NAME, RemotePhoneWebServer, ensure_tls_cert
from tests.fakes import FakePhoneController


# --- 1. AT Guard security tests ---
def test_atguard_default_blocks_voice_and_send():
    for cmd in ("ATD+14155550199;", "ATA", "ATH", "AT+CHUP", 'AT+VTS="1"', "AT+QPCMV=1,2", "AT+CMGS=23"):
        with pytest.raises(atguard.ForbiddenCommand):
            atguard.check(cmd)


def test_atguard_voice_and_send_allowlist():
    for cmd in (
        "AT+CLIP=1",
        "AT+CLCC",
        "ATD+8613800138000;",
        "ATD10086;",
        "ATA",
        "AT+CHUP",
        'AT+VTS="5"',
        'AT+VTS="#"',
        "AT+QPCMV=1,2",
        "AT+QPCMV=0",
    ):
        assert atguard.check(cmd, allow_voice=True) == cmd
    assert atguard.check("AT+CMGS=28", allow_send_sms=True) == "AT+CMGS=28"

    for bad in (
        "ATD+123;+CFUN=0",
        "ATD123",
        'AT+QCFG="usbcfg",1,2',
        "AT+CMGD=1,4",
        'AT+CSIM=10,"00A4"',
        'AT+QESIM="list"',
        "AT+CMGS=12\r\nAT+CFUN=0",
    ):
        with pytest.raises(atguard.ForbiddenCommand):
            atguard.check(bad, allow_delete=True, allow_voice=True, allow_send_sms=True)


# --- 2. SMS-SUBMIT PDU encoder tests ---
def test_pdu_submit_gsm7_single_and_concat():
    parts = encode_submit("+14155550199", "Hello NAS!")
    assert len(parts) == 1
    tpdu_len, pdu_hex = parts[0]
    assert pdu_hex.startswith("001100")
    assert tpdu_len == (len(pdu_hex) // 2) - 1

    long_ascii = "A" * 200
    parts_long = encode_submit("10086", long_ascii, ref=0x42)
    assert len(parts_long) == 2
    assert parts_long[0][1].startswith("005100")
    assert segment_info(long_ascii)["segments"] == 2
    assert segment_info(long_ascii)["encoding"] == "GSM-7"


def test_pdu_submit_ucs2_chinese_single_and_concat():
    parts = encode_submit("+8613800138000", "你好，群晖远程电话！")
    assert len(parts) == 1
    tpdu_len, pdu_hex = parts[0]
    assert tpdu_len == (len(pdu_hex) // 2) - 1
    assert "4F60597D" in pdu_hex

    long_cn = "中" * 90
    parts_long = encode_submit("+8613800138000", long_cn, ref=0x11)
    assert len(parts_long) == 2
    assert segment_info(long_cn)["encoding"] == "UCS-2"
    assert segment_info(long_cn)["segments"] == 2


def test_normalize_phone_validation():
    assert normalize_phone("+1 (415) 555-0199") == "+14155550199"
    assert normalize_phone("10086") == "10086"
    with pytest.raises(PduError):
        normalize_phone("not-a-number")


# --- 3. AtChannel.send_sms_pdu test ---
class _FakeCmgsTransport:
    def __init__(self):
        self.writes = []
        self._resp = []

    def write(self, data: bytes) -> None:
        self.writes.append(data)
        if data.startswith(b"AT+CMGS="):
            self._resp.append(b"\r\n> ")
        elif data.endswith(b"\x1a"):
            self._resp.append(b"\r\n+CMGS: 77\r\n\r\nOK\r\n")

    def read(self, timeout_ms: int) -> bytes:
        return self._resp.pop(0) if self._resp else b""

    def close(self) -> None:
        pass


def test_at_channel_send_sms_pdu():
    tr = _FakeCmgsTransport()
    at = AtChannel(tr, allow_send_sms=True)
    tpdu_len, pdu_hex = encode_submit("10086", "hi")[0]
    mr = at.send_sms_pdu(tpdu_len, pdu_hex)
    assert mr == "77"
    assert tr.writes[0] == f"AT+CMGS={tpdu_len}\r".encode()
    assert tr.writes[1] == pdu_hex.encode() + b"\x1a"


# --- 4. Local Root CA + CA-signed Leaf TLS certificate ---
def test_ensure_tls_cert_with_root_ca(tmp_path):
    cert_p, key_p, ca_p = ensure_tls_cert(str(tmp_path / "tls"), extra_ips=["192.0.2.10", "nas.example.local"])
    ca = x509.load_pem_x509_certificate((tmp_path / "tls" / "ca.crt").read_bytes())
    leaf = x509.load_pem_x509_certificate((tmp_path / "tls" / "cert.pem").read_bytes())

    assert ca.extensions.get_extension_for_class(x509.BasicConstraints).value.ca is True
    assert leaf.extensions.get_extension_for_class(x509.BasicConstraints).value.ca is False
    assert leaf.issuer == ca.subject

    san = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    ips = {str(ip) for ip in san.get_values_for_type(x509.IPAddress)}
    dns = {d.lower() for d in san.get_values_for_type(x509.DNSName)}
    assert "192.0.2.10" in ips
    assert "nas.example.local" in dns
    assert "localhost" in dns

    # Reuses valid leaf when SANs match
    assert ensure_tls_cert(str(tmp_path / "tls"), extra_ips=["192.0.2.10", "nas.example.local"]) == (cert_p, key_p, ca_p)

    # Replacing Root CA with a new key (same subject) must re-issue the leaf cert!
    old_leaf_serial = leaf.serial_number
    (tmp_path / "tls" / "ca.crt").unlink()
    (tmp_path / "tls" / "ca.key").unlink()
    ensure_tls_cert(str(tmp_path / "tls"), extra_ips=["192.0.2.10", "nas.example.local"])
    new_leaf = x509.load_pem_x509_certificate((tmp_path / "tls" / "cert.pem").read_bytes())
    assert new_leaf.serial_number != old_leaf_serial


def test_random_token_show_and_rotate(tmp_path, monkeypatch, capsys):
    from smsgw import phone_main

    db_path = tmp_path / "phone.db"
    monkeypatch.delenv("WEB_TOKEN", raising=False)
    monkeypatch.setenv("WEB_TOKEN_FILE", str(tmp_path / "missing_secret"))
    monkeypatch.setenv("DB_PATH", str(db_path))

    assert phone_main.main(["--show-token"]) == 0
    tok1 = capsys.readouterr().out.strip()
    assert len(tok1) >= 24

    # Calling --show-token again returns the same persisted token
    assert phone_main.main(["--show-token"]) == 0
    assert capsys.readouterr().out.strip() == tok1

    # Rotating produces a fresh distinct random token
    assert phone_main.main(["--rotate-token"]) == 0
    tok2 = capsys.readouterr().out.strip()
    assert len(tok2) >= 24
    assert tok2 != tok1

    # Rotating must refuse when WEB_TOKEN override is active
    monkeypatch.setenv("WEB_TOKEN", "external-override")
    assert phone_main.main(["--rotate-token"]) == 1
    assert "WEB_TOKEN" in capsys.readouterr().err

    # Confirm default _parse_sans contains no hardcoded personal hostnames
    from smsgw.web_server import _parse_sans
    _sans, canonical = _parse_sans(None)
    assert canonical == {"localhost", "127.0.0.1"}


# --- 5. Full Web + Auth + Security + Byte-Exact Audio WS integration tests ---
def test_remote_phone_web_end_to_end(tmp_path):
    async def _run():
        _cert, _key, ca_p = ensure_tls_cert(str(tmp_path / "tls"), extra_ips=["192.0.2.10"])
        store = Store(":memory:")
        srv_box = {}
        ctrl = FakePhoneController(
            store,
            on_event=lambda t, d: srv_box["srv"].on_modem_event(t, d),
            on_audio_rx=lambda b: srv_box["srv"].on_modem_audio_rx(b),
        )
        srv = RemotePhoneWebServer(store, ctrl, token="secret-test-token", ca_cert_path=ca_p)
        srv_box["srv"] = srv
        srv.attach_loop(asyncio.get_running_loop())

        async with TestClient(TestServer(srv.app)) as client:
            # 1. Public CA cert download works for trusting HTTPS
            r = await client.get("/ca.crt")
            assert r.status == 200
            assert b"BEGIN CERTIFICATE" in await r.read()

            # 2. Health endpoint
            r = await client.get("/api/health")
            assert r.status == 200
            assert (await r.json())["ok"] is True

            # 3. Unauthenticated blocked & malformed JSON returns 400 (never 500)
            r = await client.get("/api/status")
            assert r.status == 401
            r = await client.post("/api/login", data="not-json", headers={"Content-Type": "application/json"})
            assert r.status == 400

            # 4. Login issues revocable session cookie (NOT the master token)
            r = await client.post("/api/login", json={"token": "secret-test-token"})
            assert r.status == 200
            cookie_val = r.cookies[COOKIE_NAME].value
            assert cookie_val != "secret-test-token"

            # 5. Cross-origin WS rejected
            with pytest.raises(Exception):
                await client.ws_connect("/ws/events", headers={"Origin": "https://evil.example"})

            # 6. SMS send + incoming SMS (direct via fake controller; /api/sim/incoming removed)
            r = await client.post("/api/sms/send", json={"to": "+14155550199", "text": "测试发短信"})
            assert r.status == 200
            ctrl.trigger_incoming_sms("+14155550199", "收到回复")
            r = await client.get("/api/messages?peer=%2B14155550199")
            msgs = (await r.json())["messages"]
            assert len(msgs) == 2

            # Verify removed simulator endpoint is gone (404)
            r = await client.post("/api/sim/incoming", json={"kind": "sms", "peer": "+14155550199", "text": "x"})
            assert r.status == 404

            # 7. Incoming call -> answer -> DTMF -> byte-exact audio loopback + single audio owner
            ws_ev = await client.ws_connect("/ws/events")
            init_ev = json.loads(await ws_ev.receive_str())
            assert init_ev["type"] == "status"

            ctrl.trigger_incoming_call("+8613800138000")
            r = await client.post("/api/call/answer")
            assert r.status == 200
            assert (await r.json())["call"]["state"] == "active"

            r = await client.post("/api/call/dtmf", json={"digit": "1"})
            assert r.status == 200
            assert ctrl.dtmf_log == ["1"]

            ws_aud1 = await client.ws_connect("/ws/audio")
            # Second audio client cleanly takes over ownership from ws_aud1
            ws_aud2 = await client.ws_connect("/ws/audio")
            closed_msg = await asyncio.wait_for(ws_aud1.receive(), timeout=2.0)
            assert closed_msg.data == 4001 or ws_aud1.closed

            # Byte-exact PCM echo verification (not satisfied by silence!)
            payload = bytes([(i * 13) & 0xFF for i in range(320)])
            await ws_aud2.send_bytes(payload)
            matched = False
            deadline = asyncio.get_running_loop().time() + 2.0
            while asyncio.get_running_loop().time() < deadline:
                got = await asyncio.wait_for(ws_aud2.receive_bytes(), timeout=1.0)
                if got == payload:
                    matched = True
                    break
            assert matched, "expected exact echoed PCM frame, only received silence"
            await ws_aud2.close()

            r = await client.post("/api/call/hangup")
            assert r.status == 200
            assert (await r.json())["call"]["state"] == "idle"

            # 8. Logout revokes session and closes active WebSockets
            r = await client.post("/api/logout")
            assert r.status == 200
            r = await client.get("/api/status")
            assert r.status == 401
            await ws_ev.close()

        ctrl.stop()
        store.close()

    asyncio.run(_run())

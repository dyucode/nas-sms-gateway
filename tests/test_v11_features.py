"""Tests for v1.1 features: OTP extraction, LTE servingcell parsing, contacts,
signal history, message search, logs, reconnect API, and SVG icon.
"""

from __future__ import annotations

import asyncio
import logging

import pytest
from aiohttp.test_utils import TestClient, TestServer

from smsgw import atguard
from smsgw.main import Config
from smsgw.otp import extract_otp
from smsgw.store import Store
from smsgw.voice import PhoneController, RecentLogBuffer, parse_servingcell
from smsgw.web_server import RemotePhoneWebServer
from tests.fakes import FakePhoneController


def test_atguard_allows_servingcell_only_in_voice_mode():
    with pytest.raises(atguard.ForbiddenCommand):
        atguard.check('AT+QENG="servingcell"')
    assert atguard.check('AT+QENG="servingcell"', allow_voice=True) == 'AT+QENG="servingcell"'


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("【招商银行】您的验证码是 648291，5 分钟内有效。", {"code": "648291", "source": "招商银行"}),
        ("【台新銀行】驗證碼 519204", {"code": "519204", "source": "台新銀行"}),
        ("「楽天」認証コードは 882190 です", {"code": "882190", "source": "楽天"}),
        ("Tu código de verificación es 441209", {"code": "441209", "source": ""}),
        ("Ihr Bestätigungscode ist 739102", {"code": "739102", "source": ""}),
        ("Votre code de vérification est 612048", {"code": "612048", "source": ""}),
        ("Your verification code is 492018. Do not share it.", {"code": "492018", "source": ""}),
        ("[Acme] 8319 is your one-time passcode.", {"code": "8319", "source": "Acme"}),
        ("登录动态密码: 12345678", {"code": "12345678", "source": ""}),
        ("您的消费金额为 $1234.56，时间 2026年12月。", None),
        ("晚上七点一起吃饭，电话 13800138000。", None),
        ("", None),
    ],
)
def test_extract_otp(text, expected):
    assert extract_otp(text) == expected


def test_parse_servingcell_lte_fdd_and_tdd():
    fdd_lines = [
        '+QENG: "servingcell","NOCONN","LTE","FDD",310,260,1A2B3C4,123,66986,66,3,3,1234,-89,-10,-61,15',
    ]
    res = parse_servingcell(fdd_lines)
    assert res == {"duplex": "FDD", "band": "B66", "rsrp": -89, "rsrq": -10}

    tdd_lines = [
        '+QENG: "servingcell","CONNECT","LTE","TDD",460,00,AABBCC,45,38950,40,5,5,5678,-95,-11,-66,12',
    ]
    assert parse_servingcell(tdd_lines) == {"duplex": "TDD", "band": "B40", "rsrp": -95, "rsrq": -11}

    # Non-LTE or malformed inputs gracefully return None
    assert parse_servingcell(['+QENG: "servingcell","SEARCH"']) is None
    assert parse_servingcell(['+QENG: "servingcell","NOCONN","WCDMA",...']) is None
    assert parse_servingcell([]) is None


def test_store_contacts_signal_search_and_stats():
    store = Store(":memory:")
    now = 1_700_000_000.0

    # Contacts CRUD
    c = store.upsert_contact("+14155550199", "备用手机", "主力卡", now=now)
    assert c["name"] == "备用手机"
    assert store.contacts_map() == {"+14155550199": "备用手机"}
    c2 = store.upsert_contact("+14155550199", "备用号", "更新备注", now=now + 1)
    assert c2["name"] == "备用号"
    assert len(store.list_contacts()) == 1
    assert store.delete_contact("+14155550199") is True
    assert store.delete_contact("+14155550199") is False

    # Signal history + pruning (>48h deleted)
    store.record_signal(rssi_dbm=-70, rsrp=-92, rsrq=-10, band="B66", rat="4G LTE", now=now - 50 * 3600)
    store.record_signal(rssi_dbm=-66, rsrp=-86, rsrq=-9, band="B66", rat="4G LTE", now=now - 600)
    store.record_signal(rssi_dbm=-64, rsrp=-84, rsrq=-8, band="B66", rat="4G LTE", now=now)
    hist = store.list_signal_history(hours=24, now=now)
    assert len(hist) == 2
    assert hist[-1]["rsrp"] == -84
    store.prune(retention_days=30, now=now)
    assert len(store.list_signal_history(hours=72, now=now)) == 2

    # Search & today's stats
    store.add_incoming_sms_direct("+14155550101", "您的验证码是 556677", now=now)
    store.add_outgoing_sms("+14155550102", "Hello world", now=now)
    cid = store.start_call("in", "+14155550101", "ringing", now=now)
    store.end_call(cid, status="missed", now=now + 5)

    assert len(store.search_messages("556677")) == 1
    assert len(store.search_messages("0102")) == 1
    stats = store.stats_today(now=now)
    assert stats["in_today"] == 1
    assert stats["out_today"] == 1
    assert stats["calls_today"] == 1
    store.close()


def test_v11_web_api_endpoints():
    async def _run():
        store = Store(":memory:")
        log_buf = RecentLogBuffer(maxlen=50)
        logger = logging.getLogger("smsgw.test_v11")
        logger.addHandler(log_buf)
        logger.setLevel(logging.INFO)
        logger.info("test v11 log entry")

        ctrl = FakePhoneController(store)
        srv = RemotePhoneWebServer(store, ctrl, token="tok-v11", log_buffer=log_buf)
        srv.attach_loop(asyncio.get_running_loop())

        async with TestClient(TestServer(srv.app)) as client:
            # Public PWA icon
            r = await client.get("/icon.svg")
            assert r.status == 200
            assert "image/svg+xml" in r.headers.get("Content-Type", "")

            # Protected endpoints require auth
            assert (await client.get("/api/overview")).status == 401
            assert (await client.get("/api/contacts")).status == 401
            assert (await client.get("/api/logs")).status == 401

            # Login
            r = await client.post("/api/login", json={"token": "tok-v11"})
            assert r.status == 200

            # Contacts upsert & verify enrichment
            r = await client.post("/api/contacts", json={"peer": "+14155550199", "name": "银行通知", "note": "OTP"})
            assert r.status == 200
            ctrl.trigger_incoming_sms("+14155550199", "【DemoBank】Your verification code is 778899.")

            # Overview returns latest OTP, seeded 24h signal history, stats, contacts
            r = await client.get("/api/overview")
            assert r.status == 200
            ov = await r.json()
            assert ov["latest_otp"]["code"] == "778899"
            assert ov["latest_otp"]["contact_name"] == "银行通知"
            assert len(ov["signal_history"]) >= 90
            assert ov["modem"]["band"] == "B66"
            assert ov["stats"]["in_today"] == 1

            # Search & inline OTP field
            r = await client.get("/api/messages/search?q=778899")
            assert r.status == 200
            found = (await r.json())["messages"]
            assert len(found) == 1
            assert found[0]["otp"]["code"] == "778899"

            # Logs & reconnect
            r = await client.get("/api/logs")
            assert r.status == 200
            logs = (await r.json())["logs"]
            assert any("test v11 log entry" in e["message"] for e in logs)

            r = await client.post("/api/modem/reconnect")
            assert r.status == 200
            assert (await r.json())["ok"] is True

            # Delete contact
            r = await client.delete("/api/contacts/%2B14155550199")
            assert r.status == 200
            assert (await r.json())["ok"] is True

        logger.removeHandler(log_buf)
        ctrl.stop()
        store.close()

    asyncio.run(_run())


class _ReadOnlyAtTransport:
    def __init__(self):
        self.sent = []
        self._out = []

    def write(self, data: bytes) -> None:
        cmd = data.decode().strip()
        self.sent.append(cmd)
        replies = {
            "ATE0": "OK",
            "AT+CMGF=0": "OK",
            "AT+CLIP=1": "OK",
            "AT+CRC=0": "OK",
            "AT+COLP=1": "OK",
            "AT+CLCC": "OK",
            "AT": "OK",
            "ATI": "Quectel\r\nEG25-G\r\n\r\nOK",
            "AT+CPIN?": "+CPIN: READY\r\n\r\nOK",
            "AT+CSQ": "+CSQ: 22,99\r\n\r\nOK",
            "AT+CREG?": "+CREG: 0,5\r\n\r\nOK",
            "AT+CEREG?": "+CEREG: 0,5\r\n\r\nOK",
            "AT+COPS?": '+COPS: 0,0,"DemoNet",7\r\n\r\nOK',
            'AT+QCFG="ims"': '+QCFG: "ims",1,1\r\n\r\nOK',
            'AT+QENG="servingcell"': '+QENG: "servingcell","NOCONN","LTE","FDD",310,260,1A,2,1,66,3,3,1,-88,-9,-63,12\r\n\r\nOK',
            "AT+CPMS?": '+CPMS: "ME",1,23,"SM",0,50,"ME",1,23\r\n\r\nOK',
            "AT+QAUDMOD?": "+QAUDMOD: 0\r\n\r\nOK",
        }
        self._out.append((replies.get(cmd, "OK") + "\r\n").encode())

    def read(self, timeout_ms: int) -> bytes:
        return self._out.pop(0) if self._out else b""

    def close(self) -> None:
        pass


def test_phone_controller_debug_at_allowlist():
    store = Store(":memory:")
    tr = _ReadOnlyAtTransport()
    ctrl = PhoneController(Config(db_path=":memory:"), store, transport_factory=lambda: tr)

    assert "Quectel" in ctrl.debug_at("ATI")
    assert "+CSQ: 22,99" in ctrl.debug_at("AT+CSQ")
    assert any("DemoNet" in l for l in ctrl.debug_at("AT+COPS?"))
    assert any("+CPIN: READY" in l for l in ctrl.debug_at("AT+CPIN?"))
    assert any("+CREG:" in l for l in ctrl.debug_at("AT+CREG?"))
    assert any("+CEREG:" in l for l in ctrl.debug_at("AT+CEREG?"))
    assert any("+QCFG:" in l for l in ctrl.debug_at('AT+QCFG="ims"'))
    assert any("+QENG:" in l for l in ctrl.debug_at('AT+QENG="servingcell"'))
    assert ctrl.debug_at("AT+CLCC") == []
    assert any("+CPMS:" in l for l in ctrl.debug_at("AT+CPMS?"))
    assert any("+QAUDMOD:" in l for l in ctrl.debug_at("AT+QAUDMOD?"))

    for bad in (
        "ATD+14155550199;",
        "ATA",
        "ATH",
        "AT+CHUP",
        "AT+CMGS=20",
        "AT+CMGD=1",
        "AT+CMGD=1,4",
        'AT+VTS="1"',
        "AT+QPCMV=1,2",
        "AT+CFUN=1,1",
        "AT\r\nATD10086;",
    ):
        with pytest.raises(atguard.ForbiddenCommand):
            ctrl.debug_at(bad)

    assert all(not c.startswith(("ATD", "ATA", "ATH", "AT+CHUP", "AT+CMGS", "AT+CMGD", "AT+VTS", "AT+QPCMV")) for c in tr.sent)
    store.close()


def test_debug_mode_api_endpoints():
    async def _run():
        import json

        store = Store(":memory:")
        log_buf = RecentLogBuffer(maxlen=50)
        logger = logging.getLogger("smsgw")
        old_level = logger.level
        logger.addHandler(log_buf)

        ctrl = FakePhoneController(store)
        ctrl.trigger_incoming_sms("+14155550199", "SUPER-SECRET-SMS-PLAINTEXT 123456")
        srv = RemotePhoneWebServer(store, ctrl, token="tok-debug-secret", log_buffer=log_buf, debug_mode=False)
        srv.attach_loop(asyncio.get_running_loop())

        async with TestClient(TestServer(srv.app)) as client:
            assert (await client.post("/api/login", json={"token": "tok-debug-secret"})).status == 200

            # When DEBUG mode is off, all /api/debug/* endpoints (except toggle) return 403
            assert (await client.post("/api/debug/at", json={"cmd": "ATI"})).status == 403
            assert (await client.get("/api/debug/usb")).status == 403
            assert (await client.post("/api/debug/action", json={"action": "poll_network"})).status == 403
            assert (await client.get("/api/debug/snapshot")).status == 403
            assert (await client.post("/api/debug/logs/clear")).status == 403

            # Toggle DEBUG mode ON
            r = await client.post("/api/debug/toggle", json={"enabled": True})
            assert r.status == 200
            assert (await r.json())["debug_mode"] is True
            assert logger.level == logging.DEBUG
            assert (await (await client.get("/api/overview")).json())["debug_mode"] is True

            # Read-only AT succeeds, mutating AT rejected
            r = await client.post("/api/debug/at", json={"cmd": "AT+CSQ"})
            assert r.status == 200
            assert any("+CSQ:" in l for l in (await r.json())["lines"])
            assert (await client.post("/api/debug/at", json={"cmd": "ATD10086;"})).status == 400

            # USB info
            r = await client.get("/api/debug/usb")
            assert r.status == 200
            assert (await r.json())["usb"]["found"] is True

            # Debug action
            r = await client.post("/api/debug/action", json={"action": "poll_network"})
            assert r.status == 200
            assert ctrl.debug_actions_log == ["poll_network"]
            assert (await client.post("/api/debug/action", json={"action": "wipe_all"})).status == 400

            # Snapshot contains no secrets or SMS plaintext
            r = await client.get("/api/debug/snapshot")
            assert r.status == 200
            snap_text = json.dumps(await r.json())
            assert "tok-debug-secret" not in snap_text
            assert "SUPER-SECRET-SMS-PLAINTEXT" not in snap_text

            # Log level filtering & clearing
            logger.info("info-only-marker")
            logger.warning("warn-only-marker")
            r = await client.get("/api/logs?level=WARNING")
            assert r.status == 200
            w_logs = (await r.json())["logs"]
            assert any("warn-only-marker" in e["message"] for e in w_logs)
            assert not any("info-only-marker" in e["message"] for e in w_logs)

            assert (await client.post("/api/debug/logs/clear")).status == 200
            assert (await (await client.get("/api/logs")).json())["logs"] == []

            # Toggle DEBUG mode OFF restores INFO level & re-locks endpoints
            r = await client.post("/api/debug/toggle", json={"enabled": False})
            assert r.status == 200
            assert (await r.json())["debug_mode"] is False
            assert logger.level == logging.INFO
            assert (await client.get("/api/debug/snapshot")).status == 403

        logger.removeHandler(log_buf)
        logger.setLevel(old_level)
        ctrl.stop()
        store.close()

    asyncio.run(_run())


def test_backend_i18n_normalize_and_key_parity(monkeypatch):
    from smsgw import i18n

    # Key parity across all supported backend locales
    ref_keys = set(i18n._MESSAGES["en"].keys())
    for lang in i18n.SUPPORTED_LANGS:
        assert lang in i18n._MESSAGES
        keys = set(i18n._MESSAGES[lang].keys())
        assert keys == ref_keys, f"Backend i18n key mismatch for {lang}: {keys ^ ref_keys}"
        for k, v in i18n._MESSAGES[lang].items():
            assert isinstance(v, str) and v.strip(), f"Empty backend i18n string: {lang}.{k}"

    # Auto detection from LANG/LC_ALL
    monkeypatch.delenv("LC_ALL", raising=False)
    for env_val, expected in (
        ("en_US.UTF-8", "en"),
        ("zh_CN.UTF-8", "zh-CN"),
        ("zh_TW.UTF-8", "zh-TW"),
        ("zh_HK.UTF-8", "zh-TW"),
        ("ja_JP.UTF-8", "ja"),
        ("fr_FR.UTF-8", "en"),
    ):
        monkeypatch.setenv("LANG", env_val)
        assert i18n.normalize_lang("auto") == expected

    # Explicit overrides ignore env
    monkeypatch.setenv("LANG", "ja_JP.UTF-8")
    assert i18n.normalize_lang("zh-CN") == "zh-CN"
    assert i18n.normalize_lang("zh-TW") == "zh-TW"
    assert i18n.normalize_lang("en") == "en"
    assert i18n.normalize_lang("ja") == "ja"


def test_frontend_i18n_js_key_parity_and_nonempty():
    import json
    import re
    from pathlib import Path

    js_text = (Path(__file__).resolve().parent.parent / "smsgw" / "web" / "i18n.js").read_text(encoding="utf-8")
    m = re.search(r"const MESSAGES = (\{.*?\n\});", js_text, flags=re.DOTALL)
    assert m is not None, "Could not locate const MESSAGES = {...}; in smsgw/web/i18n.js"
    messages = json.loads(m.group(1))

    expected_langs = {"en", "zh-CN", "zh-TW", "ja"}
    assert set(messages.keys()) == expected_langs
    ref_keys = set(messages["en"].keys())
    assert len(ref_keys) > 100
    for lang in expected_langs:
        keys = set(messages[lang].keys())
        assert keys == ref_keys, f"Frontend i18n key mismatch for {lang}: missing={ref_keys - keys}, extra={keys - ref_keys}"
        for k, v in messages[lang].items():
            assert isinstance(v, str) and v.strip(), f"Empty frontend i18n string: {lang}.{k}"


def test_i18n_web_endpoint_and_delivery_worker_languages():
    from smsgw.voice import DeliveryWorker

    class _FakeChat:
        def __init__(self):
            self.posts = []

        def post(self, text):
            self.posts.append(text)

    async def _run():
        store = Store(":memory:")
        chat = _FakeChat()
        delivery = DeliveryWorker(store, chat=chat)
        ctrl = FakePhoneController(store)
        srv = RemotePhoneWebServer(store, ctrl, token="tok-i18n")
        srv.attach_loop(asyncio.get_running_loop())

        async with TestClient(TestServer(srv.app)) as client:
            # Static i18n.js served cleanly
            r = await client.get("/i18n.js")
            assert r.status == 200
            assert "javascript" in r.headers.get("Content-Type", "")

            assert (await client.post("/api/login", json={"token": "tok-i18n"})).status == 200

            # Validation rejects unknown lang
            assert (await client.post("/api/settings/lang", json={"notify_lang": "xx-BAD"})).status == 400

            # Switch to English and confirm DeliveryWorker sends English notice
            r = await client.post("/api/settings/lang", json={"notify_lang": "en"})
            assert r.status == 200
            data = await r.json()
            assert data["notify_lang"] == "en"
            assert data["notify_lang_effective"] == "en"
            assert (await (await client.get("/api/overview")).json())["notify_lang"] == "en"

            delivery.send_startup_notice("1.1.0", now=1000.0)
            assert "NAS Remote Phone started (v1.1.0)" in chat.posts[-1]

            # Switch to Japanese
            assert (await client.post("/api/settings/lang", json={"notify_lang": "ja"})).status == 200
            delivery.send_startup_notice("1.1.0", now=10000.0)
            assert "起動しました (v1.1.0)" in chat.posts[-1]

            # Switch to Traditional Chinese
            assert (await client.post("/api/settings/lang", json={"notify_lang": "zh-TW"})).status == 200
            delivery.send_startup_notice("1.1.0", now=20000.0)
            assert "已啟動 (v1.1.0)" in chat.posts[-1]

        ctrl.stop()
        store.close()

    asyncio.run(_run())


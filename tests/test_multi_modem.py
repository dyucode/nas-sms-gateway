"""Tests for Option A multi-modem/multi-SIM management & Codex v1.2 security fixes."""

from __future__ import annotations

import asyncio
import json

import pytest
from aiohttp.test_utils import TestClient, TestServer

from smsgw import atguard, phone_main
from smsgw.main import Config
from smsgw.modems import ModemManager
from smsgw.pdu import Sms
from smsgw.store import Store
from smsgw.voice import CallState, PhoneController
from smsgw.web_server import RemotePhoneWebServer
from tests.fakes import FakePhoneController


def test_atguard_allows_gsn_and_qccid_only_in_voice_mode():
    for cmd in ("AT+GSN", "AT+QCCID"):
        with pytest.raises(atguard.ForbiddenCommand):
            atguard.check(cmd)
        assert atguard.check(cmd, allow_voice=True) == cmd


def test_legacy_simulate_modem_refuses_to_start(monkeypatch):
    monkeypatch.setenv("SIMULATE_MODEM", "1")
    rc = asyncio.run(phone_main._serve())
    assert rc == 2


def test_store_multi_modem_isolation_and_metadata():
    store = Store(":memory:")
    now = 1_700_000_000.0

    # Metadata CRUD preserves label/phone when None is passed
    m = store.upsert_modem("usb-1-1", label="US Primary", phone_number="+14155550101", port_path="1-1", now=now)
    assert m["label"] == "US Primary"
    m2 = store.upsert_modem("usb-1-1", port_path="1-1.2", now=now + 1)
    assert m2["label"] == "US Primary"
    assert m2["phone_number"] == "+14155550101"
    assert m2["port_path"] == "1-1.2"

    # Same PDU on two distinct modems must NOT dedupe across modems
    pdu = "0000"
    sms = Sms(sender="+14155550199", timestamp="2026-01-01T00:00:00", text="Code 123456", concat=None)
    assert store.add(pdu, sms, modem_id="usb-1-1", now=now) is True
    assert store.add(pdu, sms, modem_id="usb-1-2", now=now) is True
    assert store.add(pdu, sms, modem_id="usb-1-2", now=now) is False

    # Backward compatibility: default modem hash is unchanged
    assert store.pdu_hash("AABB", modem_id="default") == store.pdu_hash("AABB")
    assert store.pdu_hash("AABB", modem_id="usb-1-2") != store.pdu_hash("AABB", modem_id="default")

    # Separate threads, calls, and signal history per modem
    assert len(store.list_threads()) == 2
    assert len(store.list_threads(modem_id="usb-1-1")) == 1
    c1 = store.start_call("out", "+14155550111", "dialing", modem_id="usb-1-1", now=now)
    c2 = store.start_call("in", "+14155550122", "ringing", modem_id="usb-1-2", now=now)
    assert len(store.list_calls(modem_id="usb-1-1")) == 1
    assert store.list_calls(modem_id="usb-1-2")[0]["id"] == c2
    assert c1 != c2

    store.record_signal(rssi_dbm=-60, rsrp=-82, rsrq=-8, band="B4", rat="4G LTE", modem_id="usb-1-1", now=now)
    store.record_signal(rssi_dbm=-75, rsrp=-98, rsrq=-12, band="B66", rat="4G LTE", modem_id="usb-1-2", now=now)
    assert len(store.list_signal_history(modem_id="usb-1-1", now=now)) == 1
    assert store.list_signal_history(modem_id="usb-1-2", now=now)[0]["band"] == "B66"

    # Search escapes SQL wildcards literally
    store.add_outgoing_sms("+14155550199", "Discount 50% off", modem_id="usb-1-1", now=now)
    assert len(store.search_messages("50%", modem_id="usb-1-1")) == 1
    assert len(store.search_messages("%", modem_id="usb-1-2")) == 0
    store.close()


def test_production_debug_snapshot_redacts_pii_and_raw_urcs():
    store = Store(":memory:")
    ctrl = PhoneController(Config(db_path=":memory:"), store)
    ctrl.call = CallState(
        state="ringing",
        direction="in",
        peer="+14155550199",
        call_id=1,
        started_at=100.0,
        modem_id="default",
    )
    ctrl.status.last_error = "USB error with secret +14155550199 token=XYZ"
    ctrl._publish_snapshot()
    ctrl._handle_urcs(['+CLIP: "+14155550199",145', "+CMTI: \"ME\",3", "WEIRD_RAW_SECRET_LINE"])

    snap = ctrl.debug_snapshot()
    raw = json.dumps(snap)
    assert "+14155550199" not in raw
    assert "token=XYZ" not in raw
    assert "WEIRD_RAW_SECRET_LINE" not in raw
    assert snap["call"]["peer"] == "[redacted]"
    kinds = [u["kind"] for u in snap["recent_urcs"]]
    assert "+CLIP" in kinds and "+CMTI" in kinds and "OTHER" in kinds
    store.close()


def test_modem_manager_routing_hotplug_and_web_api():
    async def _run():
        store = Store(":memory:")
        devices = [
            {"vid": "2ca3", "pid": "4006", "bus": 1, "address": 3, "port_path": "1-1"},
            {"vid": "2ca3", "pid": "4006", "bus": 1, "address": 4, "port_path": "1-2"},
        ]
        audio_seen = []

        def factory(modem_id, port_path, label, phone_number, on_event, on_audio_rx):
            return FakePhoneController(
                store,
                on_event=on_event,
                on_audio_rx=on_audio_rx,
                modem_id=modem_id,
                port_path=port_path,
                label=label or modem_id,
                phone_number=phone_number,
                operator="DemoNet A" if port_path == "1-1" else "DemoNet B",
                band="B4" if port_path == "1-1" else "B66",
            )

        mgr = ModemManager(
            Config(db_path=":memory:"),
            store,
            scanner=lambda _v, _p: list(devices),
            controller_factory=factory,
            on_audio_rx=lambda mid, b: audio_seen.append((mid, len(b))),
        )
        assert len(mgr.list_modems()) == 2
        ids = [m["id"] for m in mgr.list_modems()]
        m1, m2 = ids[0], ids[1]

        srv = RemotePhoneWebServer(store, mgr, token="tok-multi", debug_mode=True)
        srv.attach_loop(asyncio.get_running_loop())

        async with TestClient(TestServer(srv.app)) as client:
            # Public health stays minimal (no call state/error details)
            h = await (await client.get("/api/health")).json()
            assert h["ok"] is True
            assert h["modem_count"] == 2
            assert "call_state" not in h
            assert "last_error" not in h

            assert (await client.post("/api/login", json={"token": "tok-multi"})).status == 200

            # Rename lines via API
            r = await client.post(f"/api/modems/{m1}", json={"label": "Primary", "phone_number": "+14155550101"})
            assert r.status == 200
            r = await client.post(f"/api/modems/{m2}", json={"label": "Backup", "phone_number": "+14155550102"})
            assert r.status == 200

            # Send SMS through each modem and verify isolation
            assert (await client.post("/api/sms/send", json={"to": "+14155550199", "text": "from-m1", "modem_id": m1})).status == 200
            assert (await client.post("/api/sms/send", json={"to": "+14155550199", "text": "from-m2", "modem_id": m2})).status == 200

            ov1 = await (await client.get(f"/api/overview?modem_id={m1}")).json()
            assert len(ov1["modems"]) == 2
            assert ov1["modem"]["label"] == "Primary"

            # POST search keeps query out of URLs and filters by modem_id
            r = await client.post("/api/messages/search", json={"q": "from-m2", "modem_id": m2})
            assert r.status == 200
            found = (await r.json())["messages"]
            assert len(found) == 1 and found[0]["modem_id"] == m2

            # Dial on modem 2 specifically
            r = await client.post("/api/call/dial", json={"number": "+14155550199", "modem_id": m2})
            assert r.status == 200
            assert (await r.json())["call"]["modem_id"] == m2
            assert mgr.get_controller(m1).get_state()["call"]["state"] == "idle"
            assert mgr.get_controller(m2).get_state()["call"]["state"] == "dialing"
            assert (await client.post("/api/call/hangup", json={"modem_id": m2})).status == 200

            # Strict boolean validation on DEBUG toggle
            assert (await client.post("/api/debug/toggle", json={"enabled": "false"})).status == 400

            # Hot-plug a 3rd modem and trigger scan_modems debug action
            devices.append({"vid": "2ca3", "pid": "4006", "bus": 1, "address": 5, "port_path": "1-3"})
            r = await client.post("/api/debug/action", json={"action": "scan_modems"})
            assert r.status == 200
            assert (await r.json())["count"] == 3

            # Snapshot redacts and includes modems summary
            snap = (await (await client.get(f"/api/debug/snapshot?modem_id={m1}")).json())["snapshot"]
            assert len(snap["modems"]) == 3

            # Ambiguous chargeable ops / audio without modem_id are rejected when multiple modems exist
            assert (await client.post("/api/call/dial", json={"number": "+14155550199"})).status == 400
            assert (await client.post("/api/sms/send", json={"to": "+14155550199", "text": "hi"})).status == 400
            assert (await client.get("/ws/audio")).status == 400

        mgr.stop()

        # Restart with only modem 2 physically attached -> MUST keep its saved ID (never demote to 'default')
        mgr2 = ModemManager(
            Config(db_path=":memory:"),
            store,
            scanner=lambda _v, _p: [{"vid": "2ca3", "pid": "4006", "bus": 1, "address": 9, "port_path": "1-2"}],
            controller_factory=factory,
        )
        m2_ids = [m["id"] for m in mgr2.list_modems()]
        assert m2_ids == [m2]
        assert mgr2.list_modems()[0]["label"] == "Backup"
        mgr2.stop()
        store.close()

    asyncio.run(_run())


def test_delivery_worker_per_modem_supervision_isolation():
    from smsgw.voice import DeliveryWorker

    class _FakeChat:
        def __init__(self):
            self.posts = []

        def post(self, text):
            self.posts.append(text)

    store = Store(":memory:")
    store.upsert_modem("usb-1-1", label="Primary", port_path="1-1")
    store.upsert_modem("usb-1-2", label="Backup", port_path="1-2")
    chat = _FakeChat()
    worker = DeliveryWorker(store, chat=chat, cfg=Config(alert_after=60.0, notify_lang="en"))

    # Modem B goes down while Modem A stays healthy -> Modem B MUST still alert!
    worker.note_modem_ok(now=100.0, modem_id="usb-1-1")
    worker.note_modem_problem("UsbError", now=100.0, modem_id="usb-1-2")
    worker.note_modem_ok(now=170.0, modem_id="usb-1-1")
    worker.tick_once(now=170.0)
    assert any("[Backup]" in p and "unavailable" in p for p in chat.posts)
    assert not any("[Primary]" in p for p in chat.posts)
    store.close()


"""Single-container multi-modem / multi-SIM manager.

Enumerates all matching USB 4G dongles (``cfg.vid:cfg.pid``) by stable physical
USB port path (``bus-port1.port2``), runs an independent ``PhoneController``
per dongle, shares one ``Store`` and ``DeliveryWorker``, and routes REST and
audio operations by ``modem_id``.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Dict, List, Optional

from .main import Config
from .store import Store
from .usbat import UsbError, list_usb_modems
from .voice import DeliveryWorker, PhoneController

log = logging.getLogger("smsgw.modems")


class ModemManager:
    """Manages one or more USB 4G modems inside a single gateway process."""

    def __init__(
        self,
        cfg: Config,
        store: Store,
        on_event: Optional[Callable[[str, Dict], None]] = None,
        on_audio_rx: Optional[Callable[[str, bytes], None]] = None,
        delivery: Optional[DeliveryWorker] = None,
        pcm_iface: int = 1,
        scanner: Optional[Callable[[int, int], List[Dict]]] = None,
        controller_factory: Optional[Callable[..., PhoneController]] = None,
        scan_interval: float = 15.0,
    ):
        self.cfg = cfg
        self.store = store
        self._on_event = on_event or (lambda _t, _d: None)
        self._on_audio_rx = on_audio_rx or (lambda _mid, _b: None)
        self.delivery = delivery or DeliveryWorker(store, retention_days=cfg.retention_days, cfg=cfg)
        self._pcm_iface = pcm_iface
        self._scanner = scanner or list_usb_modems
        self._controller_factory = controller_factory
        self._scan_interval = scan_interval

        self._lock = threading.RLock()
        self._controllers: Dict[str, PhoneController] = {}
        self._started = False
        self._stop = threading.Event()
        self._scan_thread: Optional[threading.Thread] = None

        # Perform initial discovery synchronously so controllers exist before web server serves
        self.scan_modems(emit_events=False)

    def _emit(self, event_type: str, payload: Dict) -> None:
        try:
            self._on_event(event_type, payload)
        except Exception as e:  # noqa: BLE001
            log.debug("event emit failed: %s", e)

    def _make_controller(
        self,
        modem_id: str,
        port_path: str = "",
        label: str = "",
        phone_number: str = "",
    ) -> PhoneController:
        def _ev(ev_type: str, payload: Dict) -> None:
            data = dict(payload)
            data.setdefault("modem_id", modem_id)
            self._emit(ev_type, data)

        def _aud(pcm: bytes) -> None:
            self._on_audio_rx(modem_id, pcm)

        if self._controller_factory is not None:
            ctrl = self._controller_factory(
                modem_id=modem_id,
                port_path=port_path,
                label=label,
                phone_number=phone_number,
                on_event=_ev,
                on_audio_rx=_aud,
            )
            return ctrl

        return PhoneController(
            self.cfg,
            self.store,
            on_event=_ev,
            on_audio_rx=_aud,
            delivery=self.delivery,
            pcm_iface=self._pcm_iface,
            modem_id=modem_id,
            port_path=port_path or None,
            label=label,
            phone_number=phone_number,
        )

    def _saved_meta(self, modem_id: str) -> Dict[str, str]:
        row = self.store.get_modem(modem_id)
        if not row:
            return {"label": "", "phone_number": ""}
        return {"label": row.get("label", ""), "phone_number": row.get("phone_number", "")}

    def _find_saved_by_port(self, port_path: str) -> Optional[Dict]:
        if not port_path:
            return None
        for row in self.store.list_modems():
            if row.get("port_path") == port_path:
                return row
        return None

    def scan_modems(self, emit_events: bool = True) -> List[Dict]:
        """Discover attached USB 4G dongles and keep logical ``modem_id`` stable across restarts."""
        devices = self._scanner(self.cfg.vid, self.cfg.pid)
        changed = False
        new_ctrls: List[PhoneController] = []

        with self._lock:
            if not devices:
                if not self._controllers:
                    saved_all = self.store.list_modems()
                    if saved_all:
                        for row in saved_all:
                            mid = row["id"]
                            ctrl = self._make_controller(
                                mid,
                                port_path=row.get("port_path", ""),
                                label=row.get("label", ""),
                                phone_number=row.get("phone_number", ""),
                            )
                            self._controllers[mid] = ctrl
                            new_ctrls.append(ctrl)
                    else:
                        meta = self._saved_meta("default")
                        ctrl = self._make_controller("default", label=meta["label"], phone_number=meta["phone_number"])
                        self._controllers["default"] = ctrl
                        new_ctrls.append(ctrl)
                    changed = True
            else:
                known_ports = {
                    getattr(c, "port_path", ""): mid
                    for mid, c in self._controllers.items()
                    if getattr(c, "port_path", "")
                }
                saved_all = self.store.list_modems()
                for idx, dev in enumerate(devices):
                    pp = dev.get("port_path", "") or f"idx-{idx + 1}"
                    if pp in known_ports:
                        continue
                    saved = self._find_saved_by_port(pp)
                    if saved is not None:
                        mid = saved["id"]
                        if mid in self._controllers:
                            continue
                    elif (
                        len(devices) == 1
                        and not saved_all
                        and (not self._controllers or list(self._controllers.keys()) == ["default"])
                    ):
                        # Fresh single-dongle install: keep 'default' for backward compatibility
                        mid = "default"
                        if mid in self._controllers:
                            c = self._controllers[mid]
                            if not getattr(c, "port_path", ""):
                                c.port_path = pp
                                c.status.port_path = pp
                                known_ports[pp] = mid
                                self.store.upsert_modem(mid, port_path=pp)
                                changed = True
                            continue
                    elif (
                        "default" in self._controllers
                        and not getattr(self._controllers["default"], "port_path", "")
                        and not self._find_saved_by_port("")
                    ):
                        # Bind idle placeholder 'default' controller only when no saved multi-modem identity matches
                        c = self._controllers["default"]
                        c.port_path = pp
                        c.status.port_path = pp
                        known_ports[pp] = "default"
                        self.store.upsert_modem("default", port_path=pp)
                        changed = True
                        continue
                    else:
                        mid = f"usb-{pp}"
                        if mid in self._controllers:
                            continue
                    meta = self._saved_meta(mid)
                    default_label = meta["label"] or ("" if mid == "default" else f"SIM {len(self._controllers) + 1}")
                    ctrl = self._make_controller(mid, port_path=pp, label=default_label, phone_number=meta["phone_number"])
                    self._controllers[mid] = ctrl
                    known_ports[pp] = mid
                    self.store.upsert_modem(mid, label=default_label or None, port_path=pp)
                    new_ctrls.append(ctrl)
                    changed = True

            started = self._started

        if started:
            for ctrl in new_ctrls:
                ctrl.start()

        listing = self.list_modems()
        if changed and emit_events:
            self._emit("modems.changed", {"modems": listing})
        return listing

    def _scan_loop(self) -> None:
        while not self._stop.wait(self._scan_interval):
            try:
                self.scan_modems(emit_events=True)
            except Exception as e:  # noqa: BLE001
                log.debug("periodic USB modem scan error: %s", e)

    def start(self) -> None:
        self.delivery.start()
        with self._lock:
            self._started = True
            ctrls = list(self._controllers.values())
        for c in ctrls:
            c.start()
        if self._scan_thread is None or not self._scan_thread.is_alive():
            self._stop.clear()
            self._scan_thread = threading.Thread(target=self._scan_loop, name="modem-scanner", daemon=True)
            self._scan_thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._scan_thread and self._scan_thread.is_alive():
            self._scan_thread.join(timeout=2.0)
        with self._lock:
            self._started = False
            ctrls = list(self._controllers.values())
        for c in ctrls:
            c.stop()
        self.delivery.stop()

    def get_controller(self, modem_id: Optional[str] = None) -> PhoneController:
        with self._lock:
            if modem_id and modem_id != "all":
                if modem_id not in self._controllers:
                    raise KeyError(f"unknown modem_id: {modem_id}")
                return self._controllers[modem_id]
            if "default" in self._controllers:
                return self._controllers["default"]
            return next(iter(self._controllers.values()))

    def list_modems(self) -> List[Dict]:
        with self._lock:
            items = list(self._controllers.items())
        out: List[Dict] = []
        for mid, ctrl in items:
            st = ctrl.get_state()
            m = st["modem"]
            c = st["call"]
            saved = self._saved_meta(mid)
            out.append({
                "id": mid,
                "label": saved["label"] or m.get("label") or mid,
                "phone_number": saved["phone_number"] or m.get("phone_number") or "",
                "port_path": m.get("port_path") or getattr(ctrl, "port_path", ""),
                "connected": bool(m.get("connected")),
                "sim_ready": bool(m.get("sim_ready")),
                "reg_state": m.get("reg_state", ""),
                "operator": m.get("operator", ""),
                "rat": m.get("rat", ""),
                "duplex": m.get("duplex", ""),
                "band": m.get("band", ""),
                "volte": bool(m.get("volte")),
                "rssi_dbm": m.get("rssi_dbm"),
                "rsrp": m.get("rsrp"),
                "rsrq": m.get("rsrq"),
                "iccid_tail": m.get("iccid_tail", ""),
                "imei_tail": m.get("imei_tail", ""),
                "call_state": c.get("state", "idle"),
                "audio_active": bool(c.get("audio_active")),
                "storage": m.get("storage", {}),
                "channels": m.get("channels", {}),
                "last_error": m.get("last_error", ""),
            })
        return out

    def set_modem_meta(self, modem_id: str, label: Optional[str] = None, phone_number: Optional[str] = None) -> Dict:
        ctrl = self.get_controller(modem_id)
        updated = self.store.upsert_modem(
            modem_id,
            label=label,
            phone_number=phone_number,
            port_path=getattr(ctrl, "port_path", "") or None,
        )
        ctrl.status.label = updated["label"]
        ctrl.status.phone_number = updated["phone_number"]
        if hasattr(ctrl, "_publish_snapshot"):
            ctrl._publish_snapshot()
        self._emit("modems.changed", {"modems": self.list_modems()})
        return updated

    def get_state(self, modem_id: Optional[str] = None) -> Dict:
        st = self.get_controller(modem_id).get_state()
        st["modems"] = self.list_modems()
        return st

    def get_health(self) -> Dict:
        with self._lock:
            ctrls = list(self._controllers.values())
        healths = [c.get_health() for c in ctrls]
        online_count = sum(1 for h in healths if h.get("modem_connected"))
        loop_alive = all(h.get("loop_alive") for h in healths) if healths else True
        any_ok = any(h.get("ok") for h in healths)
        return {
            "ok": any_ok,
            "modem_connected": online_count > 0,
            "modem_count": len(healths),
            "modems_online": online_count,
            "loop_alive": loop_alive,
            "call_state": next((h["call_state"] for h in healths if h.get("call_state") != "idle"), "idle"),
            "audio_active": any(h.get("audio_active") for h in healths),
            "pending_outbox": self.store.pending_count(),
            "reconnects": sum(int(h.get("reconnects", 0)) for h in healths),
            "pcm_dropped_tx": sum(int(h.get("pcm_dropped_tx", 0)) for h in healths),
        }

    def _require_explicit_controller(self, modem_id: Optional[str]) -> PhoneController:
        with self._lock:
            if (not modem_id or modem_id == "all") and len(self._controllers) > 1:
                raise ValueError("explicit modem_id is required when multiple modems are connected")
        return self.get_controller(modem_id)

    def dial(self, number: str, modem_id: Optional[str] = None) -> Dict:
        return self._require_explicit_controller(modem_id).dial(number)

    def answer(self, modem_id: Optional[str] = None) -> Dict:
        if modem_id and modem_id != "all":
            return self.get_controller(modem_id).answer()
        with self._lock:
            for c in self._controllers.values():
                if c.get_state()["call"]["state"] == "ringing":
                    return c.answer()
        return self.get_controller(None).answer()

    def hangup(self, modem_id: Optional[str] = None) -> Dict:
        if modem_id and modem_id != "all":
            return self.get_controller(modem_id).hangup()
        with self._lock:
            for c in self._controllers.values():
                if c.get_state()["call"]["state"] != "idle":
                    return c.hangup()
        return self.get_controller(None).hangup()

    def send_dtmf(self, digit: str, modem_id: Optional[str] = None) -> None:
        if modem_id and modem_id != "all":
            return self.get_controller(modem_id).send_dtmf(digit)
        with self._lock:
            for c in self._controllers.values():
                if c.get_state()["call"]["state"] in ("active", "dialing", "alerting"):
                    return c.send_dtmf(digit)
        return self.get_controller(None).send_dtmf(digit)

    def send_sms(self, destination: str, text: str, modem_id: Optional[str] = None) -> Dict:
        return self._require_explicit_controller(modem_id).send_sms(destination, text)

    def push_audio_tx(self, pcm_bytes: bytes, modem_id: Optional[str] = None) -> None:
        if modem_id and modem_id != "all":
            try:
                self.get_controller(modem_id).push_audio_tx(pcm_bytes)
            except KeyError:
                pass
            return
        with self._lock:
            for c in self._controllers.values():
                if c.get_state()["call"]["state"] != "idle":
                    c.push_audio_tx(pcm_bytes)
                    return

    def reconnect_usb(self, modem_id: Optional[str] = None, force: bool = False) -> Dict:
        return self.get_controller(modem_id).reconnect_usb(force=force)

    def debug_at(self, cmd: str, modem_id: Optional[str] = None) -> List[str]:
        return self.get_controller(modem_id).debug_at(cmd)

    def debug_usb_info(self) -> Dict:
        devices = self._scanner(self.cfg.vid, self.cfg.pid)
        return {
            "found": len(devices) > 0,
            "count": len(devices),
            "vid": f"{self.cfg.vid:04x}",
            "pid": f"{self.cfg.pid:04x}",
            "devices": devices,
        }

    def debug_action(self, action: str, modem_id: Optional[str] = None) -> Dict:
        if action == "scan_modems":
            modems = self.scan_modems(emit_events=True)
            return {"ok": True, "action": action, "count": len(modems), "modems": modems}
        return self.get_controller(modem_id).debug_action(action)

    def debug_snapshot(self, modem_id: Optional[str] = None) -> Dict:
        snap = self.get_controller(modem_id).debug_snapshot()
        snap["modems"] = [
            {
                "id": m["id"],
                "connected": m["connected"],
                "port_path": m["port_path"],
                "sim_ready": m["sim_ready"],
                "reg_state": m["reg_state"],
                "operator": m["operator"],
                "band": m["band"],
                "volte": m["volte"],
                "call_state": m["call_state"],
            }
            for m in self.list_modems()
        ]
        return snap

"""HTTPS + WebSocket Remote Phone server (REST API, live events, binary 8kHz PCM audio).

Generates a local Private Root CA (``ca.crt`` / ``ca.key``) and a CA-signed
server certificate (``cert.pem`` / ``key.pem``) with proper X.509 v3 SANs and
ExtendedKeyUsage so trusting ``/ca.crt`` once on Windows/macOS/iOS eliminates
the browser "Not secure" warning completely.
"""

from __future__ import annotations

import asyncio
import datetime
import ipaddress
import json
import logging
import os
import secrets
import ssl
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Any, Deque, Dict, Optional, Set, Tuple
from urllib.parse import urlparse

from aiohttp import WSMsgType, web

from . import i18n
from .atguard import ForbiddenCommand
from .main import NotReady
from .otp import extract_otp
from .pdu import PduError
from .pdu_submit import segment_info
from .store import Store
from .usbat import AtError, UsbError
from .voice import PhoneController, RecentLogBuffer

log = logging.getLogger("smsgw.web")

WEB_DIR = Path(__file__).parent / "web"
COOKIE_NAME = "smsgw_session"
SESSION_TTL_SEC = 86400 * 30
MAX_AUDIO_FRAME_BYTES = 4096
LOGIN_WINDOW_SEC = 60.0
LOGIN_MAX_FAILS = 5


def _parse_sans(extra_ips: Optional[list[str]]) -> tuple[list[Any], set[str]]:
    from cryptography import x509

    names = ["localhost", "127.0.0.1"]
    for item in (extra_ips or []):
        s = item.strip()
        if s and s not in names:
            names.append(s)
    sans: list[x509.GeneralName] = []
    canonical: set[str] = set()
    for s in names:
        try:
            ip = ipaddress.ip_address(s)
            sans.append(x509.IPAddress(ip))
            canonical.add(str(ip))
        except ValueError:
            sans.append(x509.DNSName(s))
            canonical.add(s.lower())
    return sans, canonical


def _leaf_is_valid(cert_path: Path, ca_cert_path: Path, expected_sans: set[str]) -> bool:
    if not cert_path.exists() or not ca_cert_path.exists():
        return False
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives.asymmetric import ec

        leaf = x509.load_pem_x509_certificate(cert_path.read_bytes())
        ca = x509.load_pem_x509_certificate(ca_cert_path.read_bytes())
        if leaf.issuer != ca.subject:
            return False
        # Cryptographically verify leaf was actually signed by the current Root CA
        ca.public_key().verify(
            leaf.signature,
            leaf.tbs_certificate_bytes,
            ec.ECDSA(leaf.signature_hash_algorithm),
        )
        now = datetime.datetime.now(datetime.timezone.utc)
        if leaf.not_valid_after_utc <= now + datetime.timedelta(days=30):
            return False
        ext = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        present = {str(v) for v in ext.get_values_for_type(x509.IPAddress)} | {
            v.lower() for v in ext.get_values_for_type(x509.DNSName)
        }
        return expected_sans.issubset(present)
    except Exception:  # noqa: BLE001
        return False


def ensure_tls_cert(cert_dir: str, extra_ips: Optional[list[str]] = None) -> tuple[str, str, str]:
    """Ensure a local Root CA + CA-signed server cert exist; return (cert, key, ca_cert)."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    d = Path(cert_dir)
    d.mkdir(parents=True, exist_ok=True)
    ca_cert_path = d / "ca.crt"
    ca_key_path = d / "ca.key"
    cert_path = d / "cert.pem"
    key_path = d / "key.pem"

    sans, canonical_sans = _parse_sans(extra_ips)
    now = datetime.datetime.now(datetime.timezone.utc)

    # 1. Load or create local Root CA
    if ca_cert_path.exists() and ca_key_path.exists():
        ca_cert = x509.load_pem_x509_certificate(ca_cert_path.read_bytes())
        ca_key = serialization.load_pem_private_key(ca_key_path.read_bytes(), password=None)
    else:
        ca_key = ec.generate_private_key(ec.SECP256R1())
        ca_subject = x509.Name([
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "NAS Remote Phone"),
            x509.NameAttribute(NameOID.COMMON_NAME, "NAS Remote Phone Local Root CA"),
        ])
        ca_cert = (
            x509.CertificateBuilder()
            .subject_name(ca_subject)
            .issuer_name(ca_subject)
            .public_key(ca_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True, content_commitment=False, key_encipherment=False,
                    data_encipherment=False, key_agreement=False, key_cert_sign=True,
                    crl_sign=True, encipher_only=False, decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256())
        )
        ca_key_path.write_bytes(
            ca_key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.TraditionalOpenSSL,
                encryption_algorithm=serialization.NoEncryption(),
            )
        )
        ca_cert_path.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
        try:
            os.chmod(ca_key_path, 0o600)
        except OSError:
            pass
        log.info("generated local Root CA at %s", ca_cert_path)

    # 2. Reuse leaf cert if valid and SANs match; else issue a fresh CA-signed leaf cert
    if key_path.exists() and _leaf_is_valid(cert_path, ca_cert_path, canonical_sans):
        return str(cert_path), str(key_path), str(ca_cert_path)

    leaf_key = ec.generate_private_key(ec.SECP256R1())
    leaf_subject = x509.Name([
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "NAS Remote Phone"),
        x509.NameAttribute(NameOID.COMMON_NAME, "NAS Remote Phone Server"),
    ])
    leaf_cert = (
        x509.CertificateBuilder()
        .subject_name(leaf_subject)
        .issuer_name(ca_cert.subject)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=825))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True, content_commitment=False, key_encipherment=True,
                data_encipherment=False, key_agreement=False, key_cert_sign=False,
                crl_sign=False, encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectAlternativeName(sans), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    key_path.write_bytes(
        leaf_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    cert_path.write_bytes(leaf_cert.public_bytes(serialization.Encoding.PEM))
    try:
        os.chmod(key_path, 0o600)
    except OSError:
        pass
    log.info("issued CA-signed server certificate at %s (SANs: %s)", cert_path, sorted(canonical_sans))
    return str(cert_path), str(key_path), str(ca_cert_path)


def load_or_create_token(
    token_env: Optional[str],
    token_file: Optional[str],
    fallback_path: str,
    alt_token_file: Optional[str] = None,
) -> str:
    if token_env and token_env.strip():
        return token_env.strip()
    for p in (token_file, alt_token_file, fallback_path):
        if p and os.path.exists(p) and os.path.getsize(p) > 0:
            val = Path(p).read_text(encoding="utf-8").strip()
            if val:
                return val
    return rotate_token(fallback_path)


def rotate_token(path: str) -> str:
    """Generate and atomically persist a fresh random URL-safe token with mode 0600."""
    import tempfile

    token = secrets.token_urlsafe(24)
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{p.name}.", suffix=".tmp", dir=str(p.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(token + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(str(tmp), str(p))
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    log.warning("generated new random Web Phone access token (saved to %s)", path)
    return token


class RemotePhoneWebServer:
    def __init__(
        self,
        store: Store,
        controller: PhoneController,
        token: str,
        ca_cert_path: Optional[str] = None,
        secure_cookie: bool = False,
        log_buffer: Optional[RecentLogBuffer] = None,
        debug_mode: bool = False,
    ):
        self.store = store
        self.controller = controller
        self.token = token
        self.ca_cert_path = ca_cert_path
        self.secure_cookie = secure_cookie
        self.log_buffer = log_buffer or RecentLogBuffer()
        self.debug_mode = bool(debug_mode)
        self._prev_log_level = logging.getLogger("smsgw").level
        self._loop: Optional[asyncio.AbstractEventLoop] = None

        # Revocable session tokens (sid -> expires_at) and per-session WS tracking
        self._sessions: Dict[str, float] = {}
        self._login_fails: Dict[str, Deque[float]] = defaultdict(deque)
        self._event_clients: Dict[web.WebSocketResponse, Optional[str]] = {}

        # Single active audio owner + bounded outgoing PCM queue (backpressure)
        self._audio_owner: Optional[web.WebSocketResponse] = None
        self._audio_owner_sid: Optional[str] = None
        self._audio_owner_modem: Optional[str] = None
        self._audio_queue: Optional[asyncio.Queue[bytes]] = None
        self._audio_gen: int = 0
        self._audio_lock: Optional[asyncio.Lock] = None
        self.dropped_audio_rx: int = 0

        self.app = self._build_app()

    @property
    def _is_manager(self) -> bool:
        return hasattr(self.controller, "list_modems")

    def _list_modems(self) -> list[dict]:
        if self._is_manager:
            return self.controller.list_modems()
        st = self.controller.get_state()
        m = st["modem"]
        c = st["call"]
        mid = m.get("id") or "default"
        return [{
            "id": mid,
            "label": m.get("label") or mid,
            "phone_number": m.get("phone_number") or "",
            "port_path": m.get("port_path") or "",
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
        }]

    def _get_state(self, modem_id: Optional[str] = None) -> Dict[str, Any]:
        if self._is_manager:
            return self.controller.get_state(modem_id=modem_id)
        return self.controller.get_state()

    def attach_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self._audio_lock = asyncio.Lock()

    # -- callbacks from modem thread --------------------------------------
    def on_modem_event(self, event_type: str, payload: Dict[str, Any]) -> None:
        if self._loop is None or self._loop.is_closed():
            return
        msg = json.dumps({"type": event_type, "data": payload})
        try:
            asyncio.run_coroutine_threadsafe(self._broadcast_event(msg), self._loop)
        except RuntimeError:
            pass

    def on_modem_audio_rx(self, pcm_bytes: bytes, modem_id: Optional[str] = None) -> None:
        q = self._audio_queue
        gen = self._audio_gen
        owner_modem = self._audio_owner_modem
        if self._loop is None or self._loop.is_closed() or q is None:
            return
        if modem_id and owner_modem and modem_id != owner_modem:
            return
        try:
            self._loop.call_soon_threadsafe(self._enqueue_audio_rx, pcm_bytes, gen, q)
        except RuntimeError:
            pass

    def _enqueue_audio_rx(self, pcm_bytes: bytes, gen: int, target_q: asyncio.Queue[bytes]) -> None:
        if gen != self._audio_gen or target_q is not self._audio_queue:
            return
        q = target_q
        if q.full():
            try:
                q.get_nowait()
                self.dropped_audio_rx += 1
            except asyncio.QueueEmpty:
                pass
        try:
            q.put_nowait(pcm_bytes)
        except asyncio.QueueFull:
            self.dropped_audio_rx += 1

    async def _broadcast_event(self, text: str) -> None:
        dead = []
        expired = []
        for ws, ws_sid in list(self._event_clients.items()):
            if not self._session_valid(ws_sid):
                expired.append(ws)
                continue
            try:
                await ws.send_str(text)
            except Exception:  # noqa: BLE001
                dead.append(ws)
        for ws in expired:
            self._event_clients.pop(ws, None)
            try:
                await ws.close(code=4000, message=b"session expired")
            except Exception:  # noqa: BLE001
                pass
        for ws in dead:
            self._event_clients.pop(ws, None)

    async def close_all_websockets(self) -> None:
        for ws in list(self._event_clients.keys()):
            try:
                await ws.close(code=1001, message=b"server shutdown")
            except Exception:  # noqa: BLE001
                pass
        self._event_clients.clear()
        if self._audio_owner is not None:
            try:
                await self._audio_owner.close(code=1001, message=b"server shutdown")
            except Exception:  # noqa: BLE001
                pass
            self._audio_owner = None
            self._audio_queue = None

    # -- auth & request validation helpers --------------------------------
    def _authenticate(self, request: web.Request) -> Tuple[bool, Optional[str]]:
        sid = request.cookies.get(COOKIE_NAME, "")
        if sid:
            exp = self._sessions.get(sid)
            if exp is not None:
                if time.time() < exp:
                    return True, sid
                self._sessions.pop(sid, None)
        auth = request.headers.get("Authorization", "")
        if auth.startswith("Bearer ") and secrets.compare_digest(auth[7:].strip(), self.token):
            return True, None
        return False, None

    def _require_auth(self, request: web.Request) -> Optional[str]:
        ok, sid = self._authenticate(request)
        if not ok:
            raise web.HTTPUnauthorized(text=json.dumps({"error": "unauthorized"}), content_type="application/json")
        return sid

    def _require_debug(self, request: web.Request) -> Optional[str]:
        sid = self._require_auth(request)
        if not self.debug_mode:
            raise web.HTTPForbidden(
                text=json.dumps({"error": "DEBUG mode is disabled"}),
                content_type="application/json",
            )
        return sid

    def _check_ws_origin(self, request: web.Request) -> None:
        origin = request.headers.get("Origin")
        if not origin:
            return
        parsed = urlparse(origin)
        if parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.netloc.lower() != request.host.lower():
            raise web.HTTPForbidden(text=json.dumps({"error": "cross-origin WebSocket rejected"}),
                                    content_type="application/json")

    @staticmethod
    async def _read_json_dict(request: web.Request) -> Dict[str, Any]:
        try:
            body = await request.json()
        except Exception as e:  # noqa: BLE001
            raise web.HTTPBadRequest(text=json.dumps({"error": "invalid JSON body"}),
                                     content_type="application/json") from e
        if not isinstance(body, dict):
            raise web.HTTPBadRequest(text=json.dumps({"error": "JSON body must be an object"}),
                                     content_type="application/json")
        return body

    # -- routes -----------------------------------------------------------
    def _build_app(self) -> web.Application:
        @web.middleware
        async def _no_store_api(request: web.Request, handler):
            resp = await handler(request)
            if request.path.startswith("/api/"):
                resp.headers["Cache-Control"] = "no-store"
            return resp

        app = web.Application(middlewares=[_no_store_api])
        app.router.add_get("/", self.handle_index)
        app.router.add_get("/ca.crt", self.handle_ca_cert)
        app.router.add_get("/manifest.json", self.handle_static("manifest.json", "application/manifest+json"))
        app.router.add_get("/icon.svg", self.handle_static("icon.svg", "image/svg+xml"))
        app.router.add_get("/styles.css", self.handle_static("styles.css", "text/css"))
        app.router.add_get("/i18n.js", self.handle_static("i18n.js", "application/javascript"))
        app.router.add_get("/app.js", self.handle_static("app.js", "application/javascript"))
        app.router.add_get("/pcm-worklet.js", self.handle_static("pcm-worklet.js", "application/javascript"))

        app.router.add_get("/api/health", self.handle_health)
        app.router.add_get("/api/auth", self.handle_auth_check)
        app.router.add_post("/api/login", self.handle_login)
        app.router.add_post("/api/logout", self.handle_logout)

        app.router.add_get("/api/status", self.handle_status)
        app.router.add_get("/api/modems", self.handle_modems)
        app.router.add_post("/api/modems/{modem_id}", self.handle_modem_update)
        app.router.add_get("/api/overview", self.handle_overview)
        app.router.add_get("/api/threads", self.handle_threads)
        app.router.add_get("/api/messages", self.handle_messages)
        app.router.add_get("/api/messages/search", self.handle_messages_search)
        app.router.add_post("/api/messages/search", self.handle_messages_search)
        app.router.add_post("/api/sms/send", self.handle_sms_send)
        app.router.add_post("/api/sms/preview", self.handle_sms_preview)
        app.router.add_get("/api/calls", self.handle_calls)
        app.router.add_get("/api/contacts", self.handle_contacts)
        app.router.add_post("/api/contacts", self.handle_contacts_upsert)
        app.router.add_delete("/api/contacts/{peer}", self.handle_contacts_delete)
        app.router.add_get("/api/logs", self.handle_logs)
        app.router.add_post("/api/modem/reconnect", self.handle_modem_reconnect)
        app.router.add_post("/api/call/dial", self.handle_dial)
        app.router.add_post("/api/call/answer", self.handle_answer)
        app.router.add_post("/api/call/hangup", self.handle_hangup)
        app.router.add_post("/api/call/dtmf", self.handle_dtmf)

        app.router.add_post("/api/debug/toggle", self.handle_debug_toggle)
        app.router.add_post("/api/debug/at", self.handle_debug_at)
        app.router.add_get("/api/debug/usb", self.handle_debug_usb)
        app.router.add_post("/api/debug/action", self.handle_debug_action)
        app.router.add_get("/api/debug/snapshot", self.handle_debug_snapshot)
        app.router.add_post("/api/debug/logs/clear", self.handle_debug_logs_clear)
        app.router.add_post("/api/settings/lang", self.handle_settings_lang)

        app.router.add_get("/ws/events", self.handle_ws_events)
        app.router.add_get("/ws/audio", self.handle_ws_audio)
        return app

    async def handle_index(self, _request: web.Request) -> web.Response:
        return web.FileResponse(WEB_DIR / "index.html")

    async def handle_ca_cert(self, _request: web.Request) -> web.Response:
        if not self.ca_cert_path or not os.path.exists(self.ca_cert_path):
            return web.json_response({"error": "TLS CA certificate not configured"}, status=404)
        return web.FileResponse(
            self.ca_cert_path,
            headers={
                "Content-Type": "application/x-x509-ca-cert",
                "Content-Disposition": 'attachment; filename="nas-remote-phone-ca.crt"',
            },
        )

    def handle_static(self, filename: str, content_type: str):
        async def _handler(_request: web.Request) -> web.Response:
            return web.FileResponse(WEB_DIR / filename, headers={"Content-Type": f"{content_type}; charset=utf-8"})
        return _handler

    async def handle_health(self, _request: web.Request) -> web.Response:
        h = self.controller.get_health()
        minimal = {
            "ok": bool(h.get("ok")),
            "modem_connected": bool(h.get("modem_connected")),
            "loop_alive": bool(h.get("loop_alive")),
            "pending_outbox": int(h.get("pending_outbox", 0)),
            "modem_count": int(h.get("modem_count", 1)),
            "modems_online": int(h.get("modems_online", 1 if h.get("modem_connected") else 0)),
        }
        return web.json_response(minimal, status=200 if minimal["ok"] else 503)

    async def handle_auth_check(self, request: web.Request) -> web.Response:
        ok, _sid = self._authenticate(request)
        payload: Dict[str, Any] = {
            "authenticated": ok,
            "has_ca_cert": bool(self.ca_cert_path and os.path.exists(self.ca_cert_path)),
        }
        if ok:
            payload["debug_mode"] = self.debug_mode
        return web.json_response(payload)

    async def handle_login(self, request: web.Request) -> web.Response:
        peer = request.remote or "unknown"
        now = time.time()
        fails = self._login_fails[peer]
        while fails and now - fails[0] > LOGIN_WINDOW_SEC:
            fails.popleft()
        if len(fails) >= LOGIN_MAX_FAILS:
            return web.json_response({"error": "Too many failed login attempts, retry later"}, status=429)

        body = await self._read_json_dict(request)
        supplied = str(body.get("token") or "").strip()
        if not supplied or not secrets.compare_digest(supplied, self.token):
            fails.append(now)
            return web.json_response({"error": "Invalid access token"}, status=401)

        fails.clear()
        sid = secrets.token_urlsafe(32)
        self._sessions[sid] = now + SESSION_TTL_SEC
        resp = web.json_response({"ok": True})
        resp.set_cookie(
            COOKIE_NAME,
            sid,
            httponly=True,
            secure=self.secure_cookie or request.secure,
            samesite="Strict",
            max_age=SESSION_TTL_SEC,
        )
        return resp

    async def handle_logout(self, request: web.Request) -> web.Response:
        sid = request.cookies.get(COOKIE_NAME, "")
        if sid:
            self._sessions.pop(sid, None)
            # Immediately terminate any WebSockets belonging to this revoked session
            for ws, ws_sid in list(self._event_clients.items()):
                if ws_sid == sid:
                    await ws.close(code=4000, message=b"logged out")
                    self._event_clients.pop(ws, None)
            if self._audio_owner is not None and self._audio_owner_sid == sid:
                await self._audio_owner.close(code=4000, message=b"logged out")
                self._audio_owner = None
                self._audio_owner_sid = None
                self._audio_queue = None
        resp = web.json_response({"ok": True})
        resp.del_cookie(COOKIE_NAME)
        return resp

    def _enrich_messages(self, msgs: list[dict], cmap: dict[str, str]) -> list[dict]:
        for m in msgs:
            m["contact_name"] = cmap.get(m["peer"], "")
            m["otp"] = extract_otp(m["text"]) if m["direction"] == "in" else None
        return msgs

    async def handle_status(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        modem_id = request.query.get("modem_id") or None
        try:
            return web.json_response(self._get_state(modem_id))
        except KeyError as e:
            return web.json_response({"error": str(e)}, status=404)

    async def handle_modems(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        return web.json_response({"modems": self._list_modems()})

    async def handle_modem_update(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        modem_id = request.match_info.get("modem_id", "").strip()
        body = await self._read_json_dict(request)
        label = body.get("label")
        phone_number = body.get("phone_number")
        try:
            if self._is_manager:
                updated = self.controller.set_modem_meta(
                    modem_id,
                    label=str(label) if label is not None else None,
                    phone_number=str(phone_number) if phone_number is not None else None,
                )
            else:
                updated = self.store.upsert_modem(
                    modem_id,
                    label=str(label) if label is not None else None,
                    phone_number=str(phone_number) if phone_number is not None else None,
                )
                if hasattr(self.controller, "status"):
                    self.controller.status.label = updated["label"]
                    self.controller.status.phone_number = updated["phone_number"]
                self.on_modem_event("modems.changed", {"modems": self._list_modems()})
            return web.json_response({"ok": True, "modem": updated, "modems": self._list_modems()})
        except KeyError as e:
            return web.json_response({"error": str(e)}, status=404)
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)

    def _get_notify_lang_pref(self) -> str:
        stored = self.store.get_meta("notify_lang")
        if stored and stored in i18n.VALID_LANG_PREFS:
            return stored
        cfg = getattr(self.controller, "cfg", None)
        raw = getattr(cfg, "notify_lang", "auto") or "auto"
        return raw if raw in i18n.VALID_LANG_PREFS else i18n.normalize_lang(raw)

    async def handle_overview(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        req_modem = request.query.get("modem_id") or None
        filter_modem = None if req_modem in (None, "", "all") else req_modem
        try:
            st = self._get_state(filter_modem)
        except KeyError as e:
            return web.json_response({"error": str(e)}, status=404)
        health = self.controller.get_health()
        health["dropped_audio_rx"] = self.dropped_audio_rx
        cmap = self.store.contacts_map()
        modems = self._list_modems()
        mlabel = {m["id"]: m["label"] for m in modems}
        latest_otp = None
        for m in self.store.latest_incoming_messages(20, modem_id=filter_modem):
            found = extract_otp(m["text"])
            if found:
                latest_otp = {
                    "code": found["code"],
                    "source": found["source"],
                    "peer": m["peer"],
                    "contact_name": cmap.get(m["peer"], ""),
                    "modem_id": m.get("modem_id", "default"),
                    "modem_label": mlabel.get(m.get("modem_id", "default"), ""),
                    "ts": m["ts"],
                    "created_at": m["created_at"],
                    "text": m["text"],
                }
                break
        notify_lang = self._get_notify_lang_pref()
        return web.json_response({
            "modem": st["modem"],
            "call": st["call"],
            "modems": modems,
            "selected_modem_id": filter_modem or "all",
            "health": health,
            "latest_otp": latest_otp,
            "signal_history": self.store.list_signal_history(hours=24, modem_id=filter_modem),
            "stats": self.store.stats_today(modem_id=filter_modem),
            "contacts": self.store.list_contacts(),
            "has_ca_cert": bool(self.ca_cert_path and os.path.exists(self.ca_cert_path)),
            "debug_mode": self.debug_mode,
            "notify_lang": notify_lang,
            "notify_lang_effective": i18n.normalize_lang(notify_lang),
        })

    async def handle_settings_lang(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        body = await self._read_json_dict(request)
        val = str(body.get("notify_lang") or "").strip()
        if val not in i18n.VALID_LANG_PREFS:
            return web.json_response(
                {"error": f"invalid notify_lang; expected one of {list(i18n.VALID_LANG_PREFS)}"},
                status=400,
            )
        self.store.set_meta("notify_lang", val)
        return web.json_response({
            "ok": True,
            "notify_lang": val,
            "notify_lang_effective": i18n.normalize_lang(val),
        })

    async def handle_threads(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        modem_id = request.query.get("modem_id") or None
        cmap = self.store.contacts_map()
        mlabel = {m["id"]: m["label"] for m in self._list_modems()}
        threads = self.store.list_threads(modem_id=modem_id)
        for t in threads:
            t["contact_name"] = cmap.get(t["peer"], "")
            t["modem_label"] = mlabel.get(t.get("modem_id", "default"), "")
        return web.json_response({"threads": threads})

    async def handle_messages(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        peer = request.query.get("peer")
        modem_id = request.query.get("modem_id") or None
        cmap = self.store.contacts_map()
        return web.json_response({
            "messages": self._enrich_messages(self.store.list_messages(peer=peer, modem_id=modem_id), cmap)
        })

    async def handle_messages_search(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        if request.method == "POST":
            body = await self._read_json_dict(request)
            q = str(body.get("q") or "")
            modem_id = body.get("modem_id") or None
        else:
            q = request.query.get("q", "")
            modem_id = request.query.get("modem_id") or None
        cmap = self.store.contacts_map()
        return web.json_response({
            "messages": self._enrich_messages(self.store.search_messages(q, modem_id=modem_id), cmap)
        })

    async def handle_sms_preview(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        body = await self._read_json_dict(request)
        return web.json_response(segment_info(str(body.get("text") or "")))

    async def handle_sms_send(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        body = await self._read_json_dict(request)
        to = str(body.get("to") or "").strip()
        text = str(body.get("text") or "")
        modem_id = body.get("modem_id") or None
        try:
            if self._is_manager:
                msg = await asyncio.to_thread(self.controller.send_sms, to, text, modem_id)
            else:
                msg = await asyncio.to_thread(self.controller.send_sms, to, text)
            return web.json_response({"ok": True, "message": msg})
        except KeyError as e:
            return web.json_response({"error": str(e)}, status=404)
        except (ValueError, PduError, AtError, UsbError) as e:
            return web.json_response({"error": str(e)}, status=400)

    async def handle_calls(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        modem_id = request.query.get("modem_id") or None
        cmap = self.store.contacts_map()
        mlabel = {m["id"]: m["label"] for m in self._list_modems()}
        calls = self.store.list_calls(modem_id=modem_id)
        for c in calls:
            c["contact_name"] = cmap.get(c["peer"], "")
            c["modem_label"] = mlabel.get(c.get("modem_id", "default"), "")
        return web.json_response({"calls": calls})

    async def handle_contacts(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        return web.json_response({"contacts": self.store.list_contacts()})

    async def handle_contacts_upsert(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        body = await self._read_json_dict(request)
        peer = str(body.get("peer") or "").strip()
        name = str(body.get("name") or "").strip()
        note = str(body.get("note") or "")
        try:
            contact = self.store.upsert_contact(peer, name, note)
            return web.json_response({"ok": True, "contact": contact})
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)

    async def handle_contacts_delete(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        peer = request.match_info.get("peer", "")
        deleted = self.store.delete_contact(peer)
        return web.json_response({"ok": deleted})

    async def handle_logs(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        level = request.query.get("level")
        return web.json_response({"logs": self.log_buffer.get_entries(120, level=level)})

    async def handle_modem_reconnect(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        modem_id = None
        if request.content_length and request.content_length > 0:
            body = await self._read_json_dict(request)
            modem_id = body.get("modem_id") or None
        try:
            if self._is_manager:
                st = await asyncio.to_thread(self.controller.reconnect_usb, modem_id)
            else:
                st = await asyncio.to_thread(self.controller.reconnect_usb)
            return web.json_response({"ok": True, "state": st})
        except KeyError as e:
            return web.json_response({"error": str(e)}, status=404)
        except (AtError, UsbError, NotReady, OSError) as e:
            return web.json_response({"error": str(e)}, status=503)

    async def handle_dial(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        body = await self._read_json_dict(request)
        number = str(body.get("number") or "").strip()
        modem_id = body.get("modem_id") or None
        try:
            if self._is_manager:
                state = await asyncio.to_thread(self.controller.dial, number, modem_id)
            else:
                state = await asyncio.to_thread(self.controller.dial, number)
            return web.json_response({"ok": True, "call": state})
        except KeyError as e:
            return web.json_response({"error": str(e)}, status=404)
        except (ValueError, PduError, AtError, UsbError) as e:
            return web.json_response({"error": str(e)}, status=400)

    async def handle_answer(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        modem_id = None
        if request.content_length and request.content_length > 0:
            body = await self._read_json_dict(request)
            modem_id = body.get("modem_id") or None
        try:
            if self._is_manager:
                state = await asyncio.to_thread(self.controller.answer, modem_id)
            else:
                state = await asyncio.to_thread(self.controller.answer)
            return web.json_response({"ok": True, "call": state})
        except KeyError as e:
            return web.json_response({"error": str(e)}, status=404)
        except (AtError, UsbError) as e:
            return web.json_response({"error": str(e)}, status=400)

    async def handle_hangup(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        modem_id = None
        if request.content_length and request.content_length > 0:
            body = await self._read_json_dict(request)
            modem_id = body.get("modem_id") or None
        try:
            if self._is_manager:
                state = await asyncio.to_thread(self.controller.hangup, modem_id)
            else:
                state = await asyncio.to_thread(self.controller.hangup)
            return web.json_response({"ok": True, "call": state})
        except KeyError as e:
            return web.json_response({"error": str(e)}, status=404)
        except (AtError, UsbError) as e:
            return web.json_response({"error": str(e)}, status=400)

    async def handle_dtmf(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        body = await self._read_json_dict(request)
        digit = str(body.get("digit") or "").strip()
        modem_id = body.get("modem_id") or None
        try:
            if self._is_manager:
                await asyncio.to_thread(self.controller.send_dtmf, digit, modem_id)
            else:
                await asyncio.to_thread(self.controller.send_dtmf, digit)
            return web.json_response({"ok": True})
        except KeyError as e:
            return web.json_response({"error": str(e)}, status=404)
        except (ValueError, AtError, UsbError) as e:
            return web.json_response({"error": str(e)}, status=400)

    async def handle_debug_toggle(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        body = await self._read_json_dict(request)
        raw_enabled = body.get("enabled")
        if not isinstance(raw_enabled, bool):
            return web.json_response({"error": "enabled must be a boolean"}, status=400)
        enabled = raw_enabled
        logger = logging.getLogger("smsgw")
        if enabled and not self.debug_mode:
            self._prev_log_level = logger.level
            logger.setLevel(logging.DEBUG)
        elif not enabled and self.debug_mode:
            logger.setLevel(self._prev_log_level or logging.INFO)
        self.debug_mode = enabled
        log.info("DEBUG mode %s", "enabled" if enabled else "disabled")
        self.on_modem_event("debug.mode", {"enabled": enabled})
        return web.json_response({"ok": True, "debug_mode": self.debug_mode})

    async def handle_debug_at(self, request: web.Request) -> web.Response:
        self._require_debug(request)
        body = await self._read_json_dict(request)
        cmd = str(body.get("cmd") or "").strip()
        modem_id = body.get("modem_id") or None
        if not cmd:
            return web.json_response({"error": "AT command cannot be empty"}, status=400)
        try:
            if self._is_manager:
                lines = await asyncio.to_thread(self.controller.debug_at, cmd, modem_id)
            else:
                lines = await asyncio.to_thread(self.controller.debug_at, cmd)
            return web.json_response({"ok": True, "cmd": cmd, "lines": lines})
        except KeyError as e:
            return web.json_response({"error": str(e)}, status=404)
        except (ForbiddenCommand, AtError, UsbError, OSError) as e:
            return web.json_response({"error": str(e)}, status=400)

    async def handle_debug_usb(self, request: web.Request) -> web.Response:
        self._require_debug(request)
        info = await asyncio.to_thread(self.controller.debug_usb_info)
        return web.json_response({"ok": True, "usb": info})

    async def handle_debug_action(self, request: web.Request) -> web.Response:
        self._require_debug(request)
        body = await self._read_json_dict(request)
        action = str(body.get("action") or "").strip()
        modem_id = body.get("modem_id") or None
        try:
            if self._is_manager:
                res = await asyncio.to_thread(self.controller.debug_action, action, modem_id)
            else:
                res = await asyncio.to_thread(self.controller.debug_action, action)
            return web.json_response(res)
        except KeyError as e:
            return web.json_response({"error": str(e)}, status=404)
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        except NotReady as e:
            return web.json_response({"error": str(e)}, status=409)
        except (AtError, UsbError, OSError) as e:
            return web.json_response({"error": str(e)}, status=503)

    async def handle_debug_snapshot(self, request: web.Request) -> web.Response:
        self._require_debug(request)
        modem_id = request.query.get("modem_id") or None
        try:
            if self._is_manager:
                snap = self.controller.debug_snapshot(modem_id)
            else:
                snap = self.controller.debug_snapshot()
        except KeyError as e:
            return web.json_response({"error": str(e)}, status=404)
        snap["server"] = {
            "active_sessions": len(self._sessions),
            "event_clients": len(self._event_clients),
            "has_audio_owner": self._audio_owner is not None,
            "dropped_audio_rx": self.dropped_audio_rx,
            "debug_mode": self.debug_mode,
        }
        return web.json_response({"ok": True, "snapshot": snap})

    async def handle_debug_logs_clear(self, request: web.Request) -> web.Response:
        self._require_debug(request)
        self.log_buffer.clear()
        return web.json_response({"ok": True})

    def _session_valid(self, sid: Optional[str]) -> bool:
        if sid is None:
            return True  # Bearer token auth
        exp = self._sessions.get(sid)
        return exp is not None and time.time() < exp

    async def handle_ws_events(self, request: web.Request) -> web.WebSocketResponse:
        sid = self._require_auth(request)
        self._check_ws_origin(request)
        ws = web.WebSocketResponse(heartbeat=25.0, max_msg_size=16384)
        await ws.prepare(request)
        self._event_clients[ws] = sid
        try:
            await ws.send_str(json.dumps({"type": "status", "data": self._get_state()}))
            async for msg in ws:
                if not self._session_valid(sid):
                    await ws.close(code=4000, message=b"session expired")
                    break
                if msg.type == WSMsgType.ERROR:
                    break
        finally:
            self._event_clients.pop(ws, None)
        return ws

    async def handle_ws_audio(self, request: web.Request) -> web.WebSocketResponse:
        sid = self._require_auth(request)
        self._check_ws_origin(request)
        target_modem = request.query.get("modem_id") or None
        if target_modem == "all":
            target_modem = None
        if self._is_manager:
            modems = self._list_modems()
            if target_modem is None:
                if len(modems) == 1:
                    target_modem = modems[0]["id"]
                else:
                    return web.json_response({"error": "explicit modem_id required for audio"}, status=400)
            elif not any(m["id"] == target_modem for m in modems):
                return web.json_response({"error": f"unknown modem_id: {target_modem}"}, status=404)
        elif target_modem is None:
            modems = self._list_modems()
            if modems:
                target_modem = modems[0]["id"]
        ws = web.WebSocketResponse(heartbeat=20.0, max_msg_size=MAX_AUDIO_FRAME_BYTES)
        await ws.prepare(request)

        lock = self._audio_lock or asyncio.Lock()
        async with lock:
            prev = self._audio_owner
            out_q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=15)
            self._audio_gen += 1
            my_gen = self._audio_gen
            self._audio_owner = ws
            self._audio_owner_sid = sid
            self._audio_owner_modem = target_modem
            self._audio_queue = out_q
            if prev is not None and not prev.closed:
                try:
                    await prev.close(code=4001, message=b"audio taken over by another tab")
                except Exception:  # noqa: BLE001
                    pass

        async def _sender() -> None:
            try:
                while not ws.closed and self._audio_owner is ws and self._audio_gen == my_gen:
                    if not self._session_valid(sid):
                        await ws.close(code=4000, message=b"session expired")
                        break
                    chunk = await out_q.get()
                    if self._audio_owner is ws and self._audio_gen == my_gen:
                        await ws.send_bytes(chunk)
            except (asyncio.CancelledError, ConnectionResetError, RuntimeError):
                pass

        sender_task = asyncio.create_task(_sender())
        try:
            async for msg in ws:
                if not self._session_valid(sid):
                    await ws.close(code=4000, message=b"session expired")
                    break
                if msg.type == WSMsgType.BINARY:
                    if self._audio_owner is not ws:
                        continue
                    data = msg.data
                    if not data or len(data) > MAX_AUDIO_FRAME_BYTES or (len(data) % 2 != 0):
                        continue
                    if self._is_manager:
                        self.controller.push_audio_tx(data, target_modem)
                    elif self.controller.get_state()["call"]["state"] != "idle":
                        self.controller.push_audio_tx(data)
                elif msg.type == WSMsgType.ERROR:
                    break
        finally:
            sender_task.cancel()
            try:
                await sender_task
            except asyncio.CancelledError:
                pass
            if self._audio_owner is ws:
                self._audio_owner = None
                self._audio_owner_sid = None
                self._audio_owner_modem = None
                self._audio_queue = None
        return ws


def build_ssl_context(tls_auto: bool, cert_dir: str, extra_ips: list[str]) -> tuple[Optional[ssl.SSLContext], Optional[str]]:
    if not tls_auto:
        return None, None
    cert_path, key_path, ca_cert_path = ensure_tls_cert(cert_dir, extra_ips=extra_ips)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert_path, key_path)
    return ctx, ca_cert_path

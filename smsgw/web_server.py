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

from .pdu import PduError
from .pdu_submit import segment_info
from .store import Store
from .usbat import AtError, UsbError
from .voice import PhoneController, SimulatedPhoneController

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
        controller: PhoneController | SimulatedPhoneController,
        token: str,
        ca_cert_path: Optional[str] = None,
        secure_cookie: bool = False,
    ):
        self.store = store
        self.controller = controller
        self.token = token
        self.ca_cert_path = ca_cert_path
        self.secure_cookie = secure_cookie
        self._loop: Optional[asyncio.AbstractEventLoop] = None

        # Revocable session tokens (sid -> expires_at) and per-session WS tracking
        self._sessions: Dict[str, float] = {}
        self._login_fails: Dict[str, Deque[float]] = defaultdict(deque)
        self._event_clients: Dict[web.WebSocketResponse, Optional[str]] = {}

        # Single active audio owner + bounded outgoing PCM queue (backpressure)
        self._audio_owner: Optional[web.WebSocketResponse] = None
        self._audio_owner_sid: Optional[str] = None
        self._audio_queue: Optional[asyncio.Queue[bytes]] = None
        self.dropped_audio_rx: int = 0

        self.app = self._build_app()

    def attach_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    # -- callbacks from modem thread --------------------------------------
    def on_modem_event(self, event_type: str, payload: Dict[str, Any]) -> None:
        if self._loop is None or self._loop.is_closed():
            return
        msg = json.dumps({"type": event_type, "data": payload})
        try:
            asyncio.run_coroutine_threadsafe(self._broadcast_event(msg), self._loop)
        except RuntimeError:
            pass

    def on_modem_audio_rx(self, pcm_bytes: bytes) -> None:
        if self._loop is None or self._loop.is_closed() or self._audio_queue is None:
            return
        try:
            self._loop.call_soon_threadsafe(self._enqueue_audio_rx, pcm_bytes)
        except RuntimeError:
            pass

    def _enqueue_audio_rx(self, pcm_bytes: bytes) -> None:
        q = self._audio_queue
        if q is None:
            return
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
        for ws in list(self._event_clients.keys()):
            try:
                await ws.send_str(text)
            except Exception:  # noqa: BLE001
                dead.append(ws)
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
        app = web.Application()
        app.router.add_get("/", self.handle_index)
        app.router.add_get("/ca.crt", self.handle_ca_cert)
        app.router.add_get("/manifest.json", self.handle_static("manifest.json", "application/manifest+json"))
        app.router.add_get("/styles.css", self.handle_static("styles.css", "text/css"))
        app.router.add_get("/app.js", self.handle_static("app.js", "application/javascript"))
        app.router.add_get("/pcm-worklet.js", self.handle_static("pcm-worklet.js", "application/javascript"))

        app.router.add_get("/api/health", self.handle_health)
        app.router.add_get("/api/auth", self.handle_auth_check)
        app.router.add_post("/api/login", self.handle_login)
        app.router.add_post("/api/logout", self.handle_logout)

        app.router.add_get("/api/status", self.handle_status)
        app.router.add_get("/api/threads", self.handle_threads)
        app.router.add_get("/api/messages", self.handle_messages)
        app.router.add_post("/api/sms/send", self.handle_sms_send)
        app.router.add_post("/api/sms/preview", self.handle_sms_preview)
        app.router.add_get("/api/calls", self.handle_calls)
        app.router.add_post("/api/call/dial", self.handle_dial)
        app.router.add_post("/api/call/answer", self.handle_answer)
        app.router.add_post("/api/call/hangup", self.handle_hangup)
        app.router.add_post("/api/call/dtmf", self.handle_dtmf)
        app.router.add_post("/api/sim/incoming", self.handle_sim_incoming)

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
        health = self.controller.get_health()
        health["dropped_audio_rx"] = self.dropped_audio_rx
        return web.json_response(health, status=200 if health.get("ok") else 503)

    async def handle_auth_check(self, request: web.Request) -> web.Response:
        ok, _sid = self._authenticate(request)
        return web.json_response({
            "authenticated": ok,
            "has_ca_cert": bool(self.ca_cert_path and os.path.exists(self.ca_cert_path)),
        })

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

    async def handle_status(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        return web.json_response(self.controller.get_state())

    async def handle_threads(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        return web.json_response({"threads": self.store.list_threads()})

    async def handle_messages(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        peer = request.query.get("peer")
        return web.json_response({"messages": self.store.list_messages(peer=peer)})

    async def handle_sms_preview(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        body = await self._read_json_dict(request)
        return web.json_response(segment_info(str(body.get("text") or "")))

    async def handle_sms_send(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        body = await self._read_json_dict(request)
        to = str(body.get("to") or "").strip()
        text = str(body.get("text") or "")
        try:
            msg = await asyncio.to_thread(self.controller.send_sms, to, text)
            return web.json_response({"ok": True, "message": msg})
        except (ValueError, PduError, AtError, UsbError) as e:
            return web.json_response({"error": str(e)}, status=400)

    async def handle_calls(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        return web.json_response({"calls": self.store.list_calls()})

    async def handle_dial(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        body = await self._read_json_dict(request)
        number = str(body.get("number") or "").strip()
        try:
            state = await asyncio.to_thread(self.controller.dial, number)
            return web.json_response({"ok": True, "call": state})
        except (ValueError, PduError, AtError, UsbError) as e:
            return web.json_response({"error": str(e)}, status=400)

    async def handle_answer(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        try:
            state = await asyncio.to_thread(self.controller.answer)
            return web.json_response({"ok": True, "call": state})
        except (AtError, UsbError) as e:
            return web.json_response({"error": str(e)}, status=400)

    async def handle_hangup(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        try:
            state = await asyncio.to_thread(self.controller.hangup)
            return web.json_response({"ok": True, "call": state})
        except (AtError, UsbError) as e:
            return web.json_response({"error": str(e)}, status=400)

    async def handle_dtmf(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        body = await self._read_json_dict(request)
        digit = str(body.get("digit") or "").strip()
        try:
            await asyncio.to_thread(self.controller.send_dtmf, digit)
            return web.json_response({"ok": True})
        except (ValueError, AtError, UsbError) as e:
            return web.json_response({"error": str(e)}, status=400)

    async def handle_sim_incoming(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        if not isinstance(self.controller, SimulatedPhoneController):
            return web.json_response({"error": "simulator mode is not enabled"}, status=403)
        body = await self._read_json_dict(request)
        kind = str(body.get("kind") or "call")
        peer = str(body.get("peer") or "+14155550199")
        try:
            if kind == "sms":
                text = str(body.get("text") or "模拟测试短信：您的验证码是 829401")
                msg = self.controller.trigger_incoming_sms(peer, text)
                return web.json_response({"ok": True, "message": msg})
            state = self.controller.trigger_incoming_call(peer)
            return web.json_response({"ok": True, "call": state})
        except (ValueError, PduError, AtError) as e:
            return web.json_response({"error": str(e)}, status=400)

    async def handle_ws_events(self, request: web.Request) -> web.WebSocketResponse:
        sid = self._require_auth(request)
        self._check_ws_origin(request)
        ws = web.WebSocketResponse(heartbeat=25.0, max_msg_size=16384)
        await ws.prepare(request)
        self._event_clients[ws] = sid
        try:
            await ws.send_str(json.dumps({"type": "status", "data": self.controller.get_state()}))
            async for msg in ws:
                if msg.type == WSMsgType.ERROR:
                    break
        finally:
            self._event_clients.pop(ws, None)
        return ws

    async def handle_ws_audio(self, request: web.Request) -> web.WebSocketResponse:
        sid = self._require_auth(request)
        self._check_ws_origin(request)
        ws = web.WebSocketResponse(heartbeat=20.0, max_msg_size=MAX_AUDIO_FRAME_BYTES)
        await ws.prepare(request)

        # Single-owner policy: cleanly replace any previous audio client
        prev = self._audio_owner
        if prev is not None and not prev.closed:
            try:
                await prev.close(code=4001, message=b"audio taken over by another tab")
            except Exception:  # noqa: BLE001
                pass

        out_q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=15)
        self._audio_owner = ws
        self._audio_owner_sid = sid
        self._audio_queue = out_q

        async def _sender() -> None:
            try:
                while not ws.closed:
                    chunk = await out_q.get()
                    await ws.send_bytes(chunk)
            except (asyncio.CancelledError, ConnectionResetError, RuntimeError):
                pass

        sender_task = asyncio.create_task(_sender())
        try:
            async for msg in ws:
                if msg.type == WSMsgType.BINARY:
                    data = msg.data
                    if not data or len(data) > MAX_AUDIO_FRAME_BYTES or (len(data) % 2 != 0):
                        continue
                    if self.controller.get_state()["call"]["state"] != "idle":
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
                self._audio_queue = None
        return ws


def build_ssl_context(tls_auto: bool, cert_dir: str, extra_ips: list[str]) -> tuple[Optional[ssl.SSLContext], Optional[str]]:
    if not tls_auto:
        return None, None
    cert_path, key_path, ca_cert_path = ensure_tls_cert(cert_dir, extra_ips=extra_ips)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert_path, key_path)
    return ctx, ca_cert_path

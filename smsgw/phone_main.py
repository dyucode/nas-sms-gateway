"""Entrypoint for NAS Remote Phone Gateway (voice calls + SMS + cross-platform Web App).

Run with ``python -m smsgw.phone_main``.
CLI utilities:
  ``python -m smsgw.phone_main --show-token``    Print active login token (generates a random one if unset)
  ``python -m smsgw.phone_main --rotate-token``  Generate and save a fresh random login token
Set ``DEBUG_MODE=1`` to start with backend debug diagnostics enabled.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
from typing import List, Optional

from aiohttp import web
from aiohttp.abc import AbstractAccessLogger


class _NoQueryAccessLogger(AbstractAccessLogger):
    """Access logger that omits URL query strings so sensitive params never hit logs."""

    def log(self, request: web.BaseRequest, response: web.StreamResponse, time: float) -> None:
        self.logger.info(
            '%s "%s %s %s" %s %s',
            request.remote or "-",
            request.method,
            request.path,
            f"HTTP/{request.version.major}.{request.version.minor}",
            response.status,
            response.body_length,
        )

from .chat import ChatClient, ChatError
from .main import Config
from .modems import ModemManager
from .store import Store
from .telegram import TelegramClient, TelegramError
from .voice import DeliveryWorker, RecentLogBuffer
from .web_server import RemotePhoneWebServer, build_ssl_context, load_or_create_token, rotate_token

log = logging.getLogger("smsgw.phone")


def _nonempty_file(path: str) -> bool:
    if not path or not os.path.exists(path):
        return False
    try:
        with open(path, "r", encoding="utf-8") as f:
            return bool(f.read().strip())
    except OSError:
        return False


def _resolve_secret_path(primary: str, alt: str) -> str:
    """Prefer ``primary`` if it contains non-whitespace text, otherwise fall back to ``alt``."""
    if _nonempty_file(primary):
        return primary
    if _nonempty_file(alt):
        return alt
    return primary


def _build_delivery_worker(cfg: Config, store: Store) -> DeliveryWorker:
    webhook_file = _resolve_secret_path(cfg.webhook_file, cfg.webhook_file + ".txt")
    telegram_file = _resolve_secret_path(cfg.telegram_file, cfg.telegram_file + ".txt")

    chat = None
    failed_mask = 0
    if os.path.exists(webhook_file) and os.path.getsize(webhook_file) > 0:
        try:
            with open(webhook_file, "r", encoding="utf-8") as f:
                chat = ChatClient(f.read(), ca_file=cfg.ca_file, insecure_tls=cfg.insecure_tls)
            log.info("Synology Chat delivery enabled (%s)", chat.host)
        except (OSError, ChatError) as e:
            failed_mask |= DeliveryWorker.CHAT_BIT
            log.warning("Synology Chat misconfigured (preserving pending outbox): %s", e)

    telegram = None
    if os.path.exists(telegram_file) and os.path.getsize(telegram_file) > 0:
        try:
            telegram = TelegramClient.from_file(telegram_file, ca_file=cfg.ca_file)
            log.info("Telegram delivery enabled")
        except TelegramError as e:
            failed_mask |= DeliveryWorker.PUSH_BIT
            log.warning("Telegram misconfigured (preserving pending outbox): %s", e)

    return DeliveryWorker(
        store,
        retention_days=cfg.retention_days,
        chat=chat,
        telegram=telegram,
        failed_channel_mask=failed_mask,
        cfg=cfg,
    )


def _token_paths(cfg: Config) -> tuple[Optional[str], str, str, str]:
    token_env = os.environ.get("WEB_TOKEN")
    token_file = os.environ.get("WEB_TOKEN_FILE", "/run/secrets/web_token")
    alt_token_file = token_file + ".txt" if not token_file.endswith(".txt") else token_file
    fallback_path = os.path.join(os.path.dirname(cfg.db_path) or ".", "web_token.txt")
    return token_env, token_file, alt_token_file, fallback_path


async def _serve() -> int:
    cfg = Config.from_env()
    host = os.environ.get("WEB_HOST", "0.0.0.0")
    port = int(os.environ.get("WEB_PORT", "8443"))
    tls_auto = os.environ.get("TLS_AUTO", "1") == "1"
    tls_dir = os.environ.get("TLS_DIR", os.path.join(os.path.dirname(cfg.db_path) or ".", "tls"))
    tls_sans = [s for s in os.environ.get("TLS_SANS", "").split(",") if s.strip()]
    debug_mode = os.environ.get("DEBUG_MODE", "0") == "1"
    pcm_iface = int(os.environ.get("USB_PCM_IFACE", "1"))

    # Safety stop: prevent legacy SIMULATE_MODEM=1 configs from silently talking to real hardware.
    if os.environ.get("SIMULATE_MODEM", "0").strip().lower() in ("1", "true", "yes"):
        log.error(
            "SIMULATE_MODEM is no longer supported in production. "
            "Refusing to start so real USB hardware is never accessed unexpectedly."
        )
        return 2

    if debug_mode and "LOG_LEVEL" not in os.environ:
        logging.getLogger("smsgw").setLevel(logging.DEBUG)

    os.makedirs(os.path.dirname(cfg.db_path) or ".", exist_ok=True)
    store = Store(cfg.db_path)
    token_env, token_file, alt_token_file, fallback_path = _token_paths(cfg)
    token = load_or_create_token(token_env, token_file, fallback_path, alt_token_file=alt_token_file)
    delivery = _build_delivery_worker(cfg, store)

    server_holder: dict[str, Optional[RemotePhoneWebServer]] = {"srv": None}

    def on_event(ev_type: str, payload: dict) -> None:
        srv = server_holder["srv"]
        if srv:
            srv.on_modem_event(ev_type, payload)

    def on_audio_rx(modem_id: str, pcm: bytes) -> None:
        srv = server_holder["srv"]
        if srv:
            srv.on_modem_audio_rx(pcm, modem_id=modem_id)

    controller = ModemManager(
        cfg,
        store,
        on_event=on_event,
        on_audio_rx=on_audio_rx,
        delivery=delivery,
        pcm_iface=pcm_iface,
    )

    ssl_ctx, ca_cert_path = build_ssl_context(tls_auto, tls_dir, tls_sans)
    log_buffer = RecentLogBuffer(maxlen=300)
    logging.getLogger("smsgw").addHandler(log_buffer)
    server = RemotePhoneWebServer(
        store,
        controller,
        token,
        ca_cert_path=ca_cert_path,
        secure_cookie=ssl_ctx is not None,
        log_buffer=log_buffer,
        debug_mode=debug_mode,
    )
    server_holder["srv"] = server
    loop = asyncio.get_running_loop()
    server.attach_loop(loop)

    runner = web.AppRunner(
        server.app,
        access_log_class=_NoQueryAccessLogger,
    )
    await runner.setup()
    site = web.TCPSite(runner, host, port, ssl_context=ssl_ctx)
    await site.start()
    controller.start()

    scheme = "https" if ssl_ctx else "http"
    log.info("NAS Remote Phone listening on %s://%s:%d", scheme, host, port)

    stop_event = asyncio.Event()

    def _stop(*_args) -> None:
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _stop)
        except NotImplementedError:
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(_stop))

    await stop_event.wait()
    log.info("shutting down NAS Remote Phone...")
    await server.close_all_websockets()
    await runner.cleanup()
    await asyncio.to_thread(controller.stop)
    store.close()
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    cfg = Config.from_env()
    if "--rotate-token" in args:
        token_env, token_file, alt_token_file, fallback_path = _token_paths(cfg)
        if token_env and token_env.strip():
            print("error: WEB_TOKEN environment variable is set; unset or change it to rotate the token",
                  file=sys.stderr)
            return 1
        for src in (token_file, alt_token_file):
            if src and _nonempty_file(src):
                print(f"error: token is overridden by secret file {src}; update or remove it to rotate",
                      file=sys.stderr)
                return 1
        print(rotate_token(fallback_path))
        return 0
    if "--show-token" in args:
        token_env, token_file, alt_token_file, fallback_path = _token_paths(cfg)
        print(load_or_create_token(token_env, token_file, fallback_path, alt_token_file=alt_token_file))
        return 0
    return asyncio.run(_serve())


if __name__ == "__main__":
    raise SystemExit(main())

# NAS Remote Phone — Setup & Operations Guide

> Run one or more USB 4G LTE modems inside a single Docker container on your NAS. Access VoLTE voice calls, two-way SMS, OTP codes, and diagnostics from any modern browser over your LAN or private VPN (WireGuard / Tailscale).

---

## 1. Deploy to a NAS (Synology DSM / Docker)

> **Before starting with a personal SIM:** `docker-compose.phone.yml` defaults to `DELETE_DELIVERED=1` so modem storage slots stay free once messages are recorded and forwarded. Set `DELETE_DELIVERED: "0"` if you want to keep existing SMS on your SIM card during initial testing.
>
> Only one container can claim a given USB dongle at a time. Stop the receive-only `smsgw` container before starting `nas-remote-phone`.

1. Pull the prebuilt multi-arch (`linux/amd64` + `linux/arm64`) image `dyucode/nas-remote-phone:latest` from **Docker Hub** (also mirrored at `ghcr.io/dyucode/nas-remote-phone:latest`), or search `dyucode/nas-remote-phone` in **Synology Container Manager → Registry**. Then create a folder on your NAS (for example `/volume1/docker/nas-remote-phone`) and save `docker-compose.phone.yml` inside it.
2. *(Optional)* Add notification secrets into `./secrets/` (`chmod 600`):
   - `secrets/chat_webhook_url.txt`: Synology Chat incoming webhook URL (one line).
   - `secrets/telegram.txt`: line 1 = bot token from `@BotFather`, line 2 = your chat ID.
   - `secrets/web_token.txt`: **optional** — omit it to let the gateway auto-generate a cryptographically random token in `/data/web_token.txt`.
3. Update `TLS_SANS` in `docker-compose.phone.yml` to match your NAS LAN/VPN IP and hostname:
   ```yaml
   TLS_SANS: "${TLS_SANS:-192.168.1.100,nas.local}"
   ```
   *(Optional: bind `"192.168.1.100:8443:8443"` instead of `"8443:8443"` to restrict access to a single LAN/VPN interface.)*
4. Start the container:
   ```bash
   docker compose -f docker-compose.phone.yml up -d
   ```
   *(Prefer building from source? Run `git clone https://github.com/dyucode/nas-remote-phone.git`, uncomment the `build:` block in `docker-compose.phone.yml`, and run `docker compose -f docker-compose.phone.yml up -d --build`.)*
5. Retrieve your random access token:
   ```bash
   docker exec nas-remote-phone python -m smsgw.phone_main --show-token
   ```
   Rotate it anytime:
   ```bash
   docker exec nas-remote-phone python -m smsgw.phone_main --rotate-token
   docker restart nas-remote-phone
   ```
6. Open `https://<NAS-IP>:8443` while connected to your LAN or VPN.

---

## 2. Multi-SIM / Multi-Dongle Setup

`ModemManager` automatically discovers all matching USB 4G dongles (`USB_VID:USB_PID`, default `2ca3:4006`) and assigns each a stable logical ID based on its physical USB port path (`bus-port1.port2`):

- **One container, one port (`:8443`), one token, one TLS certificate.**
- **Isolated history & supervision:** SMS threads, call logs, PDU deduplication, 24h RF signal history, `FIRST_RUN_BACKLOG`, and outage/recovery alerts are tracked independently per SIM.
- **Friendly labels:** Open **Settings → SIM & Modem Lines** to assign aliases (e.g. `US Primary`, `Backup SIM`) and optional phone numbers. Labels appear on the sidebar switcher, Overview cards, call/SMS badges, and forwarded Chat/Telegram alerts.
- **Hot-plugging:** Periodic scanning checks for newly connected dongles every 15s (or trigger **Scan Modems** immediately inside DEBUG Mode).

### Hardware Recommendations for 2+ Dongles

1. **Powered USB 3.0 Hub (5V / 3A–5A):** 4G transmit bursts draw up to 1.5–2A per stick. Passive bus-powered hubs frequently cause sudden disconnects during calls.
2. **Physical spacing:** Space dongles 5–10 cm apart (wide-pitch hub or short USB extension cables) to reduce RF interference and heat.

---

## 3. Trust the Local Root CA (Remove "Not secure")

On first startup, the container creates a private ECDSA Root CA (`/data/tls/ca.crt`) and signs a leaf certificate matching `TLS_SANS`.

Verify the Root CA SHA-256 fingerprint over a trusted NAS shell before installing it:

```bash
docker exec nas-remote-phone cat /data/tls/ca.crt | openssl x509 -noout -fingerprint -sha256
```

Download `https://<NAS-IP>:8443/ca.crt` and trust it once per device:

- **Windows:** Double-click `ca.crt` → **Install Certificate** → **Current User** → **Trusted Root Certification Authorities** → restart browser.
- **macOS:** Double-click `ca.crt` → **Keychain Access** → open **NAS Remote Phone Local Root CA** → **Trust** → **Always Trust**.
- **iOS:** Open `/ca.crt` in Safari → **Settings → Profile Downloaded** → install → **Settings → General → About → Certificate Trust Settings** → enable toggle.

Protect `/data/tls/ca.key` inside the Docker volume — anyone with that private key can sign certificates trusted by devices that installed `ca.crt`.

---

## 4. DEBUG Mode & Diagnostics

Enable **DEBUG Mode** in **Settings → Developer & Debug Mode** (or set `DEBUG_MODE=1` on startup) to unlock the toolbox under **Diagnostics**:

- **Read-Only AT Console:** strict allow-list (`AT`, `ATI`, `AT+CPIN?`, `AT+CSQ`, `AT+CREG?`, `AT+CEREG?`, `AT+COPS?`, `AT+GSN`, `AT+QCCID`, `AT+QCFG="ims"`, `AT+QENG="servingcell"`, `AT+CLCC`, `AT+CPMS?`, `AT+QAUDMOD?`). Calling, SMS sending, deleting, and NV writes are blocked.
- **USB Scanner & Modem Rescan:** inspect detected `vid:pid` devices & port paths, or rescan hot-plugged dongles immediately.
- **Background Actions:** trigger `poll_network`, `poll_sms`, `flush_outbox`, `test_notify`, or `reconnect_usb` (refuses during active calls).
- **Sanitized Snapshot Export:** download a JSON snapshot with redacted `call.peer`, classified URC event kinds, coarse error labels, and zero secrets or SMS plaintext.
- **Leveled Log Buffer:** captures the last 300 entries in memory with `ALL` / `DEBUG` / `INFO` / `WARNING` / `ERROR` filters and a Clear button.

---

## 5. Internationalization (i18n)

- **Web UI:** defaults to **Follow System** (`navigator.languages`) and switches live across `English`, `简体中文`, `繁體中文`, and `日本語` from the login card, top bar, or **Settings**.
- **Push Alerts:** set `NOTIFY_LANG=auto|en|zh-CN|zh-TW|ja` in `docker-compose.phone.yml`, or change **Settings → Push Alert Language** at runtime (`POST /api/settings/lang`). Applies consistently to both Synology Chat and Telegram.
- **OTP Extraction:** supports English, Simplified/Traditional Chinese, Japanese, Spanish, German, French, and Italian verification-code SMS formats.

---

## 6. Health, Supervision & Backups

Check container health directly:

```bash
curl --cacert ca.crt https://<NAS-IP>:8443/api/health
```

The public endpoint returns minimal fields only (`ok`, `modem_connected`, `loop_alive`, `pending_outbox`, `modem_count`, `modems_online`). Detailed RF metrics, logs, and diagnostics require authentication.

Configured Chat/Telegram channels automatically receive:
- Startup notice (`STARTUP_NOTICE`, rate-limited by `STARTUP_NOTICE_GAP`)
- Per-modem outage & recovery alerts (`ALERT_AFTER`, default `300` s)
- Overdue SMS delivery & recovery (`DELIVERY_ALERT_AFTER`, default `900` s; repeat `ALERT_REPEAT`, default `86400` s)
- Per-modem storage nearly full & recovery (`STORAGE_ALERT_PCT`, default `80`%)
- Optional dead-man's-switch heartbeat (`HEARTBEAT_URL`, every `HEARTBEAT_INTERVAL`, default `300` s) — pings only when every tracked modem is fresh and healthy.

### Backups & Upgrades

Back up the persistent `/data` Docker volume (`phone.db`, `web_token.txt`, `tls/`) plus `./secrets/`.
Upgrading from `v1.0.0` automatically migrates `phone.db` in place while keeping existing records under `default`. Note that `SIMULATE_MODEM=1` is no longer supported and intentionally exits with code `2` so obsolete configs cannot accidentally touch real SIM hardware.

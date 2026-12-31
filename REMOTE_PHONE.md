# NAS Remote Phone — Setup & Operations Guide

> Works on **macOS, iOS, Windows, and Android** via any modern browser over your LAN or private VPN (WireGuard / Tailscale). No host kernel USB serial or audio drivers required.

## 1. Local Simulator Quick Try (No SIM Needed)

Test dialing, simulated incoming calls, DTMF tones, two-way SMS, and live microphone echo loopback before using a real SIM:

Install dependencies first (`pip install -r requirements-dev.txt`), then start the simulator bound to localhost:

```powershell
# Windows (PowerShell)
$env:SIMULATE_MODEM = "1"
$env:WEB_HOST = "127.0.0.1"
$env:DB_PATH = ".\data-sim\phone.db"
$env:TLS_AUTO = "0"
python -m smsgw.phone_main --show-token   # prints your auto-generated random login token
python -m smsgw.phone_main
```

```bash
# macOS / Linux
SIMULATE_MODEM=1 WEB_HOST=127.0.0.1 DB_PATH=./data-sim/phone.db TLS_AUTO=0 python -m smsgw.phone_main --show-token
SIMULATE_MODEM=1 WEB_HOST=127.0.0.1 DB_PATH=./data-sim/phone.db TLS_AUTO=0 python -m smsgw.phone_main
```

Open `http://localhost:8443` and paste the random token printed above. Click **模拟来电** or **模拟来信** in the top bar to test calls and SMS.

---

## 2. Deploy to a NAS (Synology DSM / Docker)

> **Only one container can access the USB 4G dongle at a time.** If the receive-only `smsgw` container is running, stop it before starting `nas-remote-phone` with `SIMULATE_MODEM=0`.

1. Copy this project folder to your NAS (for example `/volume1/docker/nas-remote-phone`).
2. *(Optional)* Add notification secrets into `./secrets/` (`chmod 600`):
   - `secrets/chat_webhook_url.txt`: Synology Chat incoming webhook URL (one line).
   - `secrets/telegram.txt`: line 1 = bot token (`@BotFather`), line 2 = your chat ID.
   - `secrets/web_token.txt`: **optional** — omit it to let the gateway automatically generate a cryptographically random password in `/data/web_token.txt`.
3. Update `TLS_SANS` in `docker-compose.phone.yml` to match your NAS LAN/VPN IP and hostname:
   ```yaml
   TLS_SANS: "${TLS_SANS:-<NAS-LAN-IP>,nas.local}"
   ```
4. Build and start:
   ```bash
   docker compose -f docker-compose.phone.yml up -d --build
   ```
5. Fetch your random login token:
   ```bash
   docker exec nas-remote-phone python -m smsgw.phone_main --show-token
   ```
   To rotate it later:
   ```bash
   docker exec nas-remote-phone python -m smsgw.phone_main --rotate-token
   docker restart nas-remote-phone
   ```
6. Open `https://<NAS-LAN-IP>:8443` while connected to your LAN or VPN.

---

## 3. Trust the Local Root CA (Remove "Not secure")

Browsers require HTTPS to grant microphone access. On first startup, `nas-remote-phone` creates a private ECDSA Root CA (`/data/tls/ca.crt`) and issues a CA-signed server certificate matching `TLS_SANS`.

Download `https://<NAS-LAN-IP>:8443/ca.crt` (or copy `/data/tls/ca.crt` out of the Docker volume) and trust it once per device:

- **Windows:** Double-click `ca.crt` → **Install Certificate** → **Current User** → **Place all certificates in the following store** → **Trusted Root Certification Authorities** → restart browser.
- **macOS:** Double-click `ca.crt` → **Keychain Access** → open **NAS Remote Phone Local Root CA** → expand **Trust** → select **Always Trust**.
- **iOS:** Open `/ca.crt` in Safari → **Settings → Profile Downloaded** → install → **Settings → General → About → Certificate Trust Settings** → enable trust.

---

## 4. Health Monitoring & Alerts

Check container health directly:
```bash
curl -k https://<NAS-LAN-IP>:8443/api/health
```
Returns HTTP `200` with `ok: true` when the modem loop is alive and AT communication is fresh (`503` when degraded).

All `smsgw` supervision alerts work out of the box when Chat or Telegram secrets are configured:
- Startup notice (`STARTUP_NOTICE`, rate-limited by `STARTUP_NOTICE_GAP`)
- Modem/SIM outage & recovery (`ALERT_AFTER`, default `300` s)
- Overdue SMS delivery & recovery (`DELIVERY_ALERT_AFTER`, default `900` s; repeat `ALERT_REPEAT`, default `86400` s)
- Modem storage nearly full & recovery (`STORAGE_ALERT_PCT`, default `80`%)
- Optional external dead-man's-switch heartbeat (`HEARTBEAT_URL`, every `HEARTBEAT_INTERVAL`, default `300` s)

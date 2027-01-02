<div align="center">

# NAS Remote Phone

**Your SIM cards at home. Your phone anywhere.**

Turn your **Synology NAS (DSM 7)**, Docker, or Linux host and **DJI 1st-gen 4G USB modules (Quectel EG25-G / QDC507, `2ca3:4006`)** into a self-hosted **multi-SIM VoLTE web phone & SMS gateway**.
Make browser-based remote calls, chat over two-way SMS, copy OTP verification codes in one click, and forward alerts to Synology Chat or Telegram via driverless `libusb`/`pyusb` — no kernel serial/audio drivers required.

[![Release](https://img.shields.io/github/v/release/dyucode/nas-remote-phone?style=flat-square&color=2563eb)](https://github.com/dyucode/nas-remote-phone/releases/latest)
[![Docker Hub](https://img.shields.io/docker/pulls/dyucode/nas-remote-phone?style=flat-square&logo=docker&logoColor=white&color=2496ed)](https://hub.docker.com/r/dyucode/nas-remote-phone)
[![License: MIT](https://img.shields.io/badge/license-MIT-64748b?style=flat-square)](LICENSE)
[![Python 3.12](https://img.shields.io/badge/python-3.12-3776ab?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![Docker Compose](https://img.shields.io/badge/docker-compose-2496ed?style=flat-square&logo=docker&logoColor=white)](docker-compose.phone.yml)

[See It in Action](#see-it-in-action) · [Features](#what-you-can-do) · [Hardware](#supported-hardware) · [Quick Start](#quick-start) · [Security](#security--privacy) · [Operations Guide](REMOTE_PHONE.md)

<br />

<img src="https://raw.githubusercontent.com/dyucode/nas-remote-phone/main/docs/assets/hero-banner.jpg" alt="NAS Remote Phone — home NAS with dual USB 4G LTE modems connected to laptop and smartphone" width="100%" />

<p><sub>Tested on Synology DS218+ (DSM 7.2) with the DJI first-generation 4G USB module (Quectel EG25-G based, <code>2ca3:4006</code>).</sub></p>
<p><sub><b>中文简介：</b>支持大疆一代 4G 模块（DJI 4G / 移远 EG25-G / 百望 QDC507，<code>2ca3:4006</code>）免驱直连群晖 NAS（DSM 7）或 Docker 主机，单容器实现多卡多待远程 VoLTE 通话、双向短信、验证码自动识别与 Telegram / Synology Chat 转发。</sub></p>

</div>

---

## See It in Action

<div align="center">
  <img src="https://raw.githubusercontent.com/dyucode/nas-remote-phone/main/docs/assets/demo.gif" alt="NAS Remote Phone v1.2.0 animated product walkthrough" width="94%" />
</div>

- **Multi-SIM switching** across one or more USB 4G dongles inside a single container (`:8443`).
- **One-click OTP extraction** across English, Simplified/Traditional Chinese, Japanese, Spanish, German, French, and Italian.
- **Full-duplex VoLTE calling** directly from your desktop or mobile browser over LAN or VPN.
- **Dual-theme Apple/macOS-style dashboard** with built-in read-only AT diagnostics and 4-language UI.

---

## Screenshots

<table>
  <tr>
    <td width="50%" align="center">
      <img src="https://raw.githubusercontent.com/dyucode/nas-remote-phone/main/docs/assets/overview-light.png" alt="Multi-SIM Overview (Light Mode)" /><br />
      <sub><b>Overview (Light Mode)</b> — Multi-SIM cards, OTP extractor, storage ring &amp; 24h RF trend</sub>
    </td>
    <td width="50%" align="center">
      <img src="https://raw.githubusercontent.com/dyucode/nas-remote-phone/main/docs/assets/overview-dark.png" alt="Multi-SIM Overview (Dark Mode)" /><br />
      <sub><b>Overview (Dark Mode)</b> — Crisp dark palette with zero-dependency native SVG charts</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" align="center">
      <img src="https://raw.githubusercontent.com/dyucode/nas-remote-phone/main/docs/assets/comms-sms.png" alt="Two-Way SMS with inline OTP copy" /><br />
      <sub><b>Two-Way SMS</b> — Conversation threads, SIM line badges, search &amp; inline OTP copy</sub>
    </td>
    <td width="50%" align="center">
      <img src="https://raw.githubusercontent.com/dyucode/nas-remote-phone/main/docs/assets/diagnostics-debug.png" alt="DEBUG Mode AT console & USB scan" /><br />
      <sub><b>Diagnostics &amp; DEBUG Mode</b> — Read-only AT console, USB scanner &amp; live logs</sub>
    </td>
  </tr>
</table>

---

## What You Can Do

| Feature | Details |
|---|---|
| **Multi-SIM / Multi-Dongle (Single Container)** | Plug in 1, 2, or more matching USB 4G modems. Each dongle binds by stable physical USB port path (`bus-port`), keeps isolated SMS/call/signal histories & per-SIM outage alerts, and shares one web app, login token, and TLS cert. |
| **Browser VoLTE Voice Calling** | Bidirectional 8 kHz 16-bit PCM audio via `AT+QPCMV=1,2` bridged over WebSocket + `AudioWorklet` with echo cancellation (AEC), noise suppression, live mic/speaker meters, gain sliders, keyboard dialing, and DTMF tones. |
| **Two-Way SMS & Smart OTP** | Send and receive GSM-7 & Unicode/UCS-2 multipart SMS, keep named contacts, search via privacy-safe `POST` queries (never logged in URLs), and auto-extract 4–8 digit OTP codes with one-click copy. |
| **24-Hour Signal Telemetry** | Periodic `AT+QENG="servingcell"` sampling plots real-timestamped `RSRP` / `RSSI` trends alongside band, duplex (`FDD`/`TDD`), `RSRQ`, and VoLTE IMS status. |
| **Toggleable DEBUG Mode** | Turn on in **Settings → Developer & Debug Mode** (or `DEBUG_MODE=1`) for a strict read-only AT console, USB interface/port scanner, hot-plug modem rescan, sanitized JSON snapshot export, and 300-entry leveled log buffer. |
| **International Edition (i18n)** | Defaults to **Follow System** (`navigator.languages`) with instant switching across **English**, **简体中文**, **繁體中文**, and **日本語** — including per-alert language for Synology Chat & Telegram (`NOTIFY_LANG`). |
| **Full Gateway Supervision** | Independent Chat & Telegram delivery channels with exponential backoff, startup notice (crash-loop rate-limited), per-modem outage & recovery alerts, overdue-delivery alerts, SIM storage warnings, and optional `HEARTBEAT_URL` dead-man's switch. |

---

## Supported Hardware

| Component | Details |
|---|---|
| **4G USB Modem** | DJI first-generation 4G USB module (Quectel EG25-G / Baiwang QDC507). Defaults to `2ca3:4006`; override via `USB_VID` / `USB_PID`. |
| **Host OS** | Any Linux/Docker host exposing `/dev/bus/usb` (tested on **Synology DS218+ / DSM 7.2**, where `ttyUSB` and `snd-usb-audio` kernel drivers are absent). |
| **Multi-SIM USB Hub** | **Required for 2+ dongles:** use an **externally powered USB 3.0 hub (5V / 3A–5A)**. LTE transmit peaks can reach 1.5–2A per modem and cause brownouts on unpowered NAS ports. |
| **Client Browsers** | Modern Chrome, Safari, Edge, or Firefox on macOS, Windows, iOS, or Android over your LAN or private VPN (WireGuard / Tailscale). |

---

## Quick Start

> **Important before inserting a personal SIM:** Phone mode (`docker-compose.phone.yml`) sets `DELETE_DELIVERED=1` by default to keep modem slots from filling up. If you want to preserve all existing messages on your SIM card during initial testing, set `DELETE_DELIVERED: "0"` first.
>
> Only one container may claim the same USB dongle at a time. Stop the receive-only `smsgw` container before starting `nas-remote-phone`.

### Option 2 — NAS Remote Phone (Recommended)

**Fastest — Prebuilt Multi-Arch Image (`linux/amd64` & `linux/arm64`):**

1. Pull `dyucode/nas-remote-phone:latest` directly from **Docker Hub** (or search `nas-remote-phone` in **Synology Container Manager → Registry**).
2. Create a working folder on your NAS (for example `/volume1/docker/nas-remote-phone`) and save [`docker-compose.phone.yml`](docker-compose.phone.yml) inside it.
3. *(Optional)* Add notification secrets into `./secrets/` (`chmod 600`):
   - `secrets/chat_webhook_url.txt`: Synology Chat incoming webhook URL (one line).
   - `secrets/telegram.txt`: line 1 = bot token from `@BotFather`, line 2 = your chat ID.
   - `secrets/web_token.txt`: **leave absent** to auto-generate a cryptographically random token in `/data/web_token.txt`.
4. Set `TLS_SANS` in `docker-compose.phone.yml` to your NAS LAN/VPN IP and hostname (e.g. `192.168.1.100,nas.local`).
5. Start the container:
   ```bash
   docker compose -f docker-compose.phone.yml up -d
   ```
   *(Prefer building from source? Run `git clone https://github.com/dyucode/nas-remote-phone.git`, uncomment `build:` in `docker-compose.phone.yml`, and run `docker compose -f docker-compose.phone.yml up -d --build` — or build manually with `docker build -f Dockerfile.phone -t dyucode/nas-remote-phone:latest .`.)*
6. Retrieve your auto-generated login token:
   ```bash
   docker exec nas-remote-phone python -m smsgw.phone_main --show-token
   ```
   *(Rotate it anytime with `--rotate-token`, then restart the container.)*
7. Open `https://<NAS-IP>:8443` over your LAN or VPN.

### Option 1 — Minimal Receive-Only SMS Gateway (`smsgw`)

Prefer a zero-open-port, strictly receive-only forwarder?

1. Create `secrets/chat_webhook_url.txt` and `secrets/telegram.txt` (`chmod 600`; leave `telegram.txt` empty if unused).
2. Run:
   ```bash
   TZ=UTC docker compose up -d --build
   ```

### Trust the Local Root CA (Remove "Not secure")

Browsers require trusted HTTPS for microphone access. Verify the fingerprint on your NAS first:

```bash
docker exec nas-remote-phone cat /data/tls/ca.crt | openssl x509 -noout -fingerprint -sha256
```

Download `https://<NAS-IP>:8443/ca.crt` and trust it once per device:
- **Windows:** Double-click `ca.crt` → *Install Certificate* → *Current User* → *Trusted Root Certification Authorities*.
- **macOS:** Double-click `ca.crt` → *Keychain Access* → *NAS Remote Phone Local Root CA* → *Trust* → **Always Trust**.
- **iOS:** Download in Safari → *Settings → Profile Downloaded* → install → *Settings → General → About → Certificate Trust Settings* → enable.

---

## Choose Your Mode

| Capability | Mode 1: Receive-Only (`docker-compose.yml`) | Mode 2: NAS Remote Phone (`docker-compose.phone.yml`) |
|---|---|---|
| Multi-SIM / Multi-Dongle | Single modem | Yes (1..N dongles in one container) |
| Incoming SMS → Chat / Telegram | Yes | Yes (per-SIM labels, independent retry) |
| Long SMS reassembly & dedupe | Yes (GSM-7 / UCS-2) | Yes (isolated per modem ID) |
| Outgoing SMS (Web UI) | Blocked by AT firewall | Yes (single & multipart) |
| VoLTE voice calling & DTMF | Blocked by AT firewall | Yes (`AT+QPCMV=1,2` + `AudioWorklet`) |
| Open network ports | None | `8443` HTTPS/WSS (bind to LAN/VPN) |
| Container security | `read_only`, `cap_drop: ALL` | `cap_drop: ALL`, random token, Root CA |
| Alerts & health checks | Startup, outage, overdue, storage, heartbeat | Per-modem supervision + minimal `/api/health` |

---

## How It Works

A single pure-userspace `pyusb` / `libusb` engine talks straight to `/dev/bus/usb`, bypassing missing kernel serial and audio drivers.

```mermaid
flowchart LR
  subgraph USB["Powered USB Hub (/dev/bus/usb)"]
    D1["4G Dongle #1\n(port 1-1)"]
    D2["4G Dongle #2\n(port 1-2)"]
  end

  subgraph GW["Single Docker Container (nas-remote-phone)"]
    M["ModemManager\n(port-path binding)"]
    DB[("SQLite Store\n(per-modem history)")]
    DW["DeliveryWorker\n(per-modem alerts)"]
    WEB["aiohttp HTTPS + WSS\n(Local Root CA)"]
  end

  D1 <-->|"iface 2 AT · iface 1 PCM"| M
  D2 <-->|"iface 2 AT · iface 1 PCM"| M
  M <--> DB
  M --> DW
  M <--> WEB
  DW -->|"Webhook"| CHAT["Synology Chat"]
  DW -->|"Bot API"| TG["Telegram Bot"]
  WEB <-->|"LAN / VPN"| UI["Mac · iPhone · Windows · Android"]
```

---

## Security & Privacy

- **Layered AT Command Firewall (`smsgw/atguard.py`):** Every byte passes an explicit allow-list before reaching USB. Receive-only mode forbids calling and sending; Remote Phone mode adds only exact voice/SMS commands (`AT+GSN`/`AT+QCCID` read-only for masked tails). eSIM/APDU commands, NV writes, and bulk deletes (`AT+CMGD=1,4`) stay blocked.
- **DEBUG AT Console is Strictly Read-Only:** Only exact query commands (`AT`, `ATI`, `AT+CPIN?`, `AT+CSQ`, `AT+CREG?`, `AT+CEREG?`, `AT+COPS?`, `AT+GSN`, `AT+QCCID`, `AT+QCFG="ims"`, `AT+QENG="servingcell"`, `AT+CLCC`, `AT+CPMS?`, `AT+QAUDMOD?`) are allowed.
- **Privacy-Safe Logs & Snapshots:** SMS search uses `POST` JSON bodies with a custom query-stripping access logger; diagnostic snapshot exports use an explicit allow-list (redacted caller IDs, classified URC event kinds, no secrets or SMS bodies); desktop notifications hide SMS plaintext by default.
- **No Unintended Hardware Hijacks:** Setting legacy `SIMULATE_MODEM=1` intentionally refuses to start (exit code `2`) instead of silently driving a physical SIM. Manual/auto USB soft-reset targets the exact `port_path` and never resets externally owned devices.
- **Hardened Web Sessions:** Auto-generated random access token, revocable `HttpOnly` + `Secure` + `SameSite=Strict` cookies, login rate limiting, `Cache-Control: no-store` on `/api/*`, WebSocket `Origin` checks, server-side expiration enforcement, and explicit `Join Audio` on passive browser tabs.
- **Network Exposure Warning:** Never expose port `8443` directly to the public internet. Always access through a private VPN (WireGuard, Tailscale, etc.). Bind to a specific host interface in Compose (e.g. `192.168.1.100:8443:8443`) if your host has multiple networks.

---

## Upgrading from v1.0.0

- **Simulator removed:** Production simulator code was moved to `tests/fakes.py`. Passing `SIMULATE_MODEM=1` now fails fast to protect real SIM cards.
- **Automatic SQLite migration:** Existing v1.0.0 databases upgrade in place; existing history stays under `default` with unchanged PDU deduplication hashes.
- **New env vars:** `NOTIFY_LANG` (`auto | en | zh-CN | zh-TW | ja`) and `DEBUG_MODE` (`0 | 1`). Back up `/data` before upgrading.

---

## Development & Testing

```bash
pip install -r requirements-dev.txt
python -m pytest -q                  # Full unit & integration test suite (no hardware needed)
python -m pytest -m integration -q   # Integration tests only
```

Detailed setup, multi-SIM wiring, backup/restore, and troubleshooting live in [REMOTE_PHONE.md](REMOTE_PHONE.md).

---

## Acknowledgments

Built from scratch in Python based on publicly documented community research around the DJI first-generation 4G USB module:

- **[DJOneHub](https://github.com/ZenGeekLabs/DJOneHub)** by ZenGeekLabs (Go)
- **[VoHive](https://github.com/iniwex5/vohive)** by iniwex5

**No source code from DJOneHub or VoHive is included.** Released under the [MIT License](LICENSE).

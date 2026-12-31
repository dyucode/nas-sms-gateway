<div align="center">

# NAS SMS Gateway & Remote Phone

**Turn a home NAS + USB 4G dongle into a self-hosted remote phone and SMS gateway.**
**Make & receive VoLTE calls, chat over two-way SMS in any browser, and forward alerts to Synology Chat or Telegram — zero cloud, zero kernel drivers.**

[![Version](https://img.shields.io/badge/release-v1.0.0-2563eb?style=flat-square)](https://github.com/dyucode/nas-sms-gateway/releases/tag/v1.0.0)
[![Python](https://img.shields.io/badge/python-3.12-3776ab?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![Docker](https://img.shields.io/badge/docker-ready-2496ed?style=flat-square&logo=docker&logoColor=white)](./docker-compose.phone.yml)
[![Tests](https://img.shields.io/badge/tests-250%2B%20passing-16a34a?style=flat-square)](#development--testing)
[![License](https://img.shields.io/badge/license-MIT-64748b?style=flat-square)](./LICENSE)

[English](#english) · [中文](#中文) · [Remote Phone Guide](./REMOTE_PHONE.md)

</div>

---

## Architecture

One pure-userspace `libusb` / `pyusb` engine talks straight to the DJI first-generation 4G USB module (Quectel EG25-G based, `2ca3:4006`) — **no host kernel serial or USB audio drivers required**, making it ideal for locked-down NAS systems like Synology DSM 7.2.

```text
                                ┌──▶ Synology Chat (incoming webhook)
SIM + USB 4G Dongle             │
  ├── iface 2 (AT commands) ────┼──▶ Telegram Bot (optional)
  └── iface 1 (8kHz PCM voice)  │
                                └──▶ NAS Remote Phone Web App (HTTPS / WSS)
                                       ├── Dial / Answer / Hangup / DTMF (AEC + NS)
                                       ├── Two-way SMS threads (GSM-7 / UCS-2)
                                       └── SQLite history + Local Root CA (/ca.crt)
```

## Choose Your Mode

| Feature | Mode 1: Receive-Only SMS Gateway (`docker-compose.yml`) | Mode 2: NAS Remote Phone (`docker-compose.phone.yml`) |
|---|---|---|
| Incoming SMS → Chat / Telegram | Yes | Yes (independent worker + retry) |
| Long SMS reassembly & dedupe | Yes (GSM-7 / UCS-2) | Yes (GSM-7 / UCS-2) |
| Outgoing SMS (Web UI) | No (blocked by design) | Yes (single & multipart) |
| VoLTE voice calls (Dial / Answer / DTMF) | No (blocked by design) | Yes (`AT+QPCMV=1,2` + browser `AudioWorklet`) |
| Cross-platform Web App (PWA) | — | macOS · iOS · Windows · Android |
| Container security | `read_only`, `cap_drop: ALL`, no ports | `cap_drop: ALL`, HTTPS + random token |
| Supervision & health alerts | Startup, outage, overdue, storage, heartbeat | All migrated + `/api/health` + Docker healthcheck |
| Built-in simulator (no SIM needed) | Test suite | `SIMULATE_MODEM=1` interactive demo |

---

## English

### Highlights

- **Pure userspace USB — zero kernel drivers.** Talks directly to `/dev/bus/usb` via `pyusb`. Runs cleanly on Synology DSM 7.2 where `ttyUSB` and `snd-usb-audio` are stripped out.
- **Full VoLTE voice in any browser.** Uses `AT+QPCMV=1,2` on interface 1 for bidirectional 8kHz 16-bit PCM audio, bridged over WebSocket with browser `AudioWorklet`, native echo cancellation (AEC), and noise suppression. Works on Mac, iPhone, Windows, and Android over your LAN or VPN.
- **Hardened AT command firewall (`smsgw/atguard.py`).** Every byte sent to the modem passes an explicit allow-list. Receive-only mode strictly blocks sending and calling. Remote Phone mode adds only the exact voice and `AT+CMGS` commands needed — eSIM/APDU commands, vendor NV writes, and bulk deletes (`AT+CMGD=1,4`) stay forbidden.
- **Reliable delivery & full supervision.** Incoming SMS are stored atomically in SQLite before forwarding. Chat and Telegram fail and recover independently with exponential backoff, never blocking each other. Includes startup notices (rate-limited against crash loops), modem outage/recovery alerts, delivery-overdue alerts, modem storage-full alerts, and optional dead-man's-switch pings (`HEARTBEAT_URL`).
- **Auto-generated random login token & revocable sessions.** Zero hardcoded passwords. On first start, a cryptographically random URL-safe token is generated into `/data/web_token.txt` (never printed to logs). Retrieve or rotate it anytime with `--show-token` / `--rotate-token`. Sessions use revocable `HttpOnly` + `Secure` cookies, login rate limiting, and WebSocket `Origin` checks.
- **Built-in private Root CA HTTPS (`/ca.crt`).** Browsers require HTTPS for microphone access. The server generates a local ECDSA Root CA and a CA-signed leaf certificate matching your `TLS_SANS` — trust `/ca.crt` once per device for a green padlock with zero warnings.
- **Battle-tested.** 250+ automated unit and integration tests covering AT/URC interleaving, odd-byte PCM reassembly, hangup `AT+CLCC` confirmation, USB disconnect recovery, delivery-channel isolation, PDU round-trips, TLS CA validation, and browser audio lifecycles.

### Compatibility

| Component | Details |
|---|---|
| 4G Module | DJI first-generation 4G USB module (Quectel EG25-G / Baiwang QDC507). Defaults to `2ca3:4006`; override via `USB_VID` / `USB_PID`. |
| Host | Docker host exposing `/dev/bus/usb` (tested on Synology DS218+ / DSM 7.2). |
| Clients | Any modern browser (Chrome, Safari, Edge, Firefox) over LAN or private VPN (e.g. WireGuard / Tailscale). |
| Alerts | Synology Chat (incoming webhook), Telegram Bot *(both optional)*. |

### Quick Start — Mode 2: NAS Remote Phone (Recommended)

> **Only one container can claim the USB dongle at a time.** Stop `smsgw` before starting `nas-remote-phone` with a real modem.

1. Copy this repository to your NAS, e.g. `/volume1/docker/nas-remote-phone`.
2. *(Optional)* Drop notification secret files into `./secrets/` (`chmod 600`):
   - `secrets/chat_webhook_url.txt`: Synology Chat incoming webhook URL (one line).
   - `secrets/telegram.txt`: line 1 = bot token from `@BotFather`, line 2 = your chat ID.
   - `secrets/web_token.txt`: omit this file to let the gateway auto-generate a strong random password.
3. Set `TLS_SANS` in `docker-compose.phone.yml` (or env) to your NAS LAN/VPN IP and hostname, e.g. `192.168.1.100,nas.local`.
4. Start the container:
   ```bash
   docker compose -f docker-compose.phone.yml up -d --build
   ```
5. Retrieve your auto-generated random login token:
   ```bash
   docker exec nas-remote-phone python -m smsgw.phone_main --show-token
   ```
   *(Rotate it anytime with `--rotate-token`, then restart the container.)*
6. Connect to your home LAN or VPN and open `https://<NAS-IP>:8443`.

#### Try it safely without a SIM card (`SIMULATE_MODEM=1`)

```bash
SIMULATE_MODEM=1 docker compose -f docker-compose.phone.yml up -d --build
```
The UI unlocks simulated incoming calls, simulated SMS, DTMF, and live 8kHz microphone echo loopback so you can verify audio latency over your VPN before inserting a real SIM.

#### Trusting HTTPS (eliminate "Not secure")

Download `https://<NAS-IP>:8443/ca.crt` (or `/data/tls/ca.crt` directly from the container volume) and verify its fingerprint before installing it once per device:

- **Windows:** Double-click `ca.crt` → *Install Certificate* → *Current User* → *Trusted Root Certification Authorities*, then restart the browser.
- **macOS:** Double-click `ca.crt` → *Keychain Access* → open *NAS Remote Phone Local Root CA* → *Trust* → **Always Trust**.
- **iOS:** Open `/ca.crt` in Safari → *Settings → Profile Downloaded* → install → *Settings → General → About → Certificate Trust Settings* → enable toggle.

### Quick Start — Mode 1: Receive-Only SMS Gateway

If you want strictly receive-only operation with zero open ports:

1. Create `secrets/chat_webhook_url.txt` and `secrets/telegram.txt` (`chmod 600`; leave `telegram.txt` empty if you do not use Telegram — `docker-compose.yml` requires the file to exist).
2. Start:
   ```bash
   TZ=UTC docker compose up -d --build
   ```
3. Useful commands:
   - `docker exec smsgw python -m smsgw --telegram-chat-id`
   - `docker compose run --rm smsgw python -m smsgw --list-usb`
   - `docker exec smsgw python -m smsgw --health`

### Alerts & Supervision

| Condition | Env Var | Default |
|---|---|---|
| Modem or SIM unavailable | `ALERT_AFTER` | `300` s (5 min) |
| SMS waiting too long for delivery | `DELIVERY_ALERT_AFTER` | `900` s (15 min) |
| Modem storage nearly full | `STORAGE_ALERT_PCT` | `80`% |
| Repeat reminder while active | `ALERT_REPEAT` | `86400` s (24 h) |
| External dead-man's-switch ping | `HEARTBEAT_URL` | *(disabled)* |
| Heartbeat interval | `HEARTBEAT_INTERVAL` | `300` s (5 min) |
| Free modem slots after full delivery | `DELETE_DELIVERED` | `0` (receive-only) / `1` (phone) |
| Local history retention | `RETENTION_DAYS` | `14` (receive-only) / `30` (phone) |

### Security Notes

- **Never expose ports `8443` or DSM directly to the public internet.** Always access the Web App through a private VPN (WireGuard, Tailscale, etc.).
- **No secrets or databases are logged or committed.** `secrets/`, `data*/`, `*.crt`, `*.pem`, and `*.key` are git-ignored.
- **Telegram bot messages are not end-to-end encrypted.** Leave `telegram.txt` empty (Mode 1) or omit it (Mode 2) if you prefer Synology Chat only.
- **Keep `web_token.txt` and `ca.key` private.** Rotating the token immediately invalidates old login sessions after restart.

### Development & Testing

```bash
pip install -r requirements-dev.txt
python -m pytest -q                    # Full unit + integration suite (no hardware required)
python -m pytest -m integration -q     # Integration tests only
```

### Acknowledgments

This project builds on publicly documented community research around the DJI first-generation 4G module:

- **[DJOneHub](https://github.com/ZenGeekLabs/DJOneHub)** by ZenGeekLabs (Go)
- **[VoHive](https://github.com/iniwex5/vohive)** by iniwex5

This is an independent implementation written from scratch in Python. **No source code from DJOneHub or VoHive is included.** Licensed under [MIT](./LICENSE).

---

## 中文

### 项目亮点

- **纯用户态 USB，无需群晖内核驱动**：通过 `pyusb` 直接操作 `/dev/bus/usb`，完美适配移除了 `ttyUSB` 和 `snd-usb-audio` 驱动的群晖 DSM 7.2。
- **跨平台网页端远程电话（PWA）**：在 `iface 1` 上启用 `AT+QPCMV=1,2` 收发双向 8kHz 16-bit PCM 语音流，经 WebSocket 与浏览器 `AudioWorklet` 实时桥接（自带回声消除 AEC 和降噪）。Mac / iPhone / Windows / Android 连上内网 VPN 打开浏览器即可拨号、接听、挂断、发 DTMF 按键音（打客服按 1/2）及收发中英文长短信。
- **严格 AT 指令白名单（`smsgw/atguard.py`）**：只收模式下禁止任何发信/拨号；远程电话模式仅放行通话与 `AT+CMGS` 所需指令，eSIM/APDU、底层 NV 写入和批量删除（`AT+CMGD=1,4`）始终被拦截。
- **可靠转发 + 全套监控告警**：保留原 `smsgw` 的独立双通道转发（Synology Chat / Telegram），一边故障不阻塞另一边。支持防刷屏启动通知、模块/SIM 断线与恢复告警、短信转发超时积压告警、存储空间快满告警，以及可选外部心跳（`HEARTBEAT_URL`）。
- **默认自动生成随机登录口令**：代码与配置中不含任何固定密码。首次启动自动生成高强度随机 Token 存入 `/data/web_token.txt`（绝不写入日志），可通过 `--show-token` 查看、`--rotate-token` 随时轮换。会话采用可撤销 `HttpOnly` + `Secure` Cookie、登录防爆破限流和 WebSocket `Origin` 校验。
- **内置私有 Root CA HTTPS（`/ca.crt`）**：首次启动自动生成 ECDSA 根证书和匹配 `TLS_SANS` 的服务器证书。每个设备信任一次即可消除 `Not secure` 提示并正常调用麦克风。
- **250+ 自动化测试**：覆盖 AT/URC 粘包与拆行、奇数字节 PCM 重组、挂断 `AT+CLCC` 二次确认、USB 断线重连恢复、转发通道隔离、PDU 编码边界、Root CA 校验与网页端音频生命周期。

### 快速部署 — 模式 2：NAS Remote Phone（远程电话 + 网页端）

> **注意**：同一个 USB 4G 模块同一时间只能被一个容器占用。切换至真机模式前，请先停止旧的 `smsgw` 容器。

1. 将本项目复制到群晖，例如 `/volume1/docker/nas-remote-phone`。
2. *（可选）* 将通知密钥放入 `./secrets/`（建议 `chmod 600`）：
   - `secrets/chat_webhook_url.txt`：Synology Chat 传入 Webhook URL（一行）。
   - `secrets/telegram.txt`：第一行机器人 Token，第二行 Chat ID。
   - `secrets/web_token.txt`：留空或不创建即可，容器会自动生成随机登录口令。
3. 在 `docker-compose.phone.yml` 中把 `TLS_SANS` 改成你的群晖局域网/VPN IP 或域名（例如 `192.168.1.100,nas.local`）。
4. 启动容器：
   ```bash
   docker compose -f docker-compose.phone.yml up -d --build
   ```
5. 查看自动生成的随机登录口令：
   ```bash
   docker exec nas-remote-phone python -m smsgw.phone_main --show-token
   ```
   *（随时可用 `--rotate-token` 重新生成随机口令并重启容器生效。）*
6. 连上内网 VPN，打开 `https://<你的NAS-IP>:8443`，输入口令登录即可使用。

#### 不插真卡先体验模拟器（`SIMULATE_MODEM=1`）

```bash
SIMULATE_MODEM=1 docker compose -f docker-compose.phone.yml up -d --build
```
开启后可在网页右上角触发模拟来电、模拟来信，并测试麦克风实时 8kHz 语音回声延迟。

#### 消除浏览器 `Not secure` 提示

访问 `https://<你的NAS-IP>:8443/ca.crt` 下载本地根证书（建议核对证书指纹后安装），每台设备信任一次即可：
- **Windows**：双击 `ca.crt` →「安装证书」→「当前用户」→「受信任的根证书颁发机构」，重启浏览器。
- **macOS**：双击 `ca.crt` 导入「钥匙串访问」→ 双击 `NAS Remote Phone Local Root CA` → 展开「信任」设为 **始终信任**。
- **iOS**：Safari 打开 `/ca.crt` 下载描述文件 →「设置 → 已下载描述文件」安装 →「设置 → 通用 → 关于本机 → 证书信任设置」打开开关。

### 快速部署 — 模式 1：纯只收短信网关（`smsgw`）

如果你只需要最精简、零开放端口的只收短信服务：
1. 创建 `secrets/chat_webhook_url.txt` 和 `secrets/telegram.txt`（不用 Telegram 时留空文件即可，`docker-compose.yml` 要求文件存在）。
2. 执行 `TZ=UTC docker compose up -d --build` 启动。
3. `docker logs smsgw` 看到启动通知即可。

### 安全提醒

- **切勿将 `8443` 端口或 DSM 直接暴露到公网**，务必通过 WireGuard / Tailscale 等私有 VPN 访问。
- `secrets/`、`data*/`、`*.crt`、`*.pem`、`*.key` 均已加入 `.gitignore`，不会误提交。
- Telegram 机器人消息不具备端到端加密，如介意可仅启用 Synology Chat。
- 如需查看完整远程电话使用说明，请参阅 [REMOTE_PHONE.md](./REMOTE_PHONE.md)。

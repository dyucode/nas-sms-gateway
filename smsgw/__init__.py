"""smsgw: self-hosted USB 4G SMS gateway and Remote Phone web app (2ca3:4006).

Two deployment modes share the same pure-userspace libusb engine:
- Receive-only SMS gateway (``python -m smsgw``): strict read-only AT policy,
  forwards incoming SMS to Synology Chat and/or Telegram with full supervision.
- NAS Remote Phone (``python -m smsgw.phone_main``): adds VoLTE voice calling
  (dial/answer/hangup/DTMF + 8kHz PCM via ``AT+QPCMV=1,2``), bidirectional SMS,
  cross-platform Web App (PWA), local Root CA HTTPS, and random login tokens.
"""

__version__ = "1.0.0"

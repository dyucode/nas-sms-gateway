"""AT command allow-list.

Every command sent to the modem passes through ``check``. Anything not matched
by an allowed pattern raises ``ForbiddenCommand`` *before* it reaches USB.

By default (``allow_delete=False, allow_voice=False, allow_send_sms=False``)
this matches the original receive-only SMS gateway policy strictly: only
read-only queries plus PDU mode / storage selection are allowed.

When Remote Phone mode is explicitly enabled (``allow_voice=True`` and/or
``allow_send_sms=True``), only the exact commands needed for voice calls
(dial/answer/hangup/DTMF/CLCC/CLIP/QPCMV) and SMS submission (CMGS) are added.
eSIM/APDU commands (CSIM/CRSM/CGLA/QESIM...), bulk delete (AT+CMGD=1,4), and
destructive NV/firmware writes remain strictly forbidden.
"""

from __future__ import annotations

import re

_ALLOWED = [
    r"AT",
    r"ATE0",
    r"ATI",
    r"AT\+CPIN\?",
    r"AT\+CSQ",
    r"AT\+CREG\?",
    r"AT\+COPS\?",
    r"AT\+CMGF=0",
    r"AT\+CPMS\?",
    r'AT\+CPMS="(?:ME|SM)"(?:,"(?:ME|SM)"){0,2}',
    r"AT\+CMGL=4",
]
_PATTERNS = [re.compile(rf"^{p}$") for p in _ALLOWED]
_DELETE_ONE = re.compile(r"^AT\+CMGD=\d{1,4}$")

_VOICE_ALLOWED = [
    r"AT\+CEREG\?",
    r"AT\+GSN",
    r"AT\+QCCID",
    r'AT\+QCFG="ims"',
    r'AT\+QENG="servingcell"',
    r"AT\+CLIP=1",
    r"AT\+COLP=1",
    r"AT\+CRC=0",
    r"AT\+CLCC",
    r"ATA",
    r"ATH",
    r"AT\+CHUP",
    r"ATD\+?[0-9\*#]{2,24};",
    r'AT\+VTS="[0-9\*#A-D]"',
    r"AT\+QPCMV=1,[0-2]",
    r"AT\+QPCMV=0",
    r"AT\+QAUDMOD=[0-3]",
    r"AT\+QAUDMOD\?",
]
_VOICE_PATTERNS = [re.compile(rf"^{p}$") for p in _VOICE_ALLOWED]

_SEND_SMS_PATTERNS = [
    re.compile(r"^AT\+CMGS=\d{1,3}$"),
]


class ForbiddenCommand(Exception):
    """Raised when code tries to send an AT command that is not allow-listed."""


def check(
    cmd: str,
    allow_delete: bool = False,
    allow_voice: bool = False,
    allow_send_sms: bool = False,
) -> str:
    """Return ``cmd`` normalised (stripped, no CR/LF) if allowed, else raise."""
    if any(ch in cmd for ch in "\r\n\x00\x1a\x1b"):
        raise ForbiddenCommand("control characters are not allowed in AT commands")
    norm = cmd.strip()
    for pat in _PATTERNS:
        if pat.match(norm):
            return norm
    if allow_delete and _DELETE_ONE.match(norm):
        return norm
    if allow_voice:
        for pat in _VOICE_PATTERNS:
            if pat.match(norm):
                return norm
    if allow_send_sms:
        for pat in _SEND_SMS_PATTERNS:
            if pat.match(norm):
                return norm
    raise ForbiddenCommand(f"AT command not allow-listed: {norm.split('=')[0][:16]}")

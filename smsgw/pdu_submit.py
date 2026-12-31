"""SMS PDU (3GPP TS 23.040) encoder for SMS-SUBMIT messages.

Supports GSM-7 (single and concatenated) and UCS-2 (Chinese/Unicode, single and
concatenated) messages, producing (tpdu_length, pdu_hex) pairs ready for
``AT+CMGS=<tpdu_length>`` followed by ``<pdu_hex><Ctrl-Z>``.
"""

from __future__ import annotations

import os
import re
from typing import List, Tuple

from .pdu import GSM7_BASIC, GSM7_EXT, PduError

_GSM7_BASIC_MAP = {ch: idx for idx, ch in enumerate(GSM7_BASIC)}
_GSM7_EXT_MAP = {ch: code for code, ch in GSM7_EXT.items()}
_PHONE_RE = re.compile(r"^\+?[0-9\*#]{2,24}$")


def normalize_phone(number: str) -> str:
    """Strip common formatting characters and validate a dialable/SMS number."""
    cleaned = re.sub(r"[\s\-\(\)\.]+", "", number.strip())
    if not _PHONE_RE.match(cleaned):
        raise PduError(f"invalid phone number: {number!r}")
    return cleaned


def _encode_address(number: str) -> bytes:
    cleaned = normalize_phone(number)
    if cleaned.startswith("+"):
        toa = 0x91  # international ISDN/telephone
        digits = cleaned[1:]
    else:
        toa = 0x81  # unknown / national / short code
        digits = cleaned
    if not digits:
        raise PduError("empty phone number")
    n_digits = len(digits)
    if len(digits) % 2 == 1:
        digits += "F"
    addr_map = {
        "0": 0, "1": 1, "2": 2, "3": 3, "4": 4, "5": 5, "6": 6, "7": 7,
        "8": 8, "9": 9, "*": 10, "#": 11, "F": 15,
    }
    bcd = bytearray()
    for i in range(0, len(digits), 2):
        lo = addr_map[digits[i]]
        hi = addr_map[digits[i + 1]]
        bcd.append((hi << 4) | lo)
    return bytes([n_digits, toa]) + bytes(bcd)


def _to_gsm7_septets(text: str) -> List[int] | None:
    septets: List[int] = []
    for ch in text:
        if ch in _GSM7_BASIC_MAP:
            septets.append(_GSM7_BASIC_MAP[ch])
        elif ch in _GSM7_EXT_MAP:
            septets.append(0x1B)
            septets.append(_GSM7_EXT_MAP[ch])
        else:
            return None
    return septets


def _pack_septets(septets: List[int], pad_bits: int = 0) -> bytes:
    if not septets and pad_bits == 0:
        return b""
    total_bits = pad_bits + len(septets) * 7
    out = bytearray((total_bits + 7) // 8)
    for i, val in enumerate(septets):
        bit = pad_bits + i * 7
        byte, shift = divmod(bit, 8)
        out[byte] |= (val & 0x7F) << shift & 0xFF
        if shift > 1:
            out[byte + 1] |= (val & 0x7F) >> (8 - shift)
    return bytes(out)


def _split_gsm7(septets: List[int], max_per_part: int) -> List[List[int]]:
    parts: List[List[int]] = []
    i = 0
    while i < len(septets):
        end = min(i + max_per_part, len(septets))
        # Never split an escape sequence (0x1B + ext) across two segments.
        if end < len(septets) and septets[end - 1] == 0x1B:
            end -= 1
        parts.append(septets[i:end])
        i = end
    return parts or [[]]


def _split_ucs2(text: str, max_bytes: int) -> List[bytes]:
    raw = text.encode("utf-16-be")
    if not raw:
        return [b""]
    parts: List[bytes] = []
    i = 0
    while i < len(raw):
        end = min(i + max_bytes, len(raw))
        # Ensure we don't split a 2-byte UTF-16 code unit or a 4-byte surrogate pair.
        if end < len(raw) and (end - i) % 2 == 1:
            end -= 1
        if end < len(raw) and end - i >= 2:
            last_unit = (raw[end - 2] << 8) | raw[end - 1]
            if 0xD800 <= last_unit <= 0xDBFF:
                end -= 2
        parts.append(raw[i:end])
        i = end
    return parts


def encode_submit(
    destination: str,
    text: str,
    ref: int | None = None,
) -> List[Tuple[int, str]]:
    """Encode an outgoing SMS into one or more (tpdu_len, pdu_hex) pairs.

    ``pdu_hex`` includes the leading ``00`` (use SIM default SMSC). ``tpdu_len``
    is the byte length *excluding* that SMSC octet, as required by ``AT+CMGS``.
    """
    da = _encode_address(destination)
    septets = _to_gsm7_septets(text)
    msg_ref = (os.urandom(1)[0] if ref is None else ref) & 0xFF
    results: List[Tuple[int, str]] = []

    if septets is not None:
        dcs = 0x00  # GSM-7
        if len(septets) <= 160:
            ud = _pack_septets(septets)
            tpdu = bytes([0x11, 0x00]) + da + bytes([0x00, dcs, 0xAA, len(septets)]) + ud
            results.append((len(tpdu), ("00" + tpdu.hex()).upper()))
        else:
            parts = _split_gsm7(septets, 153)
            total = len(parts)
            if total > 255:
                raise PduError("message too long (>255 SMS segments)")
            for seq, chunk in enumerate(parts, start=1):
                udh = bytes([0x05, 0x00, 0x03, msg_ref, total, seq])
                # 6 bytes UDH = 48 bits -> 7 septets (49 bits) => 1 fill bit
                pad_bits = (7 - (len(udh) * 8) % 7) % 7
                udl = ((len(udh) * 8 + pad_bits) // 7) + len(chunk)
                ud = udh + _pack_septets(chunk, pad_bits=pad_bits)
                tpdu = bytes([0x51, 0x00]) + da + bytes([0x00, dcs, 0xAA, udl]) + ud
                results.append((len(tpdu), ("00" + tpdu.hex()).upper()))
    else:
        dcs = 0x08  # UCS-2
        raw = text.encode("utf-16-be")
        if len(raw) <= 140:
            tpdu = bytes([0x11, 0x00]) + da + bytes([0x00, dcs, 0xAA, len(raw)]) + raw
            results.append((len(tpdu), ("00" + tpdu.hex()).upper()))
        else:
            parts_b = _split_ucs2(text, 134)
            total = len(parts_b)
            if total > 255:
                raise PduError("message too long (>255 SMS segments)")
            for seq, chunk in enumerate(parts_b, start=1):
                udh = bytes([0x05, 0x00, 0x03, msg_ref, total, seq])
                ud = udh + chunk
                tpdu = bytes([0x51, 0x00]) + da + bytes([0x00, dcs, 0xAA, len(ud)]) + ud
                results.append((len(tpdu), ("00" + tpdu.hex()).upper()))
    return results


def segment_info(text: str) -> dict:
    """Return encoding and segment count metadata for UI display."""
    septets = _to_gsm7_septets(text)
    if septets is not None:
        n = len(septets)
        segs = 1 if n <= 160 else len(_split_gsm7(septets, 153))
        return {"encoding": "GSM-7", "units": n, "segments": segs, "max_single": 160}
    raw = text.encode("utf-16-be")
    n = len(raw) // 2
    segs = 1 if len(raw) <= 140 else len(_split_ucs2(text, 134))
    return {"encoding": "UCS-2", "units": n, "segments": segs, "max_single": 70}

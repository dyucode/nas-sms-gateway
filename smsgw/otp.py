"""Verification code (OTP) extraction from incoming SMS bodies."""

from __future__ import annotations

import re
from typing import Dict, Optional

_BRAND_BRACKET_RE = re.compile(r"【([^【】]{1,24})】|「([^「」]{1,24})」|^\s*\[([^\[\]]{1,24})\]")

_ZH_EN_KEYWORDS = (
    r"验证码|校验码|动态码|动态密码|确认码|安全码|认证码|登录码|随机码|激活码|"
    r"驗證碼|校驗碼|動態碼|動態密碼|確認碼|安全碼|認證碼|登入碼|啟動碼|"
    r"認証コード|確認コード|ワンタイムパスワード|セキュリティコード|認証番号|"
    r"c[oó]digo\s+de\s+verificaci[oó]n|best[aä]tigungscode|sicherheitscode|"
    r"code\s+de\s+v[eé]rification|codice\s+di\s+verifica|"
    r"verification\s+code|security\s+code|auth(?:entication)?\s+code|"
    r"login\s+code|one[- ]?time\s+(?:password|passcode|code)|passcode|\botp\b|\bpin\b"
)

# Keyword followed closely by 4-8 digits (allowing optional separators across languages)
_KW_BEFORE_RE = re.compile(
    rf"(?:{_ZH_EN_KEYWORDS})(?:[^0-9A-Za-z]{{0,12}}|\s+(?:is|was|are|es|ist|est|è)\s*[:：]?\s*|は\s*[:：]?\s*)(?<!\d)(\d{{4,8}})(?!\d)",
    re.IGNORECASE,
)

# 4-8 digits followed closely by keyword (e.g. "123456 is your verification code")
_KW_AFTER_RE = re.compile(
    rf"(?<!\d)(\d{{4,8}})(?!\d)[^0-9]{{0,20}}(?:{_ZH_EN_KEYWORDS})",
    re.IGNORECASE,
)

# Context guard: reject obvious dates/prices immediately surrounding a candidate
_AMOUNT_PREFIX_RE = re.compile(r"(?:[$€£¥￥]|USD|CNY|RMB|EUR)\s*$", re.IGNORECASE)
_DATE_SUFFIX_RE = re.compile(r"^\s*(?:年|月|日|-|/)\d")


def _looks_like_code(text: str, start: int, end: int, code: str) -> bool:
    before = text[max(0, start - 6) : start]
    after = text[end : min(len(text), end + 4)]
    if _AMOUNT_PREFIX_RE.search(before):
        return False
    if _DATE_SUFFIX_RE.search(after):
        return False
    # Reject 4-digit years like "2026年" or "2025/01"
    if len(code) == 4 and after.startswith(("年", "-", "/")):
        return False
    # Reject decimal/currency fragments like "1234.56" while allowing sentence-ending periods ("492018.")
    if re.search(r"\d\.$", before) or re.match(r"^\.\d", after):
        return False
    return True


def extract_otp(text: str) -> Optional[Dict[str, str]]:
    """Extract a 4–8 digit OTP code and optional sender tag from an SMS message."""
    if not text:
        return None

    m = None
    for pat in (_KW_BEFORE_RE, _KW_AFTER_RE):
        for cand in pat.finditer(text):
            code = cand.group(1)
            if _looks_like_code(text, cand.start(1), cand.end(1), code):
                m = code
                break
        if m is not None:
            break

    if m is None:
        return None

    source = ""
    bm = _BRAND_BRACKET_RE.search(text)
    if bm:
        source = (bm.group(1) or bm.group(2) or bm.group(3) or "").strip()

    return {"code": m, "source": source}

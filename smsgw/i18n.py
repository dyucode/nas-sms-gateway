"""Internationalization (i18n) helpers and notification message catalogs.

Supported locales: ``en``, ``zh-CN``, ``zh-TW``, ``ja`` (plus ``auto`` which
detects from ``LC_ALL`` / ``LANG`` and falls back to ``en``).
"""

from __future__ import annotations

import os
from typing import Any, Dict, Tuple

SUPPORTED_LANGS: Tuple[str, ...] = ("en", "zh-CN", "zh-TW", "ja")
VALID_LANG_PREFS: Tuple[str, ...] = ("auto",) + SUPPORTED_LANGS

_MESSAGES: Dict[str, Dict[str, str]] = {
    "en": {
        "incomplete_prefix": "⚠️ Multipart SMS is missing some segments\n",
        "modem_recovered": "✅ NAS Remote Phone gateway recovered",
        "startup_notice": "\U0001F7E2 NAS Remote Phone started (v{version}) — VoLTE voice & two-way SMS ready",
        "modem_outage": "⚠️ NAS Remote Phone gateway unavailable for {minutes}+ min: {why}",
        "channel_ok": "ok",
        "delivery_overdue": "⚠️ SMS forwarding delayed: {count} message(s) pending for {minutes}+ min ({states})",
        "delivery_recovered": "✅ Pending SMS messages delivered",
        "storage_item": "{s} {used}/{total}",
        "storage_full": "⚠️ Modem SMS storage nearly full ({states}). Delete old SIM messages or new SMS may be lost.",
        "storage_recovered": "✅ Modem SMS storage space recovered",
        "incoming_call": "📞 Incoming call: {peer}",
        "debug_test_notify": "🛠️ [DEBUG] NAS Remote Phone test notification",
    },
    "zh-CN": {
        "incomplete_prefix": "⚠️ 长短信缺少部分分段\n",
        "modem_recovered": "✅ 远程电话网关已恢复正常",
        "startup_notice": "\U0001F7E2 NAS Remote Phone 已启动 (v{version})，支持语音通话与双向短信",
        "modem_outage": "⚠️ 远程电话网关异常已持续 {minutes} 分钟以上:{why}",
        "channel_ok": "正常",
        "delivery_overdue": "⚠️ 短信转发异常:{count} 条短信超过 {minutes} 分钟未送达({states})",
        "delivery_recovered": "✅ 积压的短信已送达",
        "storage_item": "{s} 已用 {used}/{total}",
        "storage_full": "⚠️ 短信存储快满了({states})。存满后可能收不到新短信,请清理 SIM 卡上的旧短信。",
        "storage_recovered": "✅ 短信存储空间已恢复",
        "incoming_call": "📞 来电: {peer}",
        "debug_test_notify": "🛠️ [DEBUG] NAS Remote Phone 测试通知",
    },
    "zh-TW": {
        "incomplete_prefix": "⚠️ 長簡訊缺少部分分段\n",
        "modem_recovered": "✅ 遠端電話閘道已恢復正常",
        "startup_notice": "\U0001F7E2 NAS Remote Phone 已啟動 (v{version})，支援語音通話與雙向簡訊",
        "modem_outage": "⚠️ 遠端電話閘道異常已持續 {minutes} 分鐘以上：{why}",
        "channel_ok": "正常",
        "delivery_overdue": "⚠️ 簡訊轉發異常：{count} 則簡訊超過 {minutes} 分鐘未送達（{states}）",
        "delivery_recovered": "✅ 積壓的簡訊已送達",
        "storage_item": "{s} 已用 {used}/{total}",
        "storage_full": "⚠️ 簡訊儲存空間快滿了（{states}）。存滿後可能收不到新簡訊，請清理 SIM 卡上的舊簡訊。",
        "storage_recovered": "✅ 簡訊儲存空間已恢復",
        "incoming_call": "📞 來電：{peer}",
        "debug_test_notify": "🛠️ [DEBUG] NAS Remote Phone 測試通知",
    },
    "ja": {
        "incomplete_prefix": "⚠️ 長文SMSの一部が欠落しています\n",
        "modem_recovered": "✅ NAS Remote Phone ゲートウェイが復旧しました",
        "startup_notice": "\U0001F7E2 NAS Remote Phone が起動しました (v{version}) — 音声通話・双方向SMS対応",
        "modem_outage": "⚠️ NAS Remote Phone ゲートウェイの異常が {minutes} 分以上継続しています: {why}",
        "channel_ok": "正常",
        "delivery_overdue": "⚠️ SMS転送遅延: {count} 件のSMSが {minutes} 分以上未送信です ({states})",
        "delivery_recovered": "✅ 滞留していたSMSの送信が完了しました",
        "storage_item": "{s} {used}/{total}",
        "storage_full": "⚠️ モデムのSMS保存領域が逼迫しています ({states})。古いSMSを削除してください。",
        "storage_recovered": "✅ モデムのSMS保存領域が回復しました",
        "incoming_call": "📞 着信: {peer}",
        "debug_test_notify": "🛠️ [DEBUG] NAS Remote Phone テスト通知",
    },
}


def _match_locale(raw: str) -> str:
    s = raw.strip().lower().split(".", 1)[0].split("@", 1)[0].replace("_", "-")
    if not s:
        return "en"
    if s.startswith(("zh-tw", "zh-hk", "zh-mo", "zh-hant")) or "hant" in s:
        return "zh-TW"
    if s.startswith("zh"):
        return "zh-CN"
    if s.startswith("ja"):
        return "ja"
    if s.startswith("en"):
        return "en"
    return "en"


def normalize_lang(raw: str | None) -> str:
    """Resolve ``raw`` (or ``auto`` via ``LC_ALL``/``LANG``) into a supported locale."""
    val = (raw or "").strip()
    if not val or val.lower() == "auto":
        env_locale = os.environ.get("LC_ALL") or os.environ.get("LANG") or ""
        return _match_locale(env_locale)
    return _match_locale(val)


def msg(lang: str | None, key: str, **kwargs: Any) -> str:
    """Format a localized backend notification message with English fallback."""
    resolved = normalize_lang(lang)
    table = _MESSAGES.get(resolved, _MESSAGES["en"])
    template = table.get(key, _MESSAGES["en"].get(key, key))
    return template.format(**kwargs) if kwargs else template

"""
ui.py — Design system for the HeroSMS bot.
================================================
IMPORTANT — Telegram button truth (tested on aiogram 3.34):
* <tg-emoji> tags work ONLY in message text, never in button text.
  Button text is a plain string — a <tg-emoji> tag there shows literally.
* The correct way to put an animated / premium emoji ON a button is
  `icon_custom_emoji_id="..."` on KeyboardButton / InlineKeyboardButton.
  That is what keyboards.py does for EVERY button.
* Message text uses the <tg-emoji> tags below, so the cards look premium.
* Button text is clean plain text — NO unicode emoji anywhere.
  The animated premium emoji is the button icon (icon_custom_emoji_id).
* Message text uses ONLY <tg-emoji> tags (animated). The emoji
  character inside each tag is REQUIRED by Telegram — it must be a
  real emoji, or Telegram rejects the whole message with
  "Bad Request: ENTITY_TEXT_INVALID" (this exact error happened
  on 2026-11-30 in cmd_start when a neutral ✦ mark was used inside
  the tag instead). Telegram REPLACES that inner emoji with the
  animated custom emoji, so it is never shown next to it — it is
  only a fallback for clients that cannot show custom emoji.
  Button text, by contrast, stays clean plain text with NO emoji:
  the animated icon there comes from icon_custom_emoji_id.

Only emoji-ids that were already in the original handlers.py are used
here — they are verified premium emojis. Do NOT invent new ids: an
invalid id renders as a blank / broken icon.
"""
import html

# --- Verified custom premium emoji IDs (from original code) ---
EMOJI_IDS = {
    "user": "5397693616602755866",
    "id": "5289967908309442996",
    "flag": "5294010206974397371",
    "clock": "5215394081911351762",
    "chart": "5231200819986047254",
    "tick": "6087154735125630953",
    "cross": "5321012601939838274",
    "warn": "5420323339723881652",
    "card": "5206330150433595241",
    "box": "5298809897352193254",
    "key": "5193070340850327783",
    "lock": "6334379984760604198",
    "ban": "5280803324273115630",
    "plane": "5411563083908797492",
    "siren": "5395695537687123235",
}

# Fallback emoji inside <tg-emoji> tags. MUST be a real emoji per
# slot — Telegram rejects the message (ENTITY_TEXT_INVALID) if the
# inner text is not an emoji. Telegram replaces the whole tag with
# the animated custom emoji, so this emoji is never displayed
# alongside the animated one.
_FALLBACK = {
    "user": "👤", "id": "🆔", "flag": "🇨🇴", "clock": "⏰",
    "chart": "📊", "tick": "✅", "cross": "❌", "warn": "⚠️",
    "card": "💳", "box": "📦", "key": "🔑", "lock": "🔒",
    "ban": "🚫", "plane": "🛫", "siren": "🚨",
}


def tg(name: str) -> str:
    """Return a <tg-emoji> tag for message text."""
    eid = EMOJI_IDS[name]
    return f'<tg-emoji emoji-id="{eid}">{_FALLBACK[name]}</tg-emoji>'


# Shortcuts used all over handlers.py
EMOJI_USER = tg("user")
EMOJI_ID = tg("id")
EMOJI_FLAG = tg("flag")
EMOJI_CLOCK = tg("clock")
EMOJI_CHART = tg("chart")
EMOJI_TICK = tg("tick")
EMOJI_CROSS = tg("cross")
EMOJI_WARN = tg("warn")
EMOJI_CARD = tg("card")
EMOJI_BOX = tg("box")
EMOJI_KEY = tg("key")
EMOJI_LOCK = tg("lock")
EMOJI_BAN = tg("ban")
EMOJI_PLANE = tg("plane")
EMOJI_SIREN = tg("siren")

DIV = "━━━━━━━━━━━━━━━━━━━━"
DIV_THIN = "────────────────────"


def header(title: str, emoji_name: str = "box") -> str:
    return f"{tg(emoji_name)} <b>{html.escape(title)}</b>\n{DIV}\n"


def money(amount) -> str:
    try:
        return f"${float(amount):.3f}"
    except Exception:
        return "$0.000"


def number_card(phone: str, cost_str: str, status_line: str) -> str:
    """Waiting-for-OTP card."""
    return (
        f"{EMOJI_FLAG} <b>Number:</b> <code>+{html.escape(str(phone))}</code> {status_line}\n"
        f"{EMOJI_CARD} <b>Rate:</b> <code>{html.escape(cost_str)}</code>\n\n"
        f"{EMOJI_CLOCK} <b>OTP:</b> <b>Waiting for SMS...</b>"
    )


def otp_card(phone: str, code: str, cost_str: str = "") -> str:
    rate = (
        f"{EMOJI_CARD} <b>Rate:</b> <code>{html.escape(cost_str)}</code>\n\n"
        if cost_str else ""
    )
    return (
        f"{EMOJI_FLAG} <b>Number:</b> <code>+{html.escape(str(phone))}</code>\n"
        f"{rate}"
        f"{EMOJI_TICK} <b>OTP:</b> <b>{html.escape(str(code))}</b>\n\n"
        f"{EMOJI_KEY} <i>Tap the code below to copy it.</i>"
    )


def welcome_card() -> str:
    return (
        f"{EMOJI_TICK} <b>Welcome to Premium Bot!</b>\n"
        f"{DIV}\n\n"
        f"{EMOJI_FLAG} <b>Colombia • Telegram</b> numbers\n"
        f"{EMOJI_CLOCK} OTP in seconds — fresh numbers only\n"
        f"{EMOJI_CARD} Pay only for what you buy\n\n"
        f"Please send your <b>HeroSMS API Key</b> to get started:"
    )


def main_menu_text(name: str) -> str:
    return (
        f"{EMOJI_USER} <b>Welcome back, {html.escape(name or 'User')}!</b>\n"
        f"{DIV}\n\n"
        f"{EMOJI_BOX} <b>Bulk Buy</b> — buy 1–50 numbers at once\n"
        f"{EMOJI_FLAG} <b>Active Numbers</b> — see &amp; cancel live numbers\n"
        f"{EMOJI_CARD} <b>Balance</b> — check your HeroSMS balance\n"
        f"{EMOJI_CHART} <b>Profile</b> — stats, expiry &amp; API key\n\n"
        f"{EMOJI_PLANE} <i>Choose an option below:</i>"
    )

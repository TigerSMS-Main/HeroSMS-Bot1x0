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

# --- Pro combo custom premium emoji IDs ---
# Source: abbosahmad/telegram-premium-emojis (SKILL.md, GitHub) —
#   * RestrictedEmoji pack (animated, for <tg-emoji> message text)
#   * TgAndroidIcons pack (flat Material icons, for button icons)
#   https://github.com/abbosahmad/telegram-premium-emojis/blob/HEAD/SKILL.md
# A few slots have no match in those packs (Colombia flag, key, lock,
# ban, siren) — those keep the verified IDs from the original code.
# NOTE: an ID is only proven by seeing it render in Telegram. If any
# icon ever shows blank in the app, tell me which button — that one
# ID gets swapped. The fallback emoji inside each <tg-emoji> tag is
# what Telegram shows instead, so messages never break.
EMOJI_IDS = {
    # --- from the published packs (new) ---
    "user": "5771887475421090729",      # TgAndroidIcons 👤
    "id": "5258477770735885832",        # TgAndroidIcons 🆔
    "clock": "5451732530048802485",     # RestrictedEmoji ⏳ timer
    "chart": "5877485980901971030",     # TgAndroidIcons 📊 stats
    "tick": "5920052658743283381",      # TgAndroidIcons ✅ confirm
    "cross": "5465665476971471368",     # RestrictedEmoji ❌ error
    "warn": "5258474669769497337",      # TgAndroidIcons ⚠️ warning
    "card": "5258260149037965799",      # TgAndroidIcons 💳 card
    "box": "5199749070830197566",       # RestrictedEmoji 🎁 gift / buy
    "plane": "5875506366050734240",     # TgAndroidIcons 🚀 rocket / send
    "back": "5877536313623711363",      # TgAndroidIcons ⬅️ back arrow
    "home": "5807868868886009920",      # TgAndroidIcons 🏠 home
    "diamond": "5807465992363710697",   # TgAndroidIcons 💎 VIP
    "refresh": "5260687119092817530",   # TgAndroidIcons 🔄 refresh
    "trash": "5258130763148172425",     # TgAndroidIcons 🗑 trash
    "settings": "5258420634785947640",  # TgAndroidIcons ⚙️ settings
    "sparkles": "5877318502947229960",  # TgAndroidIcons ✨ sparkles
    "coin": "5258368777350816286",      # TgAndroidIcons 🪙 coin
    "fire": "6008118472066732010",      # TgAndroidIcons 🔥 fire
    "star": "5874948844935974490",      # TgAndroidIcons ⭐️ star
    # --- kept from the original code (no match in the new packs) ---
    "flag": "5294010206974397371",      # 🇨🇴 Colombia
    "key": "5193070340850327783",       # 🔑 API key
    "lock": "6334379984760604198",      # 🔒 locked
    "ban": "5280803324273115630",       # 🚫 ban
    "siren": "5395695537687123235",     # 🚨 alert
}

# Fallback emoji inside <tg-emoji> tags. MUST be a real emoji per
# slot — Telegram rejects the message (ENTITY_TEXT_INVALID) if the
# inner text is not an emoji. Telegram replaces the whole tag with
# the animated custom emoji, so this emoji is never displayed
# alongside the animated one.
_FALLBACK = {
    "user": "👤", "id": "🆔", "flag": "🇨🇴", "clock": "⏳",
    "chart": "📊", "tick": "✅", "cross": "❌", "warn": "⚠️",
    "card": "💳", "box": "🎁", "key": "🔑", "lock": "🔒",
    "ban": "🚫", "plane": "🚀", "siren": "🚨",
    "back": "⬅️", "home": "🏠", "diamond": "💎",
    "refresh": "🔄", "trash": "🗑️", "settings": "⚙️",
    "sparkles": "✨", "coin": "🪙", "fire": "🔥", "star": "⭐️",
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
EMOJI_BACK = tg("back")
EMOJI_HOME = tg("home")
EMOJI_DIAMOND = tg("diamond")
EMOJI_REFRESH = tg("refresh")
EMOJI_TRASH = tg("trash")
EMOJI_SETTINGS = tg("settings")
EMOJI_SPARKLES = tg("sparkles")
EMOJI_COIN = tg("coin")
EMOJI_FIRE = tg("fire")
EMOJI_STAR = tg("star")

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
    # <blockquote> draws Telegram's blue accent bar on the left —
    # the only coloured element Telegram allows in message text.
    return (
        f"{EMOJI_TICK} <b>Welcome to Premium Bot!</b>\n"
        f"{DIV}\n\n"
        f"<blockquote>"
        f"{EMOJI_FLAG} <b>Colombia • Telegram</b> numbers\n"
        f"{EMOJI_CLOCK} OTP in seconds — fresh numbers only\n"
        f"{EMOJI_CARD} Pay only for what you buy"
        f"</blockquote>\n\n"
        f"Please send your <b>HeroSMS API Key</b> to get started:"
    )


def main_menu_text(name: str) -> str:
    return (
        f"{EMOJI_USER} <b>Welcome back, {html.escape(name or 'User')}!</b>\n"
        f"{DIV}\n\n"
        f"<blockquote>"
        f"{EMOJI_BOX} <b>Bulk Buy</b> — buy 1–50 numbers at once\n"
        f"{EMOJI_FLAG} <b>Active Numbers</b> — see &amp; cancel live numbers\n"
        f"{EMOJI_CARD} <b>Balance</b> — check your HeroSMS balance\n"
        f"{EMOJI_CHART} <b>Profile</b> — stats, expiry &amp; API key"
        f"</blockquote>\n\n"
        f"{EMOJI_PLANE} <i>Choose an option below:</i>"
    )

"""
keyboards.py — every button carries an animated premium emoji.
=============================================================
* Reply + inline buttons: `icon_custom_emoji_id` = animated custom emoji.
  (aiogram >= 3.20 is required for CopyTextButton; requirements.txt
  pins aiogram==3.34.0, where this was tested and works.)
* `style=` is kept — it is a real aiogram field in 3.34 and is ignored
  harmlessly by older clients. Do NOT downgrade aiogram below 3.20:
  on 3.13 `CopyTextButton` does not exist and the bot will not start.
* Button text is CLEAN plain text — no unicode emoji at all.
* The animated custom emoji IS the icon (icon_custom_emoji_id).
* On old Telegram clients that hide the icon, the button is still
  readable because the text itself is clean.
* callback_data is always < 64 bytes (Telegram limit).
"""
from aiogram.types import (
    CopyTextButton,
    DisabledButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder, ReplyKeyboardBuilder

from ui import EMOJI_IDS

# icon per button — all ids are the verified ones from ui.py
ICON = EMOJI_IDS


def _reply(text: str, icon: str, style: str = "primary"):
    return {"text": text, "icon_custom_emoji_id": ICON[icon], "style": style}


def _inline(text: str, icon: str, style: str = "primary", **kw):
    """Inline button with a colour: primary=blue, success=green, danger=red.
    Colour rule: buy/confirm/add = green, cancel/ban/reject/back = red,
    everything else = blue. Never all one colour in a menu."""
    d = {"text": text, "icon_custom_emoji_id": ICON[icon], "style": style}
    d.update(kw)
    return d


def main_reply_menu() -> ReplyKeyboardMarkup:
    b = ReplyKeyboardBuilder()
    b.button(**_reply("Bulk Buy Numbers", "diamond", "success"))
    b.button(**_reply("Active Numbers", "flag", "primary"))
    b.button(**_reply("Balance", "card", "success"))
    b.button(**_reply("Profile", "user", "primary"))
    b.adjust(2, 2)
    return b.as_markup(resize_keyboard=True)


def admin_reply_menu() -> ReplyKeyboardMarkup:
    b = ReplyKeyboardBuilder()
    b.button(**_reply("Users & Activity Analytics", "chart", "primary"))
    b.button(**_reply("Buy Config (Operator/Price)", "settings", "primary"))
    b.button(**_reply("Manage Excluded Prefixes", "ban", "primary"))
    b.button(**_reply("Broadcast Message", "plane", "success"))
    b.button(**_reply("Extend User Subscription", "clock", "success"))
    b.button(**_reply("Ban / Unban User", "ban", "danger"))
    b.button(**_reply("Unapprove / Revoke Access", "cross", "danger"))
    b.button(**_reply("Toggle Maintenance", "settings", "danger"))
    b.button(**_reply("Back to User Menu", "back", "primary"))
    b.adjust(1, 2, 2, 2, 1, 1)
    return b.as_markup(resize_keyboard=True)


def admin_config_menu(current_op: str, current_price: float) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(**_inline(f"Operator: {current_op.upper()}", "key", callback_data="cfg_set_operator"))
    b.button(**_inline(f"Max Price: ${current_price:.3f}", "card", callback_data="cfg_set_price"))
    b.button(**_inline("Set Any Operator", "sparkles", "success", callback_data="cfg_op_any"))
    b.button(**_inline("Set Claro Only", "flag", callback_data="cfg_op_claro"))
    b.button(**_inline("Set Movistar Only", "flag", callback_data="cfg_op_movistar"))
    b.button(**_inline("Set Tigo Only", "flag", callback_data="cfg_op_tigo"))
    b.button(**_inline("Back", "back", "danger", callback_data="menu_admin_close"))
    b.adjust(2, 2, 2, 1)
    return b.as_markup()


def prefix_manage_menu() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(**_inline("Add Prefix", "tick", "success", callback_data="pfx_add"))
    b.button(**_inline("Remove Prefix", "warn", "danger", callback_data="pfx_remove"))
    b.button(**_inline("Clear All", "trash", "danger", callback_data="pfx_clear_all"))
    b.button(**_inline("View All", "chart", callback_data="pfx_view"))
    b.button(**_inline("Back", "back", "danger", callback_data="menu_admin_close"))
    b.adjust(2, 2, 1)
    return b.as_markup()


def profile_menu() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(**_inline("Change API Key", "key", callback_data="profile_change_key"))
    b.button(**_inline("Back", "back", "danger", callback_data="menu_main"))
    b.adjust(1)
    return b.as_markup()


def back_button(callback_data: str = "menu_main") -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(**_inline("Back", "back", "danger", callback_data=callback_data))
    return b.as_markup()


# Status shown as a button under the number: green = Fresh,
# red = Registered / Banned / Locked, blue = still checking.
# Tapping it shows what the status means (see cb_status_info).
STATUS_BUTTONS = {
    "checking": ("Checking...", "clock", "primary"),
    "fresh": ("Fresh", "tick", "success"),
    "registered": ("Registered", "cross", "danger"),
    "banned": ("Banned", "ban", "danger"),
    "locked": ("Locked", "lock", "danger"),
    "unknown": ("Check Failed", "warn", "primary"),
}


def number_action_menu(activation_id: str, status_key: str = "checking",
                       phone: str = "") -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    # ONE button: the number itself, coloured by status — green when
    # fresh, red when registered/banned/locked, blue while checking.
    # One tap copies the number. No "Fresh" / "Banned" / "Registered"
    # text anywhere — the colour IS the status.
    if phone:
        num = f"+{str(phone).lstrip('+')}"
        _, _, style = STATUS_BUTTONS.get(status_key, STATUS_BUTTONS["checking"])
        b.button(text=num, copy_text=CopyTextButton(text=num),
                 icon_custom_emoji_id=ICON["flag"], style=style)
    b.button(**_inline("Refresh", "refresh", callback_data=f"refresh_{activation_id}"))
    b.button(**_inline("Cancel", "cross", "danger", callback_data=f"single_cancel_{activation_id}"))
    if phone:
        b.adjust(1, 2)
    else:
        b.adjust(2)
    return b.as_markup()


def analytics_pagination_menu(page: int, total_pages: int) -> InlineKeyboardMarkup:
    """Prev / page number / Next for the admin analytics list."""
    b = InlineKeyboardBuilder()
    if page > 0:
        b.button(**_inline("Prev", "back", callback_data=f"analytics_page_{page - 1}"))
    else:
        b.button(text="Prev", icon_custom_emoji_id=ICON["back"],
                 style="primary", disabled=DisabledButton())
    b.button(text=f"{page + 1}/{total_pages}", callback_data="noop")
    if page < total_pages - 1:
        b.button(**_inline("Next", "plane", callback_data=f"analytics_page_{page + 1}"))
    else:
        b.button(text="Next", icon_custom_emoji_id=ICON["plane"],
                 style="primary", disabled=DisabledButton())
    b.adjust(3)
    return b.as_markup()


def active_numbers_menu(activations: list) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    # Telegram limit: max 100 buttons per message — cap the list.
    for act in activations[:99]:
        aid = str(act.get("activationId", ""))
        phone = str(act.get("phoneNumber", "Unknown"))
        if aid:
            b.button(**_inline(f"Cancel +{phone}", "ban", "danger", callback_data=f"active_cancel_{aid}"))
    b.button(**_inline("Cancel All Active", "trash", "danger", callback_data="cancel_all_active"))
    b.button(**_inline("Back", "back", "danger", callback_data="menu_main"))
    b.adjust(1)
    return b.as_markup()


def otp_copy_menu(otp_code: str) -> InlineKeyboardMarkup:
    """One tap = copy. Falls back to a plain button on old aiogram."""
    b = InlineKeyboardBuilder()
    code_str = str(otp_code).strip()
    try:
        b.row(
            InlineKeyboardButton(
                text=code_str,
                copy_text=CopyTextButton(text=code_str),
                icon_custom_emoji_id=ICON["key"],
                style="success",
            )
        )
    except Exception:
        b.button(**_inline(code_str, "key", callback_data="noop"))
    return b.as_markup()


def otp_waiting_menu(activation_id: str, otp_code: str,
                     phone: str = "") -> InlineKeyboardMarkup:
    """Menu shown AFTER an OTP arrives: the code (tap = copy), the
    number (green — it worked, tap = copy), then Refresh / Cancel.
    No Resend SMS button anywhere — a 2nd OTP arrives on its own
    (poll / webhook) or by tapping Refresh."""
    b = InlineKeyboardBuilder()
    code_str = str(otp_code).strip()
    try:
        b.row(
            InlineKeyboardButton(
                text=code_str,
                copy_text=CopyTextButton(text=code_str),
                icon_custom_emoji_id=ICON["key"],
                style="success",
            )
        )
    except Exception:
        b.button(**_inline(code_str, "key", callback_data="noop"))
    if phone:
        num = f"+{str(phone).lstrip('+')}"
        b.button(text=num, copy_text=CopyTextButton(text=num),
                 icon_custom_emoji_id=ICON["flag"], style="success")
    b.button(**_inline("Refresh", "refresh", callback_data=f"refresh_{activation_id}"))
    b.button(**_inline("Cancel", "cross", "danger", callback_data=f"single_cancel_{activation_id}"))
    b.adjust(1, 1, 2)
    return b.as_markup()


def approval_duration_menu(user_id: int) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(**_inline("1 Day", "clock", callback_data=f"appr_{user_id}_1"))
    b.button(**_inline("3 Days", "clock", callback_data=f"appr_{user_id}_3"))
    b.button(**_inline("7 Days", "clock", callback_data=f"appr_{user_id}_7"))
    b.button(**_inline("30 Days", "clock", callback_data=f"appr_{user_id}_30"))
    b.button(**_inline("Lifetime", "diamond", "success", callback_data=f"appr_{user_id}_life"))
    b.button(**_inline("Reject", "cross", "danger", callback_data=f"appr_{user_id}_reject"))
    b.adjust(2, 3, 1)
    return b.as_markup()

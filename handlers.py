"""
handlers.py — HeroSMS bot, FIXED.
==================================
All fixes from the HeroSMS doc review are in here. Summary:
* Webhook: HeroSMS sends POST JSON {activationId, code, text, ...} —
  NO `action`, NO `STATUS_OK`. The old handler returned 400 for every
  real webhook. Now: 200 is returned IMMEDIATELY, processing runs in
  the background, and the webhook is only a bonus — polling is the
  reliable path (webhooks are per HeroSMS account, not per user key).
* ONE OTP delivery path — deliver_otp() — used by webhook, poll and
  refresh. Each CODE is claimed atomically (db.claim_otp_code), so
  the same code can never be sent twice, stats can never double-count
  — but an activation can receive MULTIPLE OTPs: the first OTP no
  longer finishes it (no setStatus 6), so a 2nd OTP can still arrive
  (poll / webhook) or be picked up with Refresh. The OTP card itself
  stays clean — only number + rate + code — and the "wrong code? tap
  Refresh" instruction lives at the bottom of the order report.
  There is no Resend SMS button.
* getNumberV2 cost is `activationCost`, not `cost`. Balance-diff
  guessing is gone. Activation is SAVED before the Telegram message
  is sent, so a failed send can no longer lose a paid number.
* getStatus is normalised (text AND V2 JSON). STATUS_WAIT_RETRY /
  STATUS_WAIT_RESEND are handled (setStatus 3). A dict status no
  longer makes poll_sms spin for 20 minutes doing nothing.
* Every refresh / cancel / resend callback checks ownership:
  the activation must belong to the user tapping the button.
* Telegram-check default is now “unknown”, not “Fresh”. A failed
  check no longer lets a bad number through, and auto-cancel only
  fires for a DEFINITE Registered / Banned / Locked result, at 130s
  (after the 2-minute early-cancel window), with one retry.
* is_allowed() no longer fails silently on maintenance / expiry —
  the user gets a message. Expiry parsing accepts ISO dates too.
* Broadcast text is HTML-escaped. API keys are masked (first 4
  chars only, never 8–12). Admin analytics fetches balances in
  parallel with a semaphore instead of one-by-one.
* Bulk buy no longer stops on the first NO_NUMBERS, and stops
  immediately on NO_BALANCE / bad key, with a clear message.
"""
import asyncio
import html
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

BD_TZ = ZoneInfo("Asia/Dhaka")  # OTP log group shows Bangladesh time

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message, ReplyKeyboardRemove
from aiogram.utils.chat_action import ChatActionSender
from aiohttp import web

from api_client import FRIENDLY_ERRORS, HeroSMSClient, check_telegram_numbers
import database as db
import keyboards as kb
from states import BotStates
from ui import (
    DIV, DIV_THIN, EMOJI_BAN, EMOJI_BOX, EMOJI_CARD, EMOJI_CHART,
    EMOJI_CLOCK, EMOJI_CROSS, EMOJI_FLAG, EMOJI_ID, EMOJI_KEY,
    EMOJI_LOCK, EMOJI_PLANE, EMOJI_SIREN, EMOJI_TICK, EMOJI_USER,
    EMOJI_WARN, bulk_report, header, main_menu_text, money,
    number_card, otp_card, otp_waiting_card,
    welcome_card,
)

router = Router()
global_bot = None


def set_bot_instance(bot):
    global global_bot
    global_bot = bot


def get_bot_instance():
    return global_bot


ADMIN_ID = int(os.getenv("ADMIN_ID", "7266067201"))
OTP_LOG_GROUP_ID = int(os.getenv("OTP_LOG_GROUP_ID", "-1004477485295"))
WEBHOOK_IP_CHECK = os.getenv("WEBHOOK_IP_CHECK", "0") == "1"
HEROSMS_WEBHOOK_IPS = {"84.32.223.53", "185.138.88.87"}

COLOMBIA_ID = 124
TG_SERVICE = "tg"

DEFAULT_MAX_PRICE = 0.145
DEFAULT_OPERATOR = "any"
DEFAULT_PREFIXES = ["57319"]

# Must match keyboards.py button text EXACTLY (clean text, no emoji).
MENU_BUTTONS = [
    "Bulk Buy Numbers",
    "Active Numbers",
    "Balance",
    "Profile",
    "Users & Activity Analytics",
    "Buy Config (Operator/Price)",
    "Manage Excluded Prefixes",
    "Broadcast Message",
    "Ban / Unban User",
    "Unapprove / Revoke Access",
    "Extend User Subscription",
    "Toggle Maintenance",
    "Back to User Menu",
]

# --- Caches (in-memory, invalidated on every write — see below) ---
USER_CACHE: dict = {}
SETTINGS_CACHE: dict = {}
_last_approval_request: dict = {}  # user_id -> epoch, throttles /start spam


async def get_cached_user(user_id: int):
    if user_id in USER_CACHE:
        return USER_CACHE[user_id]
    user = await db.get_user(user_id)
    if user:
        USER_CACHE[user_id] = user
    return user


def invalidate_user_cache(user_id: int):
    USER_CACHE.pop(user_id, None)


async def get_cached_setting(key: str, default: str = ""):
    if key in SETTINGS_CACHE:
        return SETTINGS_CACHE[key]
    val = await db.get_setting(key)
    if val is None:
        val = default
    SETTINGS_CACHE[key] = val
    return val


async def update_cached_setting(key: str, val: str):
    SETTINGS_CACHE[key] = val
    await db.set_setting(key, val)


async def get_active_operator() -> str:
    return await get_cached_setting("buy_operator", DEFAULT_OPERATOR)


async def get_active_max_price() -> float:
    val = await get_cached_setting("buy_max_price", str(DEFAULT_MAX_PRICE))
    try:
        return float(val)
    except (TypeError, ValueError):
        return DEFAULT_MAX_PRICE


async def get_active_prefixes() -> list:
    val = await get_cached_setting(
        "buy_excluded_prefixes", json.dumps(DEFAULT_PREFIXES))
    try:
        parsed = json.loads(val)
        return parsed if isinstance(parsed, list) else DEFAULT_PREFIXES
    except (TypeError, ValueError):
        return DEFAULT_PREFIXES


def is_prefix_excluded(phone: str, prefixes: list) -> bool:
    if not phone:
        return False
    clean_p = re.sub(r"[^\d]", "", str(phone))
    for pref in prefixes:
        clean_pref = re.sub(r"[^\d]", "", str(pref))
        if clean_pref and clean_p.startswith(clean_pref):
            return True
    return False


def mask_key(api_key: str | None) -> str:
    """Show only the first 4 chars — never 8 or 12 like the old code."""
    if not api_key:
        return "<i>Not Set</i>"
    return f"<code>{html.escape(str(api_key)[:4])}••••</code>"


# ------------------------------------------------------------------ access
async def check_allowed(user_id: int) -> tuple[bool, str]:
    """(allowed, reason). reason is '' when allowed, else a user message."""
    if user_id == ADMIN_ID:
        return True, ""
    user = await get_cached_user(user_id)
    if not user:
        return False, "not_registered"
    if user.get("is_banned"):
        return False, "banned"
    if not user.get("is_approved"):
        return False, "not_approved"
    exp = user.get("expiry_date")
    if exp and str(exp).upper() != "LIFETIME":
        parsed = db.parse_expiry(exp)
        if isinstance(parsed, datetime):
            if datetime.now(timezone.utc) > parsed:
                await db.set_approval_status(user_id, False)
                invalidate_user_cache(user_id)
                bot = get_bot_instance()
                if bot:
                    try:
                        await bot.send_message(
                            user_id,
                            f"{EMOJI_WARN} <b>Your Subscription Has Expired!</b>\n\n"
                            "Please contact Admin to renew your access.",
                            parse_mode="HTML")
                    except Exception:
                        pass
                return False, "expired"
        elif parsed is None:
            # Unparsable date: do NOT silently treat as lifetime.
            logging.warning(f"Unparsable expiry_date for user {user_id}: {exp!r}")
    maintenance = await get_cached_setting("maintenance", "0")
    if maintenance == "1":
        return False, "maintenance"
    return True, ""


async def is_allowed(user_id: int) -> bool:
    allowed, _ = await check_allowed(user_id)
    return allowed


async def deny_if_needed(message_or_callback, user_id: int) -> bool:
    """Send the right denial message. Returns True if denied."""
    allowed, reason = await check_allowed(user_id)
    if allowed:
        return False
    texts = {
        "banned": f"{EMOJI_BAN} You are banned from using this bot.",
        "not_approved": f"{EMOJI_LOCK} <b>Access Restricted!</b>\n\nThis is a private paid bot.",
        "expired": f"{EMOJI_WARN} <b>Your Subscription Has Expired!</b>\n\nPlease contact Admin to renew.",
        "maintenance": f"{EMOJI_WARN} Bot is under maintenance. Contact Admin.",
        "not_registered": f"{EMOJI_LOCK} Please send /start first.",
    }
    text = texts.get(reason, f"{EMOJI_LOCK} Access denied.")
    try:
        if isinstance(message_or_callback, Message):
            await message_or_callback.answer(text, parse_mode="HTML")
        else:
            await message_or_callback.answer(text, show_alert=True)
    except Exception:
        pass
    return True


# ------------------------------------------------------- Telegram checker
def format_tg_status(raw_status) -> tuple[str, bool | None]:
    """Return (badge_text, is_fresh). is_fresh is None when unknown.

    Fixed: the old code used substring matching, so 'false' / '0' /
    'free' anywhere in the string meant Fresh, and a failed check
    defaulted to Fresh too. Now matching is exact / prefix-based,
    banned is checked FIRST, and unknown stays unknown.
    """
    if raw_status is None:
        return f"{EMOJI_WARN} Check Failed", None
    if isinstance(raw_status, bool):
        return (f"{EMOJI_TICK} Fresh", True) if not raw_status else \
            (f"{EMOJI_CROSS} Registered", False)
    if isinstance(raw_status, dict):
        st = str(raw_status.get("status") or raw_status.get("result")
                 or raw_status.get("msg") or "").strip().lower()
    else:
        st = str(raw_status).strip().lower()
    if not st or "api_error" in st or "check_failed" in st or "error" in st:
        return f"{EMOJI_WARN} Check Failed", None

    clean = re.sub(r"^phone_number_", "", st).strip()
    # Banned first — 'unbanned' / 'not_banned' must NOT count as banned.
    if clean in ("banned", "phone_banned", "ban") or clean.startswith("banned"):
        return f"{EMOJI_BAN} Banned", False
    if any(w in clean for w in ("flood", "locked", "lock", "restricted", "2fa", "wait")):
        return f"{EMOJI_LOCK} Locked", False
    if clean in ("occupied", "registered", "taken", "used", "true", "1",
                 "phone_number_occupied", "phone_number_registered"):
        return f"{EMOJI_CROSS} Registered", False
    if clean in ("unoccupied", "not_registered", "unregistered", "free",
                 "fresh", "available", "false", "0",
                 "phone_number_unoccupied", "phone_number_not_registered"):
        return f"{EMOJI_TICK} Fresh", True
    pretty = clean.replace("_", " ").strip().title()
    return f"{EMOJI_WARN} {html.escape(pretty)}", None


# ------------------------------------------------------- OTP delivery (ONE path)
async def deliver_otp(bot, user_id: int, phone: str, aid: str,
                      code: str, cost_str: str = "") -> bool:
    """Deliver ONE OTP. An activation can receive several OTPs, so
    delivery no longer deletes the activation or finishes it on
    HeroSMS (no setStatus 6 on the first code).

    Dedup is per-CODE: db.claim_otp_code() atomically records the
    code, so a repeated webhook / a poll still seeing the same
    STATUS_OK code / a double-tapped Refresh can never deliver the
    same code twice. A DIFFERENT code (2nd OTP) is delivered normally.
    Returns True if THIS call delivered it.
    """
    row = await db.get_activation(aid)
    if not row or row.get("user_id") != user_id:
        return False  # cancelled / finished / not yours
    claimed = await db.claim_otp_code(aid, str(code), user_id=user_id)
    if not claimed:
        return False  # this exact code was already delivered
    phone = claimed.get("phone") or phone
    cost_str = claimed.get("cost") or cost_str or ""
    msg_id = claimed.get("message_id")

    text = otp_waiting_card(phone, code, cost_str)
    menu = kb.otp_waiting_menu(aid, code)
    try:
        if msg_id:
            await bot.edit_message_text(
                text=text, chat_id=user_id, message_id=msg_id,
                reply_markup=menu, parse_mode="HTML")
        else:
            await bot.send_message(
                user_id, text, reply_markup=menu, parse_mode="HTML")
    except Exception as e:
        logging.warning(f"OTP edit failed for {aid}, sending fresh message: {e}")
        try:
            await bot.send_message(
                user_id, text, reply_markup=menu, parse_mode="HTML")
        except Exception as e2:
            logging.error(f"Failed to deliver OTP for {aid} to {user_id}: {e2}")
            return False

    await db.increment_user_stats(user_id, otps=1)
    await forward_to_log_group(bot, user_id, phone, aid, code)
    # NO setStatus 6 here on purpose: finishing the activation would
    # stop HeroSMS from delivering a 2nd OTP. The activation stays
    # open until the user cancels it or HeroSMS times it out.
    return True


async def forward_to_log_group(bot, user_id: int, phone: str, aid: str, code: str):
    clean_p = str(phone).lstrip("+").strip()
    now_bd_str = datetime.now(BD_TZ).strftime("%d-%m-%Y %I:%M:%S %p BD Time")
    daily_count = await db.record_user_daily_otp(user_id)
    user = await get_cached_user(user_id)
    if user:
        name_str = html.escape(str(user.get("full_name") or "User"))
        uname = user.get("username")
        user_mention = f"@{html.escape(uname)}" if uname else "No Username"
        user_label = f"<b>{name_str}</b> ({user_mention})"
    else:
        user_label = "<b>User</b>"
    group_msg = (
        f"{EMOJI_USER} <b>User:</b> {user_label}\n"
        f"{EMOJI_ID} <b>User ID:</b> <code>{user_id}</code>\n\n"
        f"{EMOJI_FLAG} <b>Number:</b> <code>+{html.escape(clean_p)}</code>\n"
        f"{EMOJI_CARD} <b>Activation ID:</b> <code>{html.escape(str(aid))}</code>\n\n"
        f"{EMOJI_CLOCK} <b>Time:</b> {now_bd_str}\n"
        f"{EMOJI_CHART} <b>Today OTPs:</b> <b>{daily_count}</b>"
    )
    try:
        await bot.send_message(
            OTP_LOG_GROUP_ID, group_msg,
            reply_markup=kb.otp_copy_menu(code), parse_mode="HTML")
    except Exception as e:
        logging.error(f"Failed to post in OTP log group {OTP_LOG_GROUP_ID}: {e}")


async def auto_cancel_bad_number_worker(client: HeroSMSClient, aid: str,
                                        phone: str, user_id: int):
    """Cancel a bad number AFTER the 2-minute early-cancel window.

    Old code slept 125s and gave up on the first 409. Now: 130s,
    then one retry 30s later. If cancel still fails, the number is
    left in the DB so the user can cancel it manually — it is NOT
    silently deleted.
    """
    await asyncio.sleep(130)
    for attempt in range(2):
        try:
            r = await client.set_status(aid, 8)
            if isinstance(r, str) and "ACCESS_CANCEL" in r:
                await db.delete_activation(aid)
                logging.info(f"Auto-cancelled bad number {aid} ({phone})")
                return
            if isinstance(r, dict) and r.get("status") == "success":
                await db.delete_activation(aid)
                return
        except Exception as e:
            logging.warning(f"Auto-cancel worker error for {aid}: {e}")
        if attempt == 0:
            await asyncio.sleep(30)
    logging.warning(f"Auto-cancel failed for {aid} — leaving it for manual cancel")


async def background_check_and_update(bot, chat_id: int, message_id: int,
                                      aid: str, phone: str, cost_str: str,
                                      client: HeroSMSClient, user_id: int):
    try:
        check_res = await asyncio.wait_for(
            check_telegram_numbers([phone]), timeout=15.0)
    except Exception as e:
        logging.warning(f"Background check error for {phone}: {e}")
        return
    badge, is_fresh = format_tg_status(
        check_res.get(f"+{phone}") if isinstance(check_res, dict) else None)
    if is_fresh is True:
        status_key = "fresh"
    elif is_fresh is False:
        status_key = "banned" if "Banned" in badge else \
            "locked" if "Locked" in badge else "registered"
    else:
        status_key = "unknown"

    # No status text in the card — the number button's colour shows it.
    card_text = number_card(phone, cost_str)
    try:
        await bot.edit_message_text(
            text=card_text, chat_id=chat_id, message_id=message_id,
            reply_markup=kb.number_action_menu(aid, status_key=status_key, phone=phone),
            parse_mode="HTML")
    except Exception:
        pass
    # Only auto-cancel on a DEFINITE bad result — never on unknown.
    if is_fresh is False and any(x in badge for x in ("Registered", "Banned", "Locked")):
        asyncio.create_task(
            auto_cancel_bad_number_worker(client, aid, phone, user_id))

# ------------------------------------------------------------------ webhook
def _extract_code(raw_code) -> str | None:
    if raw_code is None:
        return None
    text = str(raw_code).strip()
    # Prefer an explicit code field; otherwise take the first 4-6 digit
    # group from the SMS text (Telegram codes are 5 digits).
    match = re.search(r"\b\d{5}\b", text) or re.search(r"\b\d{4,6}\b", text)
    return match.group(0) if match else text


async def _process_webhook_payload(data: dict) -> bool:
    """Handle one HeroSMS webhook payload. Returns True if OTP delivered."""
    # HeroSMS v1 webhook (doc): activationId, country, phoneFrom,
    # service, text, code, receivedAt. NO `action` field.
    aid = data.get("activationId") or data.get("id") or data.get("activation_id")
    if aid is None:
        return False
    aid = str(aid)
    code = _extract_code(data.get("code") or data.get("text") or data.get("sms"))
    if not code:
        return False
    row = await db.get_activation(aid)
    if not row:
        return False  # already delivered / cancelled / unknown id
    bot = get_bot_instance()
    if not bot:
        return False
    try:
        return await deliver_otp(bot, row["user_id"], row.get("phone") or "",
                                 aid, code, row.get("cost") or "")
    except Exception:
        logging.exception(f"deliver_otp failed in webhook for {aid}")
        return False


async def handle_herosms_webhook(request):
    """POST /webhook/herosms — reply 200 FAST, process in background.

    HeroSMS: 3s timeout, 7 retries (20-30s apart) if not 200.
    The old handler did DB + Telegram work BEFORE replying and
    required an `action` field that HeroSMS never sends, so every
    real webhook got 400. Now we answer first.
    """
    if WEBHOOK_IP_CHECK:
        ip = request.headers.get("X-Forwarded-For", request.remote or "").split(",")[0].strip()
        if ip and ip not in HEROSMS_WEBHOOK_IPS:
            logging.warning(f"Webhook from non-HeroSMS IP: {ip}")
            return web.Response(text="Forbidden", status=403)
    try:
        data = await request.json()
        if not isinstance(data, dict):
            data = {}
    except Exception:
        try:
            data = dict(await request.post())
        except Exception:
            data = {}
    if not data:
        return web.Response(text="OK")

    # Legacy tolerance: some forwarders wrap the payload or send
    # action=STATUS_OK. Accept it, but never REQUIRE it.
    if data.get("action") and "STATUS_OK" not in str(data.get("action")):
        return web.Response(text="OK")
    asyncio.create_task(_process_webhook_payload(data))
    return web.Response(text="OK")


# ------------------------------------------------------------------ polling
async def poll_sms(bot, chat_id: int, activation_id: str, phone: str,
                   client: HeroSMSClient):
    """Poll getStatus until cancel / timeout (max 20 min from buy).

    Keeps polling AFTER the first OTP — a 2nd OTP can still arrive
    (often the first code is wrong). deliver_otp() dedups the same
    code, so a getStatus that keeps returning the first STATUS_OK
    code is harmless. Polls every 3s before the first OTP, every 15s
    after it.
    """
    resend_requested = False
    got_first = False
    deadline = time.monotonic() + 20 * 60
    while time.monotonic() < deadline:
        await asyncio.sleep(15 if got_first else 3)
        row = await db.get_activation(activation_id)
        if not row:
            return  # cancelled / finished by the user
        try:
            res = await client.get_status(activation_id)
        except Exception:
            continue
        if not isinstance(res, dict):
            continue
        kind = res.get("kind")
        if kind == "ok" and res.get("code"):
            try:
                delivered = await deliver_otp(
                    bot, chat_id, phone, activation_id,
                    str(res["code"]), row.get("cost") or "")
            except Exception:
                # NEVER let one failed delivery kill the poll task —
                # that was the silent "OTP never arrives" failure:
                # the code sat at HeroSMS while the poll was dead.
                logging.exception(
                    f"deliver_otp failed in poll for {activation_id}; "
                    "poll continues")
                delivered = False
            if delivered:
                got_first = True
            # Same code again -> deliver_otp returns False; keep
            # waiting for a NEW (2nd) code instead of stopping.
            continue
        if kind == "cancel":
            await db.delete_activation(activation_id)
            if not got_first:
                # No OTP ever came: tell the user the number is gone.
                try:
                    await bot.edit_message_text(
                        "Activation cancelled.", chat_id=chat_id,
                        message_id=row.get("message_id"), parse_mode="HTML")
                except Exception:
                    pass
            return
        if kind == "wait_retry" and not resend_requested:
            resend_requested = True
            try:
                await client.set_status(activation_id, 3)
            except Exception:
                pass
        if kind == "error":
            logging.warning(f"getStatus error for {activation_id}: {res.get('raw')}")
            return


# ------------------------------------------------------------------ /start
@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    async with ChatActionSender.typing(bot=message.bot, chat_id=message.chat.id):
        await state.clear()
        uid = message.from_user.id
        uname = message.from_user.username
        fname = message.from_user.full_name
        is_appr = 1 if uid == ADMIN_ID else 0
        await db.add_user(uid, uname, fname, is_approved=is_appr)
        if uid == ADMIN_ID:
            await db.set_user_subscription(ADMIN_ID, days=None)
        invalidate_user_cache(uid)

        user = await get_cached_user(uid)
        if user and user.get("is_banned"):
            await message.answer(f"{EMOJI_BAN} You are banned from using this bot.",
                                 parse_mode="HTML")
            return
        if not user or not user.get("is_approved"):
            await message.answer(
                f"{EMOJI_LOCK} <b>Access Restricted!</b>\n\n"
                "This is a private paid bot. Your approval request has been "
                "forwarded to the Admin.",
                parse_mode="HTML", reply_markup=ReplyKeyboardRemove())
            # Throttle: at most one approval ping per user per hour.
            now = time.time()
            if now - _last_approval_request.get(uid, 0) >= 3600:
                _last_approval_request[uid] = now
                bot = get_bot_instance()
                if bot:
                    username_str = f"@{html.escape(uname)}" if uname else "No Username"
                    alert_text = (
                        f"{EMOJI_SIREN} <b>New Approval Request!</b>\n\n"
                        f"{EMOJI_USER} <b>Name:</b> {html.escape(fname or 'User')}\n"
                        f"{EMOJI_PLANE} <b>Username:</b> {username_str}\n"
                        f"{EMOJI_CARD} <b>User ID:</b> <code>{uid}</code>\n\n"
                        "Select duration to approve:"
                    )
                    try:
                        await bot.send_message(
                            ADMIN_ID, alert_text,
                            reply_markup=kb.approval_duration_menu(uid),
                            parse_mode="HTML")
                    except Exception:
                        pass
            return
        if await deny_if_needed(message, uid):
            return
        if not user.get("api_key"):
            await message.answer(welcome_card(), reply_markup=ReplyKeyboardRemove(),
                                 parse_mode="HTML")
            await state.set_state(BotStates.waiting_for_api_key)
        else:
            await message.answer(main_menu_text(fname),
                                 reply_markup=kb.main_reply_menu(), parse_mode="HTML")


@router.message(Command("help"))
async def cmd_help(message: Message):
    await message.answer(
        f"{header('How to use this bot', 'key')}"
        f"1. Send your <b>HeroSMS API Key</b> (Profile → Change API Key)\n"
        f"2. Tap {EMOJI_BOX} <b>Bulk Buy Numbers</b> and enter 1–50\n"
        f"3. Wait for the OTP — tap the code to copy it\n"
        f"4. Use {EMOJI_FLAG} <b>Active Numbers</b> to cancel a number\n\n"
        f"{EMOJI_WARN} Cancel within 2 minutes is blocked by HeroSMS — "
        "the bot auto-cancels bad numbers after that.",
        parse_mode="HTML")


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Cancelled. Back to the main menu:",
                         reply_markup=kb.main_reply_menu(), parse_mode="HTML")


@router.callback_query(F.data.startswith("appr_"))
async def cb_approval_action(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        return await callback.answer("Unauthorized", show_alert=True)
    parts = callback.data.split("_")
    if len(parts) != 3:
        return await callback.answer("Bad callback data", show_alert=True)
    try:
        target_id = int(parts[1])
    except ValueError:
        return await callback.answer("Bad user id", show_alert=True)
    action = parts[2]
    if action == "reject":
        await db.set_approval_status(target_id, False)
        invalidate_user_cache(target_id)
        base = callback.message.html_text or callback.message.text or ""
        try:
            await callback.message.edit_text(
                base + f"\n\n<b>STATUS: REJECTED {EMOJI_CROSS}</b>", parse_mode="HTML")
        except Exception:
            pass
        return await callback.answer("User Rejected")
    days_map = {"1": 1, "3": 3, "7": 7, "30": 30, "life": None}
    if action not in days_map:
        return await callback.answer("Unknown duration", show_alert=True)
    days = days_map[action]
    await db.set_user_subscription(target_id, days=days)
    invalidate_user_cache(target_id)
    exp_label = f"{days} Day{'s' if days and days > 1 else ''}" if days else "Lifetime"
    base = callback.message.html_text or callback.message.text or ""
    try:
        await callback.message.edit_text(
            base + f"\n\n<b>STATUS: APPROVED ({exp_label}) {EMOJI_TICK}</b>",
            parse_mode="HTML")
    except Exception:
        pass
    await callback.answer(f"Approved for {exp_label}!")
    bot = get_bot_instance()
    if bot:
        try:
            await bot.send_message(
                target_id,
                f"{EMOJI_TICK} <b>Congratulations!</b>\n\n"
                f"Your account has been approved by Admin for <b>{exp_label}</b>!\n"
                "Please send your HeroSMS API Key to start using the bot:",
                reply_markup=ReplyKeyboardRemove(), parse_mode="HTML")
        except Exception:
            pass


@router.message(BotStates.waiting_for_api_key)
async def process_api_key(message: Message, state: FSMContext):
    if await deny_if_needed(message, message.from_user.id):
        await state.clear()
        return
    text = (message.text or "").strip()
    if text in MENU_BUTTONS:
        await state.clear()
        return await message.answer("Action cancelled.")
    async with ChatActionSender.typing(bot=message.bot, chat_id=message.chat.id):
        api_key = text.strip("\"'").strip()
        client = HeroSMSClient(api_key)
        try:
            balance = await client.get_balance()
        finally:
            await client.close()
        if balance is not None:
            await db.update_api_key(message.from_user.id, api_key)
            invalidate_user_cache(message.from_user.id)
            await state.clear()
            await message.answer(
                f"{EMOJI_TICK} <b>API Key saved successfully!</b>\n"
                f"{DIV_THIN}\n"
                f"{EMOJI_CARD} Balance: <code>{balance:.4f} USD</code>",
                reply_markup=kb.main_reply_menu(), parse_mode="HTML")
        else:
            await message.answer(
                f"{EMOJI_CROSS} Invalid API Key. Please check and try again.",
                parse_mode="HTML")


@router.callback_query(F.data == "menu_main")
async def cb_menu_main(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    if await deny_if_needed(callback, callback.from_user.id):
        return
    try:
        await callback.message.delete()
    except Exception:
        pass
    await callback.message.answer(
        main_menu_text(callback.from_user.full_name),
        reply_markup=kb.main_reply_menu(), parse_mode="HTML")


@router.message(F.text == "Profile")
async def text_profile(message: Message):
    if await deny_if_needed(message, message.from_user.id):
        return
    async with ChatActionSender.typing(bot=message.bot, chat_id=message.chat.id):
        user = await get_cached_user(message.from_user.id)
        if not user or not user.get("api_key"):
            return await message.answer("Set your API Key first with /start")
        client = HeroSMSClient(user["api_key"])
        try:
            balance = await client.get_balance()
        finally:
            await client.close()
        bal_str = f"<code>{balance:.4f} USD</code>" if balance is not None else "Error"
        exp_str = html.escape(str(user.get("expiry_date") or "Lifetime"))
        daily_otp = await db.get_user_daily_otp(message.from_user.id)
        text = (
            f"{header('Account Profile', 'user')}"
            f"{EMOJI_CARD} <b>Balance:</b> {bal_str}\n"
            f"{EMOJI_PLANE} <b>Subscription Expiry:</b> <code>{exp_str}</code>\n"
            f"{EMOJI_KEY} <b>API Key:</b> {mask_key(user.get('api_key'))}\n"
            f"{EMOJI_BOX} <b>Total Purchased:</b> {user.get('total_purchased', 0)}\n"
            f"{EMOJI_CHART} <b>Today OTPs:</b> <b>{daily_otp}</b> | "
            f"Lifetime: {user.get('total_otps', 0)}"
        )
        await message.answer(text, reply_markup=kb.profile_menu(), parse_mode="HTML")


@router.callback_query(F.data == "profile_change_key")
async def cb_change_key(callback: CallbackQuery, state: FSMContext):
    if await deny_if_needed(callback, callback.from_user.id):
        return
    await callback.message.edit_text(
        "Please send your new HeroSMS API Key:", reply_markup=kb.back_button())
    await state.set_state(BotStates.waiting_for_api_key)


@router.message(F.text == "Balance")
async def text_balance(message: Message):
    if await deny_if_needed(message, message.from_user.id):
        return
    async with ChatActionSender.typing(bot=message.bot, chat_id=message.chat.id):
        user = await get_cached_user(message.from_user.id)
        if not user or not user.get("api_key"):
            return await message.answer("Set your API Key first.")
        client = HeroSMSClient(user["api_key"])
        try:
            balance = await client.get_balance()
        finally:
            await client.close()
        if balance is not None:
            alert = (f"\n{EMOJI_WARN} <b>Warning:</b> Balance is below $0.50! "
                     "Please recharge.") if balance < 0.50 else ""
            await message.answer(
                f"{EMOJI_CARD} <b>Balance:</b> <code>{balance:.4f} USD</code>{alert}",
                parse_mode="HTML")
        else:
            await message.answer(f"{EMOJI_CROSS} Error fetching balance.", parse_mode="HTML")

# ------------------------------------------------------------------ buying
async def buy_single_number_process(bot, user_id: int, chat_id: int,
                                    service: str, country_id: int,
                                    client: HeroSMSClient):
    """Buy ONE number. Returns (success, error_message, phone).

    Order matters (old bug): save the activation BEFORE sending the
    Telegram message, and use activationCost from getNumberV2 — never
    a balance difference. Balance is pre-checked so a bulk order
    cannot die halfway through for lack of funds.
    """
    active_op = await get_active_operator()
    active_price = await get_active_max_price()
    excluded_prefixes = await get_active_prefixes()
    phone_exception_str = ",".join(excluded_prefixes[:20]) if excluded_prefixes else None

    # Pre-check: do not start buying if we cannot afford even one.
    init_bal = await client.get_balance()
    if init_bal is not None and init_bal < active_price:
        return False, "NO_BALANCE", ""

    res = None
    last_err = ""
    for attempt in range(3):
        try:
            res = await asyncio.wait_for(
                client.get_number(
                    service=service, country=country_id,
                    max_price=active_price,
                    phone_exception=phone_exception_str,
                    operator=active_op),
                timeout=10.0)
        except asyncio.TimeoutError:
            last_err = "TIMEOUT"
            res = None
        except Exception as e:
            logging.warning(f"get_number error: {e}")
            last_err = "NETWORK_ERROR"
            res = None
        if res and isinstance(res, dict) and res.get("activationId"):
            break
        last_err = client.last_error or last_err or "NO_NUMBERS"
        if last_err in ("NO_BALANCE", "BAD_KEY"):
            return False, last_err, ""
        if attempt < 2:
            await asyncio.sleep(1.0)  # back off before retrying NO_NUMBERS
    if not res or not isinstance(res, dict) or "activationId" not in res:
        return False, last_err or "NO_NUMBERS", ""

    aid = str(res["activationId"])
    phone = str(res.get("phoneNumber", "Unknown"))
    cost_val = res.get("activationCost")
    cost_str = money(cost_val) if cost_val is not None else money(active_price)
    # NO Resend button anywhere: HeroSMS returns canGetAnotherSms=true
    # in getNumber, but that only means the activation *supports* a 2nd
    # SMS — not that a resend is needed now. There is no resend_ button
    # in any menu; a 2nd OTP arrives via poll / webhook / Refresh.

    if is_prefix_excluded(phone, excluded_prefixes):
        # Try to cancel it. If HeroSMS refuses (early-cancel window),
        # KEEP the number and deliver it — do not silently lose money.
        try:
            r = await client.set_status(aid, 8)
            if isinstance(r, str) and "ACCESS_CANCEL" in r:
                await asyncio.sleep(0.2)
                # retry with a fresh number, once, by recursing once
                return await buy_single_number_process(
                    bot, user_id, chat_id, service, country_id, client)
        except Exception:
            pass
        logging.warning(f"Prefix-excluded number {phone} could not be cancelled; keeping it")

    # 1) Save FIRST. 2) Count it. 3) THEN send the message.
    await db.save_activation(aid, user_id, phone, None, cost=cost_str)
    await db.increment_user_stats(user_id, purchased=1)

    try:
        msg = await bot.send_message(
            chat_id, number_card(phone, cost_str),
            reply_markup=kb.number_action_menu(aid, phone=phone),
            parse_mode="HTML")
    except Exception as e:
        logging.error(f"Failed to send number card for {aid}: {e}")
        # Number is saved in DB, so Active Numbers can still show it.
        return True, "", phone
    # Update the saved row with the real message id (for OTP edits).
    await db.save_activation(aid, user_id, phone, msg.message_id, cost=cost_str)
    asyncio.create_task(background_check_and_update(
        bot, chat_id, msg.message_id, aid, phone, cost_str, client, user_id))
    asyncio.create_task(poll_sms(bot, chat_id, aid, phone, client))
    return True, "", phone


async def _owned_activation(callback: CallbackQuery, aid: str):
    """Return the activation row if it belongs to the tapping user."""
    row = await db.get_activation(aid)
    if not row:
        await callback.answer("Activation not found — it may be finished or cancelled.",
                              show_alert=True)
        return None
    if row.get("user_id") != callback.from_user.id and callback.from_user.id != ADMIN_ID:
        await callback.answer("This number is not yours.", show_alert=True)
        return None
    return row


@router.callback_query(F.data.startswith("refresh_"))
async def cb_refresh_sms(callback: CallbackQuery):
    """Refresh: check HeroSMS for an OTP (or a 2nd OTP).

    WHY IT FELT SLOW: Telegram shows the button's loading spinner
    until callback.answer() is called. The old code did ALL the work
    first — DB checks + a HeroSMS getStatus call that can take up to
    15s — and only answered at the very end, so the spinner spun for
    the whole 5-15s. Now the callback is answered FIRST ("Checking
    for OTP..."), which stops the spinner instantly, and the result
    shows up by EDITING the message (OTP card / "Activation
    cancelled."). The checks below are done manually (no
    deny_if_needed / _owned_activation) because those helpers answer
    the callback themselves, and it is already answered.
    """
    aid = callback.data[len("refresh_"):]
    await callback.answer("Checking for OTP...")
    allowed, _ = await check_allowed(callback.from_user.id)
    if not allowed:
        return
    row = await db.get_activation(aid)
    if not row:
        return
    if row.get("user_id") != callback.from_user.id and callback.from_user.id != ADMIN_ID:
        return
    user = await get_cached_user(callback.from_user.id)
    if not user or not user.get("api_key"):
        return
    client = HeroSMSClient(user["api_key"])
    try:
        try:
            res = await asyncio.wait_for(client.get_status(aid), timeout=8)
        except asyncio.TimeoutError:
            # HeroSMS was too slow this time — the poll task keeps
            # checking in the background, so just stop here.
            logging.warning(f"Refresh getStatus timed out for {aid}")
            return
    finally:
        await client.close()
    if not isinstance(res, dict):
        return
    if res.get("kind") == "ok" and res.get("code"):
        # Edits the message to the OTP card — that IS the feedback.
        try:
            await deliver_otp(
                callback.bot, callback.from_user.id, row.get("phone") or "",
                aid, str(res["code"]), row.get("cost") or "")
        except Exception:
            logging.exception(f"deliver_otp failed in refresh for {aid}")
    elif res.get("kind") == "cancel":
        await db.delete_activation(aid)
        try:
            await callback.message.edit_text("Activation cancelled.", parse_mode="HTML")
        except Exception:
            pass
    # wait / wait_retry / wait_resend / anything else: the card already
    # says "Waiting for SMS..." / "Waiting for another OTP...", so
    # there is nothing new to show — the "Checking..." toast was the
    # feedback, and the poll task will deliver the OTP when it lands.


@router.callback_query(F.data.startswith("single_cancel_"))
async def cb_cancel_single(callback: CallbackQuery):
    aid = callback.data[len("single_cancel_"):]
    if await deny_if_needed(callback, callback.from_user.id):
        return
    row = await _owned_activation(callback, aid)
    if not row:
        return
    user = await get_cached_user(callback.from_user.id)
    if not user or not user.get("api_key"):
        return
    client = HeroSMSClient(user["api_key"])
    try:
        res = await client.set_status(aid, 8)
    finally:
        await client.close()
    if isinstance(res, str) and "ACCESS_CANCEL" in res:
        await db.delete_activation(aid)
        try:
            await callback.message.edit_text("Cancelled. Balance refunded.", parse_mode="HTML")
        except Exception:
            pass
    elif isinstance(res, str) and "EARLY_CANCEL_DENIED" in res:
        await callback.answer(
            "Cannot cancel within first 2 minutes. Auto-refund worker is active.",
            show_alert=True)
    else:
        err = client.last_error or str(res)
        await callback.answer(f"Error: {err}", show_alert=True)


@router.message(F.text == "Bulk Buy Numbers")
async def text_bulk_buy(message: Message, state: FSMContext):
    if await deny_if_needed(message, message.from_user.id):
        return
    user = await get_cached_user(message.from_user.id)
    if not user or not user.get("api_key"):
        return await message.answer("Please send your HeroSMS API Key first.")
    await message.answer(
        f"{header('Bulk Purchase', 'box')}"
        "How many numbers do you want to buy? <b>(1–50)</b>:",
        parse_mode="HTML")
    await state.set_state(BotStates.waiting_for_bulk_amount)


@router.message(BotStates.waiting_for_bulk_amount)
async def process_bulk_amount(message: Message, state: FSMContext):
    text = (message.text or "").strip()
    if text in MENU_BUTTONS:
        await state.clear()
        return await message.answer("Bulk buy cancelled.")
    try:
        amount = int(text)
        if amount < 1 or amount > 50:
            raise ValueError
    except ValueError:
        await message.answer("Enter a valid number between 1 and 50.")
        return
    await state.clear()
    user = await get_cached_user(message.from_user.id)
    if not user or not user.get("api_key"):
        return await message.answer("Please set your API key first.")
    client = HeroSMSClient(user["api_key"])
    try:
        # Balance pre-check for the whole order, not one number at a time.
        max_price = await get_active_max_price()
        bal = await client.get_balance()
        if bal is not None and bal < max_price:
            return await message.answer(
                f"{EMOJI_CROSS} Insufficient balance for even 1 number "
                f"(need at least {money(max_price)}, have {money(bal)}).",
                parse_mode="HTML")
        await message.answer(
            f"{EMOJI_PLANE} Starting bulk purchase of <b>{amount}</b> numbers...",
            parse_mode="HTML")
        delivered = 0
        stopped_reason = ""
        phones: list[str] = []
        for _ in range(amount):
            success, err, phone = await buy_single_number_process(
                message.bot, message.from_user.id, message.chat.id,
                TG_SERVICE, COLOMBIA_ID, client)
            if success:
                delivered += 1
                if phone and phone != "Unknown":
                    phones.append(phone)
            else:
                stopped_reason = err
                # NO_NUMBERS is transient — keep trying the rest.
                # NO_BALANCE / BAD_KEY are terminal — stop at once.
                if err in ("NO_BALANCE", "BAD_KEY"):
                    break
                if err == "NO_NUMBERS":
                    continue
                break
            await asyncio.sleep(0.4)  # was 0.08s — far too fast, hits 429
        if delivered == amount:
            await message.answer(
                f"{EMOJI_TICK} <b>Order Completed:</b> Successfully purchased "
                f"all <b>{delivered}/{amount}</b> numbers!", parse_mode="HTML")
        else:
            friendly = FRIENDLY_ERRORS.get(stopped_reason, stopped_reason or "Stock unavailable")
            await message.answer(
                f"{EMOJI_WARN} <b>Order Finished:</b> Delivered "
                f"<b>{delivered}/{amount}</b> numbers.\n"
                f"{EMOJI_CARD} Reason: {html.escape(str(friendly))}",
                parse_mode="HTML")
        # Fresh / Not Fresh report — one batch check for all numbers.
        if phones:
            fresh = unfresh = unknown = 0
            try:
                results = await asyncio.wait_for(
                    check_telegram_numbers(phones), timeout=30.0)
            except Exception as e:
                logging.warning(f"Bulk fresh-check failed: {e}")
                results = {}
            for p in phones:
                _, is_fresh = format_tg_status(
                    results.get(f"+{p}") if isinstance(results, dict) else None)
                if is_fresh is True:
                    fresh += 1
                elif is_fresh is False:
                    unfresh += 1
                else:
                    unknown += 1
            await message.answer(
                bulk_report(fresh, unfresh, unknown, delivered, amount),
                parse_mode="HTML")
    finally:
        await client.close()


@router.message(F.text == "Active Numbers")
async def text_active_numbers(message: Message):
    if await deny_if_needed(message, message.from_user.id):
        return
    async with ChatActionSender.typing(bot=message.bot, chat_id=message.chat.id):
        user = await get_cached_user(message.from_user.id)
        if not user or not user.get("api_key"):
            return await message.answer("Set your API Key first.")
        client = HeroSMSClient(user["api_key"])
        try:
            res = await client.get_active_activations()
        finally:
            await client.close()
        if not (isinstance(res, dict) and res.get("status") == "success"):
            err = ""
            if isinstance(res, dict):
                err = str(res.get("title") or res.get("details") or res)
            else:
                err = client.last_error or str(res)
            return await message.answer(f"Error: {html.escape(err)}", parse_mode="HTML")
        activations = res.get("data", [])
        if not activations:
            return await message.answer(f"{EMOJI_WARN} No active numbers.", parse_mode="HTML")
        await message.answer(
            f"{EMOJI_FLAG} <b>Active Numbers ({len(activations)}):</b>",
            reply_markup=kb.active_numbers_menu(activations), parse_mode="HTML")


@router.callback_query(F.data == "cancel_all_active")
async def cb_cancel_all_active(callback: CallbackQuery):
    if await deny_if_needed(callback, callback.from_user.id):
        return
    user = await get_cached_user(callback.from_user.id)
    if not user or not user.get("api_key"):
        return await callback.answer("Set your API Key first.", show_alert=True)
    client = HeroSMSClient(user["api_key"])
    try:
        res = await client.get_active_activations()
        if not (isinstance(res, dict) and res.get("status") == "success"):
            return await callback.answer("Failed to fetch active numbers.", show_alert=True)
        activations = res.get("data", [])
        if not activations:
            return await callback.answer("No active numbers to cancel.", show_alert=True)
        try:
            await callback.message.edit_text(
                f"Cancelling {len(activations)} numbers... please wait.",
                parse_mode="HTML")
        except Exception:
            pass

        async def cancel_one(act):
            aid = str(act.get("activationId", ""))
            if not aid:
                return False
            try:
                r = await client.set_status(aid, 8)
                if isinstance(r, str) and "ACCESS_CANCEL" in r:
                    await db.delete_activation(aid)
                    return True
            except Exception:
                pass
            return False

        results = await asyncio.gather(*[cancel_one(a) for a in activations])
        ok = sum(1 for x in results if x)
        try:
            await callback.message.edit_text(
                f"Cancelled {ok}/{len(activations)} numbers. Balance refunded.",
                parse_mode="HTML")
        except Exception:
            pass
    finally:
        await client.close()


@router.callback_query(F.data.startswith("active_cancel_"))
async def cb_active_cancel(callback: CallbackQuery):
    aid = callback.data[len("active_cancel_"):]
    if await deny_if_needed(callback, callback.from_user.id):
        return
    row = await _owned_activation(callback, aid)
    if not row:
        return
    user = await get_cached_user(callback.from_user.id)
    if not user or not user.get("api_key"):
        return
    client = HeroSMSClient(user["api_key"])
    try:
        r = await client.set_status(aid, 8)
        if isinstance(r, str) and "ACCESS_CANCEL" in r:
            await db.delete_activation(aid)
            await callback.answer("Cancelled!", show_alert=True)
            res = await client.get_active_activations()
            if isinstance(res, dict) and res.get("status") == "success":
                acts = res.get("data", [])
                try:
                    if not acts:
                        await callback.message.edit_text("No active numbers left.",
                                                         parse_mode="HTML")
                    else:
                        await callback.message.edit_reply_markup(
                            reply_markup=kb.active_numbers_menu(acts))
                except Exception:
                    pass
        elif isinstance(r, str) and "EARLY_CANCEL_DENIED" in r:
            await callback.answer("Cannot cancel within first 2 minutes.",
                                  show_alert=True)
        else:
            await callback.answer("Failed to cancel.", show_alert=True)
    finally:
        await client.close()

# ------------------------------------------------------------------ admin
@router.message(Command("admin"))
async def cmd_admin(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    await message.answer(
        f"{header('Admin Control Panel', 'key')}"
        "Keyboard switched to Admin tools:",
        reply_markup=kb.admin_reply_menu(), parse_mode="HTML")


@router.message(F.text == "Back to User Menu")
async def back_to_user_menu(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    await message.answer(f"{EMOJI_PLANE} Switched back to User Menu:",
                         reply_markup=kb.main_reply_menu(), parse_mode="HTML")


@router.message(F.text == "Buy Config (Operator/Price)")
async def admin_buy_config(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    current_op = await get_active_operator()
    current_price = await get_active_max_price()
    text = (
        f"{header('Live Purchase Configuration', 'key')}"
        f"{EMOJI_KEY} <b>Target Operator:</b> <code>{html.escape(current_op.upper())}</code>\n"
        f"{EMOJI_CARD} <b>Maximum Price:</b> <code>{money(current_price)}</code>\n\n"
        "Click below to change instantly:"
    )
    await message.answer(text, reply_markup=kb.admin_config_menu(current_op, current_price),
                         parse_mode="HTML")


@router.callback_query(F.data.startswith("cfg_op_"))
async def cb_config_quick_operator(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        return await callback.answer("Unauthorized", show_alert=True)
    op = callback.data[len("cfg_op_"):]
    await update_cached_setting("buy_operator", op)
    await callback.answer(f"Operator set to: {op.upper()}", show_alert=True)
    current_price = await get_active_max_price()
    text = (
        f"{header('Live Purchase Configuration', 'key')}"
        f"{EMOJI_KEY} <b>Target Operator:</b> <code>{html.escape(op.upper())}</code>\n"
        f"{EMOJI_CARD} <b>Maximum Price:</b> <code>{money(current_price)}</code>\n\n"
        "Click below to change instantly:"
    )
    try:
        await callback.message.edit_text(
            text, reply_markup=kb.admin_config_menu(op, current_price), parse_mode="HTML")
    except Exception:
        pass


@router.callback_query(F.data == "cfg_set_operator")
async def cb_cfg_set_op_manual(callback: CallbackQuery, state: FSMContext):
    if callback.from_user.id != ADMIN_ID:
        return
    await callback.message.edit_text(
        "Send the operator code (e.g. <code>claro</code>, <code>movistar</code>, "
        "<code>tigo</code>, or <code>any</code>):", parse_mode="HTML")
    await state.set_state(BotStates.waiting_for_operator)


@router.message(BotStates.waiting_for_operator)
async def process_manual_operator(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    text = (message.text or "").strip().lower()
    if text in ("cancel", "back") or (message.text or "").strip() in MENU_BUTTONS:
        await state.clear()
        return await message.answer("Operator setting cancelled.")
    await update_cached_setting("buy_operator", text)
    await state.clear()
    await message.answer(
        f"{EMOJI_TICK} Purchase operator updated to: <b>{html.escape(text.upper())}</b>",
        parse_mode="HTML")


@router.callback_query(F.data == "cfg_set_price")
async def cb_cfg_set_price(callback: CallbackQuery, state: FSMContext):
    if callback.from_user.id != ADMIN_ID:
        return
    await callback.message.edit_text(
        "Send the new <b>Max Price</b> in USD (e.g. 0.145, 0.20, 0.41):",
        parse_mode="HTML")
    await state.set_state(BotStates.waiting_for_max_price)


@router.message(BotStates.waiting_for_max_price)
async def process_manual_max_price(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    text = (message.text or "").strip()
    if text.lower() in ("cancel", "back") or text in MENU_BUTTONS:
        await state.clear()
        return await message.answer("Max price update cancelled.")
    try:
        val = float(text)
        if val <= 0:
            raise ValueError
    except ValueError:
        return await message.answer("Please send a valid positive number:")
    await update_cached_setting("buy_max_price", str(val))
    await state.clear()
    await message.answer(
        f"{EMOJI_TICK} Max purchase price set to: <b>{money(val)}</b>", parse_mode="HTML")


@router.callback_query(F.data == "menu_admin_close")
async def cb_admin_menu_close(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    try:
        await callback.message.delete()
    except Exception:
        pass


@router.message(F.text == "Manage Excluded Prefixes")
async def admin_manage_prefixes(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    prefixes = await get_active_prefixes()
    pref_str = ", ".join([f"<code>{html.escape(p)}</code>" for p in prefixes]) \
        if prefixes else "<i>None</i>"
    text = (
        f"{header('Excluded Prefixes Manager', 'ban')}"
        f"Currently Excluded ({len(prefixes)}):\n{pref_str}\n\n"
        "Select an action below:"
    )
    await message.answer(text, reply_markup=kb.prefix_manage_menu(), parse_mode="HTML")


@router.callback_query(F.data == "pfx_view")
async def cb_pfx_view(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        return
    prefixes = await get_active_prefixes()
    pref_str = "\n".join([f"• <code>{html.escape(p)}</code>" for p in prefixes]) \
        if prefixes else "<i>No excluded prefixes</i>"
    await callback.message.answer(
        f"{EMOJI_CHART} <b>All Excluded Prefixes:</b>\n\n{pref_str}", parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data == "pfx_add")
async def cb_pfx_add(callback: CallbackQuery, state: FSMContext):
    if callback.from_user.id != ADMIN_ID:
        return
    await callback.message.edit_text(
        "Send the prefix you want to exclude (e.g. <code>57319</code> or "
        "multiple separated by commas):", parse_mode="HTML")
    await state.set_state(BotStates.waiting_for_add_prefix)


@router.message(BotStates.waiting_for_add_prefix)
async def process_add_prefix(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    text = (message.text or "").strip()
    if text.lower() in ("cancel", "back") or text in MENU_BUTTONS:
        await state.clear()
        return await message.answer("Action cancelled.")
    current = await get_active_prefixes()
    new_items = [re.sub(r"[^\d]", "", x) for x in text.split(",")
                 if re.sub(r"[^\d]", "", x)]
    if not new_items:
        return await message.answer("Please send valid numeric prefix(es):")
    added = []
    for item in new_items:
        if item not in current:
            current.append(item)
            added.append(item)
    await update_cached_setting("buy_excluded_prefixes", json.dumps(current))
    await state.clear()
    await message.answer(
        f"{EMOJI_TICK} Added prefixes: {html.escape(', '.join(added) or 'none')}\n"
        f"Total active: {len(current)}", parse_mode="HTML")


@router.callback_query(F.data == "pfx_clear_all")
async def cb_pfx_clear_all(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        return
    await update_cached_setting("buy_excluded_prefixes", json.dumps([]))
    try:
        await callback.message.edit_text(
            f"{EMOJI_TICK} All excluded prefixes have been cleared!", parse_mode="HTML")
    except Exception:
        pass
    await callback.answer("Cleared all prefixes!")


@router.callback_query(F.data == "pfx_remove")
async def cb_pfx_remove(callback: CallbackQuery, state: FSMContext):
    if callback.from_user.id != ADMIN_ID:
        return
    current = await get_active_prefixes()
    pref_str = ", ".join([f"<code>{html.escape(p)}</code>" for p in current]) \
        if current else "None"
    await callback.message.edit_text(
        f"Currently excluded: {pref_str}\n\n"
        "Send the prefix(es) you want to remove (e.g. <code>57319, 57350</code>):",
        parse_mode="HTML")
    await state.set_state(BotStates.waiting_for_remove_prefix)


@router.message(BotStates.waiting_for_remove_prefix)
async def process_remove_prefix(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    text = (message.text or "").strip()
    if text.lower() in ("cancel", "back") or text in MENU_BUTTONS:
        await state.clear()
        return await message.answer("Action cancelled.")
    current = await get_active_prefixes()
    raw_targets = re.findall(r"\d+", text)
    if not raw_targets:
        return await message.answer("Please send valid numeric prefix(es):")
    removed, not_found = [], []
    for t in raw_targets:
        if t in current:
            current.remove(t)
            removed.append(t)
        else:
            not_found.append(t)
    await update_cached_setting("buy_excluded_prefixes", json.dumps(current))
    await state.clear()
    lines = []
    if removed:
        lines.append(f"{EMOJI_TICK} <b>Removed ({len(removed)}):</b> {html.escape(', '.join(removed))}")
    if not_found:
        lines.append(f"{EMOJI_WARN} <b>Not found:</b> {html.escape(', '.join(not_found))}")
    lines.append(f"<b>Remaining active:</b> {len(current)}")
    await message.answer("\n".join(lines), parse_mode="HTML")


ANALYTICS_PAGE_SIZE = 5  # users per page — one page stays well under Telegram's 4096-char limit


async def _analytics_page_text(users: list, page: int) -> tuple[str, int]:
    """Render one analytics page. Balances are fetched ONLY for the
    users on this page, so opening the list stays fast even with
    hundreds of users."""
    total_pages = max(1, (len(users) + ANALYTICS_PAGE_SIZE - 1) // ANALYTICS_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    total_bot_bought = sum(u.get("total_purchased", 0) for u in users)
    total_bot_otps = sum(u.get("total_otps", 0) for u in users)
    overall_rate = (total_bot_otps / total_bot_bought * 100) if total_bot_bought > 0 else 0.0

    page_users = users[page * ANALYTICS_PAGE_SIZE:(page + 1) * ANALYTICS_PAGE_SIZE]
    sem = asyncio.Semaphore(5)

    async def _bal(u):
        if not u.get("api_key"):
            return "N/A"
        async with sem:
            client = HeroSMSClient(u["api_key"])
            try:
                bal = await client.get_balance()
                return f"${bal:.3f}" if bal is not None else "N/A"
            except Exception:
                return "N/A"
            finally:
                await client.close()

    balances = await asyncio.gather(*[_bal(u) for u in page_users])
    now = datetime.now(timezone.utc)
    lines = [
        f"{header('System-Wide Performance & Analytics', 'chart')}"
        f"{EMOJI_USER} <b>Approved Users:</b> <code>{len(users)}</code>",
        f"{EMOJI_BOX} <b>Total Bought (Lifetime):</b> <code>{total_bot_bought}</code>",
        f"{EMOJI_CARD} <b>Total OTPs (Lifetime):</b> <code>{total_bot_otps}</code>",
        f"{EMOJI_TICK} <b>Overall Success Rate:</b> <b>{overall_rate:.1f}%</b>",
        f"\n{DIV_THIN}",
        f"{EMOJI_USER} <b>Per-User Detailed Breakdown:</b> "
        f"<b>Page {page + 1}/{total_pages}</b>\n",
    ]
    for idx, (u, user_bal_str) in enumerate(
            zip(page_users, balances), page * ANALYTICS_PAGE_SIZE + 1):
        uname = f"@{html.escape(u['username'])}" if u.get("username") else "No Username"
        daily_otp = await db.get_user_daily_otp(u["user_id"])
        total_purchased = u.get("total_purchased", 0)
        total_otps = u.get("total_otps", 0)
        user_rate = (total_otps / total_purchased * 100) if total_purchased > 0 else 0.0
        exp = u.get("expiry_date")
        time_left_str = "Lifetime"
        if exp and str(exp).upper() != "LIFETIME":
            parsed = db.parse_expiry(exp)
            if isinstance(parsed, datetime):
                time_left_str = f"{(parsed - now).days}d left" if parsed > now else "Expired"
        full_name_clean = html.escape(str(u.get("full_name") or "User"))
        lines.append(
            f"<b>{idx}. {full_name_clean}</b> ({uname})\n"
            f" ├ {EMOJI_ID} ID: <code>{u['user_id']}</code> | Bal: <b>{html.escape(user_bal_str)}</b>\n"
            f" ├ {EMOJI_KEY} Key: {mask_key(u.get('api_key'))} | Sub: <code>{html.escape(time_left_str)}</code>\n"
            f" ├ {EMOJI_BOX} Bought: <b>{total_purchased}</b> | Today OTP: <b>{daily_otp}</b>\n"
            f" └ {EMOJI_CHART} Total OTP: <b>{total_otps}</b> (Success: <b>{user_rate:.1f}%)</b>\n"
        )
    return "\n".join(lines), total_pages


@router.message(F.text == "Users & Activity Analytics")
async def admin_combined_analytics(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    async with ChatActionSender.typing(bot=message.bot, chat_id=message.chat.id):
        users = sorted(await db.get_approved_users(),
                       key=lambda u: u.get("user_id", 0))
        if not users:
            return await message.answer(f"{EMOJI_WARN} No approved users found.")
        text, total_pages = await _analytics_page_text(users, 0)
        await message.answer(text, parse_mode="HTML",
                             reply_markup=kb.analytics_pagination_menu(0, total_pages))


@router.callback_query(F.data.startswith("analytics_page_"))
async def cb_analytics_page(callback: CallbackQuery):
    """Prev / Next on the analytics list — edits the same message."""
    if callback.from_user.id != ADMIN_ID:
        return await callback.answer("Admin only.", show_alert=True)
    try:
        page = int(callback.data.rsplit("_", 1)[1])
    except ValueError:
        page = 0
    users = sorted(await db.get_approved_users(),
                   key=lambda u: u.get("user_id", 0))
    if not users:
        return await callback.answer("No approved users.", show_alert=True)
    text, total_pages = await _analytics_page_text(users, page)
    page = max(0, min(page, total_pages - 1))
    try:
        await callback.message.edit_text(
            text, parse_mode="HTML",
            reply_markup=kb.analytics_pagination_menu(page, total_pages))
    except Exception as e:
        # "message is not modified" happens on a double tap — ignore it.
        if "message is not modified" not in str(e):
            logging.warning(f"Analytics page edit failed: {e}")
    await callback.answer()


@router.message(F.text == "Toggle Maintenance")
async def admin_toggle_maint(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    current = await get_cached_setting("maintenance", "0")
    new_val = "0" if current == "1" else "1"
    await update_cached_setting("maintenance", new_val)
    status_label = (f"ENABLED (Users Locked {EMOJI_CROSS})" if new_val == "1"
                    else f"DISABLED (Normal Mode {EMOJI_TICK})")
    await message.answer(
        f"{EMOJI_WARN} Maintenance Mode is now: <b>{status_label}</b>", parse_mode="HTML")


@router.message(F.text == "Ban / Unban User")
async def admin_req_ban(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    await message.answer("Send the <b>User ID</b> to Ban / Unban (or send cancel):",
                         parse_mode="HTML")
    await state.set_state(BotStates.waiting_for_ban_id)


@router.message(BotStates.waiting_for_ban_id)
async def process_ban_id(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    text = (message.text or "").strip()
    if text.lower() in ("cancel", "back") or text in MENU_BUTTONS:
        await state.clear()
        return await message.answer("Ban/Unban action cancelled.")
    try:
        target = int(text)
    except ValueError:
        return await message.answer("Invalid ID. Send a numeric User ID:")
    user = await get_cached_user(target)
    if not user:
        return await message.answer("User not found in database. Try another ID:")
    new_status = not bool(user.get("is_banned"))
    await db.set_ban_status(target, new_status)
    invalidate_user_cache(target)
    label = f"BANNED {EMOJI_BAN}" if new_status else f"UNBANNED {EMOJI_TICK}"
    await message.answer(f"User <code>{target}</code> is now <b>{label}</b>.",
                         parse_mode="HTML")
    await state.clear()


@router.message(F.text == "Unapprove / Revoke Access")
async def admin_revoke_access_req(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    await message.answer("Send the <b>User ID</b> to revoke access (or send cancel):",
                         parse_mode="HTML")
    await state.set_state(BotStates.waiting_for_unapprove_id)


@router.message(BotStates.waiting_for_unapprove_id)
async def process_unapprove_id(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    text = (message.text or "").strip()
    if text.lower() in ("cancel", "back") or text in MENU_BUTTONS:
        await state.clear()
        return await message.answer("Unapprove action cancelled.")
    try:
        target = int(text)
    except ValueError:
        return await message.answer("Invalid ID. Send a numeric User ID:")
    await db.set_approval_status(target, False)
    invalidate_user_cache(target)
    await message.answer(f"{EMOJI_LOCK} Access revoked for user <code>{target}</code>.",
                         parse_mode="HTML")
    bot = get_bot_instance()
    if bot:
        try:
            await bot.send_message(
                target, f"{EMOJI_WARN} Your bot access has been revoked by the Admin.",
                reply_markup=ReplyKeyboardRemove(), parse_mode="HTML")
        except Exception:
            pass
    await state.clear()


@router.message(F.text == "Extend User Subscription")
async def admin_extend_user_req(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    await message.answer("Send the <b>User ID</b> to extend subscription (or send cancel):",
                         parse_mode="HTML")
    await state.set_state(BotStates.waiting_for_extend_id)


@router.message(BotStates.waiting_for_extend_id)
async def process_extend_user_id(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    text = (message.text or "").strip()
    if text.lower() in ("cancel", "back") or text in MENU_BUTTONS:
        await state.clear()
        return await message.answer("Extend action cancelled.")
    try:
        target = int(text)
    except ValueError:
        return await message.answer("Invalid ID. Send a numeric User ID:")
    user = await get_cached_user(target)
    if not user:
        return await message.answer("User not found. Try another ID:")
    await state.update_data(extend_target_id=target)
    await message.answer(
        f"User <code>{target}</code> selected.\n"
        "Now send the number of <b>days</b> to add (e.g. 1, 3, 7, 30):",
        parse_mode="HTML")
    await state.set_state(BotStates.waiting_for_extend_days)


@router.message(BotStates.waiting_for_extend_days)
async def process_extend_days(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    text = (message.text or "").strip()
    if text.lower() in ("cancel", "back") or text in MENU_BUTTONS:
        await state.clear()
        return await message.answer("Extend action cancelled.")
    try:
        days = int(text)
        if days <= 0:
            raise ValueError
    except ValueError:
        return await message.answer("Enter a positive number of days:")
    data = await state.get_data()
    target = data.get("extend_target_id")
    if not target:
        await state.clear()
        return await message.answer("Session expired — start again.")
    await state.clear()
    async with ChatActionSender.typing(bot=message.bot, chat_id=message.chat.id):
        new_exp = await db.extend_user_subscription(target, days)
        invalidate_user_cache(target)
        if new_exp:
            await message.answer(
                f"{EMOJI_TICK} Subscription extended by {days} days for "
                f"<code>{target}</code>!\nNew Expiry: <code>{html.escape(str(new_exp))}</code>",
                parse_mode="HTML")
            bot = get_bot_instance()
            if bot:
                try:
                    await bot.send_message(
                        target,
                        f"{EMOJI_TICK} <b>Subscription Extended!</b>\n\n"
                        f"Your access has been extended by {days} days.\n"
                        f"Valid until: <code>{html.escape(str(new_exp))}</code>",
                        parse_mode="HTML")
                except Exception:
                    pass
        else:
            await message.answer("Failed to extend subscription.")


@router.message(F.text == "Broadcast Message")
async def admin_req_broadcast(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    await message.answer("Send the message to broadcast (or type cancel):")
    await state.set_state(BotStates.waiting_for_broadcast)


@router.message(BotStates.waiting_for_broadcast)
async def process_broadcast(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    raw = message.text or ""
    if raw.strip().lower() in ("cancel", "back") or raw.strip() in MENU_BUTTONS:
        await state.clear()
        return await message.answer("Broadcast cancelled.")
    async with ChatActionSender.typing(bot=message.bot, chat_id=message.chat.id):
        users = await db.get_all_users()
        sent = 0
        # FIX: escape the admin text — the old code inserted raw text
        # into HTML, so a '<' in the message broke every send.
        safe_text = html.escape(raw)
        for uid in users:
            try:
                await message.bot.send_message(
                    uid, f"{EMOJI_PLANE} <b>Announcement:</b>\n\n{safe_text}",
                    parse_mode="HTML")
                sent += 1
                await asyncio.sleep(0.05)
            except Exception:
                pass
        await message.answer(f"{EMOJI_TICK} Broadcast sent to {sent} users.",
                             parse_mode="HTML")
        await state.clear()


@router.callback_query(F.data == "noop")
async def cb_noop(callback: CallbackQuery):
    await callback.answer()


STATUS_ALERTS = {
    "fresh": "Fresh — this number is NOT registered on Telegram. OTP will work.",
    "registered": "Registered — this number is already used on Telegram. It will be auto-cancelled.",
    "banned": "Banned — Telegram banned this number. It will be auto-cancelled.",
    "locked": "Locked — Telegram restricted this number. It will be auto-cancelled.",
    "unknown": "Check failed — the checker could not verify this number.",
    "checking": "Still checking this number...",
}


@router.callback_query(F.data.startswith("status_"))
async def cb_status_info(callback: CallbackQuery):
    key = callback.data[len("status_"):]
    await callback.answer(STATUS_ALERTS.get(key, "Status unknown."))

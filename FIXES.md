# FIXES.md — every bug found, and what changed

Doc checked: https://hero-sms.com/api — OpenAPI 3.2.0, 47 paths, 212 KB.
Files reviewed: handlers.py, keyboards__2.py, api_client.py,
database.py, bot__2.py, states.py, requirements.txt.

## CRITICAL — fixed

1. **Webhook dead (handlers.py + bot__2.py)**
   Doc webhook: `POST JSON {activationId, country, phoneFrom, service,
   text, code, receivedAt}`. No `action`, no `STATUS_OK`.
   Old code required `action == "STATUS_OK"` and returned 400 otherwise
   → every real webhook was rejected. It also did DB + Telegram work
   before replying (doc: 3s timeout, 7 retries).
   Fix: return 200 immediately, process in background (`asyncio.create_task`),
   accept the v1 format (legacy `STATUS_OK` still tolerated).
   Also: webhook route is now POST-only at `/webhook/herosms`
   (old code also registered GET /webhook).

2. **Duplicate OTP delivery (handlers.py)**
   Webhook + `poll_sms` + Refresh all delivered independently, each
   incrementing stats and posting to the log group.
   Fix: single `deliver_otp()` path + `db.claim_activation()`
   (`DELETE ... RETURNING`) — only the first caller ever gets the row.

3. **Wrong cost field (handlers.py + api_client.py)**
   `getNumberV2` returns `activationCost`, the code read `res.get("cost")`
   → always None → price was guessed from a balance difference.
   Fix: `api_client.get_number()` normalises to `activationCost`/`cost`,
   handlers use that. No balance-diff guessing.

4. **getStatus V2 ignored (handlers.py)**
   `poll_sms` only handled `str` starting with `STATUS_OK:` /
   `STATUS_CANCEL`. A dict (V2) response made it loop 20 min doing nothing.
   Fix: `api_client.get_status()` normalises text + V2 JSON to
   `{kind: wait|ok|cancel|wait_retry|wait_resend|error, code}`.
   `STATUS_WAIT_RETRY` now triggers `setStatus 3` once; a new
   “Resend SMS” button calls it too.

5. **Money loss on buy (handlers.py)**
   Old order: increment stats → send Telegram message → save activation.
   If the send failed, a paid number was never saved.
   Fix: save activation → increment → send → update message_id.
   Plus a balance pre-check for the whole bulk order.

6. **No ownership check (handlers.py)**
   Refresh / Cancel / Active-cancel accepted any `activationId` from
   any user, with no `is_allowed` check in several callbacks.
   Fix: `_owned_activation()` on every such callback + `deny_if_needed()`.

7. **Checker secret leaked (api_client.py)**
   `CHECKER_AUTH = "user8354"`, `CHECKER_API_KEY = "SIGUzg7Xf7euGs8B"`
   were hard-coded, over plain `http://`.
   Fix: env vars `CHECKER_URL / CHECKER_AUTH / CHECKER_API_KEY`.
   If unset, the check is skipped (returns CHECK_FAILED) instead of
   leaking a secret. Checker is now async aiohttp, not blocking
   requests/urllib in a thread.

8. **CopyTextButton / aiogram version (keyboards__2.py, requirements.txt)**
   Tested: `CopyTextButton` does NOT exist in aiogram 3.13.1 — import
   fails and the bot never starts. It exists in 3.34.0.
   `requirements.txt` said `aiogram>=3.4.0` (unpinned).
   Fix: pin `aiogram==3.34.0` (+ aiohttp/asyncpg pinned).

## MAJOR — fixed

9. **Telegram-check logic (handlers.py)**
   Substring matching made `"false"` / `"0"` / `"free"` anywhere mean
   Fresh, and a failed check defaulted to `is_fresh=True`.
   Fix: exact/prefix matching, banned checked first, unknown stays
   `None` (never auto-cancels, never shows Fresh).

10. **Auto-cancel race (handlers.py)**
    Slept 125s (2-min early-cancel window is 120s) and gave up on the
    first 409. Fix: 130s + one retry after 30s; if it still fails the
    number is kept in the DB for manual cancel, not deleted.

11. **Bulk buy (handlers.py)**
    Broke on the first failure, slept 0.08s between buys (429 risk),
    no balance pre-check. Fix: continues on `NO_NUMBERS`, stops at
    once on `NO_BALANCE` / `BAD_KEY`, 0.4s delay, clear reason shown.

12. **setStatus response checks (handlers.py)**
    Code checked for `"STATUS_CANCEL"` in a `setStatus` response —
    that string belongs to `getStatus`. `setStatus` returns
    `ACCESS_CANCEL` / `ACCESS_ACTIVATION` / `ACCESS_RETRY_GET`.
    Fix: check the right strings everywhere; 409 → `EARLY_CANCEL_DENIED`.

13. **Silent failures (handlers.py)**
    `is_allowed()` returned False with no message on maintenance /
    expiry; many `except: pass` blocks swallowed errors.
    Fix: `check_allowed()` returns a reason, `deny_if_needed()` sends
    the right message. Expiry parsing now accepts ISO dates via
    `db.parse_expiry()`; an unparsable date is logged, NOT treated
    as lifetime.

14. **API key leak (handlers.py)**
    Profile showed the first 12 chars, analytics the first 8.
    Fix: `mask_key()` shows the first 4 chars only.

15. **Broadcast HTML injection (handlers.py)**
    Admin text was inserted raw into HTML. Fix: `html.escape()`.

16. **/start approval spam (handlers.py)**
    Every /start re-sent an approval request to the admin.
    Fix: throttled to 1 per user per hour.

17. **Admin analytics slow (handlers.py)**
    Fetched every user's balance one-by-one. Fix: `asyncio.gather`
    with a semaphore of 5. Message splitting now splits by line so
    HTML tags are never cut in half.

18. **API client: new session per request (api_client.py)**
    Fix: one shared `aiohttp.ClientSession`, `close()` on the client.
    HTTP 401/402/404/409/422 are now surfaced via `last_error`
    instead of being returned as fake success data.

19. **Deprecated endpoints (api_client.py)**
    `getPrices` / `getTopCountriesByService` are deprecated in the doc.
    Fix: added `get_offers()` using the new
    `GET /api/v1/activations/offers/{verificationType}`; `get_prices()`
    kept only for compatibility.

20. **Database (database.py)**
    Added `claim_activation()`, indexes on `activations(user_id)` /
    `created_at`, `created_at` column, `close_pool()`, `parse_expiry()`,
    `get_user_activations()`.

21. **bot.py shutdown (bot__2.py → bot.py)**
    Web server / bot session / DB pool were never closed on shutdown.
    Fix: `runner.cleanup()` + `bot.session.close()` + `db.close_pool()`
    in `finally`. `.env` loading via python-dotenv.

## DESIGN — new

22. **Animated emoji on every button**
    `<tg-emoji>` tags do NOT work in button text (plain string only —
    the tag would show literally). The correct mechanism is
    `icon_custom_emoji_id` on the button, which is what `keyboards.py`
    now does for every reply + inline button, using only the verified
    emoji-ids from the original code. Button text also keeps a unicode
    emoji as a fallback for old clients. Message cards use the
    `<tg-emoji>` set in `ui.py` (new file) with consistent headers
    and `━━━━━━━━` dividers. A new “Resend SMS” button appears when
    HeroSMS says `canGetAnotherSms` is true. New `/help` and `/cancel`
    commands. The duplicate “Toggle Maintenance” button text is gone
    (it was listed twice in MENU_BUTTONS).

## NOT fixed / needs the user to verify

* **Country 33 = Colombia?** The doc does not list the country table.
  Verify with `getCountries` (or the HeroSMS dashboard) before trusting
  bulk buys. Same for operators `claro / movistar / tigo` and the
  $0.145 max price — check `getOperators` / offers for country 33.
* **Webhook per-account limit:** a webhook configured on the admin's
  HeroSMS account only fires for the admin's own key. Other users'
  OTPs will still come via polling — by design, not a bug.
* **API keys are stored in plain text** in Postgres, as before —
  HeroSMS needs the raw key on every call. Encrypt at rest only if
  you add a key-management step (see README).
* **Checker service** (`api.agbots.site:8080`) is a third-party
  service, not HeroSMS. Its exact status strings are not in the
  HeroSMS doc — `format_tg_status()` now handles the common ones
  and treats anything unknown as “Check Failed”, never as Fresh.

# HeroSMS Telegram Bot — FIXED + Redesigned

Colombia 🇨🇴 Telegram numbers via HeroSMS. Buy 1–50 numbers, get the OTP
in seconds, cancel bad numbers automatically.

## What changed (short version)

See **FIXES.md** for the full list. The big ones:

1. **Webhook fixed** — HeroSMS sends `POST {activationId, code, text, …}`,
   no `action` / `STATUS_OK`. Old code returned 400 for every real webhook.
   Now it answers 200 immediately and processes in the background.
2. **No more duplicate OTPs** — one delivery path (`deliver_otp`) with an
   atomic DB claim. Webhook + poll + refresh can no longer triple-send.
3. **Real prices** — `getNumberV2` returns `activationCost`, not `cost`.
   No more balance-difference guessing. Activation is saved *before*
   the Telegram message is sent.
4. **Ownership checks** — refresh / cancel / resend now verify the
   number belongs to the user tapping the button.
5. **Design** — every button has an animated premium emoji via
   `icon_custom_emoji_id` (aiogram 3.34), every card uses the verified
   `<tg-emoji>` set in `ui.py`, with clean dividers and headers.
6. **Secrets out of code** — the Telegram checker key and all IDs are
   now env vars. See `.env.example`.

## Render deploy — the Nov 30 error, fixed

Your log said:

```
socket.gaierror: [Errno -5] No address associated with hostname
... asyncpg create_pool ... database.py get_pool
```

That means `DATABASE_URL` pointed at a hostname that does not exist.
In your case it was the placeholder from the `.env` I gave you
(`postgresql://user:password@host:5432/dbname` — hostname literally
`host`), which got pushed to GitHub and Render used it.

Fix in this version:
* `database.py` now validates `DATABASE_URL` before connecting and
  fails fast with a readable message naming the bad hostname,
  instead of a 40-line traceback. It also does a DNS check and
  retries 5 times (Render often starts the web service before
  Postgres is ready).
* `bot.py` now starts the web server FIRST, then connects to the DB,
  so Render sees the port open even while Postgres starts.
* `runtime.txt` pins Python 3.12.7 (Render defaulted to 3.14.10,
  which gave `SyntaxWarning: 'break' in a 'finally' block` from
  aiohttp 3.10.11). `requirements.txt` now uses aiohttp 3.12.15
  and asyncpg 0.32.0.
* `.gitignore` now blocks `.env` — add it, then remove the old
  `.env` from GitHub (`git rm --cached .env` + commit + push).
  If that token/key was real, revoke it in @BotFather and get a new
  checker key — GitHub history keeps the old file even after deletion.
* `render.yaml` added: one-click Blueprint that creates the Postgres
  DB and links `DATABASE_URL` automatically. Use that, or set
  `DATABASE_URL` manually in Render > Environment from
  Render Postgres > Info > **Internal** Database URL
  (looks like `postgresql://user:***@dpg-XXXX-a:5432/dbname`).

Do NOT put the Render Postgres URL in a `.env` file in the repo.
Set it in Render > Environment only.

## Render deploy — second error (Nov 30, 19:26), fixed

```
asyncpg.exceptions.UndefinedColumnError: column "created_at" does not exist
... init_db ... CREATE INDEX idx_activations_created ON activations(created_at)
```

The old bot had already created `activations` on Render Postgres
WITHOUT `created_at`. `CREATE TABLE IF NOT EXISTS` does nothing for
an existing table, so the index creation crashed. Fix: `init_db()`
now runs `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` for every column
the code expects (activations + users + settings), backfills
`created_at` on old rows, and only then creates the indexes.
Verified against a real Postgres with the exact old table shape:
init_db runs twice, old row is backfilled, index exists.

Also: if your Render log still shows Python 3.14.10, set
`PYTHON_VERSION=3.12.7` in Render > Environment (runtime.txt alone
did not switch the existing service) and redeploy.

## Setup

```bash
cp .env.example .env   # fill in BOT_TOKEN, DATABASE_URL, ADMIN_ID
pip install -r requirements.txt
python bot.py
```

Requirements: Python 3.11+, Postgres (`DATABASE_URL`), a Telegram bot
token from @BotFather, a HeroSMS API key per user.

> **Do NOT downgrade aiogram.** `CopyTextButton` (tap-to-copy OTP)
> does not exist in aiogram 3.13 and older — the bot will not start.
> `requirements.txt` pins `aiogram==3.34.0` on purpose.

## HeroSMS webhook — read this

Polling is the main OTP path and works for every user, because each
user uses their *own* HeroSMS API key.

Webhooks are configured **per HeroSMS account** (in the HeroSMS
dashboard → personal info, up to 3 URLs). So a webhook set on the
admin's account will only fire for numbers bought with the admin's
key — not for other users' keys. That is a HeroSMS limitation, not
a bot bug. If you set one, point it at:

```
https://YOUR-DOMAIN/webhook/herosms
```

It must answer in 3 seconds — the bot answers 200 first, then
processes. HeroSMS retries 7 times (20–30s apart) if it gets no 200.
Source IPs (doc): `84.32.223.53`, `185.138.88.87`.
Set `WEBHOOK_IP_CHECK=1` only if your server sees the real client IP
(behind Render's proxy it usually does not — leave it 0).

## Verify before you trust it

```bash
# 1. Country 33 really is Colombia, and operators are real:
#    call getCountries / getOperators in HeroSMS, or check
#    GET /api/v1/activations/offers/sms in the HeroSMS dashboard.
# 2. Buy 1 number with a test key, check the OTP arrives once.
# 3. Try Refresh and Cancel on that number.
# 4. Try a bad prefix number and watch it auto-cancel after ~130s.
```

## Files

| File | What it is |
|---|---|
| `bot.py` | Entry point, polling + webhook server |
| `handlers.py` | All commands, buying, OTP, admin |
| `keyboards.py` | All buttons — animated emoji on every one |
| `ui.py` | Design system: premium emoji, cards, dividers |
| `api_client.py` | HeroSMS client (legacy + v1 offers) |
| `database.py` | Postgres, atomic OTP claim |
| `states.py` | FSM states |
| `requirements.txt` | Pinned versions |
| `.env.example` | All env vars |
| `FIXES.md` | Every bug found + what was changed |

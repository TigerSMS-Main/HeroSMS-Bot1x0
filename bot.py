"""
bot.py — entry point (renamed from bot__2.py).
=============================================
Fixes vs the original:
* Webhook route is POST ONLY at /webhook/herosms (was: GET + POST
  at /webhook — a GET could trigger the handler with no data).
* .env is loaded with python-dotenv for local runs.
* Graceful shutdown: polling stops, the aiohttp site, the bot
  session and the DB pool are all closed.
* ADMIN_ID / OTP_LOG_GROUP_ID come from env (handlers.py reads them),
  not hard-coded here.
"""
import asyncio
import logging
import os

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    # python-dotenv is in requirements.txt; local runs without it
    # still work as long as env vars are set in the shell / Render.
    pass

from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage
from aiohttp import web

import database as db
from handlers import handle_herosms_webhook, router, set_bot_instance

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
)

BOT_TOKEN = os.getenv("BOT_TOKEN")
PORT = int(os.getenv("PORT", "8080"))


async def start_web_server():
    """Healthcheck + HeroSMS webhook server (for Render)."""
    app = web.Application()
    app.router.add_get("/", lambda r: web.Response(text="Bot is running!"))
    # POST only — HeroSMS webhooks are POST JSON. GET returns 405.
    app.router.add_post("/webhook/herosms", handle_herosms_webhook)
    # Back-compat alias (old URL). Keep it POST-only too.
    app.router.add_post("/webhook", handle_herosms_webhook)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logging.info(f"Web server started on port {PORT}")
    return runner


async def main():
    if not BOT_TOKEN:
        raise ValueError("BOT_TOKEN environment variable is not set!")

    bot = Bot(token=BOT_TOKEN)
    set_bot_instance(bot)
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

    # Start the web server FIRST so Render sees the port open even
    # while Postgres is still starting up. The old order did
    # init_db() first, so a DB error meant Render never saw a port
    # and the deploy looked like a web-server failure too.
    runner = await start_web_server()

    try:
        await db.init_db()
    except ValueError as e:
        # database.py now raises a readable message (placeholder host,
        # missing URL, unresolvable hostname). Print it plainly.
        logging.error(f"FATAL: database setup failed: {e}")
        raise
    except Exception as e:
        logging.error(f"FATAL: database setup failed (unexpected): {e}")
        raise

    logging.info("Bot is starting polling...")
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        await dp.start_polling(bot)
    finally:
        await runner.cleanup()
        await bot.session.close()
        await db.close_pool()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logging.info("Bot stopped.")

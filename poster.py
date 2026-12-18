"""AD FASHION posting host (for Koyeb or any second host).

Run:  python poster.py
Needs the environment variables  BOT_TOKEN, POSTER_KEY (a long secret you invent), SITE_URL (your Railway address), PORT (8000).
It never serves customers: Railway sends it the shop data, it does the posting (Facebook, Instagram, Reels, Snapchat
reminder, Best times) and Railway takes back what it posted. The Telegram bot is NOT started here.
"""
import os
import sys

if not os.environ.get("POSTER_KEY", "").strip():
    sys.exit("POSTER_KEY is not set. Set it in the environment variables (a long secret you invent), then start again.")

import bot        # noqa: E402  (importing it sets up the shop code and database; the Telegram bot is not started)
import webshop    # noqa: E402

if __name__ == "__main__":
    bot.init_db()
    webshop.start_autopost(bot.app_flask)
    port = int(os.environ.get("PORT", "8000"))
    bot.app_flask.run(host="0.0.0.0", port=port, use_reloader=False, threaded=True)

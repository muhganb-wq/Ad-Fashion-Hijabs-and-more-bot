"""
AD FASHION SHOP - companion web app (installable PWA).

Runs inside the SAME process / database as the Telegram bot, so catalog, photos,
categories, prices, orders and statuses are identical in both places.
Hooked up from bot.py with:   webshop.register(app_flask, cfg)
"""
import hashlib
import io
import json
import os
import random
import re
import secrets
import sqlite3
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import datetime, timedelta, timezone
from functools import wraps

from flask import (
    Blueprint, abort, current_app, flash, g, has_request_context, redirect, render_template_string,
    request, send_file, session, url_for, Response,
)
from markupsafe import Markup
from werkzeug.security import check_password_hash, generate_password_hash

bp = Blueprint("web", __name__)
CFG = {}
APP_NAME = "AD FASHION SHOP"

DELIVERY = {
    "pickup": "Pickup (Bauchi Central Market)",
    "bauchi": "Delivery within Bauchi",
    "nationwide": "Nationwide delivery",
}
STATUS_LABEL = {
    "PENDING": "Pending", "AWAITING_PAYMENT": "Awaiting payment", "PAID": "Paid",
    "PROCESSING": "Processing", "OUT_FOR_DELIVERY": "Out for delivery",
    "DELIVERY_FAILED": "Delivery failed", "DELIVERED": "Delivered", "CANCELLED": "Cancelled",
}
STEPS = ["AWAITING_PAYMENT", "PAID", "PROCESSING", "OUT_FOR_DELIVERY", "DELIVERED"]
_BASE_FABRICS = [("dk", "Dan Kaduna Fabric"), ("zm", "Zoom Fabric"), ("eg", "Egyptian Fabric")]
FABRICS = list(_BASE_FABRICS)       # the three built-in fabrics + any fabric the admin adds (table custom_fabrics)
# Textiles are sold per yard or per trouser (each with its own price); quantity may be a decimal (2.5 yards).
UNITS = [("yd", "Per yard"), ("tr", "Per trouser")]
UNIT_WORD = {"yd": "yard", "tr": "trouser"}
ALL_PRICE_KEYS = FABRICS + UNITS
FABRIC_NAME = dict(ALL_PRICE_KEYS)
_FAB_STAMP = [0.0]


def refresh_fabrics(force=False):
    """Load the fabrics the admin added. The lists are changed in place so every part of the app sees them."""
    if not force and time.time() - _FAB_STAMP[0] < 3:
        return
    _FAB_STAMP[0] = time.time()
    try:
        c = sqlite3.connect(CFG["DB"])
        rows = c.execute("SELECT key,name,active FROM custom_fabrics ORDER BY position,rowid").fetchall()
        over = dict(c.execute("SELECT key,name FROM fabric_names").fetchall())
        c.close()
    except Exception:
        return
    base = [(k, over.get(k) or n) for k, n in _BASE_FABRICS]       # a renamed built-in fabric: same key, new name, prices untouched
    FABRICS[:] = base + [(k, n) for k, n, a in rows if a]
    ALL_PRICE_KEYS[:] = FABRICS + UNITS
    FABRIC_NAME.clear()
    FABRIC_NAME.update(dict(base + UNITS))
    FABRIC_NAME.update({k: n for k, n, a in rows})            # hidden fabrics keep their name for old orders


def is_unit_key(k):
    return k in UNIT_WORD


def fmt_qty(q):
    try:
        return f"{float(q):g}"
    except (TypeError, ValueError):
        return str(q)


def line_total(price, qty):
    return int(round((price or 0) * qty))


def parse_qty(raw, decimal=False, lo=1, hi=500):
    """Typed quantity -> number or None. Decimals are rounded to the nearest quarter (2.5, 2.25)."""
    t = str(raw if raw is not None else "").strip().replace(",", ".")
    try:
        v = float(t)
    except ValueError:
        return None
    if v != v or v < lo or v > hi:
        return None
    if decimal:
        v = round(v * 4) / 4
        if v < lo:
            return None
        return int(v) if v == int(v) else v
    return int(v)
STATUS_MESSAGES = {
    "PAID": "💳 Payment verified. Your order is confirmed and will be prepared.",
    "PROCESSING": "🛠️ Your order is being prepared.",
    "OUT_FOR_DELIVERY": "🛵 Your order is on the way. Please keep your phone available.",
    "DELIVERY_FAILED": "⚠️ We could not complete the delivery attempt. Our team will contact you.",
    "DELIVERED": "🎉 Your order has been marked as delivered. Thank you for shopping with us!",
    "CANCELLED": "❌ Your order has been cancelled. Contact us if you need help.",
    "AWAITING_PAYMENT": "⏳ Your order is waiting for payment.",
}
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PHONE_EXEMPT = {"web.complete_profile", "web.logout", "web.icon_maskable", "web.push_key", "web.admin_lock_route"}
PUBLIC_ENDPOINTS = {
    "web.home", "web.login", "web.register_page", "web.manifest", "web.service_worker", "web.offline_page", "web.offline_js", "web.poster_ping", "web.poster_sync",
    "web.google_auth", "web.transfer_export", "web.transfer_done", "web.transfer_ping", "web.transfer_receive", "web.pubimg", "web.pubvid", "web.pubpkg", "web.qr_png", "web.qr_card", "web.icon", "web.brand_logo", "web.brand_flyer", "web.health", "web.robots",
}
CSRF_EXEMPT = {"web.poster_ping", "web.poster_sync", "web.transfer_export", "web.transfer_done", "web.transfer_ping", "web.transfer_receive"}      # called by another host with a one-time key, not by a browser session
_login_attempts = {}

ICONS = {
    "home": '<path d="M3 11l9-8 9 8v10a1 1 0 0 1-1 1h-5v-7H9v7H4a1 1 0 0 1-1-1z"/>',
    "shop": '<path d="M6 2L3 6v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2V6l-3-4z"/><path d="M3 6h18"/><path d="M16 10a4 4 0 0 1-8 0"/>',
    "news": '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6M16 13H8M16 17H8M10 9H8"/>',
    "orders": '<path d="M21 16V8a2 2 0 0 0-1-1.7l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.7l7 4a2 2 0 0 0 2 0l7-4a2 2 0 0 0 1-1.7z"/><path d="M3.3 7L12 12l8.7-5M12 22V12"/>',
    "user": '<path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/>',
    "cart": '<circle cx="9" cy="21" r="1"/><circle cx="20" cy="21" r="1"/><path d="M1 1h4l2.7 13.4a2 2 0 0 0 2 1.6h9.7a2 2 0 0 0 2-1.6L23 6H6"/>',
    "heart": '<path d="M20.8 4.6a5.5 5.5 0 0 0-7.8 0L12 5.7l-1-1.1a5.5 5.5 0 0 0-7.8 7.8l1 1.1L12 21.2l7.8-7.7 1-1.1a5.5 5.5 0 0 0 0-7.8z"/>',
    "comment": '<path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/>',
    "share": '<circle cx="18" cy="5" r="3"/><circle cx="6" cy="12" r="3"/><circle cx="18" cy="19" r="3"/><path d="M8.6 13.5l6.8 4M15.4 6.5l-6.8 4"/>',
    "bell": '<path d="M18 8a6 6 0 0 0-12 0c0 7-3 9-3 9h18s-3-2-3-9M13.7 21a2 2 0 0 1-3.4 0"/>',
    "search": '<circle cx="11" cy="11" r="8"/><path d="M21 21l-4.3-4.3"/>',
    "admin": '<path d="M4 21v-7M4 10V3M12 21v-9M12 8V3M20 21v-5M20 12V3M1 14h6M9 8h6M17 16h6"/>',
    "plus": '<path d="M12 5v14M5 12h14"/>',
    "trash": '<path d="M3 6h18M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2m3 0v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6"/>',
    "check": '<path d="M20 6L9 17l-5-5"/>',
    "chat": '<path d="M21 11.5a8.4 8.4 0 0 1-9 8.4 8.5 8.5 0 0 1-3.8-.9L3 21l1.9-5.2A8.4 8.4 0 0 1 12.5 3 8.5 8.5 0 0 1 21 11.5z"/>',
}


def svg_icon(name):
    return Markup('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" '
                  'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + ICONS.get(name, "") + "</svg>")


# ------------------------------------------------------------------ db
_WAL_SET = [False]


def db():
    if "db" not in g:
        g.db = sqlite3.connect(CFG["DB"], timeout=60)             # wait up to a minute instead of failing with "database is locked"
        g.db.row_factory = sqlite3.Row
        try:
            g.db.execute("PRAGMA busy_timeout=60000")
            if not _WAL_SET[0]:                                    # readers and the one writer no longer block each other
                if str(g.db.execute("PRAGMA journal_mode=WAL").fetchone()[0]).lower() == "wal":
                    _WAL_SET[0] = True                             # if the database was busy it simply tries again next time
        except Exception:
            pass
    return g.db


def init_web_db():
    c = sqlite3.connect(CFG["DB"])
    c.executescript("""
        CREATE TABLE IF NOT EXISTS web_users(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL, name TEXT NOT NULL, phone TEXT DEFAULT '',
            password_hash TEXT NOT NULL, score INTEGER DEFAULT 10,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS web_wishlist(
            user_id INTEGER NOT NULL, product_id TEXT NOT NULL, PRIMARY KEY(user_id, product_id));
        CREATE TABLE IF NOT EXISTS news_posts(
            id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, body TEXT NOT NULL,
            kind TEXT DEFAULT 'news', pinned INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS news_likes(
            post_id INTEGER NOT NULL, user_id INTEGER NOT NULL, PRIMARY KEY(post_id, user_id));
        CREATE TABLE IF NOT EXISTS news_comments(
            id INTEGER PRIMARY KEY AUTOINCREMENT, post_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
            parent_id INTEGER, body TEXT NOT NULL, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS product_fabric_prices(
            product_id TEXT NOT NULL, fabric TEXT NOT NULL, price INTEGER NOT NULL, PRIMARY KEY(product_id, fabric));
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS push_subs(
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, endpoint TEXT UNIQUE NOT NULL,
            p256dh TEXT NOT NULL, auth TEXT NOT NULL, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS notifications(
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, title TEXT NOT NULL,
            body TEXT DEFAULT '', url TEXT DEFAULT '/', is_read INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS social_posts(
            id INTEGER PRIMARY KEY AUTOINCREMENT, product_id TEXT, platform TEXT, status TEXT,
            remote_id TEXT DEFAULT '', error TEXT DEFAULT '', created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS share_jobs(
            id INTEGER PRIMARY KEY AUTOINCREMENT, product_id TEXT DEFAULT '', kind TEXT, want TEXT DEFAULT '[]',
            picked TEXT DEFAULT '[]', caps TEXT DEFAULT '{}', take INTEGER DEFAULT 0, status TEXT DEFAULT 'queued',
            result TEXT DEFAULT '[]', created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, finished_at TIMESTAMP);
        CREATE TABLE IF NOT EXISTS wa_sent(user_id INTEGER PRIMARY KEY, sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS fabric_names(key TEXT PRIMARY KEY, name TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS custom_fabrics(key TEXT PRIMARY KEY, name TEXT NOT NULL, active INTEGER DEFAULT 1, position INTEGER DEFAULT 0);
        CREATE INDEX IF NOT EXISTS idx_notif_user ON notifications(user_id, is_read);
    """)

    def addcol(table, col, ddl):
        cols = {r[1] for r in c.execute(f"PRAGMA table_info({table})")}
        if cols and col not in cols:
            c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
    addcol("orders", "web_user_id", "INTEGER")
    addcol("products", "sold_out", "INTEGER DEFAULT 0")
    addcol("product_photos", "sold_out", "INTEGER DEFAULT 0")
    addcol("product_photos", "orig_file_id", "TEXT")
    addcol("products", "restocked_at", "TEXT")
    addcol("orders", "received_confirmed", "INTEGER DEFAULT 0")
    addcol("social_posts", "caption", "TEXT DEFAULT ''")
    addcol("social_posts", "auto", "INTEGER DEFAULT 0")
    addcol("orders", "points_awarded", "INTEGER DEFAULT 0")
    addcol("orders", "pickup_time", "TEXT DEFAULT ''")
    if c.execute("PRAGMA table_info(products)").fetchall() and "added_at" not in {r[1] for r in c.execute("PRAGMA table_info(products)")}:
        c.execute("ALTER TABLE products ADD COLUMN added_at TEXT")
        # first run only: the 8 most recently added products count as new arrivals so the section is not empty
        c.execute("UPDATE products SET added_at=datetime('now') WHERE rowid IN (SELECT rowid FROM products WHERE active=1 ORDER BY rowid DESC LIMIT 8)")
    if c.execute("PRAGMA table_info(products)").fetchall():
        # every product added from now on (Telegram bot or app) is stamped with its upload date
        c.execute("""CREATE TRIGGER IF NOT EXISTS trg_products_added AFTER INSERT ON products
                     BEGIN UPDATE products SET added_at=datetime('now') WHERE rowid=NEW.rowid; END""")
    addcol("order_items", "fabric", "TEXT DEFAULT ''")
    addcol("news_posts", "image_file_id", "TEXT DEFAULT ''")
    for uid, ph in c.execute("SELECT id, phone FROM web_users").fetchall():
        good = norm_phone(ph)
        if good and good != ph:
            c.execute("UPDATE web_users SET phone=? WHERE id=?", (good, uid))
    c.commit()
    c.close()


@bp.teardown_app_request
def close_db(_exc):
    d = g.pop("db", None)
    if d is not None:
        d.close()


def setting(key, default=""):
    r = db().execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return r["value"] if r and r["value"] is not None else default


def set_setting(key, value):
    db().execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, str(value)))
    db().commit()


# ------------------------------------------------------------------ small helpers
def money(v):
    return "Price on request" if v is None else f"₦{v:,.0f}"


def slugify(text, existing=()):
    base = re.sub(r"[^a-z0-9]+", "_", (text or "").lower()).strip("_")[:24] or "item"
    key, n = base, 2
    while key in existing:
        key = f"{base[:20]}_{n}"; n += 1
    return key


def norm_phone(raw):
    """One canonical form (+234...) so the same number is never saved twice. '' = not a valid number."""
    d = re.sub(r"\D", "", raw or "")
    if d.startswith("00"):
        d = d[2:]
    if d.startswith("0") and len(d) == 11:
        d = "234" + d[1:]
    elif len(d) == 10 and d[0] in "789":
        d = "234" + d
    return "+" + d if 8 <= len(d) <= 15 else ""


def points_for(total):
    """Style points earned by an order: 1 point per N1,000 spent (at least 1)."""
    try:
        return max(1, int(total) // 1000)
    except (TypeError, ValueError):
        return 1


def to_int(v, default=None, lo=None, hi=None):
    try:
        n = int(str(v).replace(",", "").replace("₦", "").strip())
    except (TypeError, ValueError):
        return default
    if lo is not None:
        n = max(lo, n)
    if hi is not None:
        n = min(hi, n)
    return n


def cats():
    """Live category labels from the bot (emoji stripped for the web)."""
    out = {}
    for k, v in (CFG.get("CATEGORY_LABELS") or {}).items():
        out[k] = re.sub(r"^[^\w]+", "", v).strip() or k
    return out


def clean_label(v):
    return re.sub(r"^[^\w]+", "", v or "").strip() or (v or "")


def color_categories():
    return CFG.get("COLOR_CATEGORIES", ())


# ------------------------------------------------------------------ users
def admin_emails():
    raw = (os.environ.get("ADMIN_EMAIL") or "").strip().strip("\"'")
    return {e.strip().strip("\"'").lower() for e in re.split(r"[,\s;]+", raw) if e.strip()}


def current_user():
    uid = session.get("uid")
    if not uid:
        return None
    if "user" not in g:
        g.user = db().execute("SELECT * FROM web_users WHERE id=?", (uid,)).fetchone()
        if g.user is None:
            session.clear()
    return g.user


def is_admin_user():
    u = current_user()
    return bool(u and u["email"].strip().lower() in admin_emails())


def login_required(f):
    @wraps(f)
    def w(*a, **k):
        if not current_user():
            return redirect(url_for("web.home"))
        return f(*a, **k)
    return w


ADMIN_IDLE = 600          # seconds of silence after which the admin PIN is asked again


def _admin_email():
    u = current_user()
    return u["email"].strip().lower() if u else ""


def admin_pin_set():
    return bool(setting("admin_pin:" + _admin_email()))


def admin_unlocked():
    """True only while this session has entered the 6-digit PIN recently (and the app has not been reopened)."""
    if not session.get("admin_ok") or session.get("admin_for") != _admin_email():
        return False
    return time.time() - session.get("admin_seen", 0) < ADMIN_IDLE


def admin_lock():
    for k in ("admin_ok", "admin_for", "admin_seen"):
        session.pop(k, None)


def admin_required(f):
    @wraps(f)
    def w(*a, **k):
        if not current_user():
            return redirect(url_for("web.login", next=request.path))
        if not is_admin_user():
            abort(403)
        if not admin_unlocked():
            admin_lock()
            if request.method != "GET":
                abort(403)
            return redirect(url_for("web.admin_pin", next=request.full_path.rstrip("?")))
        session["admin_seen"] = time.time()
        return f(*a, **k)
    return w


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_hex(16)
    return session["csrf"]


@bp.before_request
def guard():
    # CSRF for every POST
    if request.method == "POST" and request.endpoint not in CSRF_EXEMPT:
        if not secrets.compare_digest(request.form.get("csrf", "") or request.headers.get("X-CSRF", ""), session.get("csrf", "x")):
            abort(400, "Session expired. Go back and try again.")
    # Login wall: everything except the welcome/login/register pages and app assets
    if request.endpoint not in PUBLIC_ENDPOINTS and not current_user():
        if request.method == "GET":
            return redirect(url_for("web.home"))
        abort(403)
    # Every customer must have a phone number on file (older accounts and Google sign-ins are asked once)
    u = current_user()
    if u and not norm_phone(u["phone"]) and request.endpoint not in PHONE_EXEMPT and request.endpoint not in PUBLIC_ENDPOINTS:
        if request.method == "GET":
            return redirect(url_for("web.complete_profile", next=request.path))
        abort(403)


def start_session(user_id, keep=None):
    session.clear()
    session.permanent = True        # stays signed in until the user signs out
    session["uid"] = user_id
    session["csrf"] = secrets.token_hex(16)
    if keep:
        session["cart"] = keep


# ------------------------------------------------------------------ catalog helpers
NEW_DAYS = 30


def new_arrivals(limit=None):
    """Products uploaded in the last 30 days, plus products put back in stock in the last 7 days
    (those show the BACK IN STOCK tag instead of NEW). Newest activity first."""
    sql = ("SELECT *, 1 AS is_new FROM products WHERE active=1 AND ("
           f"(added_at IS NOT NULL AND added_at >= datetime('now','-{NEW_DAYS} days')) "
           "OR (COALESCE(sold_out,0)=0 AND restocked_at IS NOT NULL AND restocked_at >= datetime('now','-7 days'))) "
           "ORDER BY MAX(COALESCE(added_at,''), COALESCE(restocked_at,'')) DESC, rowid DESC")
    return db().execute(sql + (f" LIMIT {int(limit)}" if limit else "")).fetchall()


def products(category=None, q=None, sub=None):
    sql, args = ("SELECT *, (added_at IS NOT NULL AND added_at >= datetime('now','-%d days')) AS is_new "
                 "FROM products WHERE active=1" % NEW_DAYS), []
    if category:
        sql += " AND category=?"; args.append(category)
    if sub:
        sql += " AND subcategory=?"; args.append(sub)
    if q:
        sql += " AND (name LIKE ? OR description LIKE ?)"; args += [f"%{q}%", f"%{q}%"]
    return db().execute(sql + " ORDER BY name", args).fetchall()


def product_photos(pid):
    rows = db().execute(
        "SELECT id,file_id,label,COALESCE(sold_out,0) AS so,COALESCE(orig_file_id,'') AS orig FROM product_photos WHERE product_id=? ORDER BY position,id", (pid,)).fetchall()
    out = [{"id": r["id"], "file_id": r["file_id"], "label": r["label"] or "", "sold_out": r["so"], "orig": r["orig"]} for r in rows]
    if not out:
        r = db().execute("SELECT photo_file_id FROM products WHERE id=?", (pid,)).fetchone()
        if r and r["photo_file_id"]:
            out = [{"id": 0, "file_id": r["photo_file_id"], "label": "", "sold_out": 0, "orig": ""}]
    return out


def fabric_prices(pid):
    refresh_fabrics()
    rows = db().execute("SELECT fabric,price FROM product_fabric_prices WHERE product_id=? AND price>0", (pid,)).fetchall()
    have = {r["fabric"]: r["price"] for r in rows}
    return {k: have[k] for k, _ in ALL_PRICE_KEYS if k in have}


def unit_price(p, fab=None):
    fp = fabric_prices(p["id"])
    return fp[fab] if fab and fab in fp else p["price"]


def display_price(p):
    fp = fabric_prices(p["id"])
    units = {k: v for k, v in fp.items() if is_unit_key(k)}
    if units:
        return " · ".join(f"{money(v)}/{UNIT_WORD[k]}" for k, v in units.items())
    return f"from {money(min(fp.values()))}" if fp else money(p["price"])


def discount_pct():
    return max(0, min(90, to_int(setting("discount_percent", "0"), 0)))


def delivery_fee(method):
    return max(0, to_int(setting(f"delivery_fee_{method}", "0"), 0))


def pricing(items_total, method="pickup"):
    off = int(items_total * discount_pct() / 100) if items_total else 0
    fee = delivery_fee(method)
    return off, fee, items_total - off + fee


# cart keys look like "pid|colorid|fabric" (colorid / fabric may be empty)
def make_key(pid, cid=None, fab=None):
    k = pid
    if cid or fab:
        k += f"|{cid or ''}"
    if fab:
        k += f"|{fab}"
    return k


def parse_key(key):
    parts = str(key).split("|")
    cid = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
    fab = parts[2] if len(parts) > 2 and parts[2] else None
    return parts[0], cid, fab


def cart():
    return session.setdefault("cart", {})


def cart_detail():
    items, total = [], 0
    for key, qty in list(cart().items()):
        if str(key).startswith("pk|"):                     # a package: one cart line made of several products
            line = pkg_cart_line(key, qty)
            if not line:
                cart().pop(key, None); continue
            total += line["line"]
            items.append(line)
            continue
        pid, cid, fab = parse_key(key)
        p = db().execute("SELECT * FROM products WHERE id=? AND active=1", (pid,)).fetchone()
        if not p:
            cart().pop(key, None); continue
        color = db().execute("SELECT * FROM color_options WHERE id=?", (cid,)).fetchone() if cid else None
        price = unit_price(p, fab) or 0
        line = line_total(price, qty)
        total += line
        items.append({"key": key, "p": p, "qty": qty, "line": line, "color": color,
                      "fab": fab, "fab_name": FABRIC_NAME.get(fab, ""), "price": price,
                      "unit": UNIT_WORD.get(fab, ""), "step": 0.5 if is_unit_key(fab) else 1})
    return items, total


# ------------------------------------------------------------------ QR code (pure Python, no extra package)
_QR_EC = {
    "M": {1: (10, [(1, 16)]), 2: (16, [(1, 28)]), 3: (26, [(1, 44)]), 4: (18, [(2, 32)]), 5: (24, [(2, 43)]),
          6: (16, [(4, 27)]), 7: (18, [(4, 31)]), 8: (22, [(2, 38), (2, 39)]), 9: (22, [(3, 36), (2, 37)]),
          10: (26, [(4, 43), (1, 44)])},
    "H": {1: (17, [(1, 9)]), 2: (28, [(1, 16)]), 3: (22, [(2, 13)]), 4: (16, [(4, 9)]), 5: (22, [(2, 11), (2, 12)]),
          6: (28, [(4, 15)]), 7: (26, [(4, 13), (1, 14)]), 8: (26, [(4, 14), (2, 15)]), 9: (24, [(4, 12), (4, 13)]),
          10: (28, [(6, 15), (2, 16)])},
}
_QR_FMT = {"M": 0, "H": 2}
_QR_ALIGN = {1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30], 6: [6, 34], 7: [6, 22, 38], 8: [6, 24, 42],
             9: [6, 26, 46], 10: [6, 28, 50]}


def _gf_mul(x, y):
    z = 0
    for i in range(7, -1, -1):
        z = (z << 1) ^ ((z >> 7) * 0x11D)
        z ^= ((y >> i) & 1) * x
    return z


def _rs_gen(deg):
    res = [0] * (deg - 1) + [1]
    root = 1
    for _ in range(deg):
        for j in range(deg):
            res[j] = _gf_mul(res[j], root)
            if j + 1 < deg:
                res[j] ^= res[j + 1]
        root = _gf_mul(root, 2)
    return res


def _rs_rem(data, gen):
    res = [0] * len(gen)
    for b in data:
        f = b ^ res.pop(0)
        res.append(0)
        for i, c in enumerate(gen):
            res[i] ^= _gf_mul(c, f)
    return res


def qr_matrix(text, level="H"):
    """Returns the QR code as a list of rows of booleans (True = dark). Byte mode, versions 1-10."""
    raw = text.encode("utf-8")
    table = _QR_EC[level]
    ver = None
    for v in range(1, 11):
        ec, groups = table[v]
        cap = sum(c * d for c, d in groups) * 8
        if cap >= 4 + (8 if v < 10 else 16) + 8 * len(raw):
            ver = v
            break
    if ver is None:
        raise ValueError("Text too long for the QR code")
    ecn, groups = table[ver]
    total_data = sum(c * d for c, d in groups)
    bits = [0, 1, 0, 0]
    cc = 8 if ver < 10 else 16
    bits += [(len(raw) >> i) & 1 for i in range(cc - 1, -1, -1)]
    for b in raw:
        bits += [(b >> i) & 1 for i in range(7, -1, -1)]
    bits += [0] * min(4, total_data * 8 - len(bits))
    bits += [0] * (-len(bits) % 8)
    data = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]
    pad = 0xEC
    while len(data) < total_data:
        data.append(pad)
        pad ^= 0xEC ^ 0x11
    blocks, k = [], 0
    for cnt, dl in groups:
        for _ in range(cnt):
            blocks.append(data[k:k + dl])
            k += dl
    gen = _rs_gen(ecn)
    eccs = [_rs_rem(b, gen) for b in blocks]
    out = []
    for i in range(max(len(b) for b in blocks)):
        for b in blocks:
            if i < len(b):
                out.append(b[i])
    for i in range(ecn):
        for e in eccs:
            out.append(e[i])
    size = ver * 4 + 17
    mod = [[False] * size for _ in range(size)]
    fn = [[False] * size for _ in range(size)]

    def setf(x, y, dark):
        mod[y][x] = bool(dark)
        fn[y][x] = True

    for i in range(size):
        setf(6, i, i % 2 == 0)
        setf(i, 6, i % 2 == 0)

    def finder(cx, cy):
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                xx, yy = cx + dx, cy + dy
                if 0 <= xx < size and 0 <= yy < size:
                    setf(xx, yy, max(abs(dx), abs(dy)) not in (2, 4))
    finder(3, 3); finder(size - 4, 3); finder(3, size - 4)
    pos = _QR_ALIGN[ver]
    n = len(pos)
    for i in range(n):
        for j in range(n):
            if (i == 0 and j == 0) or (i == 0 and j == n - 1) or (i == n - 1 and j == 0):
                continue
            for dy in range(-2, 3):
                for dx in range(-2, 3):
                    setf(pos[i] + dx, pos[j] + dy, max(abs(dx), abs(dy)) != 1)

    def fmt_bits(mask):
        d = (_QR_FMT[level] << 3) | mask
        r = d
        for _ in range(10):
            r = (r << 1) ^ ((r >> 9) * 0x537)
        b = ((d << 10) | r) ^ 0x5412
        bit = lambda i: (b >> i) & 1
        for i in range(0, 6):
            setf(8, i, bit(i))
        setf(8, 7, bit(6)); setf(8, 8, bit(7)); setf(7, 8, bit(8))
        for i in range(9, 15):
            setf(14 - i, 8, bit(i))
        for i in range(0, 8):
            setf(size - 1 - i, 8, bit(i))
        for i in range(8, 15):
            setf(8, size - 15 + i, bit(i))
        setf(8, size - 8, True)
    fmt_bits(0)
    if ver >= 7:
        r = ver
        for _ in range(12):
            r = (r << 1) ^ ((r >> 11) * 0x1F25)
        b = (ver << 12) | r
        for i in range(18):
            a, c = size - 11 + i % 3, i // 3
            setf(a, c, (b >> i) & 1)
            setf(c, a, (b >> i) & 1)
    # place codewords (zig-zag)
    i = 0
    for right in range(size - 1, 0, -2):
        if right == 6:
            right = 5
        for vert in range(size):
            for j in range(2):
                x = right - j
                y = (size - 1 - vert) if ((right + 1) & 2) == 0 else vert
                if not fn[y][x] and i < len(out) * 8:
                    mod[y][x] = bool((out[i >> 3] >> (7 - (i & 7))) & 1)
                    i += 1
    conds = [lambda x, y: (x + y) % 2 == 0, lambda x, y: y % 2 == 0, lambda x, y: x % 3 == 0,
             lambda x, y: (x + y) % 3 == 0, lambda x, y: (x // 3 + y // 2) % 2 == 0,
             lambda x, y: x * y % 2 + x * y % 3 == 0, lambda x, y: (x * y % 2 + x * y % 3) % 2 == 0,
             lambda x, y: ((x + y) % 2 + x * y % 3) % 2 == 0]

    def penalty(m):
        p = 0
        for grid in (m, [list(r) for r in zip(*m)]):
            for row in grid:
                run = 1
                for k in range(1, size):
                    if row[k] == row[k - 1]:
                        run += 1
                    else:
                        if run >= 5:
                            p += run - 2
                        run = 1
                if run >= 5:
                    p += run - 2
                s = "".join("1" if v else "0" for v in row)
                p += 40 * (s.count("10111010000") + s.count("00001011101"))
        for y in range(size - 1):
            for x in range(size - 1):
                if m[y][x] == m[y][x + 1] == m[y + 1][x] == m[y + 1][x + 1]:
                    p += 3
        dark = sum(v for r in m for v in r)
        p += 10 * (abs(dark * 20 - size * size * 10) // (size * size))
        return p
    best, best_p = None, None
    for mask in range(8):
        m = [[mod[y][x] ^ (conds[mask](x, y) and not fn[y][x]) for x in range(size)] for y in range(size)]
        pp = penalty(m)
        if best is None or pp < best_p:
            best, best_p, best_mask = m, pp, mask
    mod = best
    fmt_bits(best_mask)          # writes format modules into `mod`
    return mod


def qr_image(text, logo=None, scale=12, border=4):
    """QR code as a Pillow image. Error correction level H, so a logo can cover the middle without breaking scans."""
    from PIL import Image, ImageDraw
    m = qr_matrix(text, "H")
    n = len(m)
    px = (n + 2 * border) * scale
    im = Image.new("RGB", (px, px), "white")
    d = ImageDraw.Draw(im)
    for y in range(n):
        for x in range(n):
            if m[y][x]:
                X, Y = (x + border) * scale, (y + border) * scale
                d.rectangle([X, Y, X + scale - 1, Y + scale - 1], fill="black")
    if logo is not None:
        qr_px = n * scale
        dia = int(qr_px * 0.22)                      # logo covers about 4% of the code: safe with level H
        pad = max(4, dia // 9)
        w, h = logo.size
        side = min(w, h)
        sq = logo.convert("RGB").crop(((w - side) // 2, (h - side) // 2, (w + side) // 2, (h + side) // 2)).resize((dia, dia))
        mask = Image.new("L", (dia * 4, dia * 4), 0)
        ImageDraw.Draw(mask).ellipse([0, 0, dia * 4 - 1, dia * 4 - 1], fill=255)
        mask = mask.resize((dia, dia), Image.LANCZOS)
        back = dia + 2 * pad
        cx = px // 2
        ring = Image.new("L", (back * 4, back * 4), 0)
        ImageDraw.Draw(ring).ellipse([0, 0, back * 4 - 1, back * 4 - 1], fill=255)
        ring = ring.resize((back, back), Image.LANCZOS)
        im.paste(Image.new("RGB", (back, back), "white"), (cx - back // 2, cx - back // 2), ring)
        im.paste(sq, (cx - dia // 2, cx - dia // 2), mask)
    return im


# ------------------------------------------------------------------ Telegram helpers
def _api(method, data=None, files=None, timeout=15):
    url = f"https://api.telegram.org/bot{CFG['BOT_TOKEN']}/{method}"
    if files:
        boundary = secrets.token_hex(12)
        body = []
        for k, v in (data or {}).items():
            body.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
        for k, (fname, blob) in files.items():
            body.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; filename="{fname}"\r\n'
                        f'Content-Type: application/octet-stream\r\n\r\n'.encode())
            body.append(blob); body.append(b"\r\n")
        body.append(f"--{boundary}--\r\n".encode())
        req = urllib.request.Request(url, data=b"".join(body),
                                     headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    else:
        req = urllib.request.Request(url, data=urllib.parse.urlencode(data or {}).encode())
    return json.load(urllib.request.urlopen(req, timeout=timeout))


def tg_send(chat_id, text, buttons=None):
    """Best-effort Telegram message in the background (never slows or breaks a web request)."""
    def run():
        try:
            data = {"chat_id": chat_id, "text": text}
            if buttons:
                data["reply_markup"] = json.dumps({"inline_keyboard": buttons})
            _api("sendMessage", data, timeout=10)
        except Exception:
            pass
    threading.Thread(target=run, daemon=True).start()


def tg_notify(text):
    tg_send(CFG["ADMIN_ID"], text)


# ------------------------------------------------------------------ web push (phone notifications from the app itself)
import base64


def _b64u(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _b64d(t):
    return base64.urlsafe_b64decode(t + "=" * (-len(t) % 4))


def _raw_setting(c, key):
    r = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return r[0] if r else None


def vapid_keys(c):
    """(private_raw_b64u, public_b64u). Created once and kept in the database so subscriptions never break."""
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives import serialization
    priv = _raw_setting(c, "vapid_private")
    pub = _raw_setting(c, "vapid_public")
    if not priv or not pub:
        k = ec.generate_private_key(ec.SECP256R1())
        priv = _b64u(k.private_numbers().private_value.to_bytes(32, "big"))
        pub = _b64u(k.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint))
        for key, val in (("vapid_private", priv), ("vapid_public", pub)):
            c.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, val))
        c.commit()
    return priv, pub


def _encrypt_payload(payload, p256dh, auth):
    """RFC 8291 / 8188 aes128gcm encryption (used when the pywebpush library is not installed)."""
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    ua_pub_b = _b64d(p256dh)
    ua_pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_pub_b)
    as_priv = ec.generate_private_key(ec.SECP256R1())
    as_pub_b = as_priv.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    secret = as_priv.exchange(ec.ECDH(), ua_pub)
    salt = os.urandom(16)
    ikm = HKDF(hashes.SHA256(), 32, _b64d(auth), b"WebPush: info\0" + ua_pub_b + as_pub_b).derive(secret)
    cek = HKDF(hashes.SHA256(), 16, salt, b"Content-Encoding: aes128gcm\0").derive(ikm)
    nonce = HKDF(hashes.SHA256(), 12, salt, b"Content-Encoding: nonce\0").derive(ikm)
    ct = AESGCM(cek).encrypt(nonce, payload + b"\x02", None)
    return salt + struct.pack(">I", 4096) + bytes([len(as_pub_b)]) + as_pub_b + ct


def _vapid_auth(endpoint, priv_b64u, pub_b64u, subject):
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    u = urllib.parse.urlparse(endpoint)
    head = _b64u(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
    claims = _b64u(json.dumps({"aud": f"{u.scheme}://{u.netloc}", "exp": int(time.time()) + 12 * 3600, "sub": subject},
                              separators=(",", ":")).encode())
    key = ec.derive_private_key(int.from_bytes(_b64d(priv_b64u), "big"), ec.SECP256R1())
    r, sg = decode_dss_signature(key.sign(f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256())))
    jwt = f"{head}.{claims}.{_b64u(r.to_bytes(32, 'big') + sg.to_bytes(32, 'big'))}"
    return f"vapid t={jwt}, k={pub_b64u}"


def _send_one(sub, payload, priv, pub, subject):
    """Returns 'ok', 'gone' (subscription dead, delete it) or 'err'."""
    endpoint, p256dh, auth = sub
    try:
        try:
            from pywebpush import webpush, WebPushException
            try:
                webpush({"endpoint": endpoint, "keys": {"p256dh": p256dh, "auth": auth}}, data=payload,
                        vapid_private_key=priv, vapid_claims={"sub": subject}, ttl=86400, timeout=15)
                return "ok"
            except WebPushException as e:
                code = getattr(getattr(e, "response", None), "status_code", 0)
                return "gone" if code in (404, 410) else "err"
        except ImportError:
            body = _encrypt_payload(payload.encode(), p256dh, auth)
            req = urllib.request.Request(endpoint, data=body, method="POST", headers={
                "Content-Encoding": "aes128gcm", "Content-Type": "application/octet-stream", "TTL": "86400",
                "Urgency": "high", "Authorization": _vapid_auth(endpoint, priv, pub, subject)})
            urllib.request.urlopen(req, timeout=15).read()
            return "ok"
    except urllib.error.HTTPError as e:
        return "gone" if e.code in (404, 410) else "err"
    except Exception:
        return "err"


def _push_to(user_ids=None, admins=False, title="", body="", url="/", tag=""):
    """Save the message in each person's in-app inbox (bell icon) and send a phone notification.
    Runs in the background so it never slows or breaks a request."""
    def run():
        try:
            c = sqlite3.connect(CFG["DB"])
            ids = set(user_ids or [])
            if admins:
                mails = admin_emails()
                for r in c.execute("SELECT id,email FROM web_users"):
                    if r[1].strip().lower() in mails:
                        ids.add(r[0])
            if not ids:
                c.close()
                return
            c.executemany("INSERT INTO notifications(user_id,title,body,url) VALUES(?,?,?,?)",
                          [(i, title, body, url) for i in ids])
            c.commit()
            priv, pub = vapid_keys(c)
            q = ",".join("?" * len(ids))
            subs = c.execute(f"SELECT endpoint,p256dh,auth FROM push_subs WHERE user_id IN ({q})", list(ids)).fetchall()
            payload = json.dumps({"title": title, "body": body, "url": url, "tag": tag})
            subject = "mailto:" + (next(iter(admin_emails()), "") or "admin@example.com")
            for sub in subs:
                if _send_one(tuple(sub), payload, priv, pub, subject) == "gone":
                    c.execute("DELETE FROM push_subs WHERE endpoint=?", (sub[0],))
                    c.commit()
            c.close()
        except Exception:
            pass
    threading.Thread(target=run, daemon=True).start()


def push_admins(title, body, url="/admin", tag=""):
    _push_to(admins=True, title=title, body=body, url=url, tag=tag)


def push_users(user_ids, title, body, url="/", tag=""):
    if user_ids:
        _push_to(user_ids=list(user_ids), title=title, body=body, url=url, tag=tag)


def is_back(p, days=7):
    """True when the product was put back in stock in the last few days (shows a BACK IN STOCK tag)."""
    try:
        if p["sold_out"] or not p["restocked_at"]:
            return False
        return datetime.strptime(str(p["restocked_at"])[:19], "%Y-%m-%d %H:%M:%S") >= datetime.utcnow() - timedelta(days=days)
    except Exception:
        return False


def push_all_customers(title, body, url="/news"):
    try:
        c = sqlite3.connect(CFG["DB"])
        ids = [r[0] for r in c.execute("SELECT id FROM web_users")]
        c.close()
    except Exception:
        ids = []
    push_users(ids, title, body, url, tag="news")


def _award_points(oid):
    """Give the customer style points for a delivered order, once. Returns the points (0 if none/already given)."""
    c = sqlite3.connect(CFG["DB"])
    try:
        r = c.execute("SELECT web_user_id,total,points_awarded FROM orders WHERE id=?", (oid,)).fetchone()
        if not r or not r[0] or r[2]:
            return 0
        pts = points_for(r[1])
        c.execute("UPDATE web_users SET score=score+? WHERE id=?", (pts, r[0]))
        c.execute("UPDATE orders SET points_awarded=? WHERE id=?", (pts, oid))
        c.commit()
        return pts
    finally:
        c.close()


def push_order_status(oid, status):
    """Called by both the web admin and the Telegram bot whenever an order status changes:
    awards style points on delivery and tells the app customer."""
    pts = 0
    try:
        if status == "DELIVERED":
            pts = _award_points(oid)
        c = sqlite3.connect(CFG["DB"])
        r = c.execute("SELECT web_user_id FROM orders WHERE id=?", (oid,)).fetchone()
        c.close()
    except Exception:
        return
    if not r or not r[0]:
        return
    msg = STATUS_MESSAGES.get(status, STATUS_LABEL.get(status, status))
    if status == "DELIVERED":
        msg += " Tap here and press RECEIVED AND THANK YOU."
        if pts:
            msg += f" You earned {pts} style points!"
    push_users([r[0]], f"Order #AD-{oid:05d}: {STATUS_LABEL.get(status, status)}", msg, f"/order/{oid}", tag=f"order{oid}")


def tg_upload_photo(blob, caption=""):
    """Upload an image through the bot so it gets a Telegram file_id (same storage as the bot).
    Returns the file_id or None."""
    try:
        res = _api("sendPhoto", {"chat_id": CFG["ADMIN_ID"], "caption": caption, "disable_notification": "true"},
                   files={"photo": ("upload.jpg", blob)}, timeout=30)
        return res["result"]["photo"][-1]["file_id"]
    except Exception:
        return None


def read_image_upload(field):
    """Return bytes of an uploaded image or None (validates the file type and size)."""
    f = request.files.get(field)
    if not f or not f.filename:
        return None
    blob = f.read(9_000_000)
    ok = blob[:3] == b"\xff\xd8\xff" or blob[:4] == b"\x89PNG" or (blob[:4] == b"RIFF" and blob[8:12] == b"WEBP")
    return blob if ok else None


# ------------------------------------------------------------------ images, brand, icons
def _cache_dir():
    d = os.path.join(os.path.dirname(os.path.abspath(CFG["DB"])), "web_cache")
    os.makedirs(d, exist_ok=True)
    return d


_SHARE_TMP = threading.local()


class _share_tmp:
    """While active, any picture downloaded for the first time is marked as 'made for sharing' and removed after 15 minutes
    (unless a customer or you view it in the app meanwhile, which makes it a normal cached picture)."""
    def __enter__(self):
        _SHARE_TMP.on = True

    def __exit__(self, *a):
        _SHARE_TMP.on = False


def sweep_share_files(minutes=15):
    """Delete pictures that were downloaded only for sharing and are older than 15 minutes."""
    try:
        d, cut = _cache_dir(), time.time() - minutes * 60
        for x in os.listdir(d):
            if x.endswith(".share"):
                m = os.path.join(d, x)
                if os.path.getmtime(m) < cut:
                    for pth in (m, m[:-6]):
                        try:
                            os.remove(pth)
                        except OSError:
                            pass
    except OSError:
        pass


def fetch_file(fid):
    """Download a Telegram file by file_id (cached on disk). Returns a path or None."""
    path = os.path.join(_cache_dir(), hashlib.sha256(fid.encode()).hexdigest() + ".img")
    if not os.path.exists(path):
        try:
            base = f"https://api.telegram.org/bot{CFG['BOT_TOKEN']}"
            info = json.load(urllib.request.urlopen(f"{base}/getFile?file_id={urllib.parse.quote(fid)}", timeout=10))
            blob = urllib.request.urlopen(
                f"https://api.telegram.org/file/bot{CFG['BOT_TOKEN']}/{info['result']['file_path']}", timeout=25).read()
            with open(path, "wb") as f:
                f.write(blob)
            if getattr(_SHARE_TMP, "on", False):
                open(path + ".share", "w").close()
        except Exception:
            return None
    return path


def _known_file_id(fid):
    d = db()
    for sql in ("SELECT 1 FROM products WHERE photo_file_id=?", "SELECT 1 FROM product_photos WHERE file_id=?",
                "SELECT 1 FROM color_options WHERE photo_file_id=?", "SELECT 1 FROM news_posts WHERE image_file_id=?",
                "SELECT 1 FROM orders WHERE receipt_file_id=?",
                "SELECT 1 FROM settings WHERE value=? AND key IN ('web_logo','web_flyer','welcome_photo')"):
        if d.execute(sql, (fid,)).fetchone():
            return True
    return False


@bp.get("/img/<path:fid>")
def img(fid):
    if not _known_file_id(fid):
        abort(404)
    path = fetch_file(fid)
    if not path:
        abort(404)
    try:                                   # the app itself is using this picture: it is no longer a sharing-only file
        os.remove(path + ".share")
    except OSError:
        pass
    return send_file(path, mimetype="image/jpeg", max_age=86400 * 30)


def _default_logo_png(size):
    """Pure-python fallback logo (black with a gold ring) used until the real logo is uploaded."""
    rows = []
    c = size / 2
    for y in range(size):
        row = bytearray([0])
        for x in range(size):
            dist = ((x - c) ** 2 + (y - c) ** 2) ** 0.5
            gold = c * 0.62 < dist < c * 0.72
            row += bytes((201, 162, 75) if gold else (17, 17, 17))
        rows.append(bytes(row))

    def chunk(t, b):
        return struct.pack(">I", len(b)) + t + b + struct.pack(">I", zlib.crc32(t + b) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(rows))) + chunk(b"IEND", b""))


@bp.get("/brand/logo")
def brand_logo():
    fid = setting("web_logo")
    path = fetch_file(fid) if fid else None
    if path:
        return send_file(path, mimetype="image/jpeg", max_age=3600)
    return Response(_default_logo_png(256), mimetype="image/png")


@bp.get("/brand/flyer")
def brand_flyer():
    fid = setting("web_flyer")
    path = fetch_file(fid) if fid else None
    if not path:
        abort(404)
    return send_file(path, mimetype="image/jpeg", max_age=3600)


def _make_icon(src, size, scale):
    """Whole logo, never cropped, centred on a square canvas matching its edge colour."""
    from PIL import Image
    im = Image.open(src).convert("RGBA")
    flat = Image.new("RGBA", im.size, (17, 17, 17, 255))
    flat.alpha_composite(im)
    im = flat.convert("RGB")
    w, h = im.size
    px = im.load()
    corners = [px[0, 0], px[w - 1, 0], px[0, h - 1], px[w - 1, h - 1]]
    bg = tuple(sorted(c[i] for c in corners)[1] for i in range(3))
    inner = max(1, int(size * scale))
    ratio = min(inner / w, inner / h)
    im = im.resize((max(1, int(w * ratio)), max(1, int(h * ratio))))
    canvas = Image.new("RGB", (size, size), bg)
    canvas.paste(im, ((size - im.size[0]) // 2, (size - im.size[1]) // 2))
    buf = io.BytesIO(); canvas.save(buf, "PNG")
    return buf.getvalue()


def _icon_response(size, scale, tag):
    fid = setting("web_logo")
    src = fetch_file(fid) if fid else None
    out = os.path.join(_cache_dir(), f"icon{tag}_{hashlib.sha256((fid or 'default').encode()).hexdigest()[:12]}_{size}.png")
    if not os.path.exists(out):
        data = None
        if src:
            try:
                data = _make_icon(src, size, scale)
            except Exception:
                data = None
        if data is None and src:
            with open(src, "rb") as f:      # no Pillow available: use the logo as it is
                data = f.read()
        if data is None:
            data = _default_logo_png(size)
        with open(out, "wb") as f:
            f.write(data)
    return send_file(out, mimetype="image/png", max_age=3600)


@bp.get("/icon-<int:size>.png")
def icon(size):
    if size not in (192, 512):
        abort(404)
    return _icon_response(size, 1.0, "")


@bp.get("/icon-maskable-<int:size>.png")
def icon_maskable(size):
    if size not in (192, 512):
        abort(404)
    return _icon_response(size, 0.68, "m")


# ---- Embedded font (DejaVu Sans subset, free licence). Guarantees the naira sign and dots show on any server.
_FONT_DATA = {
    "B": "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",
    "R": "eNqVfAdAVMfW8Mwtu6CIwFLEBrgCllhXREWKiRo0FqIGERXpYAGUtSEaVFTkEUUFGyIiKiGE8BR9BpFolBhUrEFiCBILsSQxShJjFPYO/5m5y7qo7/u+n3X23nvulHPOnDlzyqwII4Q6otWIRwvfHz1mLP6ci0bIexhAe7zvN3nq6KUTlsDzLHh2fH/qR++6HvSugOeV8Lxj4qhpvhszbixGyMcaIa5k8tQBg+eSjkcQGgkw5B8WE7IwIizMCZ4vwfOCqBDtQqSED/J+B57NohYkRN4blvED3OsQctsRHRES7jpjwmSEhq0D2NBoAHTYZ+IH7aGgntExi5e7j1z5DbwvR4jPXBAXFnJs3tl9UPUYQvhaTMjyhdiVPwPPmRTf2JCYCNffPU8h5An04BsL47SLW+pQIIxvRt8jDrsB3kisAepNEXLW2KgtNZa8msduVVVV1nk2hIg10iKyB0dAtXN8IfcLqwsUYEu1pRMUHFfI9SyEWjVcX1qgXg5CCjvxFNRzgHpOvFN77KTS8E42TqyoVay4ObEi2JH6adh5dDTuOTc3Cg8j+6dgL7InOjeK1EXtjybncPA0cgrPjeTXkxI+hYTgfSQki5TsJqE4h5bdeFIWBhbwqJBUCzEKa+SEeqEBMLKa749d3bpjO8v+2G3IUHc3jQ082ADQsju2sVYoeUtzuNraWXrBexfuWDie+928yOtx9Rd+vBQ+u3jq1H/Pavi+4fvwxSsW3U1ak0iqcT+uX79jPqMwPt+zaMeBcvPfHgkOXf7dp79APlIfy/6soiOPcFaHeQH+wTVksmVsYEA0EtGilgZlb7ERtUd2SI1ckQZw66GAgTWDh8K4roNtARl1DxfA0RjurMFqldE78fr0sLDpH4WFfZRTdnJvbtlJ3U7/sNDp08PC+UG5usBch5zyk/v2nSjjtmauW7t9+9rk7Um3Tp6sqztZXseFbF+7LjNz3ZodSS//UnSoO/nVj3XlZbdgrta0NIgEcDNFAwErxg4Y3d0Ue2F3jYJTYrWrOVb3QJR/jIuawbaUhWqGKP5z5kc3cufkjyOJWOfxrqLMLHo2ttOlR/+c/Ae5smHDwME/lU499NH0nNFzkz149Yf7A7ad9fbh0qUXM6ri1xHyMWnImDEdq26uvhvmvWpk3rmePY8PGBQXoIkCZKi84Tgmb0zaQNJkMaPvDpM/uUSFFeoADwrOxtrKTu3CuQ2xcucSN6xNXp+7Y3vmToXVA+L18CHxuP8b/vbObfzNY9ryILSMk1uqNLZWNtacUj3Uym0IdxAabd+Ruz45WWH1mIy8fYeM+O0+PvfwIT5L23ly4/kK4JQlPHTASmfASHTth91FWDHOfAXZjaNGkMPx5PAIHEV2j8B+8dhPuH22IrSKpOCEqtCKs2FVOIGkVEFftQiJdaIAEgGUwZqga8nNyZIv5vpJ1QVSNddPFKTqQnpTyPWjo+e0WOEKRECakLvGBtZPY/XBNVNIEfka+9D34fg2l8QlU16poMNwrot0n0s+CG/q4HUxtORZS3VddTUhtAVqeZcr0XMXJI0zKZReAINfxoBUpLQ0COl6iQVZ5SwtrDSDrSwtONfByNICgTzAN5eWvXcv/Nu7txmbkn+am8k/2FT0I5fJJSiXoVMNHoI1uURLNpAUosWbcAJegTfB2HcREgJh7HaAk5Ol6OasoVwgeDxwMeIiHq87WChofUt9m2oKofYOqD0esOkKGgqquQ1F7mzBggwq3bywZrBAF7MC4VTujG4CjKMJmfjphjnVy1fcCHiErcfMtCfPCgsLl+GtI2J2jlu24933Lg0a/OjsrEMLu5HfoP9soFYL/fcCWqliEJx6uFC9IS/DvthNvmkzHO+99QC5Rh4FVc6bdj7mVOWJQ8XHt+cc2DX1VLz2wowH2Gwz7+zwzZb6P52dKwYN3pG+bnv+soXaxJ4uxxwdr5es/Jyq3XCg6yBwgaOyaAqKUmNJFTCVBV5BOEzcSE3NBSlIdNY18Jd1mgKSi4MrZGloEMKhZTd5ti0pVsgGNJ8x4hTfet5eyn0n4J0m3JPcIE+DKqIDv57/xcWLX3y4f5pYU0i2dexInvz6B/nb0bFq0MDj2dnHe7oAPunQ/w42/z3b6irMlj7Htw6odqSS4DTYlju4cd++jVCw6YQ9E85Xd/QomX8Xi6TxHpHIE+yHu0zYw3uU5e0/eXJ/XhmXUNrThfxJnk6fTZ7+9oD8ymQjFB/qTqkrAL5EA3UKRh1WY6cC/mvpXjUmkkas8W9aI/YFqU0DHNMYjmqm7Y01J9VUPTVMdyrZjKp79ATdpWqtAKzh0rYcOrRlS/4hcmjtVtTy022ydc22A+Sff/4h/xz03Zq8NiNjbfJW7lxWSkrWng0pWf6OJauPXrt2dHWJY49v02sfPapN/xaHLF67djEUJGtSIQXw6UR55s5mwUql151II/OphwtuHR+QvTsh+wPg1IiSBXdIM7a4h3lsSY6Q+xOysZeemw7AJ9A2Vv6zcMffHmBbtpb2kZnduZ2tvKRjNwL9FYJa3pnd2S5uo26srqZrXVATuidT/cFqmFK9x2owLVJN9QjUkWoNuqQWBYl1Qj7lvylng92wWNf8QjBpIiLHN5KtJOM4vp6Pr0OvtThYrOPz5HGpJNJPrcjRqk2EzytoLGzbn8oN0w5ZFUHBNx4nA/LJgOM4hlKRAZv4YeAgTzlIbRGVGibNG7dd7HRSO8JOpYTNCqdUVZ07PSwwcLgmecHkoyFBZ6JKb/sGBgxwNVEoCMFbsyLW+s9wCxo0I3bse+XDh53dNyHV33+Am73NyCF0xBSSrVwk5oEMTQDCjaQD04lz0W93bhrZQHB16UmxkLcbW4Huk3YKKlqu8tYzFEROsAN5s0BA3+aViZu2rEhI55xG7okquvnD51HZHunbDnn7RJOaw4n3gvce0cbMxdZ717yMDlxFanedIKWrV2/Y+PEaPOWrG3h+4geTyVnyiLNPP3Bw8yeHDhLfieNenj/f9MGEZMnR9vaR+eV+yWmjfCLJf87sI7/Oi46Z/mFcSFTyqlV43FfH8fhVSSnFuaEPEslLck0BlFrAjhPNdE07pmuoyufBDuPKyRPOmSTe54Z/t1Gas7FGNJfs+eKmvjiJrIGZuABr8TG0M4F9z5HtVjKLDDfOTsbLzAln4NEH9u49QMpx38ytWzNJe0542LR65fZDpLFZesRdkOpT0j5Zz0USr7j4RQvzvz6SmmftWLXr/I9U8rRgjbiCBNjDA9U0eu0y1N3G3PBgK7pGPlzbgkgjtsBo7cPIeb+vI1+QFXgDnrrhdzG0Zk4QqSQ/kFpSGTSn2tcX78NROBrvex9oB2rEw3pqgBb9qnR2YtfeGGc8A+F0IHdJFXkX2pXgHSSa+JEQcUDzMtwJ98fvYLt8spOsBstlB+BLuZMG/bXX62F9ucAfljpzldJw7oXOi6rZsYVSQ6G+vhrqmxrVV1/gA6WFnJ90+CKt6lsoues5QbUbaHhnZhuAoOkZINgZs0aoIMc5qyXkQS7JI0twGg7ahpVxC3Vp5An5Hauw1fyCGrw1X0qa+hHejWNwLN7tO/bmnGByhVwn35ErzkjGS/TQ0wFbMVg0zLi/cJH76eJFqQcgJmVz4U19KU36+jhDth2gPtSDGk3ULmvZQSLZG7knC4V+97xw8XLDRO8NsVAtg/z5rHDHWf2o82QrAOpiJyqWbNAcLEhd+M7kuaShQ6dyyyRfXQN3VRqk5yFtJcq4Arcvcjd1c6BnMBbk9woHeG9GeQxdUstRTfvF/fAqnIT7nSNJVSTpG7FGZ8K/aOorOuiQgJrutvJB0zo/IB+WDCFswe34hjRK86BNs4Nwt6mvcLfZgeoPOku1r+wkOiUaZiG5ytPDvnnXW0TC/K1bGJOWW3gEXk42km/JOWoWihNIKblPHpBS7Is74y7Y9yCZSXKoiscHYUOELRHJcitsYnKrYnJrWHpgigh9AUecQTZlZW0iw/D5ZjpMM7koDpCubkvZsC2/oa7+nlRAsSUv9Nh2a4utSrbyX+HMtcHZG7d7Vu+ktpBRxh6UhOtvYt50ldQ/5Th8CIdQvBkdOrJZj78I9gZg35XZWHYq6pv1ZT6kI1UfBpr4TaMSvS7Xnh6ftvzWRXweI12ylEq2bd++jSu33fIxicZJO0KlVLHm+x82lXGTpScpycnrYeaoxZoHtLnqNQfbYB3eYs4NwK3GgeCrvTTn0NFl+Svu3ST15OG8p6sTH8d/UZ6SlXjvIrb7e+6P4sFz7kNXLw2LcLDvW3u89s7AAdfGjN34cexKh079vv78259dqMQ3wdxQrxh2QF5vyiuEp9KTKukJrOemGpH5KyUgKb2hliWTWnmnAfmS+V1SVVxxtriK3AZ23ie3QTKXwMbcyKfpZpFb5HvcB1MzzKDDYR8F/W0KKpwbL31bjWvxj99JlSCbdsIvbBWi0Qgp8/VrgFakddWmWD36Eszd8Ab6dZmkEpjQs+DgN1sJT2iBtWDR1Mh8HWN9wNrT1nhNLdbiJbXEEXZ+MovM+JGz0Tv+Gt0LLlFaz1PBaoFYhvCQSSvi2dDAE6EW5+A9tVJjFbTI4iJ1f4J2rKRjQWRFdDDoREwNfOykFbbr/PjKZk/+sC5KrMlqjivMErbq/b4A8PFle4NaMU6HcUFjIwFg+ktd+mueDUg2LmSuDfVsFBnwtpL5f9ZyDMMJ9na1GxdHAp4+VVi/+CldIaRTi4UvAP+McVpPOl/OOVwgvsT3AgfIStU4jSxhnlnLY9JNsCZFzI8C3AXr5h9IUTrtpVBo5FIVkfQN7QLH4c67SZkikvwLL6WrIhFktp+QCPrP2ch+9cTugJLB/nBqY/twp24XrYnbfaK01Lt8Y1GV1Iy5T3cGH58WcSrwr0ZOE5kYqq091nuCtKYwMuRM3ldfWyWl9e9f6Oqqo+OVwXgHgfL2bBW2WqEwJGbmPCx7GNOVMpW//+m2bZ/SIm0ecSTxEmppuZR4ZMSJE9yAqocPq6BwU8JDSDl5AZ/ykPAC6BXTOAf/EOixN16DGv3u3UO/e/MPJ+31O/rtt0f99k6aeGi2BOLdDys+yhPcivr2bbh8uaFv38KePQEjc2yFR6gp3tCvEAgjWDC86ebE2MMx/WVrbLbxeaWlI46srGpBLVUrj0iVQEFBAVDBH+eCXj4uCA/Bo7EJfEaHEBs9Ifr+kwBva9SFzSFTFa9MDmCNklGjFJJ0JWaXv5xXGRp2bT55Ripxb909rCzlDm3MOmHOBQWeqhwypLjPO3gYbgdb73uk/pudx4pzqEyCh8K9ABqo/raBvrphWVeo3TR0lrkXh8Mm4gHk+onDh4u/Uljv9osOS9cN4K+nTzrJfMVFxF8IBBzbMy/VaO7sLLhX+s0T6xljJdutfN6h7ZmHDmVuP1RKSFNI0Ycf5kz5z7HhJSuv6HRXVpYML+U8z9+6db7y1q3fyD3yS7fuR9/p89XpmWGhoCF4LOARoWFsTwUnQwjXYw9Iy8Nb0lghk0ohvHTlyu1FJ068e3TJmW+5g9IsLmdfzqmDUorCWsqJCH9KKYCoJE6APmRfgVoYYOGfKYU/Ibg5V2H9C+Ja6og/q9MeIrJMT7baD3LdA/8ZO2juBNbgk++/zg7Zrej1ix67bGiltyOotgIsy05wzr9Jxdz8RqnyhMJaNxc3SM+kIk4t1UObV9gwXAAPhfXLx3pald2A0z3gQfY3jCl+RbqNTHrvMV+v/fepE/FL0vNPxC/blH/ihPfhhBWf86krl/59jzJifzZlBJeTt+f0ASlFCC6OCl1p4CmM8wZPbf4XnkIXlKWy3C5hMmH3ekTRKEqjzSz6fHtGUVFGI7YiTxr/IE+xJX/74YULDx+dr/wlm5wnj8nvIMrDQWKt8TCqJ0DWDkK/bL05G1DSK4g2ikN74sQr/cANa9UaBVKxol2hkYbAv7Uutzay3PUtXpd+WVOvS40HtK5gTvtqXY8oLTXoIanYaFGHF758LnOWHw/9UxtfVkOv2GrHj3cY9072p4B32XpV/678MSvLqlNSCTA1MkwUoXUcaLFKaP0WS4IGYl+3JKiHyKdNKghMTQ3N9P7m0D8/BFYsiPw2ZO0nEZ/7fL7rzpXIY4J3ca9e06b5jHMy77M7Nfu4Wn3KzW3Ghx/4OXfsuX1tTlF3GNUdGPOnmCNLA1UN1rYeVFG4uFEVYYmX4USy/gPtV1/V5KWkiDnkbLqUmzopa993XHA69qJcLQZpCGDyBLkIlaWRkaHfTXAxlagvSkvfO7LkzHl8FZdx+VLIvn2nDnKJzblFkWGNfIG894M2DGbeumw4eFbgIBxUQWY1CcG6aXxRcy6VX3+ws92gHrMxumD6D6vbY7V/6YP7tQ/ul5K62j/+rIUWO/h5tDTn8jt082hLDxghAVq2p/EFNdtgYSAhnMzHhbWkjJTV4qMkvhb3xr2FYOm2dAaXEl9uPGdLFmG6r3qC/FAMQUeI5ljWEN6YWTlcxqTMlRkLJkzTOBEPGe3o8yuyfDdMEybpMvkF0DoApKMOWrexNxbx86QJ3DHdKu6YFCEEF+jqMgp4Z4QxIiWCHegJMMBEOh2euDUiCHdDPfS6nPm/3agoC3ZeLz9bsNnTM33+Zy+9Rm/ynxkbF+i/6dSWzPqnOxena7c31mekB2x6sXezfZfN2S82BcAYAumGixXdDHHu4kJFtxfUenptfP2gEIc3YGFLB32FRV9oMPaTjwLj4gI/+mSs98tPF2z28tq84NOX3qf8019kb+5iv3nvi83T0zPqG7dr0xfvfFqfSa0dXA1RnEHMK2BbtasL/RisDjtb+oHRxbq5R0Nit7UXlR33BAUUhdKnjHaiifmeIP/P+EElk0d7CBwvek2cWjJ5zEh2O4HmmEgah4DjLPaEqTirLVUaFYcgx2STZ82HEvAs03EE2UPluIhUgo+8C+TPiWoflpKgC9EVgo50U1ZCaxeq2dwtNarumMvPOHiQsxi/cTQem+o7KnVi5B80Dv1HJB6XmswHWN0rPXGP31/Uuw+vyxX7uBZ2VyvJz9jRGqQVYw6D/QD+vuBE5XINyGUo+BBdDCtf3qWpiGjYTm1BV7swacJGz8zFOIUkcP10Do8rK79/5LlTPHa8d+89N26mkwGFhfh6+hMs/sV8xCA0RSgXSvRRSnc7pZx7slOyxIqLq9JVTqy4u7rbMRWlMlKwfOLV+CvOPV16XY+/6rHYc8Ryz6uLrjo7u7hc1V51X+wzcsmsPfELc/YuWpTN372uveKxzMtbOxyq9HJxdr6qveK1dITP4mFXtFddnXuSlQuzshbGZ+8FSqcApRVg33ai+Tk5+eDmCl+ypwD0Km2chE0k7AIJxrnTyDFsQipO4USccJqchfv/TIPgSCUZjisTNXsSwQkZzZVLxxP3QGKLA2nOw8Uwf4YsoUqWaeDKLqkd91xA9JtyZlaLJ5/H/FGv1tyTHQu0qVr1LsidzK03tK9e+RpyUjjR2yutydsr/dLU9GEhC650Nq9OnjXba/ilL8ZlBUzPHBG5qN7++9WzZ3p4nM8ft5sv6B/Yf8L6lH4z+3+wkcs46Orq936gtqPJsqyIwE/chsT4bC7o1g2g0yZEJpov3x05M33QOwvHrN3XDbC+KY7leyss9PSBXUIjlVxQVRVJqKpSWFy8eBEUDAYZUtwXL8POPACNg3oQtZFzTW0DhnawxmTCZaNTjjP2x3Zv2s/6aKSAdmFlTMyCBTEx5OWuXeSlfI+Vu5LvBQUFBwcF3Ute1xA0e3bQrKCGT99d++72Tz/f47Pi3fdSx/7Q3PzDuI3i5Vho2pS1izTHxMTCPRZ3ZWEF3EcFBQXdX7umIShozpyg2feS1zfMDgr6e42T47/37it26JHUreuza9f/7AqUa3EN78Eitd1RbzmWhY2cFo+2AVvxlWuTxh2W/Lji7e9smb161+ny40uWeG0cPW7rmC+Pksf7Pw6dEr2W80vkSonPQu/RKYtS/iXMnNmjR1LXrocb35vsM3FLfDfE8subBGeIZStY9s/GlIaUVfJFcKZJWtJXLV8E9Wkw05+dxnlTcJ7hlsW4sQPovCAWRWIrAELSBc35fBDsNtv/h3ya0GZmh7G48X+ZQ9f/MucqtaVx4hdk2wHiL/pwiIDeMo3r/suUr0pMjJ0eEHm4eG5wp/f6pxat8Rg39N09YuTb5jHqv806CSWPvT6Y4B21LMF/oaXJxHG3rwdrSDY/GrhQI4byfcXnrVyo4fylQvF5JsxBBb+E92Rrt/Mb2Wy71tUKosAhv9hYP7/YuMk+S/v2739iQ8qxUjEuzm9yTMzkyQvXDOrfL/7ddV8eS9nA8hiv8qId22ZGqU4yyo5K1SzHIJBVhWQVTi7Eyc35NL4axGVzx1gOBrGNfag7ei11gBXYDBdIhT28cUD0R0NW+E5cP3xrMfnPMN48PtZhGB4U9O6HanVi167rFqSRnwdCn6HcJu6yUXawrRH4ZnaQzilnNivi1JHhq8YOWfZezPK4Bf5BQSHhc3pFfjhutfuWzwKFYKuYKSs32FgndOk8eez4CQu8R47wtLLTWlotDRsTDLu+VnjCT5EjByw3m1ZJynZD4GAj4FMM1s992E0dX7PyjFWFfmuxLC79V0rm9lK1s6lj197j1GOmdBy8NTQyvQ/xV7STfLdmFhRwm3R5I4e3N8u0s53kN3nypEnSTZZf9BCGw/7QQb8/0A8Lm3EJ+OtNpzbf/A0LEFCJVDi8vMtPsqwvPfWIZpo5X1zMj5V9KpZp5scSoEYNoRLwt6ht6/QmB125ae5Dly/tP71vj/EDPEb27ec1d+CMmWZmyZYdB/bvPt2TrtZUmNdz4m29h6d0c6eZUqfsS7cfpF6WbvLtuLDei12lvrH0FEgw6KZwpps60p2c6SajUxR2RrLKtBEOOHrlylGa2pv7cVL03FUrQQMJXepPn667dep0vXb/xvW5uetTc5kHu0nwbdU7KqpuTLGzfDmDa0hf0DjVkDPQ30FOLWgKCToN8mZ2+tVtSwtKhfMgSWKjhQtKQMjCFV0W0qRwCyW6xMNpHP17b6P38a+9DzW0177ZnmZvSSxfxCSkJ9uh5HzZ63sJzatRXQVJNg1+dso9MHCEJjlm0rHgoK+jSu+MmxEw0MVEqfjm4kXuanbE2ukBb82iDcXmBDBikUnlfCsX6jUDJveFcrzkLfCGNvAYA/xBG3iQAf5zG/gkA/wehcMM6/sBfWFOrUVj15SHZEKrcUC1rJzu4qfN8PaZHuDtPWMXaeScSICn1z5t/H7vkZy1nP5SBHrPmD7KOyCA/AV5sEm9teO0ufvjxy7t3ZTGMmIctcuVvrA2OsqxHEPSxxK6x3awXJRuUhd98sdTasy9zC1KI8dxlSEPRPsRa3J0jbwFnU0tWUJzXkBbT0bbctyPzTLLLTHeueh5msN48Tq8oQ08xgB/0AY+yQC/p4eDF4bLWD995P75AQyeByLkYARvkOEtcGiEC2b9y/AH+vrgJ3IBrH8Zfo/C5TyjWMZi0PZ0FepTbNSMVjF26ZNv1TgXH4E821zIswVfuFCF/cjhv1qzcGJNa7KNK9+CG0i3LdKvrXk4PY9EDZOXAXp5IQwnlpdhNAyUaRNd3wpvaAOPMcAftIEHGeA/t4FPMsDvUThoOnvkLWYL52TPVmmKXU0xHKUSs4k7vrAMjnO4LcXnybCluApXCRPg2T0BVxG3BHwBVyUQN1xF9VdkS5l4X2EHvpIK9aWR4+4s9sJMChrSATtDCaYEC6bagTsBJgY7WQCOhHBc0njtnwNJG9cET7gSydV1w6TJNGeztn56XmThJD+aelpdPzMvSgjQlfi8R3M3C0tLfd6jyZyF5aNzIrFJLs3eTPzg9Ixvo8hzlor64IPTAUA1y2Ew7g3VS+QTxo3X4Q1t4DEG+IM28EkG+D0ZLucNWD8j9P1omSS1Zr/MkA3T/xpD2kvVmja6cJG05r0uQiZs92aQnBd3b926R4oFV+n6tg0btrKYG8RIisCbBmlRybl9phf/h+iOe2sAqezpj9fq+J0FI0YNzw++W+2zcZzfJ6MWL/eImBU8/dOdJsmL1m48KSw6X/fojok2eMCHfZznbQ4v+tK+08Hu3ebM9J7m5e6RMjOpqFvUwrTk5gwquyz6r4gEat8FahVo1JS3QRe/FXrGCOpugFYYQS0M0OhXUKXCAD07hcoaQJVxEDNSwJlEr9ZomVI+3QO+76tAeKtJ8WZGgn9l3CuO40Opu0+Yjx5/Y909bAKx8ktfRp8PD78279MXE8f9kP7Vd8b5is01T+VcBpdJg+R4YGAQqW8KPH3ezQ1C6AnLli8/WfAqgRFMOumTG5SaRWQJzTQANaNlnYnSmc5kkXzGp7EMPgqlvRW++L/Az7SBWxjg0TK8hSas8hWRsOeOagFXxEqBvmb1t4AOjGPwxcbwlp8APov1/7XcP30L8GcAH8v6l+HRFN4a0QX5NGfWppELSJ1i6kuwoO4QFh91FV2dXTV2znYiP3ZwQO9PTxRv21o81PTjePLzg4fkPrautxrSZx8544Tt//NzEp7oRGr5DEuLHyrKf/qpfEU5dkknd75oIRewO2ppgmOM4rH5YbMubY0LCaUUyRF/KluTGYYVaJeBM0sYRX6y1GrfBl38VugZI6i7AVphBLUwQKO1VD5r0Q44ORTHfO32srdNMwHUtuduP4c/qYmdJIp7Tqz+5kYV0ja+LXlCtlDeVn8OddPrT8pPO0jnuMlBZjkcQ2PlVH/yqcS+d9SojCLrWX2ivHZ+prJeNXQotvxj9r730uZscxsK4fPg/d5pwbyTdLhPr0fnJy/J6t37t2rf2P47J55bRqPnmiEFk49O/HY5jagP0RRMAspYXJZxwV/mWCJ6C3TxW6FnjKAWBmg0g7IoKKsbKPcQhFpj9625MmdDiub/L3avPCXlvS14bxjVwjBqdJAhtwN6hIeTFCyfooKEyiya1wEgzbaAP+MN/oyCzqFK7apU4+OZf6cdO5ZGnZq//6Z9PBHu8lZwilPOZhgh6t5qutP8564An1HTp4/yCVixT6vdR4v4zDtgOgADfLS5uRQG4x0Xu/HjFe4skidPu1LNtJWDLA3uGjkirhtu69TBpSe3iouc6eLj3OZJDHS3Vo2bkpLR1an1hsUFfuGzuQRDXIAfpjvPJWyR3yiN3yiHvdC/KeZ/gQgrO7EC0U84CY/X0EN3/C9fYG9yhp0O4Am+qa/BzuVhgdYQa3aRM9ibRff5X/gYVqN9ay+iUV84y6jHL/T9vt6K9ews949etRJr2Mm/otbzf+BxXufXQ0iUtmm1nym3NF98vPLzolWririmlZ9/vnJVURFdb5A0U1qz88VsjTrrI2K08Dtu3OA+q6lp+qKmhrA/hAl4N8yfbvVt++XqZuWKjS//Any9wc97Bn5e2xOxNmoIT+J6UoXdbPNTUraQUDGSzOa6Sj/HlJWBiyRSr0B4xk63KeDehcaksKuNylVtwztRg4H1QpUH2Oj6pCsU0U7jxtu54R/8vhyW9A22uPHgmzz4I436G041LMnPj//3lSvkz4wMfoj0I+ci/ZiYkSjfcC5wm5gB55muXKEnEyQd76fcpp8fC5WVSoN4zhJrK3LL8nOJLjBJ0v3K78T3uIGYl/4iG6Qnut/ldlirTG3NRB6uqFCmPtfKZ9ytocdU1qMN7VDNQYduWJuUUZV7bUuuMvVX3SEynViTCDwGP+Fc+MG/otcwcbPgOayxUllZ2nCbkgKJLje/LJciouKscAJnTiTpGumum/srwtwm1i6VrmEaihrI+zFUTDe9hovGBjrl1bRTblNF7pZruVUZSRSZy1IdsSIn8R78GH/Gz3yFS4ws+9TuB35wuUQt6UwXVfyfqBdbI0Fw9qReClam/jOpwnTJ632zKBG3iag5oM6kuOI5PQmip2iFLGuWasC2Qrni+VpD7yvkFUcbwzspGNfD6yzAizsg/SoGQN8dGN5D3MHssXHqoVTY8LPL4hLKsIo8jBg9XPpVueT21pzDkdN303PLMNps5QYWfYKEiT00tHB1cXZ10zi6D7WHYSzg7GjmiD4RZbEfkGZPT8xPjC2L6MWdcfTMIO/B4Ugz/OWcUQI+OSYMH+XMpEfEd9dIiguxBlw2MFwsISbOUHGFzCA/e/joCGxPfi9NjFNueJGZ5R95OCf9rjIcMQqeATafMNrpkY7ZZWXSM9NdDM9f4Y1Mm+UQSPQA+ZDksbHkDkB/5CFWlSXEAWmrdk+H/rbefpEm96djWFDqIDvE6LGzddLYKAWlgtHqPpRfMLIXUDcR856epPkDoK4Pd8Zp5C5cynWSnpGJYWNOYmHUHDJOesZ1wl9leFJsYCZm66mDKJZSwdBxH+rGHSiLSyyFQ4z2wGkgL/tuOnDaPwtxupuieUtvsbZtDJ7oY/BiLeSVACxBFI00ytFLrOHVxP3Ez7vF5+QFPOqOQw/jxV9YzstVn+tRM2Wn3yI8sbxHSLrh9g5mPXutivLv6TlwuF2Pjo69VnFR03p4iMOdzNsP7qeIWGrRpXsHM01vRfgyCzquGYybph8XDrpJld/sfkDHxSZ05KvCk5ZB4gujvVDKK69Oy89PE1+Q5yUlCLEzTOghPw3sl2jweujTqz8Tuj7Zny143JGoBCM8Cc8CJ287Polv4J/xH1ji2nMe3BRuLXeKq+Pb8+P52fwhvoF/JrQTHITBwljInz4TLcT3xWXiPvFL8ZKCV3RR9FJ4KWYo5ipSFPsU1YrnSo0yXLlfeUz5vfI3k/YmfUxGmQSYzDNJMEkz2W9SbHLK5Lmpi+kU07Wmx0xvtFO1c2v3frvQdivbpbb7qt1P7du1H9F+XvvU9t+0v29matbNbIRZoFmC2Razs2bXOnAdBsNnXIcNHY50aDbvbe5lvtu8qGOXjoEdV3b8pONui44WXS3et4iy2GpRZVFr2d7SxXKw5VTLuZY7LMssL1r+aPmrldpqgJWH1ftWU63mWO22OmN12arW6r7VH1aSylRlo3JS9VPNUc1XLVMlq9JVe1Sfqi5Y21r3sO5vPcJ6rPUU62XWX1mft662/sn6F+tn1i02M22ibLQ2STZpNjttDtj82+akTaWtmW0nW7Vtf9vhtqNtJ9vOtT1iW25bafudbb3tI7tOdmo7jd0Yu/l2u+wO2ZXYVdjdsHvaqV0np07DO73fKazToU5nOl3p9Ku9wt7afqC9j/1E+yD7OPuV9p/Y59t/Z/+7fVNnm86jOs/sHNt5ZefCzic6V7EZ5oJK3f/8LXdOx5F/IwcTNsF3mq4Pb73+871ugvkM01tMAjhZAITLKJKDxcm7YTe+GJ1THEM5oh0qVGahRQpPtIbTwG+oHNBhKAdBaDzhfS3Uz+EaUDhc6zgQNqifAuUulB1QsqGEQ6H9pEMpgJIGZQ3UbYSSQ/toLYI3ygBMU8QEZCGuQhfEHUir6A1Xc3RByEIXFBp4FtAFbhYtLTtEb4AvAfhDqKOD6wSkFarlq5gOMGuUIjS0NIl1qIT2qfwFjRYTkSfAdHCdRWmhOMO1ko2PWh4DXYXCQ5QIbcuESLQIrouEx2gRdx0NoPeiFSrjhqMz3PCWOiFPvldWoTIKF+6z+mW0Hj8envuiOF6N3OFdMXgQnoo05A9XD3ovaFCAaIfhV54Q+oarnpeM98CfIsojKEFQptA6gNcsKDdNEO7CnwM678u8o7ynMHhXA6WCwiBuGwQlVEBYC+2LKf/p/Aj0N4xuKBXaB0P7M8ozKFVfQoH36YzvbylAnwmdCzoPxgXmwQNKHswFgasC5qdd6zy8UY5he7hGsrkwKnQuhJvQXzvgF/D9bUVZB9dIeR6MC8xBJfB/C1x/gvKM8V8/D68XNr/3kS+dC+NC54LNNVzpXAIPaXkC5TgU4C2T7WIoJYIz1KelFGsA/hj7k1TgpzfwtwfUPdy2cJvehL2Cw48oDoDKLpCvxvf090q6m5JWd1wy012la1kZQ2BfMSf/fN/0ofmM1/Q3Qg0IC+Z4C7U94LT5bppXkq/8TVjPVqAK2it43kTgOGE1tbBR63pHyC9yTDjyQY6O+QprYo2zlDG4Qb9fyH+0Jm1BT7ZhdhXoiRdkhWjGmkMfoxZHa0d7x26OPRxdHPPBo6O/A851VDl2cuzaCmu52/L1nSN3iu8U3Sm4c+hOrzcokP+U4APCKAI91TGQjUvvMbKFJ/keouV4rP6eN4ILRvci6oQn6e8VyBpHovdQHFoIuY94NBdFwQ64GDDshcLAqndEgyHiOhCiVY4oFGo4QjRrLrzXQolHESgExaB3ADoOxUL9/nA3Ci2AjyOceGjtS8ueIuAaAW2Wwnc41Gz3fxh1qGHUaTDSUhhrHrSJhdoUjxBo8/834mi4mwft/NESqBEGdUNYbxGsRQijyBF6iYXvhVAnFPqdC/UcoX0cjB7C3r3ez1TWixYwioPPfIDSUbVQN471NBjG1sB5M+NWrW14eWJbfqDe/Vv/aP6DA6mRpcvMAKXPp6F8g+hudgV+4Yn1ctkOIhFwwm302AnTWm0XJnXI8H4bykTW7P2KkHgIP60LiY+JRetC40PmonVhIbFa+I6OiIfvhPgFaF1URBzcR8VHzEfrokNioU50RChA5ofEhqB1C0LiHOn3YughJmRxNFoXO59C4qJCYtC6+CWxUHNxZGwUfEfT/l/DyBivO+gRRKNGmiFlPSMSfuYHWTX6a3l59w1uy5rWZxytv/8I/a9/2Bz6Xfq/16PzQeuyeWm9N+qjDTzQ6Dn+1T0H/wdAM7hFaKShaS+YmYGwjnmIuIeif6ES9CO2hR/tLsSbcRFwQQlRtHZQ3wtO6c+Gk0yYnfjwAUlqtUF5dJ32Qx0ydA3668W8xas0fmm6gzLFUO+GoV61od53b6l301Dve0O9GlZvUZt6P7J6kfBdy+p9DPV+eKOeiOpZPcqHn1g96gHdYnf/agOrY22TjdpyQDO0ZbbYbPqW2u9GPd99S8933tLz7bf03J22Fam27k7fwh02eutD3woAhzv4Fnq1eRtH33IQC4Q7eAt3GKH/B6AdoDc=",
}
_font_paths = {}


def _embedded_font_path(bold):
    k = "B" if bold else "R"
    p = _font_paths.get(k)
    if p and os.path.exists(p):
        return p
    try:
        import base64, zlib, tempfile
        d = os.path.join(tempfile.gettempdir(), "adfashion_fonts")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, f"ad_{k}.ttf")
        if not os.path.exists(p) or os.path.getsize(p) < 1000:
            tmp = p + f".{os.getpid()}.tmp"
            with open(tmp, "wb") as f:
                f.write(zlib.decompress(base64.b64decode(_FONT_DATA[k])))
            os.replace(tmp, p)
        _font_paths[k] = p
        return p
    except Exception:
        return None


# ================================================================== templates
BASE = """<!doctype html><html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>{{ title ~ ' · ' if title }}{{ app_name }}</title>
<link rel="manifest" href="/manifest.webmanifest"><meta name="theme-color" content="#111111">{% if user %}<meta name="ad-user" content="{{ user['name'] }}">{% endif %}<meta name="ad-phone" content="{{ cfg.PHONE1 }}"><script src="/offline.js" defer></script>
<link rel="icon" href="/icon-192.png"><link rel="apple-touch-icon" href="/icon-192.png">
<meta name="apple-mobile-web-app-capable" content="yes"><meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="{{ app_name }}">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Cormorant+Garamond:wght@600;700&family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>
:root{--bg:#f7f3ec;--ink:#16130f;--mut:#7b7266;--card:#fff;--line:#e6dccb;--gold:#b8892f;--black:#111;--ok:#1b7a4b;--bad:#b3261e;--soft:#f0e8d8}
@media (prefers-color-scheme:dark){:root{--bg:#0f0e0c;--ink:#f4ede1;--mut:#a59b8b;--card:#1a1815;--line:#2e2a23;--gold:#d8aa4a;--soft:#25211b}}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html{scroll-behavior:smooth}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 Inter,system-ui,sans-serif;padding-bottom:calc(76px + env(safe-area-inset-bottom))}
body.noauth{padding-bottom:0}
a{color:inherit}h1,h2,h3{font-family:'Cormorant Garamond',Georgia,serif;font-weight:700;line-height:1.15;margin:.15em 0}
h1{font-size:30px}h2{font-size:25px}h3{font-size:20px}
svg{width:22px;height:22px;display:block}
header.top{position:sticky;top:0;z-index:30;background:var(--black);color:#fff;padding-top:env(safe-area-inset-top)}
.bar{max-width:1000px;margin:auto;padding:10px 14px;display:flex;align-items:center;gap:10px}
.brand{display:flex;align-items:center;gap:10px;text-decoration:none;flex:1;min-width:0}
.brand img{width:44px;height:44px;border-radius:50%;object-fit:contain;border:2px solid var(--gold);background:#000;flex:none}
.brand b{font:700 clamp(15px,4.6vw,19px) 'Cormorant Garamond',serif;color:#e6c36b;letter-spacing:.8px;white-space:nowrap}
.ib{position:relative;color:#fff;padding:6px;display:block;text-decoration:none}
.pc{position:relative}.nb{position:absolute;top:8px;left:8px;z-index:2;background:var(--gold);color:#111;font:700 10px Inter;letter-spacing:.6px;padding:3px 8px;border-radius:99px}
.badge{position:absolute;top:-2px;right:-3px;background:var(--gold);color:#111;font:700 10px Inter;border-radius:99px;min-width:17px;height:17px;display:flex;align-items:center;justify-content:center;padding:0 4px}
main{max-width:1000px;margin:auto;padding:16px 14px}
nav.tabs{position:fixed;left:0;right:0;bottom:0;z-index:30;background:var(--card);border-top:1px solid var(--line);display:flex;justify-content:space-around;padding:6px 4px calc(6px + env(safe-area-inset-bottom))}
nav.tabs a{flex:1;max-width:120px;text-decoration:none;color:var(--mut);display:flex;flex-direction:column;align-items:center;gap:2px;font-size:11px;font-weight:500;padding:4px 0}
nav.tabs a.on{color:var(--gold);font-weight:700}
nav.tabs.adm a{font-size:9.5px;max-width:80px}nav.tabs.adm a svg{width:21px;height:21px}
.grid{display:grid;grid-template-columns:repeat(2,1fr);gap:12px}
@media(min-width:620px){.grid{grid-template-columns:repeat(3,1fr)}}@media(min-width:900px){.grid{grid-template-columns:repeat(4,1fr)}}
.card{background:var(--card);border:1px solid var(--line);border-radius:16px;overflow:hidden}
a.pc{text-decoration:none;display:block;position:relative}
.pc img{width:100%;aspect-ratio:4/5;object-fit:cover;display:block;background:var(--soft)}
.pc .b{padding:9px 11px 11px}.pc .t{font-weight:600;font-size:14px;line-height:1.3}
.price{color:var(--gold);font-weight:700}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:8px;border:0;background:var(--black);color:#e6c36b;padding:13px 22px;border-radius:14px;font:600 15px Inter;cursor:pointer;text-decoration:none}
.btn.gold{background:linear-gradient(135deg,#d8aa4a,#b8892f);color:#111}
.btn.alt{background:transparent;color:var(--ink);border:1.5px solid var(--line)}
.btn.wa{background:#1f9d55;color:#fff}.btn.bad{background:var(--bad);color:#fff}.btn.sm{padding:8px 14px;font-size:13px;border-radius:10px}
.btn.block{display:flex;width:100%}
.pills{display:flex;gap:8px;overflow-x:auto;padding:2px 0 12px;scrollbar-width:none}.pills::-webkit-scrollbar{display:none}
.pill{white-space:nowrap;padding:8px 16px;border:1px solid var(--line);border-radius:99px;text-decoration:none;font-size:13px;background:var(--card);font-weight:500}
.pill.on{background:var(--black);color:#e6c36b;border-color:var(--black)}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}.between{justify-content:space-between}.grow{flex:1}
.mut{color:var(--mut)}.small{font-size:13px}
input,select,textarea{width:100%;padding:12px 14px;border:1px solid var(--line);border-radius:12px;background:var(--card);color:var(--ink);font:inherit}
input[type=checkbox],input[type=radio]{width:auto}
label.l{display:block;margin:12px 0 5px;font-size:13px;color:var(--mut);font-weight:500}
.flash{background:var(--soft);border-left:4px solid var(--gold);padding:11px 14px;border-radius:10px;margin-bottom:12px;font-weight:500}
.hscroll{display:flex;gap:12px;overflow-x:auto;scroll-snap-type:x mandatory;padding-bottom:6px;scrollbar-width:none}.hscroll::-webkit-scrollbar{display:none}
.hscroll>*{flex:0 0 150px;scroll-snap-align:start}
.tile{position:relative;border-radius:16px;overflow:hidden;aspect-ratio:16/10;background:var(--black);display:flex;align-items:flex-end;text-decoration:none;color:#fff}
.tile img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;opacity:.7}
.tile span{position:relative;padding:12px;font:700 19px 'Cormorant Garamond',serif;text-shadow:0 1px 6px #000}
.sec{display:flex;align-items:baseline;justify-content:space-between;margin:22px 0 10px}.sec a{font-size:13px;color:var(--gold);text-decoration:none;font-weight:600}
.promo{background:linear-gradient(135deg,#d8aa4a,#b8892f);color:#111;border-radius:14px;padding:12px 16px;font-weight:700;text-align:center;margin-bottom:14px}
.flyer{width:100%;border-radius:18px;display:block;margin-bottom:14px}
/* gallery */
.gal{display:flex;overflow-x:auto;scroll-snap-type:x mandatory;border-radius:18px;scrollbar-width:none;background:var(--soft)}.gal::-webkit-scrollbar{display:none}
.gal figure{margin:0;flex:0 0 100%;scroll-snap-align:center;position:relative}
.gal img{width:100%;aspect-ratio:4/5;object-fit:cover;display:block}
.gal figcaption{position:absolute;left:12px;bottom:12px;background:rgba(0,0,0,.65);color:#fff;padding:4px 12px;border-radius:99px;font-size:13px}
.dots{display:flex;justify-content:center;gap:6px;margin:10px 0}.dots i{width:7px;height:7px;border-radius:50%;background:var(--line)}.dots i.on{background:var(--gold);width:20px;border-radius:9px}
.two{display:grid;gap:20px}@media(min-width:760px){.two{grid-template-columns:1fr 1fr}}
.opt{display:flex;align-items:center;gap:12px;padding:12px 14px;border:1.5px solid var(--line);border-radius:14px;margin-bottom:8px;cursor:pointer;background:var(--card)}
.opt input{accent-color:#b8892f}.opt:has(input:checked){border-color:var(--gold);background:var(--soft)}
.swatches{display:flex;gap:10px;flex-wrap:wrap}.sw input{display:none}.sw img{width:62px;height:62px;object-fit:cover;border-radius:14px;border:3px solid transparent;display:block}.sw input:checked+img{border-color:var(--gold)}
.qty{display:inline-flex;align-items:center;border:1.5px solid var(--line);border-radius:12px;overflow:hidden;background:var(--card)}
.qty button{width:42px;height:42px;border:0;background:none;font-size:20px;color:var(--ink);cursor:pointer}.qty input{width:56px;border:0;text-align:center;padding:0;border-radius:0}
.tag{display:inline-block;padding:3px 10px;border-radius:99px;background:var(--soft);font-size:12px;font-weight:600}.tag.g{background:var(--gold);color:#111}.tag.ok{background:var(--ok);color:#fff}.tag.bad{background:var(--bad);color:#fff}
.li{display:flex;gap:12px;padding:12px;align-items:center}.li img.th{width:68px;height:80px;object-fit:cover;border-radius:10px;background:var(--soft)}
.prog{display:flex;gap:6px;margin:14px 0}.prog div{flex:1;text-align:center;font-size:10.5px;color:var(--mut)}.prog b{display:block;height:8px;border-radius:9px;background:var(--line);margin-bottom:6px}.prog .d{color:var(--ink)}.prog .d b{background:var(--ok)}
.avatar{width:72px;height:72px;border-radius:50%;background:var(--black);color:#e6c36b;display:flex;align-items:center;justify-content:center;font:700 28px 'Cormorant Garamond',serif;border:2px solid var(--gold)}
.menu a,.menu button{display:flex;align-items:center;gap:14px;padding:14px 16px;text-decoration:none;border:0;border-bottom:1px solid var(--line);background:none;width:100%;font:inherit;color:inherit;cursor:pointer;text-align:left}
.menu a:last-child{border-bottom:0}.menu svg{color:var(--gold)}
.post img.cover{width:100%;max-height:360px;object-fit:cover;display:block}
.post .pb{padding:14px 16px}
.act{display:flex;gap:18px;padding:0 16px 14px;align-items:center}
.act button,.act a{display:flex;gap:6px;align-items:center;background:none;border:0;color:var(--mut);font:600 14px Inter;cursor:pointer;text-decoration:none;padding:0}
.act .liked{color:#d4284a}.act .liked svg{fill:currentColor}
.cm{padding:10px 0;border-bottom:1px solid var(--line)}.cm.re{margin-left:26px;border-left:2px solid var(--soft);padding-left:12px}
.cm .who{font-weight:700;font-size:13px}.cm p{margin:.2em 0;white-space:pre-wrap}
.kpi{display:grid;grid-template-columns:repeat(2,1fr);gap:10px}@media(min-width:700px){.kpi{grid-template-columns:repeat(4,1fr)}}
.kpi div{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:14px}.kpi b{display:block;font:700 26px 'Cormorant Garamond',serif;color:var(--gold)}
table{width:100%;border-collapse:collapse}td,th{padding:10px 6px;border-bottom:1px solid var(--line);text-align:left;vertical-align:middle;font-size:14px}
.splash{position:fixed;inset:0;background:#111;z-index:100;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:16px;transition:opacity .5s}
.splash img{width:132px;height:132px;border-radius:50%;object-fit:cover;border:2px solid #d8aa4a;animation:pop .9s ease}
.splash b{font:700 26px 'Cormorant Garamond',serif;color:#e6c36b;letter-spacing:2px}
@keyframes pop{from{transform:scale(.6);opacity:0}to{transform:scale(1);opacity:1}}
.welcome{min-height:100vh;display:flex;flex-direction:column;background:#111;color:#fff}
.welcome .fl{flex:1;display:flex;align-items:center;justify-content:center;padding:18px}
.welcome .fl img{max-width:100%;max-height:62vh;border-radius:18px;box-shadow:0 10px 40px rgba(0,0,0,.6)}
.welcome .acts{padding:18px 18px calc(24px + env(safe-area-inset-bottom));display:grid;gap:10px;max-width:480px;width:100%;margin:auto}
.welcome .alt{color:#fff;border-color:#555}
#inst{display:none;position:fixed;left:12px;right:12px;bottom:90px;background:#111;color:#e6c36b;padding:12px 16px;border-radius:14px;z-index:40;align-items:center;gap:12px;border:1px solid var(--gold)}
</style></head><body class="{{ '' if user else 'noauth' }}">
<div class="splash" id="splash"><img src="/brand/logo" alt=""><b>{{ app_name }}</b></div>
{% if user %}
<header class="top"><div class="bar">
<a class="brand" href="{{ url_for('web.home') }}"><img src="/brand/logo" alt=""><b>{{ app_name }}</b></a>
<a class="ib" href="{{ url_for('web.notifications') }}" aria-label="Notifications">{{ icon('bell') }}{% if unread %}<span class="badge">{{ unread if unread<100 else '99+' }}</span>{% endif %}</a>
<a class="ib" href="{{ url_for('web.cart_view') }}" aria-label="Cart">{{ icon('cart') }}{% if cart_count %}<span class="badge">{{ cart_count }}</span>{% endif %}</a>
{% if is_admin %}<a class="ib" href="{{ url_for('web.admin_home') }}" aria-label="Admin" style="color:#e6c36b">{{ icon('admin') }}</a>{% endif %}
</div></header>
{% endif %}
<main>{% for m in get_flashed_messages() %}<div class="flash">{{ m }}</div>{% endfor %}{{ body|safe }}</main>
{% if user %}
<nav class="tabs{{ ' adm' if is_admin }}">
{% for key,label,ep in [('home','Home','web.home'),('shop','Shop','web.shop'),('news','News','web.news'),('orders','My Orders','web.orders'),('user','Profile','web.profile')] + ([('admin','Admin','web.admin_home'),('share','Share','web.admin_share')] if is_admin else []) %}
<a href="{{ url_for(ep) }}" class="{{ 'on' if tab==key }}">{{ icon(key) }}<span>{{ label }}</span></a>{% endfor %}
</nav>{% endif %}
<div id="pushbar" style="display:none;position:fixed;left:12px;right:12px;bottom:90px;background:#111;color:#e6c36b;padding:12px 16px;border-radius:14px;z-index:41;align-items:center;gap:12px;border:1px solid var(--gold)"><span style="flex:1;font-size:14px">🔔 Get updates about your orders, offers and news</span><button class="btn gold sm" id="pushon">Turn on</button><button id="pushx" style="border:0;background:none;color:#e6c36b;font-size:18px">✕</button></div>
<div id="inst"><span style="flex:1;font-size:14px">Install <b>{{ app_name }}</b> on your phone</span>
<button class="btn gold sm" id="instbtn">Install</button><button id="instx" style="border:0;background:none;color:#e6c36b;font-size:18px">✕</button></div>
<script>
(function(){var s=document.getElementById('splash');var seen=false;try{seen=sessionStorage.getItem('splashed')}catch(e){}
function hide(){s.style.opacity=0;setTimeout(function(){s.style.display='none'},500);try{sessionStorage.setItem('splashed','1')}catch(e){}}
if(seen){s.style.display='none'}else{window.addEventListener('load',function(){setTimeout(hide,1100)});setTimeout(hide,3500)}})();
{% if is_admin %}try{if(!sessionStorage.getItem('adm_open')){sessionStorage.setItem('adm_open','1');var fd=new FormData();fd.append('csrf','{{ csrf }}');fetch('/admin/lock',{method:'POST',body:fd,credentials:'same-origin'});}}catch(e){}{% endif %}
if('serviceWorker' in navigator){navigator.serviceWorker.register('/sw.js').catch(function(){});}
{% if user %}(function(){
var CS='{{ csrf }}';
function u8(b){var p='='.repeat((4-b.length%4)%4),s=(b+p).replace(/-/g,'+').replace(/_/g,'/'),r=atob(s),o=new Uint8Array(r.length);for(var i=0;i<r.length;i++)o[i]=r.charCodeAt(i);return o;}
function post(path,body){return fetch(path,{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json','X-CSRF':CS},body:JSON.stringify(body)});}
function sub(){return navigator.serviceWorker.ready.then(function(reg){return reg.pushManager.getSubscription().then(function(s){if(s)return s;return fetch('/push/key').then(function(r){return r.json()}).then(function(k){return reg.pushManager.subscribe({userVisibleOnly:true,applicationServerKey:u8(k.key)});});});}).then(function(s){return post('/push/subscribe',s.toJSON());});}
var ok=('serviceWorker' in navigator)&&('PushManager' in window)&&('Notification' in window);
if(ok){
 var bar=document.getElementById('pushbar');var dis=false;try{dis=localStorage.getItem('pushx')}catch(_){}
 if(Notification.permission==='granted'){sub().catch(function(){});}
 else if(Notification.permission==='default'&&!dis){setTimeout(function(){bar.style.display='flex';},2500);}
 document.getElementById('pushon').onclick=function(){Notification.requestPermission().then(function(p){bar.style.display='none';if(p==='granted')sub().catch(function(){});});};
 document.getElementById('pushx').onclick=function(){bar.style.display='none';try{localStorage.setItem('pushx','1')}catch(_){}};
 document.addEventListener('submit',function(e){var f=e.target;if(f.getAttribute('action')&&f.getAttribute('action').indexOf('/logout')>-1&&!f.dataset.done){e.preventDefault();f.dataset.done='1';
  navigator.serviceWorker.ready.then(function(r){return r.pushManager.getSubscription()}).then(function(s){return s?post('/push/unsubscribe',{endpoint:s.endpoint}).then(function(){return s.unsubscribe()}):0}).catch(function(){}).then(function(){f.submit();});}});
}
})();{% endif %}
var dp=null;window.addEventListener('beforeinstallprompt',function(e){e.preventDefault();dp=e;var b=document.getElementById('inst');var x=false;try{x=sessionStorage.getItem('instx')}catch(_){}if(!x)b.style.display='flex';});
document.getElementById('instbtn').onclick=function(){if(dp){dp.prompt();dp=null;}document.getElementById('inst').style.display='none';};
document.getElementById('instx').onclick=function(){document.getElementById('inst').style.display='none';try{sessionStorage.setItem('instx','1')}catch(e){}};
function prep(b){if(b._files)return Promise.resolve(b._files);if(b._p)return b._p;
var urls=[b.getAttribute('data-card')].concat((b.getAttribute('data-more')||'').split(',').filter(Boolean));
b._p=Promise.all(urls.map(function(u,i){return fetch(u,{credentials:'same-origin'}).then(function(r){if(!r.ok)throw 0;return r.blob()}).then(function(bl){return new File([bl],'product'+(i+1)+'.jpg',{type:'image/jpeg'})}).catch(function(){return i==0?Promise.reject():null})})).then(function(fs){fs=fs.filter(Boolean);if(!fs.length)throw 0;b._files=fs;return fs}).catch(function(e){b._p=null;throw e});return b._p}
function capGet(b){var u=b.getAttribute('data-cap');if(!u)return Promise.resolve(b.getAttribute('data-text')||'');
if(b._cap)return Promise.resolve(b._cap);if(b._cp)return b._cp;
b._cp=fetch(u+(u.indexOf('?')<0?'?':'&')+'t='+Date.now(),{credentials:'same-origin'}).then(function(r){if(!r.ok)throw 0;return r.json()}).then(function(j){b._cap=j.text;b._cp=null;return b._cap}).catch(function(){b._cp=null;return b.getAttribute('data-text')||''});return b._cp}
function shareCard(b){var hasCap=!!b.getAttribute('data-cap');function text(){return b._cap||b.getAttribute('data-text')||''}if(!b._old)b._old=b.innerHTML;
function reset(){b.disabled=false;b.innerHTML=b._old}
function fallback(){reset();window.location.href='https://wa.me/?text='+encodeURIComponent(text())}
function save(fs){try{navigator.clipboard&&navigator.clipboard.writeText(text())}catch(e){}fs.forEach(function(f,i){setTimeout(function(){var a=document.createElement('a');a.href=URL.createObjectURL(f);a.download=f.name;document.body.appendChild(a);a.click();a.remove()},i*350)});setTimeout(fallback,400+fs.length*350)}
function done(){if(hasCap){b._cap=null;capGet(b)}reset()}
function go(fs){var d=null;try{if(navigator.canShare&&navigator.canShare({files:fs}))d=fs;else if(navigator.canShare&&navigator.canShare({files:[fs[0]]}))d=[fs[0]]}catch(e){}
if(!d)return save(fs);
var t=text();try{navigator.clipboard&&navigator.clipboard.writeText(t)}catch(e){}
var p;try{p=navigator.share({files:d,text:t})}catch(e){p=Promise.reject(e)}
p.then(done,function(e){if(e&&e.name==='AbortError')reset();else if(e&&e.name==='NotAllowedError'){b.disabled=false;b.innerHTML='\u2705 Ready: tap to share'}else fallback()})}
if(b._files&&(b._cap||!hasCap))return go(b._files);
b.disabled=true;b.innerHTML='Preparing\u2026';
Promise.all([prep(b),capGet(b)]).then(function(r){go(r[0])}).catch(fallback)}
setTimeout(function(){document.querySelectorAll('[data-pre="1"]').forEach(function(b){prep(b).catch(function(){});if(b.getAttribute('data-cap'))capGet(b)})},1500);
</script></body></html>"""

PCARD = """{% macro pcard(p) %}<a class="card pc" href="{{ url_for('web.product', pid=p['id']) }}">{% if p['sold_out'] %}<span class="nb" style="background:#b3261e;color:#fff">SOLD OUT</span>{% elif is_back(p) %}<span class="nb" style="background:#1f7a3d;color:#fff">BACK IN STOCK</span>{% elif p['is_new'] %}<span class="nb">NEW</span>{% endif %}
{% if p['photo_file_id'] %}<img loading="lazy" src="{{ url_for('web.img', fid=p['photo_file_id']) }}" alt="{{ p['name'] }}">{% else %}<img alt="">{% endif %}
<div class="b"><div class="t">{{ p['name'] }}</div><div class="price">{{ display_price(p) }}</div></div></a>{% endmacro %}"""


def unread_count():
    u = current_user()
    if not u:
        return 0
    return db().execute("SELECT COUNT(*) FROM notifications WHERE user_id=? AND is_read=0", (u["id"],)).fetchone()[0]


def page(title, body_tpl, tab="", **ctx):
    common = dict(csrf=csrf_token(), money=money, cfg=CFG, user=current_user(), status_label=STATUS_LABEL,
                  icon=svg_icon, display_price=display_price, app_name=APP_NAME, is_admin=is_admin_user(),
                  fabric_name=FABRIC_NAME, fq=fmt_qty, unit_word=UNIT_WORD, is_back=is_back, share_more=share_more)
    body = render_template_string(PCARD + body_tpl, **common, **ctx)
    return render_template_string(BASE, title=title, body=body, tab=tab, cart_count=sum(cart().values()),
                                  unread=unread_count(), **{k: common[k] for k in ("user", "icon", "app_name", "is_admin", "csrf", "cfg")})


def safe_next(default):
    n = request.form.get("next") or request.args.get("next") or ""
    return n if n.startswith("/") and not n.startswith("//") else default


# ================================================================== PWA files
@bp.get("/manifest.webmanifest")
def manifest():
    v = hashlib.sha256((setting("web_logo") or "default").encode()).hexdigest()[:8]
    data = {
        "name": APP_NAME, "short_name": APP_NAME, "id": "/", "start_url": "/", "scope": "/",
        "display": "standalone", "orientation": "portrait", "background_color": "#111111", "theme_color": "#111111",
        "description": "AD FASHION HIJABS AND MORE - hijabs, jilbabs, textiles and more.",
        "icons": [
            {"src": f"/icon-192.png?v={v}", "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": f"/icon-512.png?v={v}", "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": f"/icon-maskable-512.png?v={v}", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
    }
    return Response(json.dumps(data), mimetype="application/manifest+json")


@bp.get("/notifications")
@login_required
def notifications():
    uid = current_user()["id"]
    rows = db().execute("SELECT * FROM notifications WHERE user_id=? ORDER BY id DESC LIMIT 100", (uid,)).fetchall()
    unread_ids = [r["id"] for r in rows if not r["is_read"]]
    resp = page("Notifications", """
<div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:10px"><h2 style="margin:0">Notifications</h2>
{% if rows %}<form method="post" action="{{ url_for('web.notifications_clear') }}"><input type="hidden" name="csrf" value="{{ csrf }}"><button class="btn sm">Clear all</button></form>{% endif %}</div>
{% for n in rows %}<a class="card" href="{{ url_for('web.notification_open', nid=n['id']) }}" style="display:block;padding:12px 14px;margin-bottom:8px;text-decoration:none;color:inherit;{{ 'border-left:4px solid var(--gold);' if not n['is_read'] }}">
<div style="font-weight:{{ 600 if not n['is_read'] else 500 }}">{{ n['title'] }}</div>
{% if n['body'] %}<div class="mut small" style="margin-top:2px">{{ n['body'] }}</div>{% endif %}
<div class="mut small" style="margin-top:4px;font-size:11px">{{ n['created_at'] }}</div></a>
{% else %}<div class="card" style="padding:28px;text-align:center"><div style="font-size:34px">🔔</div><p class="mut">No notifications yet. Order updates, offers and news will appear here.</p></div>{% endfor %}""",
        tab="", rows=rows)
    if unread_ids:      # opening the list marks everything as seen
        q = ",".join("?" * len(unread_ids))
        db().execute(f"UPDATE notifications SET is_read=1 WHERE id IN ({q})", unread_ids)
        db().commit()
    return resp


@bp.get("/notifications/<int:nid>")
@login_required
def notification_open(nid):
    uid = current_user()["id"]
    r = db().execute("SELECT * FROM notifications WHERE id=? AND user_id=?", (nid, uid)).fetchone()
    if not r:
        abort(404)
    db().execute("UPDATE notifications SET is_read=1 WHERE id=?", (nid,))
    db().commit()
    dest = r["url"] or "/"
    return redirect(dest if dest.startswith("/") and not dest.startswith("//") else "/")


@bp.post("/notifications/clear")
@login_required
def notifications_clear():
    db().execute("DELETE FROM notifications WHERE user_id=?", (current_user()["id"],))
    db().commit()
    return redirect(url_for("web.notifications"))


# ------------------------------------------------------------------ QR code for the app (logo in the middle)
_qr_cache = {}


def _app_url():
    return (os.environ.get("SITE_URL") or request.host_url).rstrip("/") + "/"


def _logo_image():
    from PIL import Image
    fid = setting("web_logo")
    path = fetch_file(fid) if fid else None
    try:
        return Image.open(path) if path else Image.open(io.BytesIO(_default_logo_png(256)))
    except Exception:
        return None


def _font(size, bold=True):
    from PIL import ImageFont
    names = ([_embedded_font_path(bold)] if _embedded_font_path(bold) else []) + (
        ["DejaVuSans-Bold.ttf", "LiberationSans-Bold.ttf", "Arial Bold.ttf"] if bold
        else ["DejaVuSans.ttf", "LiberationSans-Regular.ttf", "Arial.ttf"])
    for n in names:
        try:
            return ImageFont.truetype(n, size)
        except Exception:
            pass
    try:
        return ImageFont.load_default(size=size)
    except Exception:
        return ImageFont.load_default()


def _poster(url, logo):
    from PIL import Image, ImageDraw
    W, H = 1080, 1560
    gold, soft = (214, 168, 64), (235, 215, 160)
    im = Image.new("RGB", (W, H), (14, 14, 14))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle([28, 28, W - 29, H - 29], radius=36, outline=gold, width=4)

    def centred(text, y, font, fill):
        w = d.textlength(text, font=font)
        d.text(((W - w) / 2, y), text, font=font, fill=fill)
    if logo is not None:
        side = min(logo.size)
        w, h = logo.size
        em = logo.convert("RGB").crop(((w - side) // 2, (h - side) // 2, (w + side) // 2, (h + side) // 2)).resize((230, 230))
        mask = Image.new("L", (920, 920), 0)
        ImageDraw.Draw(mask).ellipse([0, 0, 919, 919], fill=255)
        im.paste(em, ((W - 230) // 2, 90), mask.resize((230, 230), Image.LANCZOS))
    centred("AD FASHION SHOP", 350, _font(78), gold)
    centred("Scan to open our app", 450, _font(46, False), (255, 255, 255))
    qr = qr_image(url, logo=logo, scale=14, border=2).resize((760, 760), Image.LANCZOS)
    d.rounded_rectangle([140, 540, W - 141, 540 + 800], radius=40, fill="white")
    im.paste(qr, ((W - 760) // 2, 560))
    centred("Hijabs  |  Jilbabs  |  Textiles & more", 1370, _font(36), soft)
    centred("Android: open the link in Chrome > menu > Install app", 1428, _font(27, False), (190, 190, 190))
    centred("iPhone: open in Safari > Share > Add to Home Screen", 1468, _font(27, False), (190, 190, 190))
    return im


def _png(im, name, dl):
    buf = io.BytesIO()
    im.save(buf, "PNG")
    r = Response(buf.getvalue(), mimetype="image/png", headers={"Cache-Control": "public, max-age=300"})
    if dl:
        r.headers["Content-Disposition"] = f'attachment; filename="{name}"'
    return r


@bp.get("/qr.png")
def qr_png():
    url = _app_url()
    key = ("qr", url, setting("web_logo"))
    if key not in _qr_cache:
        _qr_cache.clear()
        _qr_cache[key] = qr_image(url, logo=_logo_image(), scale=16, border=4)
    return _png(_qr_cache[key], "AD-FASHION-SHOP-QR.png", request.args.get("dl"))


@bp.get("/qr-card.png")
def qr_card():
    url = _app_url()
    key = ("card", url, setting("web_logo"))
    if key not in _qr_cache:
        _qr_cache.clear()
        _qr_cache[key] = _poster(url, _logo_image())
    return _png(_qr_cache[key], "AD-FASHION-SHOP-poster.png", request.args.get("dl"))


@bp.get("/qr")
def qr_page():
    return page("Share the app", """
<h2>Share the app</h2><p class="mut small" style="margin-top:0">Anyone who scans this code with their phone camera opens AD FASHION SHOP straight away.</p>
<div class="card" style="padding:14px;text-align:center"><img src="{{ url_for('web.qr_card') }}?v={{ v }}" alt="QR code poster" style="width:100%;max-width:360px;border-radius:12px">
<div class="row" style="justify-content:center;margin-top:12px">
<a class="btn gold sm" href="{{ url_for('web.qr_card', dl=1) }}">⬇ Download poster</a>
<a class="btn alt sm" href="{{ url_for('web.qr_png', dl=1) }}">⬇ QR code only</a></div>
<p class="mut small" style="margin:.8em 0 0;word-break:break-all">{{ link }}</p></div>
<p class="mut small">Print the poster and put it in your shop, or share the picture on WhatsApp status and Instagram.</p>""",
                tab="user", link=_app_url(), v=hashlib.sha256((setting("web_logo") or "d").encode()).hexdigest()[:6])


@bp.get("/push/key")
def push_key():
    c = sqlite3.connect(CFG["DB"])
    try:
        return {"key": vapid_keys(c)[1]}
    finally:
        c.close()


@bp.post("/push/subscribe")
def push_subscribe():
    d = request.get_json(silent=True) or {}
    k = d.get("keys") or {}
    ep, p256, auth = d.get("endpoint", ""), k.get("p256dh", ""), k.get("auth", "")
    if not (ep.startswith("https://") and p256 and auth):
        abort(400)
    db().execute("INSERT INTO push_subs(user_id,endpoint,p256dh,auth) VALUES(?,?,?,?) "
                 "ON CONFLICT(endpoint) DO UPDATE SET user_id=excluded.user_id,p256dh=excluded.p256dh,auth=excluded.auth",
                 (current_user()["id"], ep, p256, auth))
    db().commit()
    return {"ok": True}


@bp.post("/push/unsubscribe")
def push_unsubscribe():
    d = request.get_json(silent=True) or {}
    db().execute("DELETE FROM push_subs WHERE endpoint=?", (d.get("endpoint", ""),))
    db().commit()
    return {"ok": True}


@bp.get("/sw.js")
def service_worker():
    js = r"""
const PAGES='ad-pages-v1',IMGS='ad-img-v1',META='ad-meta-v1';
self.addEventListener('install',e=>{self.skipWaiting();});
self.addEventListener('activate',e=>{e.waitUntil((async()=>{
  for(const k of await caches.keys()){if(![PAGES,IMGS,META].includes(k))await caches.delete(k);}
  await self.clients.claim();})());});
self.addEventListener('push',e=>{
  let d={};try{d=e.data.json();}catch(_){d={title:'AD FASHION SHOP',body:e.data?e.data.text():''};}
  e.waitUntil(self.registration.showNotification(d.title||'AD FASHION SHOP',{body:d.body||'',icon:'/icon-192.png',badge:'/icon-192.png',tag:d.tag||undefined,renotify:!!d.tag,data:{url:d.url||'/'}}));
});
self.addEventListener('notificationclick',e=>{
  e.notification.close();const u=(e.notification.data&&e.notification.data.url)||'/';
  e.waitUntil(clients.matchAll({type:'window',includeUncontrolled:true}).then(l=>{for(const c of l){if('focus' in c){c.navigate(u);return c.focus();}}return clients.openWindow(u);}));
});
function keyOf(url){let p=url.pathname,s='';const c=url.searchParams.get('c'),sub=url.searchParams.get('s');
  if(p==='/shop'&&c){s='?c='+encodeURIComponent(c)+(sub?'&s='+encodeURIComponent(sub):'');}return p+s;}
function cacheablePage(url){const p=url.pathname;if(p==='/shop')return !url.searchParams.get('q');
  return p==='/'||p==='/new'||p==='/packages'||p==='/offline'||/^\/p\/[^\/]+$/.test(p)||/^\/package\/[^\/]+$/.test(p);}
async function flagOffline(r){const t=await r.text();
  return new Response(t.replace('<head>','<head><script>window.__OFFLINE=1;</script>'),{status:200,headers:{'Content-Type':'text/html; charset=utf-8'}});}
async function storeIfCustomer(cache,key,r){
  try{if(!(r.ok&&!r.redirected))return false;if(!(r.headers.get('content-type')||'').includes('text/html'))return false;
    const t=await r.clone().text();if(key!=='/offline'&&t.indexOf('name="ad-user"')<0)return false;await cache.put(key,r.clone());return true;}catch(_){return false;}}
async function pageNav(req){
  const url=new URL(req.url),cache=await caches.open(PAGES),ok=cacheablePage(url),key=keyOf(url);
  const have=ok?await cache.match(key):null;
  try{
    const net=fetch(req);
    const r=have?await Promise.race([net,new Promise((_,j)=>setTimeout(j,6000))]):await net;
    if(ok)storeIfCustomer(cache,key,r.clone());
    return r;
  }catch(err){
    if(have)return flagOffline(have);
    const o=await cache.match('/offline');if(o)return flagOffline(o);
    return new Response('You are offline. Please call us to order.',{status:503,headers:{'Content-Type':'text/plain'}});
  }
}
async function cacheFirst(req){const c=await caches.open(IMGS);const m=await c.match(req);if(m)return m;
  const r=await fetch(req);if(r.ok)c.put(req,r.clone());return r;}
async function staleRevalidate(req){const c=await caches.open(IMGS);const m=await c.match(req);
  const n=fetch(req).then(r=>{if(r.ok)c.put(req,r.clone());return r;}).catch(()=>null);
  return m||(await n)||new Response('',{status:504});}
async function netThenCache(req){const c=await caches.open(IMGS);
  try{const r=await fetch(req);if(r.ok)c.put(req,r.clone());return r;}catch(_){const m=await c.match(req);return m||new Response('',{status:504});}}
self.addEventListener('fetch',e=>{
  const req=e.request;if(req.method!=='GET')return;
  const url=new URL(req.url);if(url.origin!==location.origin)return;
  const p=url.pathname,nav=req.mode==='navigate'||(req.headers.get('accept')||'').includes('text/html');
  if(p.startsWith('/img/')||/^\/package\/[^\/]+\/cover\.jpg$/.test(p)){e.respondWith(cacheFirst(req));return;}
  if(p.startsWith('/brand/')||p.startsWith('/icon')){e.respondWith(staleRevalidate(req));return;}
  if(p==='/sw.js'||p==='/offline/manifest.json'||p.startsWith('/push')||p.startsWith('/transfer')||p.startsWith('/pub'))return;
  if(nav){
    if(p.startsWith('/admin')){e.respondWith(fetch(req).catch(async()=>{const c=await caches.open(PAGES);const o=await c.match('/offline');return o?flagOffline(o):new Response('You are offline.',{status:503});}));return;}
    e.respondWith(pageNav(req));return;}
  if(p==='/offline.js'||p==='/manifest.webmanifest'){e.respondWith(netThenCache(req));return;}
});
let syncing=false;
async function say(msg){for(const c of await self.clients.matchAll({includeUncontrolled:true}))c.postMessage(msg);}
async function usageOk(){try{const s=await navigator.storage.estimate();return !(s.quota&&s.usage>Math.min(s.quota*0.6,220*1024*1024));}catch(_){return true;}}
async function syncAll(m){
  if(syncing)return;syncing=true;let failed=0,full=false,login=false;
  try{
    const pc=await caches.open(PAGES),ic=await caches.open(IMGS),mc=await caches.open(META);
    let hashes={};try{hashes=await (await mc.match('/__hashes')).json();}catch(_){}
    const work=[];
    for(const u of m.static||[]){if(!(await (u.startsWith('/offline')&&u!=='/offline.js'?pc:ic).match(u)))work.push({t:u==='/offline'?'page':'img',u:u,h:''});}
    for(const pg of m.pages){const have=await pc.match(pg.u);if(!have||hashes[pg.u]!==pg.h)work.push({t:'page',u:pg.u,h:pg.h});}
    for(const u of m.images){if(!(await ic.match(u)))work.push({t:'img',u:u});}
    const total=work.length;let done=0,idx=0,seen=0;
    async function one(w){
      try{
        const r=await fetch(w.u,{credentials:'same-origin'});
        if(w.t==='page'){
          if(r.redirected){login=true;return;}
          if(r.status===404)return;
          if(!r.ok){failed++;return;}
          if(!(await storeIfCustomer(pc,w.u,r))){if(w.u==='/offline')failed++;else login=true;return;}
          hashes[w.u]=w.h;
        }else{if(r.ok)await ic.put(w.u,r);else if(r.status!==404)failed++;}
      }catch(_){failed++;}
    }
    async function worker(){while(idx<work.length&&!login&&!full){const w=work[idx++];
      if(w.t==='img'&&(++seen%8===0)&&!(await usageOk())){full=true;break;}
      await one(w);done++;if(done%3===0||done===total)say({type:'progress',done:done,total:total});}}
    await Promise.all([worker(),worker()]);
    if(!login){
      const keep=new Set(m.pages.map(p=>p.u));
      for(const rq of await pc.keys()){const u=new URL(rq.url),k=u.pathname+u.search;if((/^\/p\//.test(k)||/^\/package\//.test(k))&&!keep.has(k))await pc.delete(rq);}
    }
    await mc.put('/__hashes',new Response(JSON.stringify(hashes)));
  }catch(e){failed++;}
  finally{syncing=false;}
  say({type:'done',rev:m.rev,failed:failed,full:full,login:login,at:Date.now()});
}
self.addEventListener('message',e=>{const d=e.data||{};if(d.type==='sync'&&d.manifest)e.waitUntil(syncAll(d.manifest));});
"""
    r = Response(js, mimetype="application/javascript")
    r.headers["Service-Worker-Allowed"] = "/"
    r.headers["Cache-Control"] = "no-cache"
    return r


@bp.get("/health")
def health():
    return {"status": "ok", "service": CFG.get("NAME"), "web": True}


@bp.get("/robots.txt")
def robots():
    return Response("User-agent: *\nDisallow: /\n", mimetype="text/plain")


# ================================================================== welcome / auth
WELCOME = """
<div class="welcome"><div class="fl">
<img src="/brand/flyer" alt="AD FASHION HIJABS AND MORE" onerror="this.style.display='none';document.getElementById('fb').style.display='block'">
<div id="fb" style="display:none;text-align:center"><img src="/brand/logo" style="width:150px;height:150px;border-radius:50%;border:2px solid #d8aa4a;object-fit:cover" alt="">
<h1 style="color:#e6c36b;margin-top:16px;letter-spacing:1px">AD FASHION HIJABS AND MORE</h1><p style="opacity:.8">{{ cfg.TAGLINE }}</p></div>
</div>
<div class="acts"><a class="btn gold block" href="{{ url_for('web.register_page') }}">Create account</a>
<a class="btn alt block" href="{{ url_for('web.login') }}">Log in</a>
<p class="small" style="text-align:center;opacity:.6;margin:4px 0 0">Create an account to start shopping</p></div></div>"""

AUTH_FORM = """<div style="max-width:420px;margin:0 auto;padding:10px 0">
<div style="text-align:center;margin:10px 0 18px"><img src="/brand/logo" style="width:86px;height:86px;border-radius:50%;border:2px solid var(--gold);object-fit:cover" alt="">
<h2 style="margin-top:10px">{{ heading }}</h2><p class="mut small">{{ sub }}</p></div>
<form method="post" class="card" style="padding:16px"><input type="hidden" name="csrf" value="{{ csrf }}">
{% if register %}<label class="l">Full name</label><input name="name" required autocomplete="name">{% endif %}
{% if register %}<label class="l">Email</label><input type="email" name="email" required autocomplete="email" autocapitalize="off">
<label class="l">Phone number</label><input type="tel" name="phone" required inputmode="tel" autocomplete="tel" placeholder="e.g. 08012345678">
{% else %}<label class="l">Email or phone number</label><input type="text" name="email" required autocomplete="username" autocapitalize="off">{% endif %}
<label class="l">Password</label><input type="password" name="password" required minlength="6" autocomplete="{{ 'new-password' if register else 'current-password' }}">
<p><button class="btn gold block">{{ button }}</button></p></form>
{% if gid %}<div style="display:flex;align-items:center;gap:10px;margin:14px 0"><hr style="flex:1;border:0;border-top:1px solid #ddd"><span class="mut small">or</span><hr style="flex:1;border:0;border-top:1px solid #ddd"></div>
<div id="gbtn" style="display:flex;justify-content:center;min-height:44px"></div><div id="gerr" class="small" style="color:#b00020;text-align:center"></div>
<script src="https://accounts.google.com/gsi/client" async defer></script>
<script>
window.addEventListener('load',function(){var t=setInterval(function(){if(!window.google||!google.accounts)return;clearInterval(t);
google.accounts.id.initialize({client_id:'{{ gid }}',callback:function(r){
 fetch('/auth/google',{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json','X-CSRF':'{{ csrf }}'},body:JSON.stringify({credential:r.credential})})
 .then(function(x){return x.json()}).then(function(d){if(d.ok){location.href=d.next||'/';}else{document.getElementById('gerr').textContent=d.error||'Google sign-in failed.';}})
 .catch(function(){document.getElementById('gerr').textContent='Google sign-in failed. Check your connection.';});}});
google.accounts.id.renderButton(document.getElementById('gbtn'),{theme:'outline',size:'large',text:'continue_with',shape:'pill',width:300});},200);});
</script>{% endif %}
<p style="text-align:center">{{ switch|safe }}</p></div>"""


@bp.route("/", methods=["GET"])
def home():
    u = current_user()
    if not u:
        return page("Welcome", WELCOME)
    d = db()
    new = new_arrivals(10)
    tiles = []
    for k, label in cats().items():
        r = d.execute("SELECT photo_file_id FROM products WHERE category=? AND active=1 AND photo_file_id!='' LIMIT 1", (k,)).fetchone()
        tiles.append({"key": k, "label": label, "img": r["photo_file_id"] if r else ""})
    latest = d.execute("SELECT * FROM news_posts ORDER BY pinned DESC, id DESC LIMIT 2").fetchall()
    return page("Home", PKG_CARD + """
{% if pct %}<div class="promo">🎉 {{ pct }}% OFF everything — applied automatically at checkout!</div>{% endif %}
<h2>Assalamu alaikum, {{ user['name'].split()[0] }} 👋</h2><p class="mut" style="margin-top:0">What would you like to wear today?</p>
{% if flyer %}<img class="flyer" src="/brand/flyer" alt="" onerror="this.remove()">{% endif %}
<div class="grid" style="grid-template-columns:repeat(2,1fr)">{% for t in tiles %}<a class="tile" href="{{ url_for('web.shop', c=t.key) }}">
{% if t.img %}<img src="{{ url_for('web.img', fid=t.img) }}" alt="">{% endif %}<span>{{ t.label }}</span></a>{% endfor %}</div>
{% if pkgs %}<div class="sec"><h3>📦 Packages</h3><a href="{{ url_for('web.packages_page') }}">See all</a></div>
<div class="hscroll">{% for k in pkgs %}{{ kcard(k) }}{% endfor %}</div>{% endif %}
{% if new %}<div class="sec"><h3>New arrivals</h3><a href="{{ url_for('web.new_arrivals_page') }}">See all</a></div>
<div class="hscroll">{% for p in new %}{{ pcard(p) }}{% endfor %}</div>{% endif %}
{% if latest %}<div class="sec"><h3>Latest news</h3><a href="{{ url_for('web.news') }}">All news</a></div>
{% for n in latest %}<a class="card" href="{{ url_for('web.news_post', nid=n['id']) }}#p" style="display:block;padding:14px;margin-bottom:10px;text-decoration:none">
<span class="tag {{ 'g' if n['kind']=='giveaway' }}">{{ n['kind']|title }}</span><h3>{{ n['title'] }}</h3>
<p class="mut small" style="margin:.2em 0">{{ n['body'][:110] }}{% if n['body']|length>110 %}…{% endif %}</p></a>{% endfor %}{% endif %}
<p><a class="btn wa block" href="https://wa.me/{{ cfg.WHATSAPP }}">{{ icon('chat') }} Chat with us on WhatsApp</a></p>
""", tab="home", pct=discount_pct(), tiles=tiles, new=new, pkgs=pkg_cards()[:8], latest=latest, flyer=bool(setting("web_flyer")))


def _announce_signup(name, email, phone=""):
    total = db().execute("SELECT COUNT(*) FROM web_users").fetchone()[0]
    tg_notify(f"🆕 New app sign-up\n👤 {name}\n📧 {email}\n📞 {phone or '(phone pending)'}\nTotal app customers: {total}")
    push_admins("🆕 New sign-up", f"{name} ({phone or email}) just joined. Total customers: {total}", "/admin/customers", tag="signup")


def _verify_google(credential):
    """Ask Google to check the sign-in token. Returns its claims, or None if invalid for this app."""
    cid = os.environ.get("GOOGLE_CLIENT_ID", "").strip()
    if not cid or not credential:
        return None
    try:
        raw = urllib.request.urlopen("https://oauth2.googleapis.com/tokeninfo?id_token=" + urllib.parse.quote(credential), timeout=10).read()
        d = json.loads(raw)
    except Exception:
        return None
    ok = (d.get("aud") == cid and d.get("iss") in ("accounts.google.com", "https://accounts.google.com")
          and str(d.get("email_verified")).lower() == "true" and int(d.get("exp", 0)) > time.time() and d.get("email"))
    return d if ok else None


@bp.post("/auth/google")
def google_auth():
    d = request.get_json(silent=True) or {}
    info = _verify_google(d.get("credential", ""))
    if not info:
        return {"ok": False, "error": "Google sign-in could not be verified. Please try again."}, 400
    email = info["email"].strip().lower()
    u = db().execute("SELECT * FROM web_users WHERE email=?", (email,)).fetchone()
    if u:
        uid = u["id"]
    else:
        name = (info.get("name") or email.split("@")[0])[:80]
        cur = db().execute("INSERT INTO web_users(email,name,phone,password_hash) VALUES(?,?,?,?)",
                           (email, name, "", generate_password_hash(secrets.token_urlsafe(24))))
        db().commit()
        uid = cur.lastrowid
        _announce_signup(name, email)
    start_session(uid, session.get("cart"))
    return {"ok": True, "next": url_for("web.home")}


@bp.route("/register", methods=["GET", "POST"])
def register_page():
    if current_user():
        return redirect(url_for("web.home"))
    if request.method == "POST":
        name = request.form.get("name", "").strip()[:80]
        email = request.form.get("email", "").strip().lower()[:120]
        pw = request.form.get("password", "")
        phone = norm_phone(request.form.get("phone", ""))
        if not name or not EMAIL_RE.match(email) or len(pw) < 6:
            flash("Enter your name, a valid email and a password of 6+ characters.")
        elif not phone:
            flash("Please enter a valid phone number.")
        elif db().execute("SELECT 1 FROM web_users WHERE email=?", (email,)).fetchone():
            flash("That email already has an account. Please log in.")
        elif db().execute("SELECT 1 FROM web_users WHERE phone=?", (phone,)).fetchone():
            flash("That phone number already has an account. Please log in.")
        else:
            cur = db().execute("INSERT INTO web_users(email,name,phone,password_hash) VALUES(?,?,?,?)",
                               (email, name, phone, generate_password_hash(pw)))
            db().commit()
            start_session(cur.lastrowid)
            _announce_signup(name, email, phone)
            flash("Welcome to AD FASHION SHOP! You've earned 10 style points.")
            return redirect(url_for("web.home"))
    return page("Create account", AUTH_FORM, register=True, gid=os.environ.get("GOOGLE_CLIENT_ID", "").strip(), heading="Create your account",
                sub="Create your account with your email, phone number and a password.", button="Create account",
                switch=Markup('Already have an account? <a href="%s"><b>Log in</b></a>' % url_for("web.login")))


@bp.route("/login", methods=["GET", "POST"])
def login():
    if current_user():
        return redirect(url_for("web.home"))
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        ip = request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0]
        hits = [t for t in _login_attempts.get(ip, []) if time.time() - t < 600]
        if len(hits) >= 10:
            flash("Too many attempts. Try again in a few minutes.")
        else:
            if "@" in email:
                u = db().execute("SELECT * FROM web_users WHERE email=?", (email,)).fetchone()
            else:
                ph = norm_phone(email)
                u = db().execute("SELECT * FROM web_users WHERE phone=?", (ph,)).fetchone() if ph else None
            if u and check_password_hash(u["password_hash"], request.form.get("password", "")):
                start_session(u["id"], session.get("cart"))
                return redirect(safe_next(url_for("web.home")))
            _login_attempts[ip] = hits + [time.time()]
            flash("Wrong email/phone or password.")
    return page("Log in", AUTH_FORM, register=False, gid=os.environ.get("GOOGLE_CLIENT_ID", "").strip(), heading="Welcome back", sub="Log in to continue shopping.",
                button="Log in", switch=Markup('New here? <a href="%s"><b>Create an account</b></a>' % url_for("web.register_page")))


@bp.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("web.home"))


# ================================================================== shop
@bp.get("/new")
def new_arrivals_page():
    items = new_arrivals()
    return page("New arrivals", """
<h2>New arrivals</h2><p class="mut small" style="margin-top:0">Everything added in the last 30 days, newest first.</p>
{% if not items %}<div class="card" style="padding:28px;text-align:center"><div style="font-size:34px">✨</div><p class="mut">No new products right now. Check the full shop.</p><a class="btn gold" href="{{ url_for('web.shop') }}">Browse the shop</a></div>{% endif %}
<div class="grid">{% for p in items %}{{ pcard(p) }}{% endfor %}</div>
{% if items %}<p style="text-align:center;margin-top:14px"><a class="btn sm" href="{{ url_for('web.shop') }}">Browse the full shop</a></p>{% endif %}""", tab="shop", items=items)


@bp.get("/shop")
def shop():
    c, q = request.args.get("c"), (request.args.get("q") or "").strip()
    subs = CFG.get("SUBCATEGORIES", {}).get(c, []) if c in cats() else []
    sub = request.args.get("s") if request.args.get("s") in [k for k, _ in subs] else None
    items = products(c if c in cats() else None, q or None, sub)
    return page("Shop", """
<form method="get" class="row" style="flex-wrap:nowrap"><input name="q" value="{{ q }}" placeholder="Search hijabs, jilbabs, fabrics…" style="flex:1"><button class="btn sm">Search</button></form>
<div class="pills" style="margin-top:12px"><a class="pill {{ 'on' if not c }}" href="{{ url_for('web.shop') }}">All</a><a class="pill" href="{{ url_for('web.packages_page') }}">📦 Packages</a>
{% for k,v in cats.items() %}<a class="pill {{ 'on' if c==k }}" href="{{ url_for('web.shop', c=k) }}">{{ v }}</a>{% endfor %}</div>
{% if subs %}<div class="pills">{% for k,lab in subs %}<a class="pill {{ 'on' if sub==k }}" href="{{ url_for('web.shop', c=c, s=k) }}">{{ clean(lab) }}</a>{% endfor %}</div>{% endif %}
{% if not items %}<p class="mut">Nothing found.</p>{% endif %}
<div class="grid">{% for p in items %}{{ pcard(p) }}{% endfor %}</div>""",
                tab="shop", items=items, cats=cats(), c=c, q=q, subs=subs, sub=sub, clean=clean_label)


def share_text(p):
    """The words that travel with the picture on WhatsApp: name, every price, a short description, the link."""
    lines = [f"*{p['name']}*"]
    if p["sold_out"]:
        lines.append("🚫 Sold out for now")
    pr = fabric_prices(p["id"])
    if pr:
        lines += [f"• {FABRIC_NAME[k]}: {money(v)}" for k, v in pr.items()]
    elif p["price"]:
        lines.append(f"Price: {money(p['price'])}")
    else:
        lines.append("Price on request")
    if p["description"]:
        lines.append((p["description"] or "").strip()[:160])
    if p["variety"]:
        lines.append(f"🎨 {p['variety']}"[:100])
    lines.append(f"🛍️ Order here: {url_for('web.product', pid=p['id'], _external=True)}")
    lines.append(f"— {APP_NAME}")
    return "\n".join(lines)


_GEN_CACHE = {}


def _gen_cached(key, build):
    """Keep the last few share pictures in memory only (never on disk), so a second tap is instant."""
    v = _GEN_CACHE.get(key)
    if v is None:
        v = build()
        while len(_GEN_CACHE) >= 24:
            _GEN_CACHE.pop(next(iter(_GEN_CACHE)))
        _GEN_CACHE[key] = v
    return v


SHARE_MAX_PHOTOS = 6                                   # the card + up to 5 more pictures per share


def share_more(pid):
    """Comma-separated links to the other gallery pictures (made on the spot, nothing is stored)."""
    try:
        n = len([x for x in product_photos(pid) if not x["sold_out"]])
    except Exception:
        return ""
    return ",".join(url_for("web.product_share_photo", pid=pid, i=i) for i in range(1, min(n, SHARE_MAX_PHOTOS)))


@bp.get("/p/<pid>/share/<int:i>.jpg")
def product_share_photo(pid, i):
    """One gallery picture with the shop logo, ready to share (the first picture is in the card)."""
    p = db().execute("SELECT * FROM products WHERE id=? AND active=1", (pid,)).fetchone()
    if not p:
        abort(404)
    ph = product_photos(pid)
    ph = [x for x in ph if not x["sold_out"]] or ph
    if i < 0 or i >= len(ph):
        abort(404)
    def build():
        path = fetch_file(ph[i]["file_id"])
        if not path:
            return None
        from PIL import Image
        emblem = _brand_logo_small()
        buf = io.BytesIO()
        brand_frame(Image.open(path).convert("RGB"), emblem).save(buf, "JPEG", quality=88)
        return buf.getvalue()
    data = _gen_cached(("sp", pid, ph[i]["file_id"], setting("web_logo")), build)
    if not data:
        _GEN_CACHE.pop(("sp", pid, ph[i]["file_id"], setting("web_logo")), None)
        abort(404)
    return Response(data, mimetype="image/jpeg", headers={"Cache-Control": "no-cache"})


@bp.get("/p/<pid>/card.jpg")
def product_card(pid):
    """A ready-to-share picture: the product photo with its name and prices underneath."""
    p = db().execute("SELECT * FROM products WHERE id=? AND active=1", (pid,)).fetchone()
    if not p:
        abort(404)
    from PIL import Image, ImageDraw
    ph = product_photos(pid)
    ph = [x for x in ph if not x["sold_out"]] or ph
    ckey = ("card", pid, p["name"], p["price"], p["sold_out"], tuple(fabric_prices(pid).items()), tuple(x["file_id"] for x in ph), setting("web_logo"))
    hit = _GEN_CACHE.get(ckey)
    if hit:
        return Response(hit, mimetype="image/jpeg", headers={"Cache-Control": "no-cache"})
    path = fetch_file(ph[0]["file_id"]) if ph else None
    W = 1080
    try:
        pic = Image.open(path).convert("RGB")
    except Exception:
        pic = Image.new("RGB", (W, W), (240, 236, 228))
    emblem = _brand_logo_small()
    pic = place_round_logo(pic, _BRAND_LOGO.get("big"))          # round logo on the picture itself (only where there is calm space)
    sc = min(W / pic.size[0], 1350 / pic.size[1])
    pic = pic.resize((max(1, int(pic.size[0] * sc)), max(1, int(pic.size[1] * sc))))
    rows = [(FABRIC_NAME[k].replace(" Fabric", ""), money(v)) for k, v in fabric_prices(pid).items()]
    if not rows:
        rows = [("", money(p["price"]))]
    fn, fl, fa = _font(50), _font(40, bold=False), _font(44)
    foot = 40 + 70 + len(rows) * 62 + 30 + 118 + 24
    im = Image.new("RGB", (W, pic.size[1] + foot), (255, 255, 255))
    im.paste(pic, ((W - pic.size[0]) // 2, 0))
    d = ImageDraw.Draw(im)
    y0 = pic.size[1]
    d.rectangle((0, y0, W, y0 + foot), fill=(17, 17, 17))
    d.rectangle((0, y0, W, y0 + 8), fill=(201, 162, 75))
    y = y0 + 34
    name = p["name"]
    while d.textlength(name, font=fn) > W - 80 and len(name) > 6:
        name = name[:-2]
    d.text((40, y), name + ("…" if name != p["name"] else ""), font=fn, fill=(255, 255, 255))
    y += 80
    for lab, amt in rows:
        if lab:
            d.text((40, y), lab, font=fl, fill=(230, 230, 230))
            d.text((W - 40 - d.textlength(amt, font=fa), y - 3), amt, font=fa, fill=(230, 195, 107))
        else:
            d.text((40, y - 3), amt, font=fa, fill=(230, 195, 107))
        y += 62
    d.line([(40, y + 12), (W - 40, y + 12)], fill=(201, 162, 75), width=2)
    bx = 40
    if emblem is not None:                                         # brand strip: logo + shop name, as on Facebook and Instagram posts
        im.paste(emblem.convert("RGB"), (bx, y + 30), emblem.split()[-1])
        bx += 104 + 24
    d.text((bx, y + 36), "AD FASHION SHOP", font=_font(44), fill=(214, 168, 64))
    d.text((bx, y + 92), "Modesty  •  Elegance  •  Quality", font=_font(26, bold=False), fill=(205, 205, 205))
    if p["sold_out"]:
        d.rounded_rectangle((W - 330, 24, W - 24, 100), radius=18, fill=(179, 38, 30))
        d.text((W - 305, 40), "SOLD OUT", font=_font(40), fill=(255, 255, 255))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=88)
    if path:
        _gen_cached(ckey, lambda: buf.getvalue())
    return Response(buf.getvalue(), mimetype="image/jpeg", headers={"Cache-Control": "no-cache"})


@bp.get("/p/<pid>")
def product(pid):
    p = db().execute("SELECT * FROM products WHERE id=? AND active=1", (pid,)).fetchone()
    if not p:
        abort(404)
    photos = product_photos(pid)
    is_color_cat = (p["category"] or "").lower() in color_categories()
    colors = db().execute("SELECT * FROM color_options WHERE active=1 ORDER BY id").fetchall() if is_color_cat else []
    fp = fabric_prices(pid) if is_color_cat else {k: v for k, v in fabric_prices(pid).items() if is_unit_key(k)}
    by_unit = bool(fp) and not is_color_cat
    u = current_user()
    wished = bool(db().execute("SELECT 1 FROM web_wishlist WHERE user_id=? AND product_id=?", (u["id"], pid)).fetchone())
    share_msg = share_text(p)
    return page(p["name"], """
<div class="two"><div>
<div class="gal" id="gal">{% for ph in photos %}<figure style="position:relative"><img src="{{ url_for('web.img', fid=ph.file_id) }}" alt="" {% if ph.sold_out %}style="opacity:.55"{% endif %}>
{% if ph.sold_out %}<span class="nb" style="background:#b3261e;color:#fff;left:10px;right:auto;top:10px">SOLD OUT</span>{% endif %}
{% if ph.label %}<figcaption>{{ ph.label }}{% if ph.sold_out %} · sold out{% endif %}</figcaption>{% endif %}</figure>{% else %}<figure><img alt=""></figure>{% endfor %}</div>
{% if photos|length>1 %}<div class="dots" id="dots">{% for ph in photos %}<i class="{{ 'on' if loop.first }}"></i>{% endfor %}</div>
<p class="mut small" style="text-align:center;margin:0">Swipe to see all {{ photos|length }} photos →</p>{% endif %}
</div><div>
<h1>{{ p['name'] }}</h1>
<div class="price" style="font-size:24px" id="price">{{ display_price(p) }}</div>
<p>{{ p['description'] or '' }}</p>
{% if p['variety'] %}<p><b>Variety:</b> {{ p['variety'] }}</p>{% endif %}
{% if p['features'] %}<p><b>Features:</b> {{ p['features'] }}</p>{% endif %}
<form method="post" action="{{ url_for('web.cart_add') }}">
<input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="pid" value="{{ p['id'] }}">
{% if fp %}<label class="l">{{ 'How do you want to buy?' if by_unit else 'Choose fabric' }}</label>
{% for k,v in fp.items() %}<label class="opt"><input type="radio" name="fabric" value="{{ k }}" required {{ 'checked' if loop.first }}><span class="grow"><b>{{ fabric_name[k] }}</b></span><span class="price">{{ money(v) }}</span></label>{% endfor %}{% endif %}
{% if colors %}<label class="l">Choose colour</label><div class="swatches">
{% for co in colors %}<label class="sw"><input type="radio" name="color" value="{{ co['id'] }}" {{ 'checked' if loop.first }}><img src="{{ url_for('web.img', fid=co['photo_file_id']) }}" alt="Colour {{ co['id'] }}"></label>{% endfor %}</div>{% endif %}
<label class="l" id="qlab">{{ 'How many?' if by_unit else 'Quantity' }}</label>
<div class="qty"><button type="button" onclick="st(-1)">−</button><input type="number" name="qty" id="qty" value="1" min="{{ 0.25 if by_unit else 1 }}" max="500" step="{{ 0.25 if by_unit else 1 }}" inputmode="{{ 'decimal' if by_unit else 'numeric' }}" oninput="upd()"><button type="button" onclick="st(1)">+</button></div>
{% if by_unit %}<p class="mut small" style="margin:.4em 0 0">You can use decimals, for example 2.5.</p>{% endif %}
{% if p['sold_out'] %}<p class="tag bad" style="display:block;margin-top:14px;padding:10px;text-align:center"><b>Sold out for now</b> — save it and we will tell you when it is back in stock.</p>{% endif %}
<div class="row" style="margin-top:18px">{% if p['sold_out'] %}<button class="btn grow" type="button" disabled style="opacity:.5">Sold out</button>{% else %}<button class="btn gold grow">{{ icon('cart') }} Add to cart</button>{% endif %}
<button type="button" class="btn wa" data-card="{{ url_for('web.product_card', pid=p['id']) }}" data-more="{{ share_more(p['id']) }}" data-pre="{{ 1 if is_admin else 0 }}" data-text="{{ share_msg }}" data-cap="{{ url_for('web.admin_wa_caption', pid=p['id']) if is_admin else '' }}" onclick="shareCard(this)">Share</button></div></form>
<form method="post" action="{{ url_for('web.wish', pid=p['id']) }}" style="margin-top:10px"><input type="hidden" name="csrf" value="{{ csrf }}">
<button class="btn alt sm">{{ icon('heart') }} {{ 'Saved to wishlist' if wished else 'Save for later' }}</button></form>
</div></div>
<script>
var FP={{ fp|tojson }},BASE={{ p['price']|tojson }},UNIT={{ by_unit|tojson }},UW={{ unit_word|tojson }};
function upd(){var f=document.querySelector('input[name=fabric]:checked');var u=f?FP[f.value]:BASE;var q=parseFloat(document.getElementById('qty').value);if(!(q>0))q=UNIT?0.25:1;if(!UNIT)q=Math.max(1,Math.floor(q));
var el=document.getElementById('price');if(u==null){return}var w=(f&&UNIT)?UW[f.value]:'';
var t=Math.round(u*q);el.textContent='₦'+t.toLocaleString()+(UNIT?'  ('+q+' '+w+(q==1?'':'s')+' × ₦'+u.toLocaleString()+')':(q>1?'  (₦'+u.toLocaleString()+' each)':''));
var ql=document.getElementById('qlab');if(ql&&UNIT&&w)ql.textContent='How many '+w+'s?';}
function st(n){var i=document.getElementById('qty');if(UNIT){i.value=Math.min(500,Math.max(0.5,Math.round(((parseFloat(i.value)||1)+n*0.5)*4)/4));}else{i.value=Math.min(500,Math.max(1,(parseInt(i.value)||1)+n));}upd();}
document.querySelectorAll('input[name=fabric]').forEach(function(r){r.addEventListener('change',upd)});if(Object.keys(FP).length)upd();
var g=document.getElementById('gal'),ds=document.querySelectorAll('#dots i');
if(g&&ds.length){g.addEventListener('scroll',function(){var i=Math.round(g.scrollLeft/g.clientWidth);ds.forEach(function(d,k){d.className=k==i?'on':''})});}
</script>""", tab="shop", p=p, photos=photos, colors=colors, fp=fp, wished=wished, share_msg=share_msg, by_unit=by_unit)


@bp.post("/wish/<pid>")
def wish(pid):
    u = current_user()
    if db().execute("SELECT 1 FROM web_wishlist WHERE user_id=? AND product_id=?", (u["id"], pid)).fetchone():
        db().execute("DELETE FROM web_wishlist WHERE user_id=? AND product_id=?", (u["id"], pid))
    else:
        db().execute("INSERT INTO web_wishlist VALUES(?,?)", (u["id"], pid))
    db().commit()
    return redirect(url_for("web.product", pid=pid))


@bp.get("/wishlist")
def wishlist():
    rows = db().execute("""SELECT p.* FROM products p JOIN web_wishlist w ON w.product_id=p.id
                           WHERE w.user_id=? AND p.active=1""", (current_user()["id"],)).fetchall()
    return page("Wishlist", "<h2>My wishlist</h2>{% if not items %}<p class=mut>Nothing saved yet.</p>{% endif %}"
                "<div class=grid>{% for p in items %}{{ pcard(p) }}{% endfor %}</div>", tab="user", items=rows)


# ------------------------------------------------------------------ cart
@bp.post("/cart/add")
def cart_add():
    pid = request.form.get("pid", "")
    p = db().execute("SELECT * FROM products WHERE id=? AND active=1", (pid,)).fetchone()
    if not p:
        abort(404)
    if p["sold_out"]:
        flash("Sorry, this product is sold out for now. Save it and we will tell you when it is back.")
        return redirect(url_for("web.product", pid=pid))
    is_color_cat = (p["category"] or "").lower() in color_categories()
    unit_fp = {} if is_color_cat else {k: v for k, v in fabric_prices(pid).items() if is_unit_key(k)}
    fab, cid = None, None
    if unit_fp:
        fab = request.form.get("fabric")
        qty = parse_qty(request.form.get("qty"), decimal=True, lo=0.25)
        if fab not in unit_fp:
            flash("Please choose Per yard or Per trouser first.")
            return redirect(url_for("web.product", pid=pid))
        if qty is None:
            flash("Please enter how many (for example 2 or 2.5).")
            return redirect(url_for("web.product", pid=pid))
    else:
        qty = to_int(request.form.get("qty"), 1, 1, 500)
    if is_color_cat:
        fp = fabric_prices(pid)
        if fp:
            fab = request.form.get("fabric")
            if fab not in fp:
                flash("Please choose a fabric first.")
                return redirect(url_for("web.product", pid=pid))
        c = request.form.get("color", "")
        if c.isdigit() and db().execute("SELECT 1 FROM color_options WHERE id=? AND active=1", (c,)).fetchone():
            cid = int(c)
    key = make_key(pid, cid, fab)
    cart()[key] = min(500, cart().get(key, 0) + qty)
    session.modified = True
    flash(f"Added {p['name']} to your cart.")
    return redirect(url_for("web.cart_view"))


@bp.post("/cart/update")
def cart_update():
    key = request.form.get("key", "")
    if key in cart():
        if is_unit_key(parse_key(key)[2]):
            try:
                raw = float(str(request.form.get("qty", "1")).replace(",", "."))
            except ValueError:
                raw = 1
            qty = 0 if raw <= 0 else (parse_qty(raw, decimal=True, lo=0.25) or 0.25)
        else:
            qty = to_int(request.form.get("qty"), 1)
        if qty <= 0:
            cart().pop(key, None)
        else:
            cart()[key] = min(qty, 500)
    session.modified = True
    return redirect(url_for("web.cart_view"))


@bp.get("/cart")
def cart_view():
    items, total = cart_detail()
    off = pricing(total)[0]
    return page("Cart", """
<h2>Your cart</h2>{% if not items %}<div class="card" style="padding:30px;text-align:center"><p class="mut">Your cart is empty.</p>
<a class="btn gold" href="{{ url_for('web.shop') }}">Start shopping</a></div>{% else %}
{% for i in items %}{% if i.pkg %}<div class="card li" style="margin-bottom:10px"><img class="th" src="{{ url_for('web.package_cover', pid=i.pkg['id']) }}" alt="">
<div class="grow"><b>📦 {{ i.pkg['name'] }}</b>
{% for s in i.subs %}<div class="small mut">• {{ s.p['name'] }}{% if s.fab_name %} · {{ s.fab_name }}{% endif %}{% if s.qty!=1 %} × {{ fq(s.qty) }}{{ ' '~s.unit~'s' if s.unit }}{% endif %}{% if s.color %} · <img src="{{ url_for('web.img', fid=s.color['photo_file_id']) }}" style="width:16px;height:16px;border-radius:5px;object-fit:cover;vertical-align:middle"> #{{ s.color['id'] }}{% endif %}{% if s.gone %} <b style="color:#b3261e">sold out</b>{% endif %}</div>{% endfor %}
<div class="price">{{ money(i.line) }}</div>{% if i.qty>1 %}<div class="small mut">{{ i.qty }} × {{ money(i.one) }}</div>{% endif %}
<form method="post" action="{{ url_for('web.cart_update') }}" class="row" style="margin-top:6px;gap:6px"><input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="key" value="{{ i.key }}">
<div class="qty"><button name="qty" value="{{ i.qty-1 }}" style="width:36px;height:36px">−</button><input value="{{ i.qty }}" readonly style="width:48px"><button name="qty" value="{{ i.qty+1 }}" style="width:36px;height:36px">+</button></div>
<button name="qty" value="0" class="btn alt sm" style="padding:6px 10px" aria-label="Remove">{{ icon('trash') }}</button></form></div></div>
{% else %}<div class="card li" style="margin-bottom:10px">
{% if i.p['photo_file_id'] %}<img class="th" src="{{ url_for('web.img', fid=i.p['photo_file_id']) }}" alt="">{% endif %}
<div class="grow"><b>{{ i.p['name'] }}</b>
{% if i.fab_name %}<div class="small"><span class="tag">{{ i.fab_name }}</span></div>{% endif %}
{% if i.color %}<div class="small mut"><img src="{{ url_for('web.img', fid=i.color['photo_file_id']) }}" style="width:22px;height:22px;border-radius:6px;object-fit:cover;vertical-align:middle"> Colour #{{ i.color['id'] }}</div>{% endif %}
<div class="price">{{ money(i.line) }}</div>
{% if i.unit %}<div class="small mut">{{ fq(i.qty) }} {{ i.unit }}{{ '' if i.qty==1 else 's' }} × {{ money(i.price) }}</div>{% endif %}
<form method="post" action="{{ url_for('web.cart_update') }}" class="row" style="margin-top:6px;gap:6px"><input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="key" value="{{ i.key }}">
<div class="qty"><button name="qty" value="{{ fq(i.qty-i.step) }}" style="width:36px;height:36px">−</button><input value="{{ fq(i.qty) }}" readonly style="width:48px"><button name="qty" value="{{ fq(i.qty+i.step) }}" style="width:36px;height:36px">+</button></div>
<button name="qty" value="0" class="btn alt sm" style="padding:6px 10px" aria-label="Remove">{{ icon('trash') }}</button></form></div></div>{% endif %}{% endfor %}
<div class="card" style="padding:16px">
{% if off %}<div class="row between mut"><span>Subtotal</span><span>{{ money(total) }}</span></div>
<div class="row between" style="color:var(--ok);font-weight:700"><span>{{ pct }}% store discount</span><span>-{{ money(off) }}</span></div>{% endif %}
<div class="row between"><h3>Total</h3><h3 class="price">{{ money(total-off) }}</h3></div>
<p class="mut small" style="margin:.3em 0 12px">Delivery fee (if any) is added at checkout.</p>
<a class="btn gold block" href="{{ url_for('web.checkout') }}">Checkout</a></div>{% endif %}""",
                tab="shop", items=items, total=total, off=off, pct=discount_pct())


# ------------------------------------------------------------------ checkout / orders
@bp.route("/checkout", methods=["GET", "POST"])
def checkout():
    items, total = cart_detail()
    if not items:
        return redirect(url_for("web.cart_view"))
    u = current_user()
    if setting("accepting_orders", "1") == "0":
        flash("We are not accepting new orders right now. Please check back soon.")
        return redirect(url_for("web.cart_view"))
    gone = [i["p"]["name"] for i in items if i.get("pkg") is None and i["p"]["sold_out"]]
    for i in items:
        if i.get("pkg"):
            gone += [s["p"]["name"] + " (in " + i["pkg"]["name"] + ")" for s in i["subs"] if s["gone"]]
    if gone:
        flash("Sold out meanwhile: " + ", ".join(gone) + ". Please remove it from your cart to continue.")
        return redirect(url_for("web.cart_view"))
    if request.method == "POST":
        method = request.form.get("method", "pickup")
        if method not in DELIVERY:
            method = "pickup"
        phone = re.sub(r"[^\d+]", "", request.form.get("phone", ""))[:20]
        addr = request.form.get("address", "").strip()[:300]
        city = request.form.get("city", "").strip()[:80]
        state = request.form.get("state", "").strip()[:80]
        notes = request.form.get("notes", "").strip()[:300]
        if len(phone) < 7 or (method != "pickup" and not addr):
            flash("Please give a phone number and (for delivery) an address.")
            return redirect(url_for("web.checkout"))
        lines = []
        for i in items:
            if i.get("pkg"):
                lines.append(f"📦 {i['pkg']['name']} x{i['qty']} - {money(i['line'])}")
                for s in i["subs"]:
                    ex = (f" ({s['fab_name']})" if s["fab_name"] else "") + (f" [Colour #{s['color']['id']}]" if s["color"] else "")
                    lines.append(f"   • {s['p']['name']}{ex} x{fmt_qty(s['qty_all'])}{(' ' + s['unit'] + ('s' if s['qty_all'] != 1 else '')) if s['unit'] else ''} - {money(s['line_all'])}")
                continue
            extra = (f" ({i['fab_name']})" if i["fab_name"] else "") + (f" [Colour #{i['color']['id']}]" if i["color"] else "")
            lines.append(f"{i['p']['name']}{extra} x{fmt_qty(i['qty'])}{(' ' + i['unit'] + 's') if i['unit'] and i['qty'] != 1 else (' ' + i['unit'] if i['unit'] else '')} - {money(i['line'])}")
        off, fee, grand = pricing(total, method)
        if off:
            lines.append(f"{discount_pct()}% store discount: -{money(off)}")
        if fee:
            lines.append(f"Delivery fee: {money(fee)}")
        d = db()
        cur = d.execute(
            """INSERT INTO orders(user_id,username,customer_name,phone,address,items,total,status,
               delivery_method,city,state,delivery_notes,product_ids,web_user_id)
               VALUES(0,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("web:" + u["email"], u["name"], phone, addr or CFG["ADDRESS"], "\n".join(lines), grand,
             "AWAITING_PAYMENT", method, city, state, notes, ",".join(",".join(make_key(s["p"]["id"], s["color"]["id"] if s["color"] else None, s["fab"]) for s in i["subs"]) if i.get("pkg") else i["key"] for i in items), u["id"]))
        oid = cur.lastrowid
        if method == "pickup":
            d.execute("UPDATE orders SET pickup_time=? WHERE id=?", (re.sub(r"\s+", " ", request.form.get("pickup_time", "")).strip()[:60], oid))
        for i in items:
            if i.get("pkg"):
                for s in i["subs"]:
                    d.execute("""INSERT INTO order_items(order_id,product_id,product_name,quantity,unit_price,color_id,color_photo_file_id,fabric)
                                 VALUES(?,?,?,?,?,?,?,?)""",
                              (oid, s["p"]["id"], f"{s['p']['name']} [Package: {i['pkg']['name']}]", s["qty_all"], s["price"],
                               s["color"]["id"] if s["color"] else None, s["color"]["photo_file_id"] if s["color"] else "", s["fab"] or ""))
                continue
            d.execute("""INSERT INTO order_items(order_id,product_id,product_name,quantity,unit_price,color_id,color_photo_file_id,fabric)
                         VALUES(?,?,?,?,?,?,?,?)""",
                      (oid, i["p"]["id"], i["p"]["name"], i["qty"], i["price"],
                       i["color"]["id"] if i["color"] else None,
                       i["color"]["photo_file_id"] if i["color"] else "", i["fab"] or ""))
        if not norm_phone(u["phone"]) and norm_phone(phone) and not d.execute("SELECT 1 FROM web_users WHERE phone=?", (norm_phone(phone),)).fetchone():
            d.execute("UPDATE web_users SET phone=? WHERE id=?", (norm_phone(phone), u["id"]))
        d.commit()
        session["cart"] = {}
        tg_notify(f"🌐 New APP order #AD-{oid:05d}\n{u['name']} ({u['email']})\n{phone}\n{DELIVERY[method]}\n"
                  f"{addr} {city} {state}\n\n" + "\n".join(lines) + f"\n\nTotal: {money(grand)}")
        push_admins(f"🛍️ New order #AD-{oid:05d}", f"{u['name']} ordered {money(grand)}", f"/admin/order/{oid}", tag="order")
        return redirect(url_for("web.order", oid=oid))
    off = pricing(total)[0]
    return page("Checkout", """
<h2>Checkout</h2>
<div class="card" style="padding:14px;margin-bottom:12px"><div class="row between"><span class="mut">{{ items|length }} item(s){% if off %} · {{ pct }}% discount applied{% endif %}</span><b class="price">{{ money(total-off) }}</b></div>
<p class="mut small" style="margin:.4em 0 0">Delivery fees: {% for k,v in dm.items() %}{{ v }} — {{ money(fees[k]) if fees[k] else 'free / confirmed by us' }}{{ '; ' if not loop.last }}{% endfor %}</p></div>
<form method="post" class="card" style="padding:16px"><input type="hidden" name="csrf" value="{{ csrf }}">
<label class="l">Delivery method</label><select name="method">{% for k,v in dm.items() %}<option value="{{ k }}">{{ v }}</option>{% endfor %}</select>
<label class="l">Phone number</label><input name="phone" value="{{ user['phone'] }}" required inputmode="tel">
<label class="l">Address (for delivery)</label><textarea name="address" rows="2"></textarea>
<div class="row" style="flex-wrap:nowrap"><div class="grow"><label class="l">City</label><input name="city"></div><div class="grow"><label class="l">State</label><input name="state"></div></div>
<label class="l">Picking up? When will you come? (optional, e.g. Saturday 4 PM)</label><input name="pickup_time" maxlength="60" placeholder="Only for pickup orders">
<label class="l">Notes (optional)</label><input name="notes">
<p class="mut small" style="margin:.2em 0 0">⭐ You will earn about {{ pts }} style points when this order is delivered.</p>
<p><button class="btn gold block">Place order</button></p></form>""",
                tab="shop", total=total, items=items, dm=DELIVERY, off=off, pct=discount_pct(), pts=points_for(total - off),
                fees={k: delivery_fee(k) for k in DELIVERY})


def own_order(oid):
    return db().execute("SELECT * FROM orders WHERE id=? AND web_user_id=?", (oid, current_user()["id"])).fetchone()


@bp.get("/order/<int:oid>")
def order(oid):
    o = own_order(oid)
    if not o:
        abort(404)
    paystack = bool(os.environ.get("PAYSTACK_SECRET"))
    return page(f"Order #AD-{oid:05d}", """
<div class="row between"><h2>Order #AD-{{ '%05d'|format(o['id']) }}</h2><span class="tag g">{{ status_label.get(o['status'], o['status']) }}</span></div>
{% if o['status'] in steps %}{% set cur = steps.index(o['status']) %}
<div class="prog">{% for st in steps %}<div class="{{ 'd' if loop.index0<=cur }}"><b></b>{{ status_label[st] }}</div>{% endfor %}</div>
{% elif o['status'] in ('CANCELLED','DELIVERY_FAILED') %}<p class="mut">Please contact us on WhatsApp about this order.</p>{% endif %}
<div class="card" style="padding:16px"><pre style="white-space:pre-wrap;font:inherit;margin:0">{{ o['items'] }}</pre>
<div class="row between" style="margin-top:10px"><h3>Total</h3><h3 class="price">{{ money(o['total']) }}</h3></div></div>
{% if o['status']=='DELIVERED' %}
<div class="card" style="padding:18px;margin-top:14px;text-align:center">
{% if o['received_confirmed'] %}<h3 style="color:var(--ok)">✅ Thank you!</h3><p class="mut">You confirmed that you received this order. We appreciate you. 🖤</p>
{% else %}<p>Has your order reached you?</p><form method="post" action="{{ url_for('web.received', oid=o['id']) }}"><input type="hidden" name="csrf" value="{{ csrf }}">
<button class="btn gold block" style="font-size:16px">{{ icon('check') }} RECEIVED AND THANK YOU</button></form>{% endif %}</div>{% endif %}
{% if o['status'] in ('AWAITING_PAYMENT','PENDING') %}
<div class="card" style="padding:16px;margin:14px 0"><h3>Pay by bank transfer</h3>
{% for bank,name,num in cfg.PAYMENT_ACCOUNTS %}<p style="margin:.6em 0">{{ bank }} — <b style="font-size:17px">{{ num }}</b><br><span class="mut small">{{ name }}</span></p>{% endfor %}
<p class="mut small">Use AD-{{ '%05d'|format(o['id']) }} as the narration, then upload your receipt below.</p>
<form method="post" action="{{ url_for('web.receipt', oid=o['id']) }}" enctype="multipart/form-data"><input type="hidden" name="csrf" value="{{ csrf }}">
<input type="file" name="receipt" accept="image/*" required><p><button class="btn gold block">Send receipt</button></p></form>
{% if o['payment_notified'] %}<p class="small" style="color:var(--ok)">✔ Receipt received — we'll confirm shortly.</p>{% endif %}</div>
{% if paystack %}<form method="post" action="{{ url_for('web.paystack_start', oid=o['id']) }}"><input type="hidden" name="csrf" value="{{ csrf }}">
<button class="btn alt block">Pay online with card / USSD</button></form>{% endif %}{% endif %}
<p style="margin-top:14px"><a class="btn wa block" href="https://wa.me/{{ cfg.WHATSAPP }}?text=Hello, about order AD-{{ '%05d'|format(o['id']) }}">{{ icon('chat') }} Chat on WhatsApp</a></p>""",
                tab="orders", o=o, paystack=paystack, steps=STEPS)


@bp.post("/order/<int:oid>/receipt")
def receipt(oid):
    o = own_order(oid)
    if not o:
        abort(404)
    blob = read_image_upload("receipt")
    if not blob:
        flash("Please upload a JPG or PNG image of your receipt.")
        return redirect(url_for("web.order", oid=oid))
    fid = tg_upload_photo(blob, f"🧾 Receipt for APP order #AD-{oid:05d} ({o['customer_name']}) — {money(o['total'])}")
    db().execute("UPDATE orders SET payment_notified=1, payment_method='APP_RECEIPT', receipt_file_id=? WHERE id=?",
                 (fid or "", oid))
    db().commit()
    if not fid:
        tg_notify(f"🧾 Receipt uploaded for APP order #AD-{oid:05d} but it could not be forwarded. Check the Orders page in the app.")
    flash("Receipt received. We'll confirm your payment shortly.")
    return redirect(url_for("web.order", oid=oid))


@bp.post("/order/<int:oid>/received")
def received(oid):
    o = own_order(oid)
    if not o or o["status"] != "DELIVERED":
        abort(404)
    db().execute("UPDATE orders SET received_confirmed=1 WHERE id=?", (oid,))
    db().commit()
    push_admins("✅ RECEIVED AND THANK YOU", f"{o['customer_name']} confirmed order #AD-{oid:05d} was received.", f"/admin/order/{oid}", tag="received")
    tg_notify(f"✅ RECEIVED AND THANK YOU\n{o['customer_name']} confirmed that order #AD-{oid:05d} ({money(o['total'])}) was received.")
    flash("Thank you for shopping with AD FASHION SHOP! 🖤")
    return redirect(url_for("web.order", oid=oid))


# optional Paystack (set PAYSTACK_SECRET + SITE_URL env vars)
@bp.post("/order/<int:oid>/paystack")
def paystack_start(oid):
    key, o = os.environ.get("PAYSTACK_SECRET"), own_order(oid)
    if not key or not o:
        abort(404)
    site = (os.environ.get("SITE_URL") or request.host_url).rstrip("/")
    body = json.dumps({"email": current_user()["email"], "amount": int(o["total"]) * 100,
                       "reference": f"AD{oid}-{secrets.token_hex(4)}",
                       "callback_url": f"{site}{url_for('web.paystack_cb', oid=oid)}"}).encode()
    req = urllib.request.Request("https://api.paystack.co/transaction/initialize", data=body,
                                 headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    try:
        return redirect(json.load(urllib.request.urlopen(req, timeout=15))["data"]["authorization_url"])
    except Exception:
        flash("Online payment is unavailable right now. Please use bank transfer.")
        return redirect(url_for("web.order", oid=oid))


@bp.get("/order/<int:oid>/paystack/callback")
def paystack_cb(oid):
    key, ref, o = os.environ.get("PAYSTACK_SECRET"), request.args.get("reference", ""), own_order(oid)
    if not (key and o and ref.startswith(f"AD{oid}-")):
        abort(400)
    try:
        req = urllib.request.Request(f"https://api.paystack.co/transaction/verify/{urllib.parse.quote(ref)}",
                                     headers={"Authorization": f"Bearer {key}"})
        d = json.load(urllib.request.urlopen(req, timeout=15))["data"]
        if d.get("status") == "success" and int(d.get("amount", 0)) >= int(o["total"]) * 100:
            db().execute("UPDATE orders SET status='PAID', payment_method='PAYSTACK' WHERE id=?", (oid,))
            db().commit()
            tg_notify(f"💳 Paystack payment confirmed for APP order #AD-{oid:05d} ({money(o['total'])})")
            push_admins("💳 Payment received", f"Order #AD-{oid:05d} paid online ({money(o['total'])}).", f"/admin/order/{oid}", tag="pay")
            push_order_status(oid, "PAID")
            flash("Payment confirmed. Thank you!")
        else:
            flash("Payment not completed.")
    except Exception:
        flash("Could not verify payment yet. If you were charged, contact us on WhatsApp.")
    return redirect(url_for("web.order", oid=oid))


@bp.get("/orders")
def orders():
    rows = db().execute("SELECT * FROM orders WHERE web_user_id=? ORDER BY id DESC", (current_user()["id"],)).fetchall()
    return page("My orders", """<h2>My orders</h2>
{% if not rows %}<div class="card" style="padding:30px;text-align:center"><p class="mut">No orders yet.</p><a class="btn gold" href="{{ url_for('web.shop') }}">Start shopping</a></div>{% endif %}
{% for o in rows %}<a class="card" href="{{ url_for('web.order', oid=o['id']) }}" style="display:block;padding:14px;margin-bottom:10px;text-decoration:none">
<div class="row between"><b>#AD-{{ '%05d'|format(o['id']) }}</b><span class="tag {{ 'ok' if o['status']=='DELIVERED' }}">{{ status_label.get(o['status'], o['status']) }}</span></div>
<div class="row between" style="margin-top:4px"><span class="mut small">{{ o['created_at'][:10] }}</span><b class="price">{{ money(o['total']) }}</b></div>
{% if o['status']=='DELIVERED' and not o['received_confirmed'] %}<div class="small" style="color:var(--gold);font-weight:700;margin-top:6px">Tap to confirm: RECEIVED AND THANK YOU</div>{% endif %}</a>{% endfor %}""",
                tab="orders", rows=rows)


# ================================================================== profile
def _user_gallery(uid, limit=18):
    """Products this customer bought or saved, newest first (for the profile photo gallery)."""
    rows = db().execute("""SELECT p.id, p.name, p.photo_file_id FROM products p WHERE p.id IN (
            SELECT product_id FROM order_items WHERE order_id IN (SELECT id FROM orders WHERE web_user_id=?)
            UNION SELECT product_id FROM web_wishlist WHERE user_id=?) AND p.photo_file_id<>'' LIMIT ?""",
                       (uid, uid, limit)).fetchall()
    return rows


def _user_stats(uid):
    r = db().execute("""SELECT COUNT(*) n, COALESCE(SUM(total),0) spent,
                        COALESCE(SUM(CASE WHEN status='DELIVERED' THEN 1 ELSE 0 END),0) done
                        FROM orders WHERE web_user_id=? AND status<>'CANCELLED'""", (uid,)).fetchone()
    w = db().execute("SELECT COUNT(*) FROM web_wishlist WHERE user_id=?", (uid,)).fetchone()[0]
    return {"orders": r["n"], "spent": r["spent"], "delivered": r["done"], "wish": w}


@bp.get("/profile")
def profile():
    u = current_user()
    st = _user_stats(u["id"])
    return page("Profile", """
<div class="card" style="padding:18px"><div class="row" style="gap:16px"><div class="avatar">{{ user['name'][:1]|upper }}</div>
<div class="grow"><h2>{{ user['name'] }}</h2><div class="mut small">{{ user['email'] }}</div><div class="mut small">{{ user['phone'] }} · member since {{ user['created_at'][:10] }}</div></div></div>
<div class="kpi" style="margin-top:14px"><div><span class="mut small">Style points</span><b>{{ user['score'] }}</b></div><div><span class="mut small">Orders</span><b>{{ st.orders }}</b></div><div><span class="mut small">Delivered</span><b>{{ st.delivered }}</b></div></div>
<div class="row between" style="margin-top:10px"><span class="mut small">Total spent</span><b>{{ money(st.spent) }}</b></div>
<p class="mut small" style="margin:.8em 0 0">⭐ 10 points for joining, plus 1 point for every ₦1,000 you spend (added when your order is delivered). Bigger orders earn more.</p></div>
{% if gallery %}<h3 style="margin-top:18px">My gallery</h3>
<div style="display:flex;gap:10px;overflow-x:auto;scroll-snap-type:x mandatory;padding-bottom:6px">{% for g in gallery %}
<a href="{{ url_for('web.product', pid=g['id']) }}" style="flex:none;width:96px;scroll-snap-align:start;text-decoration:none;color:inherit"><img src="{{ url_for('web.img', fid=g['photo_file_id']) }}" alt="" style="width:96px;height:96px;object-fit:cover;border-radius:12px;display:block"><div class="small" style="margin-top:3px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">{{ g['name'] }}</div></a>{% endfor %}</div>
<p class="mut small" style="margin:2px 0 0">Items you ordered or saved.</p>{% endif %}
<div class="card" style="padding:14px;margin-top:14px" id="offstat"></div>
<div class="card menu" style="margin-top:14px">
<a href="{{ url_for('web.orders') }}">{{ icon('orders') }} My orders ({{ st.orders }})</a>
<a href="{{ url_for('web.wishlist') }}">{{ icon('heart') }} Wishlist ({{ st.wish }})</a>
<a href="{{ url_for('web.notifications') }}">{{ icon('bell') }} Notifications</a>
<a href="{{ url_for('web.qr_page') }}">{{ icon('share') }} Share the app (QR code)</a>
<a href="https://wa.me/{{ cfg.WHATSAPP }}">{{ icon('chat') }} Contact us on WhatsApp</a>
{% if is_admin %}<a href="{{ url_for('web.admin_home') }}">{{ icon('admin') }} Admin panel</a>{% endif %}</div>
<h3 style="margin-top:20px">Edit profile</h3>
<form method="post" action="{{ url_for('web.profile_update') }}" class="card" style="padding:16px"><input type="hidden" name="csrf" value="{{ csrf }}">
<label class="l">Full name</label><input name="name" value="{{ user['name'] }}" required>
<label class="l">Phone</label><input name="phone" value="{{ user['phone'] }}" inputmode="tel" required>
<p><button class="btn block">Save</button></p></form>
<h3 style="margin-top:20px">Change password</h3>
<form method="post" action="{{ url_for('web.password_change') }}" class="card" style="padding:16px"><input type="hidden" name="csrf" value="{{ csrf }}">
<label class="l">Current password</label><input type="password" name="old" required autocomplete="current-password">
<label class="l">New password</label><input type="password" name="new" minlength="6" required autocomplete="new-password">
<p><button class="btn block">Change password</button></p></form>
<form method="post" action="{{ url_for('web.logout') }}" style="margin-top:20px"><input type="hidden" name="csrf" value="{{ csrf }}">
<button class="btn bad block">Sign out</button></form>
<p class="mut small" style="text-align:center">You stay signed in on this phone until you sign out.</p>""", tab="user", st=st, gallery=_user_gallery(u["id"]))


@bp.route("/complete-profile", methods=["GET", "POST"])
def complete_profile():
    u = current_user()
    if not u:
        return redirect(url_for("web.home"))
    if norm_phone(u["phone"]):
        return redirect(url_for("web.home"))
    if request.method == "POST":
        ph = norm_phone(request.form.get("phone", ""))
        if not ph:
            flash("Please enter a valid phone number.")
        elif db().execute("SELECT 1 FROM web_users WHERE phone=? AND id<>?", (ph, u["id"])).fetchone():
            flash("That phone number is already used by another account.")
        else:
            db().execute("UPDATE web_users SET phone=? WHERE id=?", (ph, u["id"]))
            db().commit()
            return redirect(safe_next(url_for("web.home")))
    return page("Add phone number", """<div style="max-width:420px;margin:0 auto;padding:10px 0">
<div style="text-align:center;margin:10px 0 18px"><div style="font-size:40px">📞</div><h2>One last step</h2><p class="mut small">Please add your phone number. We use it to reach you about your orders and deliveries.</p></div>
<form method="post" class="card" style="padding:16px"><input type="hidden" name="csrf" value="{{ csrf }}">
<label class="l">Phone number</label><input type="tel" name="phone" required inputmode="tel" autocomplete="tel" placeholder="e.g. 08012345678" autofocus>
<p><button class="btn gold block">Continue</button></p></form>
<form method="post" action="{{ url_for('web.logout') }}" style="text-align:center"><input type="hidden" name="csrf" value="{{ csrf }}"><button class="btn sm">Sign out</button></form></div>""")


@bp.post("/profile")
def profile_update():
    name = request.form.get("name", "").strip()[:80]
    phone = norm_phone(request.form.get("phone", ""))
    uid = current_user()["id"]
    if not name or not phone:
        flash("Please enter your name and a valid phone number.")
    elif db().execute("SELECT 1 FROM web_users WHERE phone=? AND id<>?", (phone, uid)).fetchone():
        flash("That phone number is already used by another account.")
    else:
        db().execute("UPDATE web_users SET name=?, phone=? WHERE id=?", (name, phone, uid))
        db().commit()
        flash("Profile updated.")
    return redirect(url_for("web.profile"))


@bp.post("/profile/password")
def password_change():
    u = current_user()
    if not check_password_hash(u["password_hash"], request.form.get("old", "")):
        flash("Current password is wrong.")
    elif len(request.form.get("new", "")) < 6:
        flash("New password must be at least 6 characters.")
    else:
        db().execute("UPDATE web_users SET password_hash=? WHERE id=?",
                     (generate_password_hash(request.form["new"]), u["id"]))
        db().commit()
        flash("Password changed.")
    return redirect(url_for("web.profile"))


# ================================================================== news (likes + comments + replies)
def news_rows(nid=None):
    q = """SELECT n.*, (SELECT COUNT(*) FROM news_likes l WHERE l.post_id=n.id) AS likes,
           (SELECT COUNT(*) FROM news_comments c WHERE c.post_id=n.id) AS ncom,
           (SELECT COUNT(*) FROM news_likes l WHERE l.post_id=n.id AND l.user_id=?) AS mine
           FROM news_posts n """
    uid = current_user()["id"]
    if nid:
        return db().execute(q + "WHERE n.id=?", (uid, nid)).fetchall()
    return db().execute(q + "ORDER BY n.pinned DESC, n.id DESC LIMIT 50", (uid,)).fetchall()


POST_CARD = """{% macro post(n, full=False) %}<div class="card post" id="p{{ n['id'] }}" style="margin-bottom:14px;overflow:hidden">
{% if n['image_file_id'] %}<img class="cover" loading="lazy" src="{{ url_for('web.img', fid=n['image_file_id']) }}" alt="">{% endif %}
<div class="pb"><div class="row between"><span class="tag {{ 'g' if n['kind']=='giveaway' }}">{{ n['kind']|title }}</span>
<span class="mut small">{{ n['created_at'][:10] }}{% if n['pinned'] %} · 📌{% endif %}</span></div>
<h3 style="margin-top:8px"><a href="{{ url_for('web.news_post', nid=n['id']) }}" style="text-decoration:none">{{ n['title'] }}</a></h3>
<p style="white-space:pre-wrap;margin:.4em 0">{{ n['body'] if full else n['body'][:220] }}{% if not full and n['body']|length>220 %}… <a href="{{ url_for('web.news_post', nid=n['id']) }}" style="color:var(--gold);font-weight:600">Read more</a>{% endif %}</p></div>
<div class="act"><form method="post" action="{{ url_for('web.news_like', nid=n['id']) }}"><input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="next" value="{{ request.full_path }}#p{{ n['id'] }}">
<button class="{{ 'liked' if n['mine'] }}">{{ icon('heart') }} {{ n['likes'] }}</button></form>
<a href="{{ url_for('web.news_post', nid=n['id']) }}#comments">{{ icon('comment') }} {{ n['ncom'] }}</a>
{% if is_admin %}<form method="post" action="{{ url_for('web.admin_news_delete', nid=n['id']) }}" onsubmit="return confirm('Delete this post?')" style="margin-left:auto"><input type="hidden" name="csrf" value="{{ csrf }}"><button style="color:var(--bad)">{{ icon('trash') }}</button></form>{% endif %}</div></div>{% endmacro %}"""


@bp.get("/news")
def news():
    return page("News", POST_CARD + """<div class="row between"><h2>News &amp; giveaways</h2>
{% if is_admin %}<a class="btn gold sm" href="{{ url_for('web.admin_news') }}">{{ icon('plus') }} New post</a>{% endif %}</div>
{% if not rows %}<div class="card" style="padding:30px;text-align:center"><p class="mut">Nothing yet — check back soon.</p></div>{% endif %}
{% for n in rows %}{{ post(n) }}{% endfor %}""", tab="news", rows=news_rows())


@bp.get("/news/<int:nid>")
def news_post(nid):
    rows = news_rows(nid)
    if not rows:
        abort(404)
    cm = db().execute("""SELECT c.*, u.name, u.email FROM news_comments c JOIN web_users u ON u.id=c.user_id
                         WHERE c.post_id=? ORDER BY c.id""", (nid,)).fetchall()
    admins = admin_emails()
    tops = [c for c in cm if not c["parent_id"]]
    replies = {}
    for c in cm:
        if c["parent_id"]:
            replies.setdefault(c["parent_id"], []).append(c)
    return page(rows[0]["title"], POST_CARD + """
{{ post(n, True) }}
<h3 id="comments">Comments</h3>
<form method="post" action="{{ url_for('web.news_comment', nid=n['id']) }}" class="card" style="padding:12px;margin-bottom:10px"><input type="hidden" name="csrf" value="{{ csrf }}">
<textarea name="body" rows="2" placeholder="Write a comment…" required maxlength="1000"></textarea><p style="margin:8px 0 0"><button class="btn gold sm">Post comment</button></p></form>
{% macro cmt(c, re=False) %}<div class="cm {{ 're' if re }}" id="c{{ c['id'] }}"><div class="who">{{ c['name'] }}{% if c['email'] in admins %} <span class="tag g">Admin</span>{% endif %}
<span class="mut small" style="font-weight:400"> · {{ c['created_at'][:16] }}</span></div><p>{{ c['body'] }}</p>
<div class="row" style="gap:14px">{% if not re %}<a href="#reply{{ c['id'] }}" onclick="document.getElementById('rf{{ c['id'] }}').style.display='block';return false" class="small" style="color:var(--gold);font-weight:700;text-decoration:none">Reply</a>{% endif %}
{% if is_admin or c['user_id']==user['id'] %}<form method="post" action="{{ url_for('web.news_comment_delete', cid=c['id']) }}" onsubmit="return confirm('Delete this comment?')"><input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="next" value="/news/{{ n['id'] }}#comments"><button style="border:0;background:none;color:var(--bad);font-size:12px;cursor:pointer;padding:0">Delete</button></form>{% endif %}</div>
{% if not re %}<form method="post" action="{{ url_for('web.news_comment', nid=n['id']) }}" id="rf{{ c['id'] }}" style="display:none;margin-top:8px"><input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="parent_id" value="{{ c['id'] }}">
<textarea name="body" rows="2" required maxlength="1000">@{{ c['name'].split()[0] }} </textarea><p style="margin:6px 0 0"><button class="btn sm">Send reply</button></p></form>{% endif %}</div>{% endmacro %}
{% for c in tops %}{{ cmt(c) }}{% for r in replies.get(c['id'], []) %}{{ cmt(r, True) }}{% endfor %}{% endfor %}
{% if not tops %}<p class="mut">No comments yet. Be the first!</p>{% endif %}""",
                tab="news", n=rows[0], tops=tops, replies=replies, admins=admins)


@bp.post("/news/<int:nid>/like")
def news_like(nid):
    uid = current_user()["id"]
    if not db().execute("SELECT 1 FROM news_posts WHERE id=?", (nid,)).fetchone():
        abort(404)
    if db().execute("SELECT 1 FROM news_likes WHERE post_id=? AND user_id=?", (nid, uid)).fetchone():
        db().execute("DELETE FROM news_likes WHERE post_id=? AND user_id=?", (nid, uid))
    else:
        db().execute("INSERT INTO news_likes VALUES(?,?)", (nid, uid))
    db().commit()
    return redirect(safe_next(url_for("web.news")))


@bp.post("/news/<int:nid>/comment")
def news_comment(nid):
    post = db().execute("SELECT * FROM news_posts WHERE id=?", (nid,)).fetchone()
    body = request.form.get("body", "").strip()[:1000]
    if not post or not body:
        return redirect(url_for("web.news_post", nid=nid))
    parent = to_int(request.form.get("parent_id"))
    if parent:
        pr = db().execute("SELECT id, parent_id FROM news_comments WHERE id=? AND post_id=?", (parent, nid)).fetchone()
        parent = (pr["parent_id"] or pr["id"]) if pr else None
    u = current_user()
    cur = db().execute("INSERT INTO news_comments(post_id,user_id,parent_id,body) VALUES(?,?,?,?)",
                       (nid, u["id"], parent, body))
    db().commit()
    if not is_admin_user():
        tg_notify(f"💬 {'Reply' if parent else 'Comment'} on \"{post['title']}\" from {u['name']}:\n{body[:300]}")
    return redirect(url_for("web.news_post", nid=nid) + f"#c{cur.lastrowid}")


@bp.post("/news/comment/<int:cid>/delete")
def news_comment_delete(cid):
    c = db().execute("SELECT * FROM news_comments WHERE id=?", (cid,)).fetchone()
    if c and (is_admin_user() or c["user_id"] == current_user()["id"]):
        db().execute("DELETE FROM news_comments WHERE id=? OR parent_id=?", (cid, cid))
        db().commit()
    return redirect(safe_next(url_for("web.news")))


# ================================================================== ADMIN (manage everything inside the app)
ADMIN_NAV = """{% if standby %}<a href="{{ url_for('web.admin_backup') }}" style="display:block;margin:0 0 10px;padding:10px 12px;border-radius:12px;background:#fff4d6;color:#7a5300;text-decoration:none;font-size:14px"><b>⏸ This host is in standby.</b> Nothing is posted automatically and customers cannot order here. Tap to change.</a>{% endif %}{% if meta_bad %}<a href="{{ url_for('web.admin_share_connect') }}" style="display:block;margin:0 0 10px;padding:10px 12px;border-radius:12px;background:#fdecea;color:#b3261e;text-decoration:none;font-size:14px"><b>⚠️ Facebook login expired.</b> Posting is paused until you reconnect. Tap here and paste a new token.</a>{% endif %}
<div class="pills" style="margin-bottom:6px">
{% for ep,label in [('web.admin_home','Dashboard'),('web.admin_orders','Orders'),('web.admin_products','Products'),('web.admin_packages','📦 Packages'),('web.admin_categories','Categories'),('web.admin_colors','Colours'),('web.admin_news','News'),('web.admin_settings','Settings'),('web.admin_backup','💾 Backup'),('web.admin_customers','Customers'),('web.admin_share','📣 Share'),('web.qr_page','📲 QR'),('web.admin_thanks','💛 Thank you'),('web.admin_pin_change','🔐 PIN')] %}
<a class="pill {{ 'on' if request.endpoint==ep }}" href="{{ url_for(ep) }}">{{ label }}</a>{% endfor %}</div>"""


def admin_page(title, body, **ctx):
    tab = "share" if title.startswith(("Share", "Reel", "Connect")) else "admin"
    ctx.setdefault("meta_bad", _meta_bad())
    ctx.setdefault("standby", standby_on())
    return page(title, ADMIN_NAV + body, tab=tab, **ctx)


def reload_cats():
    fn = CFG.get("reload_categories")
    if fn:
        fn()


PIN_FORM = """<div style="max-width:380px;margin:0 auto;padding:10px 0">
<div style="text-align:center;margin:10px 0 18px"><div style="font-size:40px">🔐</div><h2>{{ heading }}</h2><p class="mut small">{{ sub }}</p></div>
<form method="post" class="card" style="padding:16px"><input type="hidden" name="csrf" value="{{ csrf }}">
{% if mode=='change' %}<label class="l">Current PIN</label><input type="password" name="old" inputmode="numeric" pattern="[0-9]{6}" maxlength="6" required autocomplete="off">{% endif %}
<label class="l">{{ 'New 6-digit PIN' if mode in ('create','change') else '6-digit PIN' }}</label>
<input type="password" name="pin" inputmode="numeric" pattern="[0-9]{6}" maxlength="6" minlength="6" required autocomplete="off" autofocus style="letter-spacing:10px;text-align:center;font-size:22px">
{% if mode in ('create','change') %}<label class="l">Repeat PIN</label><input type="password" name="pin2" inputmode="numeric" pattern="[0-9]{6}" maxlength="6" required autocomplete="off" style="letter-spacing:10px;text-align:center;font-size:22px">{% endif %}
<p><button class="btn gold block">{{ button }}</button></p></form>
<p class="mut small" style="text-align:center">Forgot your PIN? Reset it from the Telegram bot: Admin, Settings, 🔐 Reset App PIN.</p></div>"""


def _pin_ok_format(p):
    return len(p) == 6 and p.isdigit() and len(set(p)) > 1 and p not in ("123456", "654321")


def _pin_locked_msg():
    until = float(setting("admin_pin_lock_until", "0") or 0)
    if time.time() < until:
        return "Too many wrong PINs. Try again in %d minutes." % (int((until - time.time()) // 60) + 1)
    return ""


def _pin_fail():
    n = int(setting("admin_pin_fails", "0") or 0) + 1
    if n >= 5:
        set_setting("admin_pin_lock_until", time.time() + 600)
        n = 0
    set_setting("admin_pin_fails", n)


@bp.route("/admin/pin", methods=["GET", "POST"])
def admin_pin():
    if not current_user():
        return redirect(url_for("web.login"))
    if not is_admin_user():
        abort(403)
    nxt = safe_next(url_for("web.admin_home"))
    em = _admin_email()
    creating = not admin_pin_set()
    if request.method == "POST":
        pin = request.form.get("pin", "").strip()
        if creating:
            if not _pin_ok_format(pin):
                flash("Use 6 digits that are not all the same or a simple run like 123456.")
            elif pin != request.form.get("pin2", "").strip():
                flash("The two PINs do not match.")
            else:
                set_setting("admin_pin:" + em, generate_password_hash(pin))
                session["admin_ok"], session["admin_for"], session["admin_seen"] = True, em, time.time()
                flash("Admin PIN created. Keep it private.")
                return redirect(nxt)
        else:
            msg = _pin_locked_msg()
            if msg:
                flash(msg)
            elif check_password_hash(setting("admin_pin:" + em), pin):
                set_setting("admin_pin_fails", 0)
                session["admin_ok"], session["admin_for"], session["admin_seen"] = True, em, time.time()
                return redirect(nxt)
            else:
                _pin_fail()
                flash("Wrong PIN.")
    return page("Admin PIN", PIN_FORM, mode="create" if creating else "enter",
                heading="Create your admin PIN" if creating else "Admin PIN",
                sub="Choose a 6-digit PIN. You will be asked for it every time you open the app." if creating
                else "Enter your 6-digit PIN to open the admin area.",
                button="Save PIN" if creating else "Unlock")


@bp.route("/admin/pin/change", methods=["GET", "POST"])
@admin_required
def admin_pin_change():
    em = _admin_email()
    if request.method == "POST":
        if not check_password_hash(setting("admin_pin:" + em), request.form.get("old", "").strip()):
            flash("Current PIN is wrong.")
        elif not _pin_ok_format(request.form.get("pin", "").strip()):
            flash("Use 6 digits that are not all the same or a simple run like 123456.")
        elif request.form.get("pin", "").strip() != request.form.get("pin2", "").strip():
            flash("The two PINs do not match.")
        else:
            set_setting("admin_pin:" + em, generate_password_hash(request.form["pin"].strip()))
            flash("PIN changed.")
            return redirect(url_for("web.admin_settings"))
    return page("Change PIN", PIN_FORM, mode="change", heading="Change admin PIN", sub="Enter your current PIN, then a new one.", button="Change PIN")


@bp.post("/admin/lock")
def admin_lock_route():
    admin_lock()
    return ("", 204)


@bp.get("/admin")
@admin_required
def admin_home():
    d = db()
    one = lambda sql, *a: d.execute(sql, a).fetchone()[0] or 0
    k = {
        "orders": one("SELECT COUNT(*) FROM orders"),
        "to_verify": one("SELECT COUNT(*) FROM orders WHERE status='AWAITING_PAYMENT' AND (payment_notified=1 OR receipt_file_id!='')"),
        "awaiting": one("SELECT COUNT(*) FROM orders WHERE status='AWAITING_PAYMENT'"),
        "active": one("SELECT COUNT(*) FROM orders WHERE status IN ('PAID','PROCESSING','OUT_FOR_DELIVERY')"),
        "delivered": one("SELECT COUNT(*) FROM orders WHERE status='DELIVERED'"),
        "revenue": one("SELECT SUM(total) FROM orders WHERE status IN ('PAID','PROCESSING','OUT_FOR_DELIVERY','DELIVERED')"),
        "products": one("SELECT COUNT(*) FROM products WHERE active=1"),
        "users": one("SELECT COUNT(*) FROM web_users"),
    }
    recent = d.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 8").fetchall()
    return admin_page("Admin", """<h2>Admin dashboard</h2>
<div class="kpi"><div><span class="mut small">Orders</span><b>{{ k.orders }}</b></div><div><span class="mut small">Payments to verify</span><b>{{ k.to_verify }}</b></div>
<div><span class="mut small">In progress</span><b>{{ k.active }}</b></div><div><span class="mut small">Delivered</span><b>{{ k.delivered }}</b></div>
<div><span class="mut small">Revenue (paid)</span><b>{{ money(k.revenue) }}</b></div><div><span class="mut small">Awaiting payment</span><b>{{ k.awaiting }}</b></div>
<div><span class="mut small">Products</span><b>{{ k.products }}</b></div><div><span class="mut small">App customers</span><b>{{ k.users }}</b></div></div>
<div class="sec"><h3>Recent orders</h3><a href="{{ url_for('web.admin_orders') }}">All orders</a></div>
{% for o in recent %}<a class="card" href="{{ url_for('web.admin_order', oid=o['id']) }}" style="display:block;padding:12px;margin-bottom:8px;text-decoration:none">
<div class="row between"><b>#AD-{{ '%05d'|format(o['id']) }} · {{ o['customer_name'] }}</b><span class="tag">{{ status_label.get(o['status'], o['status']) }}</span></div>
<div class="row between small mut"><span>{{ 'App' if o['web_user_id'] else 'Telegram' }} · {{ o['created_at'][:16] }}</span><b class="price">{{ money(o['total']) }}</b></div></a>{% endfor %}""", k=k, recent=recent)


# ------------------------------------------------------------------ orders
def remind_message(o):
    """The WhatsApp reminder for an order, written for the order's current status (English)."""
    first = (o["customer_name"] or "").split()[0] if (o["customer_name"] or "").strip() else "there"
    ref = f"#AD-{o['id']:05d}"
    st = o["status"]
    first_line = (o["items"] or "").strip().splitlines()[0][:90] if (o["items"] or "").strip() else ""
    what = f"{ref}" + (f" ({first_line})" if first_line else "") + f", total {money(o['total'])}"
    try:
        pick = (o["pickup_time"] or "").strip()
    except (IndexError, KeyError):
        pick = ""
    if st in ("AWAITING_PAYMENT", "PENDING"):
        body = (f"Hello {first}, this is AD FASHION SHOP. Your order {what} is still waiting for payment. "
                "Please complete your payment so we can prepare it for you, and send us the receipt here once you have paid. Thank you!")
    elif st in ("PAID", "PROCESSING") and o["delivery_method"] == "pickup":
        when = f" You told us you would come {pick}." if pick else ""
        body = (f"Hello {first}, this is AD FASHION SHOP. Your order {what} is paid and ready for pickup.{when} "
                "We are still waiting for you. Please let us know when you are coming, or if you need a different time. Thank you!")
    elif st in ("PAID", "PROCESSING"):
        body = f"Hello {first}, this is AD FASHION SHOP. Your order {what} is paid and we are preparing it. We will update you very soon. Thank you!"
    elif st == "OUT_FOR_DELIVERY":
        body = f"Hello {first}, this is AD FASHION SHOP. Your order {what} is on its way. Please keep your phone close so our rider can reach you. Thank you!"
    elif st == "DELIVERED":
        body = f"Hello {first}, this is AD FASHION SHOP. Your order {what} was delivered. Please confirm that you received it, and thank you for shopping with us!"
    else:
        body = f"Hello {first}, this is AD FASHION SHOP, following up on your order {what}. Please reply here if you need anything. Thank you!"
    return body


def remind_link(o):
    ph = norm_phone(o["phone"])
    if not ph:
        return ""
    return "https://wa.me/" + ph.lstrip("+") + "?text=" + urllib.parse.quote(remind_message(o))


@bp.get("/admin/orders")
@admin_required
def admin_orders():
    st = request.args.get("status", "")
    if st in STATUS_LABEL:
        rows = db().execute("SELECT * FROM orders WHERE status=? ORDER BY id DESC LIMIT 200", (st,)).fetchall()
    else:
        rows = db().execute("SELECT * FROM orders ORDER BY id DESC LIMIT 200").fetchall()
    return admin_page("Orders", """<h2>Orders</h2>
<div class="pills"><a class="pill {{ 'on' if not st }}" href="{{ url_for('web.admin_orders') }}">All</a>
{% for k,v in labels.items() %}<a class="pill {{ 'on' if st==k }}" href="{{ url_for('web.admin_orders', status=k) }}">{{ v }}</a>{% endfor %}</div>
{% if not rows %}<p class="mut">No orders.</p>{% endif %}
{% for o in rows %}<a class="card" href="{{ url_for('web.admin_order', oid=o['id']) }}" style="display:block;padding:12px;margin-bottom:8px;text-decoration:none">
<div class="row between"><b>#AD-{{ '%05d'|format(o['id']) }} · {{ o['customer_name'] }}</b><span class="tag">{{ status_label.get(o['status'], o['status']) }}</span></div>
<div class="row between small mut"><span>{{ 'App' if o['web_user_id'] else 'Telegram' }} · {{ o['created_at'][:16] }}{% if o['payment_notified'] or o['receipt_file_id'] %} · 🧾 receipt{% endif %}{% if o['received_confirmed'] %} · ✅ received{% endif %}</span><b class="price">{{ money(o['total']) }}</b></div></a>{% endfor %}""",
                      rows=rows, st=st, labels=STATUS_LABEL)


@bp.get("/admin/order/<int:oid>")
@admin_required
def admin_order(oid):
    o = db().execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
    if not o:
        abort(404)
    return admin_page(f"Order {oid}", """
<a href="{{ url_for('web.admin_orders') }}" class="small mut">← All orders</a>
<div class="row between"><h2>Order #AD-{{ '%05d'|format(o['id']) }}</h2><span class="tag g">{{ status_label.get(o['status'], o['status']) }}</span></div>
<div class="card" style="padding:14px"><p style="margin:0"><b>{{ o['customer_name'] }}</b>{% if o['web_user_id'] %} <span class="tag">App</span>{% else %} <span class="tag">Telegram {{ '@' ~ o['username'] if o['username'] }}</span>{% endif %}</p>
<p class="small" style="margin:.3em 0">📞 {{ o['phone'] }}<br>🚚 {{ dm.get(o['delivery_method'], o['delivery_method']) }}<br>📍 {{ o['address'] }} {{ o['city'] }} {{ o['state'] }}
{% if o['pickup_time'] %}<br>⏰ Pickup: {{ o['pickup_time'] }}{% endif %}{% if o['delivery_notes'] %}<br>📝 {{ o['delivery_notes'] }}{% endif %}<br>🕒 {{ o['created_at'] }}</p>
<pre style="white-space:pre-wrap;font:inherit;margin:.6em 0">{{ o['items'] }}</pre>
<div class="row between"><b>Total</b><b class="price">{{ money(o['total']) }}</b></div>
{% if o['received_confirmed'] %}<p style="color:var(--ok);font-weight:700;margin-bottom:0">✅ Customer confirmed: RECEIVED AND THANK YOU</p>{% endif %}</div>
{% if o['receipt_file_id'] %}<h3 style="margin-top:14px">Payment receipt</h3><img src="{{ url_for('web.img', fid=o['receipt_file_id']) }}" style="max-width:100%;border-radius:14px" alt="">{% elif o['payment_notified'] %}<p class="mut">Customer says they paid (check Telegram for the receipt).</p>{% endif %}
{% if rlink and o['status'] not in ('CANCELLED',) %}<a class="btn alt block" style="margin-top:12px" href="{{ rlink }}" target="_blank" rel="noopener">💬 Remind on WhatsApp</a><p class="mut small" style="margin:4px 0 0">Opens {{ o['customer_name'] }}'s WhatsApp with a message ready for this order's status. You press send.</p>{% endif %}
{% if o['status'] in ('AWAITING_PAYMENT','PENDING') %}<div class="row" style="margin-top:12px">
<form method="post" action="{{ url_for('web.admin_order_status', oid=o['id']) }}" class="grow"><input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="status" value="PAID"><button class="btn gold block">✅ Verify payment</button></form></div>{% endif %}
<h3 style="margin-top:16px">Change status</h3>
<form method="post" action="{{ url_for('web.admin_order_status', oid=o['id']) }}" class="row" style="flex-wrap:nowrap"><input type="hidden" name="csrf" value="{{ csrf }}">
<select name="status" class="grow">{% for k,v in labels.items() %}<option value="{{ k }}" {{ 'selected' if k==o['status'] }}>{{ v }}</option>{% endfor %}</select><button class="btn">Update</button></form>
<p class="mut small">The customer is notified on Telegram (or sees it in the app).</p>""", o=o, dm=DELIVERY, labels=STATUS_LABEL, rlink=remind_link(o))


@bp.post("/admin/order/<int:oid>/status")
@admin_required
def admin_order_status(oid):
    o = db().execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
    st = request.form.get("status", "")
    if not o or st not in STATUS_LABEL:
        abort(400)
    if st == "AWAITING_PAYMENT":
        db().execute("UPDATE orders SET status=?, payment_notified=0 WHERE id=?", (st, oid))
    elif st == "PAID":
        db().execute("UPDATE orders SET status=?, payment_method='VERIFIED_BY_ADMIN' WHERE id=?", (st, oid))
    else:
        db().execute("UPDATE orders SET status=? WHERE id=?", (st, oid))
    db().commit()
    push_order_status(oid, st)
    if o["user_id"] and o["user_id"] > 0:       # Telegram customer: push the update to their chat
        buttons = None
        if st == "DELIVERED":
            buttons = [[{"text": "✅ RECEIVED AND THANK YOU", "callback_data": f"delivery_confirm:{oid}"}]]
        elif st == "OUT_FOR_DELIVERY":
            buttons = [[{"text": "📍 I Received My Order", "callback_data": f"delivery_confirm:{oid}"}]]
        tg_send(o["user_id"], f"📦 Order #AD-{oid:05d} Update\n\n{STATUS_MESSAGES.get(st, st)}\n\nStatus: {STATUS_LABEL[st]}", buttons)
    flash(f"Order updated to {STATUS_LABEL[st]}.")
    return redirect(url_for("web.admin_order", oid=oid))


# ------------------------------------------------------------------ products
def add_photo(pid, fid, label="", first=False):
    d = db()
    n = d.execute("SELECT COUNT(*) FROM product_photos WHERE product_id=?", (pid,)).fetchone()[0]
    legacy = d.execute("SELECT photo_file_id FROM products WHERE id=?", (pid,)).fetchone()
    if n == 0 and legacy and legacy["photo_file_id"] and legacy["photo_file_id"] != fid:
        d.execute("INSERT INTO product_photos(product_id,file_id,label,position) VALUES(?,?,?,0)", (pid, legacy["photo_file_id"], ""))
    if first:
        m = d.execute("SELECT MIN(position) FROM product_photos WHERE product_id=?", (pid,)).fetchone()[0]
        pos = (m if m is not None else 0) - 1
    else:
        m = d.execute("SELECT MAX(position) FROM product_photos WHERE product_id=?", (pid,)).fetchone()[0]
        pos = (m if m is not None else 0) + 1
    d.execute("INSERT INTO product_photos(product_id,file_id,label,position) VALUES(?,?,?,?)", (pid, fid, label[:60], pos))
    sync_cover(pid)
    d.commit()


def sync_cover(pid):
    r = db().execute("SELECT file_id FROM product_photos WHERE product_id=? ORDER BY position,id LIMIT 1", (pid,)).fetchone()
    db().execute("UPDATE products SET photo_file_id=? WHERE id=?", (r["file_id"] if r else None, pid))


@bp.get("/admin/products")
@admin_required
def admin_products():
    q = (request.args.get("q") or "").strip()
    sql, args = "SELECT * FROM products", []
    if q:
        sql += " WHERE name LIKE ?"; args.append(f"%{q}%")
    rows = db().execute(sql + " ORDER BY active DESC, name", args).fetchall()
    return admin_page("Products", """<div class="row between"><h2>Products</h2><a class="btn gold sm" href="{{ url_for('web.admin_product', pid='new') }}">{{ icon('plus') }} Add product</a></div>
<form method="get" class="row" style="flex-wrap:nowrap;margin:8px 0"><input name="q" value="{{ q }}" placeholder="Search products"><button class="btn sm">Search</button></form>
{% for p in rows %}<a class="card li" href="{{ url_for('web.admin_product', pid=p['id']) }}" style="margin-bottom:8px;text-decoration:none;{{ 'opacity:.5' if not p['active'] }}">
{% if p['photo_file_id'] %}<img class="th" src="{{ url_for('web.img', fid=p['photo_file_id']) }}" alt="">{% else %}<div class="th"></div>{% endif %}
<div class="grow"><b>{{ p['name'] }}</b>{% if not p['active'] %} <span class="tag bad">Hidden</span>{% endif %}{% if p['sold_out'] %} <span class="tag bad">Sold out</span>{% endif %}<div class="small mut">{{ cats.get(p['category'], p['category']) }}</div><div class="price">{{ display_price(p) }}</div></div></a>{% endfor %}
{% if not rows %}<p class="mut">No products.</p>{% endif %}""", rows=rows, q=q, cats=cats())


@bp.route("/admin/product/<pid>", methods=["GET", "POST"])
@admin_required
def admin_product(pid):
    d = db()
    is_new = pid == "new"
    p = None if is_new else d.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
    if not is_new and not p:
        abort(404)
    if request.method == "POST":
        name = request.form.get("name", "").strip()[:120]
        category = request.form.get("category", "")
        if not name or category not in cats():
            flash("Please enter a name and choose a category.")
            return redirect(request.url)
        sub = request.form.get("subcategory", "")
        if sub not in [k for k, _ in CFG.get("SUBCATEGORIES", {}).get(category, [])]:
            sub = ""
        price_txt = request.form.get("price", "").strip()
        price = to_int(price_txt) if price_txt not in ("", "0") else None
        vals = (name, category, sub, price, request.form.get("description", "").strip(),
                request.form.get("variety", "").strip(), request.form.get("features", "").strip(),
                1 if request.form.get("active") else 0)
        if is_new:
            existing = {r[0] for r in d.execute("SELECT id FROM products")}
            pid = slugify(name, existing)
            d.execute("""INSERT INTO products(id,name,category,subcategory,price,description,variety,features,active)
                         VALUES(?,?,?,?,?,?,?,?,?)""", (pid, *vals))
        else:
            d.execute("""UPDATE products SET name=?,category=?,subcategory=?,price=?,description=?,variety=?,features=?,active=? WHERE id=?""",
                      (*vals, pid))
        # fabric prices (Hijabs / Jilbabs only)
        d.execute("DELETE FROM product_fabric_prices WHERE product_id=?", (pid,))
        for fk, _ in (FABRICS if category in color_categories() else UNITS):
            v = to_int(request.form.get(f"fab_{fk}"), 0)
            if v and v > 0:
                d.execute("INSERT INTO product_fabric_prices VALUES(?,?,?)", (pid, fk, v))
        d.commit()
        # photos
        added = failed = 0
        label = request.form.get("label", "").strip()
        for f in request.files.getlist("photos"):
            if not f or not f.filename:
                continue
            blob = f.read(9_000_000)
            if not (blob[:3] == b"\xff\xd8\xff" or blob[:4] == b"\x89PNG" or (blob[:4] == b"RIFF" and blob[8:12] == b"WEBP")):
                failed += 1; continue
            fid = tg_upload_photo(blob, f"📎 Photo for {name}")
            if fid:
                add_photo(pid, fid, label); added += 1
            else:
                failed += 1
        flash("Product saved." + (f" {added} photo(s) added." if added else "") + (f" {failed} photo(s) failed." if failed else ""))
        return redirect(url_for("web.admin_product", pid=pid))
    photos = [] if is_new else product_photos(pid)
    fp = {} if is_new else fabric_prices(pid)
    return admin_page("Product", """
<a href="{{ url_for('web.admin_products') }}" class="small mut">← All products</a>
<h2>{{ 'Add product' if is_new else 'Edit product' }}</h2>
<form method="post" enctype="multipart/form-data" class="card" style="padding:16px"><input type="hidden" name="csrf" value="{{ csrf }}">
<label class="l">Name</label><input name="name" value="{{ p['name'] if p }}" required>
<label class="l">Category</label><select name="category" id="cat" required>{% for k,v in cats.items() %}<option value="{{ k }}" {{ 'selected' if p and p['category']==k }}>{{ v }}</option>{% endfor %}</select>
<label class="l">Type (subcategory)</label><select name="subcategory" id="sub"><option value="">— none —</option>
{% for ck,lst in subs.items() %}{% for sk,sl in lst %}<option value="{{ sk }}" data-cat="{{ ck }}" {{ 'selected' if p and p['category']==ck and p['subcategory']==sk }}>{{ clean(sl) }}</option>{% endfor %}{% endfor %}</select>
<label class="l">Price (₦) — leave empty for "price on request"</label><input name="price" value="{{ p['price'] if p and p['price'] is not none }}" inputmode="numeric">
<div id="fabs" style="display:none"><label class="l">Fabric prices (₦) — Hijabs &amp; Jilbabs only. Customers see the price of the fabric they choose.</label>
{% for k,lab in fabrics %}<div class="row" style="flex-wrap:nowrap;margin-bottom:6px"><span class="grow">{{ lab }}</span><input name="fab_{{ k }}" value="{{ fp.get(k,'') }}" inputmode="numeric" style="max-width:150px" placeholder="not set"></div>{% endfor %}</div>
<div id="units" style="display:none"><label class="l">Textiles: price per yard / per trouser (₦) — optional. Customers choose one and type how many (2.5 works). Example: ₦1,000 per yard, ₦1,500 per trouser, so 2.5 yards = ₦2,500.</label>
{% for k,lab in units %}<div class="row" style="flex-wrap:nowrap;margin-bottom:6px"><span class="grow">{{ lab }}</span><input name="fab_{{ k }}" value="{{ fp.get(k,'') }}" inputmode="numeric" style="max-width:150px" placeholder="not set"></div>{% endfor %}</div>
<label class="l">Description</label><textarea name="description" rows="3">{{ p['description'] if p and p['description'] }}</textarea>
<label class="l">Variety (colours, sizes…)</label><input name="variety" value="{{ p['variety'] if p and p['variety'] }}">
<label class="l">Features</label><input name="features" value="{{ p['features'] if p and p['features'] }}">
<label class="l">Add photos (you can pick many)</label><input type="file" name="photos" accept="image/*" multiple>
<label class="l">Label for these photos (e.g. a colour name) — optional</label><input name="label" placeholder="Royal Blue">
<label class="opt" style="margin-top:12px"><input type="checkbox" name="active" value="1" {{ 'checked' if is_new or p['active'] }}><span>Visible in the shop</span></label>
<p><button class="btn gold block">Save product</button></p></form>
<form method="post" action="{{ url_for('web.admin_fabric_add') }}" class="card" style="padding:14px;margin-top:12px"><input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="pid" value="{{ 'new' if is_new else p['id'] }}">
<b>🧵 Add a new fabric</b><p class="mut small" style="margin:4px 0 8px">For Hijabs &amp; Jilbabs. The new fabric shows on every product with an empty price until you set it.</p>
<div class="row" style="flex-wrap:nowrap"><input name="fname" placeholder="e.g. Crepe" maxlength="30" required><button class="btn alt sm">Add</button></div>
{% if mine %}<div class="small mut" style="margin-top:8px">Fabrics you added: {% for k,n in mine %}<span class="tag">{{ n }}</span> <button class="btn alt sm" style="padding:2px 8px" formaction="{{ url_for('web.admin_fabric_hide', key=k) }}" formnovalidate onclick="return confirm('Stop offering {{ n }}? Old orders keep it.')">hide</button> {% endfor %}</div>{% endif %}</form>
<div class="card" style="padding:14px;margin-top:12px"><b>✏️ Rename a fabric</b><p class="mut small" style="margin:4px 0 8px">The new name shows on every product that uses this fabric (hijabs, jilbabs and all others). Prices are never changed. Old orders keep the name they were placed with.</p>
{% for k,n in fabrics %}<form method="post" action="{{ url_for('web.admin_fabric_rename', key=k) }}" class="row" style="flex-wrap:nowrap;margin-bottom:6px"><input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="pid" value="{{ 'new' if is_new else p['id'] }}"><input name="fname" value="{{ n }}" maxlength="34" class="grow" required><button class="btn alt sm">Save</button></form>{% endfor %}</div>
{% if not is_new %}<form method="post" action="{{ url_for('web.admin_product_soldout', pid=p['id']) }}" style="margin-top:14px"><input type="hidden" name="csrf" value="{{ csrf }}">
{% if p['sold_out'] %}<p class="tag bad" style="display:block;padding:8px">This product is marked SOLD OUT. Customers cannot order it and it is not auto-posted.</p><button class="btn gold block">✅ Back in stock (restock)</button>
{% else %}<button class="btn alt block" onclick="return confirm('Mark this product as sold out?')">🚫 Mark as sold out</button>{% endif %}</form>
<h3>Gallery ({{ photos|length }})</h3>
<div class="grid">{% for ph in photos %}<div class="card"><img src="{{ url_for('web.img', fid=ph.file_id) }}" style="width:100%;aspect-ratio:1;object-fit:cover;display:block" alt="">
<div class="b" style="padding:8px"><div class="small">{{ ph.label or 'no label' }}{% if loop.first %} · cover{% endif %}{% if ph.sold_out %} <span class="tag bad">Sold out</span>{% endif %}</div>
{% if ph.id %}<form method="post" action="{{ url_for('web.admin_photo_soldout', phid=ph.id) }}" style="margin-top:6px"><input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="pid" value="{{ p['id'] }}"><button class="btn {{ 'gold' if ph.sold_out else 'alt' }} sm block">{{ '✅ Restock this colour' if ph.sold_out else '🚫 Mark sold out' }}</button></form>{% endif %}
{% if ph.id %}<div class="row" style="margin-top:6px"><a class="btn alt sm" href="{{ url_for('web.admin_photo_blur', phid=ph.id) }}">🙈 Blur face</a>{% if ph.orig %}<form method="post" action="{{ url_for('web.admin_photo_unblur', phid=ph.id) }}"><input type="hidden" name="csrf" value="{{ csrf }}"><button class="btn alt sm">Restore original</button></form>{% endif %}</div>{% endif %}
{% if ph.id %}<div class="row" style="margin-top:6px">{% if not loop.first %}<form method="post" action="{{ url_for('web.admin_photo_cover', phid=ph.id) }}"><input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="pid" value="{{ p['id'] }}"><button class="btn alt sm">Make cover</button></form>{% endif %}
<form method="post" action="{{ url_for('web.admin_photo_delete', phid=ph.id) }}" onsubmit="return confirm('Delete this photo?')"><input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="pid" value="{{ p['id'] }}"><button class="btn alt sm" style="color:var(--bad)">{{ icon('trash') }}</button></form></div>{% endif %}</div></div>{% endfor %}</div>
<form method="post" action="{{ url_for('web.admin_product_delete', pid=p['id']) }}" onsubmit="return confirm('Hide this product from the shop?')" style="margin-top:20px"><input type="hidden" name="csrf" value="{{ csrf }}"><button class="btn bad block">Hide product from shop</button></form>{% endif %}
<script>
var cs={{ color_cats|tojson }},ce=document.getElementById('cat'),se=document.getElementById('sub');
function sync(){var c=ce.value;document.getElementById('fabs').style.display=cs.indexOf(c)>=0?'block':'none';document.getElementById('units').style.display=cs.indexOf(c)>=0?'none':'block';
for(var i=0;i<se.options.length;i++){var o=se.options[i];if(!o.dataset.cat)continue;var ok=o.dataset.cat==c;o.hidden=!ok;o.disabled=!ok;if(!ok&&o.selected)se.value='';}}
ce.addEventListener('change',sync);sync();
</script>""", p=p, is_new=is_new, cats=cats(), subs=CFG.get("SUBCATEGORIES", {}), clean=clean_label, photos=photos,
                      fp=fp, fabrics=FABRICS, units=UNITS, color_cats=sorted(color_categories()),
                      mine=[(k, n) for k, n in FABRICS if k not in dict(_BASE_FABRICS)])


@bp.post("/admin/photo/<int:phid>/delete")
@admin_required
def admin_photo_delete(phid):
    pid = request.form.get("pid", "")
    db().execute("DELETE FROM product_photos WHERE id=?", (phid,))
    sync_cover(pid)
    db().commit()
    return redirect(url_for("web.admin_product", pid=pid))


@bp.post("/admin/photo/<int:phid>/cover")
@admin_required
def admin_photo_cover(phid):
    pid = request.form.get("pid", "")
    m = db().execute("SELECT MIN(position) FROM product_photos WHERE product_id=?", (pid,)).fetchone()[0] or 0
    db().execute("UPDATE product_photos SET position=? WHERE id=? AND product_id=?", (m - 1, phid, pid))
    sync_cover(pid)
    db().commit()
    return redirect(url_for("web.admin_product", pid=pid))


def blur_regions(blob, regions):
    """Blur the chosen ellipses (fractions of the picture: x0,y0,x1,y1) so faces cannot be recognised. Returns JPEG bytes."""
    from PIL import Image, ImageOps, ImageFilter, ImageDraw
    im = ImageOps.exif_transpose(Image.open(io.BytesIO(blob))).convert("RGB")
    if max(im.size) > 2560:
        im.thumbnail((2560, 2560))
    W, H = im.size
    for r in regions[:12]:
        try:
            x0, y0, x1, y1 = [min(1.0, max(0.0, float(v))) for v in r]
        except (TypeError, ValueError):
            continue
        if x1 < x0: x0, x1 = x1, x0
        if y1 < y0: y0, y1 = y1, y0
        w, h = (x1 - x0) * W, (y1 - y0) * H
        if w < 8 or h < 8:
            continue
        padx, pady = w * 0.12, h * 0.12                       # a little extra so hair line and chin are covered too
        bx0, by0 = max(0, int(x0 * W - padx)), max(0, int(y0 * H - pady))
        bx1, by1 = min(W, int(x1 * W + padx)), min(H, int(y1 * H + pady))
        box = im.crop((bx0, by0, bx1, by1))
        bw, bh = box.size
        small = box.resize((max(2, bw // 14), max(2, bh // 14)), Image.BILINEAR).resize((bw, bh), Image.BILINEAR)
        soft = small.filter(ImageFilter.GaussianBlur(max(6, min(bw, bh) // 9)))
        mask = Image.new("L", (bw, bh), 0)
        ImageDraw.Draw(mask).ellipse([0, 0, bw - 1, bh - 1], fill=255)
        mask = mask.filter(ImageFilter.GaussianBlur(max(2, min(bw, bh) // 28)))
        im.paste(soft, (bx0, by0), mask)
    out = io.BytesIO()
    im.save(out, "JPEG", quality=92)
    return out.getvalue()


@bp.route("/admin/photo/<int:phid>/blur", methods=["GET", "POST"])
@admin_required
def admin_photo_blur(phid):
    ph = db().execute("SELECT * FROM product_photos WHERE id=?", (phid,)).fetchone()
    if not ph:
        abort(404)
    pid = ph["product_id"]
    if request.method == "POST":
        try:
            regions = json.loads(request.form.get("regions", "[]"))
            assert isinstance(regions, list) and regions
        except Exception:
            flash("Draw a circle over each face first.")
            return redirect(url_for("web.admin_photo_blur", phid=phid))
        path = fetch_file(ph["file_id"])
        if not path:
            flash("Could not load the picture. Try again.")
            return redirect(url_for("web.admin_photo_blur", phid=phid))
        with open(path, "rb") as f:
            blob = f.read()
        try:
            new = blur_regions(blob, regions)
        except Exception:
            flash("This picture could not be edited.")
            return redirect(url_for("web.admin_product", pid=pid))
        nfid = tg_upload_photo(new, "🙈 Face blurred")
        if not nfid:
            flash("Could not save the blurred picture. Try again.")
            return redirect(url_for("web.admin_photo_blur", phid=phid))
        d = db()
        d.execute("UPDATE product_photos SET file_id=?, orig_file_id=COALESCE(orig_file_id, ?) WHERE id=?", (nfid, ph["file_id"], phid))
        d.execute("UPDATE color_options SET photo_file_id=? WHERE photo_file_id=?", (nfid, ph["file_id"]))
        sync_cover(pid)
        d.commit()
        flash("Face blurred and saved. You can restore the original from the gallery.")
        return redirect(url_for("web.admin_product", pid=pid))
    return admin_page("Blur face", """
<a href="{{ url_for('web.admin_product', pid=pid) }}" class="small mut">← Back to product</a>
<h2>🙈 Blur a face</h2>
<p class="mut small" style="margin-top:0">Drag with your finger over each face to draw a circle around it. Draw one for every face, then tap Blur.</p>
<div id="stage" style="position:relative;touch-action:none;user-select:none;-webkit-user-select:none;border-radius:12px;overflow:hidden;line-height:0">
<img id="pic" src="{{ url_for('web.img', fid=fid) }}" alt="" style="width:100%;display:block;-webkit-user-drag:none"><canvas id="cv" style="position:absolute;left:0;top:0;width:100%;height:100%"></canvas></div>
<form method="post" id="bf" style="margin-top:12px"><input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="regions" id="regions">
<div class="row"><button type="button" class="btn alt sm" id="undo">↩ Undo</button><button type="button" class="btn alt sm" id="clr">Clear</button><span class="small mut" id="cnt">0 faces marked</span></div>
<button class="btn gold block" style="margin-top:10px" id="go">Blur the marked faces</button></form>
<script>
(function(){var im=document.getElementById('pic'),cv=document.getElementById('cv'),cx=cv.getContext('2d'),R=[],cur=null;
function fit(){cv.width=im.clientWidth;cv.height=im.clientHeight;draw()}
function draw(){cx.clearRect(0,0,cv.width,cv.height);R.concat(cur?[cur]:[]).forEach(function(r){var x0=Math.min(r[0],r[2])*cv.width,y0=Math.min(r[1],r[3])*cv.height,x1=Math.max(r[0],r[2])*cv.width,y1=Math.max(r[1],r[3])*cv.height;
cx.beginPath();cx.ellipse((x0+x1)/2,(y0+y1)/2,Math.max(1,(x1-x0)/2),Math.max(1,(y1-y0)/2),0,0,6.2832);cx.fillStyle='rgba(214,168,64,.28)';cx.fill();cx.lineWidth=3;cx.strokeStyle='#d6a840';cx.stroke()});
document.getElementById('cnt').textContent=R.length+' face'+(R.length==1?'':'s')+' marked'}
function pt(e){var b=cv.getBoundingClientRect();return [Math.min(1,Math.max(0,(e.clientX-b.left)/b.width)),Math.min(1,Math.max(0,(e.clientY-b.top)/b.height))]}
cv.addEventListener('pointerdown',function(e){e.preventDefault();cv.setPointerCapture(e.pointerId);var p=pt(e);cur=[p[0],p[1],p[0],p[1]]});
cv.addEventListener('pointermove',function(e){if(!cur)return;var p=pt(e);cur[2]=p[0];cur[3]=p[1];draw()});
function end(){if(cur){if(Math.abs(cur[2]-cur[0])>.02&&Math.abs(cur[3]-cur[1])>.02)R.push(cur);cur=null;draw()}}
cv.addEventListener('pointerup',end);cv.addEventListener('pointercancel',end);
document.getElementById('undo').onclick=function(){R.pop();draw()};document.getElementById('clr').onclick=function(){R=[];draw()};
document.getElementById('bf').addEventListener('submit',function(e){if(!R.length){e.preventDefault();alert('Draw a circle over each face first.');return}document.getElementById('regions').value=JSON.stringify(R);document.getElementById('go').disabled=true;document.getElementById('go').textContent='Blurring…'});
if(im.complete)fit();im.addEventListener('load',fit);window.addEventListener('resize',fit)})();
</script>""", pid=pid, fid=ph["file_id"])


@bp.post("/admin/photo/<int:phid>/unblur")
@admin_required
def admin_photo_unblur(phid):
    ph = db().execute("SELECT * FROM product_photos WHERE id=?", (phid,)).fetchone()
    if not ph or not ph["orig_file_id"]:
        abort(404)
    d = db()
    d.execute("UPDATE color_options SET photo_file_id=? WHERE photo_file_id=?", (ph["orig_file_id"], ph["file_id"]))
    d.execute("UPDATE product_photos SET file_id=?, orig_file_id=NULL WHERE id=?", (ph["orig_file_id"], phid))
    sync_cover(ph["product_id"])
    d.commit()
    flash("Original picture restored.")
    return redirect(url_for("web.admin_product", pid=ph["product_id"]))


@bp.post("/admin/photo/<int:phid>/soldout")
@admin_required
def admin_photo_soldout(phid):
    pid = request.form.get("pid", "")
    db().execute("UPDATE product_photos SET sold_out=1-COALESCE(sold_out,0) WHERE id=? AND product_id=?", (phid, pid))
    db().commit()
    return redirect(url_for("web.admin_product", pid=pid))


@bp.post("/admin/fabric/add")
@admin_required
def admin_fabric_add():
    pid = request.form.get("pid", "new")
    name = re.sub(r"\s+", " ", request.form.get("fname", "").strip())[:30]
    if len(name) < 2:
        flash("Please type the fabric name, e.g. Crepe.")
    else:
        label = name if name.lower().endswith("fabric") else name + " Fabric"
        refresh_fabrics(True)
        old = next((k for k, n in FABRIC_NAME.items() if n.lower() == label.lower()), None)
        if old:
            db().execute("UPDATE custom_fabrics SET active=1 WHERE key=?", (old,))
        else:
            base = "x" + (re.sub(r"[^a-z0-9]", "", name.lower())[:8] or "f")
            key, i = base, 1
            while key in FABRIC_NAME:
                i += 1; key = f"{base}{i}"
            db().execute("INSERT INTO custom_fabrics(key,name,active,position) VALUES(?,?,1,(SELECT COALESCE(MAX(position),0)+1 FROM custom_fabrics))", (key, label))
        db().commit()
        refresh_fabrics(True)
        flash(f"{label} added. Set its price on each product.")
    return redirect(url_for("web.admin_product", pid=pid))


@bp.post("/admin/fabric/<key>/rename")
@admin_required
def admin_fabric_rename(key):
    refresh_fabrics(True)
    if key not in FABRIC_NAME or is_unit_key(key):
        abort(404)
    name = re.sub(r"\s+", " ", request.form.get("fname", "").strip())[:34]
    pid = request.form.get("pid", "new")
    if len(name) < 2:
        flash("Please type the fabric name.")
    else:
        label = name if name.lower().endswith("fabric") else name + " Fabric"
        if any(n.lower() == label.lower() and k != key for k, n in FABRIC_NAME.items() if not is_unit_key(k)):
            flash("Another fabric already has that name.")
        else:
            if key in dict(_BASE_FABRICS):
                db().execute("INSERT INTO fabric_names(key,name) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET name=excluded.name", (key, label))
            else:
                db().execute("UPDATE custom_fabrics SET name=? WHERE key=?", (label, key))
            db().commit()
            refresh_fabrics(True)
            flash(f"Renamed to {label}. It now shows on every product that uses it. Prices did not change.")
    return redirect(url_for("web.admin_product", pid=pid))


@bp.post("/admin/fabric/<key>/hide")
@admin_required
def admin_fabric_hide(key):
    db().execute("UPDATE custom_fabrics SET active=0 WHERE key=?", (key,))
    db().commit()
    refresh_fabrics(True)
    flash("Fabric hidden. Old orders keep its name.")
    return redirect(url_for("web.admin_product", pid=request.form.get("pid", "new")))


@bp.post("/admin/product/<pid>/soldout")
@admin_required
def admin_product_soldout(pid):
    p = db().execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
    if not p:
        abort(404)
    now_sold = 0 if p["sold_out"] else 1
    if now_sold:
        db().execute("UPDATE products SET sold_out=1, restocked_at=NULL WHERE id=?", (pid,))
    else:
        db().execute("UPDATE products SET sold_out=0, restocked_at=datetime('now') WHERE id=?", (pid,))
    db().commit()
    try:
        (notify_soldout if now_sold else notify_restock)(p)
    except Exception:
        pass
    flash("Marked as sold out. Customers who saved it were told." if now_sold
          else "Back in stock. All customers were told and the product shows a BACK IN STOCK tag for 7 days.")
    return redirect(url_for("web.admin_product", pid=pid))


def notify_soldout(p):
    """Tell the customers who saved this product that it is sold out."""
    ids = [r["user_id"] for r in db().execute("SELECT user_id FROM web_wishlist WHERE product_id=?", (p["id"],)).fetchall()]
    push_users(ids, "Sold out", f"{p['name']} is sold out for now. We will tell you when it is back.", url_for("web.product", pid=p["id"]), tag="stock-" + str(p["id"]))


def notify_restock(p):
    """Tell every customer that this product is available again."""
    ids = [r["id"] for r in db().execute("SELECT id FROM web_users").fetchall()]
    push_users(ids, "Back in stock 🎉", f"{p['name']} is available again.", url_for("web.product", pid=p["id"]), tag="stock-" + str(p["id"]))


@bp.post("/admin/product/<pid>/delete")
@admin_required
def admin_product_delete(pid):
    db().execute("UPDATE products SET active=0 WHERE id=?", (pid,))
    db().commit()
    flash("Product hidden from the shop.")
    return redirect(url_for("web.admin_products"))


# ------------------------------------------------------------------ categories & types
@bp.get("/admin/categories")
@admin_required
def admin_categories():
    rows = db().execute("SELECT * FROM categories ORDER BY position, rowid").fetchall()
    subs = db().execute("SELECT * FROM subcategories ORDER BY position, rowid").fetchall()
    counts = {r["category"]: r["n"] for r in db().execute("SELECT category, COUNT(*) AS n FROM products GROUP BY category")}
    return admin_page("Categories", """<h2>Categories &amp; types</h2>
<form method="post" action="{{ url_for('web.admin_cat_add') }}" class="card row" style="padding:12px;flex-wrap:nowrap"><input type="hidden" name="csrf" value="{{ csrf }}">
<input name="label" placeholder="New category, e.g. 👜 Bags" required class="grow"><button class="btn gold sm">{{ icon('plus') }} Add</button></form>
{% for c in rows %}<div class="card" style="padding:14px;margin-top:12px">
<form method="post" action="{{ url_for('web.admin_cat_update', key=c['key']) }}" class="row" style="flex-wrap:nowrap"><input type="hidden" name="csrf" value="{{ csrf }}">
<input name="label" value="{{ c['label'] }}" class="grow" required><button class="btn sm">Save</button></form>
<label class="opt" style="margin:8px 0 0"><input type="checkbox" form="cf{{ loop.index }}" name="uses_colors" value="1" {{ 'checked' if c['uses_colors'] }} onchange="this.form.submit()"><span class="small">Colour &amp; fabric picker (Hijabs/Jilbabs style)</span></label>
<form id="cf{{ loop.index }}" method="post" action="{{ url_for('web.admin_cat_update', key=c['key']) }}"><input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="label" value="{{ c['label'] }}"></form>
<div class="small mut" style="margin:8px 0 4px">Types ({{ counts.get(c['key'],0) }} products in this category)</div>
{% for s in subs if s['category']==c['key'] %}<form method="post" action="{{ url_for('web.admin_sub_update', cat=c['key'], key=s['key']) }}" class="row" style="flex-wrap:nowrap;margin-bottom:6px"><input type="hidden" name="csrf" value="{{ csrf }}">
<input name="label" value="{{ s['label'] }}" class="grow" required><button class="btn alt sm">Save</button>
<button class="btn alt sm" style="color:var(--bad)" formaction="{{ url_for('web.admin_sub_delete', cat=c['key'], key=s['key']) }}" formnovalidate onclick="return confirm('Delete this type?')">{{ icon('trash') }}</button></form>{% endfor %}
<form method="post" action="{{ url_for('web.admin_sub_add', cat=c['key']) }}" class="row" style="flex-wrap:nowrap"><input type="hidden" name="csrf" value="{{ csrf }}"><input name="label" placeholder="Add a type, e.g. Handbags" class="grow" required><button class="btn sm">{{ icon('plus') }}</button></form>
<form method="post" action="{{ url_for('web.admin_cat_delete', key=c['key']) }}" onsubmit="return confirm('Delete this category?')" style="margin-top:8px"><input type="hidden" name="csrf" value="{{ csrf }}"><button class="btn alt sm" style="color:var(--bad)">Delete category</button></form></div>{% endfor %}""",
                      rows=rows, subs=subs, counts=counts)


@bp.post("/admin/categories/add")
@admin_required
def admin_cat_add():
    label = request.form.get("label", "").strip()[:40]
    if label:
        keys = {r[0] for r in db().execute("SELECT key FROM categories")}
        pos = db().execute("SELECT COALESCE(MAX(position),0)+1 FROM categories").fetchone()[0]
        db().execute("INSERT INTO categories(key,label,uses_colors,position) VALUES(?,?,0,?)", (slugify(label, keys)[:20], label, pos))
        db().commit(); reload_cats()
    return redirect(url_for("web.admin_categories"))


@bp.post("/admin/categories/<key>/update")
@admin_required
def admin_cat_update(key):
    label = request.form.get("label", "").strip()[:40]
    if label:
        db().execute("UPDATE categories SET label=?, uses_colors=? WHERE key=?",
                     (label, 1 if request.form.get("uses_colors") else 0, key))
        db().commit(); reload_cats()
    return redirect(url_for("web.admin_categories"))


@bp.post("/admin/categories/<key>/delete")
@admin_required
def admin_cat_delete(key):
    n = db().execute("SELECT COUNT(*) FROM products WHERE category=?", (key,)).fetchone()[0]
    if n:
        flash(f"This category still has {n} product(s). Move or delete them first.")
    else:
        db().execute("DELETE FROM subcategories WHERE category=?", (key,))
        db().execute("DELETE FROM categories WHERE key=?", (key,))
        db().commit(); reload_cats()
    return redirect(url_for("web.admin_categories"))


@bp.post("/admin/categories/<cat>/sub/add")
@admin_required
def admin_sub_add(cat):
    label = request.form.get("label", "").strip()[:40]
    if label and db().execute("SELECT 1 FROM categories WHERE key=?", (cat,)).fetchone():
        keys = {r[0] for r in db().execute("SELECT key FROM subcategories WHERE category=?", (cat,))}
        pos = db().execute("SELECT COALESCE(MAX(position),0)+1 FROM subcategories WHERE category=?", (cat,)).fetchone()[0]
        db().execute("INSERT INTO subcategories(category,key,label,position) VALUES(?,?,?,?)", (cat, slugify(label, keys)[:20], label, pos))
        db().commit(); reload_cats()
    return redirect(url_for("web.admin_categories"))


@bp.post("/admin/categories/<cat>/sub/<key>/update")
@admin_required
def admin_sub_update(cat, key):
    label = request.form.get("label", "").strip()[:40]
    if label:
        db().execute("UPDATE subcategories SET label=? WHERE category=? AND key=?", (label, cat, key))
        db().commit(); reload_cats()
    return redirect(url_for("web.admin_categories"))


@bp.post("/admin/categories/<cat>/sub/<key>/delete")
@admin_required
def admin_sub_delete(cat, key):
    db().execute("UPDATE products SET subcategory='' WHERE category=? AND subcategory=?", (cat, key))
    db().execute("DELETE FROM subcategories WHERE category=? AND key=?", (cat, key))
    db().commit(); reload_cats()
    return redirect(url_for("web.admin_categories"))


# ------------------------------------------------------------------ colour / fabric photo library
@bp.route("/admin/colors", methods=["GET", "POST"])
@admin_required
def admin_colors():
    if request.method == "POST":
        added = 0
        for f in request.files.getlist("photos"):
            blob = f.read(9_000_000) if f and f.filename else b""
            if blob[:3] == b"\xff\xd8\xff" or blob[:4] == b"\x89PNG" or blob[:4] == b"RIFF":
                fid = tg_upload_photo(blob, "📎 Colour/fabric photo")
                if fid:
                    db().execute("INSERT INTO color_options(photo_file_id,active) VALUES(?,1)", (fid,)); added += 1
        db().commit()
        flash(f"{added} colour photo(s) added." if added else "No valid photos were uploaded.")
        return redirect(url_for("web.admin_colors"))
    rows = db().execute("SELECT * FROM color_options WHERE active=1 ORDER BY id").fetchall()
    return admin_page("Colours", """<h2>Colour / fabric photos</h2><p class="mut small">Shown to customers on Hijabs and Jilbabs. Upload as many as you like.</p>
<form method="post" enctype="multipart/form-data" class="card" style="padding:14px"><input type="hidden" name="csrf" value="{{ csrf }}">
<input type="file" name="photos" accept="image/*" multiple required><p style="margin-bottom:0"><button class="btn gold sm">Upload</button></p></form>
<div class="grid" style="margin-top:14px">{% for c in rows %}<div class="card"><img src="{{ url_for('web.img', fid=c['photo_file_id']) }}" style="width:100%;aspect-ratio:1;object-fit:cover;display:block" alt="">
<div class="row between" style="padding:8px"><span class="small">#{{ c['id'] }}</span><form method="post" action="{{ url_for('web.admin_color_delete', cid=c['id']) }}" onsubmit="return confirm('Remove this colour?')"><input type="hidden" name="csrf" value="{{ csrf }}"><button class="btn alt sm" style="color:var(--bad)">{{ icon('trash') }}</button></form></div></div>{% endfor %}</div>""", rows=rows)


@bp.post("/admin/colors/<int:cid>/delete")
@admin_required
def admin_color_delete(cid):
    db().execute("UPDATE color_options SET active=0 WHERE id=?", (cid,))
    db().commit()
    return redirect(url_for("web.admin_colors"))


# ------------------------------------------------------------------ news
@bp.route("/admin/news", methods=["GET", "POST"])
@admin_required
def admin_news():
    if request.method == "POST":
        title, body = request.form.get("title", "").strip()[:150], request.form.get("body", "").strip()[:4000]
        kind = request.form.get("kind", "news")
        if not title or not body:
            flash("Please add a title and a message.")
            return redirect(url_for("web.admin_news"))
        fid = ""
        blob = read_image_upload("image")
        if blob:
            fid = tg_upload_photo(blob, f"📎 News image: {title}") or ""
            if not fid:
                flash("The picture could not be uploaded, so the post was published without it.")
        db().execute("INSERT INTO news_posts(title,body,kind,pinned,image_file_id) VALUES(?,?,?,?,?)",
                     (title, body, kind if kind in ("news", "giveaway", "offer") else "news",
                      1 if request.form.get("pinned") else 0, fid))
        db().commit()
        push_all_customers("📰 " + title[:60], body[:120], "/news")
        flash("Published.")
        return redirect(url_for("web.news"))
    return admin_page("News", """<h2>Post news / giveaway</h2>
<form method="post" enctype="multipart/form-data" class="card" style="padding:16px"><input type="hidden" name="csrf" value="{{ csrf }}">
<label class="l">Type</label><select name="kind"><option value="news">News</option><option value="giveaway">Giveaway</option><option value="offer">Offer</option></select>
<label class="l">Title</label><input name="title" required><label class="l">Message</label><textarea name="body" rows="6" required></textarea>
<label class="l">Picture (optional)</label><input type="file" name="image" accept="image/*">
<label class="opt" style="margin-top:12px"><input type="checkbox" name="pinned" value="1"><span>Pin to top</span></label>
<p><button class="btn gold block">Publish</button></p></form>
<p class="mut small">To delete a post or a comment, open it in the News tab and use the trash button.</p>""")


@bp.post("/admin/news/<int:nid>/delete")
@admin_required
def admin_news_delete(nid):
    d = db()
    d.execute("DELETE FROM news_comments WHERE post_id=?", (nid,))
    d.execute("DELETE FROM news_likes WHERE post_id=?", (nid,))
    d.execute("DELETE FROM news_posts WHERE id=?", (nid,))
    d.commit()
    flash("Post deleted.")
    return redirect(url_for("web.news"))


# ------------------------------------------------------------------ settings
@bp.route("/admin/settings", methods=["GET", "POST"])
@admin_required
def admin_settings():
    if request.method == "POST":
        set_setting("discount_percent", to_int(request.form.get("discount"), 0, 0, 90))
        for m in DELIVERY:
            set_setting(f"delivery_fee_{m}", to_int(request.form.get(f"fee_{m}"), 0, 0))
        set_setting("accepting_orders", "1" if request.form.get("accepting") else "0")
        set_setting("welcome_message", request.form.get("welcome", "").strip()[:700])
        for field, key in (("logo", "web_logo"), ("flyer", "web_flyer")):
            blob = read_image_upload(field)
            if blob:
                fid = tg_upload_photo(blob, f"📎 App {field}")
                if fid:
                    set_setting(key, fid)
                else:
                    flash(f"The {field} could not be uploaded. Try again.")
        if request.form.get("remove_flyer"):
            set_setting("web_flyer", "")
        flash("Settings saved.")
        return redirect(url_for("web.admin_settings"))
    return admin_page("Settings", """<h2>Settings</h2>
<form method="post" enctype="multipart/form-data" class="card" style="padding:16px"><input type="hidden" name="csrf" value="{{ csrf }}">
<label class="opt"><input type="checkbox" name="accepting" value="1" {{ 'checked' if accepting }}><span>Accepting new orders</span></label>
<label class="l">Store-wide discount (%) — 0 switches it off</label><input name="discount" value="{{ discount }}" inputmode="numeric">
<label class="l">Delivery fees (₦, 0 = free / confirmed later)</label>
{% for k,v in dm.items() %}<div class="row" style="flex-wrap:nowrap;margin-bottom:6px"><span class="grow small">{{ v }}</span><input name="fee_{{ k }}" value="{{ fees[k] }}" inputmode="numeric" style="max-width:130px"></div>{% endfor %}
<label class="l">Telegram welcome message (the shop name and tagline are added automatically)</label><textarea name="welcome" rows="4">{{ welcome }}</textarea>
<label class="l">App logo — becomes the app icon and the opening screen (square works best)</label><input type="file" name="logo" accept="image/*">
<label class="l">Flyer — shown on the Create account / Log in page (AD FASHION HIJABS AND MORE)</label><input type="file" name="flyer" accept="image/*">
{% if has_flyer %}<label class="opt" style="margin-top:8px"><input type="checkbox" name="remove_flyer" value="1"><span>Remove current flyer</span></label>{% endif %}
<p><button class="btn gold block">Save settings</button></p></form>
<p class="mut small">After changing the logo, remove the app from the phone and install it again to refresh the home-screen icon.</p>""",
                      accepting=setting("accepting_orders", "1") != "0", discount=discount_pct(), dm=DELIVERY,
                      fees={k: delivery_fee(k) for k in DELIVERY}, welcome=setting("welcome_message"),
                      has_flyer=bool(setting("web_flyer")))


# ------------------------------------------------------------------ customers
THANKS_DEFAULT = ("Assalamu alaikum {name}, thank you for joining the AD FASHION SHOP app! 💛 "
                  "We appreciate you. Browse our hijabs, jilbabs, textiles and more anytime. - AD FASHION HIJABS & MORE, Bauchi")


def _personalise(text, full_name):
    """Put the customer's first name into the message. If the text has no {name}, a greeting with the name is added."""
    first = (full_name or "").strip().split(" ")[0] or "dear customer"
    return text.replace("{name}", first) if "{name}" in text else f"Assalamu alaikum {first}, {text}"


@bp.route("/admin/thanks", methods=["GET", "POST"])
@admin_required
def admin_thanks():
    if request.method == "POST":
        act = request.form.get("act")
        text = request.form.get("text", "").strip()[:700] or THANKS_DEFAULT
        set_setting("thanks_text", text)
        if act == "notify":                      # in-app + phone notification to every customer at once
            rows = db().execute("SELECT id,name FROM web_users").fetchall()
            for r in rows:
                push_users([r["id"]], "💛 Thank you", _personalise(text, r["name"]), "/", tag="thanks")
            flash(f"Thank-you notification sent to {len(rows)} customers.")
        else:
            flash("Message saved.")
        return redirect(url_for("web.admin_thanks"))
    rows = db().execute("""SELECT u.id,u.name,u.phone,u.created_at,w.sent_at FROM web_users u
                           LEFT JOIN wa_sent w ON w.user_id=u.id ORDER BY (w.sent_at IS NOT NULL), u.id DESC""").fetchall()
    return admin_page("Thank you", """<h2>Thank-you messages</h2>
<form method="post" class="card" style="padding:14px"><input type="hidden" name="csrf" value="{{ csrf }}">
<label class="l">Your message. The customer's name is added automatically (write {name} where you want it; if you leave it out, the message starts with "Assalamu alaikum NAME,")</label>
<textarea id="tt" name="text" rows="5">{{ text }}</textarea>
<div class="row" style="margin-top:8px"><button class="btn alt sm" name="act" value="save">Save message</button>
<button class="btn gold sm" name="act" value="notify" onclick="return confirm('Send this as an app notification to all customers?')">🔔 Send to everyone in the app</button></div></form>
<h3 style="margin-top:16px">Send on WhatsApp ({{ rows|selectattr('sent_at')|list|length }} of {{ rows|length }} sent)</h3>
<p class="mut small">Tap a name's button. WhatsApp opens with the message ready for that person. Just press send.</p>
{% for u in rows %}<div class="card" id="u{{ u['id'] }}" style="padding:12px;margin-bottom:8px;{{ 'opacity:.55;' if u['sent_at'] }}"><div class="row between" style="flex-wrap:nowrap">
<div><b>{{ u['name'] }}</b><div class="small mut">{{ u['phone'] or 'no phone number' }}</div></div>
{% if u['phone'] %}<a class="btn wa sm" data-wa="1" data-uid="{{ u['id'] }}" data-name="{{ u['name'].split(' ')[0] }}" data-ph="{{ u['phone']|replace('+','') }}" href="#" target="_blank" rel="noopener"><span class="st">{{ '✓ Sent · again' if u['sent_at'] else 'WhatsApp' }}</span></a>{% endif %}</div></div>{% endfor %}
<script>
document.querySelectorAll('[data-wa]').forEach(function(a){a.addEventListener('click',function(){
 var raw=document.getElementById('tt').value;var m=raw.indexOf('{name}')>-1?raw.replace(/\\{name\\}/g,a.dataset.name):('Assalamu alaikum '+a.dataset.name+', '+raw);
 a.href='https://wa.me/'+a.dataset.ph+'?text='+encodeURIComponent(m);
 fetch('/admin/thanks/'+a.dataset.uid+'/mark',{method:'POST',credentials:'same-origin',headers:{'X-CSRF':'{{ csrf }}'}});
 a.querySelector('.st').textContent='✓ Sent · again';document.getElementById('u'+a.dataset.uid).style.opacity='.55';});});
</script>""", rows=rows, text=setting("thanks_text", THANKS_DEFAULT))


@bp.post("/admin/thanks/<int:uid>/mark")
@admin_required
def admin_thanks_mark(uid):
    db().execute("INSERT INTO wa_sent(user_id) VALUES(?) ON CONFLICT(user_id) DO UPDATE SET sent_at=CURRENT_TIMESTAMP", (uid,))
    db().commit()
    return ("", 204)


# ================================================================== SOCIAL SHARING (Facebook Page + Instagram)
GRAPH = "https://graph.facebook.com/v21.0"


IG_GRAPH = "https://graph.instagram.com/v21.0"


def _graph(method, path, params, base=None):
    """Call Meta's Graph API. Returns the JSON answer or raises RuntimeError with Meta's own message."""
    data = urllib.parse.urlencode(params)
    req = urllib.request.Request((base or GRAPH) + path + ("?" + data if method == "GET" else ""),
                                 data=None if method == "GET" else data.encode(), method=method)
    try:
        out = json.loads(urllib.request.urlopen(req, timeout=40).read() or b"{}")
        if method == "POST":
            _meta_login_ok()
        return out
    except urllib.error.HTTPError as e:
        code = None
        try:
            err = json.loads(e.read() or b"{}").get("error", {})
            msg, code = err.get("message"), err.get("code")
        except Exception:
            msg = None
        low = (msg or "").lower()
        if code == 190 or "access token" in low or "session has been invalidated" in low:
            _meta_login_bad(msg or "")
        raise RuntimeError(msg or f"Meta answered HTTP {e.code}")
    except Exception as e:
        raise RuntimeError(str(e) or "Could not reach Facebook")


def _meta_login_bad(msg):
    """Facebook cancelled the login. Remember it (the admin screens show a red notice) and tell the admin, at most every 6 hours."""
    try:
        prev = setting("meta_login_bad", "")
        set_setting("meta_login_bad", f"{int(time.time())}|{msg[:140]}")
        if not prev or time.time() - (to_int(prev.split("|")[0], 0) or 0) > 6 * 3600:
            push_admins("⚠️ Facebook login expired", "Open Share, then Connect, and paste a new token to post again.", url="/admin/share/connect", tag="metalogin")
    except Exception:
        pass


def _meta_classify(msg):
    """Which box is wrong, from Facebook's own words: 'app_id', 'secret', 'token' or '' when unclear."""
    m = (msg or "").lower()
    if "application id" in m or "app id" in m or "invalid application" in m or "app_id" in m:
        return "app_id"
    if "client secret" in m or "app secret" in m or "secret" in m or "appsecret" in m:
        return "secret"
    if "access token" in m or "oauth" in m or "session" in m or "token" in m:
        return "token"
    return ""


def _meta_login_ok():
    try:
        if setting("meta_login_bad", ""):
            set_setting("meta_login_bad", "")
    except Exception:
        pass


def _meta_bad():
    v = setting("meta_login_bad", "") if has_request_context() else ""
    return v.split("|", 1)[1] if "|" in v else ("" if not v else "login expired")


def _meta_app():
    """(App ID, App Secret): from Railway variables if set there, else the ones saved in the app. Never shown on any page."""
    return ((os.environ.get("META_APP_ID") or setting("meta_app_id", "") or "").strip(),
            (os.environ.get("META_APP_SECRET") or setting("meta_app_secret", "") or "").strip())


def social_ready():
    return {"fb": bool(setting("meta_page_token") and setting("meta_fb_page_id")),
            "ig": bool((setting("meta_ig_token") or setting("meta_page_token")) and setting("meta_ig_id"))}


def _ig_target():
    """(base_url, token) for Instagram: the Instagram-only login if connected, else the Facebook-page login."""
    if setting("meta_ig_token"):
        return IG_GRAPH, setting("meta_ig_token")
    return GRAPH, setting("meta_page_token")


def refresh_page_info(force=False):
    """Pick up a renamed Facebook Page (or Instagram username) without reconnecting. Checked at most every 6 hours."""
    if not setting("meta_page_token") or not setting("meta_fb_page_id"):
        return
    try:
        if not force and time.time() - float(setting("meta_info_at") or 0) < 6 * 3600:
            return
    except ValueError:
        pass
    try:
        d = _graph("GET", f"/{setting('meta_fb_page_id')}",
                   {"fields": "name,instagram_business_account{id,username}", "access_token": setting("meta_page_token")})
        if d.get("name"):
            set_setting("meta_page_name", d["name"])
        ig = d.get("instagram_business_account") or {}
        if ig.get("username") and not setting("meta_ig_token"):
            set_setting("meta_ig_name", ig["username"])
        set_setting("meta_info_at", time.time())
    except RuntimeError:
        pass


def refresh_ig_token():
    """Instagram-only tokens last 60 days; renew quietly once they are 30+ days old."""
    tok, at = setting("meta_ig_token"), setting("meta_ig_token_at")
    if not tok or not at:
        return
    try:
        age = time.time() - float(at)
    except ValueError:
        return
    if age < 30 * 86400:
        return
    try:
        r = _graph("GET", "/refresh_access_token", {"grant_type": "ig_refresh_token", "access_token": tok}, base=IG_GRAPH)
        if r.get("access_token"):
            set_setting("meta_ig_token", r["access_token"])
            set_setting("meta_ig_token_at", time.time())
    except RuntimeError:
        pass


def _pub_sig(fid):
    from flask import current_app
    import hmac
    return hmac.new(current_app.secret_key.encode() if isinstance(current_app.secret_key, str) else current_app.secret_key,
                    fid.encode(), hashlib.sha256).hexdigest()[:24]


def site_base():
    if poster_mode():                       # the posting host serves its own pictures and videos to Facebook and Instagram
        own = (os.environ.get("POSTER_PUBLIC_URL") or os.environ.get("RENDER_EXTERNAL_URL") or setting("pw_self", "")).rstrip("/")
        if own:
            return own
    env = os.environ.get("SITE_URL")
    if env:
        return env.rstrip("/")
    if has_request_context():
        return request.host_url.rstrip("/")
    return (setting("site_seen") or "").rstrip("/")


def pub_img_url(fid, fit=False, cover=False):
    base = site_base()
    return f"{base}/pubimg/{_pub_sig(fid)}/{fid}.jpg" + ("?fit=916" if cover else ("?fit=45" if fit else ""))


def reel_cover_image(im):
    """9:16 cover for a Reel: the whole product picture over a soft blurred copy of itself, so the Instagram grid
    shows the product (not a black first frame)."""
    from PIL import Image, ImageFilter, ImageEnhance
    W, H = 1080, 1920
    im = im.convert("RGB")
    sc = max(W / im.width, H / im.height)
    bg = im.resize((max(W, int(im.width * sc + .5)), max(H, int(im.height * sc + .5))))
    l, t = (bg.width - W) // 2, (bg.height - H) // 2
    bg = bg.crop((l, t, l + W, t + H)).filter(ImageFilter.GaussianBlur(38))
    bg = ImageEnhance.Brightness(bg).enhance(0.55)
    fg_sc = min(W / im.width, 1500 / im.height)
    fg = im.resize((max(1, int(im.width * fg_sc)), max(1, int(im.height * fg_sc))))
    bg.paste(fg, ((W - fg.width) // 2, (H - fg.height) // 2))
    return bg


_BRAND_LOGO = {}


def _brand_logo_small():
    """The shop logo as a small round emblem, cached until the logo is changed."""
    key = setting("web_logo") or "default"
    if _BRAND_LOGO.get("key") != key:
        from PIL import Image, ImageDraw
        em = None
        try:
            lg = _logo_image()
            if lg is not None:
                side = min(lg.size)
                w, h = lg.size
                sq = lg.convert("RGB").crop(((w - side) // 2, (h - side) // 2, (w + side) // 2, (h + side) // 2)).resize((320, 320), Image.LANCZOS)
                m = Image.new("L", (1280, 1280), 0)
                ImageDraw.Draw(m).ellipse([0, 0, 1279, 1279], fill=255)
                sq.putalpha(m.resize((320, 320), Image.LANCZOS))
                _BRAND_LOGO["big"] = sq
                em = sq.resize((104, 104), Image.LANCZOS)
        except Exception:
            em = None
        _BRAND_LOGO.update(key=key, img=em)
    return _BRAND_LOGO.get("img")


def place_round_logo(im, big, calm=30):
    """Put the round logo in the calmest corner of the picture, only if that corner is plain enough
    (a wall, a studio background). A busy picture is left alone, so the logo never hides the product."""
    from PIL import Image, ImageDraw, ImageStat
    if big is None:
        return im
    im = im.convert("RGB")
    W, H = im.size
    d = max(70, int(min(W, H) * 0.17))
    mg = max(12, int(min(W, H) * 0.035))
    spots = {"tl": (mg, mg), "tr": (W - mg - d, mg), "bl": (mg, H - mg - d), "br": (W - mg - d, H - mg - d)}
    best, score = None, 1e9
    for k, (x, y) in spots.items():
        reg = im.crop((x - mg // 2, y - mg // 2, x + d + mg // 2, y + d + mg // 2)).convert("L")
        sd = ImageStat.Stat(reg).stddev[0]
        if sd < score:
            best, score = (x, y), sd
    if best is None or score > calm:
        return im
    out = im.copy()
    lg = big.resize((d, d), Image.LANCZOS)
    ring = Image.new("RGBA", (d + 8, d + 8), (0, 0, 0, 0))
    ImageDraw.Draw(ring).ellipse([0, 0, d + 7, d + 7], fill=(214, 168, 64, 255))
    out.paste(ring, (best[0] - 4, best[1] - 4), ring)
    out.paste(lg.convert("RGB"), best, lg.split()[-1])
    return out


def brand_frame(im, emblem):
    """Every photo that is shared sits in a 4:5 frame with a slim brand strip at the bottom that holds the logo,
    so the logo never covers the product and nothing is cropped."""
    from PIL import Image, ImageDraw
    W, H, S = 1080, 1350, 130
    im = place_round_logo(im.convert("RGB"), _BRAND_LOGO.get("big"))
    area = H - S
    sc = min(W / im.width, area / im.height)
    pic = im.resize((max(1, int(im.width * sc)), max(1, int(im.height * sc))), Image.LANCZOS)
    canvas = Image.new("RGB", (W, H), "white")
    canvas.paste(pic, ((W - pic.width) // 2, (area - pic.height) // 2))
    d = ImageDraw.Draw(canvas)
    gold = (214, 168, 64)
    d.rectangle([0, area, W, H], fill=(14, 14, 14))
    d.rectangle([0, area, W, area + 4], fill=gold)
    x = 36
    if emblem is not None:
        canvas.paste(emblem.convert("RGB"), (x, area + 4 + (S - 4 - 104) // 2), emblem.split()[-1])
        x += 104 + 26
    d.text((x, area + 22), "AD FASHION SHOP", font=_font(44), fill=gold)
    d.text((x, area + 80), "Modesty  •  Elegance  •  Quality", font=_font(26, bold=False), fill=(205, 205, 205))
    return canvas


@bp.get("/pubimg/<sig>/<path:fid>.jpg")
def pubimg(sig, fid):
    """Public (signed) picture link. Instagram and Facebook download the photo from here when you post."""
    import hmac
    if not hmac.compare_digest(sig, _pub_sig(fid)):
        abort(404)
    with _share_tmp():
        path = fetch_file(fid)
    if not path:
        abort(404)
    try:
        from PIL import Image
        im = Image.open(path).convert("RGB")
        w, h = im.size
        if request.args.get("fit") == "916":     # Reel cover picture
            buf = io.BytesIO(); reel_cover_image(im).save(buf, "JPEG", quality=88)
            return Response(buf.getvalue(), mimetype="image/jpeg", headers={"Cache-Control": "public, max-age=3600"})
        buf = io.BytesIO(); brand_frame(im, _brand_logo_small()).save(buf, "JPEG", quality=90)
        return Response(buf.getvalue(), mimetype="image/jpeg", headers={"Cache-Control": "public, max-age=3600"})
    except Exception:
        return send_file(path, mimetype="image/jpeg", max_age=3600)


# ---- automatic captions (no writing needed). Each kind of product has its own tone.
# Hijabs and jilbabs share one "modest wear" voice; textiles, watches, shoes, caps, eyewear and other accessories each have theirs.
_TONES = {
    "modest": ([
        "✨ New hijab alert! Meet the {name}.", "🧕🏽 Modesty, elegance, comfort: the {name} is here.",
        "💫 Your next favourite piece: {name}.", "🌸 Soft, stylish and beautiful: {name}.",
        "🤍 Wrap yourself in grace with the {name}.", "👑 Queens, meet the {name}.",
        "🌷 Simple. Classy. Yours: {name}.", "💖 Look elegant every single day with the {name}.",
        "🌟 Fresh drop: the {name}.", "🖤 Elegance in every stitch: {name}.",
        "✨ Dress modestly, look stunning: {name}.", "🤲🏽 Graceful from head to toe: {name}."],
        ["Limited stock, so don't wait!", "Order yours today. 💛", "Tap, choose your colour and order! 💛",
         "Beautiful quality you can trust. 💛", "Ready for delivery anywhere in Nigeria. 🚚",
         "Grab yours before it sells out! 🏃🏽‍♀️", "Your size, your colour, your style. 💛", "Loved by our customers. Be next! 🌟"],
        ["#ADFashion #ADFashionHijabs #Hijab #Jilbab #ModestFashion #BauchiFashion #NigeriaFashion #HijabStyle",
         "#ADFashionHijabs #ModestStyle #HijabFashion #HijabNigeria #ModestWear #ArewaFashion #BauchiBusiness",
         "#ADFashion #AbayaStyle #JilbabStyle #HijabLover #ModestOutfit #NorthernNigeria #FashionNG"]),
    "fabric": ([
        "🧵 Premium fabric just arrived: {name}.", "✂️ Tailors and stylists, look at this: {name}.",
        "🪡 Sew something beautiful with our {name}.", "🌟 Rich texture, rich colour: {name} is in stock.",
        "👔 Your next outfit starts here: {name}.", "🧶 Feel the quality: {name}.",
        "📏 Cut to the length you need: {name}.", "🎉 Owambe ready? Get the {name}.",
        "💎 Fabric that makes the tailor smile: {name}.", "🛍️ Fresh roll in store: {name}.",
        "🧵 Looking for quality material? Meet {name}.", "✨ Make your own style with {name}."],
        ["Tell us how many yards you need and we'll cut it. ✂️", "Buy by the yard or by the trouser. 📏",
         "Perfect for weddings, Sallah and special days. 🎊", "Quality your tailor will love. 🧵",
         "Order the exact length you want. 💛", "Delivered to you anywhere in Nigeria. 🚚",
         "Stock moves fast, so order early! 🏃🏽", "Plenty of colours and lengths to choose from. 🎨"],
        ["#ADFashion #Fabric #Textiles #NigeriaFabrics #BauchiFabrics #ShaddaFabric #TailorsOfNigeria #FabricStore",
         "#ADFashion #SwissFabric #Cashmere #OwambeFabric #FabricVendor #SewingNigeria #ArewaFabrics",
         "#ADFashion #FabricByTheYard #AsoEbi #NigerianTailors #QualityFabric #BauchiBusiness"]),
    "watch": ([
        "⌚ Time to shine: the {name}.", "🕰️ Class on your wrist: {name}.", "✨ Be on time, in style: {name}.",
        "⌚ Every second looks good with the {name}.", "💎 Upgrade your wrist: {name}.",
        "🔥 Clean, sharp and ready: {name}.", "🕒 Your wrist deserves this: {name}.",
        "⌚ A gift that never goes out of style: {name}.", "👑 Wear confidence: {name}.",
        "🌟 New on the shelf: {name}.", "⏱️ Details that stand out: {name}.", "🎁 Looking for a gift? Meet the {name}."],
        ["Perfect for gifting. 🎁", "Limited pieces, so don't wait! ⏳", "Order today and wear it tomorrow. 💛",
         "Looks even better in person. 😍", "Ready for delivery anywhere in Nigeria. 🚚",
         "Message us to order. 💬", "Make it yours today. ⌚", "Be the one they ask about. 😎"],
        ["#ADFashion #Watches #WristWatch #WatchLover #MensWatch #WatchesNigeria #BauchiBusiness #Style",
         "#ADFashion #WatchStyle #WristGame #LuxuryLook #WatchCollection #NigeriaFashion #GiftIdeas",
         "#ADFashion #WatchOfTheDay #TimeIsStyle #FashionAccessories #ShopLocal #BauchiState"]),
    "shoes": ([
        "👞 Step out in style: the {name}.", "👠 Walk in with confidence: {name}.", "✨ Comfort you can feel with every step: {name}.",
        "🔥 New pair alert: {name}.", "👟 Your feet deserve the {name}.", "💫 Fresh pair, fresh vibes: {name}.",
        "🌟 Just in: the {name}.", "👞 Clean look, comfortable fit: {name}.", "💖 From work to weekend: {name}.",
        "🛍️ New pair in store: {name}.", "👑 Walk like you own the place: {name}.", "✨ Meet your next favourite pair: {name}."],
        ["Choose your size and order! 💛", "Comfortable all day long. 😌", "Sizes go fast, so order now! 🏃🏽",
         "Tell us your size and we'll sort you out. 📏", "Ready for delivery anywhere in Nigeria. 🚚",
         "Message us to order. 💬", "Quality that lasts. 💛", "Make a statement, one step at a time. ✨"],
        ["#ADFashion #Shoes #FootwearNigeria #ShoeLover #ShoeGame #BauchiBusiness #NigeriaFashion #StepUp",
         "#ADFashion #NewShoes #ShoesOfInstagram #FashionNG #ShopLocal #ShoeStore",
         "#ADFashion #FootwearFashion #ShoeStyle #ComfortAndStyle #BauchiState"]),
    "caps": ([
        "🧢 Top it off with the {name}.", "😎 Cap game strong: {name}.", "🔥 New cap alert: {name}.",
        "🧢 Keep it clean and simple: {name}.", "✨ The finishing touch: {name}.", "🌟 Fresh on the shelf: {name}.",
        "🧢 Cool, simple, comfortable: {name}.", "👑 Wear it your way: {name}.", "💫 Your outfit needs this: {name}.",
        "☀️ Sun out, cap on: {name}.", "🎯 Easy to style, easy to love: {name}.", "🛍️ New in store: {name}."],
        ["Choose yours and order today! 💛", "Goes with almost everything. 😉", "Ready for delivery anywhere in Nigeria. 🚚",
         "Limited stock, so don't wait! ⏳", "Message us to order. 💬", "Great as a gift too. 🎁",
         "Comfortable all day long. 😌", "Pick your colour and grab it! 🎨"],
        ["#ADFashion #Caps #CapGame #CapStyle #FashionNG #BauchiBusiness #StreetStyle",
         "#ADFashion #NewCap #HeadWear #StyleNigeria #ShopLocal #BauchiState",
         "#ADFashion #CapCollection #MensStyle #WomenStyle #FashionAccessories"]),
    "eyewear": ([
        "🕶️ Cool looks start here: the {name}.", "😎 See and be seen: {name}.", "✨ Add a little swag: {name}.",
        "🌞 Sun out? Put on the {name}.", "🕶️ Frame your style with {name}.", "🔥 New shades alert: {name}.",
        "💎 Small piece, big style: {name}.", "🌟 Fresh in store: {name}.", "😎 Bring the confidence: {name}.",
        "🕶️ Your new favourite pair: {name}.", "👑 Style it up: {name}.", "🛍️ Just landed: {name}."],
        ["Perfect for the sun and for the style. ☀️", "Order yours today! 💛", "Limited pieces available. ⏳",
         "Ready for delivery anywhere in Nigeria. 🚚", "Message us to order. 💬", "A great gift idea. 🎁",
         "Looks good on everyone. 😎", "Complete your look today. ✨"],
        ["#ADFashion #Goggles #Sunglasses #Shades #EyewearStyle #BauchiBusiness #FashionNG",
         "#ADFashion #SunglassesStyle #CoolLook #ShopLocal #FashionAccessories #BauchiState",
         "#ADFashion #NewShades #StyleGoals #EyewearFashion #NigeriaFashion"]),
    "accessory": ([
        "✨ The finishing touch you need: {name}.", "💎 Small details, big impact: {name}.", "🛍️ New in store: {name}.",
        "🌟 Complete your look with the {name}.", "🔥 Just landed: {name}.", "🎁 Treat yourself to the {name}.",
        "💫 Style it your way: {name}.", "👑 Little extra, lots of class: {name}.", "🌸 Meet the {name}.",
        "✨ You'll want this one: {name}.", "💖 Add some magic to your outfit: {name}.", "🌷 New arrival: {name}."],
        ["Order yours today! 💛", "A perfect gift idea. 🎁", "Limited stock, so don't wait! ⏳",
         "Ready for delivery anywhere in Nigeria. 🚚", "Message us to order. 💬", "Quality you can trust. 💛",
         "Looks even better in person. 😍", "Grab it before it's gone! 🏃🏽"],
        ["#ADFashion #FashionAccessories #StyleNigeria #BauchiBusiness #ShopLocal #NewArrival #GiftIdeas",
         "#ADFashion #AccessoriesLover #FashionNG #BauchiState #StyleGoals #ShopSmall",
         "#ADFashion #OutfitDetails #FashionFinds #NigeriaFashion #BauchiFashion"]),
    "default": ([
        "✨ Just in: {name}!", "🛍️ Now available at AD FASHION: {name}.", "💫 Don't miss the {name}.",
        "🌟 Look what's new: {name}.", "💖 Treat yourself to the {name}.", "🔥 New in store: {name}.",
        "🌸 Meet the {name}.", "👑 Style that speaks: {name}.", "🤍 Quality you can feel: {name}.",
        "🌷 Fresh arrival: {name}.", "🎉 Something new for you: {name}.", "💎 Just landed: {name}."],
        ["Limited stock, so don't wait!", "Order yours today. 💛", "Quality you can trust. 💛",
         "Ready for delivery anywhere in Nigeria. 🚚", "Message us to order. 💬", "Be among the first to get it! 🌟",
         "Make it yours today. ✨", "Loved by our customers. Be next! 🌟"],
        ["#ADFashion #ADFashionHijabs #NewArrival #BauchiBusiness #ShopLocal #NigeriaFashion #BauchiFashion",
         "#ADFashion #FashionNG #ShopSmall #BauchiState #StyleNigeria #NewIn",
         "#ADFashion #FashionFinds #NigerianBusiness #ArewaFashion #ShopNow"]),
}
_ORDER_IG = ["📲 Order on our app (link in bio)", "🛒 Shop it on our app, link in bio", "📲 Tap the link in bio to order",
             "🛍️ Order from our app, link in bio"]
_ORDER_FB = ["📲 Order on our app: {site}", "🛒 Shop it on our app: {site}", "🛍️ Order here: {site}", "📲 Get yours on the app: {site}"]


def tone_of(p):
    """Which voice a product gets, from its category first, then its name."""
    def look(t):
        t = (t or "").lower()
        for key, pat in (("modest", r"hijab|jilbab|abaya|niqab|khimar|veil"), ("watch", r"watch"),
                         ("shoes", r"shoe|sandal|slipper|sneaker|heel"), ("caps", r"(^|[^a-z])caps?([^a-z]|$)"),
                         ("eyewear", r"goggle|sunglass|glasses|shades"),
                         ("fabric", r"textile|fabric|shadda|cashmere|swiss|osaka|lace|atamfa|ankara|material|brocade"),
                         ("accessory", r"accessor|^more$|\bmore\b|bag|perfume|jewel|ring|necklace|bracelet|scarf|belt")):
            if re.search(pat, t):
                return key
        return None
    try:
        sub = p["subcategory"]
    except (KeyError, IndexError):
        sub = ""
    return look(f"{p['category'] or ''} {sub or ''}") or look(p["name"]) or "default"


def _norm(t):
    return re.sub(r"\s+", " ", (t or "").strip().lower())


def used_captions(pid, label):
    rows = db().execute("SELECT caption FROM social_posts WHERE product_id=? AND platform=? AND status='ok' AND caption!=''",
                        (pid, label)).fetchall()
    return {_norm(r[0]) for r in rows}


def _recent_styles(tone, label, limit=60):
    """Opening lines and closing lines used by the latest posts (any product) in this tone, newest first."""
    openers, enders, _ = _TONES[tone]
    ops, ens = [], []
    rows = db().execute("""SELECT s.caption, p.name FROM social_posts s JOIN products p ON p.id=s.product_id
                           WHERE s.platform=? AND s.status='ok' AND s.caption!='' ORDER BY s.id DESC LIMIT ?""", (label, limit)).fetchall()
    for cap, name in rows:
        oi = next((i for i, o in enumerate(openers) if cap.startswith(o.replace("{name}", name or ""))), None)
        if oi is None:
            continue
        ops.append(oi)
        ens.append(next((i for i, e in enumerate(enders) if e in cap), None))
    return ops, ens


def fresh_caption(p, plat, start=0):
    """A caption this product never used on this platform, and (when possible) with an opening and closing line
    that the latest posts of other products did not use."""
    label = "Facebook" if plat == "fb" else "Instagram"
    used = used_captions(p["id"], label)
    tone = tone_of(p)
    recent_o, recent_e = _recent_styles(tone, label)
    avoid_o, avoid_e = set(recent_o[:6]), set(recent_e[:4])
    openers, enders, _ = _TONES[tone]
    n, cap = start, ""
    for k in range(500):
        cap, oi, ei = _build(p, plat, n)
        fresh = _norm(cap) not in used
        varied = oi not in avoid_o and ei not in avoid_e
        if fresh and (varied or k >= 150):
            return cap
        n += 1
    return cap + "\n\n🗓️ " + time.strftime("%d %b %Y, %H:%M")


def _build(p, platform, shuffle=0):
    import random
    rnd = random.Random(f"{p['id']}-{shuffle}")
    tone = tone_of(p)
    openers, enders, tags = _TONES[tone]
    oi, ei = rnd.randrange(len(openers)), rnd.randrange(len(enders))
    lines = [openers[oi].replace("{name}", p["name"])]
    desc = re.sub(r"\s+", " ", (p["description"] or "").strip())
    if desc and platform != "wa":                           # the WhatsApp group caption: name, prices, number only
        lines.append(desc[:140].rstrip() + ("…" if len(desc) > 140 else ""))
    fp = fabric_prices(p["id"])
    if fp:
        lines.append("\n".join((f"• {money(v)} per {UNIT_WORD[k]}" if is_unit_key(k) else f"• {FABRIC_NAME[k]}: {money(v)}")
                               for k, v in fp.items()))
    elif p["price"]:
        lines.append(f"💰 {money(p['price'])}")
    pct = discount_pct()
    if pct:
        lines.append(f"🎉 {pct}% OFF right now!")
    lines.append(enders[ei])
    wa = CFG.get("WHATSAPP", "")
    site = site_base()
    if platform == "ig":
        lines.append(rnd.choice(_ORDER_IG) + (f" or WhatsApp {wa}" if wa else ""))
        lines.append("📍 Bauchi, Nigeria · Delivery nationwide")
        tag = re.sub(r"[^A-Za-z0-9]", "", p["name"])
        rest = [w for w in rnd.choice(tags).split() if w != "#ADFashion"]
        picked = ["#ADFashion"] + rnd.sample(rest, min(3, len(rest))) + ([f"#{tag}"] if tag else [])
        lines.append(" ".join(picked[:5]))                 # Instagram now allows at most 5 hashtags per post
    elif platform == "wa":                                  # WhatsApp group: no links at all, just the number to message
        lines.append(rnd.choice(_ORDER_WA) + (f" {'+' if not str(wa).startswith('+') else ''}{wa}" if wa else ""))
        lines.append("📍 Bauchi, Nigeria · Delivery nationwide")
    else:
        lines.append(rnd.choice(_ORDER_FB).format(site=site))
        if wa:
            lines.append(f"💬 WhatsApp: https://wa.me/{wa}")
        lines.append("📍 Bauchi, Nigeria · Delivery nationwide")
    return "\n\n".join(lines), oi, ei


_ORDER_WA = ["📲 To order, message us on WhatsApp:", "💬 Want it? Chat with us:", "🛍️ Order by WhatsApp:", "📩 Send us a message to order:",
             "✅ Ready to order? Message:", "📞 Order or ask anything on WhatsApp:", "🛒 Get yours, message us:", "💌 Reserve yours on WhatsApp:"]


def make_caption(p, platform, shuffle=0):
    return _build(p, platform, shuffle)[0]


# ---- Reel captions: very short, plus a few reachable hashtags (Instagram allows 5 at most)
_REEL_SHORT = {
    "modest": ["Pure elegance ✨", "Modesty looks good 🤍", "New drop 🧕🏽", "Queen vibes 👑", "Obsessed 😍", "Soft and stylish 🌸",
               "Grace in every layer 🤍", "{name} ✨", "Meet the {name} 💫", "Your next favourite 💖", "Wrapped in class 🧕🏽", "Simply beautiful 🌷"],
    "fabric": ["Fresh fabric 🧵", "Tailors, look! ✂️", "Quality you can feel 🧵", "New roll in 🛍️", "Sew your dream 💎", "{name} 🧵",
               "Owambe ready? 🎉", "Pick your yards 📏", "Rich texture 😍", "Meet the {name} ✨", "Fabric goals 🔥", "Made for your tailor 🪡"],
    "watch": ["Time to shine ⌚", "Wrist goals 🔥", "Class on the wrist 🕰️", "{name} ⌚", "Be on time, in style ✨", "Clean and sharp 😎",
              "Gift idea 🎁", "Meet the {name} ⌚", "Upgrade your wrist 💎", "Looks like money 💰", "Details that stand out ✨", "Wear confidence 👑"],
    "shoes": ["Step up 👞", "Fresh pair 🔥", "Walk in style 👠", "{name} 👟", "Comfort and class ✨", "New pair alert 🛍️",
              "Meet the {name} 👞", "Clean look 😎", "Own the room 👑", "Your next pair 💫", "Made to walk 💖", "Style from the ground up ✨"],
    "caps": ["Cap on 🧢", "Cap game strong 🔥", "Fresh cap 😎", "{name} 🧢", "Simple and cool ✨", "New in 🛍️",
             "Meet the {name} 🧢", "Top it off 👑", "Sun out, cap on ☀️", "Easy to style 😉", "Your next cap 💫", "Keep it clean ✨"],
    "eyewear": ["Cool shades 🕶️", "See and be seen 😎", "Frame your style ✨", "{name} 🕶️", "Sun ready ☀️", "New shades 🔥",
                "Meet the {name} 🕶️", "Small piece, big style 💎", "Bring the confidence 👑", "Your new pair 💫", "Swag added 😎", "Look sharp ✨"],
    "accessory": ["Finishing touch ✨", "Small detail, big style 💎", "New in 🛍️", "{name} ✨", "Complete the look 🌟", "Treat yourself 🎁",
                  "Meet the {name} 💫", "Little extra 👑", "You will want this 😍", "Style it your way 💖", "Just landed 🔥", "New arrival 🌷"],
    "default": ["New in ✨", "Just landed 🔥", "Meet the {name} 💫", "{name} ✨", "Treat yourself 💖", "Style that speaks 👑",
                "Fresh arrival 🌷", "Quality you can feel 🤍", "Look what is new 🛍️", "Something new 🎉", "Customer favourite 😍", "Don't miss this 💎"],
}
_REEL_NICHE = {
    "modest": ["#hijabfashion", "#modestfashion", "#hijabstyle", "#jilbab", "#hijabi", "#modestwear"],
    "fabric": ["#fabric", "#nigerianfabrics", "#asoebi", "#tailor", "#fabricstore", "#textiles"],
    "watch": ["#watches", "#watchesofinstagram", "#mensfashion", "#wristwatch", "#watchlover"],
    "shoes": ["#shoes", "#footwear", "#shoelover", "#shoesoftheday", "#fashionshoes"],
    "caps": ["#caps", "#capstyle", "#streetwear", "#hats", "#menswear"],
    "eyewear": ["#sunglasses", "#shades", "#eyewear", "#sunglassesstyle", "#fashionglasses"],
    "accessory": ["#accessories", "#fashionaccessories", "#fashionfinds", "#styleinspo", "#outfitdetails"],
    "default": ["#fashion", "#style", "#newarrival", "#shopsmall", "#fashionstyle"],
}
_REEL_PLACE = ["#nigeriafashion", "#naijafashion", "#arewa", "#northernnigeria", "#bauchi"]
_REEL_REACH = ["#reels", "#explore", "#fyp", "#trending", "#viral", "#reelsinstagram"]


def _reel_caption(p, n=0):
    import random
    rnd = random.Random(f"reel-{p['id']}-{n}")
    tone = tone_of(p)
    phrase = rnd.choice(_REEL_SHORT.get(tone, _REEL_SHORT["default"])).replace("{name}", p["name"])
    tags = ["#ADFashion"] + rnd.sample(_REEL_NICHE.get(tone, _REEL_NICHE["default"]), 2) + [rnd.choice(_REEL_PLACE), rnd.choice(_REEL_REACH)]
    return phrase + "\n\n" + " ".join(tags)


def fresh_reel_caption(p, plat, start=0):
    """Short Reel caption never used before for this product, and not starting like the last few posts of other products."""
    label = "Facebook" if plat == "fb" else "Instagram"
    used = used_captions(p["id"], label)
    recent = {r[0].split("\n")[0] for r in db().execute(
        "SELECT caption FROM social_posts WHERE status='ok' AND caption!='' ORDER BY id DESC LIMIT 6").fetchall()}
    n, cap = start, ""
    for k in range(300):
        cap = _reel_caption(p, n)
        if _norm(cap) not in used and (cap.split("\n")[0] not in recent or k >= 120):
            return cap
        n += 1
    return cap + " " + time.strftime("%d%b")


# ---- Location tag: every Facebook / Instagram post can carry a place (default: Bauchi). Best effort, never stops a post.
_LOC = threading.local()


def loc_id():
    """The Facebook place ID to tag, or '' when tagging is off or nothing is set."""
    if setting("loc_on", "1") != "1":
        return ""
    v = re.sub(r"\D", "", setting("loc_id", "") or "")
    return v if len(v) >= 5 else ""


def _lp(key):
    i = loc_id()
    return {key: i} if i and not getattr(_LOC, "off", False) else {}


def _loc_note(err=""):
    try:
        now = f"{datetime.now(LAGOS):%d %b %H:%M}"
        if err:
            set_setting("auto_err_loc", f"{now} {err}"[:300])
        else:
            set_setting("auto_last_loc", f"{now} tagged {setting('loc_name', 'place')}")
            set_setting("auto_err_loc", "")
    except Exception:
        pass


def _loc_retry(fn):
    """Run a posting function with the location. If the platform refuses the location, post again without it and say why."""
    @wraps(fn)
    def w(*a, **k):
        if not loc_id():
            return fn(*a, **k)
        try:
            r = fn(*a, **k)
            _loc_note()
            return r
        except RuntimeError as e:
            m = str(e).lower()
            if not any(x in m for x in ("location", "place", "invalid parameter")):
                raise
            _LOC.off = True
            try:
                r = fn(*a, **k)
            finally:
                _LOC.off = False
            _loc_note("Not tagged: " + str(e))
            return r
    return w


def loc_search(q):
    """Ask Facebook for places called q. Returns [(id, label)]; raises RuntimeError with Facebook's own words."""
    tok = setting("meta_page_token")
    if not tok:
        raise RuntimeError("Connect Facebook first.")
    d = _graph("GET", "/search", {"type": "place", "q": q, "fields": "id,name,location", "limit": "10", "access_token": tok})
    out = []
    for x in d.get("data", []):
        lo = x.get("location") or {}
        lab = x.get("name", "")
        extra = ", ".join(v for v in (lo.get("city"), lo.get("state"), lo.get("country")) if v)
        out.append((str(x.get("id", "")), lab + (f" · {extra}" if extra else "")))
    return out


# ---- Stories: every photo or Reel that goes to Facebook / Instagram is also put on that platform's Story (best effort, never stops the post)
def stories_on():
    return setting("story_on", "1") == "1"


def _story_note(label, err=""):
    try:
        now = f"{datetime.now(LAGOS):%d %b %H:%M}"
        if err:
            set_setting("auto_err_story", f"{now} {label}: {err}"[:300])
        else:
            set_setting("auto_last_story", f"{now} {label} Story posted")
            set_setting("auto_err_story", "")
    except Exception:
        pass


def _fb_story_photo(url):
    page, tok = setting("meta_fb_page_id"), setting("meta_page_token")
    pid = _graph("POST", f"/{page}/photos", {"url": url, "published": "false", "access_token": tok})["id"]
    _graph("POST", f"/{page}/photo_stories", {"photo_id": pid, "access_token": tok})


def _fb_story_video(url):
    page, tok = setting("meta_fb_page_id"), setting("meta_page_token")
    s = _graph("POST", f"/{page}/video_stories", {"upload_phase": "start", "access_token": tok})
    urllib.request.urlopen(urllib.request.Request(s["upload_url"], data=b"", method="POST",
                                                  headers={"Authorization": "OAuth " + tok, "file_url": url}), timeout=120).read()
    _graph("POST", f"/{page}/video_stories", {"upload_phase": "finish", "video_id": s["video_id"], "access_token": tok})


def _ig_story(url, video=False):
    base, tok = _ig_target()
    ig = setting("meta_ig_id")
    params = {"media_type": "STORIES", ("video_url" if video else "image_url"): url, "access_token": tok}
    cid = _graph("POST", f"/{ig}/media", params, base=base)["id"]
    _ig_wait(cid, tok, base, tries=70 if video else 45, pause=3 if video else 2)
    _ig_publish(ig, cid, tok, base)


def add_story(plat, url, video=False):
    """plat 'fb' or 'ig'. Runs after the normal post worked. Any failure is only noted, the post itself stays a success."""
    if not stories_on() or not url:
        return
    label = "Facebook" if plat == "fb" else "Instagram"
    try:
        if plat == "fb":
            (_fb_story_video if video else _fb_story_photo)(url)
        else:
            try:
                _ig_story(url, video)
            except RuntimeError as e:
                m = str(e).lower()
                if ("does not exist" in m or "unsupported post request" in m) and _ig_heal():
                    _ig_story(url, video)
                else:
                    raise
        _story_note(label)
    except Exception as e:
        _story_note(label, str(e))



@_loc_retry
def post_facebook(img_urls, caption):
    if isinstance(img_urls, str):
        img_urls = [img_urls]
    page, tok = setting("meta_fb_page_id"), setting("meta_page_token")
    if len(img_urls) == 1:
        r = _graph("POST", f"/{page}/photos", dict({"url": img_urls[0], "caption": caption, "access_token": tok}, **_lp("place")))
        add_story("fb", img_urls[0])
        return r.get("post_id") or r.get("id", "")
    ids = []
    for u in img_urls:                           # upload every photo unpublished, then attach them all to ONE post
        ids.append(_graph("POST", f"/{page}/photos", {"url": u, "published": "false", "access_token": tok})["id"])
    r = _graph("POST", f"/{page}/feed", dict({"message": caption, "access_token": tok,
                                          "attached_media": json.dumps([{"media_fbid": i} for i in ids])}, **_lp("place")))
    add_story("fb", img_urls[0])
    return r.get("id", "")


def _ig_wait(cid, tok, base, tries=45, pause=2):
    """Wait until Instagram has fetched and processed the picture or video. Never goes on while it is still working."""
    for _ in range(tries):
        st = _graph("GET", f"/{cid}", {"fields": "status_code", "access_token": tok}, base=base).get("status_code", "FINISHED")
        if st == "FINISHED":
            return
        if st in ("ERROR", "EXPIRED"):
            raise RuntimeError("Instagram could not use this picture or video.")
        time.sleep(pause)
    raise RuntimeError("Instagram is still processing the post. It will be tried again.")


def _ig_publish(ig, cid, tok, base):
    """Publish a finished container. Instagram sometimes says 'Media ID is not available' for a few seconds after a
    container is ready: wait and try again instead of failing."""
    last = None
    for n in range(5):
        try:
            return _graph("POST", f"/{ig}/media_publish", {"creation_id": cid, "access_token": tok}, base=base).get("id", "")
        except RuntimeError as e:
            last = e
            m = str(e).lower()
            if "not available" in m or "not ready" in m or "try again" in m or "2207027" in m:
                time.sleep(8)
                continue
            raise
    raise last


def _ig_heal():
    """Instagram says the account id does not exist: look it up again through the Facebook Page login and use that route.
    Returns True when something was corrected, so the post can be tried once more."""
    pt, pid = setting("meta_page_token"), setting("meta_fb_page_id")
    if not (pt and pid):
        return False
    for field in ("instagram_business_account{id,username}", "connected_instagram_account{id,username}"):
        try:
            d = _graph("GET", f"/{pid}", {"fields": field, "access_token": pt})
        except RuntimeError:
            continue
        ig = d.get("instagram_business_account") or d.get("connected_instagram_account") or {}
        if ig.get("id"):
            changed = str(ig["id"]) != setting("meta_ig_id") or bool(setting("meta_ig_token"))
            set_setting("meta_ig_id", str(ig["id"]))
            set_setting("meta_ig_name", ig.get("username", "") or setting("meta_ig_name"))
            set_setting("meta_ig_token", "")
            set_setting("meta_ig_token_at", "")
            return changed
    return False


def post_instagram(img_urls, caption):
    try:
        rid = _post_instagram(img_urls, caption)
    except RuntimeError as e:
        m = str(e).lower()
        if ("does not exist" in m or "unsupported post request" in m) and _ig_heal():
            rid = _post_instagram(img_urls, caption)
        else:
            raise
    add_story("ig", img_urls if isinstance(img_urls, str) else img_urls[0])
    return rid


@_loc_retry
def _post_instagram(img_urls, caption):
    if isinstance(img_urls, str):
        img_urls = [img_urls]
    base, tok = _ig_target()
    ig = setting("meta_ig_id")
    if len(img_urls) == 1:
        cid = _graph("POST", f"/{ig}/media", dict({"image_url": img_urls[0], "caption": caption, "access_token": tok}, **_lp("location_id")), base=base)["id"]
    else:                                        # swipe post (carousel): one container per photo, then one for the post
        kids = []
        for u in img_urls:
            kids.append(_graph("POST", f"/{ig}/media", {"image_url": u, "is_carousel_item": "true", "access_token": tok}, base=base)["id"])
        for k in kids:
            _ig_wait(k, tok, base)
        cid = _graph("POST", f"/{ig}/media", dict({"media_type": "CAROUSEL", "children": ",".join(kids),
                                              "caption": caption, "access_token": tok}, **_lp("location_id")), base=base)["id"]
    _ig_wait(cid, tok, base)
    return _ig_publish(ig, cid, tok, base)


def share_photos(pid):
    return [x["file_id"] for x in product_photos(pid) if not x["sold_out"]][:10]      # finished colours are not advertised


def do_share(p, picked, want, caps=None, auto=0):
    """Post one product (all chosen photos) to the wanted platforms. Returns a list of messages."""
    rdy, caps, out, pid = social_ready(), caps or {}, [], p["id"]
    for plat, fn in (("fb", post_facebook), ("ig", post_instagram)):
        if plat not in want or not rdy[plat]:
            continue
        label = "Facebook" if plat == "fb" else "Instagram"
        caption = (caps.get(plat) or "").strip()
        if not caption:
            caption = fresh_caption(p, plat)
        elif _norm(caption) in used_captions(pid, label):
            caption = fresh_caption(p, plat)
            out.append(f"ℹ️ That {label} caption was used before, so a new one was written.")
        caption = caption[:2100]
        urls = [pub_img_url(f, fit=(plat == "ig" and len(picked) > 1)) for f in picked]
        try:
            with _share_tmp():                        # have every picture ready first, so Instagram's download is quick
                for f in picked:
                    fetch_file(f)
            rid = fn(urls, caption)
            db().execute("INSERT INTO social_posts(product_id,platform,status,remote_id,caption,auto,kind) VALUES(?,?,?,?,?,?,?)",
                         (pid, label, "ok", str(rid), caption, auto, "swipe" if len(picked) > 1 else "photo"))
            out.append(f"✅ Posted to {label}" + (f" ({len(picked)} photos)" if len(picked) > 1 else ""))
        except Exception as e:
            db().execute("INSERT INTO social_posts(product_id,platform,status,error,auto) VALUES(?,?,?,?,?)",
                         (pid, label, "failed", str(e)[:300], auto))
            out.append(f"❌ {label} failed: {e}")
        db().commit()
    return out


# ---- background sending: tapping Post only queues a job; the server finishes it even if you leave the app
JOBS_SYNC = False            # tests switch this on to run a job in the same request


def queue_job(kind, pid="", want=(), picked=(), caps=None, take=0):
    """Queue a post and start it in the background. Returns the job id, or None if the same post is already on its way."""
    from flask import current_app
    if standby_on():
        return None
    if db().execute("""SELECT 1 FROM share_jobs WHERE product_id=? AND kind=? AND status IN ('queued','working')
                       AND created_at>=datetime('now','-10 minutes')""", (pid, kind)).fetchone():
        return None
    if not os.environ.get("SITE_URL") and has_request_context():
        set_setting("site_seen", request.host_url.rstrip("/"))
    cur = db().execute("INSERT INTO share_jobs(product_id,kind,want,picked,caps,take) VALUES(?,?,?,?,?,?)",
                       (pid, kind, json.dumps(list(want)), json.dumps(list(picked)), json.dumps(caps or {}), take))
    db().commit()
    jid, app = cur.lastrowid, current_app._get_current_object()
    if JOBS_SYNC:
        run_job(app, jid)
    else:
        threading.Thread(target=run_job, args=(app, jid), daemon=True, name=f"share-{jid}").start()
    return jid


def run_job(flask_app, jid):
    with flask_app.app_context():
        try:
            j = db().execute("SELECT * FROM share_jobs WHERE id=?", (jid,)).fetchone()
            if not j:
                return
            db().execute("UPDATE share_jobs SET status='working' WHERE id=?", (jid,))
            db().commit()
            want, picked, caps = json.loads(j["want"]), json.loads(j["picked"]), json.loads(j["caps"])
            p = db().execute("SELECT * FROM products WHERE id=?", (j["product_id"],)).fetchone() if j["product_id"] else None
            pushed = False
            if j["kind"] in ("package", "pkgreel"):
                pk = db().execute("SELECT * FROM packages WHERE id=?", ((j["product_id"] or "")[4:],)).fetchone()
                p = {"id": j["product_id"], "name": pk["name"] if pk else "Package"}
                if not pk:
                    msgs = ["❌ That package no longer exists."]
                elif j["kind"] == "pkgreel":
                    msgs = do_package_reel(pk, want, caps)
                else:
                    msgs = do_share_package(pk, want, caps)
            elif j["kind"] == "general":
                p = {"id": "general", "name": "Shop Reel"}
                msgs = do_general_reel(want, caps=caps)
            elif j["kind"] == "next":
                p, msgs = run_auto_post("manual")
                pushed = True                                    # run_auto_post already tells the admin
            elif not p:
                msgs = ["❌ That product no longer exists."]
            elif j["kind"] == "reel":
                msgs = do_reel(p, make_reel(p, j["take"] or 0), want, caps)
            else:
                msgs = do_share(p, picked, want, caps)
            good = [m for m in msgs if m.startswith("✅")]
            bad = [m for m in msgs if m.startswith("❌")]
            status = "done" if good and not bad else ("failed" if not good else "partial")
            db().execute("UPDATE share_jobs SET status=?, result=?, finished_at=CURRENT_TIMESTAMP WHERE id=?",
                         (status, json.dumps(msgs), jid))
            db().commit()
            if not pushed and p:
                push_admins(("✅ Posted: " if status == "done" else "⚠️ Post problem: ") + p["name"],
                            " · ".join(m for m in msgs if not m.startswith("ℹ️"))[:180], url="/admin/share", tag="share")
        except Exception as e:
            try:
                db().execute("UPDATE share_jobs SET status='failed', result=?, finished_at=CURRENT_TIMESTAMP WHERE id=?",
                             (json.dumps([f"❌ {e}"]), jid))
                db().commit()
                push_admins("⚠️ Post failed", str(e)[:150], url="/admin/share", tag="share")
            except Exception:
                pass
        finally:
            try:
                db().close()
            except Exception:
                pass


def _job_sig():
    r = db().execute("SELECT id, status FROM share_jobs ORDER BY id DESC LIMIT 1").fetchone()
    return f"{r['id']}:{r['status']}" if r else "0"


@bp.get("/admin/share/pulse")
@admin_required
def admin_share_pulse():
    return {"sig": _job_sig()}


def pkname(pid):
    r = db().execute("SELECT name FROM packages WHERE id=?", ((pid or "")[4:],)).fetchone()
    return r["name"] if r else "Package"


def recent_jobs(limit=5):
    rows = db().execute("""SELECT j.*, p.name FROM share_jobs j LEFT JOIN products p ON p.id=j.product_id
                           WHERE j.created_at>=datetime('now','-1 day') ORDER BY j.id DESC LIMIT ?""", (limit,)).fetchall()
    out = []
    for r in rows:
        try:
            msgs = json.loads(r["result"] or "[]")
        except ValueError:
            msgs = []
        out.append({"id": r["id"], "name": r["name"] or (("📦 " + (pkname(r["product_id"]))) if (r["product_id"] or "").startswith("pkg:") else "Shop Reel" if (r["product_id"] or "").startswith("general") else "Next product"), "kind": r["kind"], "status": r["status"],
                    "msgs": msgs, "at": (r["finished_at"] or r["created_at"] or "")[11:16]})
    return out


# ---- automatic posting: a photo post EVERY HOUR and a Reel EVERY 2 HOURS (Nigeria time)
# Works on its own clock. It does not depend on anyone opening the app, on manual posts, or on restarts.
LAGOS = timezone(timedelta(hours=1))
PHOTO_MINUTE = 0              # photo posts go out on the hour: 08:00, 09:00 ...
REEL_MINUTE = 30              # Reels go out at half past every 2nd hour: 00:30, 02:30 ... 22:30
PHOTO_GRACE_MIN = 50          # a slot is still honoured up to 50 minutes late (after a restart or a failed try)
REEL_GRACE_MIN = 90
AUTO_TRIES = 3                # a failed slot is retried (5 minutes apart) up to 3 times
AUTO_RETRY_WAIT = 300
REEL_HOURS = list(range(0, 24, 2))
_AUTO_STATE = {"thread": None}


def _hours(key, allowed):
    """Hours switched OFF are stored; everything else is ON, so new hours are on by default."""
    off = {int(x) for x in (setting(key, "") or "").split(",") if x.strip().isdigit()}
    return [h for h in allowed if h not in off]


def photo_hours():
    return _hours("auto_off_hours", list(range(24)))


def reel_hours():
    return _hours("auto_reel_off_hours", REEL_HOURS)


def auto_photo_on():
    return setting("auto_photo_on", "1") == "1"


def auto_reel_on():
    return setting("auto_reel_on", "1") == "1"


def _eligible():
    """Every product that can be posted: visible, in stock, has a photo. New, old, anything in between."""
    rows = db().execute("SELECT * FROM products WHERE active=1 AND COALESCE(sold_out,0)=0").fetchall()
    return [r for r in rows if share_photos(r["id"])]


def pick_auto_product(kind="photo", pop=False):
    """Random pick from the WHOLE catalogue using a shuffled deck: every product comes up once before any repeats,
    and the first product of a new deck is never the one just posted. pop=False only peeks (for the preview)."""
    import random
    elig = {r["id"]: r for r in _eligible()}
    if not elig:
        return None
    name = "auto_deck_" + kind
    try:
        deck = [x for x in json.loads(setting(name, "[]")) if x in elig]
    except ValueError:
        deck = []
    if not deck:
        deck = list(elig)
        random.shuffle(deck)
        last = setting("auto_last_pid_" + kind)
        if len(deck) > 1 and deck[0] == last:
            deck.append(deck.pop(0))
    pid = deck[0]
    if pop:
        set_setting(name, json.dumps(deck[1:]))
        set_setting("auto_last_pid_" + kind, pid)
    return elig[pid]


def run_auto_post(slot_label="", force=False, reel=False, only=None, pid=None):
    """Post one random product now (as a Reel when asked). Returns (product or None, messages).
    only/pid = a retry: the same product again, on just the platforms that failed the first time."""
    rdy = social_ready()
    want = [pl for pl in ("fb", "ig") if setting("auto_" + pl, "1") == "1" and rdy[pl] and (only is None or pl in only)]
    if not want:
        return None, ["❌ Auto-post: connect Facebook or Instagram first."]
    if not site_base():
        return None, ["❌ Auto-post: the app address is unknown. Set SITE_URL in Railway or open the Share page once."]
    kind = "reel" if reel else "photo"
    p = db().execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone() if pid else pick_auto_product(kind, pop=True)
    if not p:
        return None, ["❌ Auto-post: no product in stock with a photo."]
    try:
        if reel:
            msgs = do_reel(p, make_reel(p), want, auto=1)
        else:
            msgs = do_share(p, share_photos(p["id"]), want, auto=1)
    except Exception as e:
        msgs = [f"❌ {p['name']}: {e}"]
    title = ("🤖 Auto-posted: " if any(m.startswith("✅") for m in msgs) else "⚠️ Auto-post failed: ") + p["name"]
    body = " · ".join(m for m in msgs if not m.startswith("ℹ️"))
    try:
        push_admins(title, body[:180], url="/admin/share", tag="autopost")
    except Exception:
        pass
    return p, msgs


def _claim(key):
    """Atomic: True for exactly one caller, even with several workers."""
    cur = db().execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (key, str(int(time.time()))))
    db().commit()
    return cur.rowcount == 1


def _due_slots(now):
    """(kind, slot datetime, grace) for every enabled slot whose time has come."""
    out = []
    if auto_photo_on():
        for h in photo_hours():
            s = now.replace(hour=h, minute=PHOTO_MINUTE, second=0, microsecond=0)
            if s <= now < s + timedelta(minutes=PHOTO_GRACE_MIN):
                out.append(("photo", s))
    if auto_reel_on():
        for h in reel_hours():
            s = now.replace(hour=h, minute=REEL_MINUTE, second=0, microsecond=0)
            if s <= now < s + timedelta(minutes=REEL_GRACE_MIN):
                out.append(("reel", s))
    if auto_gen_on():
        for part, tm in gen_times().items():
            h, m = int(tm[:2]), int(tm[3:])
            s = now.replace(hour=h, minute=m, second=0, microsecond=0)
            if s <= now < s + timedelta(minutes=REEL_GRACE_MIN):
                out.append((f"gen{part}", s))
    return out


def _slot_key(kind, s):
    return f"{s:%Y-%m-%d}_{kind}_{s:%H%M}"


def _run_slot(flask_app, kind, skey):
    with flask_app.app_context():
        jid = None
        try:
            jid = db().execute("INSERT INTO share_jobs(kind,status) VALUES(?,'working')", ("autoreel" if kind == "reel" or kind.startswith("gen") else "auto",)).lastrowid
            db().commit()
            part = {}
            try:
                part = json.loads(setting("auto_part_" + skey, "{}") or "{}")
            except ValueError:
                part = {}
            if kind.startswith("gen"):
                p, msgs = run_general_auto(only=part.get("only"))
            else:
                p, msgs = run_auto_post(skey, reel=(kind == "reel"), only=part.get("only"), pid=part.get("pid"))
            good = [m for m in msgs if m.startswith("✅")]
            bad = [m for m in msgs if m.startswith("❌")]
            status = "done" if good and not bad else ("partial" if good else "failed")
            failed = [pl for pl, w in (("fb", "Facebook"), ("ig", "Instagram")) if any(w in m for m in bad)]
            if p and good and failed:                      # one platform worked, the other did not: the retry covers only the failed one
                set_setting("auto_part_" + skey, json.dumps({"pid": p["id"], "only": failed}))
            db().execute("UPDATE share_jobs SET product_id=?, status=?, result=?, finished_at=CURRENT_TIMESTAMP WHERE id=?",
                         (p["id"] if p else "", status, json.dumps(msgs), jid))
            if good and not bad:                           # finished only when every wanted platform has it
                set_setting("auto_done_" + skey, "1")
                set_setting("auto_err", "")                # an old problem notice goes away once a post works
            set_setting("auto_last", f"{datetime.now(LAGOS):%d %b %H:%M} · {'Shop Reel' if kind.startswith('gen') else 'Reel' if kind == 'reel' else 'Photo'} · "
                                     f"{p['name'] if p else '-'} · {status}")
            db().commit()
        except Exception as e:
            try:
                set_setting("auto_err", f"{datetime.now(LAGOS):%d %b %H:%M} {kind}: {e}"[:300])
                if jid:
                    db().execute("UPDATE share_jobs SET status='failed', result=?, finished_at=CURRENT_TIMESTAMP WHERE id=?",
                                 (json.dumps([f"❌ {e}"]), jid))
                    db().commit()
            except Exception:
                pass
        finally:
            try:
                db().close()
            except Exception:
                pass


def auto_tick(flask_app, now=None, sync=None):
    """Runs every 15 seconds. Starts every slot that is due and not yet done. Never depends on any manual action."""
    sync = JOBS_SYNC if sync is None else sync
    ran = []
    with flask_app.app_context():
        try:
            now = now or datetime.now(LAGOS)
            set_setting("auto_beat", str(int(time.time())))               # "I am alive" signal shown on the Share page
            if standby_on():                                               # handed over to another host: do nothing automatic here
                return ran
            if poster_mode() and not setting("pw_synced_at", ""):          # posting host that has not received the shop yet: nothing to post
                return ran
            delegated = pw_active()                                        # the posting host is doing the posting: Railway stays quiet
            for kind, s in ([] if delegated else _due_slots(now)):
                skey = _slot_key(kind, s)
                if setting("auto_done_" + skey):
                    continue
                last = to_int(setting("auto_ts_" + skey, "0"), 0) or 0
                if last and time.time() - last < AUTO_RETRY_WAIT:
                    continue
                n = next((i for i in range(1, AUTO_TRIES + 1) if _claim(f"auto_try{i}_{skey}")), None)
                if n is None:
                    continue
                set_setting("auto_ts_" + skey, str(int(time.time())))
                ran.append((kind, f"{s:%H:%M}", n))
                if sync:
                    _run_slot(flask_app, kind, skey)
                else:
                    threading.Thread(target=_run_slot, args=(flask_app, kind, skey), daemon=True, name="auto-" + skey).start()
            if now.minute % 30 == 7:                                       # tidy old bookkeeping
                _auto_cleanup(now)
            if not poster_mode():
                usage_tick(flask_app)                                      # estimate Railway usage, warn near the limit
                backup_tick(flask_app)                                     # automatic backup to email / Telegram when due
                poster_tick(flask_app)                                     # wake the posting host and take back what it posted
                wa_tick(flask_app, now)                                    # reminder to send a product to the WhatsApp group
                vault_tick(flask_app)                                      # keep every product in its Telegram topic
                vault_remind_tick(flask_app, now)                          # daily 'product for today' message in General
                azkar_tick(flask_app, now)                                 # morning and evening azkar into their topic
            if not delegated:
                insights_tick(flask_app)                                   # measure yesterday's posts (own thread, every 20 minutes)
                snap_tick(flask_app, now)                                  # daily Snapchat reminder
        except Exception as e:
            try:
                set_setting("auto_err", f"{datetime.now(LAGOS):%d %b %H:%M} tick: {e}"[:300])
            except Exception:
                pass
        finally:
            try:
                db().close()
            except Exception:
                pass
    return ran


def _auto_cleanup(now):
    cut = (now - timedelta(days=2)).strftime("%Y-%m-%d")
    for (k,) in db().execute("SELECT key FROM settings WHERE key LIKE 'auto_try%' OR key LIKE 'auto_done_%' OR key LIKE 'auto_ts_%'").fetchall():
        m = re.search(r"(\d{4}-\d{2}-\d{2})_", k)
        if m and m.group(1) < cut:
            db().execute("DELETE FROM settings WHERE key=?", (k,))
    db().commit()


def _autopost_loop(flask_app):
    n = 0
    while True:
        try:
            time.sleep(15)
            auto_tick(flask_app)
            n += 1
            if n % 4 == 0:                                                 # once a minute: nothing made for sharing stays longer than 15 minutes
                with flask_app.app_context():
                    purge_reels(older_minutes=15)
                sweep_share_files(15)
        except Exception:
            pass                                                           # the clock must never stop


def start_autopost(flask_app):
    """Start the clock once. Called at start-up and again (harmlessly) from every request, so a dead thread comes back."""
    t = _AUTO_STATE["thread"]
    if t is not None and t.is_alive():
        return
    first = t is None
    if first:
        try:                                      # a restart kills running jobs: say so instead of showing "sending" forever
            c = sqlite3.connect(CFG["DB"])
            c.execute("UPDATE share_jobs SET status='failed', result=?, finished_at=CURRENT_TIMESTAMP WHERE status IN ('queued','working')",
                      (json.dumps(["❌ The app restarted while sending. Please tap Post again."]),))
            c.commit()
            c.close()
        except Exception:
            pass
        try:
            with flask_app.app_context():
                purge_reels(older_minutes=0)      # nothing from before a restart is kept
        except Exception:
            pass
    th = threading.Thread(target=_autopost_loop, args=(flask_app,), daemon=True, name="autopost")
    _AUTO_STATE["thread"] = th
    th.start()


@bp.before_app_request
def _keep_clock_alive():
    try:
        start_autopost(current_app._get_current_object())
    except Exception:
        pass


def auto_status():
    """What the Share page shows: is the clock alive, what ran last, what runs next."""
    beat = to_int(setting("auto_beat", "0"), 0) or 0
    age = int(time.time()) - beat if beat else None
    now = datetime.now(LAGOS)

    def nxt(kind):
        hrs, mn = (photo_hours(), PHOTO_MINUTE) if kind == "photo" else (reel_hours(), REEL_MINUTE)
        if not hrs or not (auto_photo_on() if kind == "photo" else auto_reel_on()):
            return "off"
        for d in (0, 1):
            for h in hrs:
                s = (now + timedelta(days=d)).replace(hour=h, minute=mn, second=0, microsecond=0)
                if s > now:
                    return f"{s:%a %H:%M}"
        return "off"
    def nxt_gen():
        if not auto_gen_on():
            return "off"
        best = []
        for part, tm in gen_times().items():
            for d in (0, 1):
                s = (now + timedelta(days=d)).replace(hour=int(tm[:2]), minute=int(tm[3:]), second=0, microsecond=0)
                if s > now:
                    best.append((s, part)); break
        best.sort()
        return " · ".join(f"{s:%a %H:%M}" for s, pt in best) or "off"
    return {"next_gen": nxt_gen(), "alive": age is not None and age < 90, "age": age, "last": setting("auto_last", ""), "err": setting("auto_err", ""),
            "next_photo": nxt("photo"), "next_reel": nxt("reel"),
            "story_last": setting("auto_last_story", ""), "story_err": setting("auto_err_story", ""),
            "loc_last": setting("auto_last_loc", ""), "loc_err": setting("auto_err_loc", "")}


@bp.post("/admin/share/auto")
@admin_required
def admin_share_auto():
    was_on = auto_photo_on() or auto_reel_on()
    set_setting("auto_photo_on", "1" if request.form.get("photo_on") else "0")
    set_setting("auto_reel_on", "1" if request.form.get("reel_on") else "0")
    set_setting("auto_off_hours", ",".join(str(h) for h in range(24) if not request.form.get(f"ph{h}")))
    set_setting("auto_reel_off_hours", ",".join(str(h) for h in REEL_HOURS if not request.form.get(f"rl{h}")))
    set_setting("auto_fb", "1" if request.form.get("auto_fb") else "0")
    set_setting("auto_ig", "1" if request.form.get("auto_ig") else "0")
    set_setting("story_on", "1" if request.form.get("story_on") else "0")
    if not was_on and (auto_photo_on() or auto_reel_on()):      # switching on: do not fire the slot that just passed
        for kind, s in _due_slots(datetime.now(LAGOS)):
            set_setting("auto_done_" + _slot_key(kind, s), "1")
    flash("Saved. Photos: %s · Reels: %s." % (
        f"{len(photo_hours())} hours a day" if auto_photo_on() else "off",
        f"{len(reel_hours())} times a day" if auto_reel_on() else "off"))
    return redirect(url_for("web.admin_share"))


@bp.post("/admin/share/auto/run")
@admin_required
def admin_share_auto_run():
    if queue_job("next") is None:
        flash("A post is already being sent. Please wait a moment.")
    else:
        flash("📤 Sending a random product in the background. You can leave the app.")
    return redirect(url_for("web.admin_share"))


@bp.get("/admin/share")
@admin_required
def admin_share():
    refresh_ig_token()
    refresh_page_info(force=bool(request.args.get("refresh")))
    _jobs = recent_jobs()
    if not os.environ.get("SITE_URL"):
        set_setting("site_seen", request.host_url.rstrip("/"))
    rdy = social_ready()
    prods = db().execute("""SELECT p.*, (SELECT MAX(created_at) FROM social_posts s WHERE s.product_id=p.id AND s.status='ok') AS last_post
                            FROM products p WHERE p.active=1 ORDER BY (p.added_at IS NULL), p.added_at DESC, p.rowid DESC""").fetchall()
    recent = db().execute("""SELECT s.*, p.name FROM social_posts s LEFT JOIN products p ON p.id=s.product_id
                             ORDER BY s.id DESC LIMIT 12""").fetchall()
    return admin_page("Share", """<h2>Share to {{ 'Facebook & Instagram' if rdy.fb and rdy.ig else 'Facebook' if rdy.fb else 'Instagram' }}</h2>
{% if not (rdy.fb or rdy.ig) %}<div class="card" style="padding:14px;margin-bottom:12px"><b>Not connected yet.</b>
<p class="mut small">Connect your Facebook Page and Instagram once, then you can post any product in one tap.</p>
<a class="btn gold sm" href="{{ url_for('web.admin_share_connect') }}">Connect now</a></div>
{% else %}<p class="small">Connected:
{% if rdy.fb %}<span class="tag g">Facebook · {{ fb_name }}</span>{% endif %} {% if rdy.ig %}<span class="tag g">Instagram · @{{ ig_name }}</span>{% endif %}
· <a href="{{ url_for('web.admin_share', refresh=1) }}">↻ Refresh names</a> · <a href="{{ url_for('web.admin_share_connect') }}">Reconnect</a></p>{% endif %}
{% if jobs %}<div class="card" style="padding:12px;margin-bottom:12px" id="jobs"><b>📤 Sending</b>
{% for j in jobs %}<div class="small" style="margin-top:6px"><b>{{ j['name'] }}</b>{% if j['kind'] in ('reel','autoreel','general','pkgreel') %} 🎬{% endif %}{% if j['kind'] in ('auto','autoreel') %} 🤖{% endif %} · {{ j['at'] }}
{% if j['status'] in ('queued','working') %}<span style="color:#b26a00">⏳ sending…</span>{% elif j['status']=='done' %}<span style="color:#2a8a4a">✅ sent</span>{% elif j['status']=='partial' %}<span style="color:#b26a00">⚠️ partly sent</span>{% else %}<span style="color:#c0392b">❌ not sent</span>{% endif %}
{% for m in j['msgs'] %}<div class="mut">{{ m }}</div>{% endfor %}</div>{% endfor %}</div>
{% if busy %}<script>setTimeout(function(){location.reload()},4000);</script>{% endif %}{% endif %}
<script>(function(){var s0="{{ sig }}";setInterval(function(){fetch("{{ url_for('web.admin_share_pulse') }}",{credentials:"same-origin"}).then(function(r){return r.json()}).then(function(d){if(d.sig!==s0)location.reload()}).catch(function(){})},10000)})();</script>
<div class="card" style="padding:14px;margin-bottom:12px"><b>📡 Posting host</b>
<p class="small mut" style="margin:6px 0">Let a second free host do all the posting so Railway only runs the shop.</p>
<div class="row"><a class="btn gold sm" href="{{ url_for('web.admin_poster') }}">📡 Open posting host</a></div></div>
<div class="card" style="padding:14px;margin-bottom:12px"><b>📦 Telegram product vault</b>
<p class="small mut" style="margin:6px 0">Every product in its own topic (folder) in a Telegram group, so you can reach them even when the app is offline.</p>
<div class="row"><a class="btn gold sm" href="{{ url_for('web.admin_vault') }}">📦 Open vault</a></div></div>
<div class="card" style="padding:14px;margin-bottom:12px"><b>📍 Location tag</b>
<p class="small mut" style="margin:6px 0">{% if lname %}Every Facebook and Instagram post is tagged: <b>{{ lname }}</b>{% else %}No place chosen yet.{% endif %}</p>
{% if st.loc_last %}<p class="small mut" style="margin:0 0 6px">Last: {{ st.loc_last }}</p>{% endif %}{% if st.loc_err %}<p class="small" style="color:#c0392b;margin:0 0 6px">Location problem: {{ st.loc_err }}</p>{% endif %}
<div class="row"><a class="btn gold sm" href="{{ url_for('web.admin_location') }}">📍 Set location</a></div></div>
<div class="card" style="padding:14px;margin-bottom:12px"><b>💬 WhatsApp group</b>
<p class="small mut" style="margin:6px 0">A product with its own new caption (no link) to send to the shop group in two taps, with reminders.</p>
<div class="row"><a class="btn gold sm" href="{{ url_for('web.admin_whatsapp') }}">💬 Open WhatsApp group</a></div></div>
<div class="card" style="padding:14px;margin-bottom:12px"><b>👻 Snapchat</b>
<p class="small mut" style="margin:6px 0">A picture of the day to send to your streak friends in one tap, with a daily reminder.</p>
<div class="row"><a class="btn gold sm" href="{{ url_for('web.admin_snapchat') }}">👻 Open Snapchat</a></div></div>
<div class="card" style="padding:14px;margin-bottom:12px"><b>📈 Best times</b>
<p class="small mut" style="margin:6px 0">Which hours and kinds of post reach the most people, with suggestions on which hours to switch off.</p>
<div class="row"><a class="btn gold sm" href="{{ url_for('web.admin_share_insights') }}">📈 Open best times</a></div></div>
<div class="card" style="padding:14px;margin-bottom:12px"><b>📦 Packages</b>
<p class="small mut" style="margin:6px 0">Share a package by hand when you want. Open a package and tap Post.</p>
<div class="row"><a class="btn gold sm" href="{{ url_for('web.admin_packages') }}">📦 Open packages</a></div></div>
<div class="card" style="padding:14px;margin-bottom:12px"><b>🎬 Shop Reel: many products in one video</b>
<p class="small mut" style="margin:6px 0">One Reel for the whole shop with intense music. Every time it shows products that were not in the last one. Made when you post, removed after sending.</p>
<div class="row"><a class="btn gold sm" href="{{ url_for('web.admin_share_general') }}">🎬 Preview and post</a></div>
<form method="post" action="{{ url_for('web.admin_share_general_auto') }}" style="margin-top:10px"><input type="hidden" name="csrf" value="{{ csrf }}">
<label class="opt"><input type="checkbox" name="gen_on" value="1" {{ 'checked' if gon }}><span class="grow"><b>Post them automatically</b><div class="small mut">Off for now. Next: <b>{{ st.next_gen }}</b> (Nigeria time)</div></span></label>
<div class="row" style="margin-top:6px"><label class="small">Time 1<br><input type="time" name="t1" value="{{ gt.get(1,'') }}" style="width:120px"></label>
<label class="small">Time 2 (optional)<br><input type="time" name="t2" value="{{ gt.get(2,'') }}" style="width:120px"></label>
<label class="small">Products in the Reel<br><input type="number" name="per" min="4" max="9" value="{{ gn }}" style="width:90px"></label></div>
<button class="btn alt sm" style="margin-top:8px">Save</button></form></div>
{% if rdy.fb or rdy.ig %}<form method="post" action="{{ url_for('web.admin_share_auto') }}" class="card" style="padding:14px;margin-bottom:12px"><input type="hidden" name="csrf" value="{{ csrf }}">
<b>🤖 Automatic posting</b>
<p class="small" style="margin:6px 0">{% if st.alive %}<span class="tag g">● Running</span>{% else %}<span class="tag bad">● Not running yet</span> <span class="mut">(it starts by itself; open this page again in a minute)</span>{% endif %}
· Next photo: <b>{{ st.next_photo }}</b> · Next Reel: <b>{{ st.next_reel }}</b> <span class="mut">(Nigeria time)</span></p>
{% if st.last %}<p class="small mut" style="margin:0 0 6px">Last: {{ st.last }}</p>{% endif %}{% if st.err %}<p class="small" style="color:#c0392b;margin:0 0 6px">Problem: {{ st.err }}</p>{% endif %}
<label class="opt"><input type="checkbox" name="photo_on" value="1" {{ 'checked' if pon }}><span class="grow"><b>📷 Photo post every hour</b><div class="small mut">A random product, any age, once on the hour. Tick or untick any hour below.</div></span></label>
<div style="display:grid;grid-template-columns:repeat(6,1fr);gap:6px;margin:8px 0">{% for h in range(24) %}<label class="small" style="text-align:center;border:1px solid var(--line,#ddd);border-radius:8px;padding:6px 0;display:block"><input type="checkbox" name="ph{{ h }}" value="1" {{ 'checked' if h in phours }} style="display:block;margin:0 auto 2px">{{ '%02d'|format(h) }}:00</label>{% endfor %}</div>
<label class="opt"><input type="checkbox" name="reel_on" value="1" {{ 'checked' if ron }}><span class="grow"><b>🎬 Reel every 2 hours</b><div class="small mut">A random product made into a Reel with music, at half past the hour.</div></span></label>
<div style="display:grid;grid-template-columns:repeat(6,1fr);gap:6px;margin:8px 0">{% for h in range(0,24,2) %}<label class="small" style="text-align:center;border:1px solid var(--line,#ddd);border-radius:8px;padding:6px 0;display:block"><input type="checkbox" name="rl{{ h }}" value="1" {{ 'checked' if h in rhours }} style="display:block;margin:0 auto 2px">{{ '%02d'|format(h) }}:30</label>{% endfor %}</div>
<div class="small" style="margin:8px 0">{% if rdy.fb %}<label><input type="checkbox" name="auto_fb" value="1" {{ 'checked' if af else '' }}> Facebook</label> {% endif %}{% if rdy.ig %}<label style="margin-left:10px"><input type="checkbox" name="auto_ig" value="1" {{ 'checked' if ai else '' }}> Instagram</label>{% endif %}</div>
<label class="opt"><input type="checkbox" name="story_on" value="1" {{ 'checked' if story_on }}><span class="grow"><b>⭕ Also put every post on the Story</b><div class="small mut">Each photo and Reel that goes to Facebook or Instagram is also shown on that Story for 24 hours. A swipe post uses its first photo.</div></span></label>
{% if st.story_last %}<p class="small mut" style="margin:0 0 6px">Last Story: {{ st.story_last }}</p>{% endif %}{% if st.story_err %}<p class="small" style="color:#c0392b;margin:0 0 6px">Story problem: {{ st.story_err }}</p>{% endif %}
<p class="mut small" style="margin:0 0 8px">Sold-out products are never posted. Your own manual posts are separate and never change this schedule.</p>
<div class="row"><button class="btn gold sm">Save</button>{% if nxt %}<a class="btn alt sm" href="{{ url_for('web.admin_share_reel', pid=nxt['id']) }}">🎬 Preview a Reel</a>{% endif %}</div></form>
<form method="post" action="{{ url_for('web.admin_share_auto_run') }}" style="margin:-4px 0 12px"><input type="hidden" name="csrf" value="{{ csrf }}"><button class="btn alt sm">▶ Post a random product now</button></form>{% endif %}
<p class="mut small">Tap a product. The picture and caption are made for you automatically. Just press Post.</p>
{% for p in prods %}<div class="card" style="display:flex;gap:10px;align-items:center;padding:10px;margin-bottom:8px">
<a href="{{ url_for('web.admin_share_product', pid=p['id']) }}" style="display:flex;gap:12px;align-items:center;text-decoration:none;color:inherit;flex:1;min-width:0">
{% if p['photo_file_id'] %}<img src="{{ url_for('web.img', fid=p['photo_file_id']) }}" alt="" style="width:64px;height:64px;object-fit:cover;border-radius:10px;flex:none">{% endif %}
<div class="grow" style="min-width:0"><b>{{ p['name'] }}</b>{% if p['sold_out'] %} <span class="tag bad">Sold out</span>{% endif %}<div class="small mut">{{ display_price(p) }}</div>
{% if p['last_post'] %}<div class="small" style="color:#2a8a4a">✓ Posted {{ p['last_post'][:10] }}</div>{% endif %}</div><span class="btn alt sm">Share ›</span></a>
<button type="button" class="btn wa sm" title="WhatsApp / Status with picture" data-card="{{ url_for('web.product_card', pid=p['id']) }}" data-more="{{ share_more(p['id']) }}" data-text="{{ share_text(p) }}" data-cap="{{ url_for('web.admin_wa_caption', pid=p['id']) }}" onclick="shareCard(this)">🟢</button>
<a class="btn gold sm" href="{{ url_for('web.admin_share_reel', pid=p['id']) }}" title="Post as a Reel">🎬</a></div>{% endfor %}
{% if recent %}<h3 style="margin-top:18px">Recent posts</h3>{% for r in recent %}<div class="small" style="margin-bottom:4px">
{{ '✅' if r['status']=='ok' else '❌' }} {{ r['platform']|title }}{% if r['auto'] %} 🤖{% endif %} · {{ r['name'] or r['product_id'] }} · {{ r['created_at'][:16] }}{% if r['error'] %}<div class="mut">{{ r['error'] }}</div>{% endif %}</div>{% endfor %}{% endif %}""",
                      rdy=rdy, prods=prods, share_text=share_text, recent=recent, fb_name=setting("meta_page_name"), ig_name=setting("meta_ig_name"),
                      af=setting("auto_fb", "1") == "1", ai=setting("auto_ig", "1") == "1",
                      st=auto_status(), gon=auto_gen_on(), gt=gen_times(), gn=gen_per_part(), pon=auto_photo_on(), ron=auto_reel_on(), story_on=stories_on(), lname=(setting('loc_name', '') if loc_id() else ''), phours=photo_hours(), rhours=reel_hours(),
                      nxt=pick_auto_product("reel"), jobs=_jobs, busy=any(j["status"] in ("queued", "working") for j in _jobs), sig=_job_sig())


@bp.route("/admin/share/<pid>", methods=["GET", "POST"])
@admin_required
def admin_share_product(pid):
    p = db().execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
    if not p:
        abort(404)
    rdy = social_ready()
    allphotos = share_photos(pid)
    if request.method == "POST":
        picked = [f for f in request.form.getlist("ph") if f in allphotos] or ([] if request.form.getlist("ph") else allphotos)
        picked = [f for f in allphotos if f in picked]          # keep the gallery order
        if not picked:
            flash("This product has no picture selected. Add or tick at least one photo.")
            return redirect(url_for("web.admin_share_product", pid=pid))
        want = [pl for pl in ("fb", "ig") if request.form.get("do_" + pl)]
        caps = {pl: request.form.get("cap_" + pl, "").strip() for pl in ("fb", "ig")}
        if not want:
            flash("Choose Facebook or Instagram first.")
            return redirect(url_for("web.admin_share_product", pid=pid))
        if queue_job("photo", pid, want, picked, caps) is None:
            flash("This product is already being sent. Please wait a moment.")
        else:
            flash("📤 Sending in the background. You can leave this page or the app. We will notify you when it is done.")
        return redirect(url_for("web.admin_share"))
    shuffle = to_int(request.args.get("n"), 0) or 0
    last = db().execute("SELECT MAX(created_at) FROM social_posts WHERE product_id=? AND status='ok'", (pid,)).fetchone()[0]
    return admin_page("Share " + p["name"], """<p><a href="{{ url_for('web.admin_share') }}">‹ All products</a></p>
<div class="card" style="padding:14px"><div class="row" style="gap:12px">{% if p['photo_file_id'] %}<img src="{{ url_for('web.img', fid=p['photo_file_id']) }}" alt="" style="width:96px;height:96px;object-fit:cover;border-radius:12px">{% endif %}
<div class="grow"><h3 style="margin:0">{{ p['name'] }}</h3><div class="mut small">{{ display_price(p) }}</div>
{% if last %}<div class="small" style="color:#b26a00">Already posted on {{ last[:10] }}</div>{% endif %}</div></div></div>
<div class="card" style="padding:12px;margin-top:10px"><b>🟢 WhatsApp</b>
<p class="mut small" style="margin:4px 0 8px">Sends the picture with the name and prices. In the list that opens choose a chat, a group, or <b>My status</b>.</p>
<button type="button" class="btn wa sm" data-card="{{ url_for('web.product_card', pid=p['id']) }}" data-more="{{ share_more(p['id']) }}" data-text="{{ wa_text }}" data-cap="{{ url_for('web.admin_wa_caption', pid=p['id']) }}" onclick="shareCard(this)">Share picture on WhatsApp / Status</button></div>
<form method="post" class="card" style="padding:14px;margin-top:10px"><input type="hidden" name="csrf" value="{{ csrf }}">
{% if photos %}<label class="l">Photos to post ({{ photos|length }}){% if photos|length > 1 %} · they go out as one swipe post{% endif %}</label>
<div style="display:flex;gap:8px;overflow-x:auto;padding-bottom:8px;margin-bottom:8px">{% for f in photos %}<label style="flex:none;position:relative;display:block">
<input type="checkbox" name="ph" value="{{ f }}" checked style="position:absolute;top:5px;left:5px;z-index:2;width:20px;height:20px">
<img src="{{ url_for('web.img', fid=f) }}" alt="" style="width:78px;height:78px;object-fit:cover;border-radius:10px;display:block"></label>{% endfor %}</div>{% endif %}
{% if rdy.fb %}<label class="l"><input type="checkbox" name="do_fb" value="1" checked> Facebook Page</label>
<textarea name="cap_fb" rows="7">{{ cap_fb }}</textarea>{% endif %}
<label class="l" style="margin-top:10px"><input type="checkbox" name="do_ig" value="1" {{ 'checked' if rdy.ig else 'disabled' }}> Instagram {{ '' if rdy.ig else '(not connected)' }}</label>
<textarea name="cap_ig" rows="9">{{ cap_ig }}</textarea>
<div class="row" style="margin-top:10px"><button class="btn gold">📣 Post now</button>
<a class="btn alt" href="{{ url_for('web.admin_share_product', pid=p['id'], n=shuffle+1) }}">🔄 New caption</a>
<a class="btn alt" href="{{ url_for('web.admin_share_reel', pid=p['id']) }}">🎬 As a Reel</a></div>
<p class="mut small">The caption was written for you. You can leave it as it is, or change anything before posting.</p></form>""",
                      p=p, rdy=rdy, last=last, shuffle=shuffle, photos=allphotos,
                      cap_fb=fresh_caption(p, "fb", shuffle), cap_ig=fresh_caption(p, "ig", shuffle), wa_text=share_text(p))


@bp.route("/admin/share/connect", methods=["GET", "POST"])
@admin_required
def admin_share_connect():
    pages = []
    try:
        pages = json.loads(setting("meta_pages_tmp", "[]") or "[]")
    except Exception:
        pages = []
    if request.method == "POST":
        try:
            if request.form.get("act") == "choose":
                pick = next((x for x in pages if x["id"] == request.form.get("page")), None)
                if not pick:
                    raise RuntimeError("Please choose a page.")
                _finish_connect(pick, setting("meta_pages_ut", ""))
                set_setting("meta_pages_ut", "")
                flash(f"Connected to {pick['name']}.")
                return redirect(url_for("web.admin_share"))
            if request.form.get("act") == "igonly":
                tok = request.form.get("ig_token", "").strip()
                if not tok:
                    raise RuntimeError("Please paste the Instagram access token.")
                me = _graph("GET", "/me", {"fields": "user_id,username", "access_token": tok}, base=IG_GRAPH)
                igid = str(me.get("user_id") or me.get("id") or "")
                if not igid:
                    raise RuntimeError("Instagram did not return your account. Check the token.")
                set_setting("meta_ig_token", tok)
                _meta_login_ok()
                set_setting("meta_ig_token_at", time.time())
                set_setting("meta_ig_id", igid)
                set_setting("meta_ig_name", me.get("username", ""))
                flash(f"Instagram connected: @{me.get('username', '')}")
                return redirect(url_for("web.admin_share"))
            known_id, known_secret = _meta_app()
            if request.form.get("act") == "fix":                   # one corrected box, the other two come from the last try
                try:
                    tmp = json.loads(setting("meta_fix_tmp", "{}") or "{}")
                except ValueError:
                    tmp = {}
                val = request.form.get("value", "").strip()
                key = {"app_id": "app_id", "secret": "secret", "token": "tok"}.get(request.form.get("field", ""))
                if not tmp or not key or not val:
                    flash("Please enter it again.")
                    return redirect(url_for("web.admin_share_connect"))
                tmp[key] = val
                app_id, secret, tok = tmp.get("app_id", ""), tmp.get("secret", ""), tmp.get("tok", "")
            else:
                app_id = request.form.get("app_id", "").strip() or known_id
                secret = request.form.get("app_secret", "").strip() or known_secret
                tok = request.form.get("user_token", "").strip()
            if not tok:
                raise RuntimeError("Please paste the new access token.")
            if not (app_id and secret):
                raise RuntimeError("Please fill in the App ID and the App Secret (only needed this once).")
            try:
                lt = _graph("GET", "/oauth/access_token", {"grant_type": "fb_exchange_token", "client_id": app_id,
                                                             "client_secret": secret, "fb_exchange_token": tok})["access_token"]
                try:
                    acc = _graph("GET", "/me/accounts", {"access_token": lt, "fields": "id,name,access_token,instagram_business_account{id,username}", "limit": 25}).get("data", [])
                except RuntimeError:                               # some logins refuse the Instagram field: ask again without it
                    acc = _graph("GET", "/me/accounts", {"access_token": lt, "fields": "id,name,access_token", "limit": 25}).get("data", [])
            except RuntimeError as e:
                bad = _meta_classify(str(e))
                if bad:                                            # tell exactly which box is wrong and ask for only that one
                    set_setting("meta_fix_tmp", json.dumps({"app_id": app_id, "secret": secret, "tok": tok, "field": bad,
                                                            "err": str(e)[:220], "t": time.time()}))
                    return redirect(url_for("web.admin_share_connect"))
                raise
            set_setting("meta_fix_tmp", "")
            if not os.environ.get("META_APP_ID") and (app_id != known_id or secret != known_secret):
                set_setting("meta_app_id", app_id)                 # remembered, so next time only the token is needed
                set_setting("meta_app_secret", secret)
            if not acc:
                raise RuntimeError("No Facebook Page found for this login. Make sure you are an admin of the page and allowed it in the permissions.")
            if len(acc) == 1:
                _finish_connect(acc[0], lt)
                flash(f"Connected to {acc[0]['name']}.")
                return redirect(url_for("web.admin_share"))
            set_setting("meta_pages_tmp", json.dumps(acc))
            set_setting("meta_pages_ut", lt)
            return redirect(url_for("web.admin_share_connect"))
        except RuntimeError as e:
            flash(f"Could not connect: {e}")
            return redirect(url_for("web.admin_share_connect"))
    fix = {}
    if request.args.get("reset"):
        set_setting("meta_fix_tmp", "")
    else:
        try:
            fix = json.loads(setting("meta_fix_tmp", "") or "{}")
        except ValueError:
            fix = {}
        if fix and time.time() - (fix.get("t") or 0) > 1800:
            fix = {}
    return admin_page("Connect", """<p><a href="{{ url_for('web.admin_share') }}">‹ Back</a></p><h2>Connect Facebook &amp; Instagram</h2>
{% if fix %}<form method="post" class="card" style="padding:14px"><input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="act" value="fix"><input type="hidden" name="field" value="{{ fix['field'] }}">
<div style="padding:10px;border-radius:12px;background:#fdecea;color:#b3261e;font-size:14px;margin-bottom:10px"><b>Facebook says:</b> {{ fix['err'] }}</div>
<h3 style="margin:0 0 6px">{{ {'app_id':'The App ID is not correct','secret':'The App Secret is not correct','token':'The access token is not valid (it may have expired)'}[fix['field']] }}</h3>
<p class="mut small" style="margin-top:0">Only this one needs fixing. The other two are kept from your last try.{% if env_set %} <b>Note:</b> a Railway variable for this is set, so change it in Railway as well, or the app will use the Railway one next time.{% endif %}</p>
<label class="l">{{ {'app_id':'App ID','secret':'App Secret','token':'New access token (generate again in the Graph API Explorer)'}[fix['field']] }}</label>
{% if fix['field']=='token' %}<textarea name="value" rows="3" required autocomplete="off"></textarea>{% else %}<input name="value" {{ 'type=password' if fix['field']=='secret' }} required autocomplete="off">{% endif %}
<p><button class="btn gold">Save and connect</button> <a class="btn alt" href="{{ url_for('web.admin_share_connect', reset=1) }}">Start over</a></p></form>
{% elif pages %}<form method="post" class="card" style="padding:14px"><input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="act" value="choose">
<label class="l">Which page is your brand page?</label>{% for pg in pages %}<label class="l"><input type="radio" name="page" value="{{ pg['id'] }}" required> {{ pg['name'] }}</label>{% endfor %}
<p><button class="btn gold">Use this page</button></p></form>
{% elif known %}<form method="post" class="card" style="padding:14px"><input type="hidden" name="csrf" value="{{ csrf }}">
<h3 style="margin-top:0">Reconnect Facebook &amp; Instagram <span class="tag g">only the token</span></h3>
<p class="mut small">Your app is remembered (App ID ending <b>{{ known[-4:] }}</b>). In the Graph API Explorer choose your app, tap Generate Access Token, then paste it here.</p>
<p class="mut small">When you generate it, tick these permissions: business_management, instagram_basic, instagram_content_publish, pages_show_list, pages_read_engagement, pages_read_user_content, pages_manage_posts, <b>read_insights</b>, <b>instagram_manage_insights</b>.</p>
<label class="l">New access token</label><textarea name="user_token" rows="3" required autocomplete="off"></textarea>
<p><button class="btn gold">Reconnect</button></p></form>
<details style="margin-top:14px"><summary class="mut small">Use a different App ID or App Secret</summary>
<form method="post" class="card" style="padding:14px;margin-top:8px"><input type="hidden" name="csrf" value="{{ csrf }}">
<label class="l">App ID</label><input name="app_id" required autocomplete="off">
<label class="l">App Secret</label><input name="app_secret" type="password" required autocomplete="off">
<label class="l">Access token</label><textarea name="user_token" rows="3" required autocomplete="off"></textarea>
<p><button class="btn gold">Connect with these</button></p></form></details>
{% else %}<form method="post" class="card" style="padding:14px"><input type="hidden" name="csrf" value="{{ csrf }}">
<h3 style="margin-top:0">Facebook Page + Instagram <span class="tag g">recommended</span></h3>
<p class="mut small">One connection posts to your Facebook Page and to the Instagram account linked to it. The App ID and App Secret are remembered after this first time, so later you only paste a new token. The secret is never shown again.</p>
<label class="l">App ID</label><input name="app_id" required autocomplete="off">
<label class="l">App Secret</label><input name="app_secret" type="password" required autocomplete="off">
<label class="l">Access token (from Graph API Explorer)</label><textarea name="user_token" rows="3" required autocomplete="off"></textarea>
<p><button class="btn gold">Connect Facebook &amp; Instagram</button></p></form>
<details style="margin-top:14px"><summary class="mut small">Instagram only (no Facebook Page)</summary>
<form method="post" class="card" style="padding:14px;margin-top:8px"><input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="act" value="igonly">
<p class="mut small">Paste the Instagram access token from the Meta developer dashboard (Instagram, API setup with Instagram login, Generate token). It renews itself.</p>
<label class="l">Instagram access token</label><textarea name="ig_token" rows="3" required autocomplete="off"></textarea>
<p><button class="btn gold">Connect Instagram</button></p></form></details>{% endif %}""", pages=pages, known=_meta_app()[0] if all(_meta_app()) else "", fix=fix,
                      env_set=bool(fix and os.environ.get({"app_id": "META_APP_ID", "secret": "META_APP_SECRET"}.get(fix.get("field"), "_none_"))))


def _finish_connect(pg, user_token=""):
    """Save the page login and find the Instagram account linked to it. Never wipes a working Instagram connection."""
    _meta_login_ok()
    set_setting("meta_page_token", pg["access_token"])
    set_setting("meta_fb_page_id", pg["id"])
    set_setting("meta_page_name", pg.get("name", ""))
    ig_id, ig_name, why = "", "", ""
    ig = pg.get("instagram_business_account") or {}
    if ig.get("id"):
        ig_id, ig_name = ig["id"], ig.get("username", "")
    tries = [("instagram_business_account{id,username}", pg["access_token"]),
             ("connected_instagram_account{id,username}", pg["access_token"])]
    if user_token:
        tries += [("instagram_business_account{id,username}", user_token), ("connected_instagram_account{id,username}", user_token)]
    for field, tk_ in tries:
        if ig_id:
            break
        try:
            d = _graph("GET", f"/{pg['id']}", {"fields": field, "access_token": tk_})
            ig = d.get("instagram_business_account") or d.get("connected_instagram_account") or {}
            if ig.get("id"):
                ig_id, ig_name = ig["id"], ig.get("username", "")
        except RuntimeError as e:
            why = str(e)[:200]
    set_setting("meta_pages_tmp", "[]")
    if ig_id:
        set_setting("meta_ig_id", ig_id)
        set_setting("meta_ig_name", ig_name)
        set_setting("meta_ig_token", "")                           # an old Instagram-only token belongs to a different account id
        set_setting("meta_ig_token_at", "")
        return
    if setting("meta_ig_id"):                                      # keep the Instagram connection that was already working
        flash("Facebook is connected. Instagram could not be re-checked just now, so the existing Instagram connection was kept." + (f" ({why})" if why else ""))
        return
    flash("Facebook is connected, but Instagram was not found for this page." + (f" Facebook says: {why}" if why else
          " Make sure the Instagram account is a Business or Creator account linked to this Facebook Page, and that instagram_basic and instagram_content_publish were ticked when you generated the token."))


@bp.get("/admin/customers")
@admin_required
def admin_customers():
    rows = db().execute("""SELECT u.*, (SELECT COUNT(*) FROM orders o WHERE o.web_user_id=u.id) AS n
                           FROM web_users u ORDER BY u.id DESC LIMIT 300""").fetchall()
    return admin_page("Customers", """<h2>App customers ({{ rows|length }})</h2>
{% for u in rows %}<div class="card" style="padding:12px;margin-bottom:8px"><div class="row between"><a href="{{ url_for('web.admin_customer', uid=u['id']) }}" style="font-weight:700;color:inherit">{{ u['name'] }} ›</a><span class="tag g">{{ u['score'] }} pts</span></div>
<div class="small mut">{{ u['email'] }}{% if u['phone'] %} · {{ u['phone'] }}{% endif %} · {{ u['n'] }} order(s) · joined {{ u['created_at'][:10] }}</div>
<form method="post" action="{{ url_for('web.admin_points', uid=u['id']) }}" class="row" style="flex-wrap:nowrap;margin-top:8px"><input type="hidden" name="csrf" value="{{ csrf }}">
<input name="delta" placeholder="± points" inputmode="numeric" style="max-width:110px"><button class="btn alt sm">Adjust points</button></form></div>{% endfor %}""", rows=rows)


@bp.get("/admin/customers/<int:uid>")
@admin_required
def admin_customer(uid):
    u = db().execute("SELECT * FROM web_users WHERE id=?", (uid,)).fetchone()
    if not u:
        abort(404)
    orders = db().execute("SELECT * FROM orders WHERE web_user_id=? ORDER BY id DESC", (uid,)).fetchall()
    st = _user_stats(uid)
    wish = db().execute("""SELECT p.id,p.name,p.photo_file_id FROM web_wishlist w JOIN products p ON p.id=w.product_id
                           WHERE w.user_id=?""", (uid,)).fetchall()
    return admin_page(u["name"], """<p><a href="{{ url_for('web.admin_customers') }}">‹ All customers</a></p>
<div class="card" style="padding:16px"><div class="row" style="gap:14px"><div class="avatar">{{ u['name'][:1]|upper }}</div>
<div class="grow"><h2 style="margin:0">{{ u['name'] }}</h2><div class="small mut">Joined {{ u['created_at'][:10] }}</div></div><span class="tag g">{{ u['score'] }} pts</span></div>
<div class="small" style="margin-top:10px">📧 {{ u['email'] }}<br>📞 {{ u['phone'] or 'no phone' }}
{% if u['phone'] %} · <a href="tel:{{ u['phone'] }}">Call</a> · <a href="https://wa.me/{{ u['phone']|replace('+','') }}">WhatsApp</a>{% endif %}</div>
<div class="kpi" style="margin-top:12px"><div><span class="mut small">Orders</span><b>{{ st.orders }}</b></div><div><span class="mut small">Delivered</span><b>{{ st.delivered }}</b></div><div><span class="mut small">Wishlist</span><b>{{ st.wish }}</b></div></div>
<div class="row between" style="margin-top:8px"><span class="mut small">Total spent</span><b>{{ money(st.spent) }}</b></div>
<form method="post" action="{{ url_for('web.admin_points', uid=u['id']) }}" class="row" style="flex-wrap:nowrap;margin-top:10px"><input type="hidden" name="csrf" value="{{ csrf }}">
<input name="delta" placeholder="± points" inputmode="numeric" style="max-width:110px"><button class="btn alt sm">Adjust points</button></form></div>
{% if gallery %}<h3 style="margin-top:16px">Gallery (ordered or saved)</h3><div style="display:flex;gap:10px;overflow-x:auto;padding-bottom:6px">{% for g in gallery %}
<a href="{{ url_for('web.admin_product', pid=g['id']) }}" style="flex:none;width:90px;text-decoration:none;color:inherit"><img src="{{ url_for('web.img', fid=g['photo_file_id']) }}" alt="" style="width:90px;height:90px;object-fit:cover;border-radius:12px"><div class="small" style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis">{{ g['name'] }}</div></a>{% endfor %}</div>{% endif %}
<h3 style="margin-top:16px">Orders ({{ orders|length }})</h3>
{% for o in orders %}<a class="card" href="{{ url_for('web.admin_order', oid=o['id']) }}" style="display:block;padding:12px;margin-bottom:8px;text-decoration:none;color:inherit">
<div class="row between"><b>#AD-{{ '%05d'|format(o['id']) }}</b><span class="tag {{ 'ok' if o['status']=='DELIVERED' }}">{{ status_label.get(o['status'], o['status']) }}</span></div>
<div class="row between small mut"><span>{{ o['created_at'][:10] }}{% if o['points_awarded'] %} · +{{ o['points_awarded'] }} pts{% endif %}</span><b>{{ money(o['total']) }}</b></div></a>
{% else %}<p class="mut">No orders yet.</p>{% endfor %}
{% if wish %}<h3 style="margin-top:16px">Wishlist</h3><p class="small">{% for w in wish %}{{ w['name'] }}{{ ', ' if not loop.last }}{% endfor %}</p>{% endif %}""",
                      u=u, orders=orders, st=st, wish=wish, gallery=_user_gallery(uid, 24))


@bp.post("/admin/customers/<int:uid>/points")
@admin_required
def admin_points(uid):
    delta = to_int(request.form.get("delta"), 0)
    if delta:
        db().execute("UPDATE web_users SET score=MAX(0, score+?) WHERE id=?", (delta, uid))
        db().commit()
    return redirect(request.referrer or url_for("web.admin_customers"))


@bp.errorhandler(403)
def forbidden(_e):
    return page("Not allowed", "<h2>Not allowed</h2><p class='mut'>You don't have access to this page.</p>"), 403


@bp.errorhandler(404)
def not_found(_e):
    return page("Not found", "<h2>Page not found</h2><p><a class='btn gold' href='/'>Go home</a></p>"), 404


# ================================================================== registration into the bot's Flask app
def register(flask_app, cfg):
    from werkzeug.middleware.proxy_fix import ProxyFix
    CFG.update(cfg)
    init_web_db()
    _pkg_init()
    _ins_init()
    refresh_fabrics(True)
    # A stable secret key (kept in the database volume) so people stay signed in across redeploys.
    secret = os.environ.get("SECRET_KEY")
    if not secret:
        con = sqlite3.connect(CFG["DB"])
        row = con.execute("SELECT value FROM settings WHERE key='web_secret'").fetchone()
        if row and row[0]:
            secret = row[0]
        else:
            secret = secrets.token_hex(32)
            con.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('web_secret',?)", (secret,))
            con.commit()
        con.close()
    flask_app.secret_key = secret
    flask_app.wsgi_app = ProxyFix(flask_app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    flask_app.config.update(
        SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=bool(os.environ.get("RAILWAY_ENVIRONMENT") or os.environ.get("SITE_URL")),
        PERMANENT_SESSION_LIFETIME=timedelta(days=365), MAX_CONTENT_LENGTH=40 * 1024 * 1024)
    flask_app.register_blueprint(bp)
    start_autopost(flask_app)


# ================================================================== REELS (video + music, made by the app itself)
# A short vertical video (9:16) of the product: intro card, every photo with a slow zoom, an order card, and original
# music written in code (so there are no copyright problems). Posted to Instagram Reels and the Facebook Page.
REEL_W, REEL_H, REEL_FPS = 1080, 1920, 30
REEL_GOLD, REEL_INK = (212, 169, 74), (13, 13, 13)
REEL_MAX_BYTES = 9_500_000
MUSIC_SR = 44100


class ReelError(RuntimeError):
    pass


def _ffmpeg():
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        pass
    import shutil
    return shutil.which("ffmpeg")


def _reel_dir():
    d = os.path.join(os.path.dirname(os.path.abspath(CFG["DB"])), "reels")
    os.makedirs(d, exist_ok=True)
    return d


# ---------------------------------------------------------------- music
def _music_style(tone):
    return {"modest": "soft", "fabric": "lively"}.get(tone, "bold" if tone in ("watch", "shoes", "caps", "eyewear", "accessory") else "lively")


def make_music(style, seconds, seed, path):
    """Write an original instrumental (WAV). Styles: soft (elegant), lively (afro groove), bold (modern beat)."""
    import numpy as np
    import random as _random
    import wave
    sr = MUSIC_SR
    rnd = _random.Random(seed)
    rng = np.random.default_rng(rnd.randrange(1 << 30))
    n = int(sr * (seconds + 0.5))
    melodic, drums = np.zeros(n), np.zeros(n)

    def hz(m):
        return 440.0 * 2 ** ((m - 69) / 12)

    def put(buf, arr, at, gain=1.0):
        i = int(at * sr)
        if i >= n:
            return
        j = min(n, i + len(arr))
        buf[i:j] += arr[: j - i] * gain

    def tone(m, dur, kind):
        t = np.arange(int(sr * dur)) / sr
        f = hz(m)
        if kind == "pluck":
            w = np.sin(2 * np.pi * f * t) + 0.45 * np.sin(2 * np.pi * 2 * f * t) + 0.2 * np.sin(2 * np.pi * 3 * f * t)
            env = np.exp(-t * 5.5) * np.minimum(1, t / 0.004)
        elif kind == "bell":
            w = np.sin(2 * np.pi * f * t) + 0.35 * np.sin(2 * np.pi * 2.76 * f * t) + 0.15 * np.sin(2 * np.pi * 5.4 * f * t)
            env = np.exp(-t * 3.2) * np.minimum(1, t / 0.003)
        elif kind == "pad":
            w = sum(np.sin(2 * np.pi * f * (1 + d) * t) for d in (-0.003, 0, 0.003)) / 3 + 0.25 * np.sin(2 * np.pi * 2 * f * t)
            env = np.minimum(1, t / 0.4) * np.minimum(1, np.maximum(0, (dur - t)) / 0.4)
        elif kind == "lead":      # bright, buzzy hook that cuts through a phone speaker
            w = sum(np.sin(2 * np.pi * k * f * t) / k for k in range(1, 7))
            env = np.exp(-t * 5.0) * np.minimum(1, t / 0.003)
        elif kind == "bass":
            w = np.sin(2 * np.pi * f * t) + 0.35 * np.sin(2 * np.pi * 2 * f * t) + 0.12 * np.sin(2 * np.pi * 3 * f * t)
            env = np.exp(-t * 3.0) * np.minimum(1, t / 0.01)
        else:  # "sub": 808 with a quick pitch drop, saturated so small phone speakers can hear it
            ff = f * (1 + 1.2 * np.exp(-t * 28))
            w = np.tanh(2.2 * np.sin(2 * np.pi * np.cumsum(ff) / sr))
            env = np.exp(-t * 2.0) * np.minimum(1, t / 0.003)
        return w * env

    def kick():
        t = np.arange(int(sr * 0.32)) / sr
        return np.sin(2 * np.pi * np.cumsum(48 + 120 * np.exp(-t * 32)) / sr) * np.exp(-t * 9)

    def hat(d=0.05):
        t = np.arange(int(sr * d)) / sr
        x = rng.standard_normal(len(t))
        return (x - np.convolve(x, np.ones(6) / 6, "same")) * np.exp(-t * 80)

    def clap():
        t = np.arange(int(sr * 0.22)) / sr
        x = rng.standard_normal(len(t))
        x = np.convolve(x, np.ones(3) / 3, "same")
        env = np.exp(-t * 22) + 0.7 * np.exp(-np.maximum(0, t - 0.012) * 40) * (t > 0.012) + 0.5 * np.exp(-np.maximum(0, t - 0.024) * 40) * (t > 0.024)
        return x * env

    def snare():
        t = np.arange(int(sr * 0.2)) / sr
        return (rng.standard_normal(len(t)) * 0.7 + np.sin(2 * np.pi * 185 * t) * 0.5) * np.exp(-t * 20)

    if style == "soft":
        bpm, prog = 76, [("Am", [57, 60, 64]), ("F", [53, 57, 60]), ("C", [60, 64, 67]), ("G", [55, 59, 62])]
    elif style == "intense":
        bpm, prog = 128, [("Am", [57, 60, 64]), ("F", [53, 57, 60]), ("C", [60, 64, 67]), ("G", [55, 59, 62])]
    elif style == "lively":
        bpm, prog = 104, [("Dm", [50, 53, 57]), ("Bb", [46, 50, 53]), ("F", [53, 57, 60]), ("C", [48, 52, 55])]
    else:
        bpm, prog = 92, [("Am", [57, 60, 64]), ("F", [53, 57, 60]), ("C", [60, 64, 67]), ("G", [55, 59, 62])]
    step = 60.0 / bpm / 4
    bar = step * 16
    bars = int(seconds / bar) + 1
    penta = [69, 72, 74, 76, 79, 81]
    for b in range(bars):
        name, ch = prog[b % 4]
        t0 = b * bar
        if style == "soft":
            for m in ch:
                put(melodic, tone(m - 12, bar + 0.4, "pad"), t0, 0.16)
            pat = [rnd.choice(ch) + 12 for _ in range(8)]
            for k, m in enumerate(pat):
                put(melodic, tone(m + (12 if rnd.random() < 0.25 else 0), 1.2, "bell" if k % 4 == 0 else "pluck"), t0 + k * 2 * step, 0.30)
            for s_ in (0, 8):
                put(drums, kick(), t0 + s_ * step, 0.45)
            for s_ in (4, 12):
                put(drums, hat(0.09), t0 + s_ * step, 0.22)
            for s_ in range(0, 16, 2):
                put(drums, hat(), t0 + s_ * step, 0.07)
        elif style == "intense":
            root = ch[0] - 24
            for s_ in (0, 4, 8, 12):                                   # four on the floor
                put(drums, kick(), t0 + s_ * step, 0.72)
            for s_ in (4, 12):
                put(drums, clap(), t0 + s_ * step, 0.55)
            for s_ in range(16):
                put(drums, hat(0.035), t0 + s_ * step, 0.13 if s_ % 2 == 0 else 0.07)
            for s_ in (2, 6, 10, 14):                                  # open off-beat hats
                put(drums, hat(0.11), t0 + s_ * step, 0.20)
            for s_ in (0, 2, 3, 6, 8, 10, 11, 14):                     # rolling bass
                put(melodic, tone(root + 12, step * 1.6, "sub"), t0 + s_ * step, 0.50 if s_ in (0, 8) else 0.34)
            shift = ch[0] - 57                                         # one simple hook that follows the chords
            for s_, k_ in zip((0, 3, 6, 8, 10, 12, 14), (3, 3, 4, 3, 2, 0, 2)):
                put(melodic, tone(penta[k_] + shift, 0.32, "lead"), t0 + s_ * step, 0.20)
            for m in ch:
                put(melodic, tone(m, bar, "pad"), t0, 0.06)
            if b % 4 == 3:                                             # snare roll + riser into the next phrase
                for s_ in range(8, 16):
                    put(drums, snare(), t0 + s_ * step, 0.18 + 0.05 * (s_ - 8))
                ln = int(step * 8 * sr)
                rise = rng.standard_normal(ln) * np.linspace(0.0, 0.35, ln) ** 2
                put(drums, rise - np.convolve(rise, np.ones(8) / 8, "same"), t0 + 8 * step, 0.9)
        elif style == "lively":
            root = ch[0] - 12
            for s_ in (0, 6, 10):
                put(drums, kick(), t0 + s_ * step, 0.6)
            for s_ in (4, 12):
                put(drums, clap(), t0 + s_ * step, 0.45)
            for s_ in range(16):
                put(drums, hat(0.04 if s_ % 2 else 0.06), t0 + s_ * step, 0.16 if s_ % 4 == 0 else 0.09)
            for s_ in (0, 3, 6, 10, 13):
                put(melodic, tone(root, step * 3, "bass"), t0 + s_ * step, 0.55)
            for s_ in (2, 7, 10, 14):
                for m in ch:
                    put(melodic, tone(m + 12, 0.5, "pluck"), t0 + s_ * step, 0.12)
            for s_ in sorted(rnd.sample(range(16), 5)):
                put(melodic, tone(rnd.choice(ch) + 24, 0.5, "bell"), t0 + s_ * step, 0.11)
        else:
            root = ch[0] - 24
            for s_ in (0, 7, 10):
                put(drums, kick(), t0 + s_ * step, 0.55)
            put(drums, clap(), t0 + 8 * step, 0.5)
            for s_ in range(16):
                if rnd.random() < 0.9:
                    put(drums, hat(0.035), t0 + s_ * step, 0.14 if s_ % 2 == 0 else 0.07)
            for s_ in (0, 10):
                put(melodic, tone(root + 12, step * 8, "sub"), t0 + s_ * step, 0.62)
            for s_ in sorted(rnd.sample(range(16), 6)):
                put(melodic, tone(rnd.choice(penta), 0.6, "pluck"), t0 + s_ * step, 0.22)
            for m in ch:
                put(melodic, tone(m, bar, "pad"), t0, 0.07)
    # a little room reverb on the melodic part
    ir = rng.standard_normal(int(sr * 0.8)) * np.exp(-np.arange(int(sr * 0.8)) / (sr * 0.2))
    blk = 65536
    size = 1 << (blk + len(ir) - 1).bit_length()
    irf = np.fft.rfft(ir, size)
    wet = np.zeros(n + size)
    for s0 in range(0, n, blk):                       # overlap-add: small memory instead of one huge FFT
        seg = np.fft.irfft(np.fft.rfft(melodic[s0:s0 + blk], size) * irf, size)
        wet[s0:s0 + size] += seg
    wet = wet[:n]
    wet *= (np.abs(melodic).max() / (np.abs(wet).max() or 1)) * 0.5
    mix = melodic + wet + drums
    mix = np.tanh(mix * 1.1)
    mix /= (np.abs(mix).max() or 1) / 0.9
    fin, fout = int(sr * 0.25), int(sr * 1.6)
    mix[:fin] *= np.linspace(0, 1, fin)
    mix[-fout:] *= np.linspace(1, 0, fout)
    pcm = (mix * 32767).astype(np.int16)
    with wave.open(path, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(np.repeat(pcm[:, None], 2, axis=1).tobytes())
    return path


# ---------------------------------------------------------------- picture scenes
def _reel_text(s):
    return re.sub(r"[^\w\s&'’.,\-+/()%₦:!@#]", "", s or "").strip()


def _glyph_ok(font, ch="₦"):
    try:
        return font.getmask(ch).getbbox() != font.getmask("￿").getbbox()
    except Exception:
        return False


def _price_text(font, s):
    return s if _glyph_ok(font) else s.replace("₦", "NGN ")


def _fit_cover(im, w, h):
    sc = max(w / im.width, h / im.height)
    im = im.resize((max(w, int(im.width * sc + .5)), max(h, int(im.height * sc + .5))))
    l, t = (im.width - w) // 2, (im.height - h) // 2
    return im.crop((l, t, l + w, t + h))


def _fit_inside(im, w, h):
    sc = min(w / im.width, h / im.height)
    return im.resize((max(1, int(im.width * sc)), max(1, int(im.height * sc))))


def _wrap(draw, text, font, maxw, lines=2):
    words, out, cur = text.split(), [], ""
    for wd in words:
        t = (cur + " " + wd).strip()
        if draw.textlength(t, font=font) <= maxw or not cur:
            cur = t
        else:
            out.append(cur)
            cur = wd
    out.append(cur)
    if len(out) > lines:
        out = out[:lines]
        out[-1] = out[-1].rstrip(".,") + "…"
    return out


def _reel_logo(size):
    from PIL import Image, ImageDraw
    lg = _logo_image()
    if lg is None:
        return None
    lg = _fit_cover(lg.convert("RGB"), size, size)
    m = Image.new("L", (size, size), 0)
    ImageDraw.Draw(m).ellipse((0, 0, size - 1, size - 1), fill=255)
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    out.paste(lg, (0, 0), m)
    return out


def _centered(draw, text, font, y, fill, W=REEL_W):
    draw.text(((W - draw.textlength(text, font=font)) / 2, y), text, font=font, fill=fill)


def _gradient():
    from PIL import Image
    top, bot = (24, 20, 14), (6, 6, 6)
    col = Image.new("RGB", (1, REEL_H))
    col.putdata([tuple(int(top[i] + (bot[i] - top[i]) * y / REEL_H) for i in range(3)) for y in range(REEL_H)])
    return col.resize((REEL_W, REEL_H))


def _fit_font(draw, text, size, maxw=880):
    while size > 30:
        f = _font(size)
        if draw.textlength(_price_text(f, text), font=f) <= maxw:
            return f
        size -= 4
    return _font(30)


def _pill(draw, text, font, cx, y, pad=36):
    text = _price_text(font, text)
    w = draw.textlength(text, font=font)
    h = font.size + 30
    draw.rounded_rectangle((cx - w / 2 - pad, y, cx + w / 2 + pad, y + h), radius=h // 2, fill=REEL_GOLD)
    draw.text((cx - w / 2, y + 12), text, font=font, fill=REEL_INK)
    return y + h


def reel_prices(p):
    """Every price of the product as (label, amount) rows: each fabric, or per yard / per trouser, or the single price."""
    rows = []
    for k, v in fabric_prices(p["id"]).items():
        rows.append((FABRIC_NAME[k].replace(" Fabric", ""), money(v)))
    if not rows and p["price"]:
        rows = [("", money(p["price"]))]
    return rows


def _price_block(draw, rows, y, big=True):
    """One gold pill for a single price, or a neat panel listing every price. Returns the bottom y."""
    if not rows:
        return y
    if len(rows) == 1 and not rows[0][0]:
        fp = _fit_font(draw, rows[0][1], 62 if big else 60)
        return _pill(draw, rows[0][1], fp, REEL_W / 2, y)
    fl, fa = _font(46, bold=False), _font(50)
    rh, pad, W = 70, 26, 880
    h = rh * len(rows) + pad * 2
    x0 = (REEL_W - W) // 2
    draw.rounded_rectangle((x0, y, x0 + W, y + h), radius=34, fill=(20, 17, 12), outline=REEL_GOLD, width=4)
    for i, (lab, amt) in enumerate(rows):
        ty = y + pad + i * rh
        draw.text((x0 + 36, ty + 4), lab, font=fl, fill=(240, 240, 240))
        t = _price_text(fa, amt)
        draw.text((x0 + W - 36 - draw.textlength(t, font=fa), ty), t, font=fa, fill=REEL_GOLD)
        if i < len(rows) - 1:
            draw.line((x0 + 30, ty + rh - 4, x0 + W - 30, ty + rh - 4), fill=(70, 60, 40), width=2)
    return y + h


# ---- design v2: scenes adapt to the product (photo count, photo shape, colour labels, description, prices)
REEL_DESIGN = "v2"
REEL_TAGLINE = "Modesty  •  Elegance  •  Quality"
REEL_CLOSING = "Shop Anytime, Anywhere"
REEL_PLACE = "Bauchi, Nigeria  |  Delivery nationwide"
REEL_MAX_SECONDS = 30.0           # keeps every video comfortably under 10 MB
MARGIN_X = 90                     # text stays clear of the edge so the slow zoom never cuts it


def reel_items(pid):
    """Every in-stock photo of the product with its colour label. Nothing is dropped for a fixed number of slots."""
    return [x for x in product_photos(pid) if not x["sold_out"]]


def _reel_info(p):
    """Description, variety (colours) and features exactly as entered, cleaned for the screen. Empty = not shown."""
    return tuple(_reel_text(p[k] or "") for k in ("description", "variety", "features"))


def _load(path):
    from PIL import Image
    im = Image.open(path).convert("RGB")
    im.thumbnail((1600, 1600))
    return im


def _backdrop(im, dim=0.58):
    """A blurred, darkened copy of the photo that fills the screen (made small first, so it is fast and light)."""
    from PIL import Image, ImageFilter
    small = _fit_cover(im, 270, 480).filter(ImageFilter.GaussianBlur(10)).resize((REEL_W, REEL_H))
    return Image.blend(small, Image.new("RGB", (REEL_W, REEL_H), REEL_INK), dim)


def _shade(bg, y0, y1, a0, a1):
    """Darken a horizontal band from opacity a0 to a1 so text stays readable on any photo."""
    from PIL import Image
    h = max(1, y1 - y0)
    m = Image.new("L", (1, h))
    m.putdata([int(a0 + (a1 - a0) * i / h) for i in range(h)])
    m = m.resize((REEL_W, h))
    bg.paste(Image.new("RGB", (REEL_W, h), (0, 0, 0)), (0, y0), m)


def _brand_bar(bg, d):
    lg = _reel_logo(84)
    if lg:
        bg.paste(lg, (MARGIN_X, 64), lg)
    d.text((MARGIN_X + 104, 84), "AD FASHION SHOP", font=_font(38), fill=REEL_GOLD)


def _measure_price(rows, big=True):
    from PIL import Image, ImageDraw
    if not rows:
        return 0
    return _price_block(ImageDraw.Draw(Image.new("RGB", (REEL_W, 900))), rows, 0, big)


def _tag(d, text, cx, y, size=40):
    f = _font(size)
    w = d.textlength(text, font=f)
    d.rounded_rectangle((cx - w / 2 - 28, y, cx + w / 2 + 28, y + size + 26), radius=(size + 26) // 2, outline=REEL_GOLD, width=3, fill=(14, 12, 8))
    d.text((cx - w / 2, y + 11), text, font=f, fill=REEL_GOLD)
    return y + size + 26


def _ribbon(d, rows, nums, y):
    """Short price line for the middle scenes: the single price, or 'From' the lowest one. Full prices are on the first and last scenes."""
    if not rows:
        return y
    if len(rows) == 1:
        txt = rows[0][1]
    else:
        txt = "From " + money(min(nums)) if nums else rows[0][1]
    f = _fit_font(d, txt, 54, 820)
    return _pill(d, txt, f, REEL_W / 2, y)


def _name_lines(d, name, size, maxw=900, lines=2):
    """Largest size (down to 40) at which the whole name fits in the allowed lines; only then is it shortened with ..."""
    while size > 40:
        f = _font(size)
        if len(_wrap(d, name, f, maxw, 99)) <= lines:
            return f, _wrap(d, name, f, maxw, lines)
        size -= 4
    f = _font(40)
    return f, _wrap(d, name, f, maxw, lines)


def _text_block(bg, d, name, rows, nums, label, first, bottom=110):
    """Label tag, product name and prices stacked up from the bottom. Prices in full on the first scene, ribbon after."""
    ph = _measure_price(rows, True) if first else (86 if rows else 0)
    f, ls = _name_lines(d, name, 62)
    lh = 74
    y_price = REEL_H - bottom - ph
    y_name = y_price - 22 - lh * len(ls)
    top = y_name - (96 if label else 30)
    _shade(bg, max(0, top - 150), REEL_H, 0, 225)
    d = ImageDraw_for(bg)
    y = y_name - 84
    if label:
        _tag(d, label[:28], REEL_W / 2, y)
    yy = y_name
    for ln in ls:
        _centered(d, ln, f, yy, (255, 255, 255))
        yy += lh
    if rows:
        if first:
            _price_block(d, rows, y_price, True)
        else:
            _ribbon(d, rows, nums, y_price)
    return d


def ImageDraw_for(bg):
    from PIL import ImageDraw
    return ImageDraw.Draw(bg)


def _scene_hero(im, name, rows, nums, label, first):
    """Full-screen product shot (portrait photos): the picture fills the frame, text sits on a soft dark fade."""
    bg = _fit_cover(im, REEL_W, REEL_H)
    _shade(bg, 0, 300, 170, 0)
    d = ImageDraw_for(bg)
    _brand_bar(bg, d)
    _text_block(bg, d, name, rows, nums, label, first)
    return bg


def _scene_frame(im, name, rows, nums, label, first):
    """Framed shot over a blurred copy of the same photo (square and wide photos keep every pixel)."""
    from PIL import Image, ImageDraw, ImageFilter
    bg = _backdrop(im)
    d = ImageDraw.Draw(bg)
    _brand_bar(bg, d)
    ph = _measure_price(rows, True) if first else (86 if rows else 0)
    box_h = REEL_H - 230 - (ph + 22 + 74 * 2 + (96 if label else 30) + 110)
    fg = _fit_inside(im, 960, max(500, box_h))
    msk = Image.new("L", fg.size, 0)
    ImageDraw.Draw(msk).rounded_rectangle((0, 0, fg.width - 1, fg.height - 1), radius=36, fill=255)
    x, y = (REEL_W - fg.width) // 2, 220 + (max(500, box_h) - fg.height) // 2
    sh = Image.new("RGBA", (REEL_W, REEL_H), (0, 0, 0, 0))
    ImageDraw.Draw(sh).rounded_rectangle((x, y + 18, x + fg.width, y + fg.height + 18), radius=36, fill=(0, 0, 0, 150))
    bg = Image.alpha_composite(bg.convert("RGBA"), sh.filter(ImageFilter.GaussianBlur(26))).convert("RGB")
    bg.paste(fg, (x, y), msk)
    d = ImageDraw.Draw(bg)
    d.rounded_rectangle((x, y, x + fg.width, y + fg.height), radius=36, outline=REEL_GOLD, width=3)
    _text_block(bg, d, name, rows, nums, label, first)
    return bg


def _scene_detail(im, name, rows, nums, label):
    """Close-up: a tighter crop of the same photo (no new content), inside a thin gold frame."""
    w, h = im.size
    cw, ch = int(w * 0.66), int(h * 0.62)
    l, t = (w - cw) // 2, int(h * 0.08)
    bg = _fit_cover(im.crop((l, t, l + cw, t + ch)), REEL_W, REEL_H)
    _shade(bg, 0, 300, 170, 0)
    d = ImageDraw_for(bg)
    _brand_bar(bg, d)
    d.rectangle((34, 34, REEL_W - 35, REEL_H - 35), outline=REEL_GOLD, width=3)
    _text_block(bg, d, name, rows, nums, label, False)
    return bg


def _scene_collage(ims, labels, name, rows, nums):
    """Two to four photos on one screen (used when a product has many photos, so the Reel stays short)."""
    from PIL import Image, ImageDraw
    g = len(ims)
    bg = _backdrop(ims[0], 0.72)
    d = ImageDraw.Draw(bg)
    _brand_bar(bg, d)
    if g == 2:
        boxes = [(30, 210, 500, 1180), (550, 210, 500, 1180)]
    elif g == 3:
        boxes = [(30, 210, 1020, 760), (30, 990, 500, 520), (550, 990, 500, 520)]
    else:
        boxes = [(30, 210, 500, 640), (550, 210, 500, 640), (30, 870, 500, 640), (550, 870, 500, 640)]
    for im, lab, (x, y, w, h) in zip(ims, labels, boxes):
        card = _fit_cover(im, w, h)
        m = Image.new("L", (w, h), 0)
        ImageDraw.Draw(m).rounded_rectangle((0, 0, w - 1, h - 1), radius=28, fill=255)
        bg.paste(card, (x, y), m)
        d.rounded_rectangle((x, y, x + w, y + h), radius=28, outline=REEL_GOLD, width=3)
        if lab:
            f = _font(32)
            tw = d.textlength(lab[:22], font=f)
            d.rounded_rectangle((x + 14, y + h - 66, x + 40 + tw, y + h - 14), radius=22, fill=(14, 12, 8))
            d.text((x + 27, y + h - 60), lab[:22], font=f, fill=REEL_GOLD)
    bottom = max(y + h for (x, y, w, h) in boxes[:g])
    f, ls = _name_lines(d, name, 58)
    yy = bottom + 40
    for ln in ls:
        _centered(d, ln, f, yy, (255, 255, 255))
        yy += 70
    _ribbon(d, rows, nums, min(yy + 8, REEL_H - 190))
    return bg


def _scene_info(im, name, rows, desc, var, feat):
    """Product information, shown only when the product really has it: description, variety, features, every price."""
    from PIL import Image, ImageDraw
    bg = _backdrop(im, 0.78)
    d = ImageDraw.Draw(bg)
    _brand_bar(bg, d)
    ph = _measure_price(rows, False)
    sz = 380
    card = _fit_cover(im, sz, sz)
    m = Image.new("L", (sz, sz), 0)
    ImageDraw.Draw(m).rounded_rectangle((0, 0, sz - 1, sz - 1), radius=36, fill=255)
    bg.paste(card, ((REEL_W - sz) // 2, 210), m)
    d.rounded_rectangle(((REEL_W - sz) // 2, 210, (REEL_W + sz) // 2, 210 + sz), radius=36, outline=REEL_GOLD, width=3)
    f, ls = _name_lines(d, name, 58)
    y = 210 + sz + 44
    for ln in ls:
        _centered(d, ln, f, y, REEL_GOLD)
        y += 70
    d.line((REEL_W / 2 - 90, y + 6, REEL_W / 2 + 90, y + 6), fill=REEL_GOLD, width=4)
    y += 40
    limit = REEL_H - 110 - ph - 30
    body, lab = _font(42, bold=False), _font(34)
    for head, text, mx in (("", desc, 4), ("Colours / Variety", var, 2), ("Features", feat, 2)):
        if not text:
            continue
        if head:
            if y + 110 > limit:
                break
            d.text((MARGIN_X, y), head.upper(), font=lab, fill=REEL_GOLD)
            y += 46
        room = max(1, min(mx, (limit - y) // 56))
        for ln in _wrap(d, text, body, REEL_W - 2 * MARGIN_X, room):
            d.text((MARGIN_X, y), ln, font=body, fill=(238, 238, 238))
            y += 56
        y += 18
    _price_block(d, rows, REEL_H - 110 - ph, False)
    return bg


def _scene_intro():
    from PIL import ImageDraw
    bg = _gradient()
    d = ImageDraw.Draw(bg)
    lg = _reel_logo(520)
    if lg:
        d.ellipse((REEL_W / 2 - 292, 508, REEL_W / 2 + 292, 1092), outline=REEL_GOLD, width=8)
        d.ellipse((REEL_W / 2 - 310, 490, REEL_W / 2 + 310, 1110), outline=(110, 88, 40), width=2)
        bg.paste(lg, ((REEL_W - 520) // 2, 540), lg)
    _centered(d, "AD FASHION SHOP", _font(86), 1190, REEL_GOLD)
    d.line((REEL_W / 2 - 160, 1320, REEL_W / 2 + 160, 1320), fill=REEL_GOLD, width=3)
    f = _fit_font(d, REEL_TAGLINE, 46, 900)
    _centered(d, REEL_TAGLINE, f, 1350, (235, 235, 235))
    return bg


def _scene_outro(first_im, name, rows, site_txt, wa):
    """Closing order screen. The photo card and prices size themselves to however many prices there are."""
    from PIL import Image, ImageDraw
    bg = _gradient()
    d = ImageDraw.Draw(bg)
    n = len(rows)
    sz = 560 if n <= 1 else max(330, 560 - 55 * (n - 1))
    f, ls = _name_lines(d, name, 54, 940)
    est = 170 + sz + 44 + 150 + 66 * len(ls) + 10 + _measure_price(rows, False) + 96 + 42
    y = 170 + max(0, min(150, (1640 - est) // 2))             # few prices: centre the block instead of leaving a gap
    try:
        card = _fit_cover(first_im, sz, sz)
        msk = Image.new("L", (sz, sz), 0)
        ImageDraw.Draw(msk).rounded_rectangle((0, 0, sz - 1, sz - 1), radius=40, fill=255)
        bg.paste(card, ((REEL_W - sz) // 2, y), msk)
        d.rounded_rectangle(((REEL_W - sz) // 2, y, (REEL_W + sz) // 2, y + sz), radius=40, outline=REEL_GOLD, width=3)
    except Exception:
        pass
    y += sz + 44
    _centered(d, "ORDER NOW", _font(112), y, REEL_GOLD)
    y += 150
    for ln in ls:
        _centered(d, ln, f, y, (255, 255, 255))
        y += 66
    y = _price_block(d, rows, y + 10, False)
    f2 = _font(42, bold=False)
    _centered(d, "Tap the link in our bio", f2, y + 40, (235, 235, 235))
    if wa:
        _centered(d, f"WhatsApp {wa}", f2, y + 96, (235, 235, 235))
    _centered(d, REEL_CLOSING, _font(40), 1700, REEL_GOLD)
    _centered(d, REEL_PLACE, _font(32, bold=False), 1790, (170, 170, 170))
    return bg


def _plan_reel(items, rows_n, info):
    """Decide the scenes and how long each one lasts from what this product really has.
    Returns [(kind, [photo indexes], seconds)]."""
    n = len(items)
    desc, var, feat = info
    has_info = bool(desc or var or feat)
    first_t = 3.2 + 0.4 * max(0, min(rows_n, 5) - 2)
    if n == 1 and not has_info:
        first_t += 1.0
    plan = [("intro", [], 1.5), ("first", [0], first_t)]
    if has_info:
        words = len((desc + " " + var + " " + feat).split())
        plan.append(("info", [0], min(4.6, max(2.6, 1.0 + 0.26 * words))))
    head = min(n, 6)                                   # the first six photos each get their own scene
    for k, i in enumerate(range(1, head)):
        plan.append(("detail" if k % 3 == 2 else "single", [i], 2.3 + (0.3 if items[i]["label"] else 0)))
    tail = list(range(head, n))                        # photo 7 onward are grouped so a big product stays short
    g = 2 if len(tail) <= 12 else 3 if len(tail) <= 24 else 4
    for s0 in range(0, len(tail), g):
        grp = tail[s0:s0 + g]
        plan.append(("single" if len(grp) == 1 else "collage", grp, 2.6 + 0.3 * max(0, len(grp) - 2)))
    plan.append(("outro", [0], min(5.0, max(3.0, 2.4 + 0.4 * rows_n))))
    total = sum(t for _, _, t in plan)
    if total > REEL_MAX_SECONDS:                                   # long products: tighten the middle, never drop a photo
        fixed = plan[0][2] + plan[-1][2]
        f = max(0.4, (REEL_MAX_SECONDS - fixed) / (total - fixed))
        plan = [(k, ix, t if k in ("intro", "outro") else max(1.4, round(t * f, 2))) for k, ix, t in plan]
    return plan


# ---- motion and fades, varied from scene to scene (cheap: one filter per picture, no heavy cross-blends)
def _motion(i, frames, w, h):
    s = i % 4
    cy = "y='ih/2-(ih/zoom/2)'"
    if s == 0:
        return f"zoompan=z='min(zoom+0.0006,1.10)':x='iw/2-(iw/zoom/2)':{cy}"
    if s == 1:
        return f"zoompan=z='1.10':x='(iw-iw/zoom)*on/{frames}':{cy}"
    if s == 2:
        return f"zoompan=z='if(eq(on,0),1.10,max(zoom-0.0006,1.0))':x='iw/2-(iw/zoom/2)':{cy}"
    return f"zoompan=z='1.10':x='(iw-iw/zoom)*(1-on/{frames})':{cy}"


# ---------------------------------------------------------------- put it together with ffmpeg
def _encode_video(ff, work, files, durs, fades, wav, total, tmp_out):
    """Turn the finished scene pictures + music into one MP4 (one small ffmpeg at a time keeps memory low)."""
    import subprocess
    def run(cmd):
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            why = (r.stderr or "").strip()[-250:]
            if r.returncode < 0 or not why:
                why = f"the video tool was stopped (code {r.returncode}), most likely the server ran out of memory. " + why
            raise ReelError("Video maker error: " + why)

    def render(w, h, rate="1500k"):
        """One small clip per picture (one ffmpeg at a time keeps memory low), joined without re-encoding."""
        clips = []
        for i, f in enumerate(files):
            d = durs[i]
            frames = int(round(d * REEL_FPS))
            vf = (f"scale={int(w * 1.1)}:{int(h * 1.1)},{_motion(i, frames, w, h)}"
                  f":d={frames}:s={w}x{h}:fps={REEL_FPS},fade=t=in:st=0:d=0.3:color={fades[i]},"
                  f"fade=t=out:st={d - 0.3:.2f}:d=0.3,format=yuv420p")
            clip = os.path.join(work, f"c{i}.mp4")
            run([ff, "-y", "-loglevel", "error", "-i", f, "-vf", vf, "-frames:v", str(frames), "-an",
                 "-c:v", "libx264", "-preset", "ultrafast", "-crf", "26", "-maxrate", rate, "-bufsize", "2M",
                 "-profile:v", "high", "-pix_fmt", "yuv420p",
                 "-r", str(REEL_FPS), "-g", "60", "-threads", "1", "-filter_threads", "1", clip])
            clips.append(clip)
        lst = os.path.join(work, "list.txt")
        with open(lst, "w") as fh:
            fh.write("".join(f"file '{c}'\n" for c in clips))
        run([ff, "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", lst, "-i", wav,
             "-map", "0:v", "-map", "1:a", "-c:v", "copy", "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
             "-t", f"{total:.2f}", "-movflags", "+faststart", tmp_out])

    try:
        render(REEL_W, REEL_H)
        if os.path.getsize(tmp_out) > REEL_MAX_BYTES:       # keep every video under 10 MB
            os.remove(tmp_out)
            render(720, 1280, "1000k")
    except ReelError as e:
        if "stopped" not in str(e):
            raise
        for f in os.listdir(work):                    # the server is small: try again at 720x1280 (still fine for Reels)
            if f.startswith("c") and f.endswith(".mp4"):
                os.remove(os.path.join(work, f))
        render(720, 1280)


def make_reel(p, take=0):
    """Build (or reuse) the Reel for a product. Returns the MP4 path."""
    import subprocess
    ff = _ffmpeg()
    if not ff:
        raise ReelError("The video tool (FFmpeg) is not installed on the server.")
    items = []
    with _share_tmp():                                   # photos fetched just for this Reel are removed again after 15 minutes
        for x in reel_items(p["id"]):
            pth = fetch_file(x["file_id"])
            if pth:
                items.append({"fid": x["file_id"], "path": pth, "label": _reel_text(x["label"])[:28]})
    if not items:
        raise ReelError("This product has no picture to make a video from.")
    name = _reel_text(p["name"]) or "New arrival"
    rows = reel_prices(p)
    nums = list(fabric_prices(p["id"]).values()) or ([p["price"]] if p["price"] else [])
    info = _reel_info(p)
    wa = CFG.get("WHATSAPP", "")
    tone = tone_of(p)
    key = hashlib.sha256("|".join([REEL_DESIGN, p["id"], name, repr(rows), repr(info), repr([(i["fid"], i["label"]) for i in items]),
                                    str(take), setting("web_logo"), wa, time.strftime("%Y-%m-%d")]).encode()).hexdigest()[:12]
    out = os.path.join(_reel_dir(), f"{re.sub(r'[^A-Za-z0-9]', '', p['id'])[:20] or 'p'}_{key}.mp4")
    if os.path.exists(out) and os.path.getsize(out) > 10000:
        return out
    work = os.path.join(_reel_dir(), f"tmp_{key}_{secrets.token_hex(3)}")     # own folder per build, so two builds never clash
    os.makedirs(work, exist_ok=True)
    tmp_out = os.path.join(work, "out.mp4")
    try:
        import gc
        plan = _plan_reel(items, len(rows), info)
        files, durs, fades = [], [], []
        site = site_base()
        for i, (kind, ix, d) in enumerate(plan):          # one scene in memory at a time
            if kind == "intro":
                im = _scene_intro()
            elif kind == "outro":
                first = _load(items[0]["path"])
                im = _scene_outro(first, name, rows, site, wa)
                first.close()
            elif kind == "info":
                src = _load(items[0]["path"])
                im = _scene_info(src, name, rows, *info)
                src.close()
            elif kind == "collage":
                srcs = [_load(items[k]["path"]) for k in ix]
                im = _scene_collage(srcs, [items[k]["label"] for k in ix], name, rows, nums)
                for sx in srcs:
                    sx.close()
            else:                                           # first / single / detail: one photo
                k = ix[0]
                src = _load(items[k]["path"])
                tall = src.width / src.height < 0.72
                lab = items[k]["label"]
                if kind == "detail" and min(src.size) >= 800:
                    im = _scene_detail(src, name, rows, nums, lab)
                elif tall:
                    im = _scene_hero(src, name, rows, nums, lab, kind == "first")
                else:
                    im = _scene_frame(src, name, rows, nums, lab, kind == "first")
                src.close()
            f = os.path.join(work, f"s{i}.png")
            im.save(f)
            im.close()
            del im
            files.append(f)
            durs.append(d)
            fades.append("0xD4A94A" if (i % 2 == 1 and kind not in ("intro", "outro")) else "black")
        gc.collect()
        total = sum(durs)
        seed = int(hashlib.sha256(f"{p['id']}-{take}-{time.strftime('%Y%m%d')}".encode()).hexdigest()[:8], 16)
        wav = os.path.join(work, "music.wav")
        make_music(_music_style(tone), total, seed, wav)

        _encode_video(ff, work, files, durs, fades, wav, total, tmp_out)
        if not os.path.exists(tmp_out) or os.path.getsize(tmp_out) < 10000:
            raise ReelError("Video maker error: the video file was not created.")
        os.replace(tmp_out, out)
    finally:
        import shutil
        shutil.rmtree(work, ignore_errors=True)
    purge_reels(keep=out)
    return out


def purge_reels(older_minutes=15, keep=None):
    """Videos are only kept while needed (preview or sending). Anything older than an hour is deleted."""
    d, cutoff = _reel_dir(), time.time() - older_minutes * 60
    for x in os.listdir(d):
        pth = os.path.join(d, x)
        try:
            if pth != keep and os.path.getmtime(pth) < cutoff and (x.endswith(".mp4") or x.startswith("tmp_")):
                if os.path.isdir(pth):
                    import shutil
                    shutil.rmtree(pth, ignore_errors=True)
                else:
                    os.remove(pth)
        except OSError:
            pass


def _discard_video(path, delay=0):
    def rm():
        try:
            os.remove(path)
        except OSError:
            pass
    if delay:
        t = threading.Timer(delay, rm)
        t.daemon = True
        t.start()
    else:
        rm()


def _vid_sig(name):
    return _pub_sig("reel/" + name)


def pub_vid_url(path):
    n = os.path.basename(path)
    return f"{site_base()}/pubvid/{_vid_sig(n)}/{n}"


@bp.get("/pubvid/<sig>/<name>")
def pubvid(sig, name):
    """Public (signed) video link. Instagram and Facebook download the Reel from here."""
    import hmac
    if not re.fullmatch(r"[A-Za-z0-9_\-]+\.mp4", name) or not hmac.compare_digest(sig, _vid_sig(name)):
        abort(404)
    path = os.path.join(_reel_dir(), name)
    if not os.path.exists(path):
        abort(404)
    return send_file(path, mimetype="video/mp4", conditional=True, max_age=3600)


@bp.get("/admin/reelfile/<name>")
@admin_required
def admin_reelfile(name):
    path = os.path.join(_reel_dir(), name)
    if not re.fullmatch(r"[A-Za-z0-9_\-]+\.mp4", name) or not os.path.exists(path):
        abort(404)
    return send_file(path, mimetype="video/mp4", conditional=True, max_age=300)


# ---------------------------------------------------------------- posting a Reel
def post_instagram_reel(video_url, caption, cover_url=None):
    try:
        rid = _post_instagram_reel(video_url, caption, cover_url)
    except RuntimeError as e:
        m = str(e).lower()
        if ("does not exist" in m or "unsupported post request" in m) and _ig_heal():
            rid = _post_instagram_reel(video_url, caption, cover_url)
        else:
            raise
    add_story("ig", video_url, video=True)
    return rid


@_loc_retry
def _post_instagram_reel(video_url, caption, cover_url=None):
    base, tok = _ig_target()
    ig = setting("meta_ig_id")
    params = dict({"media_type": "REELS", "video_url": video_url, "caption": caption, "share_to_feed": "true", "access_token": tok}, **_lp("location_id"))
    try:
        cid = _graph("POST", f"/{ig}/media", dict(params, cover_url=cover_url) if cover_url else params, base=base)["id"]
    except Exception as e:
        if not cover_url or "cover" not in str(e).lower():
            raise
        cid = _graph("POST", f"/{ig}/media", params, base=base)["id"]      # the cover was refused: post the Reel without it
    _ig_wait(cid, tok, base, tries=70, pause=3)                 # Instagram needs a little while to process a video
    return _ig_publish(ig, cid, tok, base)


def _fb_set_cover(video_id, tok, cover_bytes):
    """Best effort: give the Facebook Reel a product picture as its thumbnail. Never stops the post."""
    try:
        b = "----adcover" + secrets.token_hex(8)
        body = (f"--{b}\r\nContent-Disposition: form-data; name=\"is_preferred\"\r\n\r\ntrue\r\n"
                f"--{b}\r\nContent-Disposition: form-data; name=\"access_token\"\r\n\r\n{tok}\r\n"
                f"--{b}\r\nContent-Disposition: form-data; name=\"source\"; filename=\"cover.jpg\"\r\nContent-Type: image/jpeg\r\n\r\n").encode() \
               + cover_bytes + f"\r\n--{b}--\r\n".encode()
        req = urllib.request.Request(f"https://graph.facebook.com/v21.0/{video_id}/thumbnails", data=body, method="POST",
                                     headers={"Content-Type": f"multipart/form-data; boundary={b}"})
        urllib.request.urlopen(req, timeout=60).read()
    except Exception:
        pass


def post_facebook_reel(video_url, caption, info=None, cover_bytes=None):
    page, tok = setting("meta_fb_page_id"), setting("meta_page_token")
    try:
        s = _graph("POST", f"/{page}/video_reels", {"upload_phase": "start", "access_token": tok})
        req = urllib.request.Request(s["upload_url"], data=b"", method="POST",
                                     headers={"Authorization": "OAuth " + tok, "file_url": video_url})
        urllib.request.urlopen(req, timeout=120).read()
        fin = {"upload_phase": "finish", "video_id": s["video_id"], "video_state": "PUBLISHED", "description": caption, "access_token": tok}
        if _lp("place"):
            try:
                _graph("POST", f"/{page}/video_reels", dict(fin, **_lp("place")))
                _loc_note()
            except RuntimeError as e:
                if not any(x in str(e).lower() for x in ("location", "place", "invalid parameter")):
                    raise
                _graph("POST", f"/{page}/video_reels", fin)
                _loc_note("Not tagged: " + str(e))
        else:
            _graph("POST", f"/{page}/video_reels", fin)
        if cover_bytes:
            _fb_set_cover(s["video_id"], tok, cover_bytes)
        add_story("fb", video_url, video=True)
        return s["video_id"]
    except Exception:
        # Fall back to an ordinary Facebook video if the Reel route is refused (Facebook then fetches the file later).
        if info is not None:
            info["late_fetch"] = True
        return _graph("POST", f"/{page}/videos", {"file_url": video_url, "description": caption, "access_token": tok}).get("id", "")


def _reel_cover(pid):
    """(public cover URL for Instagram, cover picture bytes for Facebook) from the product's first in-stock photo."""
    try:
        items = reel_items(pid)
        if not items:
            return None, None
        fid = items[0]["file_id"]
        with _share_tmp():
            path = fetch_file(fid)
        if not path:
            return None, None
        from PIL import Image
        buf = io.BytesIO()
        reel_cover_image(Image.open(path)).save(buf, "JPEG", quality=88)
        return pub_img_url(fid, cover=True), buf.getvalue()
    except Exception:
        return None, None


def do_reel(p, path, want, caps=None, auto=0):
    rdy, caps, out, pid, info = social_ready(), caps or {}, [], p["id"], {}
    url = pub_vid_url(path)
    info["cover_url"], info["cover_bytes"] = _reel_cover(pid)
    try:
        return _do_reel(p, url, want, rdy, caps, out, pid, info, auto)
    finally:                                      # the video is not kept on the server once it has been sent
        _discard_video(path, delay=900 if info.get("late_fetch") else 0)


def _do_reel(p, url, want, rdy, caps, out, pid, info, auto=0):
    for plat, fn in (("fb", post_facebook_reel), ("ig", post_instagram_reel)):
        if plat not in want or not rdy[plat]:
            continue
        label = "Facebook" if plat == "fb" else "Instagram"
        caption = (caps.get(plat) or "").strip()
        if not caption or _norm(caption) in used_captions(pid, label):
            caption = fresh_reel_caption(p, plat)
        try:
            if plat == "fb":
                rid = fn(url, caption[:2100], info, info.get("cover_bytes"))
            else:
                rid = fn(url, caption[:2100], info.get("cover_url"))
            db().execute("INSERT INTO social_posts(product_id,platform,status,remote_id,caption,auto,kind) VALUES(?,?,?,?,?,?,?)",
                         (pid, label, "ok", str(rid), caption[:2100], auto, "reel"))
            out.append(f"✅ Posted Reel to {label}")
        except Exception as e:
            db().execute("INSERT INTO social_posts(product_id,platform,status,error,auto) VALUES(?,?,?,?,?)",
                         (pid, label, "failed", ("Reel: " + str(e))[:300], auto))
            out.append(f"❌ {label} Reel failed: {e}")
        db().commit()
    return out


@bp.route("/admin/share/reel/<pid>", methods=["GET", "POST"])
@admin_required
def admin_share_reel(pid):
    p = db().execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
    if not p:
        abort(404)
    take = to_int(request.values.get("n"), 0) or 0
    try:
        path = make_reel(p, take)
    except ReelError as e:
        flash(f"Could not make the video: {e}")
        return redirect(url_for("web.admin_share"))
    if request.method == "POST":
        rdy = social_ready()
        want = [pl for pl in ("fb", "ig") if setting("auto_" + pl, "1") == "1" and rdy[pl]]
        if not want:
            flash("Connect Facebook or Instagram first.")
        elif queue_job("reel", pid, want, take=take) is None:
            flash("This Reel is already being sent. Please wait a moment.")
        else:
            flash("📤 Sending the Reel in the background. You can leave the app. We will notify you when it is done.")
        return redirect(url_for("web.admin_share"))
    name = os.path.basename(path)
    return admin_page("Reel preview", """<p><a href="{{ url_for('web.admin_share') }}">‹ Share</a></p>
<h2>🎬 Reel: {{ p['name'] }}</h2>
<video src="{{ url_for('web.admin_reelfile', name=name) }}" controls playsinline preload="metadata" style="width:100%;max-width:340px;border-radius:14px;background:#000"></video>
<p class="mut small">This is exactly what will be posted: photos, text and the music ({{ style }} style).</p>
<form method="post" class="row" style="margin-top:10px"><input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="n" value="{{ take }}">
<button class="btn gold">📣 Post this Reel now</button>
<a class="btn alt" href="{{ url_for('web.admin_share_reel', pid=p['id'], n=take+1) }}">🔄 Another take (new music)</a></form>""",
                      p=p, name=name, take=take, style=_music_style(tone_of(p)))


# ================================================================== the general SHOP Reel (many products, one video)
GEN_INTRO_S, GEN_OUTRO_S, GEN_PER_PRODUCT_S = 2.2, 3.0, 3.0


def gen_per_part():
    return max(4, min(9, to_int(setting("gen_per_part", "8"), 8) or 8))


def auto_gen_on():
    return setting("auto_gen_on", "0") == "1"


def _hhmm(v, default):
    m = re.fullmatch(r"\s*([01]?\d|2[0-3]):([0-5]\d)\s*", v or "")
    return f"{int(m.group(1)):02d}:{m.group(2)}" if m else default


def gen_times():
    """The times (Nigeria) the general Reel goes out by itself. A time left empty is simply not used."""
    out = {}
    for n, d in ((1, "10:00"), (2, "18:00")):
        raw = setting(f"auto_gen{n}_time", d)
        if raw == "off":
            continue
        out[n] = _hhmm(raw, d)
    return out


def pick_general(n, avoid=()):
    """n different products from a shuffled deck over the whole catalogue: nothing comes back until every product was shown."""
    import random
    elig = {r["id"]: r for r in _eligible()}
    if not elig:
        return []
    try:
        deck = [x for x in json.loads(setting("auto_deck_general", "[]")) if x in elig]
    except ValueError:
        deck = []
    out = []
    for _ in range(min(n, len(elig))):
        if not deck or all(x in out for x in deck):
            deck = [x for x in elig if x not in out]
            random.shuffle(deck)
        pool = [x for x in deck if x not in out and x not in avoid] or [x for x in deck if x not in out]
        pid = pool[0]
        deck.remove(pid)
        out.append(pid)
    set_setting("auto_deck_general", json.dumps(deck))
    return out


def _pending():
    try:
        d = json.loads(setting("gen_pending", "{}") or "{}")
    except ValueError:
        d = {}
    return d if isinstance(d, dict) else {}


def general_set(fresh=False):
    """The set of products for the NEXT general Reel: (products, token). It stays the same until it has been posted,
    so the preview and the post always match. A posted set is never offered again."""
    elig = {r["id"]: r for r in _eligible()}
    cur = _pending()
    ids = [i for i in cur.get("ids", []) if i in elig]
    if fresh and ids:                                       # "choose other products": the old ones go to the back of the deck
        try:
            deck = json.loads(setting("auto_deck_general", "[]"))
        except ValueError:
            deck = []
        set_setting("auto_deck_general", json.dumps([x for x in deck if x not in ids] + ids))
        ids = []
    if len(ids) < min(3, len(elig)):
        ids = pick_general(gen_per_part(), avoid=cur.get("ids", []) if fresh else ())
        cur = {"ids": ids, "token": secrets.token_hex(4), "done": []}
        set_setting("gen_pending", json.dumps(cur))
    elig = {r["id"]: r for r in _eligible()}
    return [elig[i] for i in ids if i in elig], cur.get("token", "")


def general_finish(token):
    """The set was posted everywhere it should go: the next preview shows new products."""
    cur = _pending()
    if cur.get("token") == token:
        set_setting("auto_last_general", json.dumps(cur.get("ids", [])))
        set_setting("gen_pending", "{}")


def _scene_intro_general():
    from PIL import ImageDraw
    bg = _scene_intro()
    d = ImageDraw.Draw(bg)
    _pill(d, "THE COLLECTION", _font(56), REEL_W / 2, 300)
    _centered(d, "Hijabs  •  Jilbabs  •  Textiles & more", _font(38, bold=False), 1440, (180, 180, 180))
    return bg


def _scene_outro_general(site_txt, wa):
    from PIL import ImageDraw
    bg = _gradient()
    d = ImageDraw.Draw(bg)
    lg = _reel_logo(380)
    if lg:
        d.ellipse((REEL_W / 2 - 212, 300, REEL_W / 2 + 212, 724), outline=REEL_GOLD, width=6)
        bg.paste(lg, ((REEL_W - 380) // 2, 322), lg)
    _centered(d, "ORDER NOW", _font(120), 820, REEL_GOLD)
    f2 = _font(46, bold=False)
    _centered(d, "Tap the link in our bio", f2, 990, (235, 235, 235))
    if wa:
        _centered(d, f"WhatsApp {wa}", f2, 1056, (235, 235, 235))
    _pill(d, "Order yours today", _font(48), REEL_W / 2, 1220)
    _centered(d, REEL_CLOSING, _font(40), 1700, REEL_GOLD)
    _centered(d, REEL_PLACE, _font(32, bold=False), 1790, (170, 170, 170))
    return bg


def make_general_reel(token=None):
    """Build the general Reel for the next set of products: shop intro, a few seconds per product, order screen."""
    ff = _ffmpeg()
    if not ff:
        raise ReelError("The video tool (FFmpeg) is not installed on the server.")
    prods, cur_token = general_set()
    if not prods:
        raise ReelError("There are no products in stock with a picture yet.")
    wa = CFG.get("WHATSAPP", "")
    items = []
    with _share_tmp():
        for p in prods:
            ph = reel_items(p["id"])
            pth = fetch_file(ph[0]["file_id"]) if ph else None
            if pth:
                items.append({"p": p, "path": pth, "fid": ph[0]["file_id"]})
    if not items:
        raise ReelError("None of the chosen products has a picture to show.")
    sig = [(i["p"]["id"], _reel_text(i["p"]["name"]), repr(reel_prices(i["p"])), i["fid"]) for i in items]
    key = hashlib.sha256("|".join([REEL_DESIGN, "general", cur_token, repr(sig), setting("web_logo"), wa]).encode()).hexdigest()[:12]
    out = os.path.join(_reel_dir(), f"general_{key}.mp4")
    if os.path.exists(out) and os.path.getsize(out) > 10000:
        return out
    each = min(GEN_PER_PRODUCT_S, (REEL_MAX_SECONDS - GEN_INTRO_S - GEN_OUTRO_S) / len(items))
    work = os.path.join(_reel_dir(), f"tmp_{key}_{secrets.token_hex(3)}")
    os.makedirs(work, exist_ok=True)
    tmp_out = os.path.join(work, "out.mp4")
    try:
        import gc
        files, durs, fades = [], [], []
        site = site_base()

        def add(im, d, fade):
            f = os.path.join(work, f"s{len(files)}.png")
            im.save(f)
            im.close()
            files.append(f)
            durs.append(d)
            fades.append(fade)
        add(_scene_intro_general(), GEN_INTRO_S, "black")
        for n, it in enumerate(items):
            p = it["p"]
            src = _load(it["path"])
            rows = reel_prices(p)
            nums = list(fabric_prices(p["id"]).values()) or ([p["price"]] if p["price"] else [])
            nm = _reel_text(p["name"]) or "New arrival"
            im = _scene_hero(src, nm, rows, nums, "", True) if src.width / src.height < 0.72 else _scene_frame(src, nm, rows, nums, "", True)
            src.close()
            add(im, each, "0xD4A94A" if n % 2 == 1 else "black")
            gc.collect()
        add(_scene_outro_general(site, wa), GEN_OUTRO_S, "black")
        total = sum(durs)
        seed = int(hashlib.sha256(f"general-{cur_token}".encode()).hexdigest()[:8], 16)
        wav = os.path.join(work, "music.wav")
        make_music("intense", total, seed, wav)
        _encode_video(ff, work, files, durs, fades, wav, total, tmp_out)
        if not os.path.exists(tmp_out) or os.path.getsize(tmp_out) < 10000:
            raise ReelError("Video maker error: the video file was not created.")
        os.replace(tmp_out, out)
    finally:
        import shutil
        shutil.rmtree(work, ignore_errors=True)
    purge_reels(keep=out)
    return out


# ---- the caption: a hook, what is inside, a clear next step, keywords and a mix of big + local + shopping hashtags
_GEN_HOOK = ["🔥 STOP SCROLLING! New styles just landed at AD FASHION SHOP", "😍 You will want every single one of these. AD FASHION SHOP",
             "👑 Queens, your next outfit is in this video", "✨ Elegance you can wear every day. Watch till the end",
             "💛 These are going FAST. See what is new at AD FASHION SHOP", "🌸 Which one is YOUR favourite? Tell us in the comments",
             "🧕🏽 Modest. Stylish. Affordable. This is AD FASHION SHOP", "🚨 Fresh drop! Save this video before it sells out"]
_GEN_CTA = ["📲 Tap the link in our bio to order now", "💬 Send us a message on WhatsApp to order today",
            "🛍️ Order from the link in our bio. We deliver anywhere in Nigeria 🚚", "❤️ Save this and share with someone who loves good style",
            "👇 Comment your favourite and we will reply with the price and how to order", "🏃🏽‍♀️ Limited stock. Order yours before it is gone"]
_GEN_KEYWORDS = ["Hijabs, jilbabs, abayas, fabrics and more. Quality you can trust, delivered across Nigeria. 🇳🇬",
                 "Premium hijabs, jilbabs and textiles in Bauchi, with fast delivery nationwide. 🇳🇬",
                 "Modest fashion for women who love elegance: hijabs, jilbabs, abayas and fabrics. 🇳🇬"]
_TAGS_BIG = ["#hijab", "#hijabstyle", "#modestfashion", "#muslimfashion", "#hijabfashion", "#modestwear", "#abaya", "#jilbab", "#fashionreels"]
_TAGS_LOCAL = ["#nigeriafashion", "#fashionnigeria", "#arewafashion", "#northernnigeria", "#bauchi", "#hausafashion", "#naijafashion", "#nigerianstyle"]
_TAGS_SHOP = ["#onlineshopnigeria", "#shoponline", "#fashionstore", "#hijabstore", "#ladiesfashion", "#fabricsnigeria"]
_TAGS_REACH = ["#reels", "#explorepage", "#viral", "#trending"]


def general_caption(names, n=0):
    import random
    rnd = random.Random(f"gen-{n}-{time.strftime('%Y%m%d%H')}")
    shown = [x for x in names if x][:4]
    mid = ("Inside: " + ", ".join(shown) + (" and more!" if len(names) > len(shown) else "")) if shown else ""
    tags = ["#ADFashion", "#ADFashionShop"] + rnd.sample(_TAGS_BIG, 3) + rnd.sample(_TAGS_LOCAL, 3) + rnd.sample(_TAGS_SHOP, 2) + rnd.sample(_TAGS_REACH, 2)
    return "\n\n".join(x for x in (rnd.choice(_GEN_HOOK), mid, rnd.choice(_GEN_CTA), rnd.choice(_GEN_KEYWORDS), " ".join(tags)) if x)


def fresh_general_caption(names, plat):
    label = "Facebook" if plat == "fb" else "Instagram"
    used = used_captions("general", label)
    cap = ""
    for n in range(400):
        cap = general_caption(names, n)
        if _norm(cap) not in used:
            return cap
    return cap + " " + time.strftime("%d%b%H%M")


def do_general_reel(want, caps=None, auto=0):
    """Make the general Reel for the next set and send it. Nothing is kept: the video is removed as soon as it has been sent.
    A platform that already has this set is skipped, so nothing is posted twice."""
    rdy, caps, out, info = social_ready(), caps or {}, [], {}
    prods, token = general_set()
    path = make_general_reel()
    names = [p["name"] for p in prods]
    cover_url, cover_bytes = _reel_cover(prods[0]["id"]) if prods else (None, None)
    url = pub_vid_url(path)
    cur = _pending()
    done = list(cur.get("done", [])) if cur.get("token") == token else []
    ok_all = True
    try:
        for plat in ("fb", "ig"):
            if plat not in want or not rdy[plat]:
                continue
            label = "Facebook" if plat == "fb" else "Instagram"
            if plat in done:
                out.append(f"ℹ️ {label} already has this Reel")
                continue
            caption = (caps.get(plat) or "").strip()
            if not caption or _norm(caption) in used_captions("general", label):
                caption = fresh_general_caption(names, plat)
            try:
                if plat == "fb":
                    rid = post_facebook_reel(url, caption[:2100], info, cover_bytes)
                else:
                    rid = post_instagram_reel(url, caption[:2100], cover_url)
                db().execute("INSERT INTO social_posts(product_id,platform,status,remote_id,caption,auto,kind) VALUES(?,?,?,?,?,?,?)",
                             ("general", label, "ok", str(rid), caption[:2100], auto, "shopreel"))
                out.append(f"✅ Posted the Shop Reel to {label}")
                done.append(plat)
                cur2 = _pending()
                if cur2.get("token") == token:                   # remember who already has it, so a retry never posts twice
                    cur2["done"] = done
                    set_setting("gen_pending", json.dumps(cur2))
            except Exception as e:
                ok_all = False
                db().execute("INSERT INTO social_posts(product_id,platform,status,error,auto) VALUES(?,?,?,?,?)",
                             ("general", label, "failed", ("Reel: " + str(e))[:300], auto))
                out.append(f"❌ {label} Shop Reel failed: {e}")
            db().commit()
        if ok_all and done:
            general_finish(token)                               # the next general Reel gets new products
    finally:
        _discard_video(path, delay=900 if info.get("late_fetch") else 0)
    return out


def run_general_auto(only=None):
    """Automatic post of the general Reel. Returns (a small product-like dict, messages)."""
    rdy = social_ready()
    want = [pl for pl in ("fb", "ig") if setting("auto_" + pl, "1") == "1" and rdy[pl] and (only is None or pl in only)]
    me = {"id": "general", "name": "Shop Reel"}
    if not want:
        return me, ["❌ Auto-post: connect Facebook or Instagram first."]
    if not site_base():
        return me, ["❌ Auto-post: the app address is unknown. Set SITE_URL in Railway or open the Share page once."]
    try:
        msgs = do_general_reel(want, auto=1)
    except Exception as e:
        msgs = [f"❌ {me['name']}: {e}"]
    try:
        push_admins(("🤖 Auto-posted: " if any(m.startswith("✅") for m in msgs) else "⚠️ Auto-post failed: ") + me["name"],
                    " · ".join(m for m in msgs if not m.startswith("ℹ️"))[:180], url="/admin/share", tag="autopost")
    except Exception:
        pass
    return me, msgs


@bp.route("/admin/share/general", methods=["GET", "POST"])
@admin_required
def admin_share_general():
    if request.method == "POST":
        _, token = general_set()
        if request.form.get("set") != token:                      # an old page: that set was already posted or replaced
            flash("That set was already posted or changed. Here is the next one.")
            return redirect(url_for("web.admin_share_general"))
        rdy = social_ready()
        want = [pl for pl in ("fb", "ig") if setting("auto_" + pl, "1") == "1" and rdy[pl]]
        if not want:
            flash("Connect Facebook or Instagram first.")
        elif queue_job("general", "general", want) is None:
            flash("This Reel is already being sent. Please wait a moment.")
        else:
            flash("📤 Sending the Shop Reel in the background. You can leave the app. We will notify you when it is done.")
        return redirect(url_for("web.admin_share"))
    try:
        path = make_general_reel()
    except ReelError as e:
        flash(f"Could not make the video: {e}")
        return redirect(url_for("web.admin_share"))
    prods, token = general_set()
    return admin_page("Shop Reel preview", """<p><a href="{{ url_for('web.admin_share') }}">‹ Share</a></p>
<h2>🎬 Shop Reel</h2>
<video src="{{ url_for('web.admin_reelfile', name=name) }}" controls playsinline preload="metadata" style="width:100%;max-width:340px;border-radius:14px;background:#000"></video>
<p class="mut small">{{ names|length }} products: {{ names|join(', ') }}. These are products that were not in the last Shop Reel. This is exactly what will be posted, with the intense music.</p>
<div class="row" style="margin-top:10px"><form method="post"><input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="set" value="{{ token }}"><button class="btn gold">📣 Post it now</button></form>
<form method="post" action="{{ url_for('web.admin_share_general_other') }}"><input type="hidden" name="csrf" value="{{ csrf }}"><button class="btn alt">🔄 Choose other products</button></form></div>""",
                      name=os.path.basename(path), names=[p["name"] for p in prods], token=token)


@bp.post("/admin/share/general/other")
@admin_required
def admin_share_general_other():
    general_set(fresh=True)
    return redirect(url_for("web.admin_share_general"))


@bp.post("/admin/share/general/auto")
@admin_required
def admin_share_general_auto():
    was_on = auto_gen_on()
    set_setting("auto_gen_on", "1" if request.form.get("gen_on") else "0")
    for n in (1, 2):
        raw = (request.form.get(f"t{n}") or "").strip()
        set_setting(f"auto_gen{n}_time", _hhmm(raw, "off") if raw else "off")
    set_setting("gen_per_part", str(max(4, min(9, to_int(request.form.get("per"), 8) or 8))))
    if not was_on and auto_gen_on():                         # switching on: do not fire a slot that has just passed
        for kind, s in _due_slots(datetime.now(LAGOS)):
            set_setting("auto_done_" + _slot_key(kind, s), "1")
    t = gen_times()
    flash("Saved. Shop Reel: " + (("on, at " + " and ".join(t.values()) + " (Nigeria time)") if auto_gen_on() and t else "off. Post it by hand whenever you like."))
    return redirect(url_for("web.admin_share"))


# ================================================================== PACKAGES (a ready-made set of products sold as one)
# He builds a package from products of any category (Marriage package, Umrah Silver, Umrah Premium ...). The price is the
# sum of the products' own current prices. The customer picks colour and fabric for every product inside it. A sold-out
# product can be replaced by another product of the same category. A package becomes ONE line in the cart and in the
# order text; the order items are stored product by product, so everything else in the app keeps working.
def _pkg_init():
    c = sqlite3.connect(CFG["DB"])
    c.executescript("""
        CREATE TABLE IF NOT EXISTS packages(
            id TEXT PRIMARY KEY, name TEXT NOT NULL, grp TEXT DEFAULT '', description TEXT DEFAULT '',
            active INTEGER DEFAULT 1, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS package_items(
            id INTEGER PRIMARY KEY AUTOINCREMENT, package_id TEXT NOT NULL, product_id TEXT NOT NULL,
            qty REAL DEFAULT 1, category TEXT DEFAULT '', position INTEGER DEFAULT 0);
        CREATE INDEX IF NOT EXISTS idx_pkgitems ON package_items(package_id);""")
    if "extra" not in {r[1] for r in c.execute("PRAGMA table_info(packages)")}:
        c.execute("ALTER TABLE packages ADD COLUMN extra INTEGER DEFAULT 0")
    c.commit()
    c.close()


def pkg_get(pid, active_only=True):
    r = db().execute("SELECT * FROM packages WHERE id=?", (pid,)).fetchone()
    return r if r and (r["active"] or not active_only) else None


def pkg_slots(pid):
    return db().execute("SELECT * FROM package_items WHERE package_id=? ORDER BY position,id", (pid,)).fetchall()


def pkg_options(p):
    """What the customer can choose for a product inside a package: (fabric prices, colours). Same rules as the product page."""
    is_color = (p["category"] or "").lower() in color_categories()
    allfp = fabric_prices(p["id"])
    fp = allfp if is_color else {k: v for k, v in allfp.items() if is_unit_key(k)}
    colors = db().execute("SELECT * FROM color_options WHERE active=1 ORDER BY id").fetchall() if is_color else []
    return fp, colors


def pkg_unavailable(p):
    return (not p) or (not p["active"]) or bool(p["sold_out"])


def pkg_replacements(slot, exclude=()):
    cat = slot["category"]
    if not cat:
        r = db().execute("SELECT category FROM products WHERE id=?", (slot["product_id"],)).fetchone()
        cat = r["category"] if r else ""
    if not cat:
        return []
    return [r for r in db().execute("SELECT * FROM products WHERE category=? AND active=1 AND COALESCE(sold_out,0)=0 ORDER BY name", (cat,)).fetchall()
            if r["id"] not in exclude]


def pkg_range(pid):
    """(lowest, highest) price of the whole package over all fabric choices."""
    ex = db().execute("SELECT COALESCE(extra,0) FROM packages WHERE id=?", (pid,)).fetchone()
    lo = hi = (ex[0] if ex else 0) or 0                      # the extra amount he adds on top of the products
    for s in pkg_slots(pid):
        p = db().execute("SELECT * FROM products WHERE id=?", (s["product_id"],)).fetchone()
        if not p:
            continue
        fp, _c = pkg_options(p)
        vals = list(fp.values()) or [p["price"] or 0]
        lo += line_total(min(vals), s["qty"])
        hi += line_total(max(vals), s["qty"])
    return lo, hi


def pkg_price_text(pid):
    lo, hi = pkg_range(pid)
    return money(lo) if lo == hi else "from " + money(lo)


def pkg_cover_ids(pid, n=4):
    out = []
    for s in pkg_slots(pid):
        p = db().execute("SELECT * FROM products WHERE id=?", (s["product_id"],)).fetchone()
        if not p:
            continue
        ph = [x for x in product_photos(p["id"]) if not x["sold_out"]] or product_photos(p["id"])
        if ph:
            out.append(ph[0]["file_id"])
        if len(out) >= n:
            break
    return out


def pkg_photo_fids(pid, n=9):
    """One picture of EVERY product in the package (its first in-stock photo), up to n."""
    out = []
    for s in pkg_slots(pid):
        ph = product_photos(s["product_id"])
        ph = [x for x in ph if not x["sold_out"]] or ph
        if ph:
            out.append(ph[0]["file_id"])
        if len(out) >= n:
            break
    return out


def pkg_more(pid):
    """Links to the product pictures that travel with the WhatsApp card (made on the spot, nothing stored)."""
    return ",".join(url_for("web.package_share_photo", pid=pid, i=i) for i in range(len(pkg_photo_fids(pid))))


@bp.get("/package/<pid>/share/<int:i>.jpg")
def package_share_photo(pid, i):
    if not pkg_get(pid):
        abort(404)
    fids = pkg_photo_fids(pid)
    if i < 0 or i >= len(fids):
        abort(404)

    def build():
        path = fetch_file(fids[i])
        if not path:
            return None
        from PIL import Image
        return _jpeg_bytes(brand_frame(Image.open(path).convert("RGB"), _brand_logo_small()), 88)
    key = ("pkgsp", pid, fids[i], setting("web_logo"))
    data = _gen_cached(key, build)
    if not data:
        _GEN_CACHE.pop(key, None)
        abort(404)
    return Response(data, mimetype="image/jpeg", headers={"Cache-Control": "no-cache"})


def pkg_collage(fids, size=1080):
    """A square picture made of the package's product photos (1 to 4). Made on the spot, never stored."""
    from PIL import Image, ImageOps
    n = max(1, len(fids))
    cells = {1: [(0, 0, 1, 1)], 2: [(0, 0, .5, 1), (.5, 0, 1, 1)], 3: [(0, 0, .5, 1), (.5, 0, 1, .5), (.5, .5, 1, 1)],
             4: [(0, 0, .5, .5), (.5, 0, 1, .5), (0, .5, .5, 1), (.5, .5, 1, 1)]}[min(4, n)]
    im = Image.new("RGB", (size, size), (240, 236, 228))
    gap = 6 if n > 1 else 0
    for fid, (x0, y0, x1, y1) in zip(fids, cells):
        path = fetch_file(fid)
        if not path:
            continue
        try:
            ph = Image.open(path).convert("RGB")
            box = (int(x0 * size) + (gap if x0 else 0), int(y0 * size) + (gap if y0 else 0), int(x1 * size), int(y1 * size))
            tile = ImageOps.fit(ph, (box[2] - box[0] - (gap if x1 < 1 else 0), box[3] - box[1] - (gap if y1 < 1 else 0)), method=Image.LANCZOS, centering=(.5, .4))
            ph.close()
            im.paste(tile, (box[0], box[1]))
        except Exception:
            continue
    return im


@bp.get("/package/<pid>/cover.jpg")
def package_cover(pid):
    if not pkg_get(pid):
        abort(404)
    fids = pkg_cover_ids(pid)
    data = _gen_cached(("pkgcover", pid, tuple(fids)), lambda: _jpeg_bytes(pkg_collage(fids, 720), 84))
    return Response(data, mimetype="image/jpeg", headers={"Cache-Control": "public, max-age=300"})


def _jpeg_bytes(im, q=88):
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=q)
    return buf.getvalue()


def pkg_post_image(pid):
    """The picture that goes to Facebook and Instagram: the collage inside the usual 4:5 frame with the logo strip."""
    p = db().execute("SELECT * FROM packages WHERE id=?", (pid,)).fetchone()
    fids = pkg_cover_ids(pid)
    return _jpeg_bytes(brand_frame(pkg_collage(fids, 1080), _brand_logo_small()), 90), p


@bp.get("/package/<pid>/card.jpg")
def package_card(pid):
    """Ready-to-share picture for WhatsApp: collage, package name, the price and the logo strip."""
    pkg = pkg_get(pid)
    if not pkg:
        abort(404)
    from PIL import Image, ImageDraw
    fids = pkg_cover_ids(pid)
    names = [db().execute("SELECT name FROM products WHERE id=?", (s["product_id"],)).fetchone() for s in pkg_slots(pid)]
    names = [n["name"] for n in names if n]
    ckey = ("pkgcard", pid, pkg["name"], tuple(fids), pkg_price_text(pid), tuple(names), setting("web_logo"))

    def build():
        W = 1080
        pic = pkg_collage(fids, W)
        fn, fl, fa = _font(54), _font(34, bold=False), _font(56)
        shown = names[:6]
        foot = 40 + 80 + len(shown) * 46 + (46 if len(names) > 6 else 0) + 90 + 150
        im = Image.new("RGB", (W, W + foot), (17, 17, 17))
        im.paste(pic, (0, 0))
        d = ImageDraw.Draw(im)
        d.rectangle((0, W, W, W + 8), fill=(201, 162, 75))
        y = W + 34
        nm = pkg["name"]
        while d.textlength(nm, font=fn) > W - 80 and len(nm) > 6:
            nm = nm[:-2]
        d.text((40, y), nm + ("…" if nm != pkg["name"] else ""), font=fn, fill=(255, 255, 255))
        y += 84
        for n in shown:
            t = n
            while d.textlength("•  " + t, font=fl) > W - 80 and len(t) > 6:
                t = t[:-2]
            d.text((40, y), "•  " + t + ("…" if t != n else ""), font=fl, fill=(225, 225, 225))
            y += 46
        if len(names) > 6:
            d.text((40, y), f"+ {len(names) - 6} more", font=fl, fill=(190, 190, 190))
            y += 46
        d.text((40, y + 14), pkg_price_text(pid), font=fa, fill=(230, 195, 107))
        y += 100
        d.line([(40, y), (W - 40, y)], fill=(201, 162, 75), width=2)
        em, bx = _brand_logo_small(), 40
        if em is not None:
            im.paste(em.convert("RGB"), (bx, y + 22), em.split()[-1])
            bx += 104 + 24
        d.text((bx, y + 28), "AD FASHION SHOP", font=_font(44), fill=(214, 168, 64))
        d.text((bx, y + 84), "Modesty  •  Elegance  •  Quality", font=_font(26, bold=False), fill=(205, 205, 205))
        return _jpeg_bytes(im.crop((0, 0, W, y + 150)), 88)
    data = _gen_cached(ckey, build) if fids else build()
    return Response(data, mimetype="image/jpeg", headers={"Cache-Control": "no-cache"})


@bp.get("/pubpkg/<sig>/<pid>.jpg")
def pubpkg(sig, pid):
    """Public (signed) link to the package picture. Facebook and Instagram download it from here when you post."""
    import hmac
    if not hmac.compare_digest(sig, _pub_sig("pkg/" + pid)) or not pkg_get(pid, active_only=False):
        abort(404)
    data, _p = pkg_post_image(pid)
    return Response(data, mimetype="image/jpeg", headers={"Cache-Control": "no-store"})


def pkg_share_text(pkg):
    lines = [f"*{pkg['name']}*", "📦 What is inside:"]
    for s in pkg_slots(pkg["id"]):
        p = db().execute("SELECT name FROM products WHERE id=?", (s["product_id"],)).fetchone()
        if p:
            lines.append(f"• {p['name']}" + (f" x{fmt_qty(s['qty'])}" if s["qty"] != 1 else ""))
    lines.append(f"💰 {pkg_price_text(pkg['id'])}")
    if pkg["description"]:
        lines.append(pkg["description"].strip()[:160])
    lines.append(f"🛍️ Order here: {url_for('web.package_view', pid=pkg['id'], _external=True)}")
    lines.append(f"— {APP_NAME}")
    return "\n".join(lines)


# ---------------------------------------------------------------- customer pages
def pkg_cards():
    out = []
    for r in db().execute("SELECT * FROM packages WHERE active=1 ORDER BY grp, name").fetchall():
        if pkg_slots(r["id"]):
            out.append({"id": r["id"], "name": r["name"], "grp": r["grp"] or "", "price": pkg_price_text(r["id"]),
                        "n": len(pkg_slots(r["id"]))})
    return out


PKG_CARD = """{% macro kcard(k) %}<a class="card pc" href="{{ url_for('web.package_view', pid=k.id) }}">
<img loading="lazy" src="{{ url_for('web.package_cover', pid=k.id) }}" alt="{{ k.name }}"><div class="b"><div class="t">{{ k.name }}</div>
<div class="price">{{ k.price }}</div><div class="small mut">{{ k.n }} item{{ '' if k.n==1 else 's' }}</div></div></a>{% endmacro %}"""


@bp.get("/packages")
def packages_page():
    cards = pkg_cards()
    groups = {}
    for k in cards:
        groups.setdefault(k["grp"] or "Packages", []).append(k)
    return page("Packages", PKG_CARD + """
<h2>📦 Packages</h2><p class="mut" style="margin-top:0">Ready-made sets. Choose a package, pick your colours, and order it in one go.</p>
{% if not groups %}<p class="mut">No packages yet. Please check back soon.</p>{% endif %}
{% for g, ks in groups.items() %}<div class="sec"><h3>{{ g }}</h3></div><div class="grid">{% for k in ks %}{{ kcard(k) }}{% endfor %}</div>{% endfor %}""",
                tab="shop", groups=groups)


def _pkg_view_items(pkg, swaps):
    items = []
    for s in pkg_slots(pkg["id"]):
        orig = db().execute("SELECT * FROM products WHERE id=?", (s["product_id"],)).fetchone()
        gone = pkg_unavailable(orig)
        p, repl = orig, []
        if gone:
            repl = pkg_replacements(s, exclude=(s["product_id"],))
            ch = swaps.get(str(s["id"]))
            sub = next((r for r in repl if r["id"] == ch), None)
            p = sub                                   # None until the customer has chosen a replacement
        fp, colors = pkg_options(p) if p else ({}, [])
        items.append({"slot": s["id"], "qty": s["qty"], "orig": orig, "p": p, "gone": gone, "repl": repl, "fp": fp, "colors": colors,
                      "unit": (UNIT_WORD.get(next(iter(fp), None), "") if fp and not (p["category"] or "").lower() in color_categories() else "") if p else "",
                      "photo": (product_photos(p["id"])[0]["file_id"] if p and product_photos(p["id"]) else "")})
    return items


@bp.get("/package/<pid>")
def package_view(pid):
    pkg = pkg_get(pid)
    if not pkg:
        abort(404)
    swaps = {}
    for x in request.args.getlist("sw"):
        a, _, b = x.partition("~")
        swaps[a] = b
    items = _pkg_view_items(pkg, swaps)
    need = [i for i in items if i["gone"] and not i["p"]]
    js_items = [{"slot": i["slot"], "q": i["qty"], "base": (i["p"]["price"] if i["p"] else 0), "fp": i["fp"]} for i in items]
    return page(pkg["name"], """
<div class="two"><div><img src="{{ url_for('web.package_cover', pid=pkg['id']) }}" alt="" style="width:100%;border-radius:16px"></div><div>
<span class="tag g">📦 Package</span><h1 style="margin:.2em 0">{{ pkg['name'] }}</h1>
<div class="price" style="font-size:24px" id="ptotal">{{ ptext }}</div>
{% if pkg['description'] %}<p>{{ pkg['description'] }}</p>{% endif %}
<p class="mut small" style="margin:.2em 0 12px">The price is the total of the products inside. Choose your colour and fabric for each one.</p></div></div>
<form method="post" action="{{ url_for('web.package_add', pid=pkg['id']) }}" id="pf"><input type="hidden" name="csrf" value="{{ csrf }}">
{% for i in items %}<div class="card" style="padding:12px;margin-bottom:10px">
<div class="row" style="flex-wrap:nowrap;gap:10px">{% if i.photo %}<img class="th" src="{{ url_for('web.img', fid=i.photo) }}" alt="" style="width:64px;height:64px;object-fit:cover;border-radius:10px">{% endif %}
<div class="grow"><b>{{ i.p['name'] if i.p else i.orig['name'] if i.orig else 'Product' }}</b>{% if i.qty != 1 %} <span class="tag">× {{ fq(i.qty) }}{{ ' ' ~ i.unit ~ 's' if i.unit }}</span>{% endif %}
{% if i.p %}<div class="small mut">{{ display_price(i.p) }}</div>{% endif %}</div></div>
{% if i.gone %}<div style="margin-top:8px;padding:8px;border-radius:10px;background:#fdecea"><div class="small" style="color:#b3261e"><b>{{ i.orig['name'] if i.orig else 'This product' }} is sold out.</b> Please choose another one from the same category:</div>
{% if i.repl %}<select class="swap" data-slot="{{ i.slot }}" style="margin-top:6px;width:100%"><option value="">Choose a replacement…</option>
{% for r in i.repl %}<option value="{{ r['id'] }}" {{ 'selected' if i.p and i.p['id']==r['id'] }}>{{ r['name'] }} · {{ display_price(r) }}</option>{% endfor %}</select>
{% else %}<div class="small mut">No replacement is available right now.</div>{% endif %}</div>{% endif %}
{% if i.p %}<input type="hidden" name="pid_{{ i.slot }}" value="{{ i.p['id'] }}">
{% if i.fp %}<label class="l">{{ 'How do you want to buy?' if i.unit else 'Choose fabric' }}</label>
{% for k,v in i.fp.items() %}<label class="opt"><input type="radio" name="fab_{{ i.slot }}" value="{{ k }}" required {{ 'checked' if loop.first }}><span class="grow"><b>{{ fabric_name[k] }}</b></span><span class="price">{{ money(v) }}</span></label>{% endfor %}{% endif %}
{% if i.colors %}<label class="l">Choose colour</label><div class="swatches">{% for co in i.colors %}<label class="sw"><input type="radio" name="col_{{ i.slot }}" value="{{ co['id'] }}" {{ 'checked' if loop.first }}><img src="{{ url_for('web.img', fid=co['photo_file_id']) }}" alt="Colour {{ co['id'] }}"></label>{% endfor %}</div>{% endif %}{% endif %}
</div>{% endfor %}
<label class="l">How many packages?</label><div class="qty"><button type="button" onclick="pq(-1)">−</button><input type="number" name="qty" id="pqty" value="1" min="1" max="20" inputmode="numeric" oninput="pu()"><button type="button" onclick="pq(1)">+</button></div>
{% if need %}<p class="tag bad" style="display:block;margin-top:14px;padding:10px;text-align:center">Please choose a replacement for the sold-out product above to continue.</p>
<button class="btn grow block" type="button" disabled style="opacity:.5;margin-top:10px">Choose replacement first</button>
{% else %}<div class="row" style="margin-top:16px"><button class="btn gold grow">{{ icon('cart') }} Add package to cart</button>
<button type="button" class="btn wa" data-card="{{ url_for('web.package_card', pid=pkg['id']) }}" data-more="{{ more }}" data-pre="{{ 1 if is_admin else 0 }}" data-text="{{ share_msg }}" onclick="shareCard(this)">Share</button></div>{% endif %}
</form>
<script>
var PI={{ js_items|tojson }},EXTRA={{ extra }};
function pu(){var t=EXTRA;PI.forEach(function(it){if(!it.base&&!Object.keys(it.fp).length)return;var f=document.querySelector('input[name=fab_'+it.slot+']:checked');var u=f&&it.fp[f.value]!=null?it.fp[f.value]:it.base;t+=Math.round((u||0)*it.q);});
var q=parseInt(document.getElementById('pqty').value)||1;q=Math.max(1,Math.min(20,q));document.getElementById('ptotal').textContent='₦'+(t*q).toLocaleString()+(q>1?'  ('+q+' × ₦'+t.toLocaleString()+')':'');}
function pq(n){var i=document.getElementById('pqty');i.value=Math.max(1,Math.min(20,(parseInt(i.value)||1)+n));pu();}
document.querySelectorAll('#pf input[type=radio]').forEach(function(r){r.addEventListener('change',pu)});pu();
document.querySelectorAll('.swap').forEach(function(s){s.addEventListener('change',function(){var u=new URL(location.href);var cur=u.searchParams.getAll('sw').filter(function(x){return x.split('~')[0]!==s.dataset.slot});u.searchParams.delete('sw');cur.forEach(function(x){u.searchParams.append('sw',x)});if(s.value)u.searchParams.append('sw',s.dataset.slot+'~'+s.value);location.href=u.toString();});});
</script>""", tab="shop", pkg=pkg, items=items, need=need, js_items=js_items, ptext=pkg_price_text(pkg["id"]), extra=int(pkg["extra"] or 0),
                share_msg=pkg_share_text(pkg), more=pkg_more(pkg["id"]))


def pkg_make_sel(parts):
    return ";".join("~".join(str(x or "") for x in p) for p in parts)


@bp.post("/package/<pid>/add")
def package_add(pid):
    pkg = pkg_get(pid)
    if not pkg:
        abort(404)
    parts = []
    for s in pkg_slots(pid):
        orig = db().execute("SELECT * FROM products WHERE id=?", (s["product_id"],)).fetchone()
        want = request.form.get(f"pid_{s['id']}", "")
        p = orig
        if pkg_unavailable(orig):
            p = next((r for r in pkg_replacements(s, exclude=(s["product_id"],)) if r["id"] == want), None)
            if not p:
                flash("Please choose a replacement for the sold-out product first.")
                return redirect(url_for("web.package_view", pid=pid))
        fp, colors = pkg_options(p)
        fab = None
        if fp:
            fab = request.form.get(f"fab_{s['id']}")
            if fab not in fp:
                flash("Please choose a fabric for every product.")
                return redirect(url_for("web.package_view", pid=pid))
        cid = request.form.get(f"col_{s['id']}", "")
        cid = int(cid) if cid.isdigit() and any(str(c["id"]) == cid for c in colors) else ""
        parts.append((s["id"], p["id"], cid, fab))
    if not parts:
        flash("This package is empty for now.")
        return redirect(url_for("web.packages_page"))
    qty = to_int(request.form.get("qty"), 1, 1, 20)
    key = f"pk|{pid}|{pkg_make_sel(parts)}"
    cart()[key] = min(20, cart().get(key, 0) + qty)
    session.modified = True
    flash(f"Added {pkg['name']} to your cart.")
    return redirect(url_for("web.cart_view"))


def pkg_cart_line(key, qty):
    """A package line of the cart, priced from today's product prices. None if the package is gone."""
    try:
        _pk, pid, sel = key.split("|", 2)
    except ValueError:
        return None
    pkg = pkg_get(pid)
    if not pkg:
        return None
    slots = {str(s["id"]): s for s in pkg_slots(pid)}
    subs, total = [], 0
    for chunk in sel.split(";"):
        bits = (chunk.split("~") + ["", "", "", ""])[:4]
        slot, ppid, cid, fab = bits
        s = slots.get(slot)
        p = db().execute("SELECT * FROM products WHERE id=? AND active=1", (ppid,)).fetchone()
        if not s or not p:
            return None
        fp, _c = pkg_options(p)
        fab = fab if fab in fp else None
        color = db().execute("SELECT * FROM color_options WHERE id=?", (int(cid),)).fetchone() if cid.isdigit() else None
        price = unit_price(p, fab) or 0
        each = line_total(price, s["qty"])
        all_ = line_total(price, s["qty"] * qty)
        total += all_
        subs.append({"p": p, "qty": s["qty"], "qty_all": s["qty"] * qty, "price": price, "each": each, "line_all": all_, "color": color,
                     "fab": fab, "fab_name": FABRIC_NAME.get(fab, ""), "unit": UNIT_WORD.get(fab, "") if is_unit_key(fab) else "",
                     "gone": bool(p["sold_out"])})
    # The extra amount is hidden inside the product prices (shared out in proportion), so customers only ever see money.
    extra = int(pkg["extra"] or 0)
    if extra and subs:
        pool, base = extra * qty, sum(x["line_all"] for x in subs)
        given = 0
        for n, x in enumerate(subs):
            share = (pool - given) if n == len(subs) - 1 else int(round(pool * (x["line_all"] / base if base else 1 / len(subs))))
            given += share
            x["line_all"] += share
            x["price"] = x["line_all"] / x["qty_all"] if x["qty_all"] else x["price"]
            x["each"] = int(round(x["line_all"] / qty))
    return {"key": key, "pkg": pkg, "qty": qty, "line": total + extra * qty, "one": sum(x["each"] for x in subs), "subs": subs, "p": None, "step": 1}


# ---------------------------------------------------------------- admin
def _pkg_groups():
    return [r[0] for r in db().execute("SELECT DISTINCT grp FROM packages WHERE grp!='' ORDER BY grp").fetchall()]


@bp.get("/admin/packages")
@admin_required
def admin_packages():
    rows = db().execute("SELECT * FROM packages ORDER BY grp, name").fetchall()
    data = [{"r": r, "n": len(pkg_slots(r["id"])), "price": pkg_price_text(r["id"])} for r in rows]
    return admin_page("Packages", """<h2>📦 Packages</h2>
<p class="mut small">A package is a ready-made set of products. Customers choose it and order everything in one go. Packages are shared by hand from here, never automatically.</p>
{% for d in data %}<a class="card" href="{{ url_for('web.admin_package', pid=d.r['id']) }}" style="display:block;padding:12px;margin-bottom:8px;text-decoration:none">
<div class="row between"><b>{{ d.r['name'] }}</b><span class="tag {{ 'g' if d.r['active'] else 'bad' }}">{{ 'Live' if d.r['active'] else 'Hidden' }}</span></div>
<div class="small mut">{{ d.r['grp'] or 'No group' }} · {{ d.n }} item(s) · {{ d.price }}</div></a>{% endfor %}
<form method="post" action="{{ url_for('web.admin_package_new') }}" class="card" style="padding:14px;margin-top:10px"><input type="hidden" name="csrf" value="{{ csrf }}">
<b>New package</b><label class="l">Name (for example Umrah Silver Package)</label><input name="name" required maxlength="80">
<label class="l">Group (for example Umrah, Marriage)</label><input name="grp" list="grps" maxlength="40"><datalist id="grps">{% for g in groups %}<option value="{{ g }}">{% endfor %}</datalist>
<p><button class="btn gold">Create and add products</button></p></form>""", data=data, groups=_pkg_groups())


@bp.post("/admin/packages/new")
@admin_required
def admin_package_new():
    name = request.form.get("name", "").strip()[:80]
    if not name:
        flash("Please give the package a name.")
        return redirect(url_for("web.admin_packages"))
    pid = secrets.token_hex(3)
    db().execute("INSERT INTO packages(id,name,grp) VALUES(?,?,?)", (pid, name, request.form.get("grp", "").strip()[:40]))
    db().commit()
    return redirect(url_for("web.admin_package", pid=pid))


@bp.get("/admin/package/<pid>")
@admin_required
def admin_package(pid):
    pkg = pkg_get(pid, active_only=False)
    if not pkg:
        abort(404)
    slots = []
    for s in pkg_slots(pid):
        p = db().execute("SELECT * FROM products WHERE id=?", (s["product_id"],)).fetchone()
        slots.append({"s": s, "p": p, "bad": pkg_unavailable(p)})
    cat = request.args.get("c") if request.args.get("c") in cats() else ""
    q = (request.args.get("q") or "").strip()
    pool = products(cat or None, q or None) if (cat or q) else []
    have = {s["s"]["product_id"] for s in slots}
    rdy = social_ready()
    sh = to_int(request.args.get("n"), 0) or 0
    return admin_page("Package " + pkg["name"], """<p><a href="{{ url_for('web.admin_packages') }}">‹ Packages</a></p>
<h2>📦 {{ pkg['name'] }}</h2><p class="mut small">Products total: <b>{{ money(base) }}{{ '' if base==basehi else ' to ' ~ money(basehi) }}</b>{% if pkg['extra'] %} + extra <b>{{ money(pkg['extra']) }}</b>{% endif %}<br>Customers pay: <b>{{ ptext }}</b></p>
<form method="post" action="{{ url_for('web.admin_package_save', pid=pkg['id']) }}" class="card" style="padding:14px"><input type="hidden" name="csrf" value="{{ csrf }}">
<label class="l">Name</label><input name="name" value="{{ pkg['name'] }}" required maxlength="80">
<label class="l">Group</label><input name="grp" value="{{ pkg['grp'] }}" list="grps" maxlength="40"><datalist id="grps">{% for g in groups %}<option value="{{ g }}">{% endfor %}</datalist>
<label class="l">Short description (optional)</label><textarea name="description" rows="2" maxlength="300">{{ pkg['description'] }}</textarea>
<label class="l">Extra amount (₦), added on top of the products' total</label><input name="extra" value="{{ pkg['extra'] or 0 }}" inputmode="numeric" pattern="[0-9]*" maxlength="9">
<label class="opt"><input type="checkbox" name="active" value="1" {{ 'checked' if pkg['active'] }}><span class="grow"><b>Show this package in the shop</b></span></label>
<p><button class="btn gold">Save</button></p></form>
<h3 style="margin-top:16px">Products inside ({{ slots|length }})</h3>
{% for x in slots %}<div class="card" style="padding:10px;margin-bottom:8px"><div class="row between" style="flex-wrap:nowrap"><div class="grow"><b>{{ x.p['name'] if x.p else 'Deleted product' }}</b>
{% if x.bad %}<span class="tag bad">{{ 'sold out' if x.p and x.p['active'] else 'not available' }}</span>{% endif %}<div class="small mut">{{ display_price(x.p) if x.p else '' }}</div></div>
<form method="post" action="{{ url_for('web.admin_package_item', pid=pkg['id'], iid=x.s['id']) }}" class="row" style="flex-wrap:nowrap;gap:6px"><input type="hidden" name="csrf" value="{{ csrf }}">
<input name="qty" value="{{ fq(x.s['qty']) }}" inputmode="decimal" style="width:62px" aria-label="Quantity"><button class="btn alt sm" name="do" value="qty">OK</button><button class="btn alt sm" name="do" value="remove" aria-label="Remove">{{ icon('trash') }}</button></form></div></div>
{% else %}<p class="mut">No products yet. Add some below.</p>{% endfor %}
<p class="mut small">Quantity is how many of that product come in the package (for fabrics you can use 2.5 yards).</p>
<h3 style="margin-top:16px">Add products</h3>
<form method="get" class="row" style="flex-wrap:nowrap"><select name="c" class="grow"><option value="">Choose a category…</option>{% for k,v in cats.items() %}<option value="{{ k }}" {{ 'selected' if k==cat }}>{{ v }}</option>{% endfor %}</select>
<input name="q" value="{{ q }}" placeholder="or search" style="width:40%"><button class="btn sm">Go</button></form>
{% for p in pool %}<div class="card row between" style="padding:8px 10px;margin:6px 0;flex-wrap:nowrap"><div class="grow"><b>{{ p['name'] }}</b><div class="small mut">{{ display_price(p) }}</div></div>
{% if p['id'] in have %}<span class="tag g">added</span>{% else %}<form method="post" action="{{ url_for('web.admin_package_add', pid=pkg['id']) }}"><input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="product" value="{{ p['id'] }}"><input type="hidden" name="back" value="{{ request.full_path }}"><button class="btn gold sm">➕ Add</button></form>{% endif %}</div>{% endfor %}
{% if (cat or q) and not pool %}<p class="mut">Nothing found.</p>{% endif %}
<h3 style="margin-top:18px">📣 Share this package</h3>
<div class="card" style="padding:12px"><b>🟢 WhatsApp</b><p class="mut small" style="margin:4px 0 8px">Sends the picture with the items and the price. Choose a chat, a group, or <b>My status</b>.</p>
<button type="button" class="btn wa sm" data-card="{{ url_for('web.package_card', pid=pkg['id']) }}" data-more="{{ more }}" data-pre="1" data-text="{{ wa }}" onclick="shareCard(this)">Share picture on WhatsApp / Status</button></div>
<form method="post" action="{{ url_for('web.admin_package_share', pid=pkg['id']) }}" class="card" style="padding:14px;margin-top:10px"><input type="hidden" name="csrf" value="{{ csrf }}">
{% if rdy.fb %}<label class="l"><input type="checkbox" name="do_fb" value="1" checked> Facebook Page</label><textarea name="cap_fb" rows="7">{{ cap_fb }}</textarea>{% endif %}
<label class="l" style="margin-top:10px"><input type="checkbox" name="do_ig" value="1" {{ 'checked' if rdy.ig else 'disabled' }}> Instagram {{ '' if rdy.ig else '(not connected)' }}</label><textarea name="cap_ig" rows="9">{{ cap_ig }}</textarea>
<div class="row" style="margin-top:10px"><button class="btn gold">📣 Post now</button><a class="btn alt" href="{{ url_for('web.admin_package', pid=pkg['id'], n=shn+1) }}">🔄 New caption</a>
<a class="btn alt" href="{{ url_for('web.admin_package_reel', pid=pkg['id']) }}">🎬 As a Reel</a></div>
<p class="mut small">Only when you tap Post. Packages never go out automatically.</p></form>
<form method="post" action="{{ url_for('web.admin_package_delete', pid=pkg['id']) }}" style="margin-top:14px" onsubmit="return confirm('Delete this package?')"><input type="hidden" name="csrf" value="{{ csrf }}"><button class="btn alt sm">🗑 Delete package</button></form>""",
                      pkg=pkg, slots=slots, cats=cats(), cat=cat, q=q, pool=pool, have=have, groups=_pkg_groups(), ptext=pkg_price_text(pid),
                      rdy=rdy, shn=sh, wa=pkg_share_text(pkg), more=pkg_more(pid), base=pkg_range(pid)[0]-int(pkg['extra'] or 0), basehi=pkg_range(pid)[1]-int(pkg['extra'] or 0), cap_fb=pkg_caption(pkg, "fb", sh), cap_ig=pkg_caption(pkg, "ig", sh))


@bp.post("/admin/package/<pid>/save")
@admin_required
def admin_package_save(pid):
    if not pkg_get(pid, active_only=False):
        abort(404)
    name = request.form.get("name", "").strip()[:80]
    if not name:
        flash("The package needs a name.")
        return redirect(url_for("web.admin_package", pid=pid))
    extra = to_int(re.sub(r"[^\d]", "", request.form.get("extra", "") or ""), 0, 0, 100_000_000) or 0
    db().execute("UPDATE packages SET name=?, grp=?, description=?, active=?, extra=? WHERE id=?",
                 (name, request.form.get("grp", "").strip()[:40], request.form.get("description", "").strip()[:300],
                  1 if request.form.get("active") else 0, extra, pid))
    db().commit()
    flash("Saved.")
    return redirect(url_for("web.admin_package", pid=pid))


@bp.post("/admin/package/<pid>/add")
@admin_required
def admin_package_add(pid):
    if not pkg_get(pid, active_only=False):
        abort(404)
    p = db().execute("SELECT * FROM products WHERE id=?", (request.form.get("product", ""),)).fetchone()
    if p and not db().execute("SELECT 1 FROM package_items WHERE package_id=? AND product_id=?", (pid, p["id"])).fetchone():
        pos = db().execute("SELECT COALESCE(MAX(position),0)+1 FROM package_items WHERE package_id=?", (pid,)).fetchone()[0]
        db().execute("INSERT INTO package_items(package_id,product_id,qty,category,position) VALUES(?,?,1,?,?)", (pid, p["id"], p["category"] or "", pos))
        db().commit()
    back = request.form.get("back", "")
    return redirect(back if back.startswith("/admin/package/") else url_for("web.admin_package", pid=pid))


@bp.post("/admin/package/<pid>/item/<int:iid>")
@admin_required
def admin_package_item(pid, iid):
    if request.form.get("do") == "remove":
        db().execute("DELETE FROM package_items WHERE id=? AND package_id=?", (iid, pid))
    else:
        q = parse_qty(request.form.get("qty"), decimal=True, lo=0.25, hi=100)
        if q is None:
            flash("Please enter a quantity such as 1 or 2.5.")
        else:
            db().execute("UPDATE package_items SET qty=? WHERE id=? AND package_id=?", (q, iid, pid))
    db().commit()
    return redirect(url_for("web.admin_package", pid=pid))


@bp.post("/admin/package/<pid>/delete")
@admin_required
def admin_package_delete(pid):
    db().execute("DELETE FROM package_items WHERE package_id=?", (pid,))
    db().execute("DELETE FROM packages WHERE id=?", (pid,))
    db().commit()
    flash("Package deleted.")
    return redirect(url_for("web.admin_packages"))


# ---- sharing by hand
_PKG_HOOK = ["📦 One package. Everything you need.", "💍 Ready-made for your big day. Everything in one package.", "🕋 Your Umrah outfit, sorted in one package.",
             "✨ Save time. Get the full set in one order.", "🎁 A complete set, chosen for you by AD FASHION SHOP"]
_PKG_CTA = ["📲 Tap the link in our bio to order the package", "💬 Message us on WhatsApp to order today", "🛍️ Order from the link in our bio. We deliver anywhere in Nigeria 🚚"]


def pkg_caption(pkg, plat, n=0):
    import random
    rnd = random.Random(f"pkg-{pkg['id']}-{n}-{plat}")
    names = []
    for s in pkg_slots(pkg["id"]):
        p = db().execute("SELECT name FROM products WHERE id=?", (s["product_id"],)).fetchone()
        if p:
            names.append(p["name"])
    body = "Inside:\n" + "\n".join("• " + x for x in names[:8]) + ("\n• and more" if len(names) > 8 else "")
    tags = ["#ADFashion", "#ADFashionShop"] + rnd.sample(_TAGS_BIG, 3) + rnd.sample(_TAGS_LOCAL, 3) + rnd.sample(_TAGS_SHOP, 2) + (rnd.sample(_TAGS_REACH, 1) if plat == "ig" else [])
    parts = [rnd.choice(_PKG_HOOK), f"{pkg['name']}  {pkg_price_text(pkg['id'])}", body, (pkg["description"] or "").strip(), rnd.choice(_PKG_CTA), " ".join(tags)]
    return "\n\n".join(x for x in parts if x)[:2100]


def pkg_pub_url(pid):
    return f"{site_base()}/pubpkg/{_pub_sig('pkg/' + pid)}/{pid}.jpg"


def do_share_package(pkg, want, caps):
    rdy, out, label_of = social_ready(), [], {"fb": "Facebook", "ig": "Instagram"}
    url = pkg_pub_url(pkg["id"])
    fids = pkg_photo_fids(pkg["id"], 9)
    for plat, fn in (("fb", post_facebook), ("ig", post_instagram)):
        if plat not in want or not rdy[plat]:
            continue
        label = label_of[plat]
        caption = ((caps or {}).get(plat) or "").strip() or pkg_caption(pkg, plat)
        try:
            with _share_tmp():                       # every product picture ready first, so the download is quick
                for f in fids:
                    fetch_file(f)
            urls = [url] + [pub_img_url(f, fit=(plat == "ig")) for f in fids]
            rid = fn(urls, caption[:2100])
            db().execute("INSERT INTO social_posts(product_id,platform,status,remote_id,caption,auto,kind) VALUES(?,?,?,?,?,0,'package')",
                         ("pkg:" + pkg["id"], label, "ok", str(rid), caption[:2100]))
            out.append(f"✅ Posted to {label} (cover + {len(fids)} product pictures)")
        except Exception as e:
            db().execute("INSERT INTO social_posts(product_id,platform,status,error,auto) VALUES(?,?,?,?,0)",
                         ("pkg:" + pkg["id"], label, "failed", str(e)[:300]))
            out.append(f"❌ {label} failed: {e}")
        db().commit()
    return out


@bp.post("/admin/package/<pid>/share")
@admin_required
def admin_package_share(pid):
    pkg = pkg_get(pid, active_only=False)
    if not pkg:
        abort(404)
    want = [pl for pl in ("fb", "ig") if request.form.get("do_" + pl)]
    if not want:
        flash("Choose Facebook or Instagram first.")
        return redirect(url_for("web.admin_package", pid=pid))
    if not pkg_cover_ids(pid):
        flash("Add at least one product with a picture first.")
        return redirect(url_for("web.admin_package", pid=pid))
    caps = {pl: request.form.get("cap_" + pl, "").strip() for pl in ("fb", "ig")}
    if queue_job("package", "pkg:" + pid, want, [], caps) is None:
        flash("This package is already being sent. Please wait a moment.")
    else:
        flash("📤 Sending in the background. You can leave this page. We will notify you when it is done.")
    return redirect(url_for("web.admin_share"))


# ---------------------------------------------------------------- package Reel (only when he taps)
def _scene_intro_package(name):
    from PIL import ImageDraw
    bg = _scene_intro()
    d = ImageDraw.Draw(bg)
    _pill(d, "PACKAGE", _font(56), REEL_W / 2, 300)
    nm, f = _reel_text(name) or "Package", _font(54)
    while d.textlength(nm, font=f) > REEL_W - 120 and len(nm) > 8:
        nm = nm[:-2]
    _centered(d, nm, f, 1420, REEL_GOLD)
    return bg


def _scene_outro_package(price_text, wa):
    from PIL import ImageDraw
    bg = _gradient()
    d = ImageDraw.Draw(bg)
    lg = _reel_logo(340)
    if lg:
        d.ellipse((REEL_W / 2 - 192, 260, REEL_W / 2 + 192, 644), outline=REEL_GOLD, width=6)
        bg.paste(lg, ((REEL_W - 340) // 2, 282), lg)
    _centered(d, "THE FULL PACKAGE", _font(60), 760, (235, 235, 235))
    _centered(d, price_text, _font(118), 860, REEL_GOLD)
    f2 = _font(46, bold=False)
    _centered(d, "Tap the link in our bio to order", f2, 1090, (235, 235, 235))
    if wa:
        _centered(d, f"WhatsApp {wa}", f2, 1156, (235, 235, 235))
    _pill(d, "Order the package", _font(48), REEL_W / 2, 1300)
    _centered(d, REEL_CLOSING, _font(40), 1700, REEL_GOLD)
    _centered(d, REEL_PLACE, _font(32, bold=False), 1790, (170, 170, 170))
    return bg


def make_package_reel(pkg):
    """One video of the package: intro, each product, then the package price and how to order. Made on the spot."""
    ff = _ffmpeg()
    if not ff:
        raise ReelError("The video tool (FFmpeg) is not installed on the server.")
    wa, items = CFG.get("WHATSAPP", ""), []
    with _share_tmp():
        for s in pkg_slots(pkg["id"]):
            p = db().execute("SELECT * FROM products WHERE id=? AND active=1", (s["product_id"],)).fetchone()
            ph = reel_items(s["product_id"]) if p else []
            pth = fetch_file(ph[0]["file_id"]) if ph else None
            if pth:
                items.append({"p": p, "path": pth, "fid": ph[0]["file_id"], "qty": s["qty"]})
            if len(items) >= 9:
                break
    if not items:
        raise ReelError("None of the products in this package has a picture to show.")
    ptxt = pkg_price_text(pkg["id"])
    sig = [(i["p"]["id"], _reel_text(i["p"]["name"]), repr(reel_prices(i["p"])), i["fid"], i["qty"]) for i in items]
    key = hashlib.sha256("|".join([REEL_DESIGN, "pkg", pkg["id"], pkg["name"], ptxt, repr(sig), setting("web_logo"), wa]).encode()).hexdigest()[:12]
    out = os.path.join(_reel_dir(), f"pkg_{key}.mp4")
    if os.path.exists(out) and os.path.getsize(out) > 10000:
        return out
    each = min(GEN_PER_PRODUCT_S, (REEL_MAX_SECONDS - GEN_INTRO_S - GEN_OUTRO_S) / len(items))
    work = os.path.join(_reel_dir(), f"tmp_{key}_{secrets.token_hex(3)}")
    os.makedirs(work, exist_ok=True)
    tmp_out = os.path.join(work, "out.mp4")
    try:
        import gc
        files, durs, fades = [], [], []

        def add(im, d, fade):
            f = os.path.join(work, f"s{len(files)}.png")
            im.save(f)
            im.close()
            files.append(f)
            durs.append(d)
            fades.append(fade)
        add(_scene_intro_package(pkg["name"]), GEN_INTRO_S, "black")
        for n, it in enumerate(items):
            p = it["p"]
            src = _load(it["path"])
            rows = reel_prices(p)
            nums = list(fabric_prices(p["id"]).values()) or ([p["price"]] if p["price"] else [])
            nm = _reel_text(p["name"]) or "Product"
            im = _scene_hero(src, nm, rows, nums, "", True) if src.width / src.height < 0.72 else _scene_frame(src, nm, rows, nums, "", True)
            src.close()
            add(im, each, "0xD4A94A" if n % 2 == 1 else "black")
            gc.collect()
        add(_scene_outro_package(ptxt, wa), GEN_OUTRO_S, "black")
        total = sum(durs)
        wav = os.path.join(work, "music.wav")
        make_music("bold", total, int(key[:8], 16), wav)
        _encode_video(ff, work, files, durs, fades, wav, total, tmp_out)
        if not os.path.exists(tmp_out) or os.path.getsize(tmp_out) < 10000:
            raise ReelError("Video maker error: the video file was not created.")
        os.replace(tmp_out, out)
    finally:
        import shutil
        shutil.rmtree(work, ignore_errors=True)
    purge_reels(keep=out)
    return out


def do_package_reel(pkg, want, caps=None):
    rdy, caps, out, info = social_ready(), caps or {}, [], {}
    path = make_package_reel(pkg)
    first = next((s["product_id"] for s in pkg_slots(pkg["id"])), None)
    cover_url, cover_bytes = _reel_cover(first) if first else (None, None)
    url = pub_vid_url(path)
    try:
        for plat in ("fb", "ig"):
            if plat not in want or not rdy[plat]:
                continue
            label = "Facebook" if plat == "fb" else "Instagram"
            caption = (caps.get(plat) or "").strip() or pkg_caption(pkg, plat)
            try:
                if plat == "fb":
                    rid = post_facebook_reel(url, caption[:2100], info, cover_bytes)
                else:
                    rid = post_instagram_reel(url, caption[:2100], cover_url)
                db().execute("INSERT INTO social_posts(product_id,platform,status,remote_id,caption,auto,kind) VALUES(?,?,?,?,?,0,'pkgreel')",
                             ("pkg:" + pkg["id"], label, "ok", str(rid), caption[:2100]))
                out.append(f"✅ Posted the package Reel to {label}")
            except Exception as e:
                db().execute("INSERT INTO social_posts(product_id,platform,status,error,auto) VALUES(?,?,?,?,0)",
                             ("pkg:" + pkg["id"], label, "failed", ("Reel: " + str(e))[:300]))
                out.append(f"❌ {label} package Reel failed: {e}")
            db().commit()
    finally:
        _discard_video(path, delay=900 if info.get("late_fetch") else 0)
    return out


@bp.route("/admin/package/<pid>/reel", methods=["GET", "POST"])
@admin_required
def admin_package_reel(pid):
    pkg = pkg_get(pid, active_only=False)
    if not pkg:
        abort(404)
    if request.method == "POST":
        rdy = social_ready()
        want = [pl for pl in ("fb", "ig") if setting("auto_" + pl, "1") == "1" and rdy[pl]]
        if not want:
            flash("Connect Facebook or Instagram first.")
        elif queue_job("pkgreel", "pkg:" + pid, want, [], {}) is None:
            flash("This Reel is already being sent. Please wait a moment.")
        else:
            flash("📤 Sending the package Reel in the background. You can leave the app. We will notify you when it is done.")
        return redirect(url_for("web.admin_share"))
    try:
        path = make_package_reel(pkg)
    except ReelError as e:
        flash(f"Could not make the video: {e}")
        return redirect(url_for("web.admin_package", pid=pid))
    return admin_page("Share package Reel", """<p><a href="{{ url_for('web.admin_package', pid=pkg['id']) }}">‹ {{ pkg['name'] }}</a></p>
<h2>🎬 {{ pkg['name'] }}</h2>
<video src="{{ url_for('web.admin_reelfile', name=name) }}" controls playsinline preload="metadata" style="width:100%;max-width:340px;border-radius:14px;background:#000"></video>
<p class="mut small">Every product in the package, then the package price. This is exactly what will be posted. It goes out only when you tap the button.</p>
<form method="post"><input type="hidden" name="csrf" value="{{ csrf }}"><button class="btn gold">📣 Post it now</button></form>""",
                      pkg=pkg, name=os.path.basename(path))


# ================================================================== Best times: which hours and kinds of post reach more people
INS_GROUPS = {"photo": ("photo", "swipe", "package"), "reel": ("reel", "shopreel", "pkgreel")}
INS_KIND_NAMES = {"photo": "Single photo", "swipe": "Swipe post", "package": "Package post",
                  "reel": "Product Reel", "shopreel": "Shop Reel", "pkgreel": "Package Reel", "": "Older posts"}
INS_MIN_POSTS_PER_HOUR = 3        # an hour needs at least this many measured posts before it is ranked
INS_MIN_TOTAL = 30                # and the group needs this many in total before anything is suggested


def _ins_init():
    c = sqlite3.connect(CFG["DB"])
    for col, ddl in (("kind", "TEXT DEFAULT ''"), ("score", "INTEGER DEFAULT -1"), ("basis", "TEXT DEFAULT ''"), ("insight_at", "TEXT DEFAULT ''")):
        cols = {r[1] for r in c.execute("PRAGMA table_info(social_posts)")}
        if cols and col not in cols:
            c.execute(f"ALTER TABLE social_posts ADD COLUMN {col} {ddl}")
    c.commit()
    c.close()


def _num(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def _insight_value(d):
    """First numeric value out of a Graph 'insights' answer."""
    for m in (d or {}).get("data", []):
        vals = m.get("values") or []
        if vals and _num(vals[0].get("value")) is not None:
            return _num(vals[0]["value"])
        if _num(m.get("total_value", {}).get("value")) is not None:
            return _num(m["total_value"]["value"])
    return None


def _fb_score(rid):
    """(score, basis, error). Reach if Facebook allows it, else likes + comments + shares."""
    tok, err = setting("meta_page_token"), ""
    for metric in ("post_total_media_view_unique", "post_media_view", "post_impressions_unique"):
        try:
            v = _insight_value(_graph("GET", f"/{rid}/insights", {"metric": metric, "access_token": tok}))
            if v is not None:
                return v, "reach", ""
        except RuntimeError as e:
            err = str(e)[:160]
    try:
        d = _graph("GET", f"/{rid}", {"fields": "reactions.summary(true).limit(0),comments.summary(true).limit(0),shares", "access_token": tok})
        n = (d.get("reactions", {}).get("summary", {}).get("total_count", 0) + d.get("comments", {}).get("summary", {}).get("total_count", 0)
             + (d.get("shares") or {}).get("count", 0))
        return n, "engage", err
    except RuntimeError as e:
        return None, "", str(e)[:160] or err


def _ig_score(rid):
    base, tok = _ig_target()
    err = ""
    for metric in ("reach", "views"):
        try:
            v = _insight_value(_graph("GET", f"/{rid}/insights", {"metric": metric, "access_token": tok}, base=base))
            if v is not None:
                return v, "reach", ""
        except RuntimeError as e:
            err = str(e)[:160]
    try:
        d = _graph("GET", f"/{rid}", {"fields": "like_count,comments_count", "access_token": tok}, base=base)
        return (_num(d.get("like_count")) or 0) + (_num(d.get("comments_count")) or 0), "engage", err
    except RuntimeError as e:
        return None, "", str(e)[:160] or err


def collect_insights(limit=12):
    """Measure posts that are at least a day old (once each). Posts older than 14 days are given up on quietly."""
    db().execute("""UPDATE social_posts SET insight_at='x' WHERE status='ok' AND insight_at='' AND created_at < datetime('now','-14 days')""")
    rows = db().execute("""SELECT id, platform, remote_id FROM social_posts WHERE status='ok' AND insight_at='' AND remote_id!=''
                           AND created_at <= datetime('now','-24 hours') ORDER BY id LIMIT ?""", (limit,)).fetchall()
    done = 0
    for r in rows:
        fn = _fb_score if r["platform"] == "Facebook" else _ig_score
        try:
            sc, basis, err = fn(r["remote_id"])
        except Exception as e:
            sc, basis, err = None, "", str(e)[:160]
        if sc is None:
            set_setting("ins_err", (err or "No answer")[:200])
            db().execute("UPDATE social_posts SET insight_at=? WHERE id=?", (f"t{int(time.time())}", r["id"]))   # try again later (see below)
        else:
            db().execute("UPDATE social_posts SET score=?, basis=?, insight_at=datetime('now') WHERE id=?", (sc, basis, r["id"]))
            done += 1
            if basis == "reach":
                set_setting("ins_err", "")
    # a failed measurement is retried after 6 hours, up to the 14-day limit
    db().execute("""UPDATE social_posts SET insight_at='' WHERE insight_at LIKE 't%' AND CAST(substr(insight_at,2) AS INTEGER) < ?""",
                 (int(time.time()) - 6 * 3600,))
    db().commit()
    return done


_INS_BUSY = threading.Lock()


def _ins_background(flask_app):
    if not _INS_BUSY.acquire(blocking=False):
        return
    try:
        with flask_app.app_context():
            try:
                if social_ready()["fb"] or social_ready()["ig"]:
                    collect_insights()
            finally:
                try:
                    db().close()
                except Exception:
                    pass
    except Exception:
        pass
    finally:
        _INS_BUSY.release()


def insights_tick(flask_app, now=None):
    """Called by the clock. Starts a measuring round at most every 20 minutes, in its own thread."""
    try:
        last = to_int(setting("ins_last", "0"), 0) or 0
        if time.time() - last < 1200:
            return
        set_setting("ins_last", str(int(time.time())))
        threading.Thread(target=_ins_background, args=(flask_app,), daemon=True, name="insights").start()
    except Exception:
        pass


def insights_report():
    """Ranking per group (photos / reels). Hours are Lagos hours of the posting time."""
    out = {}
    for g, kinds in INS_GROUPS.items():
        q = ",".join("?" * len(kinds))
        rows = db().execute(f"""SELECT kind, platform, score, basis, created_at FROM social_posts
                                WHERE status='ok' AND score>=0 AND kind IN ({q}) AND created_at >= datetime('now','-60 days')""", kinds).fetchall()
        basis = "reach" if sum(1 for r in rows if r["basis"] == "reach") * 2 >= len(rows) else "engage"
        rows = [r for r in rows if r["basis"] == basis]
        hours, kinds_s, days = {}, {}, set()
        for r in rows:
            try:
                t = datetime.strptime(r["created_at"][:19], "%Y-%m-%d %H:%M:%S") + timedelta(hours=1)
            except ValueError:
                continue
            days.add(t.date())
            hours.setdefault(t.hour, []).append(r["score"])
            kinds_s.setdefault(r["kind"], []).append(r["score"])
        avg = lambda v: sum(v) / len(v)
        hl = sorted(({"h": h, "n": len(v), "avg": avg(v)} for h, v in hours.items()), key=lambda x: -x["avg"])
        ranked = [x for x in hl if x["n"] >= INS_MIN_POSTS_PER_HOUR]
        kl = sorted(({"kind": k, "name": INS_KIND_NAMES.get(k, k), "n": len(v), "avg": avg(v)} for k, v in kinds_s.items()), key=lambda x: -x["avg"])
        ready = len(rows) >= INS_MIN_TOTAL and len(days) >= 7 and len(ranked) >= 4
        overall = avg([r["score"] for r in rows]) if rows else 0
        on = set(photo_hours() if g == "photo" else reel_hours())
        best = ranked[:5] if ready else []
        weak = [x for x in reversed(ranked) if x["avg"] < 0.6 * overall and x["h"] in on][:6] if ready else []
        out[g] = {"basis": basis, "n": len(rows), "days": len(days), "hours": hl, "kinds": kl, "ready": ready, "best": best, "weak": weak,
                  "overall": overall, "need": max(0, INS_MIN_TOTAL - len(rows)), "on": on}
    return out


@bp.get("/admin/share/insights")
@admin_required
def admin_share_insights():
    rep = insights_report()
    pending = db().execute("SELECT COUNT(*) FROM social_posts WHERE status='ok' AND remote_id!='' AND score<0").fetchone()[0]
    measured = db().execute("SELECT COUNT(*) FROM social_posts WHERE score>=0").fetchone()[0]
    return admin_page("Share · Best times", """<p><a href="{{ url_for('web.admin_share') }}">‹ Back</a></p><h2>📈 Best times to post</h2>
<p class="mut small">The app measures every post one day after it goes out, then ranks the hours (Nigeria time) and kinds of post. Measured so far: <b>{{ measured }}</b> · waiting to be measured: <b>{{ pending }}</b>.</p>
{% if err and not measured %}<div class="card" style="padding:12px;margin-bottom:12px;background:#fdecea;color:#b3261e;font-size:14px"><b>Facebook or Instagram refused the numbers:</b> {{ err }}<br>Reconnect and tick <b>read_insights</b> and <b>instagram_manage_insights</b> when you generate the token.</div>{% endif %}
{% for g,title,hname in [('photo','📷 Photos and swipe posts','ph'),('reel','🎬 Reels','rl')] %}{% set r = rep[g] %}
<div class="card" style="padding:14px;margin-bottom:12px"><b>{{ title }}</b>
<p class="mut small" style="margin:4px 0 8px">{{ r['n'] }} measured posts over {{ r['days'] }} day(s). Score = {{ 'people reached' if r['basis']=='reach' else 'likes + comments + shares (reach was not available)' }}.</p>
{% if not r['ready'] %}<p class="small">⏳ Still learning. Suggestions start after at least {{ min_total }} measured posts over 7 or more days{% if r['need'] %} (about {{ r['need'] }} more){% endif %}. Until then the numbers below are only a rough hint.</p>{% else %}
<p class="small" style="margin:0 0 4px"><b>Best hours</b></p>
{% for x in r['best'] %}<div class="row between small"><span>🥇 {{ '%02d:00'|format(x['h']) }}</span><span class="mut">{{ x['avg']|round|int }} avg · {{ x['n'] }} posts</span></div>{% endfor %}
{% if r['weak'] %}<p class="small" style="margin:10px 0 4px"><b>Weak hours you could switch off</b> <span class="mut">(clearly below your average of {{ r['overall']|round|int }})</span></p>
{% for x in r['weak'] %}<form method="post" action="{{ url_for('web.admin_share_insights_off') }}" class="row between small" style="margin:4px 0"><input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="g" value="{{ g }}"><input type="hidden" name="h" value="{{ x['h'] }}">
<span>🔻 {{ '%02d:00'|format(x['h']) }} <span class="mut">{{ x['avg']|round|int }} avg · {{ x['n'] }} posts</span></span><button class="btn alt sm">Switch off</button></form>{% endfor %}
{% else %}<p class="small mut" style="margin-top:10px">No hour is clearly weak right now.</p>{% endif %}{% endif %}
{% if r['kinds'] %}<p class="small" style="margin:10px 0 4px"><b>By kind of post</b></p>
{% for k in r['kinds'] %}<div class="row between small"><span>{{ k['name'] }}</span><span class="mut">{{ k['avg']|round|int }} avg · {{ k['n'] }} posts</span></div>{% endfor %}{% endif %}
{% if r['hours'] %}<details style="margin-top:10px"><summary class="mut small">All hours</summary>{% for x in r['hours'] %}<div class="row between small"><span>{{ '%02d:00'|format(x['h']) }}{% if x['h'] not in r['on'] %} <span class="mut">(switched off)</span>{% endif %}</span><span class="mut">{{ x['avg']|round|int }} avg · {{ x['n'] }} post{{ '' if x['n']==1 else 's' }}{% if x['n'] < min_hour %} · too few{% endif %}</span></div>{% endfor %}</details>{% endif %}
</div>{% endfor %}
<p class="mut small">A suggestion is not an order: nothing is switched off unless you tap Switch off. You can switch hours back on in Share, Automatic posting. Posts made before this feature have no measured score; only new posts count.</p>
<form method="post" action="{{ url_for('web.admin_share_insights_now') }}"><input type="hidden" name="csrf" value="{{ csrf }}"><button class="btn alt sm">🔄 Measure now</button></form>""",
        rep=rep, pending=pending, measured=measured, err=setting("ins_err", ""), min_total=INS_MIN_TOTAL, min_hour=INS_MIN_POSTS_PER_HOUR)


@bp.post("/admin/share/insights/off")
@admin_required
def admin_share_insights_off():
    g, h = request.form.get("g", ""), to_int(request.form.get("h", ""), -1)
    if g == "photo" and h in range(24):
        key, allowed = "auto_off_hours", list(range(24))
    elif g == "reel" and h in REEL_HOURS:
        key, allowed = "auto_reel_off_hours", REEL_HOURS
    else:
        return redirect(url_for("web.admin_share_insights"))
    off = {int(x) for x in (setting(key, "") or "").split(",") if x.strip().isdigit()}
    off.add(h)
    set_setting(key, ",".join(str(x) for x in sorted(off)))
    flash(f"{h:02d}:00 switched off. You can switch it back on in Share.")
    return redirect(url_for("web.admin_share_insights"))


@bp.post("/admin/share/insights/now")
@admin_required
def admin_share_insights_now():
    set_setting("ins_last", str(int(time.time())))
    threading.Thread(target=_ins_background, args=(current_app._get_current_object(),), daemon=True, name="insights").start()
    flash("Measuring now. Refresh this page in a minute.")
    return redirect(url_for("web.admin_share_insights"))


# ================================================================== Backup: download the whole database, restore it on any host
def _backup_make():
    """Consistent copy of the live database, gzipped, in a temp file next to it. Returns the path."""
    import gzip, tempfile
    d = os.path.dirname(os.path.abspath(CFG["DB"]))
    fd, raw = tempfile.mkstemp(suffix=".db", prefix="bk_", dir=d)
    os.close(fd)
    src, dst = sqlite3.connect(CFG["DB"]), sqlite3.connect(raw)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    gz = raw + ".gz"
    with open(raw, "rb") as a, gzip.open(gz, "wb", compresslevel=6) as b:
        while True:
            chunk = a.read(1024 * 1024)
            if not chunk:
                break
            b.write(chunk)
    os.remove(raw)
    return gz


@bp.get("/admin/backup")
@admin_required
def admin_backup():
    try:
        size = os.path.getsize(CFG["DB"])
    except OSError:
        size = 0
    lastts = to_int(setting("bk_last", "0"), 0) or 0
    hrs = to_int(setting("bk_hours", "12"), 12)
    smtp = _smtp_conf()
    return admin_page("Backup", """<p><a href="{{ url_for('web.admin_settings') }}">‹ Back</a></p><h2>💾 Backup</h2>
<div class="card" style="padding:14px;margin-bottom:12px"><b>Download everything</b>
<p class="mut small" style="margin:6px 0">One file with your products, packages, orders, customers, settings and Facebook/Instagram login (about {{ (size/1048576)|round(1) }} MB before compressing). Pictures are not inside: they stay in Telegram, so nothing is lost. Keep this file private, because it holds customer details and logins.</p>
<div class="row"><a class="btn gold" href="{{ url_for('web.admin_backup_download') }}">⬇️ Download backup</a></div></div>
<div class="card" style="padding:14px;margin-bottom:12px"><b>📊 Railway usage (estimate)</b>
<p class="mut small" style="margin:6px 0">The app measures its own memory and processor time and prices them like Railway does. It is an estimate, not Railway's own number. Since {{ ru['start'] }}:</p>
<div style="font-size:26px;font-weight:800">${{ '%.2f'|format(ru['used']) }} <span class="mut" style="font-size:15px;font-weight:500">of ${{ '%.2f'|format(ru['credit']) }} free credit</span></div>
<div style="height:10px;border-radius:6px;background:#e6e6e6;margin:8px 0;overflow:hidden"><div style="height:10px;width:{{ [ru['pct'],100]|min|round|int }}%;background:{{ '#c0392b' if ru['pct']>=90 else ('#e0a100' if ru['pct']>=75 else '#2a8a4a') }}"></div></div>
<p class="small mut" style="margin:0 0 8px">{{ ru['pct']|round|int }}% used. At 75% and 90% you get a notification and a backup is sent straight away.</p>
<form method="post" action="{{ url_for('web.admin_backup_usage') }}"><input type="hidden" name="csrf" value="{{ csrf }}">
<label class="l"><input type="checkbox" name="on" value="1" {{ 'checked' if ru['on'] }}> Warn me and send a backup near the limit</label>
<label class="l">Today's number on Railway's Usage page ("Current Usage" in dollars): <span class="mut">type it now and then once in a while, so the estimate stays close</span></label><input name="current" inputmode="decimal" placeholder="for example 0.85" autocomplete="off">
<details style="margin:8px 0"><summary class="mut small">Free credit and billing day</summary>
<label class="l">Free credit in dollars</label><input name="credit" value="{{ '%.2f'|format(ru['credit']) }}" inputmode="decimal">
<label class="l">Day of the month your Railway billing renews</label><input name="day" value="{{ ru_day }}" inputmode="numeric"></details>
<p><button class="btn gold sm">Save</button></p></form></div>
<div class="card" style="padding:14px;margin-bottom:12px"><b>Automatic backup</b>
<p class="mut small" style="margin:6px 0">Sends a fresh backup by itself, so you have a recent copy even if Railway stops the app. {% if last %}Last sent: <b>{{ last }}</b>.{% else %}Nothing sent yet.{% endif %}{% if err %} <span style="color:#b3261e">Problem: {{ err }}</span>{% endif %}</p>
<form method="post" action="{{ url_for('web.admin_backup_settings') }}"><input type="hidden" name="csrf" value="{{ csrf }}">
<label class="l"><input type="checkbox" name="on" value="1" {{ 'checked' if on }}> Send backups automatically</label>
<label class="l">How often</label><select name="hours">{% for h in choices %}<option value="{{ h }}" {{ 'selected' if h==hrs }}>every {{ h }} hours</option>{% endfor %}</select>
<label class="l"><input type="checkbox" name="tg" value="1" {{ 'checked' if tg }}> Send to my Telegram</label>
<label class="l"><input type="checkbox" name="mail_on" value="1" {{ 'checked' if mail_on }}> Send to my email</label>
<label class="l">Email address to receive it</label><input name="email" type="email" value="{{ email }}" placeholder="you@gmail.com" autocomplete="off">
<details style="margin:8px 0"><summary class="mut small">Mail login (needed for email){% if pw_saved %} · saved{% endif %}</summary>
<p class="mut small">Gmail: host smtp.gmail.com, port 465, your Gmail address as user name, and an App Password (Google account, Security, 2-Step Verification, App passwords).</p>
<label class="l">SMTP host</label><input name="host" value="{{ smtp['host'] }}" placeholder="smtp.gmail.com" autocomplete="off">
<label class="l">Port</label><input name="port" value="{{ smtp['port'] }}" inputmode="numeric" autocomplete="off">
<label class="l">User name (the sending email)</label><input name="user" value="{{ smtp['user'] }}" autocomplete="off">
<label class="l">Password / App Password {% if pw_saved %}<span class="mut">(saved, leave empty to keep)</span>{% endif %}</label><input name="pw" type="password" autocomplete="new-password"></details>
<p><button class="btn gold">Save</button></p></form>
<form method="post" action="{{ url_for('web.admin_backup_send') }}"><input type="hidden" name="csrf" value="{{ csrf }}"><button class="btn alt sm">📤 Send a backup now</button></form></div>
<div class="card" style="padding:14px;margin-bottom:12px"><b>🔁 Move to another host (no file needed)</b>
<p class="mut small" style="margin:6px 0">Use this when the app runs on two hosts at different times. The host with the newest data allows the transfer. The other host takes everything from it, and the first one goes to standby so nothing is posted twice.</p>
<p class="small" style="margin:8px 0 4px"><b>1. On the host that has the newest data</b></p>
<form method="post" action="{{ url_for('web.admin_backup_allow') }}" style="display:inline"><input type="hidden" name="csrf" value="{{ csrf }}"><button class="btn alt sm">🔑 Allow a transfer (2 hours)</button></form>
{% if tr_open %}<form method="post" action="{{ url_for('web.admin_backup_stop_allow') }}" style="display:inline"><input type="hidden" name="csrf" value="{{ csrf }}"><button class="btn alt sm">Switch it off</button></form> <span class="mut small">open until {{ tr_until }}</span>{% endif %}
<p class="small" style="margin:12px 0 4px"><b>2. On the host that should take over</b></p>
<form method="post" action="{{ url_for('web.admin_backup_take') }}"><input type="hidden" name="csrf" value="{{ csrf }}">
<label class="l">Address of the other host (https://...)</label><input name="address" placeholder="https://the-other-host.example.com" autocomplete="off">
<label class="l">Transfer key</label><input name="key" autocomplete="off">
<p class="mut small">This replaces everything on this host with the other host's data.</p>
<p><button class="btn gold sm">Take over the data</button></p></form>
<form method="post" action="{{ url_for('web.admin_backup_standby') }}"><input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="on" value="{{ '0' if standby else '1' }}">
<p class="small" style="margin:12px 0 4px"><b>Standby</b> {% if standby %}<span style="color:#7a5300">is ON for this host</span>{% else %}is off{% endif %}: stops all automatic posting and customer orders on this host.</p>
<button class="btn alt sm">{{ 'Turn standby off' if standby else 'Turn standby on' }}</button></form></div>
<div class="card" style="padding:14px;margin-bottom:12px"><b>⚡ Automatic hand-over near the limit</b>
<p class="mut small" style="margin:6px 0">When the estimated Railway usage reaches the level below, this host sends all its data to your other host. The other host becomes active and keeps posting, and this one goes to standby. {% if ho_done %}<b>Done this month.</b>{% endif %}{% if ho_err %} <span style="color:#b3261e">Last problem: {{ ho_err }}</span>{% endif %}</p>
<p class="small" style="margin:8px 0 4px"><b>On the other host first</b> (the one that should take over):</p>
<form method="post" action="{{ url_for('web.admin_backup_rxkey') }}" style="display:inline"><input type="hidden" name="csrf" value="{{ csrf }}"><button class="btn alt sm">🔑 {{ 'Make a new receive key' if rx_set else 'Create a receive key' }}</button></form>
{% if rx_set %}<form method="post" action="{{ url_for('web.admin_backup_rxoff') }}" style="display:inline"><input type="hidden" name="csrf" value="{{ csrf }}"><button class="btn alt sm">Stop accepting</button></form> <span class="mut small">this host accepts hand-overs</span>{% endif %}
<p class="small" style="margin:12px 0 4px"><b>On this host</b> (the one that will run out):</p>
<form method="post" action="{{ url_for('web.admin_backup_ho_save') }}"><input type="hidden" name="csrf" value="{{ csrf }}">
<label class="l"><input type="checkbox" name="on" value="1" {{ 'checked' if ho_on }}> Hand over automatically</label>
<label class="l">Address of the other host (https://...)</label><input name="addr" value="{{ ho_addr }}" placeholder="https://the-other-host.example.com" autocomplete="off">
<label class="l">Its receive key {% if ho_key_saved %}<span class="mut">(saved, leave empty to keep)</span>{% endif %}</label><input name="key" type="password" autocomplete="new-password">
<label class="l">Hand over at this percent of the free credit</label><input name="pct" value="{{ ho_pct }}" inputmode="numeric">
<p><button class="btn gold sm">Save</button></p></form>
<form method="post" action="{{ url_for('web.admin_backup_ho_check') }}" style="display:inline"><input type="hidden" name="csrf" value="{{ csrf }}"><button class="btn alt sm">🔎 Check the connection</button></form>
<form method="post" action="{{ url_for('web.admin_backup_ho_now') }}" style="margin-top:10px"><input type="hidden" name="csrf" value="{{ csrf }}"><label class="l">Hand over right now: type HANDOVER</label><input name="confirm" autocomplete="off" style="max-width:200px"> <button class="btn alt sm">Hand over now</button></form></div>
<div class="card" style="padding:14px;margin-bottom:12px"><b>Restore from a backup</b>
<p class="mut small" style="margin:6px 0">Use this on a new host, or to go back to an earlier day. <b>It replaces everything now in the app.</b> A safety copy of what is there now is kept on the server first.</p>
<form method="post" action="{{ url_for('web.admin_backup_restore') }}" enctype="multipart/form-data"><input type="hidden" name="csrf" value="{{ csrf }}">
<label class="l">Backup file</label><input type="file" name="file" required>
<label class="l">Type RESTORE to confirm</label><input name="confirm" required autocomplete="off">
<p><button class="btn alt">Restore</button></p></form></div>
<p class="mut small">Moving to another host: set the same BOT_TOKEN there (and SITE_URL for the new address), start the app, open this page and restore your file. Then turn the old host off so posts are not sent twice.</p>""", size=size, last=(datetime.fromtimestamp(lastts, LAGOS).strftime("%d %b %H:%M") if lastts else ""), err=setting("bk_err", ""),
                      on=setting("bk_on", "0") == "1", hrs=hrs, choices=BK_CHOICES, tg=setting("bk_tg", "1") == "1",
                      mail_on=setting("bk_mail_on", "1") == "1", email=setting("bk_email", ""), smtp=smtp, pw_saved=bool(smtp["pw"]), ru=usage_status(), ru_day=setting("ru_day", "17"),
                      standby=standby_on(), rx_set=bool(setting("rx_hash", "")), ho_on=setting("ho_on", "0") == "1", ho_addr=setting("ho_addr", ""),
                      ho_key_saved=bool(setting("ho_key", "")), ho_pct=setting("ho_pct", "95"), ho_err=setting("ho_err", ""),
                      ho_done=bool(setting("ho_done", "")) and setting("ho_done") == setting("ru_period", ""), tr_open=bool(setting("tr_hash", "")) and time.time() < to_float(setting("tr_until", "0")),
                      tr_until=(datetime.fromtimestamp(to_float(setting("tr_until", "0")), LAGOS).strftime("%H:%M") if to_float(setting("tr_until", "0")) else ""))


@bp.get("/admin/backup/download")
@admin_required
def admin_backup_download():
    gz = _backup_make()
    try:
        with open(gz, "rb") as fh:
            blob = fh.read()
    finally:
        try:
            os.remove(gz)                                                    # nothing is kept on the server
        except OSError:
            pass
    name = f"ad-fashion-backup-{datetime.now(LAGOS):%Y%m%d-%H%M}.db.gz"
    return Response(blob, mimetype="application/gzip", headers={"Content-Disposition": f'attachment; filename="{name}"',
                                                                "Cache-Control": "no-store"})


HOST_PREFIX = ("ru_", "tr_", "ho_", "rx_", "pw_")
HOST_EXACT = {"standby", "site_seen", "web_secret"}


def _is_host_key(k):
    return k.startswith(HOST_PREFIX) or k in HOST_EXACT or (poster_mode() and bool(PW_STATE_RE.match(k)))


def _host_settings():
    """Settings that belong to THIS host (its address, usage count, hand-over keys): they must survive a restore from another host."""
    c = sqlite3.connect(CFG["DB"])
    try:
        return {k: v for k, v in c.execute("SELECT key,value FROM settings").fetchall() if _is_host_key(k)}
    finally:
        c.close()


def _host_apply(keep):
    c = sqlite3.connect(CFG["DB"], timeout=30)
    try:
        for (k,) in c.execute("SELECT key FROM settings").fetchall():
            if _is_host_key(k) and k not in keep:
                c.execute("DELETE FROM settings WHERE key=?", (k,))
        for k, v in keep.items():
            c.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (k, v))
        c.commit()
    finally:
        c.close()


def _restore_blob(blob):
    """Put a backup (raw SQLite bytes, or gzip of it) in place of the live database. Returns (ok, message)."""
    import gzip, tempfile
    if blob[:2] == b"\x1f\x8b":
        try:
            blob = gzip.decompress(blob)
        except Exception:
            blob = b""
    if not blob.startswith(b"SQLite format 3"):
        return False, "That is not a backup file from this app."
    d = os.path.dirname(os.path.abspath(CFG["DB"]))
    fd, tmp = tempfile.mkstemp(suffix=".db", prefix="rs_", dir=d)
    os.close(fd)
    try:
        with open(tmp, "wb") as o:
            o.write(blob)
        c = sqlite3.connect(tmp)
        try:
            ok = c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            names = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            c.close()
        if not ok or not {"settings", "products", "web_users"} <= names:
            return False, "That file is damaged or is not this shop's backup. Nothing was changed."
        keep = os.path.join(d, "before-restore.db")                          # safety copy of what is there now (one only)
        a, b = sqlite3.connect(CFG["DB"]), sqlite3.connect(keep)
        try:
            a.backup(b)
        finally:
            b.close()
            a.close()
        mine = _host_settings()
        mine_rows = None
        if poster_mode():
            _c = sqlite3.connect(CFG["DB"])
            try:
                mine_rows = _pw_rows_dump(_c)
            finally:
                _c.close()
        src, dst = sqlite3.connect(tmp), sqlite3.connect(CFG["DB"], timeout=30)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        _host_apply(mine)
        if poster_mode():
            _c = sqlite3.connect(CFG["DB"], timeout=30)
            try:
                _pw_rows_apply(_c, mine_rows)
                _c.commit()
            finally:
                _c.close()
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    init_web_db()                                                            # an older backup gets any newer columns and tables
    _pkg_init()
    _ins_init()
    return True, "✅ Backup restored. Everything is as it was in that file."


@bp.post("/admin/backup/restore")
@admin_required
def admin_backup_restore():
    if request.form.get("confirm", "").strip().upper() != "RESTORE":
        flash("Nothing restored. Type RESTORE to confirm.")
        return redirect(url_for("web.admin_backup"))
    f = request.files.get("file")
    ok, msg = _restore_blob(f.read() if f else b"")
    flash(msg)
    return redirect(url_for("web.admin_backup"))


# ---------------------------------------------------------------- automatic backup: sent to your email and/or Telegram
BK_CHOICES = (3, 6, 12, 24)


def _smtp_conf():
    """SMTP login: Railway variables win, else what was saved in the app. The password is never shown on any page."""
    e = os.environ.get
    return {"host": (e("SMTP_HOST") or setting("smtp_host", "")).strip(),
            "port": to_int(e("SMTP_PORT") or setting("smtp_port", "465"), 465) or 465,
            "user": (e("SMTP_USER") or setting("smtp_user", "")).strip(),
            "pw": (e("SMTP_PASSWORD") or setting("smtp_pass", "")).strip()}


def _send_email(blob, name, to):
    import smtplib, ssl
    from email.message import EmailMessage
    c = _smtp_conf()
    if not (c["host"] and c["user"] and c["pw"] and to):
        raise RuntimeError("Email is not set up yet: fill in the email address, SMTP host, user name and password.")
    if len(blob) > 20 * 1024 * 1024:
        raise RuntimeError("The backup is too big to email (over 20 MB). Telegram can still take it.")
    m = EmailMessage()
    m["Subject"] = f"AD Fashion backup {datetime.now(LAGOS):%d %b %Y %H:%M}"
    m["From"], m["To"] = c["user"], to
    m.set_content("Your AD Fashion shop backup is attached. Keep it private: it holds customer details and logins.\n"
                  "To use it: Admin, Backup, Restore.")
    m.add_attachment(blob, maintype="application", subtype="gzip", filename=name)
    try:
        if c["port"] == 465:
            s = smtplib.SMTP_SSL(c["host"], 465, timeout=30, context=ssl.create_default_context())
        else:
            s = smtplib.SMTP(c["host"], c["port"], timeout=30)
            s.starttls(context=ssl.create_default_context())
        try:
            s.login(c["user"], c["pw"])
            s.send_message(m)
        finally:
            try:
                s.quit()
            except Exception:
                pass
    except smtplib.SMTPAuthenticationError:
        raise RuntimeError("The mail server refused the login. For Gmail use an App Password, not your normal password.")
    except Exception as e:
        raise RuntimeError(f"Email failed: {str(e)[:150]}")


def _send_telegram(blob, name):
    try:
        r = _api("sendDocument", {"chat_id": CFG["ADMIN_ID"], "disable_notification": "true",
                                  "caption": f"💾 Shop backup {datetime.now(LAGOS):%d %b %Y %H:%M}. Keep it private."},
                 files={"document": (name, blob)}, timeout=90)
    except Exception as e:
        raise RuntimeError(f"Telegram failed: {str(e)[:150]}")
    if not r.get("ok"):
        raise RuntimeError("Telegram refused the file.")


def run_backup(manual=False):
    """Make one backup and send it to every channel that is switched on. Returns (ok, [messages])."""
    want_mail = bool(setting("bk_email", "").strip()) and (setting("bk_mail_on", "1") == "1")
    want_tg = setting("bk_tg", "1") == "1"
    if not (want_mail or want_tg):
        return False, ["Switch on email or Telegram first."]
    gz = _backup_make()
    try:
        with open(gz, "rb") as fh:
            blob = fh.read()
    finally:
        try:
            os.remove(gz)
        except OSError:
            pass
    name = f"ad-fashion-backup-{datetime.now(LAGOS):%Y%m%d-%H%M}.db.gz"
    out, ok, bad = [], False, []
    for on, label, fn in ((want_mail, "email", lambda: _send_email(blob, name, setting("bk_email", "").strip())),
                          (want_tg, "Telegram", lambda: _send_telegram(blob, name))):
        if not on:
            continue
        try:
            fn()
            ok = True
            out.append(f"✅ Sent to {label}")
        except RuntimeError as e:
            bad.append(str(e))
            out.append(f"❌ {e}")
    if ok:
        set_setting("bk_last", str(int(time.time())))
    set_setting("bk_err", " | ".join(bad)[:300])
    if bad:
        last = to_int(setting("bk_push", "0"), 0) or 0
        if time.time() - last > 12 * 3600 and not manual:
            set_setting("bk_push", str(int(time.time())))
            push_admins("⚠️ Backup problem", bad[0][:120], url="/admin/backup", tag="backup")
    return ok, out


_BK_BUSY = threading.Lock()


def _bk_background(flask_app):
    if not _BK_BUSY.acquire(blocking=False):
        return
    try:
        with flask_app.app_context():
            try:
                run_backup()
            finally:
                try:
                    db().close()
                except Exception:
                    pass
    except Exception:
        pass
    finally:
        _BK_BUSY.release()


def backup_tick(flask_app):
    """Called by the clock. When a backup is due (and the last try was 30 minutes ago or more), it runs in its own thread."""
    try:
        if setting("bk_on", "0") != "1":
            return
        hrs = to_int(setting("bk_hours", "12"), 12)
        hrs = hrs if hrs in BK_CHOICES else 12
        now = time.time()
        if now - (to_int(setting("bk_last", "0"), 0) or 0) < hrs * 3600:
            return
        if now - (to_int(setting("bk_try", "0"), 0) or 0) < 1800:
            return
        set_setting("bk_try", str(int(now)))
        threading.Thread(target=_bk_background, args=(flask_app,), daemon=True, name="backup").start()
    except Exception:
        pass


@bp.post("/admin/backup/settings")
@admin_required
def admin_backup_settings():
    f = request.form
    set_setting("bk_on", "1" if f.get("on") else "0")
    hrs = to_int(f.get("hours", "12"), 12)
    set_setting("bk_hours", str(hrs if hrs in BK_CHOICES else 12))
    set_setting("bk_tg", "1" if f.get("tg") else "0")
    set_setting("bk_mail_on", "1" if f.get("mail_on") else "0")
    set_setting("bk_email", f.get("email", "").strip()[:120])
    for k in ("host", "user"):
        set_setting("smtp_" + k, f.get(k, "").strip()[:120])
    set_setting("smtp_port", str(to_int(f.get("port", "465"), 465) or 465))
    if f.get("pw", "").strip():                                              # blank keeps the saved password
        set_setting("smtp_pass", f["pw"].strip()[:200])
    if setting("bk_on", "0") == "1":
        set_setting("bk_try", "0")                                           # a due backup goes out at the next tick
    flash("Saved." + (" The first backup goes out within a minute." if setting("bk_on") == "1" and not setting("bk_last") else ""))
    return redirect(url_for("web.admin_backup"))


@bp.post("/admin/backup/send")
@admin_required
def admin_backup_send():
    ok, msgs = run_backup(manual=True)
    for m in msgs:
        flash(m)
    return redirect(url_for("web.admin_backup"))


# ---------------------------------------------------------------- Railway usage estimate (no Railway login needed)
# The app measures its own memory and processor time, prices them like Railway does, and warns before the free credit runs out.
RU_MEM = 0.000231       # dollars per GB of memory per minute  ($10 / GB / month)
RU_CPU = 0.000463       # dollars per vCPU per minute          ($20 / vCPU / month)
RU_OTHER = 1.10         # +10% for network and disk, which are small for this app
def to_float(v, d=0.0):
    try:
        return float(str(v).replace("$", "").replace(",", "").strip())
    except (TypeError, ValueError):
        return d


_RU = {"last": None, "cpu": None, "gbmin": 0.0, "cpumin": 0.0, "flush": 0.0}


def _rss_gb():
    try:
        with open("/proc/self/status") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1048576.0         # kB -> GB
    except Exception:
        pass
    try:
        import resource
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1048576.0
    except Exception:
        return 0.1


def _ru_period_start(now=None):
    """Start (as 'YYYY-MM-DD') of the current Railway billing month, which renews on the chosen day of the month."""
    now = now or datetime.now(timezone.utc)
    day = min(max(to_int(setting("ru_day", "17"), 17) or 17, 1), 28)
    y, m = now.year, now.month
    if now.day < day:
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    return f"{y:04d}-{m:02d}-{day:02d}"


def _ru_flush():
    if _RU["gbmin"] or _RU["cpumin"]:
        set_setting("ru_gbmin", repr(float(setting("ru_gbmin", "0") or 0) + _RU["gbmin"]))
        set_setting("ru_cpumin", repr(float(setting("ru_cpumin", "0") or 0) + _RU["cpumin"]))
        _RU["gbmin"] = _RU["cpumin"] = 0.0
    _RU["flush"] = time.time()


def _ru_roll(now=None):
    """A new billing month: start counting from zero again and allow the warnings again."""
    start = _ru_period_start(now)
    if setting("ru_period", "") != start:
        _RU["gbmin"] = _RU["cpumin"] = 0.0
        for k in ("ru_gbmin", "ru_cpumin", "ru_offset", "ru_warn75", "ru_warn90"):
            set_setting(k, "0")
        set_setting("ru_period", start)


def usage_status(now=None):
    _ru_roll(now)
    gb = float(setting("ru_gbmin", "0") or 0) + _RU["gbmin"]
    cpu = float(setting("ru_cpumin", "0") or 0) + _RU["cpumin"]
    raw = (gb * RU_MEM + cpu * RU_CPU) * RU_OTHER
    off = float(setting("ru_offset", "0") or 0)
    credit = float(setting("ru_credit", "1.00") or 1.0)
    used = max(0.0, raw + off)
    return {"raw": raw, "used": used, "credit": credit, "pct": (used / credit * 100) if credit else 0,
            "start": setting("ru_period", ""), "gb": gb, "cpu": cpu, "on": setting("ru_on", "1") == "1"}


def usage_tick(flask_app, now_ts=None):
    """Called by the clock every few seconds; takes a sample about once a minute and warns at 75% and 90% of the free credit."""
    try:
        t = now_ts if now_ts is not None else time.time()
        _ru_roll()
        if _RU["last"] is None:
            _RU["last"], _RU["cpu"] = t, sum(os.times()[:2])
            return
        if t - _RU["last"] < 55:
            return
        dt = min(t - _RU["last"], 300) / 60.0                     # a gap longer than 5 minutes (app was off) is not counted
        _RU["gbmin"] += _rss_gb() * dt
        c = sum(os.times()[:2])
        _RU["cpumin"] += max(0.0, c - _RU["cpu"]) / 60.0
        _RU["last"], _RU["cpu"] = t, c
        if t - _RU["flush"] >= 600:
            _ru_flush()
        st = usage_status()
        if setting("ru_on", "1") != "1":
            return
        if (setting("ho_on", "0") == "1" and st["pct"] >= (to_int(setting("ho_pct", "95"), 95) or 95)
                and setting("ho_done", "") != st["start"] and (to_int(setting("ho_fails", "0"), 0) or 0) < 3
                and time.time() - (to_float(setting("ho_try", "0"))) >= 600):
            set_setting("ho_try", str(time.time()))
            threading.Thread(target=_ho_background, args=(flask_app,), daemon=True, name="handover").start()
        for pct, key in ((90, "ru_warn90"), (75, "ru_warn75")):
            if st["pct"] >= pct and setting(key, "0") != "1":
                set_setting(key, "1")
                if pct == 90:
                    set_setting("ru_warn75", "1")
                try:
                    push_admins(f"⚠️ Railway credit about {pct}% used",
                                f"Estimated ${st['used']:.2f} of ${st['credit']:.2f}. The app may stop soon. A backup is being sent now.",
                                url="/admin/backup", tag="railwayuse")
                except Exception:
                    pass
                threading.Thread(target=_bk_background, args=(flask_app,), daemon=True, name="backup-warn").start()
                break
    except Exception:
        pass


@bp.post("/admin/backup/usage")
@admin_required
def admin_backup_usage():
    f = request.form
    _ru_roll()
    set_setting("ru_on", "1" if f.get("on") else "0")
    set_setting("ru_credit", str(max(0.1, to_float(f.get("credit", "1"), 1.0) or 1.0)))
    set_setting("ru_day", str(min(max(to_int(f.get("day", "17"), 17) or 17, 1), 28)))
    cur = f.get("current", "").strip()
    if cur:                                                                  # his number from Railway's Usage page: remember the difference
        try:
            val = float(cur.replace("$", "").replace(",", ""))
            _ru_roll()
            st = usage_status()
            set_setting("ru_offset", repr(val - st["raw"]))
        except ValueError:
            flash("Please type the current usage as a number, for example 0.85.")
            return redirect(url_for("web.admin_backup"))
    flash("Saved.")
    return redirect(url_for("web.admin_backup"))


# ---------------------------------------------------------------- hand over to another host (no file to download)
def standby_on():
    try:
        return setting("standby", "0") == "1"
    except Exception:
        return False


def _tr_check(key):
    """The one-time key: valid for a limited time, five wrong tries lock it for 15 minutes."""
    now = time.time()
    h, until = setting("tr_hash", ""), to_float(setting("tr_until", "0"))
    fails = (setting("tr_fails", "0|0") or "0|0").split("|")
    n, t = (to_int(fails[0], 0) or 0), (to_float(fails[1]) if len(fails) > 1 else 0.0)
    if n >= 5 and now - t < 900:
        return False
    if not h or now > until or not key:
        return False
    if secrets.compare_digest(hashlib.sha256(key.encode()).hexdigest(), h):
        set_setting("tr_fails", "0|0")
        return True
    set_setting("tr_fails", f"{n + 1 if now - t < 900 else 1}|{now}")
    return False


@bp.post("/transfer/export")
def transfer_export():
    if not _tr_check(request.form.get("key", "")):
        return Response("Not allowed.", status=403, mimetype="text/plain")
    gz = _backup_make()
    try:
        with open(gz, "rb") as fh:
            blob = fh.read()
    finally:
        try:
            os.remove(gz)
        except OSError:
            pass
    return Response(blob, mimetype="application/gzip", headers={"Cache-Control": "no-store"})


@bp.post("/transfer/done")
def transfer_done():
    """The other host took the data: this one goes to standby and the key stops working."""
    if not _tr_check(request.form.get("key", "")):
        return Response("Not allowed.", status=403, mimetype="text/plain")
    set_setting("standby", "1")
    set_setting("tr_hash", "")
    set_setting("tr_until", "0")
    return Response("ok", mimetype="text/plain")


@bp.post("/admin/backup/allow")
@admin_required
def admin_backup_allow():
    key = secrets.token_urlsafe(14)
    set_setting("tr_hash", hashlib.sha256(key.encode()).hexdigest())
    set_setting("tr_until", str(time.time() + 2 * 3600))
    set_setting("tr_fails", "0|0")
    flash(f"Transfer key (shown only now, valid 2 hours): {key}")
    flash(f"This host's address: {request.host_url.rstrip('/')}")
    return redirect(url_for("web.admin_backup"))


@bp.post("/admin/backup/stop-allow")
@admin_required
def admin_backup_stop_allow():
    set_setting("tr_hash", "")
    set_setting("tr_until", "0")
    flash("Transfer switched off.")
    return redirect(url_for("web.admin_backup"))


@bp.post("/admin/backup/take")
@admin_required
def admin_backup_take():
    """Pull everything from the other host, restore it here, then tell that host to go to standby."""
    base = request.form.get("address", "").strip().rstrip("/")
    key = request.form.get("key", "").strip()
    if not base.startswith("https://") or not key:
        flash("Type the other host's address (starting with https://) and the transfer key.")
        return redirect(url_for("web.admin_backup"))
    data = urllib.parse.urlencode({"key": key}).encode()
    try:
        blob = urllib.request.urlopen(urllib.request.Request(base + "/transfer/export", data=data, method="POST"), timeout=90).read(41 * 1024 * 1024)
    except urllib.error.HTTPError as e:
        flash("The other host refused: " + ("wrong or expired key." if e.code == 403 else f"error {e.code}."))
        return redirect(url_for("web.admin_backup"))
    except Exception as e:
        flash(f"Could not reach the other host: {str(e)[:120]}")
        return redirect(url_for("web.admin_backup"))
    ok, msg = _restore_blob(blob)
    flash(msg)
    if ok:
        set_setting("standby", "0")                                          # this host now has the newest data and is the active one
        try:
            urllib.request.urlopen(urllib.request.Request(base + "/transfer/done", data=data, method="POST"), timeout=30).read()
            flash("The other host is now in standby.")
        except Exception:
            flash("Data copied, but the other host could not be put in standby. Turn it off in its dashboard.")
    return redirect(url_for("web.admin_backup"))


@bp.post("/admin/backup/standby")
@admin_required
def admin_backup_standby():
    on = request.form.get("on") == "1"
    set_setting("standby", "1" if on else "0")
    flash("Standby is on: nothing is posted automatically and customers cannot order here." if on else "Standby is off: this host is active again.")
    return redirect(url_for("web.admin_backup"))


@bp.before_app_request
def _standby_block():
    """A host in standby must not take customer orders, or the data would split between two hosts."""
    if standby_on() and request.method == "POST" and request.endpoint in ("web.checkout", "web.cart_add", "web.package_add"):
        return Response("This shop address is paused for a moment. Please try again later.", status=503, mimetype="text/plain")


# ---------------------------------------------------------------- automatic hand-over to the other host at a usage level
def _post_multipart(url, fields, fname, blob, timeout=180):
    boundary = secrets.token_hex(12)
    body = []
    for k, v in fields.items():
        body.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    body.append(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{fname}"\r\nContent-Type: application/gzip\r\n\r\n'.encode())
    body.append(blob)
    body.append(f"\r\n--{boundary}--\r\n".encode())
    req = urllib.request.Request(url, data=b"".join(body), headers={"Content-Type": f"multipart/form-data; boundary={boundary}"}, method="POST")
    return urllib.request.urlopen(req, timeout=timeout).read()


def _rx_check(key):
    """The permanent receive key of this host: five wrong tries lock it for 15 minutes."""
    now = time.time()
    h = setting("rx_hash", "")
    fails = (setting("rx_fails", "0|0") or "0|0").split("|")
    n, t = (to_int(fails[0], 0) or 0), (to_float(fails[1]) if len(fails) > 1 else 0.0)
    if not h or not key or (n >= 5 and now - t < 900):
        return False
    if secrets.compare_digest(hashlib.sha256(key.encode()).hexdigest(), h):
        set_setting("rx_fails", "0|0")
        return True
    set_setting("rx_fails", f"{n + 1 if now - t < 900 else 1}|{now}")
    return False


@bp.post("/transfer/ping")
def transfer_ping():
    if not _rx_check(request.form.get("key", "")):
        return Response("Not allowed.", status=403, mimetype="text/plain")
    return Response("ok", mimetype="text/plain")


@bp.post("/transfer/receive")
def transfer_receive():
    if not _rx_check(request.form.get("key", "")):
        return Response("Not allowed.", status=403, mimetype="text/plain")
    f = request.files.get("file")
    ok, msg = _restore_blob(f.read() if f else b"")
    if not ok:
        return Response(msg, status=400, mimetype="text/plain")
    set_setting("standby", "0")                                               # this host is now the active one
    try:
        push_admins("🔁 Hand-over received", "This host now has the newest data and is active. Posting continues from here.", url="/admin/share", tag="handover")
    except Exception:
        pass
    return Response("ok", mimetype="text/plain")


def handover_push():
    """Send everything to the other host. Returns (ok, message). On success this host goes to standby."""
    addr, key = setting("ho_addr", "").strip().rstrip("/"), setting("ho_key", "").strip()
    if not addr.startswith("https://") or not key:
        return False, "Set the other host's address (https://...) and its receive key first."
    gz = _backup_make()
    try:
        with open(gz, "rb") as fh:
            blob = fh.read()
    finally:
        try:
            os.remove(gz)
        except OSError:
            pass
    try:
        _post_multipart(addr + "/transfer/receive", {"key": key}, "backup.db.gz", blob)
    except urllib.error.HTTPError as e:
        return False, "The other host refused: " + ("wrong receive key." if e.code == 403 else f"error {e.code}.")
    except Exception as e:
        return False, f"Could not reach the other host: {str(e)[:120]}"
    set_setting("standby", "1")
    return True, "Sent. The other host is now active and this one is in standby."


def _ho_background(flask_app):
    try:
        with flask_app.app_context():
            try:
                ok, msg = handover_push()
                if ok:
                    set_setting("ho_done", setting("ru_period", ""))
                    set_setting("ho_fails", "0")
                    push_admins("🔁 Handed over to the other host", "Railway credit is nearly used. The other host now has your newest data and keeps posting.", url="/admin/backup", tag="handover")
                else:
                    n = (to_int(setting("ho_fails", "0"), 0) or 0) + 1
                    set_setting("ho_fails", str(n))
                    set_setting("ho_err", msg)
                    if n in (1, 3):
                        push_admins("⚠️ Hand-over failed" + (" (last try)" if n == 3 else ""), msg[:120], url="/admin/backup", tag="handover")
            finally:
                try:
                    db().close()
                except Exception:
                    pass
    except Exception:
        pass


@bp.post("/admin/backup/rxkey")
@admin_required
def admin_backup_rxkey():
    key = secrets.token_urlsafe(18)
    set_setting("rx_hash", hashlib.sha256(key.encode()).hexdigest())
    set_setting("rx_fails", "0|0")
    flash(f"Receive key (shown only now, copy it): {key}")
    flash(f"This host's address: {request.host_url.rstrip('/')}")
    return redirect(url_for("web.admin_backup"))


@bp.post("/admin/backup/rxoff")
@admin_required
def admin_backup_rxoff():
    set_setting("rx_hash", "")
    flash("This host no longer accepts hand-overs.")
    return redirect(url_for("web.admin_backup"))


@bp.post("/admin/backup/ho-save")
@admin_required
def admin_backup_ho_save():
    f = request.form
    set_setting("ho_on", "1" if f.get("on") else "0")
    set_setting("ho_addr", f.get("addr", "").strip().rstrip("/")[:200])
    if f.get("key", "").strip():
        set_setting("ho_key", f["key"].strip()[:200])
    pct = to_int(f.get("pct", "95"), 95) or 95
    set_setting("ho_pct", str(min(max(pct, 80), 99)))
    set_setting("ho_fails", "0")
    set_setting("ho_done", "")
    flash("Saved.")
    return redirect(url_for("web.admin_backup"))


@bp.post("/admin/backup/ho-check")
@admin_required
def admin_backup_ho_check():
    addr, key = setting("ho_addr", "").strip().rstrip("/"), setting("ho_key", "").strip()
    if not addr.startswith("https://") or not key:
        flash("Set the other host's address (https://...) and its receive key first.")
        return redirect(url_for("web.admin_backup"))
    try:
        urllib.request.urlopen(urllib.request.Request(addr + "/transfer/ping", data=urllib.parse.urlencode({"key": key}).encode(), method="POST"), timeout=30).read()
        flash("✅ The other host answered and accepted the key.")
    except urllib.error.HTTPError as e:
        flash("The other host refused: " + ("wrong receive key (or it was not created yet)." if e.code == 403 else f"error {e.code}."))
    except Exception as e:
        flash(f"Could not reach the other host: {str(e)[:120]}")
    return redirect(url_for("web.admin_backup"))


@bp.post("/admin/backup/ho-now")
@admin_required
def admin_backup_ho_now():
    if request.form.get("confirm", "").strip().upper() != "HANDOVER":
        flash("Nothing sent. Type HANDOVER to confirm.")
        return redirect(url_for("web.admin_backup"))
    ok, msg = handover_push()
    flash(("✅ " if ok else "❌ ") + msg)
    return redirect(url_for("web.admin_backup"))


# ================================================================== Snapchat: picture of the day, one-tap share, daily reminder
SN_RETRY_HOURS = 3        # a reminder that is more than this late (app was off) is skipped for that day


def _sn_eligible():
    """Active, in-stock products that have a picture."""
    rows = db().execute("SELECT id FROM products WHERE active=1 AND COALESCE(sold_out,0)=0").fetchall()
    out = []
    for r in rows:
        try:
            if [x for x in product_photos(r["id"]) if not x["sold_out"]]:
                out.append(r["id"])
        except Exception:
            pass
    return out


def _sn_draw():
    """Next product from a shuffled deck: no repeat until every product has had a turn."""
    ok = set(_sn_eligible())
    try:
        deck = [p for p in json.loads(setting("sn_deck", "[]") or "[]") if p in ok]
    except ValueError:
        deck = []
    if not deck:
        deck = list(ok)
        random.shuffle(deck)
    if not deck:
        return ""
    pid = deck.pop(0)
    set_setting("sn_deck", json.dumps(deck))
    return pid


def sn_today(force_new=False):
    """The product for today (kept all day, so the reminder and the page agree). Returns product id or ''."""
    today = datetime.now(LAGOS).strftime("%Y-%m-%d")
    pid = setting("sn_pid", "")
    if (setting("sn_date", "") != today or force_new or pid not in set(_sn_eligible())):
        pid = _sn_draw()
        set_setting("sn_pid", pid)
        set_setting("sn_date", today)
    return pid


def snap_tick(flask_app, now=None):
    """Called by the clock: once a day at the chosen time, tell the admin it is time for today's snap."""
    try:
        if setting("sn_on", "0") != "1":
            return
        now = now or datetime.now(LAGOS)
        day = now.strftime("%Y-%m-%d")
        if setting("sn_sent", "") == day:
            return
        hh, mm = (setting("sn_time", "09:00") or "09:00").split(":")
        due = now.replace(hour=int(hh), minute=int(mm), second=0, microsecond=0)
        if now < due or (now - due).total_seconds() > SN_RETRY_HOURS * 3600:
            return
        set_setting("sn_sent", day)
        pid = (setting("sn_pid", "") if setting("sn_date", "") == day else "") if poster_mode() else sn_today()
        name = ""
        if pid:
            r = db().execute("SELECT name FROM products WHERE id=?", (pid,)).fetchone()
            name = r["name"] if r else ""
        push_admins("👻 Today's Snapchat snap", (f"{name}. " if name else "") + "Tap to send it to your streak friends.", url="/admin/snapchat", tag="snap")
    except Exception:
        pass


@bp.get("/admin/snapchat")
@admin_required
def admin_snapchat():
    pid = sn_today()
    p = db().execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone() if pid else None
    urls = []
    if p:
        n = len([x for x in product_photos(pid) if not x["sold_out"]]) or 1
        urls = [url_for("web.product_share_photo", pid=pid, i=i) for i in range(min(n, 8))]
    return admin_page("Snapchat", """<p><a href="{{ url_for('web.admin_share') }}">‹ Back</a></p><h2>👻 Snapchat</h2>
{% if not p %}<div class="card" style="padding:14px">No product with a picture is available today.</div>{% else %}
<div class="card" style="padding:14px;margin-bottom:12px">
<p class="mut small" style="margin:0 0 8px">Today's snap: <b>{{ p['name'] }}</b> {% if urls|length > 1 %}· tap a picture to choose another one{% endif %}</p>
<img id="pv" src="{{ urls[0] }}" alt="" style="width:100%;border-radius:12px;display:block">
{% if urls|length > 1 %}<div style="display:flex;gap:6px;margin:8px 0;overflow-x:auto">{% for u in urls %}<img class="th" data-i="{{ loop.index0 }}" src="{{ u }}" alt="" style="width:64px;height:80px;object-fit:cover;border-radius:8px;border:3px solid {{ '#d4af37' if loop.first else 'transparent' }}">{% endfor %}</div>{% endif %}
<p style="margin:10px 0 4px"><button class="btn gold" id="go" style="width:100%">👻 Send on Snapchat</button></p>
<p class="mut small" id="msg" style="margin:6px 0 0">Tap, choose Snapchat in the menu, pick your streak friends and send.</p>
<form method="post" action="{{ url_for('web.admin_snapchat_another') }}" style="margin-top:10px"><input type="hidden" name="csrf" value="{{ csrf }}"><button class="btn alt sm">🔀 Another product</button></form></div>{% endif %}
<div class="card" style="padding:14px"><b>Daily reminder</b>
<form method="post" action="{{ url_for('web.admin_snapchat_settings') }}"><input type="hidden" name="csrf" value="{{ csrf }}">
<label class="l"><input type="checkbox" name="on" value="1" {{ 'checked' if on }}> Remind me every day</label>
<label class="l">Time (Nigeria time)</label><input type="time" name="time" value="{{ tm }}" required>
<p class="mut small">You get a notification at that time. Tap it to open this page. Allow notifications for the app if you have not.</p>
<p><button class="btn gold sm">Save</button></p></form></div>
<script>
(function(){var urls={{ urls|tojson }};var files={};var cur=0;var msg=document.getElementById('msg');var go=document.getElementById('go');if(!go)return;
function load(i){if(files[i]||!urls[i])return Promise.resolve(files[i]);return fetch(urls[i],{credentials:'same-origin'}).then(function(r){if(!r.ok)throw 0;return r.blob()}).then(function(b){files[i]=new File([b],'hijab-snap.jpg',{type:'image/jpeg'});return files[i]})}
load(0).catch(function(){});
document.querySelectorAll('.th').forEach(function(t){t.onclick=function(){cur=+t.dataset.i;document.getElementById('pv').src=urls[cur];document.querySelectorAll('.th').forEach(function(x){x.style.borderColor='transparent'});t.style.borderColor='#d4af37';load(cur).catch(function(){})}});
function save(f){var a=document.createElement('a');a.href=URL.createObjectURL(f);a.download=f.name;document.body.appendChild(a);a.click();a.remove();msg.innerHTML='Your phone cannot open the share menu here, so the picture was saved. Open Snapchat and send it from your gallery.'}
go.onclick=function(){var f=files[cur];if(!f){msg.textContent='Preparing the picture, tap again in a second.';load(cur).catch(function(){msg.textContent='Could not prepare the picture. Try again.'});return}
var ok=false;try{ok=navigator.canShare&&navigator.canShare({files:[f]})}catch(e){}
if(!ok)return save(f);
navigator.share({files:[f]}).then(function(){msg.textContent='Sent to the share menu. Choose your friends in Snapchat.'},function(e){if(e&&e.name==='AbortError')return;if(e&&e.name==='NotAllowedError'){msg.textContent='Tap the button once more.'}else save(f)})}
})();
</script>""", p=p, urls=urls, on=setting("sn_on", "0") == "1", tm=setting("sn_time", "09:00"))


@bp.post("/admin/snapchat/another")
@admin_required
def admin_snapchat_another():
    sn_today(force_new=True)
    return redirect(url_for("web.admin_snapchat"))


@bp.post("/admin/snapchat/settings")
@admin_required
def admin_snapchat_settings():
    f = request.form
    tm = (f.get("time", "") or "09:00").strip()
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", tm):
        tm = "09:00"
    set_setting("sn_on", "1" if f.get("on") else "0")
    set_setting("sn_time", tm)
    set_setting("sn_sent", "")                                                # a changed time can still fire today
    flash("Saved. " + (f"You will be reminded every day at {tm}." if f.get("on") else "The reminder is off."))
    return redirect(url_for("web.admin_snapchat"))


# ================================================================== WhatsApp group: product + its own caption, one-tap share, reminders
WA_LATE_HOURS = 3         # a reminder more than this late (app was off) is skipped


def _wa_times():
    out = []
    for t in (setting("wa_times", "10:00") or "").split(","):
        t = t.strip()
        if re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t) and t not in out:
            out.append(t)
    return out[:4]


def _wa_draw_pid():
    """Next product from its own shuffled deck: no repeat until every product has had a turn."""
    ok = set(_sn_eligible())
    try:
        deck = [x for x in json.loads(setting("wa_deck", "[]") or "[]") if x in ok]
    except ValueError:
        deck = []
    if not deck:
        deck = list(ok)
        random.shuffle(deck)
    if not deck:
        return ""
    pid = deck.pop(0)
    set_setting("wa_deck", json.dumps(deck))
    return pid


def wa_new_caption(p):
    """A caption never used before in the group (kept: the last 3000), without any link."""
    try:
        used = json.loads(setting("wa_used", "[]") or "[]")
    except ValueError:
        used = []
    start, cap, h = random.randrange(100000), "", ""
    for k in range(400):
        cap = _build(p, "wa", start + k)[0]
        h = hashlib.sha1(_norm(cap).encode()).hexdigest()[:12]
        if h not in used:
            break
    else:
        cap += "\n\n🗓️ " + datetime.now(LAGOS).strftime("%d %b %Y, %H:%M")
        h = hashlib.sha1(_norm(cap).encode()).hexdigest()[:12]
    used.append(h)
    set_setting("wa_used", json.dumps(used[-3000:]))
    return cap


def wa_current(new_product=False, new_caption=False):
    """(product row or None, caption). Keeps the same product and caption until a new one is asked for."""
    pid = setting("wa_pid", "")
    if new_product or pid not in set(_sn_eligible()):
        pid = _wa_draw_pid()
        set_setting("wa_pid", pid)
        new_caption = True
    p = db().execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone() if pid else None
    if not p:
        return None, ""
    if new_caption or not setting("wa_cap", ""):
        set_setting("wa_cap", wa_new_caption(p))
    return p, setting("wa_cap", "")


def wa_tick(flask_app, now=None):
    """Called by the clock on the shop host: at each chosen time, pick a product and tell the admin."""
    try:
        if setting("wa_on", "0") != "1":
            return
        now = now or datetime.now(LAGOS)
        day = now.strftime("%Y-%m-%d")
        try:
            sent = json.loads(setting("wa_sent", "{}") or "{}")
        except ValueError:
            sent = {}
        if sent.get("day") != day:
            sent = {"day": day, "t": []}
        for tm in _wa_times():
            hh, mm = tm.split(":")
            due = now.replace(hour=int(hh), minute=int(mm), second=0, microsecond=0)
            if now < due or (now - due).total_seconds() > WA_LATE_HOURS * 3600 or tm in sent["t"]:
                continue
            sent["t"].append(tm)
            set_setting("wa_sent", json.dumps(sent))
            p, _cap = wa_current(new_product=True)
            push_admins("💬 Time for the WhatsApp group", (f"{p['name']}. " if p else "") + "Tap to send it with its caption.", url="/admin/whatsapp", tag="wa")
            break
    except Exception:
        pass


@bp.route("/admin/share/location", methods=["GET", "POST"])
@admin_required
def admin_location():
    q, found, err = (request.values.get("q") or "").strip(), [], ""
    if request.method == "POST":
        f = request.form
        a = f.get("a", "")
        if a == "off":
            set_setting("loc_on", "0")
            flash("Location tag is off.")
        elif a in ("pick", "manual"):
            i = re.sub(r"\D", "", f.get("id", "") or "")
            if len(i) < 5:
                flash("That is not a Facebook place ID (it is a long number).")
                return redirect(url_for("web.admin_location"))
            set_setting("loc_id", i)
            set_setting("loc_name", (f.get("name", "") or "").strip()[:80] or "Bauchi")
            set_setting("loc_on", "1")
            set_setting("auto_err_loc", "")
            flash("Saved. New posts on Facebook and Instagram will be tagged " + setting("loc_name") + ".")
        return redirect(url_for("web.admin_location"))
    if q:
        try:
            found = loc_search(q)
            if not found:
                err = "Facebook found no place with that name."
        except RuntimeError as e:
            err = str(e)
    return admin_page("Location tag", """<p><a href="{{ url_for('web.admin_share') }}">‹ Back</a></p><h2>📍 Location tag</h2>
<div class="card" style="padding:14px;margin-bottom:12px">
<p class="small" style="margin:0 0 6px">{% if on %}Now tagging: <b>{{ lname }}</b> (ID {{ lid }}){% else %}Not tagging any place.{% endif %}</p>
<form method="get"><label class="l">Find a place on Facebook</label><input name="q" value="{{ q or 'Bauchi' }}"><p><button class="btn gold sm">🔎 Find</button></p></form>
{% if err %}<p class="small" style="color:#c0392b">{{ err }}</p>{% endif %}
{% for i, lab in found %}<form method="post" style="margin:6px 0"><input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="a" value="pick"><input type="hidden" name="id" value="{{ i }}"><input type="hidden" name="name" value="{{ lab.split(' · ')[0] }}">
<button class="btn alt sm" style="width:100%;text-align:left">📍 {{ lab }}</button></form>{% endfor %}</div>
<div class="card" style="padding:14px;margin-bottom:12px"><b>Paste the ID yourself</b>
<p class="small mut" style="margin:6px 0">If Facebook will not search, open the Facebook page of the place (for example Bauchi) and copy its number ID, then paste it here.</p>
<form method="post"><input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="a" value="manual">
<label class="l">Place name</label><input name="name" value="{{ lname or 'Bauchi' }}"><label class="l">Facebook place ID</label><input name="id" value="{{ lid }}" inputmode="numeric">
<p><button class="btn gold sm">Save</button></p></form>
{% if on %}<form method="post"><input type="hidden" name="csrf" value="{{ csrf }}"><button class="btn alt sm" name="a" value="off">Turn the location tag off</button></form>{% endif %}</div>
<p class="mut small">If Instagram or Facebook refuses the place, the post still goes out without it and the Share page shows why. Stories are not tagged.</p>""",
                      q=q, found=found, err=err, on=bool(loc_id()), lname=setting("loc_name", ""), lid=setting("loc_id", ""))


@bp.get("/admin/whatsapp")
@admin_required
def admin_whatsapp():
    p, cap = wa_current()
    urls = []
    if p:
        n = len([x for x in product_photos(p["id"]) if not x["sold_out"]]) or 1
        urls = [url_for("web.product_share_photo", pid=p["id"], i=i) for i in range(min(n, 8))]
    return admin_page("WhatsApp group", """<p><a href="{{ url_for('web.admin_share') }}">‹ Back</a></p><h2>💬 WhatsApp group</h2>
{% if not p %}<div class="card" style="padding:14px">No product with a picture is available.</div>{% else %}
<div class="card" style="padding:14px;margin-bottom:12px">
<p class="mut small" style="margin:0 0 8px"><b>{{ p['name'] }}</b>{% if urls|length > 1 %} · tap pictures to add or remove them (gold border = will be sent){% endif %}</p>
<img id="pv" src="{{ urls[0] }}" alt="" style="width:100%;border-radius:12px;display:block">
{% if urls|length > 1 %}<div style="display:flex;gap:6px;margin:8px 0;overflow-x:auto">{% for u in urls %}<img class="th" data-i="{{ loop.index0 }}" src="{{ u }}" alt="" style="width:64px;height:80px;object-fit:cover;border-radius:8px;border:3px solid {{ '#d4af37' if loop.first else 'transparent' }}">{% endfor %}</div>{% endif %}
<label class="l">Caption (a new one every time, no link; you can edit it)</label>
<textarea id="cap" rows="9" style="width:100%">{{ cap }}</textarea>
<p style="margin:10px 0 4px"><button class="btn gold" id="go" style="width:100%">💬 Send to WhatsApp group</button></p>
<p class="mut small" id="msg" style="margin:6px 0 0">Tap, choose WhatsApp, pick the shop group and send. The caption is copied too, in case your phone drops it: paste it if it is missing.</p>
<form method="post" action="{{ url_for('web.admin_whatsapp_another') }}" style="margin-top:10px;display:flex;gap:8px"><input type="hidden" name="csrf" value="{{ csrf }}">
<button class="btn alt sm" name="a" value="caption">✍️ Another caption</button> <button class="btn alt sm" name="a" value="product">🔀 Another product</button></form></div>{% endif %}
<div class="card" style="padding:14px"><b>Reminders</b>
<form method="post" action="{{ url_for('web.admin_whatsapp_settings') }}"><input type="hidden" name="csrf" value="{{ csrf }}">
<label class="l"><input type="checkbox" name="on" value="1" {{ 'checked' if on }}> Remind me to post in the group</label>
{% for i in range(4) %}<label class="l">Time {{ i + 1 }}{{ '' if i == 0 else ' (optional)' }} (Nigeria time)</label><input type="time" name="t{{ i }}" value="{{ tms[i] if i < tms|length else '' }}" {{ 'required' if i == 0 }}>{% endfor %}
<p class="mut small">At each time you get a notification with a different product. Tap it to open this page. WhatsApp does not allow any app to send into a group by itself, so the last tap on Send is yours.</p>
<p><button class="btn gold sm">Save</button></p></form></div>
<script>
(function(){var urls={{ urls|tojson }};var files={};var sel={0:true};var msg=document.getElementById('msg');var go=document.getElementById('go');if(!go)return;
function load(i){if(files[i]||!urls[i])return Promise.resolve(files[i]);return fetch(urls[i],{credentials:'same-origin'}).then(function(r){if(!r.ok)throw 0;return r.blob()}).then(function(b){files[i]=new File([b],'ad-fashion-'+(i+1)+'.jpg',{type:'image/jpeg'});return files[i]})}
load(0).catch(function(){});
document.querySelectorAll('.th').forEach(function(t){t.onclick=function(){var i=+t.dataset.i;document.getElementById('pv').src=urls[i];if(sel[i]&&Object.keys(sel).length>1){delete sel[i];t.style.borderColor='transparent'}else{sel[i]=true;t.style.borderColor='#d4af37'}load(i).catch(function(){})}});
function copy(txt){try{if(navigator.clipboard)navigator.clipboard.writeText(txt)}catch(e){}}
function save(list){list.forEach(function(f){var a=document.createElement('a');a.href=URL.createObjectURL(f);a.download=f.name;document.body.appendChild(a);a.click();a.remove()});msg.textContent='Your phone cannot open the share menu here, so the picture was saved and the caption copied. Open WhatsApp and send them from your gallery.'}
go.onclick=function(){var idx=Object.keys(sel).map(Number).sort();var need=idx.filter(function(i){return !files[i]});
if(need.length){msg.textContent='Preparing the pictures, tap again in a second.';Promise.all(need.map(load)).then(function(){msg.textContent='Ready: tap Send again.'}).catch(function(){msg.textContent='Could not prepare a picture. Try again.'});return}
var list=idx.map(function(i){return files[i]});var text=document.getElementById('cap').value;copy(text);
var ok=false;try{ok=navigator.canShare&&navigator.canShare({files:list,text:text})}catch(e){}
if(!ok)return save(list);
navigator.share({files:list,text:text}).then(function(){msg.textContent='Sent to the share menu. Choose the group in WhatsApp.'},function(e){if(e&&e.name==='AbortError')return;if(e&&e.name==='NotAllowedError'){msg.textContent='Tap the button once more.'}else save(list)})}
})();
</script>""", p=p, cap=cap, urls=urls, on=setting("wa_on", "0") == "1", tms=_wa_times())


@bp.get("/admin/wa/caption/<pid>")
@admin_required
def admin_wa_caption(pid):
    """A brand-new caption (never used before, no link) for the WhatsApp share buttons."""
    p = db().execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
    if not p:
        abort(404)
    return Response(json.dumps({"text": wa_new_caption(p)}), mimetype="application/json", headers={"Cache-Control": "no-store"})


@bp.post("/admin/whatsapp/another")
@admin_required
def admin_whatsapp_another():
    if request.form.get("a") == "product":
        wa_current(new_product=True)
    else:
        wa_current(new_caption=True)
    return redirect(url_for("web.admin_whatsapp"))


@bp.post("/admin/whatsapp/settings")
@admin_required
def admin_whatsapp_settings():
    f = request.form
    tms = []
    for i in range(4):
        t = (f.get(f"t{i}", "") or "").strip()
        if re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t) and t not in tms:
            tms.append(t)
    tms = sorted(tms) or ["10:00"]
    set_setting("wa_on", "1" if f.get("on") else "0")
    set_setting("wa_times", ",".join(tms))
    set_setting("wa_sent", "")                                                # a changed time can still fire today
    flash("Saved. " + (f"You will be reminded at {', '.join(tms)}." if f.get("on") else "The reminder is off."))
    return redirect(url_for("web.admin_whatsapp"))



# ================================================================== Telegram product vault: every product in its own topic ("folder") of a Telegram group
VAULT_GAP = 3.3            # seconds between Telegram calls (a group allows about 20 messages a minute)
VAULT_CHECK_EVERY = 180    # how often the clock looks for new or changed products
_VAULT = {"run": False}


def _vault_table():
    db().execute("""CREATE TABLE IF NOT EXISTS tg_vault(
        product_id TEXT PRIMARY KEY, name TEXT DEFAULT '', thread_id INTEGER DEFAULT 0, sig_i TEXT DEFAULT '', sig_p TEXT DEFAULT '',
        info_id INTEGER DEFAULT 0, media_ids TEXT DEFAULT '[]', state TEXT DEFAULT '', updated TEXT DEFAULT '')""")
    have = {r[1] for r in db().execute("PRAGMA table_info(tg_vault)").fetchall()}
    if "sig_c" not in have:
        db().execute("ALTER TABLE tg_vault ADD COLUMN sig_c TEXT DEFAULT ''")
    if "cap_ids" not in have:
        db().execute("ALTER TABLE tg_vault ADD COLUMN cap_ids TEXT DEFAULT '[]'")
    if "tname" not in have:
        db().execute("ALTER TABLE tg_vault ADD COLUMN tname TEXT DEFAULT ''")
    db().commit()


def _vcall(method, **data):
    """One Telegram call, slowed to the group's limit, waiting when Telegram says wait. Raises RuntimeError(description)."""
    body = {k: (json.dumps(v) if isinstance(v, (list, dict)) else v) for k, v in data.items() if v is not None}
    for _ in range(5):
        try:
            r = _api(method, body, timeout=40)
            time.sleep(VAULT_GAP)
            return r.get("result")
        except urllib.error.HTTPError as e:
            try:
                j = json.loads(e.read() or b"{}")
            except ValueError:
                j = {}
            ra = (j.get("parameters") or {}).get("retry_after")
            if e.code == 429 and ra:
                time.sleep(min(int(ra) + 1, 70))
                continue
            raise RuntimeError(j.get("description") or f"Telegram error {e.code}")
    raise RuntimeError("Telegram kept asking to wait")


def _v_clip(t, n):
    t = (t or "").strip()
    return t if len(t) <= n else t[:n - 1].rstrip() + "…"


def _v_photos(pid):
    out = []
    for x in product_photos(pid):
        out.append({"fid": x["file_id"], "label": (x["label"] or "").strip(), "so": int(x["sold_out"] or 0)})
    return out


def _v_info(p):
    pid = p["id"]
    lines = [f"🛍️ {p['name']}"]
    cat = cats().get(p["category"], p["category"])
    if cat:
        lines.append(f"📂 {clean_label(cat)}")
    pr = fabric_prices(pid)
    lines.append("")
    if pr:
        lines += [(f"• {money(v)} per {UNIT_WORD[k]}" if is_unit_key(k) else f"• {FABRIC_NAME[k]}: {money(v)}") for k, v in pr.items()]
    elif p["price"]:
        lines.append(f"💰 {money(p['price'])}")
    else:
        lines.append("💰 Price on request")
    if (p["variety"] or "").strip():
        lines += ["", "🎨 " + p["variety"].strip()]
    if (p["features"] or "").strip():
        lines.append("✨ " + p["features"].strip())
    lines += ["", "🚫 SOLD OUT" if p["sold_out"] else "✅ Available" if p["active"] else "🗑 No longer in the shop"]
    wa = CFG.get("WHATSAPP", "")
    if wa:
        lines.append(f"📞 Order: {'+' if not str(wa).startswith('+') else ''}{wa}")
    return _v_clip("\n".join(lines), 4000)


def _v_topic_name(p):
    prefix = "🗑 " if not p["active"] else ("🚫 " if p["sold_out"] else "")
    return _v_clip(prefix + (p["name"] or p["id"]), 120)


def _v_ncaps():
    try:
        return max(0, min(10, int(setting("tgv_caps", "5") or 5)))
    except ValueError:
        return 5


def _v_sigs(p):
    si = hashlib.sha1(json.dumps([_v_info(p), _v_topic_name(p), int(p["active"] or 0)], ensure_ascii=False).encode()).hexdigest()[:16]
    sp = hashlib.sha1(json.dumps([_v_photos(p["id"]), p["video_file_id"] or ""], ensure_ascii=False).encode()).hexdigest()[:16]
    n = _v_ncaps()                                                  # captions depend on name, prices, description, discount, number
    sc = "off" if not n else hashlib.sha1(f"{n}|btn1|{_build(p, 'wa', 0)[0]}".encode()).hexdigest()[:16]
    return si, sp, sc


def _v_cap_texts(p, n):
    """Ready captions for the WhatsApp group, packed into as few messages as possible: [(text, buttons)].
    Each caption sits in its own tap-to-copy box and has a button that opens WhatsApp with it typed in.
    Every caption is new (none used before in the app) and has no link."""
    import html as _h
    caps = [wa_new_caption(p) for _ in range(n)]
    out, cur, btns = [], "📋 <b>Captions for the WhatsApp group</b> · tap a box to copy it, or tap its button to open WhatsApp with it\n", []
    for i, c in enumerate(caps, 1):
        block = f"\n<b>Caption {i}</b>\n<pre>{_h.escape(c)}</pre>"
        if len(cur) + len(block) > 3800 and btns:
            out.append((cur, btns))
            cur, btns = "", []
        cur += block
        url = "https://wa.me/?text=" + urllib.parse.quote(c)
        if len(url) <= 2000:                                    # Telegram refuses longer button links
            btns.append([{"text": f"📲 Share caption {i} on WhatsApp", "url": url}])
    out.append((cur, btns))
    return out


def _v_sync_caps(chat, thread, p, row, fresh, sc):
    """Returns the ids of the caption messages after bringing them up to date."""
    ids = [] if (fresh or not row) else json.loads(row["cap_ids"] or "[]")
    n = _v_ncaps()
    if not n:
        for mid in ids:
            try:
                _vcall("deleteMessage", chat_id=chat, message_id=mid)
            except RuntimeError:
                pass
        return []
    if not fresh and row and row["sig_c"] == sc and ids:
        return ids
    out = []
    for i, (text, btns) in enumerate(_v_cap_texts(p, n)):
        kb = {"inline_keyboard": btns} if btns else None
        if i < len(ids):
            try:
                _vcall("editMessageText", chat_id=chat, message_id=ids[i], text=text, parse_mode="HTML", reply_markup=kb)
                out.append(ids[i])
                continue
            except RuntimeError:
                pass                                              # message gone: send a fresh one
        out.append(_vcall("sendMessage", chat_id=chat, message_thread_id=thread, text=text, parse_mode="HTML", reply_markup=kb)["message_id"])
    for mid in ids[len(out):]:                                    # fewer messages than before
        try:
            _vcall("deleteMessage", chat_id=chat, message_id=mid)
        except RuntimeError:
            pass
    return out


def _v_send_album(chat, thread, p):
    """Send every picture (and the video) of the product into its topic. Returns the message ids."""
    items = [{"type": "photo", "media": x["fid"], "caption": _v_clip(((x["label"] + " · ") if x["label"] else "") + ("🚫 sold out" if x["so"] else ""), 1000).strip(" ·")}
             for x in _v_photos(p["id"])]
    if p["video_file_id"]:
        items.append({"type": "video", "media": p["video_file_id"]})
    ids = []
    for i in range(0, len(items), 10):
        chunk = items[i:i + 10]
        try:
            if len(chunk) == 1:
                c = chunk[0]
                m = _vcall("sendVideo" if c["type"] == "video" else "sendPhoto", chat_id=chat, message_thread_id=thread,
                           **({"video": c["media"]} if c["type"] == "video" else {"photo": c["media"], "caption": c.get("caption") or None}))
                ids.append(m["message_id"])
            else:
                for m in _vcall("sendMediaGroup", chat_id=chat, message_thread_id=thread, media=chunk) or []:
                    ids.append(m["message_id"])
        except RuntimeError:
            for c in chunk:                                   # one bad picture must not hide the others
                try:
                    m = _vcall("sendVideo" if c["type"] == "video" else "sendPhoto", chat_id=chat, message_thread_id=thread,
                               **({"video": c["media"]} if c["type"] == "video" else {"photo": c["media"], "caption": c.get("caption") or None}))
                    ids.append(m["message_id"])
                except RuntimeError:
                    pass
    return ids


def _v_new_topic(chat, p):
    return _vcall("createForumTopic", chat_id=chat, name=_v_topic_name(p))["message_thread_id"]


def vault_sync_one(chat, p, row):
    """Bring one product's topic up to date. Only what changed is touched."""
    d = db()
    si, sp, sc = _v_sigs(p)
    pid = p["id"]
    thread = int(row["thread_id"]) if row else 0
    info_id = int(row["info_id"]) if row else 0
    media = json.loads(row["media_ids"] or "[]") if row else []
    fresh = False
    if not thread:
        thread, fresh = _v_new_topic(chat, p), True
    elif row["sig_i"] != si:
        if (row["tname"] or "") != _v_topic_name(p):               # rename only when the name really changed
            try:
                _vcall("editForumTopic", chat_id=chat, message_thread_id=thread, name=_v_topic_name(p))
            except RuntimeError as e:
                m = str(e).lower().replace("_", " ")
                if "not found" in m or "thread" in m and "invalid" in m:
                    thread, fresh, info_id, media = _v_new_topic(chat, p), True, 0, []
                    row = None
                elif "not modified" not in m:                       # Telegram says the name is already that: fine
                    raise
        if (not p["active"]) != (row is not None and row["state"] == "closed"):
            try:
                _vcall("closeForumTopic" if not p["active"] else "reopenForumTopic", chat_id=chat, message_thread_id=thread)
            except RuntimeError:
                pass                                            # already in that state
    if fresh or not row or row["sig_p"] != sp:
        for mid in media:                                       # old pictures out, current ones in
            try:
                _vcall("deleteMessage", chat_id=chat, message_id=mid)
            except RuntimeError:
                pass
        media = _v_send_album(chat, thread, p)
    if fresh or not row or row["sig_i"] != si or not info_id:
        text = _v_info(p)
        done = False
        if info_id and not fresh:
            try:
                _vcall("editMessageText", chat_id=chat, message_id=info_id, text=text)
                done = True
            except RuntimeError as e:
                if "not modified" in str(e).lower().replace("_", " "):
                    done = True
        if not done:
            info_id = _vcall("sendMessage", chat_id=chat, message_thread_id=thread, text=text)["message_id"]
    caps = _v_sync_caps(chat, thread, p, row, fresh, sc)
    d.execute("""INSERT INTO tg_vault(product_id,name,thread_id,sig_i,sig_p,sig_c,info_id,media_ids,cap_ids,state,updated,tname) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                 ON CONFLICT(product_id) DO UPDATE SET name=excluded.name,thread_id=excluded.thread_id,sig_i=excluded.sig_i,sig_p=excluded.sig_p,
                 sig_c=excluded.sig_c,info_id=excluded.info_id,media_ids=excluded.media_ids,cap_ids=excluded.cap_ids,state=excluded.state,updated=excluded.updated,tname=excluded.tname""",
              (pid, p["name"], thread, si, sp, sc, info_id, json.dumps(media), json.dumps(caps), "ok" if p["active"] else "closed", datetime.now(LAGOS).strftime("%Y-%m-%d %H:%M"), _v_topic_name(p)))
    d.commit()


def vault_pending():
    """Products whose topic is missing or out of date: list of (product row, vault row or None)."""
    _vault_table()
    rows = {r["product_id"]: r for r in db().execute("SELECT * FROM tg_vault").fetchall()}
    out = []
    for p in db().execute("SELECT * FROM products").fetchall():
        r = rows.get(p["id"])
        if not r and not p["active"]:
            continue                                            # never sent and not in the shop: nothing to keep
        si, sp, sc = _v_sigs(p)
        if not r or r["sig_i"] != si or r["sig_p"] != sp or r["sig_c"] != sc:
            out.append((p, r))
    return out


def vault_gone():
    """Vault rows whose product was deleted from the shop: mark their topic."""
    ids = {x[0] for x in db().execute("SELECT id FROM products").fetchall()}
    return [r for r in db().execute("SELECT * FROM tg_vault").fetchall() if r["product_id"] not in ids and r["state"] != "gone"]


def vault_job(flask_app):
    if _VAULT["run"]:
        return
    _VAULT["run"] = True
    try:
        with flask_app.app_context():
            chat = setting("tgv_chat", "")
            if not chat:
                return
            work = vault_pending()
            gone = vault_gone()
            total = len(work) + len(gone)
            set_setting("tgv_busy", f"0/{total}" if total else "")
            done, err = 0, ""
            for p, r in work:
                try:
                    vault_sync_one(chat, p, r)
                except Exception as e:
                    err = f"{p['name']}: {str(e)[:160]}"
                    if any(w in str(e).lower() for w in ("chat not found", "not enough rights", "kicked", "forbidden", "is not a forum", "bot was")):
                        break                                   # a setup problem: stop and show it instead of failing 100 times
                done += 1
                set_setting("tgv_busy", f"{done}/{total}")
            else:
                for r in gone:
                    try:
                        _vcall("editForumTopic", chat_id=chat, message_thread_id=int(r["thread_id"]), name=_v_clip("🗑 Removed: " + (r["name"] or r["product_id"]), 120))
                        _vcall("closeForumTopic", chat_id=chat, message_thread_id=int(r["thread_id"]))
                    except Exception:
                        pass
                    db().execute("UPDATE tg_vault SET state='gone' WHERE product_id=?", (r["product_id"],))
                    db().commit()
            set_setting("tgv_busy", "")
            set_setting("tgv_err", err)
            if not err:
                set_setting("tgv_last", datetime.now(LAGOS).strftime("%d %b %H:%M"))
            if not err:
                try:
                    az_library_sync(chat)                         # the Azkar Library topic (only when its texts are new or missing)
                except Exception as e:
                    set_setting("tga_err", "Library: " + str(e)[:160])
    except Exception as e:
        try:
            with flask_app.app_context():
                set_setting("tgv_err", str(e)[:200]); set_setting("tgv_busy", "")
        except Exception:
            pass
    finally:
        _VAULT["run"] = False


def vault_tick(flask_app):
    """Clock: every few minutes look for new or changed products and send them (own thread, nothing waits for it)."""
    try:
        if not setting("tgv_chat", "") or setting("tgv_on", "1") != "1" or _VAULT["run"]:
            return
        now = int(time.time())
        if now - int(setting("tgv_check", "0") or 0) < VAULT_CHECK_EVERY:
            return
        set_setting("tgv_check", str(now))
        if vault_pending() or vault_gone():
            threading.Thread(target=vault_job, args=(flask_app,), daemon=True, name="vault").start()
    except Exception:
        pass


def _v_resolve(target):
    """Group address typed by the admin -> (chat_id, problem text)."""
    t = (target or "").strip()
    t = re.sub(r"^https?://t\.me/", "", t).strip("/ ")
    if re.fullmatch(r"-?\d{6,}", t):
        cid = t if t.startswith("-") else "-100" + t
    elif re.fullmatch(r"@?[A-Za-z][A-Za-z0-9_]{4,}", t):
        cid = "@" + t.lstrip("@")
    else:
        return None, "Type the group's @username (it must be public for a moment) or its number that starts with -100."
    try:
        info = _vcall("getChat", chat_id=cid)
    except RuntimeError as e:
        return None, f"Telegram could not find that group ({e}). The bot must already be inside it."
    if info.get("type") != "supergroup" or not info.get("is_forum"):
        return None, "That group does not have Topics switched on. Open the group, tap its name, Edit, and turn on Topics."
    cid = info["id"]
    try:
        me = _vcall("getMe")
        m = _vcall("getChatMember", chat_id=cid, user_id=me["id"])
    except RuntimeError as e:
        return None, f"Could not check the bot in that group ({e})."
    if m.get("status") not in ("administrator", "creator"):
        return None, "The bot is in the group but is not an admin yet. Make it an admin."
    if m.get("status") == "administrator":
        miss = [lab for k, lab in (("can_manage_topics", "Manage topics"), ("can_delete_messages", "Delete messages")) if not m.get(k)]
        if miss:
            return None, "The bot is admin but is missing the right: " + ", ".join(miss) + "."
    return cid, ""


# ---- daily message in the group's General topic: today's product, with a button that opens its topic
VAULT_REM_LATE_HOURS = 3


def _v_rem_times():
    out = []
    for t in (setting("tgv_rem_times", "09:00") or "").split(","):
        t = t.strip()
        if re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t) and t not in out:
            out.append(t)
    return out[:3]


def _v_topic_url(chat, thread):
    c = str(chat)
    return f"https://t.me/c/{c[4:] if c.startswith('-100') else c.lstrip('-')}/{int(thread)}"


def vault_remind(flask_app, pid=None):
    """Send 'product for today' into the General topic. Runs in its own thread."""
    def run():
        try:
            with flask_app.app_context():
                chat = setting("tgv_chat", "")
                if not chat:
                    return
                _vault_table()
                p, _cap = wa_current(new_product=True) if not pid else (db().execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone(), "")
                if not p:
                    return
                row = db().execute("SELECT thread_id FROM tg_vault WHERE product_id=?", (p["id"],)).fetchone()
                pr = fabric_prices(p["id"])
                price = (", ".join(money(v) for v in list(pr.values())[:3]) if pr else (money(p["price"]) if p["price"] else ""))
                text = f"🛍️ Product for today: {p['name']}" + (f"\n💰 {price}" if price else "") + \
                       "\n\n" + ("Tap the button to open it, then share its pictures and a caption to the WhatsApp group." if row and row["thread_id"]
                                  else "It is not in the Telegram vault yet. Open the app's WhatsApp group page to share it.")
                kb = {"inline_keyboard": [[{"text": "🛍️ Open today's product", "url": _v_topic_url(chat, row["thread_id"])}]]} if row and row["thread_id"] else None
                _vcall("sendMessage", chat_id=chat, text=text, reply_markup=kb)          # no topic given = the General topic
        except Exception as e:
            try:
                with flask_app.app_context():
                    set_setting("tgv_err", "Reminder: " + str(e)[:150])
            except Exception:
                pass
    threading.Thread(target=run, daemon=True, name="vault-remind").start()


def vault_remind_tick(flask_app, now=None):
    try:
        if not setting("tgv_chat", "") or setting("tgv_rem_on", "1") != "1":
            return
        now = now or datetime.now(LAGOS)
        day = now.strftime("%Y-%m-%d")
        try:
            sent = json.loads(setting("tgv_rem_sent", "{}") or "{}")
        except ValueError:
            sent = {}
        if sent.get("day") != day:
            sent = {"day": day, "t": []}
        for tm in _v_rem_times():
            hh, mm = tm.split(":")
            due = now.replace(hour=int(hh), minute=int(mm), second=0, microsecond=0)
            if now < due or (now - due).total_seconds() > VAULT_REM_LATE_HOURS * 3600 or tm in sent["t"]:
                continue
            sent["t"].append(tm)
            set_setting("tgv_rem_sent", json.dumps(sent))
            vault_remind(flask_app)
            break
    except Exception:
        pass


@bp.post("/admin/vault/remind")
@admin_required
def admin_vault_remind():
    if not setting("tgv_chat", ""):
        flash("Connect the group first.")
    else:
        vault_remind(current_app._get_current_object())
        flash("Sent a product reminder to the General topic. Open your group to see it.")
    return redirect(url_for("web.admin_vault"))



@bp.get("/admin/vault")
@admin_required
def admin_vault():
    chat = setting("tgv_chat", "")
    prog = {"total": 0, "ok": 0, "pending": 0}
    if chat:
        _vault_table()
        prog["total"] = db().execute("SELECT COUNT(*) FROM products WHERE active=1").fetchone()[0]
        prog["pending"] = len([1 for p, r in vault_pending() if p["active"]])
        prog["ok"] = max(prog["total"] - prog["pending"], 0)
    return admin_page("Telegram vault", """<p><a href="{{ url_for('web.admin_share') }}">‹ Back</a></p><h2>📦 Telegram product vault</h2>
<div class="card" style="padding:14px;margin-bottom:12px">
<p style="margin:0 0 6px">Every product gets its own <b>topic</b> (like a folder) in a Telegram group: all its pictures, its prices, description and Product ID. If the app or Railway is ever offline, you can still open Telegram and find any product.</p>
{% if chat %}<p style="margin:6px 0"><b>Connected.</b> In Telegram: <b>{{ prog.ok }}</b> of <b>{{ prog.total }}</b> products{% if busy %} · <b>sending {{ busy }}…</b>{% endif %}</p>
{% if last %}<p class="small mut" style="margin:0 0 6px">Last full update: {{ last }}</p>{% endif %}
{% if err %}<p class="small" style="color:#c0392b;margin:0 0 6px">Problem: {{ err }}</p>{% endif %}
<form method="post" action="{{ url_for('web.admin_vault_now') }}" style="margin-bottom:8px"><input type="hidden" name="csrf" value="{{ csrf }}"><button class="btn gold sm">📤 Send all now</button></form>
<form method="post" action="{{ url_for('web.admin_vault_settings') }}"><input type="hidden" name="csrf" value="{{ csrf }}">
<label class="l"><input type="checkbox" name="on" value="1" {{ 'checked' if on }}> Keep it updated by itself (new, changed, sold out, restocked, removed)</label>
<label class="l"><input type="checkbox" name="rem_on" value="1" {{ 'checked' if rem_on }}> Send "Product for today" to the General topic, with a button that opens that product</label>
{% for i in range(3) %}<label class="l">Time {{ i + 1 }}{{ '' if i == 0 else ' (optional)' }} (Nigeria time)</label><input type="time" name="r{{ i }}" value="{{ rtms[i] if i < rtms|length else '' }}">{% endfor %}
<label class="l">Ready captions in each topic (for the WhatsApp group, new, no link; 0 = none)</label><input type="number" name="caps" min="0" max="10" value="{{ ncaps }}" style="width:90px">
<p><button class="btn alt sm">Save</button></p></form>
<form method="post" action="{{ url_for('web.admin_vault_remind') }}" style="margin:6px 0"><input type="hidden" name="csrf" value="{{ csrf }}"><button class="btn alt sm">🔔 Send today's product to General now</button></form>
<p class="small mut">The first send takes a while: Telegram allows about 20 messages a minute in a group, so a big shop needs time. It continues in the background and picks up where it stopped.</p>
{% else %}<p class="mut small" style="margin:6px 0">Not connected yet.</p>{% endif %}</div>
{% if chat %}<div class="card" style="padding:14px;margin-bottom:12px"><b>📿 Azkar</b>
<p class="small mut" style="margin:6px 0">Morning and evening azkar (Arabic and English, from Hisn al-Muslim, Sahih al-Bukhari and Sahih Muslim) with a business dua each time and the shop tag, posted by the app into an <b>Azkar</b> topic. A second topic, <b>Azkar Library</b>, keeps everything for you to copy or forward by hand if Railway is asleep.</p>
<ol class="small" style="margin:6px 0 8px 18px;padding:0"><li>Tap <b>Send the library</b> and read it in Telegram against your Hisnul Muslim.</li><li>When you are happy, tick the switch below and Save.</li></ol>
<form method="post" action="{{ url_for('web.admin_vault_azkar_library') }}" style="margin-bottom:8px"><input type="hidden" name="csrf" value="{{ csrf }}"><button class="btn gold sm">📚 Send the library</button></form>
<form method="post" action="{{ url_for('web.admin_vault_azkar') }}"><input type="hidden" name="csrf" value="{{ csrf }}">
<label class="l"><input type="checkbox" name="on" value="1" {{ 'checked' if az_on }}> Post the azkar by itself every day</label>
<label class="l">Morning azkar at (Nigeria time)</label><input type="time" name="m" value="{{ az_m }}">
<label class="l">Evening azkar at (Nigeria time)</label><input type="time" name="e" value="{{ az_e }}">
<p><button class="btn alt sm">Save</button></p></form>
<div style="display:flex;gap:8px;flex-wrap:wrap">
<form method="post" action="{{ url_for('web.admin_vault_azkar_now') }}"><input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="kind" value="morning"><button class="btn alt sm">🌅 Send morning now</button></form>
<form method="post" action="{{ url_for('web.admin_vault_azkar_now') }}"><input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="kind" value="evening"><button class="btn alt sm">🌙 Send evening now</button></form></div>
{% if az_last %}<p class="small mut" style="margin:8px 0 0">Last azkar posted: {{ az_last }}</p>{% endif %}{% if az_err %}<p class="small" style="color:#c0392b;margin:6px 0 0">Problem: {{ az_err }}</p>{% endif %}</div>{% endif %}
<div class="card" style="padding:14px"><b>{{ 'Change group' if chat else 'Connect your group' }}</b>
<ol class="small" style="margin:8px 0 8px 18px;padding:0">
<li>In Telegram create a <b>new group</b>, then open its name, tap <b>Edit</b> and turn on <b>Topics</b>.</li>
<li>Add your shop bot to the group and make it an <b>admin</b> with the rights <b>Manage topics</b> and <b>Delete messages</b>.</li>
<li>Make the group <b>Public</b> for a moment (Edit, Group type) and give it a name like @adfashionvault.</li>
<li>Type that name below and tap Connect. After it says connected you can set the group back to <b>Private</b>.</li></ol>
<form method="post" action="{{ url_for('web.admin_vault_connect') }}"><input type="hidden" name="csrf" value="{{ csrf }}">
<input name="target" placeholder="@groupname" required style="width:100%"><p><button class="btn gold sm">Connect</button></p></form></div>""",
                      chat=chat, prog=prog, busy=setting("tgv_busy", ""), last=setting("tgv_last", ""), err=setting("tgv_err", ""), on=setting("tgv_on", "1") == "1", ncaps=_v_ncaps(), rem_on=setting("tgv_rem_on", "1") == "1", rtms=_v_rem_times(),
                      az_on=setting("tga_on", "0") == "1", az_m=setting("tga_m", AZ_MORNING_DEFAULT), az_e=setting("tga_e", AZ_EVENING_DEFAULT),
                      az_last=setting("tga_last", ""), az_err=setting("tga_err", ""))


@bp.post("/admin/vault/connect")
@admin_required
def admin_vault_connect():
    cid, problem = _v_resolve(request.form.get("target", ""))
    if problem:
        flash("❌ " + problem)
        return redirect(url_for("web.admin_vault"))
    set_setting("tgv_chat", str(cid))
    set_setting("tgv_on", "1")
    set_setting("tgv_check", "0")
    set_setting("tgv_err", "")
    flash("✅ Connected. Sending the products now. You can set the group back to Private.")
    threading.Thread(target=vault_job, args=(current_app._get_current_object(),), daemon=True, name="vault").start()
    return redirect(url_for("web.admin_vault"))


@bp.post("/admin/vault/now")
@admin_required
def admin_vault_now():
    if _VAULT["run"]:
        flash("It is already sending. It will continue by itself.")
    else:
        set_setting("tgv_err", "")
        threading.Thread(target=vault_job, args=(current_app._get_current_object(),), daemon=True, name="vault").start()
        flash("Sending started in the background.")
    return redirect(url_for("web.admin_vault"))


@bp.post("/admin/vault/settings")
@admin_required
def admin_vault_settings():
    set_setting("tgv_on", "1" if request.form.get("on") else "0")
    try:
        set_setting("tgv_caps", str(max(0, min(10, int(request.form.get("caps", "5"))))))
    except ValueError:
        pass
    set_setting("tgv_rem_on", "1" if request.form.get("rem_on") else "0")
    tms = []
    for i in range(3):
        t = (request.form.get(f"r{i}", "") or "").strip()
        if re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t) and t not in tms:
            tms.append(t)
    set_setting("tgv_rem_times", ",".join(sorted(tms) or ["09:00"]))
    set_setting("tgv_rem_sent", "")
    flash("Saved.")
    return redirect(url_for("web.admin_vault"))



# ================================================================== Azkar: morning and evening azkar posted by the app into a topic, plus a library topic (plan B)
AZKAR_VERSION = "1"          # change when the texts change: the library topic is then refreshed
AZ_MORNING_DEFAULT, AZ_EVENING_DEFAULT = "07:00", "16:30"
AZ_LATE_HOURS = 3

# (title, arabic_morning, arabic_evening or None, english_morning, english_evening or None, count, source, when)  when: "both" | "morning" | "evening"
AZ_ITEMS = [
    ("Ayat al-Kursi",
     "اللَّهُ لَا إِلَٰهَ إِلَّا هُوَ الْحَيُّ الْقَيُّومُ ۚ لَا تَأْخُذُهُ سِنَةٌ وَلَا نَوْمٌ ۚ لَهُ مَا فِي السَّمَاوَاتِ وَمَا فِي الْأَرْضِ ۗ مَنْ ذَا الَّذِي يَشْفَعُ عِنْدَهُ إِلَّا بِإِذْنِهِ ۚ يَعْلَمُ مَا بَيْنَ أَيْدِيهِمْ وَمَا خَلْفَهُمْ ۖ وَلَا يُحِيطُونَ بِشَيْءٍ مِنْ عِلْمِهِ إِلَّا بِمَا شَاءَ ۚ وَسِعَ كُرْسِيُّهُ السَّمَاوَاتِ وَالْأَرْضَ ۖ وَلَا يَئُودُهُ حِفْظُهُمَا ۚ وَهُوَ الْعَلِيُّ الْعَظِيمُ",
     None,
     "Allah! There is no deity worthy of worship except Him, the Ever-Living, the Sustainer of all existence. Neither drowsiness nor sleep overtakes Him. To Him belongs whatever is in the heavens and whatever is on the earth. Who is it that can intercede with Him except by His permission? He knows what is before them and what is behind them, and they encompass nothing of His knowledge except what He wills. His Kursi extends over the heavens and the earth, and their preservation does not tire Him. And He is the Most High, the Most Great.",
     None, "Once", "Qur'an 2:255 · Hisn al-Muslim 75 (al-Hakim; an-Nasa'i)", "both"),
    ("Surah al-Ikhlas, al-Falaq and an-Nas",
     "قُلْ هُوَ اللَّهُ أَحَدٌ ۝ اللَّهُ الصَّمَدُ ۝ لَمْ يَلِدْ وَلَمْ يُولَدْ ۝ وَلَمْ يَكُنْ لَهُ كُفُوًا أَحَدٌ\n\nقُلْ أَعُوذُ بِرَبِّ الْفَلَقِ ۝ مِنْ شَرِّ مَا خَلَقَ ۝ وَمِنْ شَرِّ غَاسِقٍ إِذَا وَقَبَ ۝ وَمِنْ شَرِّ النَّفَّاثَاتِ فِي الْعُقَدِ ۝ وَمِنْ شَرِّ حَاسِدٍ إِذَا حَسَدَ\n\nقُلْ أَعُوذُ بِرَبِّ النَّاسِ ۝ مَلِكِ النَّاسِ ۝ إِلَٰهِ النَّاسِ ۝ مِنْ شَرِّ الْوَسْوَاسِ الْخَنَّاسِ ۝ الَّذِي يُوَسْوِسُ فِي صُدُورِ النَّاسِ ۝ مِنَ الْجِنَّةِ وَالنَّاسِ",
     None,
     "Say: He is Allah, the One. Allah, the Eternal Refuge. He neither begets nor is born, nor is there anyone comparable to Him.\nSay: I seek refuge in the Lord of daybreak, from the evil of what He has created, from the evil of the darkness when it settles, from the evil of those who blow on knots, and from the evil of an envier when he envies.\nSay: I seek refuge in the Lord of mankind, the King of mankind, the God of mankind, from the evil of the retreating whisperer, who whispers in the hearts of mankind, from among jinn and mankind.",
     None, "3 times each", "Qur'an 112, 113, 114 · Hisn al-Muslim 76 (Abu Dawud; at-Tirmidhi)", "both"),
    ("Dominion belongs to Allah", "أَصْبَحْنَا وَأَصْبَحَ الْمُلْكُ لِلَّهِ، وَالْحَمْدُ لِلَّهِ، لَا إِلَهَ إِلَّا اللَّهُ وَحْدَهُ لَا شَرِيكَ لَهُ، لَهُ الْمُلْكُ وَلَهُ الْحَمْدُ وَهُوَ عَلَى كُلِّ شَيْءٍ قَدِيرٌ، رَبِّ أَسْأَلُكَ خَيْرَ مَا فِي هَذَا الْيَوْمِ وَخَيْرَ مَا بَعْدَهُ، وَأَعُوذُ بِكَ مِنْ شَرِّ مَا فِي هَذَا الْيَوْمِ وَشَرِّ مَا بَعْدَهُ، رَبِّ أَعُوذُ بِكَ مِنَ الْكَسَلِ وَسُوءِ الْكِبَرِ، رَبِّ أَعُوذُ بِكَ مِنْ عَذَابٍ فِي النَّارِ وَعَذَابٍ فِي الْقَبْرِ",
     "أَمْسَيْنَا وَأَمْسَى الْمُلْكُ لِلَّهِ، وَالْحَمْدُ لِلَّهِ، لَا إِلَهَ إِلَّا اللَّهُ وَحْدَهُ لَا شَرِيكَ لَهُ، لَهُ الْمُلْكُ وَلَهُ الْحَمْدُ وَهُوَ عَلَى كُلِّ شَيْءٍ قَدِيرٌ، رَبِّ أَسْأَلُكَ خَيْرَ مَا فِي هَذِهِ اللَّيْلَةِ وَخَيْرَ مَا بَعْدَهَا، وَأَعُوذُ بِكَ مِنْ شَرِّ مَا فِي هَذِهِ اللَّيْلَةِ وَشَرِّ مَا بَعْدَهَا، رَبِّ أَعُوذُ بِكَ مِنَ الْكَسَلِ وَسُوءِ الْكِبَرِ، رَبِّ أَعُوذُ بِكَ مِنْ عَذَابٍ فِي النَّارِ وَعَذَابٍ فِي الْقَبْرِ",
     "We have reached the morning and the dominion belongs to Allah; all praise is for Allah. None has the right to be worshipped but Allah alone, without partner. His is the dominion and His is the praise, and He is over all things capable. My Lord, I ask You for the good of this day and the good of what follows it, and I seek refuge in You from the evil of this day and the evil of what follows it. My Lord, I seek refuge in You from laziness and the evils of old age. My Lord, I seek refuge in You from the punishment of the Fire and the punishment of the grave.",
     "We have reached the evening and the dominion belongs to Allah; all praise is for Allah. None has the right to be worshipped but Allah alone, without partner. His is the dominion and His is the praise, and He is over all things capable. My Lord, I ask You for the good of this night and the good of what follows it, and I seek refuge in You from the evil of this night and the evil of what follows it. My Lord, I seek refuge in You from laziness and the evils of old age. My Lord, I seek refuge in You from the punishment of the Fire and the punishment of the grave.",
     "Once", "Hisn al-Muslim 77 · Sahih Muslim 4/2088", "both"),
    ("By You we live and die", "اللَّهُمَّ بِكَ أَصْبَحْنَا، وَبِكَ أَمْسَيْنَا، وَبِكَ نَحْيَا، وَبِكَ نَمُوتُ، وَإِلَيْكَ النُّشُورُ",
     "اللَّهُمَّ بِكَ أَمْسَيْنَا، وَبِكَ أَصْبَحْنَا، وَبِكَ نَحْيَا، وَبِكَ نَمُوتُ، وَإِلَيْكَ الْمَصِيرُ",
     "O Allah, by You we have reached the morning, by You we reach the evening, by You we live and by You we die, and to You is the resurrection.",
     "O Allah, by You we have reached the evening, by You we reach the morning, by You we live and by You we die, and to You is the final return.",
     "Once", "Hisn al-Muslim 78 · at-Tirmidhi 5/466", "both"),
    ("Sayyid al-Istighfar (the master of seeking forgiveness)", "اللَّهُمَّ أَنْتَ رَبِّي لَا إِلَهَ إِلَّا أَنْتَ، خَلَقْتَنِي وَأَنَا عَبْدُكَ، وَأَنَا عَلَى عَهْدِكَ وَوَعْدِكَ مَا اسْتَطَعْتُ، أَعُوذُ بِكَ مِنْ شَرِّ مَا صَنَعْتُ، أَبُوءُ لَكَ بِنِعْمَتِكَ عَلَيَّ، وَأَبُوءُ بِذَنْبِي فَاغْفِرْ لِي، فَإِنَّهُ لَا يَغْفِرُ الذُّنُوبَ إِلَّا أَنْتَ",
     None,
     "O Allah, You are my Lord; none has the right to be worshipped but You. You created me and I am Your servant, and I keep Your covenant and promise as best I can. I seek refuge in You from the evil of what I have done. I acknowledge Your favour upon me and I acknowledge my sin, so forgive me, for none forgives sins but You.",
     None, "Once", "Hisn al-Muslim 79 · Sahih al-Bukhari 7/150", "both"),
    ("Calling Allah and His angels to witness", "اللَّهُمَّ إِنِّي أَصْبَحْتُ أُشْهِدُكَ، وَأُشْهِدُ حَمَلَةَ عَرْشِكَ، وَمَلَائِكَتَكَ، وَجَمِيعَ خَلْقِكَ، أَنَّكَ أَنْتَ اللَّهُ لَا إِلَهَ إِلَّا أَنْتَ وَحْدَكَ لَا شَرِيكَ لَكَ، وَأَنَّ مُحَمَّدًا عَبْدُكَ وَرَسُولُكَ",
     "اللَّهُمَّ إِنِّي أَمْسَيْتُ أُشْهِدُكَ، وَأُشْهِدُ حَمَلَةَ عَرْشِكَ، وَمَلَائِكَتَكَ، وَجَمِيعَ خَلْقِكَ، أَنَّكَ أَنْتَ اللَّهُ لَا إِلَهَ إِلَّا أَنْتَ وَحْدَكَ لَا شَرِيكَ لَكَ، وَأَنَّ مُحَمَّدًا عَبْدُكَ وَرَسُولُكَ",
     "O Allah, I have reached the morning calling You, the bearers of Your Throne, Your angels and all of Your creation to witness that You are Allah; none has the right to be worshipped but You alone, without partner, and that Muhammad is Your servant and Messenger.",
     "O Allah, I have reached the evening calling You, the bearers of Your Throne, Your angels and all of Your creation to witness that You are Allah; none has the right to be worshipped but You alone, without partner, and that Muhammad is Your servant and Messenger.",
     "4 times", "Abu Dawud 4/317 · Hisn al-Muslim", "both"),
    ("Well-being in body, hearing and sight", "اللَّهُمَّ عَافِنِي فِي بَدَنِي، اللَّهُمَّ عَافِنِي فِي سَمْعِي، اللَّهُمَّ عَافِنِي فِي بَصَرِي، لَا إِلَهَ إِلَّا أَنْتَ",
     None,
     "O Allah, grant me well-being in my body. O Allah, grant me well-being in my hearing. O Allah, grant me well-being in my sight. None has the right to be worshipped but You.",
     None, "3 times", "Abu Dawud 4/324 · Hisn al-Muslim", "both"),
    ("Refuge from disbelief and poverty", "اللَّهُمَّ إِنِّي أَعُوذُ بِكَ مِنَ الْكُفْرِ وَالْفَقْرِ، وَأَعُوذُ بِكَ مِنْ عَذَابِ الْقَبْرِ، لَا إِلَهَ إِلَّا أَنْتَ",
     None,
     "O Allah, I seek refuge in You from disbelief and poverty, and I seek refuge in You from the punishment of the grave. None has the right to be worshipped but You.",
     None, "3 times", "Abu Dawud 4/324 · Hisn al-Muslim", "both"),
    ("Allah is sufficient for me", "حَسْبِيَ اللَّهُ لَا إِلَهَ إِلَّا هُوَ عَلَيْهِ تَوَكَّلْتُ وَهُوَ رَبُّ الْعَرْشِ الْعَظِيمِ",
     None,
     "Allah is sufficient for me; none has the right to be worshipped but Him. In Him I place my trust, and He is the Lord of the Mighty Throne.",
     None, "7 times", "Abu Dawud 4/321 · Hisn al-Muslim", "both"),
    ("Nothing harms with His name", "بِسْمِ اللَّهِ الَّذِي لَا يَضُرُّ مَعَ اسْمِهِ شَيْءٌ فِي الْأَرْضِ وَلَا فِي السَّمَاءِ وَهُوَ السَّمِيعُ الْعَلِيمُ",
     None,
     "In the name of Allah, with whose name nothing on earth or in heaven can cause harm, and He is the All-Hearing, the All-Knowing.",
     None, "3 times", "Abu Dawud 4/323 · at-Tirmidhi 5/465", "both"),
    ("Pleased with Allah as my Lord", "رَضِيتُ بِاللَّهِ رَبًّا، وَبِالْإِسْلَامِ دِينًا، وَبِمُحَمَّدٍ صَلَّى اللَّهُ عَلَيْهِ وَسَلَّمَ نَبِيًّا",
     None,
     "I am pleased with Allah as my Lord, with Islam as my religion, and with Muhammad ﷺ as my Prophet.",
     None, "3 times", "Abu Dawud 4/318 · at-Tirmidhi 5/465 · Hisn al-Muslim", "both"),
    ("O Ever-Living, O Sustainer", "يَا حَيُّ يَا قَيُّومُ بِرَحْمَتِكَ أَسْتَغِيثُ، أَصْلِحْ لِي شَأْنِي كُلَّهُ، وَلَا تَكِلْنِي إِلَى نَفْسِي طَرْفَةَ عَيْنٍ",
     None,
     "O Ever-Living, O Sustainer, by Your mercy I seek help. Set right all my affairs, and do not leave me to myself even for the blink of an eye.",
     None, "Once", "al-Hakim 1/545 · Hisn al-Muslim", "both"),
    ("Dua for knowledge, good provision and accepted deeds", "اللَّهُمَّ إِنِّي أَسْأَلُكَ عِلْمًا نَافِعًا، وَرِزْقًا طَيِّبًا، وَعَمَلًا مُتَقَبَّلًا",
     None,
     "O Allah, I ask You for beneficial knowledge, good provision, and accepted deeds.",
     None, "Once (after Fajr)", "Ibn Majah 1/152 · Hisn al-Muslim", "morning"),
    ("Refuge in Allah's perfect words", "أَعُوذُ بِكَلِمَاتِ اللَّهِ التَّامَّاتِ مِنْ شَرِّ مَا خَلَقَ",
     None,
     "I seek refuge in the perfect words of Allah from the evil of what He has created.",
     None, "3 times", "Sahih Muslim 4/2081 · Hisn al-Muslim", "evening"),
    ("Glory and praise to Allah", "سُبْحَانَ اللَّهِ وَبِحَمْدِهِ",
     None, "Glory is to Allah and praise is to Him.", None, "100 times", "Sahih Muslim 4/2071 · Sahih al-Bukhari · Hisn al-Muslim", "both"),
    ("Tawhid", "لَا إِلَهَ إِلَّا اللَّهُ وَحْدَهُ لَا شَرِيكَ لَهُ، لَهُ الْمُلْكُ وَلَهُ الْحَمْدُ وَهُوَ عَلَى كُلِّ شَيْءٍ قَدِيرٌ",
     None,
     "None has the right to be worshipped but Allah alone, without partner. His is the dominion and His is the praise, and He is over all things capable.",
     None, "10 times (or at least once)", "Abu Dawud 4/319 · Ibn Majah · Hisn al-Muslim", "both"),
    ("Seeking forgiveness", "أَسْتَغْفِرُ اللَّهَ وَأَتُوبُ إِلَيْهِ",
     None, "I seek forgiveness from Allah and I turn to Him in repentance.", None, "100 times a day", "Sahih al-Bukhari · Sahih Muslim 4/2075", "both"),
]

# business and provision duas: one is posted with each session, in turn
AZ_BUSINESS = [
    ("Halal provision", "اللَّهُمَّ اكْفِنِي بِحَلَالِكَ عَنْ حَرَامِكَ، وَأَغْنِنِي بِفَضْلِكَ عَمَّنْ سِوَاكَ",
     "O Allah, suffice me with what You have made lawful so that I do not need what You have made unlawful, and make me independent of everyone besides You by Your favour.",
     "at-Tirmidhi 5/560 · Hisn al-Muslim"),
    ("Asking Allah for good", "رَبِّ إِنِّي لِمَا أَنزَلْتَ إِلَيَّ مِنْ خَيْرٍ فَقِيرٌ",
     "My Lord, truly I am in need of whatever good You send down to me.",
     "Qur'an 28:24"),
    ("Ease in every matter", "اللَّهُمَّ لَا سَهْلَ إِلَّا مَا جَعَلْتَهُ سَهْلًا، وَأَنْتَ تَجْعَلُ الْحَزْنَ إِذَا شِئْتَ سَهْلًا",
     "O Allah, nothing is easy except what You make easy, and You make the difficult easy if You wish.",
     "Ibn Hibban · Hisn al-Muslim"),
    ("Good in this world and the next", "رَبَّنَا آتِنَا فِي الدُّنْيَا حَسَنَةً وَفِي الْآخِرَةِ حَسَنَةً وَقِنَا عَذَابَ النَّارِ",
     "Our Lord, give us good in this world and good in the Hereafter, and protect us from the punishment of the Fire.",
     "Qur'an 2:201 · Sahih al-Bukhari · Sahih Muslim"),
    ("Refuge from worry, laziness and debt", "اللَّهُمَّ إِنِّي أَعُوذُ بِكَ مِنَ الْهَمِّ وَالْحَزَنِ، وَالْعَجْزِ وَالْكَسَلِ، وَالْبُخْلِ وَالْجُبْنِ، وَضَلَعِ الدَّيْنِ وَغَلَبَةِ الرِّجَالِ",
     "O Allah, I seek refuge in You from worry and grief, from weakness and laziness, from miserliness and cowardice, from the burden of debt and from being overpowered by men.",
     "Sahih al-Bukhari 7/158 · Hisn al-Muslim"),
]
assert all(len(_i) == 8 and _i[7] in ("both", "morning", "evening") for _i in AZ_ITEMS), "azkar list: every entry needs 8 fields"
assert all(len(_b) == 4 for _b in AZ_BUSINESS), "business duas: every entry needs 4 fields"
AZ_NOTE = "May Allah accept from us all. Texts are from Hisn al-Muslim, Sahih al-Bukhari and Sahih Muslim."


def _az_e(t):
    import html as _h
    return _h.escape(t or "")


def _az_item_block(it, kind):
    title, ar_m, ar_e, en_m, en_e, count, src, when = it
    ar = (ar_e if (kind == "evening" and ar_e) else ar_m)
    en = (en_e if (kind == "evening" and en_e) else en_m)
    return f"📿 <b>{_az_e(title)}</b>\n{_az_e(ar)}\n\n<i>{_az_e(en)}</i>\n\n🔁 {_az_e(count)}\n📖 {_az_e(src)}"


def _az_business_block(b):
    title, ar, en, src = b
    return f"💼 <b>Business dua: {_az_e(title)}</b>\n{_az_e(ar)}\n\n<i>{_az_e(en)}</i>\n\n📖 {_az_e(src)}"


def _az_pack(blocks, head="", tail=""):
    texts, cur = [], head
    for b in blocks:
        piece = ("\n\n" if cur else "") + b
        if len(cur) + len(piece) > 3700 and cur:
            texts.append(cur)
            cur, piece = "", b
        cur += piece
    if tail:
        cur += "\n\n" + tail
    texts.append(cur)
    return texts


def az_tag():
    return f"🛍️ {_az_e(APP_NAME)} · #ADFashion"


def az_session_texts(kind, business_index=None, with_tag=True):
    items = [it for it in AZ_ITEMS if it[7] in ("both", kind)]
    blocks = [_az_item_block(it, kind) for it in items]
    if business_index is not None:
        blocks.append(_az_business_block(AZ_BUSINESS[business_index % len(AZ_BUSINESS)]))
    head = ("🌅 <b>Morning Azkar · أَذْكَارُ الصَّبَاحِ</b>" if kind == "morning" else "🌙 <b>Evening Azkar · أَذْكَارُ الْمَسَاءِ</b>") + \
           "\n" + datetime.now(LAGOS).strftime("%A %d %B %Y")
    tail = "🤲 " + _az_e(AZ_NOTE) + ("\n" + az_tag() if with_tag else "")
    return _az_pack(blocks, head, tail)


def _az_thread(key, name, chat):
    t = setting(key, "")
    if t:
        return int(t)
    tid = _vcall("createForumTopic", chat_id=chat, name=name)["message_thread_id"]
    set_setting(key, str(tid))
    return tid


def _az_send(chat, key, name, texts):
    thread = _az_thread(key, name, chat)
    out = []
    for tx in texts:
        try:
            out.append(_vcall("sendMessage", chat_id=chat, message_thread_id=thread, text=tx, parse_mode="HTML")["message_id"])
        except RuntimeError as e:
            m = str(e).lower()
            if "thread not found" in m or "topic" in m and "deleted" in m:       # topic deleted by hand: make a new one
                set_setting(key, "")
                thread = _az_thread(key, name, chat)
                out.append(_vcall("sendMessage", chat_id=chat, message_thread_id=thread, text=tx, parse_mode="HTML")["message_id"])
            else:
                raise
    return out


def az_post(flask_app, kind):
    """Post the morning or evening azkar (own thread)."""
    def run():
        try:
            with flask_app.app_context():
                chat = setting("tgv_chat", "")
                if not chat:
                    return
                try:
                    deck = json.loads(setting("tga_bdeck", "[]") or "[]")
                except ValueError:
                    deck = []
                if not deck:
                    deck = list(range(len(AZ_BUSINESS)))
                    random.shuffle(deck)
                bi = deck.pop(0)
                set_setting("tga_bdeck", json.dumps(deck))
                _az_send(chat, "tga_thread", "📿 Azkar", az_session_texts(kind, bi))
                set_setting("tga_last", datetime.now(LAGOS).strftime("%d %b %H:%M") + (" morning" if kind == "morning" else " evening"))
                set_setting("tga_err", "")
                try:
                    push_admins("📿 " + ("Morning" if kind == "morning" else "Evening") + " azkar posted", "It is now in the Azkar topic of your group.", url="/admin/vault", tag="azkar")
                except Exception:
                    pass
        except Exception as e:
            try:
                with flask_app.app_context():
                    set_setting("tga_err", "Azkar: " + str(e)[:160])
            except Exception:
                pass
    threading.Thread(target=run, daemon=True, name="azkar").start()


def az_library_sync(chat, force=False):
    """The library topic (plan B): full morning set, full evening set and every business dua, to copy or forward by hand."""
    if not force and setting("tga_lib_ver", "") == AZKAR_VERSION and setting("tga_lib_thread", ""):
        return
    for mid in json.loads(setting("tga_lib_ids", "[]") or "[]"):
        try:
            _vcall("deleteMessage", chat_id=chat, message_id=mid)
        except RuntimeError:
            pass
    texts = ["📚 <b>AZKAR LIBRARY · plan B</b>\nIf Railway is asleep, open this topic, long-press a message, tap Forward and send it to the Azkar topic (or to your WhatsApp group). Morning set first, then evening set, then the business duas."]
    texts += az_session_texts("morning", None, with_tag=False)
    texts += az_session_texts("evening", None, with_tag=False)
    texts += _az_pack([_az_business_block(b) for b in AZ_BUSINESS], "💼 <b>Business and provision duas</b>", az_tag())
    ids = _az_send(chat, "tga_lib_thread", "📚 Azkar Library (plan B)", texts)
    set_setting("tga_lib_ids", json.dumps(ids))
    set_setting("tga_lib_ver", AZKAR_VERSION)


def az_library_job(flask_app, force=False):
    def run():
        try:
            with flask_app.app_context():
                chat = setting("tgv_chat", "")
                if chat:
                    az_library_sync(chat, force)
                    set_setting("tga_err", "")
        except Exception as e:
            try:
                with flask_app.app_context():
                    set_setting("tga_err", "Library: " + str(e)[:160])
            except Exception:
                pass
    threading.Thread(target=run, daemon=True, name="azkar-lib").start()


def azkar_tick(flask_app, now=None):
    try:
        if setting("tga_on", "0") != "1" or not setting("tgv_chat", ""):
            return
        now = now or datetime.now(LAGOS)
        day = now.strftime("%Y-%m-%d")
        try:
            sent = json.loads(setting("tga_sent", "{}") or "{}")
        except ValueError:
            sent = {}
        if sent.get("day") != day:
            sent = {"day": day, "k": []}
        for kind, key, dflt in (("morning", "tga_m", AZ_MORNING_DEFAULT), ("evening", "tga_e", AZ_EVENING_DEFAULT)):
            tm = setting(key, dflt) or dflt
            if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", tm):
                tm = dflt
            hh, mm = tm.split(":")
            due = now.replace(hour=int(hh), minute=int(mm), second=0, microsecond=0)
            if now < due or (now - due).total_seconds() > AZ_LATE_HOURS * 3600 or kind in sent["k"]:
                continue
            sent["k"].append(kind)
            set_setting("tga_sent", json.dumps(sent))
            az_post(flask_app, kind)
            break
    except Exception:
        pass


@bp.post("/admin/vault/azkar")
@admin_required
def admin_vault_azkar():
    f = request.form
    set_setting("tga_on", "1" if f.get("on") else "0")
    for key, name, dflt in (("tga_m", "m", AZ_MORNING_DEFAULT), ("tga_e", "e", AZ_EVENING_DEFAULT)):
        t = (f.get(name, "") or "").strip()
        set_setting(key, t if re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t) else dflt)
    set_setting("tga_sent", "")
    flash("Saved. " + ("Azkar will be posted by itself." if f.get("on") else "Automatic azkar is off."))
    return redirect(url_for("web.admin_vault"))


@bp.post("/admin/vault/azkar/now")
@admin_required
def admin_vault_azkar_now():
    if not setting("tgv_chat", ""):
        flash("Connect the group first.")
    else:
        kind = "evening" if request.form.get("kind") == "evening" else "morning"
        az_post(current_app._get_current_object(), kind)
        flash(f"Sending the {kind} azkar now. Open the Azkar topic in your group.")
    return redirect(url_for("web.admin_vault"))


@bp.post("/admin/vault/azkar/library")
@admin_required
def admin_vault_azkar_library():
    if not setting("tgv_chat", ""):
        flash("Connect the group first.")
    else:
        az_library_job(current_app._get_current_object(), force=True)
        flash("Sending the Azkar Library topic. Read it in your group, check it against your Hisnul Muslim, then switch the automatic azkar on.")
    return redirect(url_for("web.admin_vault"))



# ================================================================== offline mode: the whole shop saved on the customer's phone
_OFF_CACHE = {"t": 0.0, "data": None}


def _sig(*parts):
    return hashlib.sha1(repr(parts).encode("utf-8", "replace")).hexdigest()[:12]


def offline_manifest_data():
    """What a registered customer's phone should keep: every page, with a fingerprint per page, and every picture."""
    now = time.time()
    if _OFF_CACHE["data"] is not None and now - _OFF_CACHE["t"] < 60:
        return _OFF_CACHE["data"]
    d = db()
    colors = d.execute("SELECT * FROM color_options WHERE active=1 ORDER BY id").fetchall()
    colors_sig = _sig([tuple(r) for r in colors])
    rows = d.execute("SELECT * FROM products WHERE active=1 ORDER BY name").fetchall()
    pages, first_imgs, other_imgs, psigs = [], [], [], []
    for r in rows:
        ph = product_photos(r["id"])
        fp = fabric_prices(r["id"])
        s = _sig(tuple(r), [(x["file_id"], x["label"], x["sold_out"]) for x in ph], sorted(fp.items()), colors_sig)
        psigs.append(s)
        pages.append({"u": f"/p/{r['id']}", "h": s})
        for i, x in enumerate(ph):
            (first_imgs if i == 0 else other_imgs).append(f"/img/{x['file_id']}")
    pk = d.execute("SELECT * FROM packages WHERE active=1 ORDER BY grp, name").fetchall()
    pk_ids = [r["id"] for r in pk]
    pk_items = d.execute("SELECT package_id,product_id,qty,category,position FROM package_items ORDER BY id").fetchall()
    g = _sig(psigs, [tuple(r) for r in pk], [tuple(r) for r in pk_items], sorted(cats().items()), colors_sig)
    lists = ["/", "/shop", "/new", "/packages"]
    for c in cats():
        lists.append("/shop?c=" + urllib.parse.quote(c))
        for k, _lab in (CFG.get("SUBCATEGORIES", {}).get(c, []) or []):
            lists.append("/shop?c=" + urllib.parse.quote(c) + "&s=" + urllib.parse.quote(k))
    pages = [{"u": u, "h": g} for u in lists] + pages + [{"u": f"/package/{i}", "h": g} for i in pk_ids]
    swatches = [f"/img/{r['photo_file_id']}" for r in colors if r["photo_file_id"]]
    imgs, seen = [], set()
    for u in swatches + first_imgs + [f"/package/{i}/cover.jpg" for i in pk_ids] + other_imgs:
        if u not in seen:
            seen.add(u)
            imgs.append(u)
    data = {"rev": g, "pages": pages, "images": imgs, "phone": CFG.get("PHONE1", ""),
            "static": ["/offline", "/offline.js", "/brand/logo", "/brand/flyer", "/icon-192.png", "/manifest.webmanifest"]}
    _OFF_CACHE.update(t=now, data=data)
    return data


@bp.get("/offline/manifest.json")
def offline_manifest():
    if not current_user():
        abort(401)
    return Response(json.dumps(offline_manifest_data()), mimetype="application/json", headers={"Cache-Control": "no-store"})


@bp.get("/offline")
def offline_page():
    return page("Offline", """
<div class="card" style="padding:24px;text-align:center"><div style="font-size:38px">📴</div>
<h2 style="margin:8px 0">You are offline</h2>
<p class="mut">This page needs the internet. You can still browse the saved shop, and you can order by phone.</p>
<p><a class="btn gold" href="/shop">Browse the shop</a> <a class="btn alt" href="/">Home</a></p>
<p><a class="btn" href="tel:{{ cfg.PHONE1 }}">📞 Call us</a></p></div>""")


@bp.get("/offline.js")
def offline_js():
    return Response(OFFLINE_JS, mimetype="application/javascript", headers={"Cache-Control": "no-cache"})


OFFLINE_JS = r"""
(function(){
'use strict';
function meta(n){var m=document.querySelector('meta[name="'+n+'"]');return m?m.getAttribute('content')||'':'';}
function ls(k,v){try{if(v===undefined)return localStorage.getItem(k);if(v===null)localStorage.removeItem(k);else localStorage.setItem(k,v);}catch(e){}return null;}
var user=meta('ad-user'),phone=meta('ad-phone')||ls('ad_phone')||'';
if(phone)ls('ad_phone',phone);
function offline(){return window.__OFFLINE===1||navigator.onLine===false;}
function el(h){var d=document.createElement('div');d.innerHTML=h;return d.firstChild;}
function dateText(ts){if(!ts)return '';try{return new Date(+ts).toLocaleString([], {day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'});}catch(e){return '';}}
function smsLink(body){return 'sms:'+phone+(/iPhone|iPad|iPod/.test(navigator.userAgent)?'&':'?')+'body='+encodeURIComponent(body);}
function sig(){return '\n\n'+(ls('ad_user')||user||'')+'\n(Sent from the AD FASHION app)';}

/* ---------- offline mode ---------- */
var done=false;
function goOffline(){
  if(done)return;done=true;
  var at=dateText(ls('ad_at'));
  var bar=el('<div id="offbar" style="position:sticky;top:0;z-index:99999;background:#fff4d6;color:#5c4300;padding:9px 12px;font:600 13px/1.35 system-ui,sans-serif;text-align:center;border-bottom:1px solid #e8d49a">📴 No connection. You are seeing the saved shop'+(at?' (prices as of '+at+')':'')+'. To order, call or text us.'+(phone?' <a href="tel:'+phone+'" style="display:inline-block;margin-left:6px;padding:4px 10px;border-radius:14px;background:#111;color:#e6c36b;text-decoration:none">📞 Call</a>':'')+'</div>');
  document.body.insertBefore(bar,document.body.firstChild);
  document.querySelectorAll('a[href*="wa.me"]').forEach(function(a){if(phone){a.setAttribute('href','tel:'+phone);a.textContent='📞 Call us';}});
  document.querySelectorAll('form').forEach(function(f){
    if((f.getAttribute('method')||'get').toLowerCase()==='post'){f.addEventListener('submit',function(e){e.preventDefault();alert('You are offline. Please call us to order.');});}
  });
  var addp=document.querySelector('form[action*="/cart/add"]'),addk=document.querySelector('form[action*="/package/"][action$="/add"]');
  if(addp)productOrder(addp,false);else if(addk)productOrder(addk,true);
  searchFilter();
  window.addEventListener('online',function(){var b=document.getElementById('offbar');if(b){b.innerHTML='✅ Back online. <a href="" onclick="location.reload();return false" style="color:#111;text-decoration:underline">Tap to refresh</a>';b.style.background='#dff3e4';}});
}
function labelOf(inp){var l=inp.closest('label');return l?(l.querySelector('b')?l.querySelector('b').textContent:l.textContent).replace(/\s+/g,' ').trim():inp.value;}
function productOrder(form,isPkg){
  var head=document.querySelector('h1')||document.querySelector('h2');
  var name=head?head.textContent.trim():document.title;
  var pidEl=form.querySelector('input[name=pid]');
  var pidMatch=location.pathname.match(/\/(?:p|package)\/([^\/]+)/);
  var pid=pidEl?pidEl.value:(pidMatch?pidMatch[1]:'');
  form.querySelectorAll('button').forEach(function(b){if(!b.closest('.qty'))b.style.display='none';});
  function body(){
    var L=['Hello AD FASHION, I want to order:',name+' (ID: '+pid+')'];
    form.querySelectorAll('input[type=radio]:checked').forEach(function(r){
      if(r.name==='fabric')L.push('Fabric: '+labelOf(r));
      else if(r.name==='color')L.push('Colour: #'+r.value);
      else L.push(labelOf(r));
    });
    form.querySelectorAll('select').forEach(function(s){if(s.selectedIndex>=0)L.push(s.options[s.selectedIndex].text.trim());});
    var q=form.querySelector('input[name=qty]');if(q&&q.value)L.push('Quantity: '+q.value);
    var pr=document.getElementById('price');if(pr)L.push('Price shown: '+pr.textContent.trim().split('  ')[0]);
    return L.join('\n')+sig();
  }
  var box=el('<div style="margin-top:16px"><p style="margin:0 0 8px;font-weight:700">Order by phone</p><div style="display:flex;gap:8px;flex-wrap:wrap"><a id="ocall" class="btn gold grow" style="text-align:center;text-decoration:none" href="tel:'+phone+'">📞 Call to order</a><a id="osms" class="btn grow" style="text-align:center;text-decoration:none" href="#">💬 Text to order</a></div><p class="mut small" style="margin:8px 0 0">The text already contains the product name, number and your choices.</p></div>');
  form.appendChild(box);
  var sa=box.querySelector('#osms');function upd(){sa.setAttribute('href',smsLink(body()));}upd();form.addEventListener('change',upd);form.addEventListener('input',upd);sa.addEventListener('click',upd);
}
function searchFilter(){
  var f=document.querySelector('form[method=get] input[name=q]');if(!f)return;
  var form=f.closest('form');
  form.addEventListener('submit',function(e){e.preventDefault();var q=f.value.trim().toLowerCase();
    document.querySelectorAll('.grid .pc').forEach(function(c){c.style.display=(!q||c.textContent.toLowerCase().indexOf(q)>-1)?'':'none';});});
}

/* ---------- saving the shop on the phone ---------- */
var toast=null;
function showToast(t,keep){if(!toast){toast=el('<div style="position:fixed;left:12px;right:12px;bottom:76px;z-index:99998;background:#111;color:#e6c36b;padding:10px 14px;border-radius:12px;font:600 13px/1.3 system-ui,sans-serif;text-align:center;box-shadow:0 4px 18px #0006"></div>');document.body.appendChild(toast);}
  toast.textContent=t;if(!keep)setTimeout(function(){if(toast){toast.remove();toast=null;}},3000);}
function status(){
  var s=document.getElementById('offstat');if(!s)return;
  var st=ls('ad_state'),at=dateText(ls('ad_at'));
  var txt=st==='ok'?'✅ The whole shop is saved on this phone. Last updated '+at+'.':(st==='partial'?'⚠️ Part of the shop is saved. Tap Update to finish.':'Not saved yet. Connect to the internet and tap Update.');
  s.innerHTML='<b>📴 Offline mode</b><p class="mut small" style="margin:6px 0">'+txt+' You can browse everything without internet. To order offline, you call or text.</p><button class="btn alt sm" id="offupd">Update now</button>';
  document.getElementById('offupd').onclick=function(){ls('ad_checked','0');ls('ad_state',null);check(true);};
}
function check(force){
  if(!user||offline()||!('serviceWorker' in navigator))return;
  navigator.serviceWorker.ready.then(function(reg){
    var last=+ls('ad_checked')||0;
    if(!force&&Date.now()-last<20*60*1000&&ls('ad_state')==='ok')return;
    return fetch('/offline/manifest.json',{credentials:'same-origin',cache:'no-store'}).then(function(r){if(!r.ok||r.redirected)throw 0;return r.json();}).then(function(m){
      ls('ad_checked',String(Date.now()));if(m.phone){phone=m.phone;ls('ad_phone',m.phone);}
      if(!force&&ls('ad_rev')===m.rev&&ls('ad_state')==='ok')return;
      try{if(navigator.storage&&navigator.storage.persist)navigator.storage.persist();}catch(e){}
      var sw=reg.active||navigator.serviceWorker.controller;if(sw){showToast('Saving the shop for offline use…',true);sw.postMessage({type:'sync',manifest:m});}
    });
  }).catch(function(){});
}
if('serviceWorker' in navigator){
  navigator.serviceWorker.addEventListener('message',function(e){
    var d=e.data||{};
    if(d.type==='progress'&&d.total){showToast('Saving the shop for offline use… '+Math.round(100*d.done/d.total)+'%',true);}
    if(d.type==='done'){
      if(d.login){showToast('Please log in again to save the shop for offline use.');ls('ad_state',null);}
      else{ls('ad_state',(d.failed||d.full)?'partial':'ok');ls('ad_at',String(d.at));if(!d.failed&&!d.full)ls('ad_rev',(d.rev||''));
        showToast(d.full?'Phone storage is nearly full. Part of the shop was saved.':(d.failed?'Part of the shop was saved. It will finish next time.':'✅ The shop is saved for offline use.'));}
      status();
    }
  });
}
function start(){
  if(offline()){goOffline();return;}
  window.addEventListener('offline',goOffline);
  if(!user){                                   /* logged out: forget what was saved for the last customer */
    if(ls('ad_user')||ls('ad_rev')){try{caches.delete('ad-pages-v1');caches.delete('ad-meta-v1');}catch(e){}['ad_user','ad_rev','ad_state','ad_at','ad_checked'].forEach(function(k){ls(k,null);});}
    return;
  }
  ls('ad_user',user);status();setTimeout(function(){check(false);},1800);
}
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',start);else start();
})();
"""


# ================================================================== posting host: a second host does ALL the posting, Railway stays the shop
# Railway (shop) wakes the posting host every 10 minutes, sends it the shop data when something changed, and takes back
# what it posted. The posting host runs poster.py with the secret POSTER_KEY; it never serves customers.
POSTER_KEY_ENV = os.environ.get("POSTER_KEY", "").strip()
PW_ID_BASE = 1_000_000_000                       # rows made on the posting host have ids from here up, so they never clash with Railway's
PW_STATE_RE = re.compile(r"^(auto_(done_|ts_|try|part_|deck|last|err)|sn_sent$|ins_|gen_pending)")
PW_TABLES = ("share_jobs", "social_posts")
PW_EVERY = 600                                   # seconds between wake-ups
_PW_FAILS = [0, 0.0]


def poster_mode():
    return bool(POSTER_KEY_ENV)


def _pw_key_ok(key):
    now = time.time()
    if not POSTER_KEY_ENV or not key or (_PW_FAILS[0] >= 5 and now - _PW_FAILS[1] < 900):
        return False
    if secrets.compare_digest(hashlib.sha256(key.encode()).hexdigest(), hashlib.sha256(POSTER_KEY_ENV.encode()).hexdigest()):
        _PW_FAILS[0] = 0
        return True
    _PW_FAILS[0] = _PW_FAILS[0] + 1 if now - _PW_FAILS[1] < 900 else 1
    _PW_FAILS[1] = now
    return False


def _pw_state_settings(con):
    return {k: v for k, v in con.execute("SELECT key,value FROM settings").fetchall() if PW_STATE_RE.match(k)}


def _pw_rows_dump(con):
    out = {}
    for t in PW_TABLES:
        q = f"SELECT * FROM {t} WHERE id>={PW_ID_BASE}"
        if t == "social_posts":
            q += " OR created_at >= datetime('now','-3 days')"
        q += " ORDER BY id DESC LIMIT 400"
        cur = con.execute(q)
        out[t] = {"cols": [c[0] for c in cur.description], "rows": [list(r) for r in cur.fetchall()]}
    return out


def _pw_fix_seq(con):
    if not poster_mode():
        return
    for t in PW_TABLES:
        v = max(con.execute(f"SELECT COALESCE(MAX(id),0) FROM {t}").fetchone()[0], PW_ID_BASE)
        if con.execute("UPDATE sqlite_sequence SET seq=? WHERE name=?", (v, t)).rowcount == 0:
            con.execute("INSERT INTO sqlite_sequence(name,seq) VALUES(?,?)", (t, v))


def _pw_rows_apply(con, payload):
    for t, d in (payload or {}).items():
        if t not in PW_TABLES or not isinstance(d, dict):
            continue
        have = {r[1] for r in con.execute(f"PRAGMA table_info({t})")}
        cols = [c for c in d.get("cols", []) if c in have]
        if "id" not in cols:
            continue
        idx = [d["cols"].index(c) for c in cols]
        sql = f"INSERT OR REPLACE INTO {t}({','.join(cols)}) VALUES({','.join('?' * len(cols))})"
        for r in d.get("rows", []):
            con.execute(sql, [r[i] for i in idx])
    _pw_fix_seq(con)


@bp.post("/poster/ping")
def poster_ping():
    """Railway wakes this host and takes back what it posted."""
    if not _pw_key_ok(request.form.get("key", "")):
        return Response("Not allowed.", status=403, mimetype="text/plain")
    set_setting("pw_self", request.host_url.rstrip("/"))                  # this host learns its own public address from Railway's call
    con = sqlite3.connect(CFG["DB"], timeout=30)
    try:
        info = {"ok": 1, "state": _pw_state_settings(con), "rows": _pw_rows_dump(con),
                "products": con.execute("SELECT COUNT(*) FROM products").fetchone()[0],
                "synced_at": (con.execute("SELECT value FROM settings WHERE key='pw_synced_at'").fetchone() or [""])[0],
                "diag": {"beat": (con.execute("SELECT value FROM settings WHERE key='auto_beat'").fetchone() or ["0"])[0],
                         "now": f"{datetime.now(LAGOS):%d %b %H:%M}",
                         "tries": con.execute("SELECT COUNT(*) FROM settings WHERE key LIKE 'auto_try%'").fetchone()[0],
                         "photo_on": (con.execute("SELECT value FROM settings WHERE key='auto_photo_on'").fetchone() or ["1"])[0]}}
    finally:
        con.close()
    return Response(json.dumps(info), mimetype="application/json", headers={"Cache-Control": "no-store"})


@bp.post("/poster/sync")
def poster_sync():
    """Railway sends the shop data (products, pictures, settings, Facebook/Instagram login). What this host posted is kept."""
    if not _pw_key_ok(request.form.get("key", "")):
        return Response("Not allowed.", status=403, mimetype="text/plain")
    f = request.files.get("file")
    ok, msg = _restore_blob(f.read() if f else b"")
    if not ok:
        return Response(msg, status=400, mimetype="text/plain")
    set_setting("pw_synced_at", str(int(time.time())))
    return Response("ok", mimetype="text/plain")


@bp.before_app_request
def _poster_block():
    """The posting host never serves the shop."""
    if poster_mode() and request.endpoint not in ("web.poster_ping", "web.poster_sync", "web.health", "web.robots", "web.pubimg", "web.pubvid", "web.pubpkg"):
        return Response("AD FASHION posting host. Nothing to see here.", status=200, mimetype="text/plain")


# ---- Railway side
def pw_delegated():
    return (not poster_mode()) and setting("pw_on", "0") == "1" and setting("pw_addr", "").startswith("https://") and bool(setting("pw_key", ""))


def pw_healthy():
    now = time.time()
    return (now - (to_float(setting("pw_ok_at", "0")) or 0) < 25 * 60) and (now - (to_float(setting("pw_sync_at", "0")) or 0) < 8 * 3600)


def pw_active():
    """True when the posting host is doing the posting (Railway then stays quiet)."""
    if not pw_delegated():
        return False
    return pw_healthy() if setting("pw_fallback", "1") == "1" else True


def _pw_fingerprint():
    """Changes whenever something the posting host needs changed (products, pictures, prices, settings, logins)."""
    d = db()
    cfg = [(k, v) for k, v in d.execute("SELECT key,value FROM settings ORDER BY key").fetchall()
           if not PW_STATE_RE.match(k) and not _is_host_key(k) and k != "auto_beat" and not k.startswith(("wa_", "tgv_", "tga_"))]
    parts = [cfg]
    for t in ("products", "product_photos", "color_options", "product_fabric_prices", "packages", "package_items", "custom_fabrics", "fabric_names"):
        try:
            parts.append([tuple(r) for r in d.execute(f"SELECT * FROM {t}").fetchall()])
        except Exception:
            parts.append([])
    return _sig(*parts)


def _pw_call(path, blob=None, timeout=100):
    addr, key = setting("pw_addr", "").rstrip("/"), setting("pw_key", "")
    if blob is None:
        return urllib.request.urlopen(urllib.request.Request(addr + path, data=urllib.parse.urlencode({"key": key}).encode(), method="POST"), timeout=timeout).read()
    return _post_multipart(addr + path, {"key": key}, "copy.db.gz", blob, timeout=timeout)


def _pw_apply_state(info):
    c = sqlite3.connect(CFG["DB"], timeout=30)
    try:
        for k, v in (info.get("state") or {}).items():
            if PW_STATE_RE.match(k):
                c.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (k, str(v)))
        _pw_rows_apply(c, info.get("rows"))
        c.commit()
    finally:
        c.close()


def pw_cycle(force=False):
    """Wake the posting host, take back what it posted, send the shop data if it changed. Returns (ok, message)."""
    try:
        raw = None
        for attempt in (1, 2):                                               # the first try may only wake it up
            try:
                raw = _pw_call("/poster/ping", timeout=100)
                break
            except urllib.error.HTTPError:
                raise
            except Exception:
                if attempt == 2:
                    raise
                time.sleep(5)
        info = json.loads(raw)
        _pw_apply_state(info)
        try:
            set_setting("pw_diag", json.dumps({"at": int(time.time()), **(info.get("diag") or {})}))
        except Exception:
            pass
        set_setting("pw_ok_at", str(int(time.time())))
        fp = _pw_fingerprint()
        age = time.time() - (to_float(setting("pw_sync_at", "0")) or 0)
        if force or not info.get("products") or fp != setting("pw_fp", "") or age > 6 * 3600:
            gz = _backup_make()
            try:
                with open(gz, "rb") as fh:
                    blob = fh.read()
            finally:
                try:
                    os.remove(gz)
                except OSError:
                    pass
            _pw_call("/poster/sync", blob=blob, timeout=180)
            set_setting("pw_fp", fp)
            set_setting("pw_sync_at", str(int(time.time())))
            set_setting("pw_err", "")
            return True, "The posting host is awake and now has your newest shop data."
        set_setting("pw_err", "")
        return True, "The posting host is awake and up to date."
    except urllib.error.HTTPError as e:
        msg = "The posting host refused: " + ("wrong key (POSTER_KEY)." if e.code == 403 else f"error {e.code}.")
    except Exception as e:
        msg = f"Could not reach the posting host: {str(e)[:120]}"
    set_setting("pw_err", msg)
    return False, msg


def _pw_background(flask_app):
    try:
        with flask_app.app_context():
            try:
                ok, msg = pw_cycle()
                if ok:
                    if setting("pw_down", "0") == "1":
                        set_setting("pw_down", "0")
                        push_admins("✅ Posting host is back", "Posting continues on the posting host.", url="/admin/poster", tag="poster")
                    set_setting("pw_fails", "0")
                else:
                    n = (to_int(setting("pw_fails", "0"), 0) or 0) + 1
                    set_setting("pw_fails", str(n))
                    if n >= 3 and setting("pw_down", "0") != "1":
                        set_setting("pw_down", "1")
                        fb = setting("pw_fallback", "1") == "1"
                        push_admins("⚠️ Posting host not answering",
                                    ("Railway is posting by itself until it answers. " if fb else "Posting is paused until it answers. ") + msg[:100], url="/admin/poster", tag="poster")
                today = datetime.now(LAGOS).strftime("%Y-%m-%d")
                if setting("sn_on", "0") == "1" and setting("sn_date", "") != today:
                    sn_today()                                                # today's Snapchat picture is chosen here, so every host agrees
            finally:
                try:
                    db().close()
                except Exception:
                    pass
    except Exception:
        pass


def poster_tick(flask_app):
    """Called by the clock on Railway: every 10 minutes wake the posting host."""
    try:
        if not pw_delegated():
            return
        last = to_float(setting("pw_try_at", "0")) or 0
        if time.time() - last < PW_EVERY:
            return
        set_setting("pw_try_at", str(time.time()))
        threading.Thread(target=_pw_background, args=(flask_app,), daemon=True, name="poster").start()
    except Exception:
        pass


def _pw_diag_view():
    try:
        d = json.loads(setting("pw_diag", "") or "{}")
    except ValueError:
        d = {}
    if not d:
        return None
    beat = to_int(d.get("beat", "0"), 0) or 0
    age = int(d.get("at", 0)) - beat if beat else None
    clock = "not started yet" if age is None else (f"running (last tick {age} s before the check)" if age < 120 else f"STOPPED or asleep (last tick {age // 60} min before the check)")
    return {"clock": clock, "now": d.get("now", "?"), "tries": d.get("tries", 0),
            "last": setting("auto_last", "") or "nothing yet", "err": setting("auto_err", "")}


@bp.get("/admin/poster")
@admin_required
def admin_poster():
    ago = lambda ts: (f"{int((time.time() - ts) / 60)} min ago" if ts else "never")
    ok_at, sync_at = to_float(setting("pw_ok_at", "0")) or 0, to_float(setting("pw_sync_at", "0")) or 0
    return admin_page("Posting host", """<p><a href="{{ url_for('web.admin_share') }}">‹ Back</a></p><h2>📡 Posting host</h2>
<p class="mut small">A second host (Render) does ALL the posting: Facebook, Instagram, Reels, Snapchat reminder and Best times. Railway stays the shop. Railway wakes the posting host every 10 minutes, sends it your newest shop data and takes back what it posted.</p>
<div class="card" style="padding:14px;margin-bottom:12px"><b>Status</b>
<p class="small" style="margin:6px 0">{% if active %}✅ The posting host is doing the posting. Railway is not posting.{% elif on %}⚠️ Switched on, but {{ 'Railway is posting by itself because the posting host is not answering.' if fb else 'posting is paused because the posting host is not answering.' }}{% else %}Switched off: Railway does the posting.{% endif %}</p>
<p class="small mut" style="margin:0">Last answer: {{ ok_ago }} · Last shop data sent: {{ sync_ago }}</p>
{% if err %}<p class="small" style="color:#b3261e;margin:6px 0 0">{{ err }}</p>{% endif %}
{% if dg %}<p class="small" style="margin:8px 0 0"><b>Posting host check</b><br>Its clock: {{ dg.clock }}<br>Its time now: {{ dg.now }} · Slots tried so far: {{ dg.tries }}<br>Last result: {{ dg.last }}{% if dg.err %}<br><span style="color:#b3261e">Last error: {{ dg.err }}</span>{% endif %}</p>{% endif %}
<form method="post" action="{{ url_for('web.admin_poster_now') }}" style="margin-top:10px"><input type="hidden" name="csrf" value="{{ csrf }}">
<button class="btn gold sm" name="a" value="wake">⚡ Wake and update now</button> <button class="btn alt sm" name="a" value="full">📦 Send everything again</button></form></div>
<div class="card" style="padding:14px;margin-bottom:12px"><b>Settings</b>
<form method="post" action="{{ url_for('web.admin_poster_save') }}"><input type="hidden" name="csrf" value="{{ csrf }}">
<label class="l">Posting host address</label><input name="addr" value="{{ addr }}" placeholder="https://your-name.onrender.com" autocapitalize="off">
<label class="l">Posting key {% if has_key %}<span class="mut">(saved, leave empty to keep)</span>{% endif %}</label><input name="key" placeholder="the POSTER_KEY you set on Render" autocapitalize="off">
<label class="l"><input type="checkbox" name="on" value="1" {{ 'checked' if on }}> Let the posting host do the posting</label>
<label class="l"><input type="checkbox" name="fb" value="1" {{ 'checked' if fb }}> If it stops answering, let Railway post by itself</label>
<p class="mut small">The safety option keeps your posts going if Koyeb is down, but it uses Railway's memory while that lasts. Turn it off if you prefer to pause posting instead.</p>
<p><button class="btn gold sm">Save</button></p></form></div>
<div class="card" style="padding:14px"><b>How to set up Koyeb (once)</b>
<ol class="small" style="margin:6px 0 0 18px;padding:0">
<li>On Koyeb, create a free Web Service from your GitHub repository (the same one as Railway) and put <b>poster.py</b> in it.</li>
<li>Run command: <b>python poster.py</b>. Port: <b>8000</b>.</li>
<li>Environment variables: <b>BOT_TOKEN</b> (the same), <b>POSTER_KEY</b> (a long secret you invent), <b>SITE_URL</b> (your Railway address), <b>PORT</b>=8000.</li>
<li>Deploy, copy the Koyeb address, paste it above with the same key, switch on, Save, then tap Wake and update now.</li></ol></div>""",
                      active=pw_active(), on=setting("pw_on", "0") == "1", fb=setting("pw_fallback", "1") == "1", addr=setting("pw_addr", ""),
                      has_key=bool(setting("pw_key", "")), err=setting("pw_err", ""), ok_ago=ago(ok_at), sync_ago=ago(sync_at), dg=_pw_diag_view())


@bp.post("/admin/poster/save")
@admin_required
def admin_poster_save():
    f = request.form
    addr = f.get("addr", "").strip().rstrip("/")[:200]
    if addr and not addr.startswith("https://"):
        flash("The address must start with https://")
        return redirect(url_for("web.admin_poster"))
    set_setting("pw_addr", addr)
    if f.get("key", "").strip():
        set_setting("pw_key", f["key"].strip()[:200])
    set_setting("pw_on", "1" if f.get("on") else "0")
    set_setting("pw_fallback", "1" if f.get("fb") else "0")
    set_setting("pw_fails", "0")
    set_setting("pw_down", "0")
    set_setting("pw_try_at", "0")
    flash("Saved." + (" Tap Wake and update now to connect." if f.get("on") else ""))
    return redirect(url_for("web.admin_poster"))


@bp.post("/admin/poster/now")
@admin_required
def admin_poster_now():
    if not setting("pw_addr", "") or not setting("pw_key", ""):
        flash("Set the address and the key first.")
        return redirect(url_for("web.admin_poster"))
    ok, msg = pw_cycle(force=request.form.get("a") == "full")
    flash(("✅ " if ok else "❌ ") + msg)
    return redirect(url_for("web.admin_poster"))

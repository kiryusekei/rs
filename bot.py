import asyncio
import html
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from dotenv import load_dotenv
from telegram import BotCommand
from telegram import InlineKeyboardButton as Btn
from telegram import InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

load_dotenv()

BOT_TOKEN = os.environ["BOT_TOKEN"]
SMSCODE_TOKEN = os.environ["SMSCODE_TOKEN"]
ADMIN_IDS = {int(x) for x in os.environ["ADMIN_IDS"].split(",") if x.strip()}
POLL_INTERVAL = int(os.getenv("POLL_INTERVAL", "20"))
DEFAULT_MIN = int(os.getenv("MIN_PRICE", "20000"))
DEFAULT_MAX = int(os.getenv("MAX_PRICE", "23000"))
COUNTRY_NAME = os.getenv("COUNTRY_NAME", "singapore").lower()
SERVICE_NAME = os.getenv("SERVICE_NAME", "any other")
TOPUP_URL = os.getenv("TOPUP_URL", "https://smscode.gg")
BASE_URL = "https://api.smscode.gg/v1"
STATE_FILE = Path(os.getenv("STATE_FILE", Path(__file__).parent / "state.json"))

SEP = "━━━━━━━━━━━━━━━━━━"
WIB = timezone(timedelta(hours=7))
QUOTA_PRESETS = (1, 3, 5, 10, 20)

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO
)
log = logging.getLogger("smscode-bot")


# ---------- Utils ----------
def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def rp(n: int) -> str:
    return "Rp" + f"{int(n):,}".replace(",", ".")


def esc(s) -> str:
    return html.escape(str(s if s is not None else "-"))


def onoff(on: bool) -> str:
    return "🟢 <b>ON</b>" if on else "🔴 <b>OFF</b>"


def now_wib() -> str:
    return datetime.now(WIB).strftime("%H:%M:%S")


# ---------- Persistent settings ----------
PERSIST = ("enabled", "min_price", "max_price", "autobuy", "autobuy_left", "autobuy_quota")


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}


def save_state(bd: dict):
    try:
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps({k: bd[k] for k in PERSIST}))
        tmp.replace(STATE_FILE)
    except OSError as e:
        log.warning("gagal simpan state: %s", e)


# ---------- API client ----------
class ApiError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class SmsCode:
    def __init__(self, token: str):
        self.http = httpx.AsyncClient(
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {token}"},
            timeout=20,
        )

    async def call(self, method, path, *, params=None, json=None, headers=None):
        r = await self.http.request(
            method, path, params=params, json=json, headers=headers
        )
        try:
            body = r.json()
        except ValueError:
            raise ApiError("BAD_RESPONSE", f"HTTP {r.status_code}")
        if not body.get("success"):
            err = body.get("error", {})
            raise ApiError(err.get("code", "ERROR"), err.get("message", ""))
        return body

    async def countries(self):
        return (await self.call("GET", "/catalog/countries"))["data"]

    async def services(self, country_id):
        return (
            await self.call(
                "GET", "/catalog/services", params={"country_id": country_id}
            )
        )["data"]

    async def operators(self, country_id, platform_id):
        return (
            await self.call(
                "GET",
                "/catalog/operators",
                params={"country_id": country_id, "platform_id": platform_id},
            )
        )["data"]

    async def products(self, country_id, platform_id, operator_id=None):
        params = {
            "country_id": country_id,
            "platform_id": platform_id,
            "sort": "price_asc",
            "limit": 1000,
        }
        if operator_id is not None:
            params["operator_id"] = operator_id
        return (await self.call("GET", "/catalog/products", params=params))["data"]

    async def balance(self) -> int:
        """Saldo dalam IDR (integer)."""
        return int((await self.call("GET", "/balance"))["data"]["balance"])

    async def create_order(self, body):
        return (
            await self.call(
                "POST",
                "/orders/create",
                json=body,
                headers={"Idempotency-Key": uuid.uuid4().hex},
            )
        )["data"]

    async def order(self, order_id):
        return (await self.call("GET", f"/orders/{order_id}"))["data"]

    async def orders(self, status=None, limit=10):
        params = {"limit": limit}
        if status:
            params["status"] = status
        return (await self.call("GET", "/orders", params=params))["data"]

    async def finish(self, order_id):
        return await self.call("POST", "/orders/finish", json={"id": order_id})

    async def cancel(self, order_id):
        return (
            await self.call("POST", "/orders/cancel", json={"id": order_id})
        )["data"]

    async def resend(self, order_id):
        return (
            await self.call("POST", "/orders/resend", json={"id": order_id})
        )["data"]


api = SmsCode(SMSCODE_TOKEN)


async def get_balance():
    """Saldo atau None kalau gagal (tidak melempar error)."""
    try:
        return await api.balance()
    except Exception as e:
        log.warning("gagal ambil saldo: %s", e)
        return None


# ---------- Catalog scan ----------
async def resolve_ids(bd: dict):
    """Cari country_id Singapore dan platform_id 'Any other' (di-cache)."""
    if bd.get("country_id") and bd.get("platform_id"):
        return bd["country_id"], bd["platform_id"]

    country = next(
        (
            c
            for c in await api.countries()
            if COUNTRY_NAME in c["name"].lower() or c["code"].upper() == "SG"
        ),
        None,
    )
    if not country:
        raise RuntimeError("Negara Singapore tidak ditemukan di katalog")

    wanted = norm(SERVICE_NAME)
    services = await api.services(country["id"])
    service = next(
        (s for s in services if norm(s["name"]) == wanted),
        None,
    ) or next(
        (s for s in services if wanted in norm(s["name"]) or s["code"] == "ot"),
        None,
    )
    if not service:
        names = ", ".join(s["name"] for s in services[:30])
        raise RuntimeError(
            f"Service '{SERVICE_NAME}' tidak ketemu. Yang ada: {names}"
        )

    bd["country_id"], bd["platform_id"] = country["id"], service["id"]
    bd["country_name"], bd["service_name"] = country["name"], service["name"]
    log.info("Resolved: %s (%s) / %s (%s)", country["name"], country["id"],
             service["name"], service["id"])
    return bd["country_id"], bd["platform_id"]


async def scan(bd: dict):
    country_id, platform_id = await resolve_ids(bd)
    # Operator bebas: pindai "Any" + setiap operator spesifik
    op_ids = [None]
    try:
        op_ids += [
            o["operator_id"]
            for o in await api.operators(country_id, platform_id)
            if o.get("operator_id") is not None
        ]
    except ApiError as e:
        log.warning("gagal ambil operator: %s", e)

    results = await asyncio.gather(
        *(api.products(country_id, platform_id, oid) for oid in op_ids),
        return_exceptions=True,
    )
    lo, hi = bd["min_price"], bd["max_price"]
    found = {}
    for res in results:
        if isinstance(res, Exception):
            log.warning("gagal ambil produk: %s", res)
            continue
        for p in res:
            if (
                p.get("active")
                and p.get("available", 0) > 0
                and lo <= p["price"] <= hi
            ):
                found[p["id"]] = p

    # simpan data yang dibutuhkan saat beli
    for p in found.values():
        bd["catalog_cache"][p["id"]] = (
            p["catalog_product_id"], p.get("operator_id"), p["price"]
        )
    return sorted(found.values(), key=lambda p: p["price"])


# ---------- Auth helpers ----------
def is_admin(update: Update) -> bool:
    u = update.effective_user
    return bool(u and u.id in ADMIN_IDS)


async def notify_admins(app: Application, text: str, markup=None):
    for admin in ADMIN_IDS:
        try:
            await app.bot.send_message(
                admin, text, parse_mode=ParseMode.HTML, reply_markup=markup
            )
        except Exception as e:
            log.warning("kirim ke %s gagal: %s", admin, e)


# ---------- Keyboards ----------
def buy_keyboard(p: dict) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[Btn(f"🛒 Beli {rp(p['price'])}", callback_data=f"buy:{p['id']}")]]
    )


def order_keyboard(order_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                Btn("✅ Selesai", callback_data=f"fin:{order_id}"),
                Btn("🔁 Resend", callback_data=f"res:{order_id}"),
            ],
            [Btn("❌ Cancel (refund)", callback_data=f"can:{order_id}")],
        ]
    )


def topup_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [Btn("🌐 Buka halaman Top Up", url=TOPUP_URL)],
            [Btn("✅ Sudah bayar — pantau saldo", callback_data="tu:watch")],
        ]
    )


BACK = [Btn("⬅️ Menu utama", callback_data="m:main")]


# ---------- Panels (dashboard UI) ----------
def header(bd: dict) -> str:
    return (
        f"🇸🇬 <b>{esc(bd.get('country_name', COUNTRY_NAME.title()))}</b> · "
        f"<b>{esc(bd.get('service_name', SERVICE_NAME.title()))}</b>"
    )


async def panel_main(bd: dict):
    bal = await get_balance()
    saldo = rp(bal) if bal is not None else "gagal dimuat"
    ab_extra = ""
    if bd["autobuy"]:
        ab_extra = f" · sisa {bd['autobuy_left']}/{bd['autobuy_quota']}"
        if bd["ab_paused"]:
            ab_extra += " ⏸"
    text = (
        "<b>📡 SMSCODE MONITOR</b>\n"
        f"{header(bd)}\n{SEP}\n"
        f"💰 Saldo     <b>{saldo}</b>\n"
        f"🎯 Rentang  <b>{rp(bd['min_price'])} – {rp(bd['max_price'])}</b>\n"
        f"⏱ Interval  <b>{POLL_INTERVAL} dtk</b>\n{SEP}\n"
        f"👁 Monitor   {onoff(bd['enabled'])}\n"
        f"🤖 Autobuy  {onoff(bd['autobuy'])}{ab_extra}\n{SEP}\n"
        f"<i>🕒 {now_wib()} WIB</i>"
    )
    if bd["autobuy"] and not bd["enabled"]:
        text += "\n⚠️ <i>Monitor OFF — autobuy tidak akan jalan.</i>"
    kb = InlineKeyboardMarkup(
        [
            [
                Btn(f"👁 Monitor: {'ON ✅' if bd['enabled'] else 'OFF ⛔'}", callback_data="mon:toggle"),
                Btn(f"🤖 Autobuy: {'ON ✅' if bd['autobuy'] else 'OFF ⛔'}", callback_data="abt:main"),
            ],
            [
                Btn("🔍 Scan sekarang", callback_data="m:scan"),
                Btn("💳 Top Up", callback_data="m:topup"),
            ],
            [
                Btn("🎯 Atur Harga", callback_data="m:price"),
                Btn("📦 Order Aktif", callback_data="m:orders"),
            ],
            [
                Btn("⚙️ Autobuy", callback_data="m:ab"),
                Btn("🔄 Refresh", callback_data="m:main"),
            ],
        ]
    )
    return text, kb


async def panel_autobuy(bd: dict):
    bal = await get_balance()
    hi = bd["max_price"]
    lines = [
        "<b>🤖 AUTOBUY</b>",
        f"{header(bd)}\n{SEP}",
        f"Status   {onoff(bd['autobuy'])}",
    ]
    if bd["autobuy"]:
        lines.append(f"Sisa kuota  <b>{bd['autobuy_left']}</b> dari {bd['autobuy_quota']} nomor")
        if bd["ab_paused"]:
            lines.append("⏸ <b>Dijeda</b> — saldo kurang, lanjut otomatis setelah top up")
    else:
        lines.append(f"Kuota per sesi  <b>{bd['autobuy_quota']}</b> nomor")
    lines.append(f"Target   <b>{rp(bd['min_price'])} – {rp(hi)}</b>")
    if bal is not None:
        lines.append(f"Saldo    <b>{rp(bal)}</b> (cukup ±{bal // hi} nomor)")
    lines += [
        SEP,
        "<i>Beli otomatis produk termurah yang cocok di rentang harga. "
        "Berhenti sendiri saat kuota habis atau saldo kurang.</i>",
    ]
    if not bd["enabled"]:
        lines.append("⚠️ <i>Monitor OFF — nyalakan dulu agar autobuy jalan.</i>")
    quota_row = [
        Btn(f"{'✅ ' if n == bd['autobuy_quota'] else ''}{n}", callback_data=f"abq:{n}")
        for n in QUOTA_PRESETS
    ]
    kb = InlineKeyboardMarkup(
        [
            [Btn("⛔ Matikan Autobuy" if bd["autobuy"] else "▶️ Nyalakan Autobuy", callback_data="abt:ab")],
            [Btn("Jumlah nomor:", callback_data="noop")],
            quota_row,
            [Btn("💳 Top Up", callback_data="m:topup")],
            BACK,
        ]
    )
    return "\n".join(lines), kb


async def panel_topup(bd: dict):
    bal = await get_balance()
    hi = bd["max_price"]
    lines = ["<b>💳 TOP UP SALDO</b>", SEP]
    if bal is None:
        lines.append("💰 Saldo  <b>gagal dimuat</b>")
    else:
        lines.append(f"💰 Saldo sekarang  <b>{rp(bal)}</b>")
        lines.append(f"📞 Cukup untuk  <b>±{bal // hi}</b> nomor <i>(harga maks {rp(hi)})</i>")
        n = bd["autobuy_left"] if bd["autobuy"] else bd["autobuy_quota"]
        need = n * hi
        if bal >= need:
            lines.append(f"🤖 Kebutuhan autobuy ({n} nomor)  ✅ cukup")
        else:
            lines.append(
                f"🤖 Kebutuhan autobuy ({n} nomor): {rp(need)}\n"
                f"    Kurang  <b>{rp(need - bal)}</b>"
            )
    lines += [
        SEP,
        "<b>Cara top up</b>",
        "1️⃣ Buka halaman top up lalu bayar",
        "2️⃣ Tap <b>Sudah bayar</b>, bot memantau saldo",
        "3️⃣ Saldo masuk → kamu dapat notifikasi",
        "",
        "<i>ℹ️ API SMSCode tidak menyediakan deposit, jadi pembayaran "
        "dilakukan di dashboard SMSCode.</i>",
    ]
    kb = InlineKeyboardMarkup(
        [
            [Btn("🌐 Buka halaman Top Up", url=TOPUP_URL)],
            [Btn("✅ Sudah bayar — pantau saldo", callback_data="tu:watch")],
            [Btn("🔄 Cek saldo", callback_data="m:topup")],
            BACK,
        ]
    )
    return "\n".join(lines), kb


async def panel_price(bd: dict):
    text = (
        "<b>🎯 ATUR RENTANG HARGA</b>\n"
        f"{header(bd)}\n{SEP}\n"
        f"Minimum  <b>{rp(bd['min_price'])}</b>\n"
        f"Maksimum <b>{rp(bd['max_price'])}</b>\n{SEP}\n"
        "<i>Atau ketik: /price 20000 23000</i>"
    )

    def row(which: str, label: str):
        return [
            Btn(f"{label} −5k", callback_data=f"pr:{which}:-5000"),
            Btn(f"{label} −1k", callback_data=f"pr:{which}:-1000"),
            Btn(f"{label} +1k", callback_data=f"pr:{which}:1000"),
            Btn(f"{label} +5k", callback_data=f"pr:{which}:5000"),
        ]

    return text, InlineKeyboardMarkup([row("min", "Min"), row("max", "Max"), BACK])


async def panel_orders():
    try:
        a, b = await asyncio.gather(api.orders("ACTIVE"), api.orders("OTP_RECEIVED"))
    except ApiError as e:
        return f"❌ Gagal ambil order: {esc(e)}", InlineKeyboardMarkup([BACK])
    rows = sorted(a + b, key=lambda o: o["id"], reverse=True)[:8]
    lines = ["<b>📦 ORDER AKTIF</b>", SEP]
    buttons = []
    if not rows:
        lines.append("Tidak ada order aktif.")
    for o in rows:
        icon = "📩" if o["status"] == "OTP_RECEIVED" else "⏳"
        lines.append(
            f"{icon} <b>#{o['id']}</b> <code>{esc(o.get('phone_number'))}</code> · {rp(o['amount'])}"
        )
        buttons.append([Btn(f"{icon} #{o['id']} · {o.get('phone_number', '')}", callback_data=f"ord:{o['id']}")])
    buttons.append([Btn("🔄 Refresh", callback_data="m:orders"), BACK[0]])
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


# ---------- Cards ----------
def product_text(bd: dict, p: dict, title: str = "📦 PRODUK TERSEDIA") -> str:
    return (
        f"<b>{title}</b>\n{SEP}\n"
        f"{header(bd)}\n"
        f"💵 Harga      <b>{rp(p['price'])}</b>\n"
        f"📦 Stok         <b>{p['available']}</b>\n"
        f"📡 Operator  {esc(p.get('operator_name') or 'Any')}\n"
        f"🆔 Product   <code>{p['id']}</code>"
    )


def order_card(o: dict, title: str = "📱 ORDER") -> str:
    lines = [
        f"<b>{title} #{o['id']}</b>",
        SEP,
        f"📱 Nomor  <code>{esc(o.get('phone_number'))}</code>",
        f"💵 Harga  <b>{rp(o['amount'])}</b>",
        f"📌 Status  <b>{esc(o.get('status', 'ACTIVE'))}</b>",
    ]
    if o.get("otp_code") or o.get("otp_message"):
        lines.append(f"🔑 Kode   <code>{esc(o.get('otp_code'))}</code>")
        lines.append(f"💬 Pesan  {esc(o.get('otp_message'))}")
    else:
        lines.append("⏳ Menunggu SMS…")
    return "\n".join(lines)


# ---------- Autobuy control ----------
def set_autobuy(bd: dict, on: bool):
    bd["autobuy"] = on
    bd["ab_paused"] = False
    bd["autobuy_left"] = bd["autobuy_quota"] if on else 0
    save_state(bd)


async def purchase(app: Application, chat_id: int, pid: int, source: str = "manual") -> str:
    """Beli 1 nomor. Return: 'ok' | 'nobalance' | 'fail'."""
    bd = app.bot_data
    manual = source == "manual"
    if pid not in bd["catalog_cache"]:
        await scan(bd)  # cache kosong (bot restart) -> ambil ulang
    if pid not in bd["catalog_cache"]:
        await app.bot.send_message(chat_id, "❌ Produk sudah tidak tersedia.")
        return "fail"
    catalog_id, operator_id, price = bd["catalog_cache"][pid]

    async def no_balance(saldo):
        if manual:
            await app.bot.send_message(
                chat_id,
                f"❌ <b>Saldo kurang</b>\nSaldo {rp(saldo) if saldo is not None else '-'}, "
                f"harga {rp(price)}.",
                parse_mode=ParseMode.HTML,
                reply_markup=topup_keyboard(),
            )
        return "nobalance"

    saldo = await get_balance()
    if saldo is not None and saldo < price:
        return await no_balance(saldo)

    body = {
        "catalog_product_id": catalog_id,
        "min_price": bd["min_price"],
        "max_price": bd["max_price"],
        "quantity": 1,
    }
    if operator_id is not None:
        body["operator_id"] = operator_id
    try:
        data = await api.create_order(body)
    except ApiError as e:
        if e.code == "INSUFFICIENT_BALANCE":
            return await no_balance(saldo)
        await app.bot.send_message(chat_id, f"❌ Gagal beli: {e.code} {e.message}")
        return "fail"
    if not data["orders"]:
        await app.bot.send_message(chat_id, "❌ Gagal membuat order (stok habis?).")
        return "fail"

    o = data["orders"][0]
    title = "✅ ORDER DIBUAT" if manual else f"✅ ORDER DIBUAT · {source}"
    await app.bot.send_message(
        chat_id,
        order_card({**o, "status": o.get("status", "ACTIVE")}, title),
        parse_mode=ParseMode.HTML,
        reply_markup=order_keyboard(o["id"]),
    )
    app.create_task(watch_order(app, chat_id, o["id"]))
    return "ok"


async def run_autobuy(app: Application, matches: list) -> set:
    """Beli produk termurah selama kuota ada. Return set product id yang dibeli."""
    bd = app.bot_data
    bought: set = set()
    buyer = min(ADMIN_IDS)  # hasil order dikirim ke admin pertama

    if bd["ab_paused"]:
        bal = await get_balance()
        if bal is None or bal < bd["min_price"]:
            return bought
        bd["ab_paused"] = False
        await notify_admins(app, "💰 Saldo cukup lagi — 🤖 <b>Autobuy dilanjutkan</b>.")

    now = time.time()
    for p in sorted(matches, key=lambda x: x["price"]):
        n = 0
        while bd["autobuy"] and bd["autobuy_left"] > 0 and n < p["available"]:
            if bd["ab_fail"].get(p["id"], 0) > now:
                break  # baru gagal, tunggu cooldown
            res = await purchase(app, buyer, p["id"], source="🤖 Autobuy")
            if res == "ok":
                bd["autobuy_left"] -= 1
                n += 1
                bought.add(p["id"])
                save_state(bd)
            elif res == "nobalance":
                bd["ab_paused"] = True
                await notify_admins(
                    app,
                    "⏸ <b>Autobuy dijeda</b> — saldo kurang.\n"
                    "Top up dulu, autobuy lanjut otomatis begitu saldo cukup.",
                    topup_keyboard(),
                )
                return bought
            else:
                bd["ab_fail"][p["id"]] = now + 60
                break
        if not (bd["autobuy"] and bd["autobuy_left"] > 0):
            break

    if bd["autobuy"] and bd["autobuy_left"] <= 0:
        bd["autobuy"] = False
        save_state(bd)
        await notify_admins(app, "🤖 <b>Autobuy selesai</b> (kuota habis) → otomatis OFF.")
    return bought


# ---------- Commands ----------
async def reply_panel(update: Update, panel):
    text, kb = panel
    await update.message.reply_html(text, reply_markup=kb)


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await update.message.reply_text(
            f"Akses ditolak. ID kamu: {update.effective_user.id}"
        )
    await reply_panel(update, await panel_main(ctx.bot_data))


async def cmd_on(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if is_admin(update):
        ctx.bot_data["enabled"] = True
        save_state(ctx.bot_data)
        await reply_panel(update, await panel_main(ctx.bot_data))


async def cmd_off(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if is_admin(update):
        ctx.bot_data["enabled"] = False
        save_state(ctx.bot_data)
        await reply_panel(update, await panel_main(ctx.bot_data))


async def cmd_price(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    if not ctx.args:
        return await reply_panel(update, await panel_price(ctx.bot_data))
    try:
        lo, hi = int(ctx.args[0]), int(ctx.args[1])
        assert 0 < lo <= hi
    except (IndexError, ValueError, AssertionError):
        return await update.message.reply_text("Format: /price 20000 23000")
    ctx.bot_data.update(min_price=lo, max_price=hi, seen=set())
    save_state(ctx.bot_data)
    await reply_panel(update, await panel_price(ctx.bot_data))


async def cmd_scan(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if is_admin(update):
        await do_scan(ctx.application, update.effective_chat.id)


async def cmd_autobuy(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    bd = ctx.bot_data
    arg = ctx.args[0].lower() if ctx.args else ""
    if arg == "on":
        try:
            n = int(ctx.args[1]) if len(ctx.args) > 1 else bd["autobuy_quota"]
            assert 1 <= n <= 50
        except (ValueError, AssertionError):
            return await update.message.reply_text("Format: /autobuy on [jumlah 1-50]")
        bd["autobuy_quota"] = n
        set_autobuy(bd, True)
    elif arg == "off":
        set_autobuy(bd, False)
    await reply_panel(update, await panel_autobuy(bd))


async def cmd_topup(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if is_admin(update):
        await reply_panel(update, await panel_topup(ctx.bot_data))


async def do_scan(app: Application, chat_id: int):
    bd = app.bot_data
    try:
        matches = await scan(bd)
    except Exception as e:
        return await app.bot.send_message(chat_id, f"❌ Gagal scan: {e}")
    if not matches:
        return await app.bot.send_message(
            chat_id,
            f"🔍 Tidak ada stok di rentang {rp(bd['min_price'])} – {rp(bd['max_price'])}.",
        )
    await app.bot.send_message(
        chat_id, f"🔍 Ditemukan <b>{len(matches)}</b> produk (termurah dulu):",
        parse_mode=ParseMode.HTML,
    )
    for p in matches[:10]:
        await app.bot.send_message(
            chat_id, product_text(bd, p), parse_mode=ParseMode.HTML,
            reply_markup=buy_keyboard(p),
        )


# ---------- Background monitor ----------
async def monitor(ctx: ContextTypes.DEFAULT_TYPE):
    bd = ctx.bot_data
    if not bd["enabled"]:
        return
    try:
        matches = await scan(bd)
    except Exception as e:
        log.warning("scan gagal: %s", e)
        return

    current = {p["id"] for p in matches}
    fresh = [p for p in matches if p["id"] not in bd["seen"]]
    bd["seen"] = current  # produk yang hilang lalu muncul lagi akan dinotif ulang

    bought: set = set()
    if bd["autobuy"] and matches:
        try:
            bought = await run_autobuy(ctx.application, matches)
        except Exception:
            log.exception("autobuy error")

    for p in fresh:
        if p["id"] in bought:
            continue
        await notify_admins(
            ctx.application,
            product_text(bd, p, "🔔 STOK TERDETEKSI"),
            buy_keyboard(p),
        )


# ---------- Watchers ----------
async def watch_order(app: Application, chat_id: int, order_id: int):
    watching = app.bot_data["watching"]
    if order_id in watching:
        return
    watching.add(order_id)
    last = None
    try:
        for _ in range(600):  # ~50 menit maks
            await asyncio.sleep(5)
            try:
                o = await api.order(order_id)
            except ApiError as e:
                log.warning("poll order %s: %s", order_id, e)
                continue

            msg = o.get("otp_code") or o.get("otp_message")
            if msg and msg != last:
                last = msg
                await app.bot.send_message(
                    chat_id,
                    order_card(o, "📩 SMS MASUK · order"),
                    parse_mode=ParseMode.HTML,
                    reply_markup=order_keyboard(order_id),
                )
            if o["status"] in ("COMPLETED", "CANCELED", "EXPIRED"):
                icon = {"COMPLETED": "🏁", "CANCELED": "🚫", "EXPIRED": "⌛"}[o["status"]]
                await app.bot.send_message(
                    chat_id, f"{icon} Order #{order_id} berakhir: <b>{o['status']}</b>",
                    parse_mode=ParseMode.HTML,
                )
                return
        await app.bot.send_message(chat_id, f"Berhenti memantau order {order_id} (timeout).")
    finally:
        watching.discard(order_id)


async def watch_topup(app: Application, chat_id: int):
    """Pantau saldo; kabari saat saldo bertambah (maks 45 menit)."""
    base = await get_balance()
    if base is None:
        return await app.bot.send_message(chat_id, "❌ Gagal membaca saldo, coba lagi.")
    for _ in range(180):
        await asyncio.sleep(15)
        cur = await get_balance()
        if cur is None:
            continue
        if cur < base:  # saldo terpakai untuk order, turunkan acuan
            base = cur
        elif cur > base:
            return await app.bot.send_message(
                chat_id,
                "💰 <b>SALDO MASUK</b>\n"
                f"{SEP}\n"
                f"Tambahan  <b>+{rp(cur - base)}</b>\n"
                f"Saldo sekarang  <b>{rp(cur)}</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([BACK]),
            )
    await app.bot.send_message(
        chat_id, "⌛ Pemantauan top up berhenti (45 menit tanpa perubahan saldo)."
    )


# ---------- Buttons ----------
async def show(q, panel):
    text, kb = panel
    try:
        await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            raise


async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_admin(update):
        return await q.answer("Akses ditolak", show_alert=True)
    action, _, value = q.data.partition(":")
    bd = ctx.bot_data
    app = ctx.application
    chat_id = q.message.chat_id

    try:
        if action == "noop":
            await q.answer()

        # --- navigasi panel ---
        elif action == "m":
            await q.answer()
            if value == "main":
                await show(q, await panel_main(bd))
            elif value == "ab":
                await show(q, await panel_autobuy(bd))
            elif value == "topup":
                await show(q, await panel_topup(bd))
            elif value == "price":
                await show(q, await panel_price(bd))
            elif value == "orders":
                await show(q, await panel_orders())
            elif value == "scan":
                await do_scan(app, chat_id)

        # --- toggle monitor ---
        elif action == "mon":
            bd["enabled"] = not bd["enabled"]
            save_state(bd)
            await q.answer(f"Monitor {'ON ✅' if bd['enabled'] else 'OFF ⛔'}")
            await show(q, await panel_main(bd))

        # --- toggle autobuy (value = panel asal) ---
        elif action == "abt":
            set_autobuy(bd, not bd["autobuy"])
            await q.answer(
                f"🤖 Autobuy ON · {bd['autobuy_quota']} nomor" if bd["autobuy"] else "🤖 Autobuy OFF"
            )
            await show(q, await (panel_autobuy(bd) if value == "ab" else panel_main(bd)))

        # --- kuota autobuy ---
        elif action == "abq":
            bd["autobuy_quota"] = int(value)
            if bd["autobuy"]:
                bd["autobuy_left"] = bd["autobuy_quota"]
            save_state(bd)
            await q.answer(f"Kuota: {value} nomor")
            await show(q, await panel_autobuy(bd))

        # --- atur harga ---
        elif action == "pr":
            which, _, delta = value.partition(":")
            lo, hi = bd["min_price"], bd["max_price"]
            if which == "min":
                lo += int(delta)
            else:
                hi += int(delta)
            if lo < 1000 or lo > hi:
                return await q.answer("Rentang tidak valid", show_alert=True)
            bd.update(min_price=lo, max_price=hi, seen=set())
            save_state(bd)
            await q.answer()
            await show(q, await panel_price(bd))

        # --- top up ---
        elif action == "tu":
            task = bd["topup_tasks"].get(chat_id)
            if task and not task.done():
                return await q.answer("Saldo sudah sedang dipantau 👀", show_alert=True)
            bd["topup_tasks"][chat_id] = app.create_task(watch_topup(app, chat_id))
            await q.answer(
                "Oke! Aku pantau saldo kamu. Notifikasi dikirim begitu saldo masuk.",
                show_alert=True,
            )

        # --- order ---
        elif action == "ord":
            await q.answer()
            o = await api.order(int(value))
            await app.bot.send_message(
                chat_id, order_card(o), parse_mode=ParseMode.HTML,
                reply_markup=order_keyboard(o["id"]),
            )
            if o["status"] in ("ACTIVE", "OTP_RECEIVED"):
                app.create_task(watch_order(app, chat_id, o["id"]))

        elif action == "buy":
            await q.answer("Memproses…")
            await purchase(app, chat_id, int(value))
        elif action == "fin":
            await api.finish(int(value))
            await q.answer("Order diselesaikan")
        elif action == "res":
            r = await api.resend(int(value))
            await q.answer(
                "SMS diminta ulang" if r.get("resent") else "Platform tidak support resend",
                show_alert=True,
            )
        elif action == "can":
            r = await api.cancel(int(value))
            await q.answer(f"Dibatalkan. Refund {rp(r['refund_amount'])}", show_alert=True)
        else:
            await q.answer()
    except ApiError as e:
        await q.answer(f"{e.code}: {e.message}"[:190], show_alert=True)
    except Exception as e:
        log.exception("callback error")
        try:
            await q.answer(str(e)[:190], show_alert=True)
        except Exception:
            pass


# ---------- Bootstrap ----------
async def post_init(app: Application):
    st = load_state()
    bd = app.bot_data
    bd.update(
        enabled=st.get("enabled", True),
        min_price=st.get("min_price", DEFAULT_MIN),
        max_price=st.get("max_price", DEFAULT_MAX),
        autobuy=st.get("autobuy", False),
        autobuy_left=st.get("autobuy_left", 0),
        autobuy_quota=st.get("autobuy_quota", 1),
        seen=set(),
        catalog_cache={},
        ab_paused=False,
        ab_fail={},
        watching=set(),
        topup_tasks={},
    )
    if bd["autobuy"] and bd["autobuy_left"] <= 0:
        bd["autobuy"] = False
    await app.bot.set_my_commands(
        [
            BotCommand("start", "Buka dashboard"),
            BotCommand("menu", "Buka dashboard"),
            BotCommand("scan", "Cek stok sekarang"),
            BotCommand("autobuy", "Autobuy on [jumlah] / off"),
            BotCommand("topup", "Saldo & top up"),
            BotCommand("price", "Atur rentang harga"),
            BotCommand("on", "Nyalakan monitor"),
            BotCommand("off", "Matikan monitor"),
        ]
    )


def main():
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()

    app.add_handler(CommandHandler(["start", "menu", "status"], cmd_start))
    app.add_handler(CommandHandler("scan", cmd_scan))
    app.add_handler(CommandHandler("on", cmd_on))
    app.add_handler(CommandHandler("off", cmd_off))
    app.add_handler(CommandHandler("price", cmd_price))
    app.add_handler(CommandHandler("autobuy", cmd_autobuy))
    app.add_handler(CommandHandler("topup", cmd_topup))
    app.add_handler(CallbackQueryHandler(on_button))
    app.job_queue.run_repeating(monitor, interval=POLL_INTERVAL, first=5)
    app.run_polling()


if __name__ == "__main__":
    main()

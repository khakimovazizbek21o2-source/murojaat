"""
TIFT murojaatlar tizimi — BITTA servis:
  • Sayt uchun API (POST /api: "list", "submit")
  • Telegram bot (webhook) + admin panel (faqat ADMIN_IDS)
  • Ma'lumotlar bazasi: Supabase (PostgREST orqali)

Ishga tushirish (Render):  uvicorn app:app --host 0.0.0.0 --port $PORT
"""
import asyncio
import base64
import hashlib
import hmac
import html
import json
import logging
import os
import re
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("tift")

# =====================================================================
# 1. SOZLAMALAR (hammasi muhit o'zgaruvchilaridan)
# =====================================================================
def env(name, default=""):
    return os.environ.get(name, default).strip()


BOT_TOKEN = env("BOT_TOKEN")
SUPABASE_URL = env("SUPABASE_URL").rstrip("/")
SUPABASE_KEY = env("SUPABASE_SERVICE_KEY")
SITE_URL = env("SITE_URL", "https://mellifluous-bavarois-f76fdc.netlify.app").rstrip("/")
PUBLIC_URL = (env("PUBLIC_URL") or env("RENDER_EXTERNAL_URL")).rstrip("/")  # Render o'zi beradi
ADMIN_IDS = {int(x) for x in re.split(r"[,\s]+", env("ADMIN_IDS")) if x.isdigit()}
EXTRA_ORIGINS = [o.strip().rstrip("/") for o in env("EXTRA_ORIGINS").split(",") if o.strip()]

# Telegram webhook maxfiy kaliti (tokendan olinadi, alohida o'zgaruvchi shart emas)
WEBHOOK_SECRET = hashlib.sha256(BOT_TOKEN.encode()).hexdigest()

STATUSES = {"Y": "Yangi", "J": "Jarayonda", "H": "Hal qilindi"}
EMOJI = {"Yangi": "🆕", "Jarayonda": "🟡", "Hal qilindi": "✅"}
SEC_NAMES = {"TTJ": "TTJ", "Bino": "O‘quv bino", "Lost": "Yo‘qolgan buyum"}
LIST_COLS = "id,sec,place,cat,kind,room,subj,status,note,complaint_history,created_at,updated_at"
CARD_COLS = "id,name,kurs,phone,sec,place,cat,kind,room,subj,descr,status,note,has_photo,created_at"
PAGE = 6
UID_RE = re.compile(r"[A-Za-z0-9\-]{16,64}")
TZ = timezone(timedelta(hours=5))  # Toshkent (UTC+5, yozgi vaqt yo'q)

http: httpx.AsyncClient  # lifespan ichida yaratiladi
h = html.escape


# =====================================================================
# 2. TELEGRAM VA SUPABASE UCHUN YORDAMCHILAR
# =====================================================================
async def tg(method, **payload):
    try:
        r = await http.post(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}", json=payload)
        data = r.json()
    except Exception as e:
        log.warning("Telegram %s xato: %s", method, e)
        return {"ok": False, "description": str(e)}
    if not data.get("ok"):
        log.warning("Telegram %s: %s", method, data.get("description"))
    return data


async def tg_photo(chat_id, jpeg: bytes, caption: str):
    try:
        r = await http.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto",
            data={"chat_id": str(chat_id), "caption": caption},
            files={"photo": ("photo.jpg", jpeg, "image/jpeg")},
        )
        return r.json()
    except Exception as e:
        log.warning("sendPhoto xato: %s", e)
        return {"ok": False}


async def sb(method, path, *, params=None, body=None, prefer=None):
    headers = {"apikey": SUPABASE_KEY, "Content-Type": "application/json"}
    if SUPABASE_KEY.startswith("eyJ"):  # eski (JWT) kalitlar uchun
        headers["Authorization"] = f"Bearer {SUPABASE_KEY}"
    if prefer:
        headers["Prefer"] = prefer
    r = await http.request(method, f"{SUPABASE_URL}/rest/v1/{path}",
                           params=params, json=body, headers=headers)
    if r.status_code >= 400:
        raise RuntimeError(f"Supabase {r.status_code}: {r.text[:300]}")
    return r.json() if r.content else None


def is_admin(user_id):
    return user_id in ADMIN_IDS


def btn(text, data=None, url=None):
    b = {"text": text}
    if url:
        b["url"] = url
    else:
        b["callback_data"] = data
    return b


def ts():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def fmt_dt(s):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(TZ).strftime("%d.%m.%Y %H:%M")
    except Exception:
        return str(s)


def fmt_phone(p):
    p = str(p)
    return f"+998 {p[:2]} {p[2:5]} {p[5:7]} {p[7:]}" if len(p) == 9 else f"+998 {p}"


# =====================================================================
# 3. SAYT API
# =====================================================================
_hits = defaultdict(deque)


def too_many(key, limit, window):
    now = time.monotonic()
    q = _hits[key]
    while q and now - q[0] > window:
        q.popleft()
    if len(q) >= limit:
        return True
    q.append(now)
    if len(_hits) > 5000:  # xotira to'lib ketmasin
        for k in [k for k, v in _hits.items() if not v or now - v[-1] > window]:
            _hits.pop(k, None)
    return False


def clean(v, n):
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", str(v or "")).strip()[:n]


def fail(msg, code=400):
    return JSONResponse({"ok": False, "error": msg}, status_code=code)


async def api_list(uid):
    rows = await sb("GET", "murojaatlar", params={
        "uid": f"eq.{uid}", "select": LIST_COLS, "order": "id.desc", "limit": "100"})
    return {"ok": True, "items": rows}


async def api_submit(body, uid, request, bg):
    if body.get("website"):  # honeypot: bot yuborgan — jim "muvaffaqiyat"
        return {"ok": True, "id": 0}

    ip = (request.headers.get("x-forwarded-for", "").split(",")[0].strip()
          or (request.client.host if request.client else "?"))
    if too_many(f"u:{uid}", 5, 600) or too_many(f"ip:{ip}", 20, 600):
        return fail("Juda ko‘p murojaat yuborildi. Birozdan keyin urinib ko‘ring.", 429)

    sec = clean(body.get("sec"), 10)
    name, kurs = clean(body.get("name"), 80), clean(body.get("kurs"), 30)
    phone = re.sub(r"\D", "", str(body.get("phone") or ""))
    place, cat = clean(body.get("place"), 100), clean(body.get("cat"), 60)
    kind, room = clean(body.get("kind"), 40), clean(body.get("room"), 100)
    subj, descr = clean(body.get("subj"), 150), clean(body.get("descr"), 2000)

    if sec not in SEC_NAMES:
        return fail("Murojaat turi noto‘g‘ri.")
    if len(name) < 3 or not kurs or len(phone) != 9:
        return fail("Ism, kurs yoki telefon raqam noto‘g‘ri.")
    if not place or not cat:
        return fail("Joy va turini tanlang.")
    if sec == "TTJ" and not room:
        return fail("Xona raqamini kiriting.")
    if len(subj) < 5 or len(descr) < 10:
        return fail("Mavzu kamida 5 ta, tavsif kamida 10 ta belgidan iborat bo‘lsin.")

    photo = body.get("photo")
    if photo:
        photo = str(photo)
        if len(photo) > 1_800_000:
            return fail("Rasm hajmi juda katta.")
        m = re.fullmatch(r"data:image/jpeg;base64,([A-Za-z0-9+/=]+)", photo)
        try:
            if not m:
                raise ValueError
            base64.b64decode(m.group(1), validate=True)
        except Exception:
            photo = None
    else:
        photo = None

    res = await sb("POST", "murojaatlar", params={"select": CARD_COLS}, prefer="return=representation", body={
        "uid": uid, "name": name, "kurs": kurs, "phone": phone, "sec": sec, "place": place,
        "cat": cat, "kind": kind, "room": room, "subj": subj, "descr": descr, "photo": photo,
        "complaint_history": [{"status": "Yangi", "at": ts()}],
    })
    rec = res[0]
    bg.add_task(notify_if_new, rec)
    return {"ok": True, "id": rec["id"]}


# =====================================================================
# 4. ADMINLARGA XABAR VA KARTOCHKALAR
# =====================================================================
def card(r):
    lines = [
        f"{EMOJI.get(r['status'], '•')} <b>M-{r['id']}</b> · {h(r['status'])}",
        "",
        f"👤 {h(r['name'])} · {h(r['kurs'])}",
        f"📞 {fmt_phone(r['phone'])}",
        f"📂 {h(SEC_NAMES.get(r['sec'], r['sec']))} · {h(r['place'])}"
        + (f" · {h(r['kind'])}" if r.get("kind") else ""),
        f"🏷 {h(r['cat'])}",
    ]
    if r.get("room"):
        lines.append(f"🚪 {h(r['room'])}")
    lines += ["", f"<b>{h(r['subj'])}</b>", h(r["descr"])]
    if r.get("note"):
        lines += ["", f"💬 <b>Izoh:</b> {h(r['note'])}"]
    lines += ["", f"🕒 {fmt_dt(r['created_at'])}"]
    return "\n".join(lines)


def card_kb(r):
    i, cur = r["id"], r["status"]
    status_row = [btn(("✔ " if cur == name else "") + f"{EMOJI[name]} {name}", f"st:{i}:{c}")
                  for c, name in STATUSES.items()]
    extra = [btn("💬 Izoh", f"nt:{i}")]
    if r.get("has_photo"):
        extra.append(btn("🖼 Rasm", f"ph:{i}"))
    return {"inline_keyboard": [status_row, extra, [btn("🔙 Admin panel", "admin")]]}


async def get_card(mid):
    rows = await sb("GET", "murojaatlar", params={"id": f"eq.{mid}", "select": CARD_COLS})
    return rows[0] if rows else None


async def get_photo(mid):
    rows = await sb("GET", "murojaatlar", params={"id": f"eq.{mid}", "select": "photo"})
    if rows and rows[0].get("photo"):
        return base64.b64decode(rows[0]["photo"].split(",", 1)[1])
    return None


async def notify_new(rec):
    """Yangi murojaatni barcha adminlarga yuboradi (kartochka + rasm)."""
    try:
        photo = await get_photo(rec["id"]) if rec.get("has_photo") else None
    except Exception:
        log.exception("Rasmni olishda xato")
        photo = None

    async def one(admin_id):
        await tg("sendMessage", chat_id=admin_id, text=card(rec), parse_mode="HTML",
                 reply_markup=card_kb(rec))
        if photo:
            await tg_photo(admin_id, photo, f"M-{rec['id']} rasmi")

    await asyncio.gather(*(one(a) for a in ADMIN_IDS), return_exceptions=True)


POLL_EVERY = 10  # soniya


async def claim(mid):
    """Murojaatni 'yuborildi' deb belgilaydi. Faqat birinchi chaqirgan True oladi (dublikat bo'lmaydi)."""
    try:
        rows = await sb("PATCH", "murojaatlar",
                        params={"id": f"eq.{mid}", "notified": "eq.false", "select": "id"},
                        body={"notified": True}, prefer="return=representation")
        return bool(rows)
    except Exception as e:
        log.warning("claim xato (notified ustuni yo'qmi?): %s", e)
        return True  # ustun bo'lmasa eski usulda ishlayveradi


async def notify_if_new(rec):
    if await claim(rec["id"]):
        await notify_new(rec)


async def poll_new():
    """Bazaga sayt to'g'ridan-to'g'ri yozgan yoki /api xabari yetib bormagan murojaatlarni topib yuboradi."""
    warned = False
    while True:
        try:
            rows = await sb("GET", "murojaatlar", params={
                "notified": "eq.false", "select": CARD_COLS, "order": "id.asc", "limit": "20"})
            warned = False
            for r in rows:
                if await claim(r["id"]):
                    log.info("Yangi murojaat topildi: M-%s", r["id"])
                    await notify_new(r)
        except Exception as e:
            if not warned:
                log.warning("Yangi murojaatlarni tekshirishda xato (SQL bajarilganmi?): %s", e)
                warned = True
        await asyncio.sleep(POLL_EVERY)


def key_kind():
    k = SUPABASE_KEY
    if k.startswith("sb_secret_"):
        return "secret (to‘g‘ri)"
    if k.startswith("sb_publishable_"):
        return "publishable (NOTO‘G‘RI, secret kerak)"
    if k.startswith("eyJ"):
        try:
            part = k.split(".")[1]
            part += "=" * (-len(part) % 4)
            return "JWT, role=" + str(json.loads(base64.urlsafe_b64decode(part)).get("role", "?"))
        except Exception:
            return "JWT (o‘qib bo‘lmadi)"
    return "noma’lum"


async def diagnose(chat_ids):
    """Adminga bot holatini yuboradi: kalit turi, bazadan ko'rinayotgan qatorlar, yuborilmaganlar."""
    kind = key_kind()
    lines = ["🔧 <b>Diagnostika</b>", f"Kalit turi: <b>{h(kind)}</b>"]
    try:
        rows = await sb("GET", "murojaatlar", params={
            "select": "id,notified", "order": "id.desc", "limit": "50"})
        pending = [r["id"] for r in rows if not r.get("notified")]
        lines.append(f"Bazadan ko‘rinayotgan murojaatlar: <b>{len(rows)}</b>")
        lines.append("Yuborilmagan (notified=false): <b>"
                     + (", ".join(f"M-{i}" for i in pending) if pending else "yo‘q") + "</b>")
        if rows:
            lines.append("Oxirgilar: " + ", ".join(
                f"M-{r['id']} {'✅' if r.get('notified') else '⏳'}" for r in rows[:5]))
        else:
            lines.append("⚠️ 0 ta qator ko‘rinyapti. Agar bazada murojaat bor bo‘lsa, "
                         "SUPABASE_SERVICE_KEY ga service_role (secret) kalit qo‘ying.")
    except Exception as e:
        lines.append("❌ Bazaga so‘rov xato: " + h(str(e)[:300]))
    text = "\n".join(lines)
    for c in chat_ids:
        await send(c, text)


# =====================================================================
# 5. BOT: MATNLAR, TUGMALAR
# =====================================================================
WELCOME_TEXT = (
    "👋 <b>TIFT murojaatlar botiga xush kelibsiz!</b>\n\n"
    "Bu yerda siz quyidagi masalalar bo'yicha murojaat yuborishingiz mumkin:\n\n"
    "🏠 TTJ (Talabalar turar joyi)\n"
    "🏫 O'quv binolar (1, 2 va 3-bino)\n"
    "🔎 Yo'qolgan yoki topilgan buyumlar\n\n"
    "👇 Murojaat qoldirish uchun quyidagi tugma orqali saytga o'ting:"
)
ABOUT_TEXT = (
    "ℹ️ <b>TIFT murojaatlar boti</b>\n\n"
    "Talabalar TTJ va o'quv binolardagi muammolar, shuningdek yo'qolgan "
    "buyumlar haqida rasmiy sayt orqali xabar berishadi.\n\n"
    "Yuborilgan murojaat holatini sayt ichidagi <b>«Murojaatlarim»</b> bo'limida kuzatishingiz mumkin."
)


def main_kb(admin=False):
    rows = [[btn("📝 Murojaat yuborish", url=SITE_URL)], [btn("ℹ️ Bot haqida", "about")]]
    if admin:
        rows.append([btn("🛠 Admin panel", "admin")])
    return {"inline_keyboard": rows}


def back_kb():
    return {"inline_keyboard": [[btn("📝 Murojaat yuborish (Saytga o'tish)", url=SITE_URL)],
                                [btn("🔙 Orqaga", "start")]]}


def panel_kb():
    return {"inline_keyboard": [
        [btn("🆕 Yangilar", "ls:Y:0"), btn("🟡 Jarayonda", "ls:J:0")],
        [btn("✅ Hal qilingan", "ls:H:0"), btn("📋 Hammasi", "ls:A:0")],
        [btn("📊 Statistika", "stat")],
        [btn("🌐 Sayt", url=SITE_URL)],
        [btn("🔙 Orqaga", "start")],
    ]}


async def stats():
    rows = await sb("POST", "rpc/murojaat_statistika", body={}) or []
    by_status, by_sec = defaultdict(int), defaultdict(int)
    for r in rows:
        by_status[r["status"]] += r["n"]
        by_sec[r["sec"]] += r["n"]
    return sum(by_status.values()), by_status, by_sec


async def send(chat_id, text, kb=None):
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    if kb:
        payload["reply_markup"] = kb
    return await tg("sendMessage", **payload)


async def show(cb, text, kb):
    """Bosilgan tugma xabarini tahrirlaydi (chat to'lib ketmasligi uchun)."""
    msg = cb.get("message") or {}
    chat_id = msg.get("chat", {}).get("id", cb["from"]["id"])
    if msg.get("message_id"):
        r = await tg("editMessageText", chat_id=chat_id, message_id=msg["message_id"], text=text,
                     parse_mode="HTML", disable_web_page_preview=True, reply_markup=kb)
        if r.get("ok") or "not modified" in r.get("description", ""):
            return
    await send(chat_id, text, kb)


async def answer(cb_id, text=None, alert=False):
    p = {"callback_query_id": cb_id}
    if text:
        p.update(text=text, show_alert=alert)
    await tg("answerCallbackQuery", **p)


# =====================================================================
# 6. BOT: ADMIN PANEL
# =====================================================================
async def show_panel(cb):
    try:
        total, by_status, _ = await stats()
        counts = (f"\n\n🆕 Yangi: <b>{by_status.get('Yangi', 0)}</b>\n"
                  f"🟡 Jarayonda: <b>{by_status.get('Jarayonda', 0)}</b>\n"
                  f"✅ Hal qilingan: <b>{by_status.get('Hal qilindi', 0)}</b>\n"
                  f"📋 Jami: <b>{total}</b>")
    except Exception:
        log.exception("Statistika xatosi")
        counts = ""
    await show(cb, "🛠 <b>Admin panel</b>" + counts, panel_kb())


async def show_list(cb, code, offset):
    params = {"select": "id,subj,status", "order": "id.desc", "limit": str(PAGE + 1), "offset": str(offset)}
    if code != "A":
        params["status"] = f"eq.{STATUSES[code]}"
    rows = await sb("GET", "murojaatlar", params=params)
    more = len(rows) > PAGE
    rows = rows[:PAGE]
    title = "Hammasi" if code == "A" else STATUSES[code]
    kb = [[btn(f"{EMOJI[r['status']]} M-{r['id']} · {r['subj'][:30]}", f"op:{r['id']}")] for r in rows]
    nav = []
    if offset > 0:
        nav.append(btn("◀️ Oldingi", f"ls:{code}:{max(0, offset - PAGE)}"))
    if more:
        nav.append(btn("Keyingi ▶️", f"ls:{code}:{offset + PAGE}"))
    if nav:
        kb.append(nav)
    kb.append([btn("🔙 Admin panel", "admin")])
    text = (f"📋 <b>{title}</b> ({offset + 1}–{offset + len(rows)}). Birini tanlang:" if rows
            else f"📭 <b>{title}</b> bo‘yicha murojaat yo‘q.")
    await show(cb, text, {"inline_keyboard": kb})


async def admin_callback(cb, data):
    parts = data.split(":")
    cmd, cb_id = parts[0], cb["id"]
    chat_id = cb["message"]["chat"]["id"]

    if cmd == "admin":
        await answer(cb_id)
        await show_panel(cb)
    elif cmd == "stat":
        await answer(cb_id)
        total, by_status, by_sec = await stats()
        text = ("📊 <b>Statistika</b>\n\n"
                + "\n".join(f"{EMOJI[n]} {n}: <b>{by_status.get(n, 0)}</b>" for n in STATUSES.values())
                + "\n\n"
                + "\n".join(f"📂 {SEC_NAMES[s]}: <b>{by_sec.get(s, 0)}</b>" for s in SEC_NAMES)
                + f"\n\n📋 Jami: <b>{total}</b>")
        await show(cb, text, {"inline_keyboard": [[btn("🔙 Admin panel", "admin")]]})
    elif cmd == "ls" and len(parts) == 3 and parts[1] in {*STATUSES, "A"} and parts[2].isdigit():
        await answer(cb_id)
        await show_list(cb, parts[1], int(parts[2]))
    elif cmd == "op" and len(parts) == 2 and parts[1].isdigit():
        r = await get_card(int(parts[1]))
        if r:
            await answer(cb_id)
            await show(cb, card(r), card_kb(r))
        else:
            await answer(cb_id, "Murojaat topilmadi", True)
    elif cmd == "st" and len(parts) == 3 and parts[1].isdigit() and parts[2] in STATUSES:
        res = await sb("POST", "rpc/murojaat_yangila",
                       body={"p_id": int(parts[1]), "p_status": STATUSES[parts[2]]})
        if not res:
            await answer(cb_id, "Murojaat topilmadi", True)
            return
        await answer(cb_id, f"Holat: {STATUSES[parts[2]]}")
        r = await get_card(int(parts[1]))
        await show(cb, card(r), card_kb(r))
    elif cmd == "nt" and len(parts) == 2 and parts[1].isdigit():
        await answer(cb_id)
        await tg("sendMessage", chat_id=chat_id, parse_mode="HTML",
                 text=f"💬 <b>M-{parts[1]}</b> uchun izoh yozing (shu xabarga javob tarzida).\n"
                      f"Izohni o‘chirish uchun «-» yuboring.",
                 reply_markup={"force_reply": True, "input_field_placeholder": "Talabaga ko‘rinadigan izoh..."})
    elif cmd == "ph" and len(parts) == 2 and parts[1].isdigit():
        await answer(cb_id)
        photo = await get_photo(int(parts[1]))
        if photo:
            await tg_photo(chat_id, photo, f"M-{parts[1]} rasmi")
        else:
            await send(chat_id, "Bu murojaatda rasm yo‘q.")
    else:
        await answer(cb_id)


# =====================================================================
# 7. BOT: UPDATE'LARNI QAYTA ISHLASH
# =====================================================================
NOTE_PROMPT = re.compile(r"M-(\d+) uchun izoh yozing")


async def on_message(m):
    chat = m.get("chat", {})
    if chat.get("type") != "private":
        return
    chat_id, user_id = chat["id"], m.get("from", {}).get("id", chat["id"])
    text = (m.get("text") or "").strip()
    admin = is_admin(user_id)

    # Admin izoh yozdi (force_reply javobi)
    reply = m.get("reply_to_message")
    if admin and reply and reply.get("from", {}).get("is_bot") and text:
        found = NOTE_PROMPT.search(reply.get("text", ""))
        if found:
            note = "" if text == "-" else text[:500]
            res = await sb("POST", "rpc/murojaat_yangila", body={"p_id": int(found.group(1)), "p_note": note})
            await send(chat_id, f"✅ M-{found.group(1)} izohi saqlandi." if res
                       else "Murojaat topilmadi.")
            return

    if text.startswith("/diag") and admin:
        await diagnose([chat_id])
    elif text.startswith("/admin") and admin:
        await send(chat_id, "🛠 <b>Admin panel</b>", panel_kb())
    elif text.startswith("/site"):
        await send(chat_id, f"🌐 Murojaat yuborish uchun saytga o'ting:\n{SITE_URL}", main_kb(admin))
    elif text.startswith("/about"):
        await send(chat_id, ABOUT_TEXT, back_kb())
    else:
        await send(chat_id, WELCOME_TEXT, main_kb(admin))


async def on_callback(cb):
    data, user_id = cb.get("data") or "", cb["from"]["id"]
    admin = is_admin(user_id)
    if data == "about":
        await answer(cb["id"])
        await show(cb, ABOUT_TEXT, back_kb())
    elif data == "start":
        await answer(cb["id"])
        await show(cb, WELCOME_TEXT, main_kb(admin))
    elif admin and cb.get("message"):
        await admin_callback(cb, data)
    else:
        await answer(cb["id"])  # admin bo'lmaganlarga hech narsa bildirilmaydi


async def handle_update(update):
    try:
        if "message" in update:
            await on_message(update["message"])
        elif "callback_query" in update:
            await on_callback(update["callback_query"])
    except Exception:
        log.exception("Update xatosi")
        cb = update.get("callback_query")
        if cb:
            await answer(cb["id"], "Xatolik yuz berdi, qayta urinib ko‘ring.", True)


# =====================================================================
# 8. ILOVA
# =====================================================================
async def setup_bot():
    if not PUBLIC_URL:
        log.warning("PUBLIC_URL/RENDER_EXTERNAL_URL yo'q — webhook o'rnatilmadi.")
        return
    await tg("setWebhook", url=f"{PUBLIC_URL}/telegram/webhook", secret_token=WEBHOOK_SECRET,
             allowed_updates=["message", "callback_query"])
    await tg("setChatMenuButton", menu_button={"type": "commands"})
    base = [{"command": "start", "description": "Botni ishga tushirish"},
            {"command": "site", "description": "Murojaat yuborish sayti"},
            {"command": "about", "description": "Bot haqida ma'lumot"}]
    await tg("setMyCommands", commands=base)  # /admin hammaga ko'rinmaydi
    for admin_id in ADMIN_IDS:
        await tg("setMyCommands", commands=base + [{"command": "admin", "description": "Admin panel"}],
                 scope={"type": "chat", "chat_id": admin_id})


@asynccontextmanager
async def lifespan(app):
    global http
    missing = [n for n, v in {"BOT_TOKEN": BOT_TOKEN, "SUPABASE_URL": SUPABASE_URL,
                              "SUPABASE_SERVICE_KEY": SUPABASE_KEY, "ADMIN_IDS": ADMIN_IDS}.items() if not v]
    if missing:
        raise RuntimeError(f"Muhit o'zgaruvchilari yetishmayapti: {', '.join(missing)}")
    http = httpx.AsyncClient(timeout=20, limits=httpx.Limits(max_connections=50))
    try:
        await setup_bot()
    except Exception:
        log.exception("Bot sozlashda xato")
    log.info("Tayyor. Adminlar: %s", sorted(ADMIN_IDS))
    poller = asyncio.create_task(poll_new())
    diag = asyncio.create_task(diagnose(ADMIN_IDS))
    yield
    poller.cancel()
    await asyncio.gather(poller, diag, return_exceptions=True)
    await http.aclose()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(CORSMiddleware, allow_origins=[SITE_URL, *EXTRA_ORIGINS],
                   allow_methods=["POST", "OPTIONS"], allow_headers=["Content-Type"], max_age=86400)


@app.api_route("/health", methods=["GET", "HEAD"])
@app.api_route("/", methods=["GET", "HEAD"])
async def health():
    return {"ok": True}


@app.post("/api")
async def api(request: Request, bg: BackgroundTasks):
    raw = await request.body()
    if len(raw) > 2_500_000:
        return fail("So‘rov hajmi juda katta.", 413)
    try:
        body = json.loads(raw)
        assert isinstance(body, dict)
    except Exception:
        return fail("Noto‘g‘ri so‘rov.")
    uid = str(body.get("uid") or "")
    if not UID_RE.fullmatch(uid):
        return fail("Noto‘g‘ri identifikator.")
    try:
        if body.get("action") == "list":
            return await api_list(uid)
        if body.get("action") == "submit":
            return await api_submit(body, uid, request, bg)
    except Exception:
        log.exception("API xatosi")
        return fail("Serverda xatolik. Birozdan keyin urinib ko‘ring.", 500)
    return fail("Noma’lum amal.")


@app.post("/telegram/webhook")
async def webhook(request: Request, bg: BackgroundTasks,
                  x_telegram_bot_api_secret_token: str | None = Header(default=None)):
    if not hmac.compare_digest(x_telegram_bot_api_secret_token or "", WEBHOOK_SECRET):
        raise HTTPException(status_code=403)
    bg.add_task(handle_update, await request.json())
    return {"ok": True}

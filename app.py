"""
TIFT murojaatlar tizimi — BITTA servis (tashqi bazasiz, ichki SQLite bilan):
  • Sayt uchun API (POST /api: "list", "submit")
  • Telegram bot (webhook) + admin panel (faqat ADMIN_IDS)
  • Statistika, muammolar tahlili va CSV eksport

Ishga tushirish (Render):  uvicorn app:app --host 0.0.0.0 --port $PORT
"""
import asyncio
import base64
import csv
import hashlib
import hmac
import html
import io
import json
import logging
import os
import re
import sqlite3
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
# 1. SOZLAMALAR (muhit o'zgaruvchilaridan)
# =====================================================================
def env(name, default=""):
    return os.environ.get(name, default).strip()


BOT_TOKEN = env("BOT_TOKEN", "8915020858:AAEs_gM1URC8EPW2Cs3qB84tJZHWckVWzN4")
SITE_URL = env("SITE_URL", "https://mellifluous-bavarois-f76fdc.netlify.app").rstrip("/")
PUBLIC_URL = (env("PUBLIC_URL") or env("RENDER_EXTERNAL_URL")).rstrip("/")
ADMIN_IDS = {int(x) for x in re.split(r"[,\s]+", env("ADMIN_IDS", "7139743221,1911574882")) if x.isdigit()}
EXTRA_ORIGINS = [o.strip().rstrip("/") for o in env("EXTRA_ORIGINS").split(",") if o.strip()]
DB_PATH = env("DB_PATH", "tift.db")

WEBHOOK_SECRET = hashlib.sha256(BOT_TOKEN.encode()).hexdigest()

STATUSES = {"Y": "Yangi", "J": "Jarayonda", "H": "Hal qilindi"}
EMOJI = {"Yangi": "🆕", "Jarayonda": "🟡", "Hal qilindi": "✅"}
SEC_NAMES = {"TTJ": "TTJ", "Bino": "O‘quv bino", "Lost": "Yo‘qolgan buyum"}
PAGE = 6
UID_RE = re.compile(r"[A-Za-z0-9\-]{16,64}")
TZ = timezone(timedelta(hours=5))  # Toshkent (UTC+5)

http: httpx.AsyncClient
h = html.escape


# =====================================================================
# 2. ICHKI BAZA (SQLite — tashqi baza shart emas)
# =====================================================================
def db_conn():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db_conn() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS murojaatlar (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                uid TEXT NOT NULL,
                name TEXT NOT NULL,
                kurs TEXT NOT NULL,
                phone TEXT NOT NULL,
                sec TEXT NOT NULL,
                place TEXT NOT NULL,
                cat TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT '',
                room TEXT NOT NULL DEFAULT '',
                subj TEXT NOT NULL,
                descr TEXT NOT NULL,
                photo TEXT,
                status TEXT NOT NULL DEFAULT 'Yangi',
                note TEXT NOT NULL DEFAULT '',
                complaint_history TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_mur_uid ON murojaatlar(uid)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_mur_status ON murojaatlar(status)")
        conn.commit()


def ts():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def row_to_dict(row):
    if not row:
        return None
    d = dict(row)
    if "complaint_history" in d and isinstance(d["complaint_history"], str):
        try:
            d["complaint_history"] = json.loads(d["complaint_history"])
        except Exception:
            d["complaint_history"] = []
    if "has_photo" in d:
        d["has_photo"] = bool(d["has_photo"])
    return d


def db_insert(data: dict) -> dict:
    now = ts()
    history = json.dumps([{"status": "Yangi", "at": now}], ensure_ascii=False)
    with db_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO murojaatlar
            (uid, name, kurs, phone, sec, place, cat, kind, room, subj, descr, photo, status, note, complaint_history, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Yangi', '', ?, ?, ?)
            """,
            (
                data["uid"], data["name"], data["kurs"], data["phone"],
                data["sec"], data["place"], data["cat"], data["kind"],
                data["room"], data["subj"], data["descr"], data["photo"],
                history, now, now,
            ),
        )
        mid = cur.lastrowid
        conn.commit()
    return db_get_card(mid)


def db_list_by_uid(uid: str) -> list[dict]:
    with db_conn() as conn:
        rows = conn.execute(
            """
            SELECT id, sec, place, cat, kind, room, subj, status, note,
                   complaint_history, created_at, updated_at
            FROM murojaatlar
            WHERE uid = ?
            ORDER BY id DESC
            LIMIT 100
            """,
            (uid,),
        ).fetchall()
    return [row_to_dict(r) for r in rows]


def db_get_card(mid: int) -> dict | None:
    with db_conn() as conn:
        row = conn.execute(
            """
            SELECT id, name, kurs, phone, sec, place, cat, kind, room, subj, descr,
                   status, note, (photo IS NOT NULL AND photo != '') AS has_photo, created_at
            FROM murojaatlar
            WHERE id = ?
            """,
            (mid,),
        ).fetchone()
    return row_to_dict(row)


def db_get_photo(mid: int) -> bytes | None:
    with db_conn() as conn:
        row = conn.execute("SELECT photo FROM murojaatlar WHERE id = ?", (mid,)).fetchone()
    if row and row["photo"] and "," in row["photo"]:
        try:
            return base64.b64decode(row["photo"].split(",", 1)[1])
        except Exception:
            log.exception("Rasmni dekodlashda xato (M-%s)", mid)
    return None


def db_list_admin(status_filter: str | None, offset: int, limit: int) -> list[dict]:
    with db_conn() as conn:
        if status_filter:
            rows = conn.execute(
                "SELECT id, subj, status FROM murojaatlar WHERE status = ? ORDER BY id DESC LIMIT ? OFFSET ?",
                (status_filter, limit, offset),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, subj, status FROM murojaatlar ORDER BY id DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
    return [dict(r) for r in rows]


def db_update(mid: int, *, status: str | None = None, note: str | None = None) -> bool:
    with db_conn() as conn:
        row = conn.execute(
            "SELECT status, note, complaint_history FROM murojaatlar WHERE id = ?", (mid,)
        ).fetchone()
        if not row:
            return False
        now = ts()
        new_status = status if status is not None else row["status"]
        new_note = note if note is not None else row["note"]
        try:
            history = json.loads(row["complaint_history"] or "[]")
        except Exception:
            history = []
        if status is not None and status != row["status"]:
            history.append({"status": status, "at": now})
        conn.execute(
            "UPDATE murojaatlar SET status = ?, note = ?, complaint_history = ?, updated_at = ? WHERE id = ?",
            (new_status, new_note, json.dumps(history, ensure_ascii=False), now, mid),
        )
        conn.commit()
    return True


def db_stats() -> dict:
    now_local = datetime.now(TZ)
    today_str = now_local.strftime("%Y-%m-%d")
    week_ago_utc = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S")

    with db_conn() as conn:
        total = conn.execute("SELECT COUNT(*) FROM murojaatlar").fetchone()[0]
        by_status = dict(conn.execute("SELECT status, COUNT(*) FROM murojaatlar GROUP BY status").fetchall())
        by_sec = dict(conn.execute("SELECT sec, COUNT(*) FROM murojaatlar GROUP BY sec").fetchall())
        top_cats = conn.execute(
            "SELECT cat, COUNT(*) AS n FROM murojaatlar GROUP BY cat ORDER BY n DESC, cat ASC LIMIT 5"
        ).fetchall()
        top_places = conn.execute(
            "SELECT place, COUNT(*) AS n FROM murojaatlar GROUP BY place ORDER BY n DESC, place ASC LIMIT 5"
        ).fetchall()
        last_7_days = conn.execute(
            "SELECT COUNT(*) FROM murojaatlar WHERE created_at >= ?", (week_ago_utc,)
        ).fetchone()[0]
        recent_rows = conn.execute(
            "SELECT created_at FROM murojaatlar WHERE created_at >= ?",
            ((datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%S"),),
        ).fetchall()

    today_count = 0
    for (c_at,) in recent_rows:
        try:
            dt = datetime.fromisoformat(c_at.replace("Z", "+00:00")).astimezone(TZ)
            if dt.strftime("%Y-%m-%d") == today_str:
                today_count += 1
        except Exception:
            pass

    return {
        "total": total,
        "today": today_count,
        "last_7_days": last_7_days,
        "by_status": by_status,
        "by_sec": by_sec,
        "top_cats": [(r["cat"], r["n"]) for r in top_cats],
        "top_places": [(r["place"], r["n"]) for r in top_places],
    }


def db_export_csv() -> bytes:
    with db_conn() as conn:
        rows = conn.execute(
            """
            SELECT id, name, kurs, phone, sec, place, kind, room, cat, subj, descr, status, note, created_at, updated_at
            FROM murojaatlar
            ORDER BY id DESC
            """
        ).fetchall()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "ID", "Ism", "Kurs", "Telefon", "Bo'lim", "Joy", "Turi", "Xona",
        "Kategoriya", "Mavzu", "Tavsif", "Holat", "Izoh", "Yuborilgan vaqt", "Yangilangan vaqt",
    ])
    for r in rows:
        writer.writerow([
            f"M-{r['id']}", r["name"], r["kurs"], fmt_phone(r["phone"]),
            SEC_NAMES.get(r["sec"], r["sec"]), r["place"], r["kind"], r["room"],
            r["cat"], r["subj"], r["descr"], r["status"], r["note"],
            fmt_dt(r["created_at"]), fmt_dt(r["updated_at"]),
        ])
    return buf.getvalue().encode("utf-8-sig")


# =====================================================================
# 3. TELEGRAM UCHUN YORDAMCHILAR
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
        data = r.json()
        if not data.get("ok"):
            log.warning("sendPhoto xato: %s", data.get("description"))
        return data
    except Exception as e:
        log.warning("sendPhoto xato: %s", e)
        return {"ok": False}


async def tg_doc(chat_id, content: bytes, filename: str, caption: str = ""):
    try:
        r = await http.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendDocument",
            data={"chat_id": str(chat_id), "caption": caption},
            files={"document": (filename, content, "text/csv")},
        )
        data = r.json()
        if not data.get("ok"):
            log.warning("sendDocument xato: %s", data.get("description"))
        return data
    except Exception as e:
        log.warning("sendDocument xato: %s", e)
        return {"ok": False}


def is_admin(user_id):
    return user_id in ADMIN_IDS


def btn(text, data=None, url=None):
    b = {"text": text}
    if url:
        b["url"] = url
    else:
        b["callback_data"] = data
    return b


def fmt_dt(s):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(TZ).strftime("%d.%m.%Y %H:%M")
    except Exception:
        return str(s)


def fmt_phone(p):
    p = str(p)
    return f"+998 {p[:2]} {p[2:5]} {p[5:7]} {p[7:]}" if len(p) == 9 else f"+998 {p}"


# =====================================================================
# 4. SAYT API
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
    if len(_hits) > 5000:
        for k in [k for k, v in _hits.items() if not v or now - v[-1] > window]:
            _hits.pop(k, None)
    return False


def get_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        return xff.split(",")[-1].strip()
    return request.client.host if request.client else "?"


def clean(v, n):
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", str(v or "")).strip()[:n]


def fail(msg, code=400):
    return JSONResponse({"ok": False, "error": msg}, status_code=code)


async def api_list(uid, request):
    if too_many(f"list:{get_ip(request)}", 60, 600):
        return fail("Juda ko‘p so‘rov yuborildi. Birozdan keyin urinib ko‘ring.", 429)
    rows = await asyncio.to_thread(db_list_by_uid, uid)
    return {"ok": True, "items": rows}


async def api_submit(body, uid, request, bg):
    if body.get("website"):  # honeypot
        return {"ok": True, "id": 0}

    ip = get_ip(request)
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
            return fail("Rasm formati noto‘g‘ri (faqat JPEG qo‘llab-quvvatlanadi).")
    else:
        photo = None

    rec = await asyncio.to_thread(db_insert, {
        "uid": uid, "name": name, "kurs": kurs, "phone": phone, "sec": sec,
        "place": place, "cat": cat, "kind": kind, "room": room,
        "subj": subj, "descr": descr, "photo": photo,
    })
    bg.add_task(notify_new, rec)
    return {"ok": True, "id": rec["id"]}


# =====================================================================
# 5. ADMINLARGA XABAR VA KARTOCHKALAR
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
    status_row = [
        btn(("✔ " if cur == name else "") + f"{EMOJI[name]} {name}", f"st:{i}:{c}")
        for c, name in STATUSES.items()
    ]
    extra = [btn("💬 Izoh", f"nt:{i}")]
    if r.get("has_photo"):
        extra.append(btn("🖼 Rasm", f"ph:{i}"))
    return {"inline_keyboard": [status_row, extra, [btn("🔙 Admin panel", "admin")]]}


async def notify_new(rec):
    """Yangi murojaatni barcha adminlarga yuboradi (kartochka + rasm)."""
    photo = await asyncio.to_thread(db_get_photo, rec["id"]) if rec.get("has_photo") else None

    async def one(admin_id):
        await tg("sendMessage", chat_id=admin_id, text=card(rec), parse_mode="HTML",
                 reply_markup=card_kb(rec))
        if photo:
            await tg_photo(admin_id, photo, f"M-{rec['id']} rasmi")

    await asyncio.gather(*(one(a) for a in ADMIN_IDS), return_exceptions=True)


# =====================================================================
# 6. BOT: MATNLAR, TUGMALAR
# =====================================================================
WELCOME_TEXT = (
    "👋 <b>TIFT murojaatlar botiga xush kelibsiz!</b>\n\n"
    "Bu yerda siz quyidagi masalalar bo‘yicha murojaat yuborishingiz mumkin:\n\n"
    "🏠 TTJ (Talabalar turar joyi)\n"
    "🏫 O‘quv binolar (1, 2 va 3-bino)\n"
    "🔎 Yo‘qolgan yoki topilgan buyumlar\n\n"
    "👇 Murojaat qoldirish uchun quyidagi tugma orqali saytga o‘ting:"
)
ABOUT_TEXT = (
    "ℹ️ <b>TIFT murojaatlar boti</b>\n\n"
    "Talabalar TTJ va o‘quv binolardagi muammolar, shuningdek yo‘qolgan "
    "buyumlar haqida rasmiy sayt orqali xabar berishadi.\n\n"
    "Yuborilgan murojaat holatini sayt ichidagi <b>«Murojaatlarim»</b> bo‘limida kuzatishingiz mumkin."
)


def main_kb(admin=False):
    rows = [[btn("📝 Murojaat yuborish", url=SITE_URL)], [btn("ℹ️ Bot haqida", "about")]]
    if admin:
        rows.append([btn("🛠 Admin panel", "admin")])
    return {"inline_keyboard": rows}


def back_kb():
    return {"inline_keyboard": [
        [btn("📝 Murojaat yuborish (Saytga o‘tish)", url=SITE_URL)],
        [btn("🔙 Orqaga", "start")],
    ]}


def panel_kb():
    return {"inline_keyboard": [
        [btn("🆕 Yangilar", "ls:Y:0"), btn("🟡 Jarayonda", "ls:J:0")],
        [btn("✅ Hal qilingan", "ls:H:0"), btn("📋 Hammasi", "ls:A:0")],
        [btn("📊 Statistika va tahlil", "stat"), btn("📥 CSV eksport", "export")],
        [btn("🌐 Sayt", url=SITE_URL)],
        [btn("🔙 Orqaga", "start")],
    ]}


async def send(chat_id, text, kb=None):
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    if kb:
        payload["reply_markup"] = kb
    return await tg("sendMessage", **payload)


async def show(cb, text, kb):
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
# 7. BOT: ADMIN PANEL VA TAHLIL
# =====================================================================
def pct(n, total):
    return round(n * 100 / total) if total else 0


async def show_panel(cb):
    st = await asyncio.to_thread(db_stats)
    by_s = st["by_status"]
    counts = (
        f"\n\n🆕 Yangi: <b>{by_s.get('Yangi', 0)}</b>"
        f"\n🟡 Jarayonda: <b>{by_s.get('Jarayonda', 0)}</b>"
        f"\n✅ Hal qilingan: <b>{by_s.get('Hal qilindi', 0)}</b>"
        f"\n📋 Jami: <b>{st['total']}</b> (bugun: <b>{st['today']}</b>)"
    )
    await show(cb, "🛠 <b>Admin panel</b>" + counts, panel_kb())


def format_analytics(st: dict) -> str:
    total = st["total"]
    if total == 0:
        return "📊 <b>Statistika va tahlil</b>\n\nHozircha murojaatlar yo‘q."

    by_s = st["by_status"]
    by_sec = st["by_sec"]
    solved = by_s.get("Hal qilindi", 0)

    lines = [
        "📊 <b>Statistika va tahlil</b>",
        "",
        f"📋 Jami: <b>{total}</b> · Bugun: <b>{st['today']}</b> · Oxirgi 7 kun: <b>{st['last_7_days']}</b>",
        f"📈 Hal qilinish darajasi: <b>{pct(solved, total)}%</b>",
        "",
        "<b>Holat bo‘yicha:</b>",
        *(f"{EMOJI[n]} {n}: <b>{by_s.get(n, 0)}</b> ({pct(by_s.get(n, 0), total)}%)" for n in STATUSES.values()),
        "",
        "<b>Bo‘limlar bo‘yicha:</b>",
        *(f"📂 {SEC_NAMES[s]}: <b>{by_sec.get(s, 0)}</b> ({pct(by_sec.get(s, 0), total)}%)" for s in SEC_NAMES),
    ]

    if st["top_cats"]:
        lines += ["", "<b>🔥 Eng ko‘p uchrayotgan muammolar:</b>"]
        for i, (cat, n) in enumerate(st["top_cats"], 1):
            lines.append(f"{i}. {h(cat)} — <b>{n} ta</b> ({pct(n, total)}%)")

    if st["top_places"]:
        lines += ["", "<b>📍 Eng ko‘p murojaat tushgan joylar:</b>"]
        for i, (place, n) in enumerate(st["top_places"], 1):
            lines.append(f"{i}. {h(place)} — <b>{n} ta</b> ({pct(n, total)}%)")

    return "\n".join(lines)


async def show_list(cb, code, offset):
    status_filter = None if code == "A" else STATUSES[code]
    rows = await asyncio.to_thread(db_list_admin, status_filter, offset, PAGE + 1)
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
    text = (
        f"📋 <b>{title}</b> ({offset + 1}–{offset + len(rows)}). Birini tanlang:"
        if rows else f"📭 <b>{title}</b> bo‘yicha murojaat yo‘q."
    )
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
        st = await asyncio.to_thread(db_stats)
        await show(cb, format_analytics(st), {"inline_keyboard": [
            [btn("🔄 Yangilash", "stat"), btn("📥 CSV", "export")],
            [btn("🔙 Admin panel", "admin")],
        ]})
    elif cmd == "export":
        await answer(cb_id, "CSV tayyorlanmoqda...")
        csv_bytes = await asyncio.to_thread(db_export_csv)
        stamp = datetime.now(TZ).strftime("%Y-%m-%d_%H-%M")
        await tg_doc(chat_id, csv_bytes, f"murojaatlar_{stamp}.csv", "📊 Barcha murojaatlar (CSV)")
    elif cmd == "ls" and len(parts) == 3 and parts[1] in {*STATUSES, "A"} and parts[2].isdigit():
        await answer(cb_id)
        await show_list(cb, parts[1], int(parts[2]))
    elif cmd == "op" and len(parts) == 2 and parts[1].isdigit():
        r = await asyncio.to_thread(db_get_card, int(parts[1]))
        if r:
            await answer(cb_id)
            await show(cb, card(r), card_kb(r))
        else:
            await answer(cb_id, "Murojaat topilmadi", True)
    elif cmd == "st" and len(parts) == 3 and parts[1].isdigit() and parts[2] in STATUSES:
        ok = await asyncio.to_thread(db_update, int(parts[1]), status=STATUSES[parts[2]])
        if not ok:
            await answer(cb_id, "Murojaat topilmadi", True)
            return
        await answer(cb_id, f"Holat: {STATUSES[parts[2]]}")
        r = await asyncio.to_thread(db_get_card, int(parts[1]))
        await show(cb, card(r), card_kb(r))
    elif cmd == "nt" and len(parts) == 2 and parts[1].isdigit():
        await answer(cb_id)
        await tg(
            "sendMessage",
            chat_id=chat_id,
            parse_mode="HTML",
            text=(
                f"💬 <b>M-{parts[1]}</b> uchun izoh yozing (shu xabarga javob tarzida).\n"
                f"Izohni o‘chirish uchun «-» yuboring."
            ),
            reply_markup={"force_reply": True, "input_field_placeholder": "Talabaga ko‘rinadigan izoh..."},
        )
    elif cmd == "ph" and len(parts) == 2 and parts[1].isdigit():
        await answer(cb_id)
        photo = await asyncio.to_thread(db_get_photo, int(parts[1]))
        if photo:
            await tg_photo(chat_id, photo, f"M-{parts[1]} rasmi")
        else:
            await send(chat_id, "Bu murojaatda rasm yo‘q.")
    else:
        await answer(cb_id)


# =====================================================================
# 8. BOT: UPDATE'LARNI QAYTA ISHLASH
# =====================================================================
NOTE_PROMPT = re.compile(r"M-(\d+) uchun izoh yozing")


async def on_message(m):
    chat = m.get("chat", {})
    if chat.get("type") != "private":
        return
    chat_id, user_id = chat["id"], m.get("from", {}).get("id", chat["id"])
    text = (m.get("text") or "").strip()
    admin = is_admin(user_id)

    reply = m.get("reply_to_message")
    if admin and reply and reply.get("from", {}).get("is_bot") and text:
        found = NOTE_PROMPT.search(reply.get("text", ""))
        if found:
            mid = int(found.group(1))
            note = "" if text == "-" else text[:500]
            ok = await asyncio.to_thread(db_update, mid, note=note)
            if not ok:
                await send(chat_id, "Murojaat topilmadi.")
            elif note == "":
                await send(chat_id, f"🗑 M-{mid} izohi o‘chirildi.")
            else:
                await send(chat_id, f"✅ M-{mid} izohi saqlandi.")
            return

    cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
    if cmd == "/admin" and admin:
        await send(chat_id, "🛠 <b>Admin panel</b>", panel_kb())
    elif cmd == "/site":
        await send(chat_id, f"🌐 Murojaat yuborish uchun saytga o‘ting:\n{SITE_URL}", main_kb(admin))
    elif cmd == "/about":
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
        await answer(cb["id"])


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
# 9. ILOVA
# =====================================================================
async def setup_bot():
    if not PUBLIC_URL:
        log.warning("PUBLIC_URL/RENDER_EXTERNAL_URL yo‘q — webhook o‘rnatilmadi.")
        return
    await tg("setWebhook", url=f"{PUBLIC_URL}/telegram/webhook", secret_token=WEBHOOK_SECRET,
             allowed_updates=["message", "callback_query"])
    await tg("setChatMenuButton", menu_button={"type": "commands"})
    base = [
        {"command": "start", "description": "Botni ishga tushirish"},
        {"command": "site", "description": "Murojaat yuborish sayti"},
        {"command": "about", "description": "Bot haqida ma'lumot"},
    ]
    await tg("setMyCommands", commands=base)
    for admin_id in ADMIN_IDS:
        await tg("setMyCommands", commands=base + [{"command": "admin", "description": "Admin panel"}],
                 scope={"type": "chat", "chat_id": admin_id})


@asynccontextmanager
async def lifespan(app):
    global http
    missing = [n for n, v in {"BOT_TOKEN": BOT_TOKEN, "ADMIN_IDS": ADMIN_IDS}.items() if not v]
    if missing:
        raise RuntimeError(f"Muhit o‘zgaruvchilari yetishmayapti: {', '.join(missing)}")
    init_db()
    http = httpx.AsyncClient(timeout=20, limits=httpx.Limits(max_connections=50))
    try:
        await setup_bot()
    except Exception:
        log.exception("Bot sozlashda xato")
    log.info("Tayyor (SQLite: %s). Adminlar: %s", DB_PATH, sorted(ADMIN_IDS))
    yield
    await http.aclose()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[SITE_URL, *EXTRA_ORIGINS],
    allow_methods=["POST", "OPTIONS"],
    allow_headers=["Content-Type"],
    max_age=86400,
)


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
            return await api_list(uid, request)
        if body.get("action") == "submit":
            return await api_submit(body, uid, request, bg)
    except Exception:
        log.exception("API xatosi")
        return fail("Serverda xatolik. Birozdan keyin urinib ko‘ring.", 500)
    return fail("Noma’lum amal.")


@app.post("/telegram/webhook")
async def webhook(
    request: Request,
    bg: BackgroundTasks,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
):
    if not hmac.compare_digest(x_telegram_bot_api_secret_token or "", WEBHOOK_SECRET):
        raise HTTPException(status_code=403)
    try:
        update = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    bg.add_task(handle_update, update)
    return {"ok": True}
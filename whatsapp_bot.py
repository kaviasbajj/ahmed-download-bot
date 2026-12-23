#!/usr/bin/env python3
"""بوت واتساب رسمي (WhatsApp Cloud API) لتحميل الوسائط العامة
ومعلومات حسابات تيك توك وإنستغرام العامة.

التشغيل يحتاج خادماً عاماً HTTPS يستقبل Webhook من Meta، ومتغيرات:
WHATSAPP_TOKEN, WHATSAPP_PHONE_NUMBER_ID, WHATSAPP_VERIFY_TOKEN
واختيارياً WHATSAPP_APP_SECRET للتحقق من توقيع الطلبات.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import mimetypes
import os
import re
import shutil
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import core

BASE_DIR = Path(__file__).resolve().parent
GRAPH_VERSION = os.getenv("WHATSAPP_GRAPH_VERSION", "v21.0").strip()
TOKEN = os.getenv("WHATSAPP_TOKEN", "").strip()
PHONE_NUMBER_ID = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "").strip()
VERIFY_TOKEN = os.getenv("WHATSAPP_VERIFY_TOKEN", "").strip()
APP_SECRET = os.getenv("WHATSAPP_APP_SECRET", "").strip()
PORT = int(os.getenv("PORT", "8080"))
CONNECTOR = os.getenv("WHATSAPP_CONNECTOR", "").strip()
ADMIN_NUMBERS = {re.sub(r"\D", "", x) for x in os.getenv("ADMIN_NUMBERS", "").split(",") if x.strip()}
DB_PATH = BASE_DIR / "bot.db"
MAX_VIDEO_BYTES = 16 * 1024 * 1024       # حد فيديو واتساب
MAX_AUDIO_BYTES = 16 * 1024 * 1024
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_DOCUMENT_BYTES = 100 * 1024 * 1024

_db_lock = threading.Lock()
_slots = threading.BoundedSemaphore(3)
_pending: dict[str, dict[str, Any]] = {}
_pending_lock = threading.Lock()
_awaiting: dict[str, str] = {}
_last: dict[str, float] = {}
_seen: dict[str, float] = {}

MENU_TEXT = (
    "هلا بيك ببوت التحميل والمعلومات 👋\n\n"
    "⬇️ دز رابط فيديو من تيك توك/إنستغرام/يوتيوب وغيرها وأحمّله إلك\n"
    "🎵 اكتب: تيك توك @username لمعلومات الحساب\n"
    "📸 اكتب: انستا @username لمعلومات الحساب\n"
    "⭐ اكتب: المفضلة | 🕘 اكتب: السجل | 📊 اكتب: احصائياتي\n\n"
    "حمّل بس المحتوى اللي تملكه أو عندك إذن باستخدامه. الحسابات الخاصة ما تنفتح."
)


# ---------------------------------------------------------------------------
# قاعدة البيانات
# ---------------------------------------------------------------------------

def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with _db_lock, db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users(
                wa_id TEXT PRIMARY KEY, name TEXT, first_seen INTEGER, last_seen INTEGER);
            CREATE TABLE IF NOT EXISTS downloads(
                id INTEGER PRIMARY KEY AUTOINCREMENT, wa_id TEXT, platform TEXT,
                title TEXT, url TEXT, kind TEXT, created INTEGER);
            CREATE TABLE IF NOT EXISTS favorites(
                id INTEGER PRIMARY KEY AUTOINCREMENT, wa_id TEXT, platform TEXT,
                title TEXT, url TEXT, created INTEGER, UNIQUE(wa_id, url));
            """
        )


def remember_user(wa_id: str, name: str = "") -> None:
    now = int(time.time())
    with _db_lock, db() as conn:
        conn.execute(
            "INSERT INTO users VALUES(?,?,?,?) ON CONFLICT(wa_id) DO UPDATE SET "
            "name=COALESCE(NULLIF(excluded.name,''),users.name), last_seen=excluded.last_seen",
            (wa_id, name, now, now),
        )


def record_download(wa_id: str, platform: str, title: str, url: str, kind: str) -> None:
    with _db_lock, db() as conn:
        conn.execute(
            "INSERT INTO downloads(wa_id,platform,title,url,kind,created) VALUES(?,?,?,?,?,?)",
            (wa_id, platform, title[:200], url, kind, int(time.time())),
        )


def add_favorite(wa_id: str, platform: str, title: str, url: str) -> bool:
    with _db_lock, db() as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO favorites(wa_id,platform,title,url,created) VALUES(?,?,?,?,?)",
            (wa_id, platform, title[:200], url, int(time.time())),
        )
        return cur.rowcount > 0


# ---------------------------------------------------------------------------
# WhatsApp Cloud API
# ---------------------------------------------------------------------------

def graph_url(path: str) -> str:
    return f"https://graph.facebook.com/{GRAPH_VERSION}/{path}"


def _auth(req: urllib.request.Request) -> None:
    if TOKEN:
        req.add_header("Authorization", f"Bearer {TOKEN}")
    elif CONNECTOR:
        import sys
        sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
        from dynamic_credentials import add_surrogate_to_request
        add_surrogate_to_request(req, CONNECTOR, allowed_hosts=["graph.facebook.com"])


def api_post(path: str, payload: dict[str, Any], timeout: int = 60) -> dict[str, Any]:
    req = urllib.request.Request(
        graph_url(path),
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    _auth(req)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:500]
        raise RuntimeError(f"WhatsApp API {exc.code}: {detail}") from exc


def recipient_field(to: str) -> dict[str, str]:
    """رقم هاتف يروح في to، ومعرّف BSUID (مثل IQ.123) يروح في recipient."""
    if to and not to.lstrip("+").isdigit():
        return {"recipient": to}
    return {"to": to}


def send_text(to: str, text: str) -> None:
    for i in range(0, max(len(text), 1), 3900):
        api_post(f"{PHONE_NUMBER_ID}/messages", {
            "messaging_product": "whatsapp", "recipient_type": "individual",
            **recipient_field(to), "type": "text",
            "text": {"preview_url": False, "body": text[i:i + 3900]},
        })


def send_buttons(to: str, body: str, buttons: list[tuple[str, str]]) -> None:
    """buttons: [(id, title<=20)] بحد أقصى 3 أزرار."""
    api_post(f"{PHONE_NUMBER_ID}/messages", {
        "messaging_product": "whatsapp", "recipient_type": "individual",
        **recipient_field(to), "type": "interactive",
        "interactive": {
            "type": "button",
            "body": {"text": body[:1024]},
            "action": {"buttons": [
                {"type": "reply", "reply": {"id": bid[:256], "title": title[:20]}}
                for bid, title in buttons[:3]
            ]},
        },
    })


def send_list(to: str, body: str, rows: list[tuple[str, str, str]]) -> None:
    """rows: [(id, title<=24, description<=72)]"""
    api_post(f"{PHONE_NUMBER_ID}/messages", {
        "messaging_product": "whatsapp", "recipient_type": "individual",
        **recipient_field(to), "type": "interactive",
        "interactive": {
            "type": "list",
            "body": {"text": body[:1024]},
            "action": {"button": "اختر", "sections": [{
                "title": "الخيارات",
                "rows": [{"id": rid[:200], "title": t[:24], "description": d[:72]}
                         for rid, t, d in rows[:10]],
            }]},
        },
    })


def upload_media(path: Path) -> str:
    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    boundary = uuid.uuid4().hex
    body = b""
    for name, value in (("messaging_product", "whatsapp"), ("type", mime)):
        body += (f"--{boundary}\r\nContent-Disposition: form-data; "
                 f'name="{name}"\r\n\r\n{value}\r\n').encode()
    body += (f"--{boundary}\r\nContent-Disposition: form-data; "
             f'name="file"; filename="{path.name}"\r\nContent-Type: {mime}\r\n\r\n').encode()
    body += path.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(
        graph_url(f"{PHONE_NUMBER_ID}/media"), data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    _auth(req)
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            return json.loads(resp.read().decode())["id"]
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:500]
        raise RuntimeError(f"رفع الوسائط فشل {exc.code}: {detail}") from exc


def send_media_file(to: str, path: Path, caption: str = "") -> str:
    size = path.stat().st_size
    suffix = path.suffix.lower()
    if suffix in {".mp4", ".3gp"} and size <= MAX_VIDEO_BYTES:
        kind = "video"
    elif suffix in {".mp3", ".m4a", ".ogg", ".aac", ".amr"} and size <= MAX_AUDIO_BYTES:
        kind = "audio"
    elif suffix in {".jpg", ".jpeg", ".png"} and size <= MAX_IMAGE_BYTES:
        kind = "image"
    elif size <= MAX_DOCUMENT_BYTES:
        kind = "document"
    else:
        raise RuntimeError("الملف أكبر من حد واتساب (100MB). جرّب جودة 480p.")
    media_id = upload_media(path)
    media: dict[str, Any] = {"id": media_id}
    if kind in {"video", "image", "document"} and caption:
        media["caption"] = caption[:1024]
    if kind == "document":
        media["filename"] = path.name
    api_post(f"{PHONE_NUMBER_ID}/messages", {
        "messaging_product": "whatsapp", "recipient_type": "individual",
        **recipient_field(to), "type": kind, kind: media,
    })
    return kind


def send_image_url(to: str, url: str, caption: str = "") -> None:
    api_post(f"{PHONE_NUMBER_ID}/messages", {
        "messaging_product": "whatsapp", "recipient_type": "individual",
        **recipient_field(to), "type": "image",
        "image": {"link": url, "caption": caption[:1024]},
    })


# ---------------------------------------------------------------------------
# منطق البوت
# ---------------------------------------------------------------------------

def store_pending(wa_id: str, url: str, info: dict[str, Any]) -> str:
    job_id = uuid.uuid4().hex[:10]
    with _pending_lock:
        cutoff = time.time() - 3600
        for key in [k for k, v in _pending.items() if v["created"] < cutoff]:
            _pending.pop(key, None)
        _pending[job_id] = {"wa_id": wa_id, "url": url, "info": info,
                            "created": time.time(),
                            "title": info.get("title") or "بدون عنوان",
                            "platform": core.platform_of(url)}
    return job_id


def present_url(to: str, url: str) -> None:
    send_text(to, "⏳ جاري فحص الرابط وجلب معلوماته…")
    try:
        info = core.probe_url(url)
    except Exception as exc:
        send_text(to, "⚠️ تعذر قراءة هذا الرابط. تأكد أنه عام وصحيح ومو خاص أو محمي.\n"
                      f"_{str(exc)[:250]}_")
        return
    job_id = store_pending(to, url, info)
    text = core.media_info_text(url, info)
    thumb = info.get("thumbnail")
    if thumb:
        try:
            send_image_url(to, thumb, text[:1000])
        except Exception:
            send_text(to, text)
    else:
        send_text(to, text)
    send_list(to, "اختر صيغة التحميل 👇", [
        (f"dl:{job_id}:best", "🎬 أفضل جودة", "فيديو MP4 بأعلى جودة متاحة"),
        (f"dl:{job_id}:720", "📺 جودة 720p", "حجم أصغر وجودة زينة"),
        (f"dl:{job_id}:480", "📱 جودة 480p", "الأسرع والأخف"),
        (f"dl:{job_id}:audio", "🎧 صوت MP3", "الصوت فقط"),
        (f"dl:{job_id}:thumb", "🖼️ الصورة المصغرة", "صورة غلاف الفيديو"),
        (f"fav:{job_id}", "⭐ حفظ بالمفضلة", "احفظ الرابط لوقت ثاني"),
    ])


def do_download(to: str, job_id: str, kind: str) -> None:
    with _pending_lock:
        job = _pending.get(job_id)
    if not job or job["wa_id"] != to:
        send_text(to, "انتهت صلاحية هذا الرابط، دزّه مرة ثانية.")
        return
    if not _slots.acquire(blocking=False):
        send_text(to, "⏳ أكو تحميلات جارية هسه، انتظر شوية وجرّب مرة ثانية.")
        return
    workdir = core.DOWNLOAD_ROOT / uuid.uuid4().hex
    workdir.mkdir(parents=True, exist_ok=True)
    try:
        send_text(to, "⬇️ جاري التحميل…")
        if kind == "thumb":
            path = core.download_thumbnail(job["url"], job["info"], workdir)
        else:
            path = core.download_media(job["url"], kind, workdir)
        if path.stat().st_size > MAX_DOCUMENT_BYTES:
            send_text(to, "⚠️ الملف أكبر من 100MB. جرّب جودة 480p أو الصوت.")
            return
        sent_kind = send_media_file(to, path, f"🎬 {job['title'][:200]}")
        record_download(to, job["platform"], job["title"], job["url"], kind)
        if sent_kind == "document" and kind not in {"audio", "thumb"}:
            send_text(to, "📄 دزيته كملف لأن حجمه أكبر من حد فيديو واتساب (16MB)، "
                          "الجودة نفسها بدون ضغط.")
    except Exception as exc:
        send_text(to, f"⚠️ فشل التحميل: {str(exc)[:300]}")
    finally:
        _slots.release()
        shutil.rmtree(workdir, ignore_errors=True)


def show_profile(to: str, platform: str, username: str) -> None:
    username = core.clean_username(username)
    if not username:
        send_text(to, "اكتب يوزر صحيح بدون مسافات، مثال: تيك توك @username")
        return
    send_text(to, f"⏳ جاري جلب معلومات @{username}…")
    try:
        profile = (core.fetch_tiktok_profile(username) if platform == "tiktok"
                   else core.fetch_instagram_profile(username))
    except Exception as exc:
        send_text(to, f"⚠️ {exc}")
        return
    text = core.profile_text(profile) + f"\n🔗 {profile['url']}"
    if profile.get("avatar"):
        try:
            send_image_url(to, profile["avatar"], text[:1000])
            if len(text) > 1000:
                send_text(to, text)
            return
        except Exception:
            pass
    send_text(to, text)


def list_items(to: str, favorites: bool) -> None:
    table = "favorites" if favorites else "downloads"
    with _db_lock, db() as conn:
        rows = conn.execute(
            f"SELECT platform,title,url FROM {table} WHERE wa_id=? ORDER BY id DESC LIMIT 10",
            (to,)).fetchall()
    if not rows:
        send_text(to, "ما عندك شي محفوظ بعد." if favorites else "ما عندك تحميلات بعد.")
        return
    title = "⭐ المفضلة" if favorites else "🕘 آخر التحميلات"
    lines = [title, ""] + [f"{i}. [{r['platform']}] {r['title'][:60]}\n{r['url']}"
                            for i, r in enumerate(rows, 1)]
    send_text(to, "\n".join(lines))


def stats(to: str) -> None:
    with _db_lock, db() as conn:
        d = conn.execute("SELECT COUNT(*) c FROM downloads WHERE wa_id=?", (to,)).fetchone()["c"]
        f = conn.execute("SELECT COUNT(*) c FROM favorites WHERE wa_id=?", (to,)).fetchone()["c"]
        text = f"📊 إحصائياتك\n⬇️ تحميلات: {d}\n⭐ بالمفضلة: {f}"
        if to in ADMIN_NUMBERS:
            u = conn.execute("SELECT COUNT(*) c FROM users").fetchone()["c"]
            ad = conn.execute("SELECT COUNT(*) c FROM downloads").fetchone()["c"]
            text += f"\n\n👑 الأدمن\n👥 المستخدمون: {u}\n⬇️ كل التحميلات: {ad}"
    send_text(to, text)


def handle_action(to: str, action: str) -> None:
    if action.startswith("dl:"):
        _, job_id, kind = action.split(":", 2)
        threading.Thread(target=do_download, args=(to, job_id, kind), daemon=True).start()
    elif action.startswith("fav:"):
        job_id = action.split(":", 1)[1]
        with _pending_lock:
            job = _pending.get(job_id)
        if job and job["wa_id"] == to:
            added = add_favorite(to, job["platform"], job["title"], job["url"])
            send_text(to, "⭐ انحفظ بالمفضلة." if added else "هو أصلاً بالمفضلة ⭐")
        else:
            send_text(to, "انتهت صلاحية الرابط، دزّه مرة ثانية.")
    elif action == "menu:tiktok":
        _awaiting[to] = "tiktok"
        send_text(to, "🎵 اكتب يوزر تيك توك، مثال: @username")
    elif action == "menu:instagram":
        _awaiting[to] = "instagram"
        send_text(to, "📸 اكتب يوزر إنستغرام، مثال: @username")
    elif action == "menu:download":
        send_text(to, "⬇️ دز رابط الفيديو مباشرة وأنا أفحصه.")
    else:
        send_menu(to)


def send_menu(to: str) -> None:
    send_buttons(to, MENU_TEXT[:1000], [
        ("menu:download", "⬇️ تحميل فيديو"),
        ("menu:tiktok", "🎵 تيك توك"),
        ("menu:instagram", "📸 إنستغرام"),
    ])


def handle_text(to: str, text: str) -> None:
    text = (text or "").strip()
    low = text.lower()
    url = core.extract_url(text)
    if url:
        _awaiting.pop(to, None)
        threading.Thread(target=present_url, args=(to, url), daemon=True).start()
        return
    if low in {"hi", "hello", "start", "/start", "مرحبا", "هلا", "السلام عليكم",
               "القائمة", "menu", "مساعدة", "help"}:
        _awaiting.pop(to, None)
        send_menu(to)
        return
    for prefix, platform in (("تيك توك", "tiktok"), ("tiktok", "tiktok"), ("/tiktok", "tiktok"),
                             ("انستا", "instagram"), ("إنستغرام", "instagram"),
                             ("انستغرام", "instagram"), ("instagram", "instagram"),
                             ("/instagram", "instagram")):
        if low.startswith(prefix):
            rest = text[len(prefix):].strip(" :")
            if rest:
                threading.Thread(target=show_profile, args=(to, platform, rest),
                                 daemon=True).start()
            else:
                _awaiting[to] = platform
                send_text(to, "اكتب اليوزر، مثال: @username")
            return
    if text in {"المفضلة", "مفضلة"}:
        list_items(to, True)
        return
    if text in {"السجل", "سجل"}:
        list_items(to, False)
        return
    if text in {"احصائياتي", "إحصائياتي", "احصائيات"}:
        stats(to)
        return
    if to in _awaiting:
        platform = _awaiting.pop(to)
        threading.Thread(target=show_profile, args=(to, platform, text), daemon=True).start()
        return
    username = core.clean_username(text)
    if username and " " not in text:
        send_buttons(to, f"@{username} — معلوماته على يا منصة؟", [
            (f"profile:tiktok:{username}", "🎵 تيك توك"),
            (f"profile:instagram:{username}", "📸 إنستغرام"),
        ])
        return
    send_menu(to)


def process_message(msg: dict[str, Any], contacts: list[dict[str, Any]]) -> None:
    to = msg.get("from") or msg.get("from_user_id") or ""
    msg_id = msg.get("id", "")
    if not to:
        return
    now = time.time()
    if msg_id:
        if msg_id in _seen:
            return
        _seen[msg_id] = now
        for key in [k for k, v in _seen.items() if now - v > 3600]:
            _seen.pop(key, None)
    if now - _last.get(to, 0) < 1.0:
        return
    _last[to] = now
    name = ""
    for contact in contacts:
        if contact.get("wa_id") == to:
            name = (contact.get("profile") or {}).get("name", "")
    remember_user(to, name)
    mtype = msg.get("type")
    try:
        if mtype == "text":
            handle_text(to, (msg.get("text") or {}).get("body", ""))
        elif mtype == "interactive":
            interactive = msg.get("interactive") or {}
            reply = interactive.get("button_reply") or interactive.get("list_reply") or {}
            action = reply.get("id", "")
            if action.startswith("profile:"):
                _, platform, username = action.split(":", 2)
                threading.Thread(target=show_profile, args=(to, platform, username),
                                 daemon=True).start()
            elif action:
                handle_action(to, action)
        else:
            send_text(to, "دز رابط فيديو أو اكتب «القائمة» حتى تشوف الخيارات.")
    except Exception as exc:
        print("handler error:", exc, flush=True)


# ---------------------------------------------------------------------------
# Webhook server
# ---------------------------------------------------------------------------

PRIVACY_HTML = """<!DOCTYPE html>
<html lang="ar" dir="rtl"><head><meta charset="utf-8">
<title>سياسة الخصوصية — Ahmed Download Bot</title></head><body>
<h1>سياسة الخصوصية</h1>
<p>Ahmed Download Bot بوت واتساب يساعد المستخدم على تحميل محتوى عام
يملك حق استخدامه، والاطلاع على معلومات عامة عن حسابات تيك توك وإنستغرام.</p>
<h2>البيانات التي نعالجها</h2>
<p>نعالج رقم هاتفك ورسائلك إلى البوت فقط للرد عليك وتنفيذ طلبك.
قد نحفظ سجل طلباتك ومفضلتك داخل قاعدة بيانات البوت لتحسين تجربتك،
ويمكنك طلب حذفها بمراسلة مالك البوت.</p>
<h2>المشاركة</h2>
<p>لا نبيع بياناتك ولا نشاركها مع أطراف ثالثة لأغراض تسويقية.
تتم معالجة الرسائل عبر منصة WhatsApp Business من Meta وفق سياساتها.</p>
<h2>التواصل</h2>
<p>لأي سؤال عن الخصوصية أو طلب حذف البيانات، تواصل مع مالك البوت
عبر الرقم نفسه الذي تراسل منه البوت.</p>
</body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        print(fmt % args, flush=True)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path.rstrip("/") in {"", "/health"}:
            self._reply(200, "ok")
            return
        if parsed.path.rstrip("/") == "/privacy":
            self._reply(200, PRIVACY_HTML, "text/html; charset=utf-8")
            return
        if parsed.path.rstrip("/") == "/webhook":
            qs = urllib.parse.parse_qs(parsed.query)
            mode = (qs.get("hub.mode") or [""])[0]
            token = (qs.get("hub.verify_token") or [""])[0]
            challenge = (qs.get("hub.challenge") or [""])[0]
            if mode == "subscribe" and VERIFY_TOKEN and hmac.compare_digest(token, VERIFY_TOKEN):
                self._reply(200, challenge)
            else:
                self._reply(403, "forbidden")
            return
        self._reply(404, "not found")

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path.rstrip("/") != "/webhook":
            self._reply(404, "not found")
            return
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(min(length, 2 * 1024 * 1024))
        if APP_SECRET:
            signature = self.headers.get("X-Hub-Signature-256", "")
            expected = "sha256=" + hmac.new(APP_SECRET.encode(), raw, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(signature, expected):
                self._reply(403, "bad signature")
                return
        self._reply(200, "EVENT_RECEIVED")
        try:
            payload = json.loads(raw.decode() or "{}")
        except ValueError:
            return
        for entry in payload.get("entry") or []:
            for change in entry.get("changes") or []:
                value = change.get("value") or {}
                contacts = value.get("contacts") or []
                for msg in value.get("messages") or []:
                    threading.Thread(target=process_message, args=(msg, contacts),
                                     daemon=True).start()

    def _reply(self, code: int, text: str,
               content_type: str = "text/plain; charset=utf-8") -> None:
        data = text.encode()
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def main() -> None:
    missing = [name for name, value in (
        ("WHATSAPP_TOKEN or WHATSAPP_CONNECTOR", TOKEN or CONNECTOR),
        ("WHATSAPP_PHONE_NUMBER_ID", PHONE_NUMBER_ID),
        ("WHATSAPP_VERIFY_TOKEN", VERIFY_TOKEN),
    ) if not value]
    if missing:
        raise SystemExit("ناقص متغيرات بيئة: " + ", ".join(missing))
    init_db()
    print(f"WhatsApp bot listening on :{PORT}  webhook=/webhook", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()

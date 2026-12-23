#!/usr/bin/env python3
"""نواة بوت واتساب لتحميل الوسائط العامة ومعلومات حسابات تيك توك وإنستغرام.

يعتمد على yt-dlp للتحميل من المنصات المدعومة، ويعرض فقط المعلومات العامة
التي تتيحها المنصة. لا يتجاوز الحسابات الخاصة أو حماية DRM.
"""
from __future__ import annotations

import html
import ipaddress
import json
import mimetypes
import os
import re
import socket
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from yt_dlp import YoutubeDL
    from yt_dlp.utils import DownloadError
except ImportError:  # يسمح بتشغيل الاختبارات دون تثبيت الحزمة
    YoutubeDL = None  # type: ignore
    DownloadError = Exception  # type: ignore

BASE_DIR = Path(__file__).resolve().parent




MAX_FILE_MB = max(5, min(100, int(os.getenv("MAX_FILE_MB", "100"))))
MAX_FILE_BYTES = MAX_FILE_MB * 1024 * 1024
COOKIES_FILE = os.getenv("COOKIES_FILE", "").strip()
DB_PATH = BASE_DIR / "bot.db"
DOWNLOAD_ROOT = BASE_DIR / "downloads"
DOWNLOAD_ROOT.mkdir(exist_ok=True)

ALLOWED_DOMAINS = (
    "tiktok.com", "instagram.com", "youtube.com", "youtu.be", "facebook.com",
    "fb.watch", "twitter.com", "x.com", "reddit.com", "redd.it",
    "pinterest.com", "pin.it", "snapchat.com", "vimeo.com",
    "dailymotion.com", "twitch.tv", "streamable.com",
)
URL_RE = re.compile(r"https?://[^\s<>()]+", re.I)
USERNAME_RE = re.compile(r"^[A-Za-z0-9._]{1,30}$")

_db_lock = threading.Lock()
_download_slots = threading.BoundedSemaphore(3)
_pending: dict[str, dict[str, Any]] = {}
_pending_lock = threading.Lock()
_awaiting: dict[int, str] = {}


def esc(value: Any) -> str:
    return str(value if value is not None else "")


def fmt_number(value: Any) -> str:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return "غير متاح"
    sign = "-" if n < 0 else ""
    n = abs(n)
    for limit, suffix in ((1_000_000_000, " مليار"), (1_000_000, " مليون"), (1_000, " ألف")):
        if n >= limit:
            text = f"{n / limit:.2f}".rstrip("0").rstrip(".")
            return f"{sign}{text}{suffix}"
    return f"{sign}{int(n):,}".replace(",", "٬")


def fmt_duration(seconds: Any) -> str:
    try:
        total = int(float(seconds))
    except (TypeError, ValueError):
        return "غير متاح"
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def fmt_date(timestamp: Any) -> str:
    try:
        return datetime.fromtimestamp(int(timestamp), timezone.utc).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OSError):
        return "غير متاح"


def clean_username(value: str) -> str:
    value = value.strip()
    value = re.sub(r"^https?://(www\.)?(tiktok\.com|instagram\.com)/@?", "", value, flags=re.I)
    value = value.split("/")[0].split("?")[0].lstrip("@").strip()
    return value if USERNAME_RE.fullmatch(value) else ""


def platform_of(url: str) -> str:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    names = [
        ("tiktok", "تيك توك"), ("instagram", "إنستغرام"), ("youtube", "يوتيوب"),
        ("youtu.be", "يوتيوب"), ("facebook", "فيسبوك"), ("fb.watch", "فيسبوك"),
        ("twitter", "إكس"), ("x.com", "إكس"), ("reddit", "ريديت"),
        ("pinterest", "بنترست"), ("snapchat", "سناب شات"), ("vimeo", "فيميو"),
        ("dailymotion", "ديلي موشن"), ("twitch", "تويتش"),
    ]
    return next((name for key, name in names if key in host), "منصة أخرى")


def validate_url(url: str) -> str | None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None
    host = parsed.hostname.lower().rstrip(".")
    if not any(host == d or host.endswith("." + d) for d in ALLOWED_DOMAINS):
        return None
    # حماية أساسية من الروابط الداخلية/SSRF
    try:
        infos = socket.getaddrinfo(host, None)
        for info in infos:
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
                return None
    except (OSError, ValueError):
        return None
    return url.rstrip(".,،؛)")


def extract_url(text: str) -> str | None:
    match = URL_RE.search(text or "")
    return validate_url(match.group(0)) if match else None


def http_get(url: str, headers: dict[str, str] | None = None, timeout: int = 25) -> bytes:
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return response.read(8 * 1024 * 1024)


BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept-Language": "ar,en-US;q=0.9,en;q=0.8",
}


# ---------------------------------------------------------------------------
# Telegram Bot API
# ---------------------------------------------------------------------------



def _find_dicts(obj: Any, key: str) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if isinstance(obj, dict):
        if isinstance(obj.get(key), dict):
            found.append(obj[key])
        for value in obj.values():
            found.extend(_find_dicts(value, key))
    elif isinstance(obj, list):
        for value in obj:
            found.extend(_find_dicts(value, key))
    return found


def parse_tiktok_profile_html(page: str, username: str) -> dict[str, Any] | None:
    """يستخرج بيانات الملف العام من JSON المضمّن في صفحة تيك توك."""
    blobs: list[Any] = []
    for pattern in (
        r'<script[^>]+id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>',
        r'<script[^>]+id="SIGI_STATE"[^>]*>(.*?)</script>',
        r'<script[^>]+id="__NEXT_DATA__"[^>]*>(.*?)</script>',
    ):
        match = re.search(pattern, page, re.S)
        if match:
            try:
                blobs.append(json.loads(html.unescape(match.group(1))))
            except json.JSONDecodeError:
                pass

    user_info = None
    items: list[dict[str, Any]] = []
    for blob in blobs:
        for candidate in _find_dicts(blob, "userInfo"):
            user = candidate.get("user") or {}
            if str(user.get("uniqueId", "")).lower() == username.lower():
                user_info = candidate
                break
        if user_info:
            # أحدث المنشورات إن ظهرت في بيانات الصفحة
            def collect_items(obj: Any) -> None:
                if isinstance(obj, dict):
                    if isinstance(obj.get("itemList"), list):
                        items.extend(x for x in obj["itemList"] if isinstance(x, dict))
                    for value in obj.values():
                        collect_items(value)
                elif isinstance(obj, list):
                    for value in obj:
                        collect_items(value)
            collect_items(blob)
            break

    if not user_info:
        return None
    user = user_info.get("user") or {}
    stats = user_info.get("statsV2") or user_info.get("stats") or {}
    recent = []
    seen: set[str] = set()
    for item in items:
        item_id = str(item.get("id") or "")
        if not item_id or item_id in seen:
            continue
        seen.add(item_id)
        item_stats = item.get("statsV2") or item.get("stats") or {}
        recent.append({
            "id": item_id,
            "desc": item.get("desc") or "بدون وصف",
            "create_time": item.get("createTime"),
            "plays": item_stats.get("playCount"),
            "likes": item_stats.get("diggCount"),
            "comments": item_stats.get("commentCount"),
            "shares": item_stats.get("shareCount"),
            "url": f"https://www.tiktok.com/@{user.get('uniqueId')}/video/{item_id}",
        })
        if len(recent) >= 5:
            break

    return {
        "platform": "tiktok",
        "username": user.get("uniqueId") or username,
        "name": user.get("nickname") or username,
        "bio": user.get("signature") or "",
        "avatar": user.get("avatarLarger") or user.get("avatarMedium") or user.get("avatarThumb"),
        "verified": bool(user.get("verified")),
        "private": bool(user.get("privateAccount")),
        "followers": stats.get("followerCount"),
        "following": stats.get("followingCount"),
        "posts": stats.get("videoCount"),
        "likes": stats.get("heartCount") or stats.get("heart"),
        "friends": stats.get("friendCount"),
        "country": user.get("region") or user.get("country") or "",
        "created": user.get("createTime"),
        "commerce": bool(user.get("commerceUserInfo")),
        "recent": recent,
        "url": f"https://www.tiktok.com/@{user.get('uniqueId') or username}",
    }


def fetch_tiktok_profile(username: str) -> dict[str, Any]:
    url = f"https://www.tiktok.com/@{urllib.parse.quote(username)}"
    page = http_get(url, BROWSER_HEADERS).decode("utf-8", "replace")
    profile = parse_tiktok_profile_html(page, username)
    if not profile:
        raise RuntimeError("تعذر قراءة بيانات الحساب؛ قد يكون غير موجود أو أن تيك توك حجب الطلب مؤقتاً.")
    return profile


# ---------------------------------------------------------------------------
# معلومات إنستغرام
# ---------------------------------------------------------------------------

def parse_instagram_profile(data: dict[str, Any], username: str) -> dict[str, Any] | None:
    user = ((data.get("data") or {}).get("user") or {})
    if not user:
        return None
    timeline = user.get("edge_owner_to_timeline_media") or {}
    recent = []
    for edge in (timeline.get("edges") or [])[:5]:
        node = edge.get("node") or {}
        captions = ((node.get("edge_media_to_caption") or {}).get("edges") or [])
        caption = ((captions[0].get("node") or {}).get("text") if captions else "") or "بدون وصف"
        recent.append({
            "caption": caption,
            "likes": (node.get("edge_liked_by") or node.get("edge_media_preview_like") or {}).get("count"),
            "comments": (node.get("edge_media_to_comment") or {}).get("count"),
            "timestamp": node.get("taken_at_timestamp"),
            "is_video": bool(node.get("is_video")),
            "views": node.get("video_view_count"),
            "url": f"https://www.instagram.com/p/{node.get('shortcode')}/" if node.get("shortcode") else "",
        })
    return {
        "platform": "instagram",
        "username": user.get("username") or username,
        "name": user.get("full_name") or username,
        "bio": user.get("biography") or "",
        "avatar": user.get("profile_pic_url_hd") or user.get("profile_pic_url"),
        "verified": bool(user.get("is_verified")),
        "private": bool(user.get("is_private")),
        "followers": (user.get("edge_followed_by") or {}).get("count"),
        "following": (user.get("edge_follow") or {}).get("count"),
        "posts": timeline.get("count"),
        "external_url": user.get("external_url") or "",
        "business": bool(user.get("is_business_account")),
        "category": user.get("category_name") or user.get("business_category_name") or "",
        "country": user.get("country_code") or "",
        "recent": recent,
        "url": f"https://www.instagram.com/{user.get('username') or username}/",
    }


def _parse_compact_count(value: str) -> int | None:
    value = value.replace(",", "").strip().upper()
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)([KMB]?)", value)
    if not match:
        return None
    multiplier = {"": 1, "K": 1_000, "M": 1_000_000, "B": 1_000_000_000}[match.group(2)]
    return int(float(match.group(1)) * multiplier)


def parse_instagram_profile_html(page: str, username: str) -> dict[str, Any] | None:
    """بديل احتياطي من بيانات Open Graph العامة إذا حُجب طلب API."""
    def meta(prop: str) -> str:
        match = re.search(
            rf'<meta[^>]+property="{re.escape(prop)}"[^>]+content="([^"]*)"',
            page,
        ) or re.search(
            rf'<meta[^>]+content="([^"]*)"[^>]+property="{re.escape(prop)}"',
            page,
        )
        return html.unescape(match.group(1)) if match else ""

    description = meta("og:description")
    counts = re.search(
        r"([\d,.]+[KMB]?)\s+Followers,\s*([\d,.]+[KMB]?)\s+Following,\s*([\d,.]+[KMB]?)\s+Posts",
        description,
        re.I,
    )
    if not counts:
        return None
    title = meta("og:title")
    name = re.sub(r"\s*\(@[^)]+\).*$", "", title).strip() or username
    return {
        "platform": "instagram",
        "username": username,
        "name": name,
        "bio": "",
        "avatar": meta("og:image") or None,
        "verified": False,
        "private": False,
        "followers": _parse_compact_count(counts.group(1)),
        "following": _parse_compact_count(counts.group(2)),
        "posts": _parse_compact_count(counts.group(3)),
        "external_url": "",
        "business": False,
        "category": "",
        "country": "",
        "recent": [],
        "url": f"https://www.instagram.com/{username}/",
        "limited": True,
    }


def fetch_instagram_profile(username: str) -> dict[str, Any]:
    url = "https://i.instagram.com/api/v1/users/web_profile_info/?username=" + urllib.parse.quote(username)
    headers = dict(BROWSER_HEADERS)
    headers.update({
        "x-ig-app-id": "936619743392459",
        "Accept": "application/json",
        "Referer": f"https://www.instagram.com/{username}/",
    })
    profile = None
    try:
        raw = http_get(url, headers)
        profile = parse_instagram_profile(json.loads(raw.decode("utf-8", "replace")), username)
    except (urllib.error.URLError, json.JSONDecodeError):
        profile = None
    if profile:
        return profile
    # إنستغرام يحجب API أحياناً بـ429؛ صفحة الملف العامة تعطي الأعداد الأساسية.
    try:
        page = http_get(
            f"https://www.instagram.com/{urllib.parse.quote(username)}/",
            {"User-Agent": "Mozilla/5.0", "Accept-Language": "en-US,en;q=0.9"},
        ).decode("utf-8", "replace")
        profile = parse_instagram_profile_html(page, username)
    except urllib.error.URLError:
        profile = None
    if not profile:
        raise RuntimeError("الحساب غير موجود أو إنستغرام حجب البيانات مؤقتاً؛ جرّب بعد قليل.")
    return profile




def profile_text(p: dict[str, Any]) -> str:
    is_tiktok = p["platform"] == "tiktok"
    title = "🎵 حساب تيك توك" if is_tiktok else "📸 حساب إنستغرام"
    verified = " ✅ موثّق" if p.get("verified") else ""
    privacy = "🔒 خاص" if p.get("private") else "🌍 عام"
    lines = [
        f"*{title}*{verified}",
        f"👤 *{esc(p.get('name'))}*  (@{esc(p.get('username'))})",
        f"الحالة: {privacy}",
        "",
        f"👥 المتابعون: *{fmt_number(p.get('followers'))}*",
        f"➡️ يتابع: *{fmt_number(p.get('following'))}*",
        f"🎬 المنشورات/الفيديوهات: *{fmt_number(p.get('posts'))}*",
    ]
    if is_tiktok:
        lines += [
            f"❤️ مجموع الإعجاب: *{fmt_number(p.get('likes'))}*",
            f"🤝 الأصدقاء: *{fmt_number(p.get('friends'))}*",
            f"🌐 البلد/المنطقة المعلنة: *{esc(p.get('country') or 'غير معلنة')}*",
            f"📅 تاريخ إنشاء الحساب: *{fmt_date(p.get('created'))}*",
        ]
        if p.get("commerce"):
            lines.append("🛍️ حساب تجاري/متجر")
    else:
        lines.append(f"🌐 البلد المعلن: *{esc(p.get('country') or 'غير معلن في البيانات العامة')}*")
        if p.get("business") or p.get("category"):
            lines.append(f"💼 نوع الحساب: {esc(p.get('category') or 'تجاري')}")
        if p.get("external_url"):
            lines.append(f"🔗 الرابط الخارجي: {esc(p['external_url'])}")
    if p.get("bio"):
        lines += ["", f"📝 *النبذة:*\n{esc(str(p['bio'])[:500])}"]

    recent = p.get("recent") or []
    if recent:
        lines += ["", "📌 *أحدث المنشورات الظاهرة:*"]
        for i, post in enumerate(recent, 1):
            if is_tiktok:
                lines.append(
                    f"{i}. {esc(str(post.get('desc'))[:90])}\n"
                    f"   ▶️ {fmt_number(post.get('plays'))} | ❤️ {fmt_number(post.get('likes'))} | "
                    f"💬 {fmt_number(post.get('comments'))} | 🔁 {fmt_number(post.get('shares'))}"
                )
            else:
                views = f" | ▶️ {fmt_number(post.get('views'))}" if post.get("views") is not None else ""
                lines.append(
                    f"{i}. {esc(str(post.get('caption'))[:90])}\n"
                    f"   ❤️ {fmt_number(post.get('likes'))} | 💬 {fmt_number(post.get('comments'))}{views}"
                )
        # معدل تفاعل تقريبي من أحدث المنشورات الظاهرة
        followers = p.get("followers")
        try:
            followers_n = float(followers)
            engagements = []
            for post in recent:
                likes = float(post.get("likes") or 0)
                comments = float(post.get("comments") or 0)
                engagements.append(likes + comments)
            if followers_n > 0 and engagements:
                rate = (sum(engagements) / len(engagements)) / followers_n * 100
                lines.append(f"\n📈 معدل تفاعل تقريبي لأحدث المنشورات: *{rate:.2f}%*")
        except (TypeError, ValueError, ZeroDivisionError):
            pass
    if p.get("limited"):
        lines.append("\n_هذه نسخة مختصرة لأن إنستغرام حجب البيانات التفصيلية مؤقتاً؛ الأعداد تقريبية._")
    lines.append("\n_الأرقام عامة وقد تتغير؛ البلد يظهر فقط إذا أعلنته المنصة._")
    return "\n".join(lines)




def ydl_options(**extra: Any) -> dict[str, Any]:
    options: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 30,
        "retries": 3,
        "fragment_retries": 3,
        "max_filesize": MAX_FILE_BYTES,
        "restrictfilenames": True,
        "http_headers": BROWSER_HEADERS,
    }
    if COOKIES_FILE and Path(COOKIES_FILE).is_file():
        # ملف كوكيز حساب المالك فقط، للمحتوى الذي يحق له الوصول إليه.
        options["cookiefile"] = COOKIES_FILE
    options.update(extra)
    return options


def require_ytdlp() -> None:
    if YoutubeDL is None:
        raise RuntimeError("حزمة yt-dlp غير مثبتة. نفّذ: pip install -r requirements.txt")


def probe_url(url: str) -> dict[str, Any]:
    require_ytdlp()
    with YoutubeDL(ydl_options(skip_download=True)) as ydl:
        info = ydl.extract_info(url, download=False)
    if not info:
        raise RuntimeError("لم أستطع قراءة هذا الرابط.")
    if info.get("_type") == "playlist" and info.get("entries"):
        entries = [e for e in info["entries"] if e]
        if entries:
            info = entries[0]
    return info




def media_info_text(url: str, info: dict[str, Any]) -> str:
    title = info.get("title") or "بدون عنوان"
    uploader = info.get("uploader") or info.get("channel") or info.get("creator") or "غير معروف"
    lines = [
        f"⬇️ *{esc(platform_of(url))}*",
        f"🎬 *{esc(str(title)[:220])}*",
        f"👤 الناشر: {esc(uploader)}",
        f"⏱️ المدة: {fmt_duration(info.get('duration'))}",
    ]
    stats = []
    if info.get("view_count") is not None:
        stats.append(f"▶️ {fmt_number(info['view_count'])}")
    if info.get("like_count") is not None:
        stats.append(f"❤️ {fmt_number(info['like_count'])}")
    if info.get("comment_count") is not None:
        stats.append(f"💬 {fmt_number(info['comment_count'])}")
    if stats:
        lines.append(" | ".join(stats))
    if info.get("upload_date"):
        raw = str(info["upload_date"])
        if len(raw) == 8:
            lines.append(f"📅 تاريخ النشر: {raw[:4]}-{raw[4:6]}-{raw[6:]}")
    lines += ["", "اختر صيغة التحميل. في تيك توك يختار البوت ملف المصدر المباشر، "
                  "وهو غالباً بدون العلامة المائية المضافة عند المشاركة."]
    return "\n".join(lines)




def format_selector(kind: str) -> str:
    if kind == "720":
        return "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/best[height<=720]/best"
    if kind == "480":
        return "bestvideo[height<=480][ext=mp4]+bestaudio[ext=m4a]/best[height<=480]/best"
    if kind == "audio":
        return "bestaudio/best"
    return "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best"


def download_media(url: str, kind: str, workdir: Path) -> Path:
    require_ytdlp()
    options = ydl_options(
        format=format_selector(kind),
        outtmpl=str(workdir / "%(title).80s-%(id)s.%(ext)s"),
        merge_output_format="mp4" if kind != "audio" else None,
    )
    if kind == "audio":
        options["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }]
    with YoutubeDL(options) as ydl:
        info = ydl.extract_info(url, download=True)
        requested = info.get("requested_downloads") or []
        for item in requested:
            filepath = item.get("filepath")
            if filepath and Path(filepath).is_file():
                return Path(filepath)
        filename = ydl.prepare_filename(info)
    candidates = [p for p in workdir.iterdir() if p.is_file() and not p.name.endswith(".part")]
    if not candidates:
        raise RuntimeError("اكتمل التحميل لكن لم أجد الملف الناتج.")
    # عند تحويل الصوت قد يتغير الامتداد إلى mp3
    expected = Path(filename)
    if kind == "audio":
        expected = expected.with_suffix(".mp3")
    if expected.is_file():
        return expected
    return max(candidates, key=lambda p: p.stat().st_size)


def download_thumbnail(url: str, info: dict[str, Any], workdir: Path) -> Path:
    thumbnail = info.get("thumbnail")
    if not thumbnail:
        raise RuntimeError("لا توجد صورة مصغرة متاحة لهذا الرابط.")
    data = http_get(thumbnail, BROWSER_HEADERS)
    ext = Path(urllib.parse.urlparse(thumbnail).path).suffix.lower()
    if ext not in {".jpg", ".jpeg", ".png", ".webp"}:
        ext = ".jpg"
    path = workdir / f"thumbnail{ext}"
    path.write_bytes(data)
    return path



import os
import re
import glob
import time
import shutil
import socket
import sqlite3
import tempfile
import threading
import queue
import logging
from urllib.parse import urlparse, unquote, urljoin
from ipaddress import ip_address

import requests
import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton, InputMediaDocument
from flask import Flask, jsonify
import yt_dlp

# ---------------- CONFIG ----------------
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_USERNAME = os.getenv("OWNER_USERNAME", "AnycontentDownloaderbot").strip().lstrip("@")
OWNER_ID_RAW = os.getenv("OWNER_ID", "").strip()
TUTORIALS_URL = os.getenv("TUTORIALS_URL", "").strip()
SUBSCRIBE_URL = os.getenv("SUBSCRIBE_URL", "https://youtube.com/@bubiloworld_1m").strip()

MAX_SEND_BYTES = 49 * 1024 * 1024
MAX_DOWNLOAD_BYTES = 500 * 1024 * 1024
CHUNK_SIZE = 1024 * 1024
DOWNLOAD_TIMEOUT = 180
MAX_QUEUE_SIZE = 10
MAX_GALLERY_FILES = 10
DATA_DIR = os.getenv("DATA_DIR", "data")
DB_PATH = os.path.join(DATA_DIR, "bot_stats.sqlite3")

URL_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)
USER_AGENT = "Mozilla/5.0 (compatible; AnycontentDownloaderBot/2.0)"

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is missing. Set it in Render Environment Variables.")

try:
    OWNER_ID = int(OWNER_ID_RAW) if OWNER_ID_RAW else None
except ValueError:
    OWNER_ID = None

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(message)s"
)
log = logging.getLogger("anycontent-downloader")

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML", threaded=True, num_threads=4)
app = Flask(__name__)
download_queue = queue.Queue(maxsize=MAX_QUEUE_SIZE)
stats_lock = threading.Lock()
started_at = time.time()


# ---------------- DATABASE ----------------
def db():
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS stats (
            key TEXT PRIMARY KEY,
            value INTEGER NOT NULL DEFAULT 0
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            first_seen INTEGER NOT NULL
        )
    """)
    conn.commit()
    return conn


def increment(key, amount=1):
    with stats_lock:
        conn = db()
        try:
            conn.execute(
                "INSERT INTO stats(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = value + excluded.value",
                (key, amount)
            )
            conn.commit()
        finally:
            conn.close()


def get_stat(key):
    conn = db()
    try:
        row = conn.execute("SELECT value FROM stats WHERE key=?", (key,)).fetchone()
        return row[0] if row else 0
    finally:
        conn.close()


def register_user(user):
    if not user:
        return
    conn = db()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO users(user_id, username, first_seen) VALUES(?, ?, ?)",
            (user.id, user.username or "", int(time.time()))
        )
        conn.execute(
            "UPDATE users SET username=? WHERE user_id=?",
            (user.username or "", user.id)
        )
        conn.commit()
    finally:
        conn.close()


def user_count():
    conn = db()
    try:
        return conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    finally:
        conn.close()


# ---------------- WEB HEALTH ----------------
@app.get("/")
def home():
    return "Anycontent Downloader Bot is running", 200


@app.get("/health")
def health():
    return jsonify(status="ok", service="Anycontent Downloader Bot",
                   queue_size=download_queue.qsize()), 200


def run_web():
    port = int(os.getenv("PORT", "10000"))
    app.run(host="0.0.0.0", port=port, use_reloader=False, threaded=True)


# ---------------- SECURITY / HELPERS ----------------
def is_owner(user):
    if not user:
        return False
    if OWNER_ID is not None:
        return user.id == OWNER_ID
    return bool(user.username and user.username.lower() == OWNER_USERNAME.lower())


def safe_name(name):
    name = os.path.basename(name or "download.bin")
    name = re.sub(r'[\\/*?:"<>|]+', "_", name).strip(" .")
    return (name or "download.bin")[:160]


def validate_public_url(url):
    """Allow only HTTP(S) URLs resolving to public IP addresses."""
    try:
        parsed = urlparse(url)
        if parsed.scheme.lower() not in ("http", "https"):
            return False
        if not parsed.hostname or parsed.username or parsed.password:
            return False
        host = parsed.hostname.encode("idna").decode("ascii")
        if host.lower() in {"localhost", "localhost.localdomain"}:
            return False
        try:
            addresses = {ip_address(host)}
        except ValueError:
            port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
            addresses = {
                ip_address(item[4][0])
                for item in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            }
        return bool(addresses) and all(
            address.is_global for address in addresses
        )
    except (ValueError, OSError, UnicodeError):
        return False


def get_files(folder):
    result = []
    for path in glob.glob(os.path.join(folder, "**", "*"), recursive=True):
        if os.path.isfile(path) and not path.endswith((".part", ".ytdl")):
            result.append(path)
    return result


def make_link_button(url):
    keyboard = InlineKeyboardMarkup()
    path = urlparse(url).path.lower()
    ext = os.path.splitext(path)[1]
    direct_exts = {
        ".zip", ".rar", ".7z", ".pdf", ".jpg", ".jpeg", ".png",
        ".webp", ".gif", ".mp4", ".mov", ".mkv", ".mp3", ".wav",
        ".apk", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
        ".txt", ".csv", ".epub", ".webm"
    }
    label = "⬇️ ফাইল খুলুন" if ext in direct_exts else "🔗 মূল লিংক খুলুন"
    keyboard.add(InlineKeyboardButton(label, url=url))
    return keyboard


def send_fallback(chat_id, url, reason):
    increment("fallback")
    bot.send_message(
        chat_id,
        f"⚠️ {reason}\n\nবট সরাসরি ফাইল পাঠাতে পারেনি। মূল লিংকটি ব্যবহার করো।",
        reply_markup=make_link_button(url),
        disable_web_page_preview=True
    )


# ---------------- DOWNLOAD ENGINES ----------------
def ytdlp_download(url, folder, status_message=None):
    last_update = [0]

    def progress_hook(data):
        if data.get("status") != "downloading" or not status_message:
            return
        now = time.time()
        if now - last_update[0] < 4:
            return
        last_update[0] = now
        percent = data.get("_percent_str", "").strip()
        speed = data.get("_speed_str", "").strip()
        try:
            bot.edit_message_text(
                f"⬇️ Download হচ্ছে… {percent} {speed}",
                status_message.chat.id,
                status_message.message_id
            )
        except Exception:
            pass

    options = {
        "outtmpl": os.path.join(folder, "%(title).80B-%(id)s.%(ext)s"),
        "format": "best[ext=mp4]/best",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "retries": 2,
        "fragment_retries": 2,
        "socket_timeout": 25,
        "max_filesize": MAX_DOWNLOAD_BYTES,
        "overwrites": True,
        "progress_hooks": [progress_hook],
    }
    try:
        with yt_dlp.YoutubeDL(options) as downloader:
            downloader.download([url])
        files = get_files(folder)
        return max(files, key=os.path.getsize) if files else None
    except Exception as exc:
        log.info("yt-dlp could not download URL: %s", type(exc).__name__)
        return None


def gallery_download(url, folder):
    try:
        import gallery_dl  # noqa: F401
        import subprocess
        result = subprocess.run(
            [os.sys.executable, "-m", "gallery_dl", "--no-mtime", "-D", folder, url],
            capture_output=True, text=True, timeout=DOWNLOAD_TIMEOUT, check=False
        )
        files = get_files(folder)
        if result.returncode != 0 and not files:
            return []
        return sorted(files, key=os.path.getsize, reverse=True)[:MAX_GALLERY_FILES]
    except Exception as exc:
        log.info("gallery-dl could not download URL: %s", type(exc).__name__)
        return []


def direct_download(url, folder):
    """Download a public direct file URL, validating each redirect."""
    current_url = url
    try:
        with requests.Session() as session:
            session.headers.update({"User-Agent": USER_AGENT})
            response = None
            for _ in range(6):
                if not validate_public_url(current_url):
                    return None
                response = session.get(
                    current_url, stream=True, allow_redirects=False, timeout=(12, 35)
                )
                if response.is_redirect or response.is_permanent_redirect:
                    location = response.headers.get("Location")
                    response.close()
                    if not location:
                        return None
                    current_url = urljoin(current_url, location)
                    continue
                response.raise_for_status()
                break
            else:
                return None

            with response:
                content_type = response.headers.get("Content-Type", "").lower()
                if "text/html" in content_type:
                    return None
                length = response.headers.get("Content-Length")
                if length and length.isdigit() and int(length) > MAX_DOWNLOAD_BYTES:
                    return None

                filename = ""
                disposition = response.headers.get("Content-Disposition", "")
                match = re.search(
                    r"""filename\*?=(?:UTF-8'')?["']?([^"';]+)""",
                    disposition, re.IGNORECASE
                )
                if match:
                    filename = unquote(match.group(1))
                if not filename:
                    filename = os.path.basename(urlparse(current_url).path) or "download.bin"

                path = os.path.join(folder, safe_name(filename))
                total = 0
                with open(path, "wb") as output:
                    for chunk in response.iter_content(chunk_size=CHUNK_SIZE):
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > MAX_DOWNLOAD_BYTES:
                            output.close()
                            os.remove(path)
                            return None
                        output.write(chunk)
                return path if total else None
    except (requests.RequestException, OSError, ValueError) as exc:
        log.info("Direct download failed: %s", type(exc).__name__)
        return None


# ---------------- TELEGRAM DELIVERY ----------------
def send_one_file(chat_id, path, original_url):
    size = os.path.getsize(path)
    if size <= 0:
        return False
    if size > MAX_SEND_BYTES:
        send_fallback(chat_id, original_url, "ফাইলটি Telegram-এর সাধারণ Bot API আপলোড সীমার চেয়ে বড়।")
        return False
    try:
        with open(path, "rb") as handle:
            bot.send_document(
                chat_id, handle, visible_file_name=safe_name(path),
                caption=f"✅ Downloaded Successfully!\nPower by: @{OWNER_USERNAME}",
                timeout=180
            )
        increment("success")
        return True
    except Exception as exc:
        log.exception("Telegram upload failed: %s", type(exc).__name__)
        send_fallback(chat_id, original_url, "Telegram-এ ফাইল পাঠানো যায়নি।")
        return False


def send_gallery(chat_id, paths, original_url):
    paths = [p for p in paths if os.path.isfile(p)]
    if not paths:
        send_fallback(chat_id, original_url, "কোনো ফাইল পাওয়া যায়নি।")
        return
    # Telegram media groups support at most 10 items; use documents to preserve files.
    for start in range(0, min(len(paths), MAX_GALLERY_FILES), 10):
        batch = paths[start:start + 10]
        valid = [p for p in batch if os.path.getsize(p) <= MAX_SEND_BYTES]
        oversized = [p for p in batch if os.path.getsize(p) > MAX_SEND_BYTES]
        if valid:
            try:
                media = []
                handles = []
                try:
                    for path in valid:
                        handle = open(path, "rb")
                        handles.append(handle)
                        media.append(InputMediaDocument(
                            media=handle,
                            caption="✅ Downloaded Successfully!\nPower by: @" + OWNER_USERNAME
                            if len(media) == 0 else None
                        ))
                    bot.send_media_group(chat_id, media, timeout=180)
                    increment("success", len(valid))
                finally:
                    for handle in handles:
                        handle.close()
            except Exception as exc:
                log.exception("Gallery upload failed: %s", type(exc).__name__)
                for path in valid:
                    send_one_file(chat_id, path, original_url)
        if oversized:
            send_fallback(chat_id, original_url, "গ্যালারির কিছু ফাইল Telegram আপলোড সীমার চেয়ে বড়।")


# ---------------- DOWNLOAD WORKER ----------------
def process_job(message, url):
    folder = tempfile.mkdtemp(prefix="anycontent_")
    status = None
    try:
        status = bot.send_message(message.chat.id, "🔎 লিংক পরীক্ষা করছি…")
        file_path = ytdlp_download(url, folder, status)
        if file_path:
            send_one_file(message.chat.id, file_path, url)
            return

        gallery_files = gallery_download(url, folder)
        if gallery_files:
            send_gallery(message.chat.id, gallery_files, url)
            return

        file_path = direct_download(url, folder)
        if file_path:
            send_one_file(message.chat.id, file_path, url)
            return

        send_fallback(message.chat.id, url, "এই লিংকটি সমর্থিত নয় অথবা ডাউনলোড করা যায়নি।")
    except Exception:
        increment("errors")
        log.exception("Unexpected download job failure")
        try:
            send_fallback(message.chat.id, url, "ডাউনলোডের সময় সমস্যা হয়েছে।")
        except Exception:
            pass
    finally:
        if status:
            try:
                bot.delete_message(message.chat.id, status.message_id)
            except Exception:
                pass
        shutil.rmtree(folder, ignore_errors=True)


def worker():
    while True:
        item = download_queue.get()
        try:
            if item is None:
                return
            message, url = item
            process_job(message, url)
        finally:
            download_queue.task_done()


# ---------------- COMMANDS ----------------
@bot.message_handler(commands=["start", "help"])
def start(message):
    register_user(message.from_user)
    keyboard = InlineKeyboardMarkup()
    if SUBSCRIBE_URL:
        keyboard.add(InlineKeyboardButton("📢 Subscribe Channel", url=SUBSCRIBE_URL))
    if TUTORIALS_URL:
        keyboard.add(InlineKeyboardButton("📚 All Tutorials", url=TUTORIALS_URL))
    if OWNER_USERNAME:
        keyboard.add(InlineKeyboardButton("👤 Contact Owner", url=f"https://t.me/{OWNER_USERNAME}"))
    bot.send_message(
        message.chat.id,
        "👋 <b>Anycontent Downloader Bot</b>\n\n"
        "একটি public link পাঠাও। সমর্থিত হলে বট ফাইল Telegram-এ পাঠানোর চেষ্টা করবে। "
        "না পারলে মূল লিংক দেবে।\n\n"
        "শুধু নিজের বা ডাউনলোডের অনুমতি থাকা public content ব্যবহার করো। "
        "Login, private বা paywall access bypass করা হয় না।",
        reply_markup=keyboard
    )


@bot.message_handler(commands=["stats"])
def stats_command(message):
    register_user(message.from_user)
    uptime = int(time.time() - started_at)
    bot.reply_to(
        message,
        "<b>📊 Bot Statistics</b>\n"
        f"Requests: {get_stat('requests')}\n"
        f"Successful sends: {get_stat('success')}\n"
        f"Fallback links: {get_stat('fallback')}\n"
        f"Errors: {get_stat('errors')}\n"
        f"Known users: {user_count()}\n"
        f"Queue: {download_queue.qsize()}/{MAX_QUEUE_SIZE}\n"
        f"Process uptime: {uptime // 3600}h {(uptime % 3600) // 60}m"
    )


@bot.message_handler(commands=["status"])
def status_command(message):
    if not is_owner(message.from_user):
        bot.reply_to(message, "এই কমান্ডটি শুধু Admin ব্যবহার করতে পারবেন।")
        return
    uptime = int(time.time() - started_at)
    bot.reply_to(
        message,
        "<b>🛠 Admin Status</b>\n"
        f"Service: Online\nQueue: {download_queue.qsize()}/{MAX_QUEUE_SIZE}\n"
        f"Users: {user_count()}\nRequests: {get_stat('requests')}\n"
        f"Success: {get_stat('success')}\nFallback: {get_stat('fallback')}\n"
        f"Errors: {get_stat('errors')}\n"
        f"Uptime: {uptime // 3600}h {(uptime % 3600) // 60}m"
    )


@bot.message_handler(commands=["queue"])
def queue_command(message):
    bot.reply_to(message, f"⏳ বর্তমানে Queue-তে {download_queue.qsize()}টি কাজ আছে।")


# ---------------- URL HANDLER ----------------
@bot.message_handler(
    func=lambda m: bool(URL_RE.search(m.text or "")),
    content_types=["text"]
)
def handle_link(message):
    register_user(message.from_user)
    match = URL_RE.search(message.text or "")
    url = match.group(0).rstrip(".,);]")

    if not validate_public_url(url):
        bot.reply_to(message, "⚠️ নিরাপত্তার কারণে এই URL গ্রহণ করা হয়নি।")
        return

    increment("requests")
    try:
        download_queue.put_nowait((message, url))
        bot.reply_to(
            message,
            f"✅ Download request Queue-তে যোগ হয়েছে।\n"
            f"বর্তমান অপেক্ষমাণ কাজ: {download_queue.qsize()}/{MAX_QUEUE_SIZE}"
        )
    except queue.Full:
        bot.reply_to(message, "⏳ Queue পূর্ণ। কিছুক্ষণ পরে আবার চেষ্টা করো।")


@bot.message_handler(func=lambda m: True, content_types=["text"])
def other_text(message):
    register_user(message.from_user)
    bot.reply_to(message, "একটি public URL পাঠাও। সাহায্যের জন্য /help ব্যবহার করো।")


# ---------------- START ----------------
if __name__ == "__main__":
    db().close()
    threading.Thread(target=run_web, daemon=True, name="health-web").start()
    threading.Thread(target=worker, daemon=True, name="download-worker").start()
    log.info("Anycontent Downloader Bot starting")
    bot.infinity_polling(skip_pending=True, timeout=30, long_polling_timeout=30)
                        

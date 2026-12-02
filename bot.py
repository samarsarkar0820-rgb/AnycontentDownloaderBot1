import os
import re
import glob
import shutil
import tempfile
import subprocess
import sys
import time
import threading
from urllib.parse import urlparse, unquote

import requests
import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton
from flask import Flask
import yt_dlp

# -------------------- CONFIG --------------------
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_USERNAME = os.getenv("OWNER_USERNAME", "AnycontentDownloaderbot").strip().lstrip("@")
OWNER_ID_RAW = os.getenv("OWNER_ID", "").strip()
TUTORIALS_URL = os.getenv("TUTORIALS_URL", "").strip()
SUBSCRIBE_URL = os.getenv(
    "SUBSCRIBE_URL",
    "https://youtube.com/@bubiloworld_1m?feature=shared"
).strip()

MAX_SEND_BYTES = 49 * 1024 * 1024
MAX_DOWNLOAD_BYTES = 2 * 1024 * 1024 * 1024
CHUNK_SIZE = 1024 * 1024
DOWNLOAD_TIMEOUT = 180
URL_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is missing. Add it in Render Environment Variables.")

try:
    OWNER_ID = int(OWNER_ID_RAW) if OWNER_ID_RAW else None
except ValueError:
    OWNER_ID = None

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")
app = Flask(__name__)

# One download at a time to reduce pressure on free hosting.
download_lock = threading.Lock()
stats_lock = threading.Lock()
stats = {
    "requests": 0,
    "success": 0,
    "fallback": 0,
    "errors": 0,
    "started_at": time.time(),
}


# -------------------- WEB SERVICE --------------------
@app.get("/")
def home():
    return "Anycontent Downloader Bot is running", 200


@app.get("/health")
def health():
    return {"status": "ok", "service": "Anycontent Downloader Bot"}, 200


def keep_alive():
    port = int(os.getenv("PORT", "10000"))
    app.run(host="0.0.0.0", port=port, use_reloader=False)


# -------------------- HELPERS --------------------
def is_owner(user):
    if not user:
        return False
    if OWNER_ID is not None:
        return user.id == OWNER_ID
    return bool(user.username and user.username.lower() == OWNER_USERNAME.lower())


def safe_name(name):
    name = os.path.basename(name or "download.bin")
    name = re.sub(r'[\\/*?:"<>|]+', "_", name).strip(" .")
    return (name or "download.bin")[:180]


def make_link_button(url):
    keyboard = InlineKeyboardMarkup()
    path = urlparse(url).path.lower()
    ext = os.path.splitext(path)[1]
    direct_extensions = {
        ".zip", ".rar", ".7z", ".pdf", ".jpg", ".jpeg", ".png",
        ".webp", ".gif", ".mp4", ".mov", ".mkv", ".mp3", ".wav",
        ".apk", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
        ".txt", ".csv", ".epub", ".webm"
    }
    label = "⬇️ ফাইল ডাউনলোড করুন" if ext in direct_extensions else "🔗 মূল লিংক খুলুন"
    keyboard.add(InlineKeyboardButton(label, url=url))
    return keyboard


def send_fallback(chat_id, url, reason):
    with stats_lock:
        stats["fallback"] += 1
    bot.send_message(
        chat_id,
        f"⚠️ {reason}\n\n"
        "বট সরাসরি ফাইল পাঠাতে পারেনি। নিচের লিংকে চাপ দিয়ে মূল সাইট বা ফাইল খুলে চেষ্টা করো।",
        reply_markup=make_link_button(url),
        disable_web_page_preview=True
    )


def get_files(folder):
    return [
        path for path in glob.glob(os.path.join(folder, "**", "*"), recursive=True)
        if os.path.isfile(path)
    ]


# -------------------- DIRECT FILE DOWNLOAD --------------------
def direct_download(url, folder):
    """Download a direct, publicly accessible file URL."""
    try:
        headers = {"User-Agent": "Mozilla/5.0"}
        with requests.get(
            url,
            stream=True,
            allow_redirects=True,
            timeout=(15, 45),
            headers=headers
        ) as response:
            response.raise_for_status()

            content_type = response.headers.get("Content-Type", "").lower()
            if "text/html" in content_type:
                return None

            content_length = response.headers.get("Content-Length")
            if content_length:
                try:
                    if int(content_length) > MAX_DOWNLOAD_BYTES:
                        return None
                except ValueError:
                    pass

            filename = ""
            content_disposition = response.headers.get("Content-Disposition", "")
            match = re.search(
                r"""filename\*?=(?:UTF-8'')?["']?([^"';]+)""",
                content_disposition,
                re.IGNORECASE
            )
            if match:
                filename = unquote(match.group(1))

            if not filename:
                filename = os.path.basename(urlparse(response.url).path) or "download.bin"

            file_path = os.path.join(folder, safe_name(filename))
            downloaded = 0

            with open(file_path, "wb") as output:
                for chunk in response.iter_content(chunk_size=CHUNK_SIZE):
                    if not chunk:
                        continue
                    downloaded += len(chunk)
                    if downloaded > MAX_DOWNLOAD_BYTES:
                        output.close()
                        try:
                            os.remove(file_path)
                        except OSError:
                            pass
                        return None
                    output.write(chunk)

            return file_path if downloaded > 0 else None

    except (requests.RequestException, OSError, ValueError):
        return None


# -------------------- YT-DLP --------------------
def ytdlp_download(url, folder):
    options = {
        "outtmpl": os.path.join(folder, "%(title).100B-%(id)s.%(ext)s"),
        "format": "best[ext=mp4]/best",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "retries": 2,
        "socket_timeout": 25,
        "max_filesize": MAX_DOWNLOAD_BYTES,
        "overwrites": True,
    }

    try:
        with yt_dlp.YoutubeDL(options) as downloader:
            downloader.download([url])

        files = get_files(folder)
        return max(files, key=os.path.getsize) if files else None

    except Exception:
        return None


# -------------------- GALLERY-DL --------------------
def gallery_download(url, folder):
    """Try gallery-dl for supported public image/gallery pages."""
    try:
        result = subprocess.run(
            [
                sys.executable, "-m", "gallery_dl",
                "--no-mtime",
                "-D", folder,
                url
            ],
            capture_output=True,
            text=True,
            timeout=DOWNLOAD_TIMEOUT,
            check=False
        )

        files = get_files(folder)
        if result.returncode != 0 and not files:
            return []
        return files[:10]

    except (subprocess.SubprocessError, OSError):
        return []


# -------------------- TELEGRAM SENDING --------------------
def send_file(message, file_path, original_url):
    try:
        size = os.path.getsize(file_path)
    except OSError:
        send_fallback(message.chat.id, original_url, "ডাউনলোড করা ফাইলটি পাওয়া যায়নি।")
        return False

    if size > MAX_SEND_BYTES:
        send_fallback(
            message.chat.id,
            original_url,
            "ফাইলটি Telegram-এর সাধারণ Bot API আপলোড সীমার চেয়ে বড়।"
        )
        return False

    try:
        caption = f"✅ Downloaded Successfully!\nPower by: @{OWNER_USERNAME}"
        with open(file_path, "rb") as file_handle:
            bot.send_document(
                message.chat.id,
                file_handle,
                visible_file_name=safe_name(file_path),
                caption=caption,
                timeout=180
            )
        with stats_lock:
            stats["success"] += 1
        return True

    except Exception:
        send_fallback(message.chat.id, original_url, "ফাইলটি Telegram-এ পাঠানো যায়নি।")
        return False


# -------------------- COMMANDS --------------------
@bot.message_handler(commands=["start", "help"])
def start(message):
    keyboard = InlineKeyboardMarkup()
    keyboard.add(InlineKeyboardButton("📢 Subscribe Channel", url=SUBSCRIBE_URL))

    if TUTORIALS_URL:
        keyboard.add(InlineKeyboardButton("📚 All Tutorials", url=TUTORIALS_URL))

    if OWNER_USERNAME:
        keyboard.add(
            InlineKeyboardButton(
                "👤 Contact Owner",
                url=f"https://t.me/{OWNER_USERNAME}"
            )
        )

    bot.send_message(
        message.chat.id,
        "👋 <b>Anycontent Downloader Bot</b>\n\n"
        "একটি public link পাঠাও। বট সমর্থিত হলে ফাইল ডাউনলোড করে Telegram-এ পাঠানোর চেষ্টা করবে। "
        "না পারলে মূল লিংক দেবে।\n\n"
        "সাইটভেদে সমর্থন আলাদা; login/private link নাও চলতে পারে। "
        "শুধু নিজের বা ডাউনলোডের অনুমতি থাকা ফাইল ব্যবহার করো।",
        reply_markup=keyboard
    )


@bot.message_handler(commands=["stats"])
def show_stats(message):
    with stats_lock:
        snapshot = dict(stats)

    uptime_seconds = int(time.time() - snapshot["started_at"])
    hours = uptime_seconds // 3600
    minutes = (uptime_seconds % 3600) // 60

    bot.reply_to(
        message,
        "<b>📊 Bot Statistics</b>\n"
        f"Requests: {snapshot['requests']}\n"
        f"Successful sends: {snapshot['success']}\n"
        f"Fallback links: {snapshot['fallback']}\n"
        f"Errors: {snapshot['errors']}\n"
        f"Process uptime: {hours}h {minutes}m"
    )


@bot.message_handler(commands=["status"])
def admin_status(message):
    if not is_owner(message.from_user):
        bot.reply_to(message, "এই কমান্ডটি শুধু Admin ব্যবহার করতে পারবেন।")
        return

    with stats_lock:
        snapshot = dict(stats)

    bot.reply_to(
        message,
        "<b>🛠 Admin Status</b>\n"
        f"Requests: {snapshot['requests']}\n"
        f"Successful sends: {snapshot['success']}\n"
        f"Fallback links: {snapshot['fallback']}\n"
        f"Errors: {snapshot['errors']}\n"
        f"Download queue: {'Busy' if download_lock.locked() else 'Idle'}"
    )


# -------------------- LINK HANDLER --------------------
@bot.message_handler(
    func=lambda message: bool(URL_RE.search(message.text or "")),
    content_types=["text"]
)
def handle_link(message):
    match = URL_RE.search(message.text or "")
    url = match.group(0).rstrip(".,);]")

    with stats_lock:
        stats["requests"] += 1

    if not download_lock.acquire(blocking=False):
        bot.reply_to(message, "⏳ অন্য একটি Download চলছে। একটু পরে আবার চেষ্টা করো।")
        return

    status_message = None
    folder = tempfile.mkdtemp(prefix="aira_downloader_")

    try:
        status_message = bot.reply_to(message, "🔎 লিংক পরীক্ষা করছি…")

        file_path = ytdlp_download(url, folder)

        if not file_path:
            gallery_files = gallery_download(url, folder)
            file_path = gallery_files[0] if gallery_files else None

        if not file_path:
            file_path = direct_download(url, folder)

        if file_path and os.path.isfile(file_path):
            send_file(message, file_path, url)
        else:
            send_fallback(
                message.chat.id,
                url,
                "এই লিংকটি সরাসরি ডাউনলোড করা যায়নি অথবা সাইটটি সমর্থিত নয়।"
            )

    except Exception:
        with stats_lock:
            stats["errors"] += 1
        send_fallback(message.chat.id, url, "ডাউনলোডের সময় একটি সমস্যা হয়েছে।")

    finally:
        if status_message:
            try:
                bot.delete_message(message.chat.id, status_message.message_id)
            except Exception:
                pass

        shutil.rmtree(folder, ignore_errors=True)
        download_lock.release()


@bot.message_handler(func=lambda message: True, content_types=["text"])
def help_text(message):
    bot.reply_to(message, "একটি public URL পাঠাও।")


# -------------------- START --------------------
if __name__ == "__main__":
    Thread(target=keep_alive, daemon=True).start()
    bot.infinity_polling(
        skip_pending=True,
        timeout=30,
        long_polling_timeout=30
                    )
    

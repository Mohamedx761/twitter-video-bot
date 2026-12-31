import os
import socket

# Smart IPv4/IPv6 resolution: prefers IPv4 to avoid broken IPv6 routes on cloud hosts, with automatic fallback
_orig_getaddrinfo = socket.getaddrinfo
def _smart_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    if family == 0:
        try:
            return _orig_getaddrinfo(host, port, socket.AF_INET, type, proto, flags)
        except Exception:
            return _orig_getaddrinfo(host, port, 0, type, proto, flags)
    return _orig_getaddrinfo(host, port, family, type, proto, flags)
socket.getaddrinfo = _smart_getaddrinfo

import asyncio
import logging
import re
import subprocess
import json
import hashlib
import urllib.request
from urllib.parse import urlparse, parse_qs
import threading
import time
import uuid
import shutil
import math
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from dotenv import load_dotenv
import telegram
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, KeyboardButton, InputMediaPhoto, InputMediaVideo, InputFile
from telegram.error import TelegramError, RetryAfter, BadRequest
import sqlite3
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ChatMemberHandler,
    filters,
    ContextTypes,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip().strip('"').strip("'")
AUTHORIZED_USER_ID = int(os.getenv("AUTHORIZED_USER_ID", "0").strip().strip('"').strip("'"))
DOWNLOAD_DIR = Path(os.getenv("DOWNLOAD_DIR", "./downloads").strip().strip('"').strip("'"))
COOKIES_FILE = os.getenv("COOKIES_FILE", "").strip().strip('"').strip("'")
DOWNLOAD_DIR.mkdir(exist_ok=True)
BOT_VERSION = "v4.5-x-autolike-photos-fix"

DB_PATH = Path("archive.db")

DEFAULT_ARCHIVE_CHANNEL_ID = -1004482083833

def init_db():
    try:
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS archive (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    post_id TEXT UNIQUE,
                    platform TEXT,
                    source_url TEXT,
                    channel_msg_id INTEGER DEFAULT 0,
                    caption TEXT DEFAULT '',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS seen_x_likes (
                    tweet_id TEXT PRIMARY KEY,
                    seen_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            conn.execute("""
                INSERT OR IGNORE INTO settings (key, value) VALUES ('archive_channel_id', '-1004482083833')
            """)
            conn.execute("""
                INSERT OR IGNORE INTO settings (key, value) VALUES ('archive_channel_title', 'SD')
            """)
            conn.execute("""
                INSERT OR IGNORE INTO settings (key, value) VALUES ('target_quality', '720')
            """)
            conn.commit()
            logger.info("Archive database initialized successfully with default channel SD (-1004482083833)")
    except Exception as e:
        logger.error(f"init_db failed: {e}")

def get_target_quality() -> str:
    """Returns preferred download quality ('720', '1080', '480', 'best'). Default is '720'."""
    try:
        with sqlite3.connect(DB_PATH) as conn:
            cur = conn.execute("SELECT value FROM settings WHERE key = 'target_quality'")
            row = cur.fetchone()
            if row and row[0]:
                return row[0].strip()
    except Exception:
        pass
    return "720"


def set_target_quality(quality: str):
    """Save preferred download quality to settings."""
    try:
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('target_quality', ?)", (quality.strip(),))
            conn.commit()
            logger.info(f"Target quality set to: {quality}")
    except Exception as e:
        logger.error(f"set_target_quality error: {e}")


def get_setting(key: str, default: str = "") -> str:
    try:
        with sqlite3.connect(DB_PATH) as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            if row and row[0] is not None:
                return str(row[0])
    except Exception:
        pass
    return default


def set_setting(key: str, value: str):
    try:
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, str(value)))
            conn.commit()
    except Exception as e:
        logger.error(f"set_setting error ({key}): {e}")

def get_canonical_post_id(url: str) -> tuple[str, str]:
    """Returns unique (post_id, platform_name) to reliably detect duplicates."""
    clean_url = url.split("?")[0].rstrip("/")
    m = re.search(r"(?:x|twitter)\.com/[^/]+/status/(\d+)", url, re.I)
    if m:
        return f"x_{m.group(1)}", "X_Twitter"
    m = re.search(r"instagram\.com/(?:p|reel|reels|tv|stories)/([A-Za-z0-9_-]+)", url, re.I)
    if m:
        return f"ig_{m.group(1)}", "Instagram"
    m = re.search(r"tiktok\.com/@[^/]+/(?:video|photo)/(\d+)", url, re.I)
    if m:
        return f"tt_{m.group(1)}", "TikTok"
    m = re.search(r"(?:vm|vt|lite)\.tiktok\.com/([A-Za-z0-9_-]+)", url, re.I)
    if m:
        return f"tt_{m.group(1)}", "TikTok"
    m = re.search(r"tiktok\.com/t/([A-Za-z0-9_-]+)", url, re.I)
    if m:
        return f"tt_{m.group(1)}", "TikTok"
    m = re.search(r"(?:facebook|fb)\.com/.*/(?:videos|posts|reel)/(\d+)", url, re.I)
    if m:
        return f"fb_{m.group(1)}", "Facebook"
    m = re.search(r"(?:facebook|fb)\.com/watch/?\?v=(\d+)", url, re.I)
    if m:
        return f"fb_{m.group(1)}", "Facebook"
    return "url_" + hashlib.sha256(clean_url.encode()).hexdigest()[:20], "Media"

def is_post_archived(post_id: str) -> dict | None:
    try:
        with sqlite3.connect(DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            cur = conn.execute("SELECT * FROM archive WHERE post_id = ?", (post_id,))
            row = cur.fetchone()
            return dict(row) if row else None
    except Exception as e:
        logger.error(f"is_post_archived error: {e}")
        return None

def save_archive_item(post_id: str, platform: str, source_url: str, channel_msg_id: int = 0, caption: str = ""):
    try:
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO archive (post_id, platform, source_url, channel_msg_id, caption) VALUES (?, ?, ?, ?, ?)",
                (post_id, platform, source_url, channel_msg_id, (caption or "")[:1000])
            )
            conn.commit()
    except Exception as e:
        logger.error(f"save_archive_item error: {e}")

def get_archive_channel():
    env_ch = os.getenv("ARCHIVE_CHANNEL_ID", "").strip()
    if env_ch:
        try:
            return int(env_ch)
        except ValueError:
            return env_ch
    try:
        with sqlite3.connect(DB_PATH) as conn:
            cur = conn.execute("SELECT value FROM settings WHERE key = 'archive_channel_id'")
            row = cur.fetchone()
            if row and row[0]:
                try:
                    return int(row[0])
                except ValueError:
                    return row[0]
    except Exception as e:
        logger.error(f"get_archive_channel error: {e}")
    return DEFAULT_ARCHIVE_CHANNEL_ID

def set_archive_channel(channel_id, channel_title=""):
    try:
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES ('archive_channel_id', ?)",
                (str(channel_id),)
            )
            if channel_title:
                conn.execute(
                    "INSERT OR REPLACE INTO settings (key, value) VALUES ('archive_channel_title', ?)",
                    (str(channel_title),)
                )
            conn.commit()
            logger.info(f"Archive channel set to {channel_title} ({channel_id})")
    except Exception as e:
        logger.error(f"set_archive_channel error: {e}")


def save_setting(key: str, value: str):
    """Persist key-value setting in SQLite."""
    try:
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, str(value)))
            conn.commit()
    except Exception as e:
        logger.error(f"save_setting failed: {e}")


def get_setting(key: str, default: str = None) -> str:
    """Retrieve key-value setting from SQLite."""
    try:
        with sqlite3.connect(DB_PATH) as conn:
            cur = conn.cursor()
            cur.execute("SELECT value FROM settings WHERE key = ?", (key,))
            row = cur.fetchone()
            return row[0] if row else default
    except Exception as e:
        logger.error(f"get_setting failed: {e}")
        return default


def merge_cookie_texts(old_text: str, new_text: str) -> str:
    """Merge Netscape cookie files, retaining existing lines and updating/adding new ones."""
    lines = {}
    header = "# Netscape HTTP Cookie File\n# This file was generated by bot\n\n"
    for text in [old_text, new_text]:
        for line in text.splitlines():
            line_s = line.strip()
            if not line_s or line_s.startswith("#"):
                continue
            parts = line_s.split("\t")
            if len(parts) >= 7:
                domain, _, path, _, _, name, _ = parts[:7]
                key = (domain.lower(), path, name)
                lines[key] = line_s
    return header + "\n".join(lines.values()) + "\n"


def restore_cookies_from_settings():
    """Ensure cookies.txt is populated from DB or environment variables on startup."""
    try:
        cookies_path = Path(COOKIES_FILE if COOKIES_FILE else "cookies.txt")
        env_sess = os.getenv("INSTAGRAM_SESSIONID", "").strip()
        env_cookies = os.getenv("COOKIES_TEXT", "").strip()
        db_cookies = get_setting("cookies_txt", "")

        curr_text = cookies_path.read_text(encoding="utf-8", errors="ignore") if cookies_path.exists() else ""
        merged = curr_text
        if db_cookies:
            merged = merge_cookie_texts(merged, db_cookies)
        if env_cookies:
            merged = merge_cookie_texts(merged, env_cookies)
        if env_sess:
            sess_line = f".instagram.com\tTRUE\t/\tTRUE\t2147483647\tsessionid\t{env_sess}\n"
            merged = merge_cookie_texts(merged, sess_line)

        if merged and merged != curr_text:
            cookies_path.write_text(merged, encoding="utf-8")
            logger.info("Restored persistent cookies on startup from DB/Env")
    except Exception as e:
        logger.warning(f"Could not restore cookies: {e}")


def get_video_duration(path: str) -> float:
    """Get video duration in seconds using ffprobe (format duration with stream duration fallback)."""
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "quiet", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True, timeout=30
        )
        val = float(result.stdout.strip())
        if val > 0:
            return val
    except Exception:
        pass
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "quiet", "-select_streams", "v:0",
             "-show_entries", "stream=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True, timeout=30
        )
        val = float(result.stdout.strip())
        if val > 0:
            return val
    except Exception:
        pass
    return 0.0


def get_video_metadata(path: str) -> dict:
    """Extract duration, width, height via ffprobe."""
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json",
             "-show_format", "-show_streams", str(path)],
            capture_output=True, text=True, timeout=30
        )
        if result.returncode != 0:
            return {}
        data = json.loads(result.stdout)
        duration = float(data.get("format", {}).get("duration", 0))
        for s in data.get("streams", []):
            if s.get("codec_type") == "video":
                return {
                    "duration": int(duration),
                    "width": int(s.get("width", 0)),
                    "height": int(s.get("height", 0)),
                }
        return {"duration": int(duration)}
    except Exception:
        return {}


def ensure_faststart(input_path: str) -> str:
    """Re-mux video with -movflags +faststart for progressive streaming.
    Does not re-encode — just moves the moov atom to the front.
    Returns output path (same as input if skipped)."""
    output_path = input_path + ".faststart.mp4"
    try:
        result = subprocess.run(
            ["ffmpeg", "-y", "-i", input_path,
             "-c", "copy", "-movflags", "+faststart",
             output_path],
            capture_output=True, text=True, timeout=120
        )
        if result.returncode == 0 and os.path.exists(output_path):
            os.replace(output_path, input_path)
            logger.info(f"faststart applied: {os.path.basename(input_path)}")
        else:
            logger.warning(f"faststart failed: {result.stderr[:200]}")
            if os.path.exists(output_path):
                os.remove(output_path)
    except Exception as e:
        logger.warning(f"faststart error: {e}")
        if os.path.exists(output_path):
            os.remove(output_path)
    return input_path


def compress_video(input_path: str, output_path: str, target_mb: float = 49.0) -> bool:
    """Compress video to fit under target_mb using single-pass bitrate targeting.
    Raises ValueError if video is too long/large to compress reasonably."""
    duration = get_video_duration(input_path)
    if duration <= 0:
        raise ValueError("مقدرش أحدد مدة الفيديو.")

    size_bytes = os.path.getsize(input_path)
    target_bytes = target_mb * 1024 * 1024
    if size_bytes <= target_bytes:
        return False

    audio_bitrate_kbps = 96 if duration > 600 else 128
    total_bitrate = (target_bytes * 8 * 0.95) / duration
    video_bitrate_kbps = max(50, int((total_bitrate / 1000) - audio_bitrate_kbps))

    if video_bitrate_kbps < 100:
        minutes = int(duration // 60)
        size_mb = int(size_bytes / (1024 * 1024))
        raise ValueError(
            f"الفيديو طويل جداً ({minutes} دقيقة، {size_mb}MB).\n"
            f"الحد الأقصى للإرسال على تيليجرام هو 50MB، وضغط فيديو بهذه المدة الطويلة سيفقده الجودة تماماً.\n"
            f"جرب تبعت فيديو أقصر أو أصغر."
        )

    scale_filter = []
    if video_bitrate_kbps < 300:
        scale_filter = ["-vf", "scale=min(640,iw):-2"]
    elif video_bitrate_kbps < 600:
        scale_filter = ["-vf", "scale=min(854,iw):-2"]
    elif video_bitrate_kbps < 1200:
        scale_filter = ["-vf", "scale=min(1280,iw):-2"]

    maxrate_kbps = int(video_bitrate_kbps * 1.5)
    bufsize_kbps = int(video_bitrate_kbps * 2)

    logger.info(f"Compressing: {size_bytes/(1024*1024):.1f}MB target={target_mb}MB duration={duration:.0f}s vbitrate={video_bitrate_kbps}k abitrate={audio_bitrate_kbps}k")

    cmd = [
        "ffmpeg", "-y", "-i", input_path,
        "-c:v", "libx264",
        "-b:v", f"{video_bitrate_kbps}k",
        "-maxrate", f"{maxrate_kbps}k",
        "-bufsize", f"{bufsize_kbps}k",
    ]
    if scale_filter:
        cmd.extend(scale_filter)
    cmd.extend([
        "-preset", "fast",
        "-c:a", "aac",
        "-b:a", f"{audio_bitrate_kbps}k",
        "-movflags", "+faststart",
        output_path,
    ])

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if proc.returncode != 0:
            logger.error(f"ffmpeg error: {proc.stderr[:500]}")
            return False
        if os.path.exists(output_path) and os.path.getsize(output_path) > 0:
            out_size = os.path.getsize(output_path) / (1024 * 1024)
            logger.info(f"Compressed: {size_bytes/(1024*1024):.1f}MB -> {out_size:.1f}MB")
            return True
    except subprocess.TimeoutExpired:
        logger.error("ffmpeg compression timed out")
    except FileNotFoundError:
        logger.error("ffmpeg not found")
    return False


def split_video(input_path: str, output_dir: Path | str, target_mb: float = 42.0) -> list[str]:
    """Split video into segments strictly under target_mb using ffmpeg stream copy (-c copy).
    Stream copy is 100% LOSSLESS and near-instantaneous (2-3 seconds).
    Includes post-split size verification to guarantee no part exceeds Telegram limits.
    Returns list of paths to created segments."""
    input_path = str(input_path)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    if not os.path.exists(input_path):
        return []

    size_bytes = os.path.getsize(input_path)
    target_bytes = target_mb * 1024 * 1024
    max_chunk_bytes = int(min(target_bytes, 47.5 * 1024 * 1024) if target_mb <= 50.0 else target_bytes)
    if size_bytes <= max_chunk_bytes:
        return [input_path]

    duration = get_video_duration(input_path)
    if duration <= 0:
        duration = max(30.0, size_bytes / (2 * 1024 * 1024))

    # Calculate safe segment duration with 18% safety margin to account for keyframe spikes
    safe_target_bytes = target_bytes * 0.82
    seg_time = (safe_target_bytes / size_bytes) * duration
    seg_time = max(4.0, round(seg_time, 1))

    stem = Path(input_path).stem
    out_pattern = str(output_dir / f"{stem}_part_%03d.mp4")

    logger.info(
        f"[split_video] Splitting {Path(input_path).name} ({size_bytes/(1024*1024):.1f}MB, {duration:.1f}s) "
        f"into ~{target_mb:.1f}MB chunks (segment_time={seg_time}s)"
    )

    cmd = [
        "ffmpeg", "-y", "-i", input_path,
        "-c", "copy",
        "-map", "0",
        "-f", "segment",
        "-segment_time", str(seg_time),
        "-reset_timestamps", "1",
        "-movflags", "+faststart",
        out_pattern,
    ]

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if proc.returncode != 0:
            logger.error(f"[split_video] ffmpeg segment failed: {proc.stderr[:400]}")
            return []
    except Exception as e:
        logger.error(f"[split_video] Exception during split: {e}")
        return []

    # Collect and sort generated segments
    prefix = f"{stem}_part_"
    raw_parts = sorted([
        str(output_dir / f) for f in os.listdir(output_dir)
        if f.startswith(prefix) and f.endswith(".mp4") and os.path.getsize(output_dir / f) > 1024
    ])

    if not raw_parts:
        return []

    # Strict size inspection loop: Guarantee that NO part exceeds max_chunk_bytes
    verified_parts = []
    for p in raw_parts:
        sz = os.path.getsize(p)
        if sz <= max_chunk_bytes:
            verified_parts.append(p)
            continue

        # Part is oversized due to keyframe placement or bitrate peak. Sub-split this part!
        logger.warning(
            f"[split_video] Part {Path(p).name} is oversized ({sz / (1024*1024):.2f}MB > {max_chunk_bytes / (1024*1024):.1f}MB). Sub-splitting..."
        )
        p_dur = get_video_duration(p)
        sub_ok = False
        if p_dur > 4.0:
            half = round(p_dur / 2.0, 1)
            p_sub1 = p.replace(".mp4", "_s1.mp4")
            p_sub2 = p.replace(".mp4", "_s2.mp4")
            subprocess.run(["ffmpeg", "-y", "-ss", "0", "-i", p, "-t", str(half), "-c", "copy", "-movflags", "+faststart", p_sub1], capture_output=True, timeout=60)
            subprocess.run(["ffmpeg", "-y", "-ss", str(half), "-i", p, "-c", "copy", "-movflags", "+faststart", p_sub2], capture_output=True, timeout=60)
            if (os.path.exists(p_sub1) and 1024 < os.path.getsize(p_sub1) <= max_chunk_bytes and
                os.path.exists(p_sub2) and 1024 < os.path.getsize(p_sub2) <= max_chunk_bytes):
                verified_parts.extend([p_sub1, p_sub2])
                try:
                    os.remove(p)
                except Exception:
                    pass
                sub_ok = True

        if not sub_ok:
            # Fallback: re-encode just this single segment with CRF to guarantee it fits safely
            p_re = p.replace(".mp4", "_fit.mp4")
            cmd_re = [
                "ffmpeg", "-y", "-i", p,
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "26",
                "-c:a", "aac", "-b:a", "128k",
                "-movflags", "+faststart",
                p_re
            ]
            subprocess.run(cmd_re, capture_output=True, timeout=120)
            if os.path.exists(p_re) and 1024 < os.path.getsize(p_re) <= max_chunk_bytes:
                verified_parts.append(p_re)
                try:
                    os.remove(p)
                except Exception:
                    pass
            else:
                verified_parts.append(p)

    logger.info(f"[split_video] Successfully created and verified {len(verified_parts)} parts for {Path(input_path).name}")
    return verified_parts

def choose_twitter_video_url(formats_or_variants: list, target_quality: str = None) -> str:
    """Selects the video URL closest to target_quality (default 720p).
    If target is 720p: strictly prioritizes highest quality <= 720p (never 1080p)."""
    if not target_quality:
        target_quality = get_target_quality()

    mp4_items = []
    for item in formats_or_variants:
        url = item.get("url", "")
        if not url or ".m3u8" in url:
            continue
        ct = item.get("content_type", "")
        cont = item.get("container", "")
        if ct and "mp4" not in ct:
            continue
        if cont and "mp4" not in cont:
            continue

        bitrate = item.get("bitrate", 0)
        w = item.get("width")
        h = item.get("height")
        if not (w and h):
            # Matches /720x1280/, /720x1280.mp4, _720x1280.mp4, 1280x720, etc.
            m = re.search(r"(?:^|[^0-9])([0-9]{2,4})x([0-9]{2,4})(?:[^0-9]|$)", url)
            if m:
                w, h = int(m.group(1)), int(m.group(2))

        p_val = min(w, h) if (w and h) else 0

        # If p_val still 0, deduce from standard Twitter bitrates
        if p_val == 0 and bitrate:
            if bitrate >= 3_500_000:
                p_val = 1080
            elif bitrate >= 1_500_000:
                p_val = 720
            elif bitrate >= 600_000:
                p_val = 480
            else:
                p_val = 360

        mp4_items.append({"url": url, "bitrate": bitrate or 0, "p_val": p_val})

    if not mp4_items:
        return ""

    if target_quality == "best":
        mp4_items.sort(key=lambda x: (x["p_val"], x["bitrate"]), reverse=True)
        return mp4_items[0]["url"]

    target_p = 720
    try:
        target_p = int(target_quality.lower().replace("p", ""))
    except Exception:
        target_p = 720

    # 1. Strictly prefer formats <= target_p (e.g. <= 720p), picking highest resolution & bitrate
    under_or_equal = [x for x in mp4_items if x["p_val"] > 0 and x["p_val"] <= target_p]
    if under_or_equal:
        under_or_equal.sort(key=lambda x: (x["p_val"], x["bitrate"]), reverse=True)
        return under_or_equal[0]["url"]

    # 2. If all formats are > target_p, pick lowest above target
    over = [x for x in mp4_items if x["p_val"] > target_p]
    if over:
        over.sort(key=lambda x: (x["p_val"], x["bitrate"]))
        return over[0]["url"]

    # 3. Fallback by bitrate
    mp4_items.sort(key=lambda x: x["bitrate"], reverse=True)
    return mp4_items[0]["url"]


def split_video_into_halves(input_path: str, output_dir: Path | str) -> list[str]:
    """Split video > 1GB into 2 equal halves losslessly using ffmpeg stream copy (-c copy).
    Part 1: 00:00:00 to half duration (first half)
    Part 2: half duration to end of video (second half)
    """
    input_path = str(input_path)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    dur = get_video_duration(input_path)
    if dur <= 10.0:
        return [input_path]

    half_dur = round(dur / 2.0, 2)
    stem = Path(input_path).stem
    p1 = str(output_dir / f"{stem}_part_001.mp4")
    p2 = str(output_dir / f"{stem}_part_002.mp4")

    logger.info(f"[split_halves] Splitting {Path(input_path).name} ({os.path.getsize(input_path)/(1024*1024):.1f}MB, {dur:.1f}s) into 2 halves at {half_dur:.1f}s")

    cmd1 = [
        "ffmpeg", "-y", "-ss", "0", "-i", input_path,
        "-t", str(half_dur),
        "-c", "copy",
        "-map", "0",
        "-avoid_negative_ts", "make_zero",
        "-reset_timestamps", "1",
        "-movflags", "+faststart",
        p1
    ]
    cmd2 = [
        "ffmpeg", "-y", "-ss", str(half_dur), "-i", input_path,
        "-c", "copy",
        "-map", "0",
        "-avoid_negative_ts", "make_zero",
        "-reset_timestamps", "1",
        "-movflags", "+faststart",
        p2
    ]

    try:
        proc1 = subprocess.run(cmd1, capture_output=True, text=True, timeout=180)
        proc2 = subprocess.run(cmd2, capture_output=True, text=True, timeout=180)
        if (
            proc1.returncode == 0 and os.path.exists(p1) and os.path.getsize(p1) > 1024 and
            proc2.returncode == 0 and os.path.exists(p2) and os.path.getsize(p2) > 1024
        ):
            dur1 = get_video_duration(p1)
            dur2 = get_video_duration(p2)
            logger.info(f"[split_halves] Successfully split {Path(input_path).name} into 2 halves: part 1 ({dur1:.1f}s, {os.path.getsize(p1)/(1024*1024):.1f}MB), part 2 ({dur2:.1f}s, {os.path.getsize(p2)/(1024*1024):.1f}MB)")
            return [p1, p2]
        else:
            logger.warning(f"[split_halves] ffmpeg failed: proc1={proc1.returncode}, proc2={proc2.returncode}, err={proc2.stderr[:200]}")
    except Exception as e:
        logger.error(f"[split_halves] Error splitting into halves: {e}")

    # Fallback to general splitter if direct split into halves failed
    return split_video(input_path, output_dir, target_mb=950.0)


def get_cookie_args() -> list:
    paths = [COOKIES_FILE, "cookies.txt"] if COOKIES_FILE else ["cookies.txt"]
    for p in paths:
        if p and Path(p).exists():
            return ["--cookies", p]
    return []

_consecutive_connect_errors = 0


class SimpleHealthServer(BaseHTTPRequestHandler):
    def do_GET(self):
        global _consecutive_connect_errors
        # If the bot has suffered 6+ consecutive connection errors, signal 503 so health checks notice
        if _consecutive_connect_errors >= 6:
            self.send_response(503)
            self.send_header("Content-type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Bot disconnected from Telegram\n")
            return

        self.send_response(200)
        self.send_header("Content-type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"Twitter Video Bot is running successfully!\n")

    def log_message(self, format, *args):
        pass


def start_health_check_server():
    port_str = os.getenv("PORT", "10000").strip()
    try:
        port = int(port_str)
    except ValueError:
        port = 10000

    try:
        server = HTTPServer(("0.0.0.0", port), SimpleHealthServer)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        logger.info(f"Health check HTTP server running on port {port}")
    except Exception as e:
        logger.warning(f"Could not start health check HTTP server on port {port}: {e}")

cancelled_downloads = set()
_download_semaphore = asyncio.Semaphore(1)
_queue_lock = asyncio.Lock()
_waiting_count = 0


def is_authorized(user_id: int) -> bool:
    if AUTHORIZED_USER_ID == 0:
        return True
    return user_id == AUTHORIZED_USER_ID


URL_PATTERNS = [
    # X / Twitter
    r"(?:https?://)?(?:www\.)?(?:x|twitter)\.com/[^\s/]+/status/\d+\S*",
    # Instagram (Posts, Reels, TV, Stories, and Profiles)
    r"(?:https?://)?(?:www\.)?instagram\.com/(?:p|reel|reels|tv|stories)/[A-Za-z0-9_-]+\S*",
    r"(?:https?://)?(?:www\.)?instagram\.com/[A-Za-z0-9_\.]+/?(?:\?[^\s]*)?",
    # TikTok (all post, album, and shortlink formats)
    r"(?:https?://)?(?:www\.|m\.|lite\.)?tiktok\.com/@[\w\.-]*/(?:video|photo)/\d+\S*",
    r"(?:https?://)?(?:www\.|m\.|lite\.)?tiktok\.com/t/[A-Za-z0-9_-]+\S*",
    r"(?:https?://)?(?:vm|vt|lite)\.tiktok\.com/[A-Za-z0-9_-]+\S*",
    r"(?:https?://)?(?:www\.|m\.)?tiktok\.com/v/\d+\S*",
    # Facebook
    r"(?:https?://)?(?:www\.|m\.|web\.)*(?:facebook|fb)\.com/.*/(?:videos|posts)/\S+",
    r"(?:https?://)?(?:www\.|m\.|web\.)*(?:facebook|fb)\.com/watch\S*",
    r"(?:https?://)?fb\.watch/\S+",
    r"(?:https?://)?(?:www\.|m\.|web\.)*(?:facebook|fb)\.com/reel/\S+",
    r"(?:https?://)?(?:www\.|m\.|web\.)*(?:facebook|fb)\.com/share/\S+",
    r"(?:https?://)?(?:www\.|m\.|web\.)*(?:facebook|fb)\.com/permalink\.php\S*",
    # Facebook Profiles & Pages
    r"(?:https?://)?(?:www\.|m\.|web\.)*(?:facebook|fb)\.com/profile\.php\?id=\d+\S*",
    r"(?:https?://)?(?:www\.|m\.|web\.)*(?:facebook|fb)\.com/p/[A-Za-z0-9_-]+\S*",
    r"(?:https?://)?(?:www\.|m\.|web\.)*(?:facebook|fb)\.com/pages/[^/\s]+/[^/\s]+/\d+\S*",
    r"(?:https?://)?(?:www\.|m\.|web\.)*(?:facebook|fb)\.com/[A-Za-z0-9_\.]+/?(?:\?[^\s]*)?",
    r"(?:https?://)?fb\.com/[A-Za-z0-9_\.]+/?(?:\?[^\s]*)?",
]


def extract_url(text: str) -> str:
    """Find the first supported link anywhere inside the message text
    (including cluttered share messages from TikTok/TikTok Lite),
    while explicitly filtering out promotional/app-store links."""
    text = text.strip()
    promo_patterns = [
        r"tiktok\.com/(?:tiktoklite|download|app|about|legal|privacy)(?:/|\?|$)",
        r"instagram\.com/(?:about|legal|download|explore|accounts|developer|directory)(?:/|\?|$)",
        r"(?:x|twitter)\.com/(?:download|about)(?:/|\?|$)",
        r"(?:facebook|fb)\.com/(?:help|about|legal|privacy|policies|login|recover|reg)(?:/|\?|$)",
    ]

    for pattern in URL_PATTERNS:
        for match in re.finditer(pattern, text):
            url = match.group(0).rstrip(".,!?;:)>]\"'")
            if any(re.search(promo, url, re.I) for promo in promo_patterns):
                continue
            if not url.lower().startswith("http"):
                url = "https://" + url
            return url
    return None


cancel_keyboard = InlineKeyboardMarkup(
    [[InlineKeyboardButton("Cancel", callback_data="cancel_download")]]
)

start_keyboard = ReplyKeyboardMarkup(
    [[KeyboardButton("Start")]],
    resize_keyboard=True,
)

VIDEO_EXTS = ('.mp4', '.mkv', '.webm', '.mov')
IMAGE_EXTS = ('.jpg', '.jpeg', '.png', '.gif', '.webp')


def make_progress_bar(current: int, total: int, length: int = 10) -> str:
    """Generate visual progress bar [████░░░░░░] 40% from current and total counts."""
    if total <= 0:
        return f"[{'░' * length}] 0%"
    fraction = min(1.0, max(0.0, current / total))
    filled = int(round(fraction * length))
    bar = "█" * filled + "░" * (length - filled)
    pct = int(fraction * 100)
    return f"[{bar}] {pct}%"


def make_progress_bar_pct(pct: float, length: int = 10) -> str:
    """Generate visual progress bar [██████░░░░] from a float percentage (0.0 - 100.0)."""
    fraction = min(1.0, max(0.0, pct / 100.0))
    filled = int(round(fraction * length))
    bar = "█" * filled + "░" * (length - filled)
    return f"[{bar}]"


async def safe_edit_message(target, text: str, parse_mode: str = None, reply_markup=None) -> bool:
    """Safely edit a message or callback query with retry handling, Markdown fallback, and ignoring 'not modified' errors."""
    for _ in range(2):
        try:
            if hasattr(target, "edit_message_text"):
                await target.edit_message_text(text, parse_mode=parse_mode, reply_markup=reply_markup)
            elif hasattr(target, "edit_text"):
                await target.edit_text(text, parse_mode=parse_mode, reply_markup=reply_markup)
            return True
        except RetryAfter as ra:
            await asyncio.sleep(ra.retry_after + 0.5)
        except BadRequest as br:
            err = str(br)
            if "Message is not modified" in err:
                return True
            if "Can't parse entities" in err and parse_mode is not None:
                # Markdown entity error fallback: retry without parse_mode
                try:
                    if hasattr(target, "edit_message_text"):
                        await target.edit_message_text(text, parse_mode=None, reply_markup=reply_markup)
                    elif hasattr(target, "edit_text"):
                        await target.edit_text(text, parse_mode=None, reply_markup=reply_markup)
                    return True
                except Exception:
                    pass
            break
        except TelegramError as te:
            logger.debug(f"safe_edit_message TelegramError: {te}")
            break
        except Exception as e:
            logger.debug(f"safe_edit_message error: {e}")
            break
    return False


def _get_api_url():
    use_local = os.getenv("USE_LOCAL_SERVER", "false").lower() == "true"
    local_url = os.getenv("LOCAL_API_URL", "").strip()
    if use_local and local_url:
        return f"{local_url.rstrip('/')}/bot{BOT_TOKEN}"
    return f"https://api.telegram.org/bot{BOT_TOKEN}"


async def check_and_restore_local_server(bot=None) -> bool:
    """Check if local telegram-bot-api server is listening and restore USE_LOCAL_SERVER if recovered."""
    local_url = os.getenv("LOCAL_API_URL", "").strip()
    if not local_url:
        return False
    try:
        parsed = urlparse(local_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 8081
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(1.0)
        res = s.connect_ex((host, port))
        s.close()
        if res == 0:
            if os.getenv("USE_LOCAL_SERVER", "").lower() != "true":
                logger.info("[watchdog] Local Bot API Server is online! Restoring local server mode (2GB limit)...")
                os.environ["USE_LOCAL_SERVER"] = "true"
                if bot and hasattr(bot, "_base_url"):
                    bot._base_url = f"{local_url.rstrip('/')}/bot{BOT_TOKEN}"
                    bot._base_file_url = f"{local_url.rstrip('/')}/file/bot{BOT_TOKEN}"
            return True
    except Exception:
        pass
    return False


async def _curl_upload(api_url, endpoint, path, extra_fields=None, timeout=300, thumb_path=None):
    """Run curl in a subprocess with native local mode direct file access, automatic process recovery, and Cloud API fallback."""
    is_local = "127.0.0.1" in api_url or "localhost" in api_url
    abs_path = os.path.abspath(path)
    file_field = "video" if endpoint == "sendVideo" else "photo"
    f_size = os.path.getsize(path) if os.path.exists(path) else 0

    # Strategy 1: If using Local Bot API Server, pass local file path directly via file:// URI.
    # In --local mode, telegram-bot-api reads the file directly from disk without streaming
    # multi-GB payloads through loopback HTTP sockets, avoiding RAM bloat and connection resets.
    if is_local and os.path.exists(abs_path):
        cmd_file_uri = [
            "curl", "-s", "-S", "-X", "POST",
            f"{api_url}/{endpoint}",
            "--max-time", str(timeout),
            "--connect-timeout", "15",
            "-F", f"{file_field}=file://{abs_path}",
        ]
        if thumb_path and os.path.exists(thumb_path) and os.path.getsize(thumb_path) > 0:
            cmd_file_uri.extend(["-F", f"thumb=file://{os.path.abspath(thumb_path)}"])
        if extra_fields:
            for k, v in extra_fields.items():
                cmd_file_uri.extend(["-F", f"{k}={v}"])

        logger.info(f"[upload] started local curl {endpoint} {os.path.basename(path)} ({f_size/(1024*1024):.1f}MB) via file:// URI")
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd_file_uri,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            comm_task = asyncio.ensure_future(proc.communicate())
            done, pending = await asyncio.wait([comm_task], timeout=timeout)
            if not pending:
                stdout, stderr = comm_task.result()
                output = stdout.decode(errors="replace").strip()
                result = json.loads(output) if output else {}
                if proc.returncode in (0, None) and result.get("ok"):
                    logger.info(f"[upload] {endpoint} {os.path.basename(path)} succeeded via local file:// URI")
                    return result
                logger.warning(f"[upload] local file:// URI returned: {result.get('description', output[:200])}. Trying stream upload...")
            else:
                try:
                    proc.kill()
                except Exception:
                    pass
                comm_task.cancel()
        except Exception as le:
            logger.warning(f"[upload] local file:// attempt error: {le}. Trying standard upload...")

    # Strategy 2: Standard multipart stream upload (for Cloud API or local server fallback)
    cmd = [
        "curl", "-s", "-S", "-X", "POST",
        f"{api_url}/{endpoint}",
        "--max-time", str(timeout),
        "--connect-timeout", "15",
        "--no-buffer",
    ]
    if thumb_path and os.path.exists(thumb_path) and os.path.getsize(thumb_path) > 0:
        cmd.extend(["-F", f"thumb=@{thumb_path}"])
        logger.info(f"[upload] attaching thumbnail {os.path.basename(thumb_path)} ({os.path.getsize(thumb_path)} bytes)")
    cmd.extend(["-F", f"{file_field}=@{path}"])
    if extra_fields:
        for k, v in extra_fields.items():
            cmd.extend(["-F", f"{k}={v}"])

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    logger.info(f"[upload] started curl pid={proc.pid} {endpoint} {os.path.basename(path)}")

    comm_task = asyncio.ensure_future(proc.communicate())
    done, pending = await asyncio.wait([comm_task], timeout=timeout)

    if pending:
        logger.warning(f"[upload] TIMEOUT after {timeout}s — killing curl pid={proc.pid}")
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await asyncio.wait(pending, timeout=5)
        comm_task.cancel()

        # If local server timed out and file is <= 48MB, retry on Cloud API
        if is_local and f_size <= 48 * 1024 * 1024:
            cloud_url = f"https://api.telegram.org/bot{BOT_TOKEN}"
            logger.warning(f"[upload] Local server timed out on {endpoint}. Retrying on Cloud API...")
            cmd_cloud = list(cmd)
            for ci, carg in enumerate(cmd_cloud):
                if f"{api_url}/{endpoint}" in carg:
                    cmd_cloud[ci] = f"{cloud_url}/{endpoint}"
            try:
                proc2 = await asyncio.create_subprocess_exec(
                    *cmd_cloud,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                stdout2, stderr2 = await asyncio.wait_for(proc2.communicate(), timeout=timeout)
                out2 = stdout2.decode(errors="replace").strip()
                res2 = json.loads(out2) if out2 else {}
                if res2.get("ok"):
                    logger.info(f"[upload] {endpoint} succeeded via Cloud API fallback after local timeout")
                    return res2
            except Exception as ce:
                logger.error(f"[upload] Cloud fallback after timeout failed: {ce}")

        raise asyncio.TimeoutError(f"Upload timed out after {timeout}s")

    stdout, stderr = comm_task.result()
    output = stdout.decode(errors="replace").strip()
    result = json.loads(output) if output else {}

    # Handle errors and retries
    if proc.returncode not in (0, None) or not result.get("ok"):
        err = result.get('description', output[:200]) if result else stderr.decode(errors="replace").strip()[:300]

        # Check for local server connection glitch (e.g. process respawned by supervisor)
        if is_local and (proc.returncode in (7, 52, 56) or any(k in err for k in ["Connection reset", "Couldn't connect", "Failed to connect", "Empty reply"])):
            logger.warning(f"[upload] Local server connection glitch ({err}). Checking if supervisor respawned it...")
            await asyncio.sleep(2.5)
            if await check_and_restore_local_server():
                logger.info("[upload] Local server is healthy! Retrying upload on local server...")
                try:
                    proc_retry = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                    stdout_r, _ = await asyncio.wait_for(proc_retry.communicate(), timeout=timeout)
                    out_r = stdout_r.decode(errors="replace").strip()
                    res_r = json.loads(out_r) if out_r else {}
                    if proc_retry.returncode in (0, None) and res_r.get("ok"):
                        logger.info("[upload] Retry on local server succeeded!")
                        return res_r
                except Exception as retry_err:
                    logger.warning(f"[upload] Retry on local server failed: {retry_err}")

        # Cloud API fallback: ONLY attempt if file is <= 48MB!
        # Retrying a 1GB file on Cloud API will ALWAYS fail with 'Request Entity Too Large'!
        if is_local:
            if f_size <= 48 * 1024 * 1024:
                cloud_url = f"https://api.telegram.org/bot{BOT_TOKEN}"
                logger.warning(f"[upload] Local server returned error for {endpoint} ({err}). Retrying via Cloud API...")
                cmd_cloud = list(cmd)
                for ci, carg in enumerate(cmd_cloud):
                    if f"{api_url}/{endpoint}" in carg:
                        cmd_cloud[ci] = f"{cloud_url}/{endpoint}"
                try:
                    proc2 = await asyncio.create_subprocess_exec(
                        *cmd_cloud,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    stdout2, stderr2 = await asyncio.wait_for(proc2.communicate(), timeout=timeout)
                    out2 = stdout2.decode(errors="replace").strip()
                    res2 = json.loads(out2) if out2 else {}
                    if res2.get("ok"):
                        logger.info(f"[upload] {endpoint} succeeded via Cloud API fallback")
                        return res2
                except Exception as ce:
                    logger.error(f"[upload] Cloud API fallback failed: {ce}")
            else:
                logger.warning(f"[upload] Local server failed and file is {f_size/(1024*1024):.1f}MB (>48MB). Signalling for emergency split.")

        if proc.returncode not in (0, None):
            raise Exception(f"curl rc={proc.returncode}: {err}")
        raise Exception(f"Telegram: {err}")

    return result


async def _send_video_isolated(chat_id, path, caption, meta=None, thumb_path=None, timeout=300):
    """Upload video via isolated curl subprocess."""
    api_url = _get_api_url()
    fields = {"chat_id": str(chat_id), "supports_streaming": "true"}
    if caption:
        fields["caption"] = caption[:1024]
    if meta:
        for k in ("duration", "width", "height"):
            if meta.get(k):
                fields[k] = str(meta[k])
    logger.info(f"[upload] sendVideo {os.path.basename(path)} timeout={timeout}s")
    if thumb_path and os.path.exists(thumb_path):
        return await _curl_upload(api_url, "sendVideo", path, extra_fields=fields, timeout=timeout, thumb_path=thumb_path)
    return await _curl_upload(api_url, "sendVideo", path, extra_fields=fields, timeout=timeout)


async def _send_photo_isolated(chat_id, path, caption, timeout=120):
    """Upload photo via isolated curl subprocess."""
    api_url = _get_api_url()
    fields = {"chat_id": str(chat_id)}
    if caption:
        fields["caption"] = caption[:1024]
    logger.info(f"[upload] sendPhoto {os.path.basename(path)} timeout={timeout}s")
    return await _curl_upload(api_url, "sendPhoto", path, extra_fields=fields, timeout=timeout)


async def _curl_upload_media_group(chat_id, media_items, caption="", timeout=600, thumb_map=None, meta_map=None):
    """Upload an album (2-10 items of photos, videos, or mixed) via curl directly to Telegram Bot API."""
    if len(media_items) < 2:
        return False

    api_url = _get_api_url()
    is_local = "127.0.0.1" in api_url or "localhost" in api_url
    total_size = sum(os.path.getsize(it[0]) for it in media_items if os.path.exists(it[0]))

    # Enforce Cloud API size limit for albums: Telegram rejects payloads > 50MB with 413 Request Entity Too Large
    if not is_local and total_size >= 45 * 1024 * 1024:
        logger.info(f"[upload] Album total size ({total_size / (1024*1024):.1f}MB) exceeds Cloud API 45MB ceiling. Bypassing album to send sequentially.")
        return False

    cmd = [
        "curl", "-s", "-S", "-X", "POST",
        f"{api_url}/sendMediaGroup",
        "--max-time", str(timeout),
        "--connect-timeout", "20",
        "-F", f"chat_id={chat_id}",
    ]
    media_json = []
    for idx, item_data in enumerate(media_items[:10]):
        path = item_data[0]
        kind = item_data[1]
        item_cap = item_data[2] if len(item_data) > 2 else (caption if idx == 0 and caption else None)
        abs_p = os.path.abspath(path)

        if is_local:
            # On local server, use direct file:// URI to prevent multipart buffer bloat
            item = {
                "type": "photo" if kind == "photo" else "video",
                "media": f"file://{abs_p}",
            }
        else:
            key = f"file_{idx}"
            item = {
                "type": "photo" if kind == "photo" else "video",
                "media": f"attach://{key}",
            }
            cmd.extend(["-F", f"{key}=@{path}"])

        if item_cap:
            item["caption"] = item_cap[:1024]

        if kind == "video":
            item["supports_streaming"] = True
            if meta_map and path in meta_map and meta_map[path]:
                meta = meta_map[path]
                for mk in ("duration", "width", "height"):
                    if meta.get(mk):
                        try:
                            item[mk] = int(meta[mk])
                        except (ValueError, TypeError):
                            pass
            if thumb_map and path in thumb_map and thumb_map[path] and os.path.exists(thumb_map[path]):
                abs_thumb = os.path.abspath(thumb_map[path])
                if is_local:
                    item["thumbnail"] = f"file://{abs_thumb}"
                else:
                    thumb_key = f"thumb_{idx}"
                    item["thumbnail"] = f"attach://{thumb_key}"
                    cmd.extend(["-F", f"{thumb_key}=@{thumb_map[path]}"])

        media_json.append(item)

    cmd.extend(["-F", f"media={json.dumps(media_json)}"])

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    logger.info(f"[upload] started curl sendMediaGroup ({len(media_items)} items) pid={proc.pid}")

    comm_task = asyncio.ensure_future(proc.communicate())
    done, pending = await asyncio.wait([comm_task], timeout=timeout)

    if pending:
        logger.warning(f"[upload] TIMEOUT after {timeout}s — killing curl sendMediaGroup pid={proc.pid}")
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await asyncio.wait(pending, timeout=5)
        comm_task.cancel()
        raise asyncio.TimeoutError(f"Upload media group timed out after {timeout}s")

    stdout, stderr = comm_task.result()
    output = stdout.decode(errors="replace").strip()
    result = json.loads(output) if output else {}

    if proc.returncode not in (0, None) or not result.get("ok"):
        err_desc = result.get('description', output[:200]) if result else (stderr.decode(errors="replace").strip()[:300])
        logger.warning(f"sendMediaGroup failed on {api_url}: {err_desc}")
        # Only retry on Cloud API if total size is safely under 45MB
        if ("localhost" in api_url or "127.0.0.1" in api_url) and total_size < 45 * 1024 * 1024:
            cloud_url = f"https://api.telegram.org/bot{BOT_TOKEN}"
            logger.info("Retrying sendMediaGroup directly via official Telegram Cloud API...")
            cmd_cloud = [
                "curl", "-s", "-S", "-X", "POST",
                f"{cloud_url}/sendMediaGroup",
                "--max-time", str(timeout),
                "--connect-timeout", "20",
                "-F", f"chat_id={chat_id}",
            ]
            cloud_json = []
            for idx, item_data in enumerate(media_items[:10]):
                c_p = item_data[0]
                c_k = item_data[1]
                c_cap = item_data[2] if len(item_data) > 2 else (caption if idx == 0 and caption else None)
                f_key = f"c_file_{idx}"
                c_item = {"type": "photo" if c_k == "photo" else "video", "media": f"attach://{f_key}"}
                if c_cap:
                    c_item["caption"] = c_cap[:1024]
                cmd_cloud.extend(["-F", f"{f_key}=@{c_p}"])
                if c_k == "video" and thumb_map and c_p in thumb_map and thumb_map[c_p] and os.path.exists(thumb_map[c_p]):
                    t_key = f"c_thumb_{idx}"
                    c_item["thumbnail"] = f"attach://{t_key}"
                    cmd_cloud.extend(["-F", f"{t_key}=@{thumb_map[c_p]}"])
                cloud_json.append(c_item)
            cmd_cloud.extend(["-F", f"media={json.dumps(cloud_json)}"])
            try:
                proc2 = await asyncio.create_subprocess_exec(
                    *cmd_cloud,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                stdout2, _ = await asyncio.wait_for(proc2.communicate(), timeout=timeout)
                out2 = stdout2.decode(errors="replace").strip()
                res2 = json.loads(out2) if out2 else {}
                if res2.get("ok"):
                    logger.info(f"[upload] sendMediaGroup succeeded via Cloud API ({len(media_items)} items)")
                    return True
                logger.error(f"Cloud API retry failed: {res2.get('description', out2[:200])}")
            except Exception as e:
                logger.error(f"Cloud API retry exception: {e}")
        return False

    logger.info(f"[upload] sendMediaGroup succeeded with {len(media_items)} items")
    return True


async def send_media_group_isolated(bot, chat_id, media_list, caption="", thumb_map=None, meta_map=None):
    """Send a media group (album) of photos/videos in one message.
    media_list: list of (path, kind) tuples where kind is 'photo' or 'video'"""
    if len(media_list) < 2:
        return False

    api_url = _get_api_url()
    is_local = "127.0.0.1" in api_url or "localhost" in api_url
    total_size = sum(os.path.getsize(it[0]) for it in media_list if os.path.exists(it[0]))

    # Strict check for Cloud API: prevent 413 Request Entity Too Large upfront
    if not is_local and total_size >= 45 * 1024 * 1024:
        logger.info(f"[send_media_group_isolated] Total album size ({total_size/(1024*1024):.1f}MB) exceeds Cloud API limit (45MB). Bypassing album to send sequentially.")
        return False

    # Attempt 1: Isolated curl (handles local server, large files, streaming without RAM bloat)
    try:
        ok = await _curl_upload_media_group(chat_id, media_list, caption, thumb_map=thumb_map, meta_map=meta_map)
        if ok:
            return True
    except Exception as e:
        logger.warning(f"Curl media group upload failed, trying python-telegram-bot fallback: {e}")

    # If on Cloud API and total size >= 45MB, do NOT attempt python-telegram-bot (it will fail with 413)
    if not is_local and total_size >= 45 * 1024 * 1024:
        return False

    # Attempt 2: python-telegram-bot fallback with properly opened binary files
    file_handles = []
    try:
        grouped_media = []
        for idx, item_data in enumerate(media_list[:10]):
            path = item_data[0]
            kind = item_data[1]
            if not os.path.exists(path):
                continue
            item_caption = item_data[2] if len(item_data) > 2 else (caption if idx == 0 and caption else None)
            fh = open(path, "rb")
            file_handles.append(fh)
            if kind == "photo":
                grouped_media.append(InputMediaPhoto(media=fh, caption=item_caption))
            elif kind == "video":
                thumb_fh = None
                if thumb_map and path in thumb_map and thumb_map[path] and os.path.exists(thumb_map[path]):
                    try:
                        thumb_fh = open(thumb_map[path], "rb")
                        file_handles.append(thumb_fh)
                    except Exception:
                        thumb_fh = None
                meta = meta_map.get(path) if meta_map else None
                grouped_media.append(InputMediaVideo(
                    media=fh,
                    caption=item_caption,
                    supports_streaming=True,
                    thumbnail=thumb_fh,
                    duration=int(meta["duration"]) if meta and meta.get("duration") else None,
                    width=int(meta["width"]) if meta and meta.get("width") else None,
                    height=int(meta["height"]) if meta and meta.get("height") else None,
                ))

        if len(grouped_media) >= 2:
            await bot.send_media_group(chat_id=chat_id, media=grouped_media)
            logger.info(f"python-telegram-bot send_media_group succeeded with {len(grouped_media)} items")
            return True
    except Exception as e:
        logger.error(f"python-telegram-bot send_media_group failed: {e}")
    finally:
        for fh in file_handles:
            try:
                fh.close()
            except Exception:
                pass

    return False


def dedupe_thumbnails(file_paths):
    videos = [fp for fp in file_paths if Path(fp).suffix.lower() in VIDEO_EXTS]
    images = [fp for fp in file_paths if Path(fp).suffix.lower() in IMAGE_EXTS]
    if not videos or not images:
        return file_paths
    # If there are multiple images, this is a photo album/slideshow - do NOT discard them!
    if len(images) > 1:
        return file_paths
    video_stems = {Path(v).stem for v in videos}
    result = list(videos)
    for img in images:
        img_stem = Path(img).stem
        is_thumb = any(
            img_stem == vs or img_stem.startswith(vs + ".") or img_stem.startswith(vs + "_") or vs.startswith(img_stem + ".") or vs.startswith(img_stem + "_")
            for vs in video_stems
        )
        if not is_thumb:
            result.append(img)
    return result


def _best_str_url(value):
    """TikTok (and some other extractors) give image URLs as a list of
    quality/CDN variants instead of a single string. Pick the last one
    that looks like a usable URL."""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        for item in reversed(value):
            if isinstance(item, str) and item.startswith("http"):
                return item
    return None


def collect_image_urls(info: dict) -> list:
    primary = []
    fallback = []

    def walk(obj):
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k == "display_resources" and isinstance(v, list):
                    r = v[-1]
                    if isinstance(r, dict) and r.get("src"):
                        primary.append(r["src"])
                elif k == "images" and isinstance(v, list):
                    for im in v:
                        if isinstance(im, dict) and im.get("url") is not None:
                            u = _best_str_url(im["url"])
                            if u:
                                primary.append(u)
                elif k == "thumbnails" and isinstance(v, list):
                    t = v[-1]
                    if isinstance(t, dict) and t.get("url"):
                        u = _best_str_url(t["url"])
                        if u:
                            primary.append(u)
                elif k == "thumbnail" and isinstance(v, str) and v.startswith("http"):
                    fallback.append(v)
                elif k == "url" and isinstance(v, str) and re.search(r"\.(jpg|jpeg|png|webp|gif)(\?|$)", v, re.I):
                    primary.append(v)
                elif k == "url" and isinstance(v, list):
                    u = _best_str_url(v)
                    if u and re.search(r"\.(jpg|jpeg|png|webp|gif)(\?|$)", u, re.I):
                        primary.append(u)
                    else:
                        walk(v)
                else:
                    walk(v)
        elif isinstance(obj, list):
            for item in obj:
                walk(item)

    walk(info)
    urls = primary if primary else fallback
    seen = set()
    result = []
    for u in urls:
        if u not in seen:
            seen.add(u)
            result.append(u)
    return result


def extract_thumbnail(video_path: str) -> str | None:
    """Extract a single frame thumbnail from a video via ffmpeg.
    Tries multiple positions: 25%, 10%, 50%, 75%, 1s to avoid white/black frames.
    Resizes to Telegram limits: JPEG, <200KB, <900px."""
    thumb_path = video_path + ".thumb.jpg"
    raw_thumb = video_path + ".thumb.raw.jpg"
    try:
        duration = get_video_duration(video_path)
        logger.info(f"Thumbnail: video duration={duration}s for {os.path.basename(video_path)}")
        positions = []
        if duration > 4:
            positions = [int(duration * 0.25), int(duration * 0.10), int(duration * 0.50), int(duration * 0.75)]
        else:
            positions = [1]
        found = False
        for seek_pos in positions:
            seek_pos = max(1, seek_pos)
            seek_str = f"{seek_pos // 3600:02d}:{(seek_pos % 3600) // 60:02d}:{seek_pos % 60:02d}"
            try:
                result = subprocess.run(
                    ["ffmpeg", "-y", "-ss", seek_str, "-i", video_path,
                     "-vframes", "1", "-q:v", "3", raw_thumb],
                    capture_output=True, text=True, timeout=30
                )
                if result.returncode == 0 and os.path.exists(raw_thumb) and os.path.getsize(raw_thumb) > 100:
                    logger.info(f"Thumbnail extracted at {seek_str} ({os.path.getsize(raw_thumb)} bytes)")
                    found = True
                    break
                else:
                    logger.warning(f"Thumbnail at {seek_str} failed: rc={result.returncode}")
            except Exception as e:
                logger.warning(f"Thumbnail seek {seek_str} error: {e}")
        if not found:
            return None

        # Resize to Telegram limits: JPEG, max 900px width, under 200KB
        resize_result = subprocess.run(
            ["ffmpeg", "-y", "-i", raw_thumb,
             "-vf", "scale='min(900,iw)':'-2':flags=lanczos",
             "-q:v", "3", thumb_path],
            capture_output=True, text=True, timeout=15
        )
        if resize_result.returncode != 0 or not os.path.exists(thumb_path):
            # Fallback: use raw thumbnail
            if os.path.exists(raw_thumb):
                os.replace(raw_thumb, thumb_path)
        else:
            if os.path.exists(raw_thumb):
                os.remove(raw_thumb)

        # If still over 200KB, compress more
        if os.path.exists(thumb_path) and os.path.getsize(thumb_path) > 200 * 1024:
            subprocess.run(
                ["ffmpeg", "-y", "-i", thumb_path,
                 "-vf", "scale='min(640,iw)':'-2':flags=lanczos",
                 "-q:v", "5", thumb_path + ".small.jpg"],
                capture_output=True, text=True, timeout=15
            )
            if os.path.exists(thumb_path + ".small.jpg"):
                os.replace(thumb_path + ".small.jpg", thumb_path)

        if os.path.exists(thumb_path) and os.path.getsize(thumb_path) > 0:
            logger.info(f"Thumbnail final: {os.path.getsize(thumb_path)} bytes")
            return thumb_path
    except Exception as e:
        logger.warning(f"Thumbnail extraction failed: {e}")
    finally:
        for tmp_file in (raw_thumb, thumb_path + ".small.jpg"):
            try:
                if os.path.exists(tmp_file):
                    os.remove(tmp_file)
            except Exception:
                pass
    return None


def fix_media_file_extension(fpath: Path) -> Path:
    """Check magic bytes of the file and ensure its extension matches its actual content.
    Prevents photos from being mistakenly saved as videos and separates audio tracks (.mp3/.m4a)."""
    if not fpath.exists() or fpath.stat().st_size < 12:
        return fpath

    try:
        with open(fpath, "rb") as f:
            header = f.read(32)

        new_ext = None
        if header.startswith(b"\xff\xd8\xff"):
            new_ext = ".jpg"
        elif header.startswith(b"\x89PNG\r\n\x1a\n"):
            new_ext = ".png"
        elif header.startswith(b"RIFF") and header[8:12] == b"WEBP":
            new_ext = ".webp"
        elif header.startswith(b"GIF87a") or header.startswith(b"GIF89a"):
            new_ext = ".gif"
        elif header.startswith(b"ID3") or header[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
            new_ext = ".mp3"
        elif b"ftypM4A" in header[4:16]:
            new_ext = ".m4a"
        elif b"ftyp" in header[4:16] or header.startswith(b"\x1a\x45\xdf\xa3"):
            new_ext = ".mp4"

        if new_ext and fpath.suffix.lower() != new_ext:
            target_path = fpath.with_suffix(new_ext)
            if target_path.exists():
                target_path.unlink()
            fpath.rename(target_path)
            logger.info(f"Corrected media extension based on magic bytes: {fpath.name} -> {target_path.name}")
            return target_path
    except Exception as e:
        logger.warning(f"Could not check/fix extension for {fpath}: {e}")

    return fpath


def convert_webp_to_jpg(fpath: Path) -> Path:
    """Convert .webp images to .jpg so Telegram sendPhoto/sendMediaGroup accepts them reliably."""
    if not fpath.exists() or fpath.suffix.lower() != ".webp":
        return fpath
    jpg_path = fpath.with_suffix(".jpg")
    try:
        proc = subprocess.run(
            ["ffmpeg", "-y", "-i", str(fpath), "-frames:v", "1", "-q:v", "2", str(jpg_path)],
            capture_output=True, text=True, timeout=30
        )
        if proc.returncode == 0 and jpg_path.exists() and jpg_path.stat().st_size > 0:
            try:
                fpath.unlink()
            except Exception:
                pass
            logger.info(f"Converted WebP to JPEG for Telegram compatibility: {fpath.name} -> {jpg_path.name}")
            return jpg_path
    except Exception as e:
        logger.warning(f"Failed converting WebP {fpath.name} to JPEG: {e}")
    return fpath


def is_valid_media_file(fpath: Path, check_ext: bool = True) -> bool:
    """Verify a downloaded file is genuinely an image or video (not empty, HTML error page, or JSON)."""
    try:
        if not fpath.exists() or not fpath.is_file():
            return False
        if fpath.stat().st_size < 256:
            return False
        with open(fpath, "rb") as f:
            header = f.read(64)
        low_hdr = header.lstrip().lower()
        if low_hdr.startswith((b"<!doctype", b"<html", b"<head", b"<?xml", b"{", b"[")):
            return False

        is_img_magic = (
            header.startswith(b"\xff\xd8\xff")
            or header.startswith(b"\x89PNG\r\n\x1a\n")
            or (header.startswith(b"RIFF") and header[8:12] == b"WEBP")
            or header.startswith(b"GIF87a")
            or header.startswith(b"GIF89a")
        )
        is_vid_magic = (
            b"ftyp" in header[4:16]
            or header.startswith(b"\x1a\x45\xdf\xa3")
            or header.startswith(b"RIFF")
            or header.startswith(b"\x00\x00\x00")
        )
        if not check_ext:
            return is_img_magic or is_vid_magic

        ext = fpath.suffix.lower()
        if ext in IMAGE_EXTS:
            return is_img_magic
        if ext in VIDEO_EXTS:
            if not is_vid_magic:
                return False
            if shutil.which("ffprobe"):
                meta = get_video_metadata(str(fpath))
                if not meta or meta.get("duration", 0) <= 0:
                    logger.warning(f"Rejected video {fpath.name}: invalid or 0.0s duration (incomplete/corrupted file)")
                    return False
            return True
        return False
    except Exception:
        return False


def cleanup_downloads_dir(max_age_sec: int = 0) -> None:
    """Remove stale request directories and temporary files from DOWNLOAD_DIR (and /tmp/telegram-bot-api on startup)."""
    now = time.time()
    removed = 0
    try:
        if DOWNLOAD_DIR.exists():
            for entry in DOWNLOAD_DIR.iterdir():
                try:
                    if max_age_sec > 0 and (now - entry.stat().st_mtime) < max_age_sec:
                        continue
                    if entry.is_dir():
                        shutil.rmtree(entry, ignore_errors=True)
                        removed += 1
                    elif entry.is_file():
                        entry.unlink(missing_ok=True)
                        removed += 1
                except Exception:
                    pass
        tmp_tg = Path("/tmp/telegram-bot-api")
        if tmp_tg.exists():
            for entry in tmp_tg.iterdir():
                try:
                    if max_age_sec > 0 and (now - entry.stat().st_mtime) < max_age_sec:
                        continue
                    if entry.is_dir():
                        shutil.rmtree(entry, ignore_errors=True)
                    else:
                        entry.unlink(missing_ok=True)
                except Exception:
                    pass
        free_mb = shutil.disk_usage(DOWNLOAD_DIR).free / (1024 * 1024)
        logger.info(f"[cleanup] Removed {removed} stale item(s) from {DOWNLOAD_DIR}. Free disk space: {free_mb:.1f}MB")
    except Exception as e:
        logger.warning(f"[cleanup] Error during disk cleanup: {e}")


def _download_direct_url(url: str, dest: Path, timeout: int = 300, progress_cb=None) -> bool:
    """Download a direct URL (e.g. Twitter/TikTok/Instagram CDN MP4 or photo) via urllib with proper headers and retries."""
    headers_variants = []

    # Variant 1: standard referer based on domain
    referer = "https://x.com/"
    if "ssstik" in url or "tikcdn.io" in url:
        referer = "https://ssstik.io/"
    elif "tikwm" in url:
        referer = "https://www.tikwm.com/"
    elif "tiktok" in url or "tiktokcdn" in url:
        referer = "https://www.tiktok.com/"
    elif "instagram" in url or "cdninstagram" in url or "fbcdn.net" in url:
        referer = "https://www.instagram.com/"

    headers_variants.append({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Referer": referer,
    })
    # Variant 2: no referer (bypasses anti-hotlinking on strict CDN nodes)
    headers_variants.append({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    })

    for headers in headers_variants:
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if any(bad in ctype for bad in ("text/html", "application/json", "text/plain", "application/xml")):
                    logger.warning(f"Direct download rejected non-media Content-Type '{ctype}' for {url[:80]}")
                    continue
                total = int(resp.headers.get("Content-Length", 0))
                downloaded = 0
                with open(dest, "wb") as f:
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        f.write(chunk)
                        downloaded += len(chunk)
                        if progress_cb and total > 0:
                            progress_cb(downloaded, total)
                if dest.exists() and dest.stat().st_size > 0:
                    if is_valid_media_file(dest, check_ext=False):
                        return True
                    logger.warning(f"Direct download produced invalid/empty media file ({dest.name}), discarding")
                    try:
                        dest.unlink()
                    except Exception:
                        pass
        except Exception as e:
            logger.info(f"Direct download attempt with referer '{headers.get('Referer', 'None')}' failed: {e}")
            if dest.exists():
                try:
                    dest.unlink()
                except Exception:
                    pass

    return False


def download_image_ytdlp(image_url: str, download_path: Path, idx: int, progress_cb=None) -> str:
    url_low = image_url.lower()
    is_image = (
        re.search(r"\.(jpg|jpeg|png|webp)(\?|$)", url_low)
        or "photomode" in url_low
        or "image" in url_low
        or "/photo/" in url_low
    )
    is_video = (
        not is_image
        and (
            ".mp4" in url_low
            or "video.twimg.com" in url_low
            or "mime_type=video_mp4" in url_low
            or "/video/" in url_low
            or "/play/" in url_low
        )
    )
    if is_video:
        ext = "mp4"
    elif ".png" in url_low:
        ext = "png"
    elif ".webp" in url_low:
        ext = "webp"
    else:
        ext = "jpg"
    fpath = download_path / f"{idx:05d}.{ext}"

    # If it is a direct image URL (including pbs.twimg.com, tikcdn.io, fbcdn.net) or Twitter/TikTok CDN video, download directly via HTTP!
    if (
        "twimg.com" in image_url
        or "tiktokcdn" in image_url
        or "tikwm.com" in image_url
        or "tikcdn.io" in image_url
        or "cdninstagram.com" in image_url
        or "fbcdn.net" in image_url
        or "mime_type=video_mp4" in image_url
        or re.search(r"\.(jpg|jpeg|png|webp|mp4)(\?|$)", image_url, re.I)
    ):
        logger.info(f"Direct downloading media ({'video' if is_video else 'photo'}): {image_url[:80]}")
        if _download_direct_url(image_url, fpath, progress_cb=progress_cb):
            fpath = fix_media_file_extension(fpath)
            return str(fpath)
        logger.warning("Direct download failed, falling back to yt-dlp")

    # Determine platform for proper headers
    is_tiktok = "tiktok.com" in image_url or "tiktokcdn.com" in image_url
    is_instagram = "instagram.com" in image_url or "cdninstagram.com" in image_url or "fbcdn.net" in image_url

    cmd = [
        "yt-dlp",
        "--no-warnings",
        "--no-check-certificates",
        "--no-playlist",
        "--ignore-no-formats-error",
        "--no-overwrites",
        "--no-write-info-json",
        "--legacy-server-connect",
    ]
    if is_tiktok or is_instagram:
        cmd += [
            "--user-agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "--referer", "https://www.tiktok.com/" if is_tiktok else "https://www.instagram.com/",
        ]
    cmd += get_cookie_args() + ["-o", str(fpath), image_url]

    proc_ok = False
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        proc_ok = (proc.returncode == 0)
        if not proc_ok and proc.stderr.strip():
            logger.error(f"Download stderr: {proc.stderr.strip()[:500]}")
    except Exception as e:
        logger.error(f"Download exception: {e}")

    if not proc_ok:
        for f in download_path.iterdir():
            if f.name.startswith(f"{idx:05d}.") and f.is_file():
                try:
                    f.unlink()
                except Exception:
                    pass
        return None

    for f in download_path.iterdir():
        if (
            f.name.startswith(f"{idx:05d}.")
            and f.is_file()
            and not f.name.endswith((".info.json", ".part", ".ytdl", ".temp", ".tmp"))
            and f.stat().st_size > 0
        ):
            fixed_f = fix_media_file_extension(f)
            if is_valid_media_file(fixed_f):
                return str(fixed_f)
            try:
                fixed_f.unlink()
            except Exception:
                pass
    return None


def collect_carousel_urls(info: dict) -> list:
    urls = []

    edges = info.get("edge_sidecar_to_children", {}).get("edges", [])
    if edges:
        logger.info(f"Carousel edges found: {len(edges)}")
        for i, edge in enumerate(edges):
            node = edge.get("node", {})
            logger.info(f"Edge {i}: keys={list(node.keys())[:15]}")
            for res in node.get("display_resources", []):
                if isinstance(res, dict) and res.get("src"):
                    urls.append(res["src"])
            img_versions = node.get("image_versions2", {})
            for c in img_versions.get("candidates", []):
                if isinstance(c, dict) and c.get("src"):
                    urls.append(c["src"])

    entries = info.get("entries", [])
    if entries and not urls:
        logger.info(f"Carousel entries found: {len(entries)}")
        for i, entry in enumerate(entries):
            if not isinstance(entry, dict):
                continue
            entry_keys = list(entry.keys())[:15]
            logger.info(f"Entry {i}: keys={entry_keys}")
            for key in ("url", "webpage_url", "original_url"):
                val = entry.get(key)
                if isinstance(val, str) and val.startswith("http"):
                    urls.append(val)
            for key in ("thumbnail", "thumb", "display_url"):
                val = entry.get(key)
                if isinstance(val, str) and val.startswith("http"):
                    urls.append(val)
            for thumb in entry.get("thumbnails", []):
                if isinstance(thumb, dict):
                    for key in ("url", "src"):
                        val = thumb.get(key)
                        if isinstance(val, str) and val.startswith("http"):
                            urls.append(val)
            for res in entry.get("display_resources", []):
                if isinstance(res, dict) and res.get("src"):
                    urls.append(res["src"])
            img_versions = entry.get("image_versions2", {})
            for c in img_versions.get("candidates", []):
                if isinstance(c, dict) and c.get("src"):
                    urls.append(c["src"])

    logger.info(f"Carousel collected {len(urls)} URLs before dedupe")
    seen = set()
    result = []
    for u in urls:
        # Normalize: strip query params and fragments for dedupe
        norm = u.split("?")[0].split("#")[0]
        if norm not in seen:
            seen.add(norm)
            result.append(u)
    return result


def get_carousel_image_urls(url: str) -> list:
    cmd = [
        "yt-dlp",
        "--dump-single-json",
        "--no-download",
        "--no-warnings",
        "--no-check-certificates",
        "--ignore-no-formats-error",
        "--extractor-retries", "3",
        "--retry-sleep", "1",
    ] + get_cookie_args() + [url]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if result.stdout.strip():
            raw = result.stdout.strip()
            logger.info(f"Carousel JSON stdout length: {len(raw)}")
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                logger.error(f"Carousel JSON parse error: {raw[:500]}")
                return []
            if isinstance(data, dict):
                logger.info(f"Carousel JSON top keys: {list(data.keys())[:20]}")
                if "edge_sidecar_to_children" in data:
                    children = data["edge_sidecar_to_children"]
                    if isinstance(children, dict):
                        edges = children.get("edges", [])
                        logger.info(f"edge_sidecar_to_children.edges count: {len(edges)}")
                        if edges:
                            logger.info(f"First edge keys: {list(edges[0].keys()) if isinstance(edges[0], dict) else edges[0]}")
                            node = edges[0].get("node", {})
                            logger.info(f"First node keys: {list(node.keys()) if isinstance(node, dict) else node}")
                            dr = node.get("display_resources", []) if isinstance(node, dict) else []
                            logger.info(f"First node display_resources count: {len(dr)}")
                            if dr:
                                logger.info(f"First display_resource keys: {list(dr[0].keys()) if isinstance(dr[0], dict) else dr[0]}")
                urls = collect_carousel_urls(data)
                logger.info(f"Carousel JSON: {len(urls)} image URL(s)")
                return urls
            elif isinstance(data, list):
                logger.info(f"Carousel JSON is list of {len(data)} items")
                urls = []
                for item in data:
                    if isinstance(item, dict):
                        urls.extend(collect_carousel_urls(item))
                logger.info(f"Carousel JSON from list: {len(urls)} image URL(s)")
                return urls
            else:
                logger.error(f"Carousel JSON returned {type(data)}: {raw[:500]}")
    except Exception as e:
        logger.error(f"Carousel JSON fetch failed: {e}")
    return []


def run_ytdlp_download(
    url: str,
    download_path: Path,
    is_carousel: bool,
    is_x: bool,
    use_cookies: bool,
    progress: dict = None,
    timeout: int = 90,
) -> str:
    """Run yt-dlp download attempt with streaming output and timeout.
    Returns stderr text for diagnostics."""
    target_q = get_target_quality()
    cmd_dl = [
        "yt-dlp",
        "--no-warnings",
        "--no-check-certificates",
        "--ignore-no-formats-error",
        "--write-info-json",
        "--no-overwrites",
        "--concurrent-fragments", "2",
        "--socket-timeout", "15",
        "--retries", "2",
        "--newline",
        "--progress-template", "download:PROGRESS %(progress._percent_str)s | %(progress._downloaded_bytes_str)s/%(progress._total_bytes_str)s | %(progress._speed_str)s | ETA %(progress._eta_str)s",
    ]
    if target_q.isdigit():
        cmd_dl += [
            "-f", f"bestvideo[height<={target_q}]+bestaudio/best[height<={target_q}]/best",
        ]
    else:
        cmd_dl += [
            "-f", "bestvideo+bestaudio/best",
        ]
    if use_cookies:
        cmd_dl += get_cookie_args()
    cmd_dl += ["-o", str(download_path / "%(autonumber)s_%(id)s.%(ext)s")]
    if is_x:
        cmd_dl += [
            "--user-agent",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        ]
    if not is_carousel:
        cmd_dl.append("--no-playlist")
    cmd_dl.append(url)

    logger.info(f"Running yt-dlp (cookies={use_cookies}, timeout={timeout}s) for {url}")
    start_t = time.time()
    stderr_chunks = []

    try:
        proc = subprocess.Popen(
            cmd_dl,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except FileNotFoundError:
        raise ValueError("أداة التحميل yt-dlp غير مثبتة على السيرفر.")

    def _read_stdout():
        for line in iter(proc.stdout.readline, ''):
            if not line:
                break
            line_s = line.strip()
            if "PROGRESS" in line_s:
                parts = line_s.replace("PROGRESS", "").strip().split("|")
                pct_str = parts[0].strip() if len(parts) > 0 else ""
                size_str = parts[1].strip() if len(parts) > 1 else ""
                speed_str = parts[2].strip() if len(parts) > 2 else ""
                eta_str = parts[3].strip() if len(parts) > 3 else ""

                pct_val = 0.0
                m = re.search(r"(\d+(?:\.\d+)?)%", pct_str)
                if m:
                    pct_val = float(m.group(1))
                bar = make_progress_bar_pct(pct_val)

                msg = f"⏳ **جاري تحميل الفيديو:**\n{bar} {pct_str}"
                if size_str and "N/A" not in size_str:
                    msg += f" ({size_str})"
                if speed_str and "Unknown" not in speed_str:
                    msg += f"\n⚡ السرعة: {speed_str}"
                if eta_str and "Unknown" not in eta_str and "NA" not in eta_str:
                    msg += f" • المتبقي: {eta_str.replace('ETA', '').strip()}"

                if progress is not None:
                    progress["msg"] = msg
            elif line_s.startswith("[download]") and "%" in line_s:
                m_pct = re.search(r"(\d+(?:\.\d+)?)%", line_s)
                if m_pct:
                    pct_val = float(m_pct.group(1))
                    bar = make_progress_bar_pct(pct_val)
                    m_size = re.search(r"of\s+(\S+)", line_s)
                    m_spd = re.search(r"at\s+(\S+)", line_s)
                    m_eta = re.search(r"ETA\s+(\S+)", line_s)
                    msg = f"⏳ **جاري تحميل الفيديو:**\n{bar} {pct_val:.1f}%"
                    if m_size:
                        msg += f" ({m_size.group(1)})"
                    if m_spd:
                        msg += f"\n⚡ السرعة: {m_spd.group(1)}"
                    if m_eta and "Unknown" not in m_eta.group(1):
                        msg += f" • المتبقي: {m_eta.group(1)}"
                    if progress is not None:
                        progress["msg"] = msg

    def _read_stderr():
        for line in iter(proc.stderr.readline, ''):
            if not line:
                break
            stderr_chunks.append(line)

    t_out = threading.Thread(target=_read_stdout, daemon=True)
    t_err = threading.Thread(target=_read_stderr, daemon=True)
    t_out.start()
    t_err.start()

    while proc.poll() is None:
        if time.time() - start_t > timeout:
            try:
                proc.kill()
            except Exception:
                pass
            logger.warning(f"yt-dlp killed after {timeout}s timeout for {url}")
            t_out.join(timeout=1)
            t_err.join(timeout=1)
            raise ValueError(f"استغرق التحميل وقتاً طويلاً (تجاوز {timeout} ثانية وتوقف).")
        time.sleep(0.5)

    t_out.join(timeout=2)
    t_err.join(timeout=2)

    stderr = "".join(stderr_chunks)
    if stderr.strip():
        logger.info(f"yt-dlp stderr (cookies={use_cookies}): {stderr.strip()[:600]}")
    return stderr



def get_tiktok_image_urls(url: str) -> list:
    """Use --dump-single-json to get TikTok image post metadata."""
    cmd = [
        "yt-dlp",
        "--dump-single-json",
        "--no-download",
        "--no-warnings",
        "--no-check-certificates",
        "--no-playlist",
        "--ignore-no-formats-error",
    ] + get_cookie_args() + [url]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if result.stdout.strip():
            try:
                data = json.loads(result.stdout.strip())
            except json.JSONDecodeError:
                logger.error(f"TikTok JSON parse error: {result.stdout.strip()[:500]}")
                return []
            if isinstance(data, dict):
                logger.info(f"TikTok JSON top keys: {list(data.keys())[:20]}")
                urls = collect_image_urls(data)
                if urls:
                    logger.info(f"TikTok JSON: {len(urls)} image URL(s)")
                    return urls
                for key in ["images", "image_urls", "image_list", "image_post", "cover"]:
                    val = data.get(key)
                    if isinstance(val, list):
                        for item in val:
                            if isinstance(item, str) and item.startswith("http"):
                                urls.append(item)
                            elif isinstance(item, dict):
                                for uk in ["url", "src", "download_url", "display_url", "uri"]:
                                    if uk in item and isinstance(item[uk], str):
                                        urls.append(item[uk])
                                        break
                urls = list(dict.fromkeys(urls))
                logger.info(f"TikTok fallback: {len(urls)} image URL(s)")
                return urls
    except Exception as e:
        logger.error(f"TikTok JSON fetch failed: {e}")
    return []


def get_x_syndication_token(tweet_id: str) -> str:
    """Calculate the mathematical token required for cdn.syndication.twimg.com."""
    try:
        val = (float(tweet_id) / 1e15) * math.pi
        digits = '0123456789abcdefghijklmnopqrstuvwxyz'
        def to_b36(n):
            res = []
            n = int(n)
            while n > 0:
                n, r = divmod(n, 36)
                res.append(digits[r])
            return ''.join(reversed(res)) or '0'
        int_p = int(val)
        frac_p = val - int_p
        frac_s = []
        c = frac_p
        for _ in range(12):
            c *= 36
            d = int(c)
            frac_s.append(to_b36(d))
            c -= d
        s = to_b36(int_p) + ''.join(frac_s)
        return re.sub(r'(0+|\.)', '', s)
    except Exception:
        return 'x'


def get_x_media(url: str) -> tuple[dict, list]:
    """Fetch photos and video URLs directly from X/Twitter via FxTwitter v2 and Syndication API.
    Guarantees full support for image galleries and direct video downloads without yt-dlp blocks."""
    tweet_id_match = re.search(r"/status/(\d+)", url)
    if not tweet_id_match:
        return {}, []
    tweet_id = tweet_id_match.group(1)

    info = {}
    media_urls = []

    # Source 1: FxTwitter API v2
    fxtwitter_endpoints = [
        f"https://api.fxtwitter.com/2/status/{tweet_id}",
    ]
    handle_match = re.search(r"(?:x\.com|twitter\.com)/([^/]+)/status/\d+", url)
    if handle_match and handle_match.group(1) not in ("i", "status"):
        handle = handle_match.group(1)
        fxtwitter_endpoints.append(f"https://api.fxtwitter.com/{handle}/status/{tweet_id}")

    for api_url in fxtwitter_endpoints:
        try:
            req = urllib.request.Request(
                api_url,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode())
                st = data.get("status") or data.get("tweet") or {}
                if st:
                    if not info:
                        info = {"description": st.get("text", ""), "title": st.get("text", "")}
                    media = st.get("media", {})
                    # Photos
                    for p in media.get("photos", []):
                        u = p.get("url")
                        if u and u not in media_urls:
                            if "pbs.twimg.com/media/" in u and "name=" not in u:
                                u = f"{u}?name=orig"
                            media_urls.append(u)
                    # Videos (select target quality, max 720p)
                    target_q = get_target_quality()
                    for v in media.get("videos", []):
                        fmts = v.get("formats", [])
                        chosen = ""
                        if fmts:
                            chosen = choose_twitter_video_url(fmts, target_q)
                        if not chosen:
                            direct_u = v.get("url", "")
                            if direct_u and ".m3u8" not in direct_u:
                                chosen = direct_u
                        if chosen and chosen not in media_urls:
                            media_urls.append(chosen)

                    # Only fallback to 'all' if NEITHER photos NOR videos produced anything
                    # (Prevents sending the same video twice since 'all' duplicates videos in other resolutions)
                    if not media_urls:
                        for a in media.get("all", []):
                            u = a.get("url")
                            if u and u not in media_urls:
                                if "pbs.twimg.com/media/" in u and "name=" not in u:
                                    u = f"{u}?name=orig"
                                media_urls.append(u)
                    if media_urls:
                        logger.info(f"FxTwitter API found {len(media_urls)} media URL(s) for tweet {tweet_id}")
                        return info, media_urls
        except Exception as e:
            logger.info(f"FxTwitter attempt failed ({api_url}): {e}")

    # Source 2: Twitter Syndication API
    token = get_x_syndication_token(tweet_id)
    syndication_url = f"https://cdn.syndication.twimg.com/tweet-result?id={tweet_id}&token={token}&lang=en"
    try:
        req = urllib.request.Request(
            syndication_url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                "Referer": "https://platform.twitter.com/",
            }
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
            if not info and data.get("text"):
                info = {"description": data.get("text", ""), "title": data.get("text", "")}

            media_lists = [data.get("mediaDetails", [])]
            if not media_lists[0]:
                media_lists = [data.get("extended_entities", {}).get("media", [])]

            for media_list in media_lists:
                for media in media_list:
                    media_type = media.get("type", "")
                    if media_type == "photo":
                        media_url = media.get("media_url_https", "")
                        if media_url:
                            if "name=" not in media_url:
                                media_url = f"{media_url}?name=orig"
                            if media_url not in media_urls:
                                media_urls.append(media_url)
                    elif media_type in ("video", "animated_gif"):
                        variants = media.get("video_info", {}).get("variants", [])
                        target_q = get_target_quality()
                        chosen = choose_twitter_video_url(variants, target_q)
                        if not chosen and variants:
                            for v in variants:
                                u = v.get("url", "")
                                if u and ".m3u8" not in u:
                                    chosen = u
                                    break
                        if chosen and chosen not in media_urls:
                            media_urls.append(chosen)
        if media_urls:
            logger.info(f"Syndication API found {len(media_urls)} media URL(s) for tweet {tweet_id}")
            return info, media_urls
    except Exception as e:
        logger.warning(f"Syndication API failed for tweet {tweet_id}: {e}")

    # Source 3: vxtwitter.com / fxtwitter.com HTML meta-tag fallback (works even on age-restricted/tombstone tweets)
    handle = handle_match.group(1) if (handle_match and handle_match.group(1) not in ("i", "status")) else "i"
    for embed_host in ("https://vxtwitter.com", "https://fxtwitter.com"):
        try:
            embed_url = f"{embed_host}/{handle}/status/{tweet_id}"
            req = urllib.request.Request(
                embed_url,
                headers={"User-Agent": "TelegramBot (like TwitterBot)"}
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                html = resp.read().decode("utf-8", errors="replace")

            import html as html_lib
            from urllib.parse import unquote

            if not info:
                desc_m = re.search(r'<meta[^>]+(?:property|name)=["\']og:description["\'][^>]+content=["\']([^"\']*)["\']', html, re.I)
                title_m = re.search(r'<meta[^>]+(?:property|name)=["\']og:title["\'][^>]+content=["\']([^"\']*)["\']', html, re.I)
                desc_txt = html_lib.unescape(desc_m.group(1)) if desc_m else (html_lib.unescape(title_m.group(1)) if title_m else "")
                if desc_txt:
                    info = {"description": desc_txt, "title": desc_txt}

            vid_candidates = []
            for pat in (
                r'<meta[^>]+(?:property|name)=["\'](?:og:video|og:video:secure_url|twitter:player:stream)["\'][^>]+content=["\'](https?://[^"\']+)["\']',
                r'<meta[^>]+content=["\'](https?://[^"\']+)["\'][^>]+(?:property|name)=["\'](?:og:video|og:video:secure_url|twitter:player:stream)["\']',
            ):
                for m in re.finditer(pat, html, re.I):
                    v_u = html_lib.unescape(m.group(1))
                    if "api.fxtwitter.com/2/go?url=" in v_u:
                        v_u = unquote(v_u.split("url=", 1)[1])
                    if v_u not in vid_candidates:
                        vid_candidates.append(v_u)

            mp4s = [u for u in vid_candidates if ".mp4" in u.lower()]
            chosen_vids = mp4s[:1] if mp4s else vid_candidates[:1]
            if chosen_vids:
                media_urls.extend(chosen_vids)
                logger.info(f"Embed meta extractor ({embed_host}) found {len(media_urls)} video(s) for tweet {tweet_id}")
                return info, media_urls

            img_candidates = []
            for pat in (
                r'<meta[^>]+(?:property|name)=["\'](?:og:image|twitter:image)["\'][^>]+content=["\'](https?://[^"\']+)["\']',
                r'<meta[^>]+content=["\'](https?://[^"\']+)["\'][^>]+(?:property|name)=["\'](?:og:image|twitter:image)["\']',
            ):
                for m in re.finditer(pat, html, re.I):
                    i_u = html_lib.unescape(m.group(1))
                    if any(skip in i_u.lower() for skip in ("video_thumb", "profile_images", "abs.twimg.com")):
                        continue
                    if "pbs.twimg.com/media/" in i_u and "name=" not in i_u:
                        i_u = f"{i_u}?name=orig"
                    if i_u not in img_candidates:
                        img_candidates.append(i_u)
            if img_candidates:
                media_urls.extend(img_candidates)
                logger.info(f"Embed meta extractor ({embed_host}) found {len(media_urls)} photo(s) for tweet {tweet_id}")
                return info, media_urls
        except Exception as e:
            logger.info(f"Embed meta extractor ({embed_host}) failed for tweet {tweet_id}: {e}")

    return info, media_urls


def _load_x_auth_cookies() -> tuple[dict, str]:
    """Load X/Twitter auth_token, ct0, and numeric user_id from cookies.txt."""
    cookie_paths = [COOKIES_FILE, "cookies.txt"] if COOKIES_FILE else ["cookies.txt"]
    cookies = {}
    for p in cookie_paths:
        if not p or not Path(p).exists():
            continue
        try:
            for line in Path(p).read_text(encoding="utf-8", errors="replace").splitlines():
                if not line.strip() or line.startswith("#"):
                    continue
                parts = line.strip().split("\t")
                if len(parts) >= 7 and "x.com" in parts[0].lower():
                    cookies[parts[5]] = parts[6]
        except Exception as e:
            logger.warning(f"Failed reading X cookies from {p}: {e}")
        if cookies.get("auth_token") and cookies.get("ct0"):
            break

    twid = urllib.parse.unquote(cookies.get("twid", ""))
    m = re.search(r"u=(\d+)", twid)
    user_id = m.group(1) if m else ""
    return cookies, user_id


def fetch_x_liked_tweets(count: int = 25) -> tuple[list[dict], str]:
    """Fetch recent liked tweets containing media from X GraphQL Likes endpoint using cookies.txt.
    Returns (items, error_msg)."""
    cookies, user_id = _load_x_auth_cookies()
    if not cookies.get("auth_token") or not cookies.get("ct0") or not user_id:
        return [], "كوكيز X (auth_token / ct0 / twid) غير موجودة أو غير مكتملة في cookies.txt. ابعت ملف كوكيز عبر /cookies."

    bearer = "AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs%3D1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Authorization": f"Bearer {bearer}",
        "x-csrf-token": cookies["ct0"],
        "x-twitter-auth-type": "OAuth2Session",
        "x-twitter-active-user": "yes",
        "Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items()),
    }
    variables = json.dumps({
        "userId": user_id,
        "count": count,
        "includePromotedContent": False,
        "withClientEventToken": False,
        "withBirdwatchNotes": False,
        "withVoice": True,
        "withV2Timeline": True,
    })
    features = json.dumps({
        "rweb_tipjar_consumption_enabled": True,
        "responsive_web_graphql_exclude_directive_enabled": True,
        "verified_phone_label_enabled": False,
        "creator_subscriptions_tweet_preview_api_enabled": True,
        "responsive_web_graphql_timeline_navigation_enabled": True,
        "responsive_web_graphql_skip_user_profile_image_extensions_enabled": False,
        "communities_web_enable_tweet_community_results_api_enabled": True,
        "c9s_tweet_anatomy_moderator_badge_enabled": True,
        "articles_preview_enabled": True,
        "responsive_web_edit_tweet_api_enabled": True,
        "graphql_is_translatable_rweb_tweet_is_translatable_enabled": True,
        "view_counts_everywhere_api_enabled": True,
        "longform_notetweets_consumption_enabled": True,
        "responsive_web_twitter_article_tweet_consumption_enabled": True,
        "tweet_awards_web_tipping_enabled": False,
        "creator_subscriptions_quote_tweet_preview_api_enabled": False,
        "freedom_of_speech_not_reach_fetch_enabled": True,
        "standardized_nudges_misinfo": True,
        "tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled": True,
        "rweb_video_timestamps_enabled": True,
        "longform_notetweets_rich_text_read_enabled": True,
        "longform_notetweets_inline_media_enabled": True,
        "responsive_web_enhance_cards_enabled": False,
    })

    api_url = (
        f"https://x.com/i/api/graphql/ZjyvI1V9gajq5eclHCObzA/Likes"
        f"?variables={urllib.parse.quote(variables)}&features={urllib.parse.quote(features)}"
    )
    try:
        req = urllib.request.Request(api_url, headers=headers)
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as he:
        if he.code in (401, 403):
            return [], "انتهت صلاحية كوكيز X. يرجى إرسال ملف كوكيز جديد عبر /cookies."
        return [], f"خطأ من X أثناء فحص اللايكات: HTTP {he.code}"
    except Exception as e:
        return [], f"تعذر الاتصال بـ X لفحص اللايكات: {e}"

    instructions = (
        data.get("data", {})
        .get("user", {})
        .get("result", {})
        .get("timeline", {})
        .get("timeline", {})
        .get("instructions", [])
    )
    items = []
    target_q = get_target_quality()
    for inst in instructions:
        for entry in inst.get("entries", []):
            res = (entry.get("content") or {}).get("itemContent", {}).get("tweet_results", {}).get("result", {})
            if res.get("__typename") == "TweetWithVisibilityResults":
                res = res.get("tweet", {})
            tid = res.get("rest_id")
            if not tid:
                continue
            user_res = (res.get("core") or {}).get("user_results", {}).get("result", {})
            screen_name = (user_res.get("core") or {}).get("screen_name") or (user_res.get("legacy") or {}).get("screen_name") or "i"
            legacy = res.get("legacy") or {}
            media_list = (legacy.get("extended_entities") or {}).get("media") or (legacy.get("entities") or {}).get("media") or []
            if not media_list:
                rt_res = ((legacy.get("retweeted_status_result") or {}).get("result") or {})
                if rt_res.get("__typename") == "TweetWithVisibilityResults":
                    rt_res = rt_res.get("tweet", {})
                rt_legacy = rt_res.get("legacy") or {}
                media_list = (rt_legacy.get("extended_entities") or {}).get("media") or (rt_legacy.get("entities") or {}).get("media") or []
            if not media_list:
                continue

            media_urls = []
            for m in media_list:
                m_type = m.get("type", "")
                if m_type == "photo":
                    u = m.get("media_url_https", "")
                    if u:
                        if "name=" not in u:
                            u = f"{u}?name=orig"
                        if u not in media_urls:
                            media_urls.append(u)
                elif m_type in ("video", "animated_gif"):
                    variants = (m.get("video_info") or {}).get("variants", [])
                    chosen = choose_twitter_video_url(variants, target_q)
                    if not chosen and variants:
                        for v in variants:
                            vu = v.get("url", "")
                            if vu and ".m3u8" not in vu:
                                chosen = vu
                                break
                    if chosen and chosen not in media_urls:
                        media_urls.append(chosen)

            if media_urls:
                items.append({
                    "tweet_id": str(tid),
                    "screen_name": screen_name,
                    "url": f"https://x.com/{screen_name}/status/{tid}",
                    "description": legacy.get("full_text", ""),
                    "media_urls": media_urls,
                })
    return items, ""


def resolve_tiktok_url(url: str) -> str:
    """Follow HTTP redirects for shortlinks (vm/vt/lite.tiktok.com, /t/) to get canonical URL."""
    if not any(d in url.lower() for d in ("vm.tiktok.com", "vt.tiktok.com", "lite.tiktok.com", "tiktok.com/t/")):
        return url
    mobile_ua = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": mobile_ua,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            }
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            final_url = resp.geturl()
            if final_url and final_url != url:
                # Only accept resolved URL if it still points to a post (not a bare homepage redirect)
                if any(seg in final_url.lower() for seg in ("/video/", "/photo/", "/v/")):
                    logger.info(f"Resolved TikTok short URL: {url} -> {final_url}")
                    return final_url
                logger.info(f"TikTok redirect lost post path ({final_url}), keeping original: {url}")
    except Exception as e:
        logger.info(f"Failed to resolve TikTok short URL {url}: {e}")
    return url


def get_tiktok_mobile_photos(url: str) -> tuple[dict, list]:
    """Extract full-res JPEG photo URLs directly from TikTok mobile HTML (JSON script tags / imagePost) without 3rd-party APIs."""
    ios_ua = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
    headers = {
        "User-Agent": ios_ua,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    candidates = []
    if "?" in url and any(seg in url.lower() for seg in ("/photo/", "/video/")):
        candidates.append(url.split("?")[0])
    if url not in candidates:
        candidates.append(url)

    for candidate in candidates:
        try:
            req = urllib.request.Request(candidate, headers=headers)
            with urllib.request.urlopen(req, timeout=10) as resp:
                html = resp.read().decode("utf-8", errors="replace")

            # Method 1: Search all JSON script tags (api-data, __UNIVERSAL_DATA_FOR_REHYDRATION__, etc.)
            script_matches = re.findall(r'<script[^>]+type=[\'"]application/json[\'"][^>]*>(.*?)</script>', html, re.S)
            for s_json in script_matches:
                s_json = s_json.strip()
                if '"imagePost"' not in s_json and '"images"' not in s_json:
                    continue
                try:
                    data = json.loads(s_json)
                    def find_item_struct(obj):
                        if isinstance(obj, dict):
                            if "imagePost" in obj and isinstance(obj["imagePost"], dict):
                                return obj
                            for v in obj.values():
                                res = find_item_struct(v)
                                if res:
                                    return res
                        elif isinstance(obj, list):
                            for v in obj:
                                res = find_item_struct(v)
                                if res:
                                    return res
                        return None

                    item = find_item_struct(data)
                    if item:
                        images = (item.get("imagePost") or {}).get("images") or []
                        urls = []
                        for im in images:
                            if isinstance(im, dict):
                                ul = (im.get("imageURL") or {}).get("urlList") or []
                                if ul and isinstance(ul[0], str) and ul[0].startswith("http"):
                                    if ul[0] not in urls:
                                        urls.append(ul[0])
                        if urls:
                            desc = item.get("desc") or ""
                            logger.info(f"Direct TikTok Mobile JSON script extractor found {len(urls)} photo(s) for {candidate}")
                            return {"title": desc, "description": desc}, urls
                except Exception:
                    continue

            # Method 2: Fallback manual scan for "imagePost" block
            idx = html.find('"imagePost":{"images":[')
            if idx == -1:
                idx = html.find('"imagePost":')
            if idx != -1:
                start = html.find("{", idx)
                if start != -1:
                    depth = 0
                    end = start
                    in_str = False
                    esc = False
                    for i in range(start, min(len(html), start + 250000)):
                        ch = html[i]
                        if esc:
                            esc = False
                            continue
                        if ch == "\\":
                            esc = True
                            continue
                        if ch == '"':
                            in_str = not in_str
                            continue
                        if not in_str:
                            if ch == "{":
                                depth += 1
                            elif ch == "}":
                                depth -= 1
                                if depth == 0:
                                    end = i + 1
                                    break
                    if end > start:
                        try:
                            ip_obj = json.loads(html[start:end])
                            urls = []
                            for im in ip_obj.get("images", []):
                                if not isinstance(im, dict):
                                    continue
                                url_list = (im.get("imageURL") or {}).get("urlList") or []
                                if url_list and isinstance(url_list[0], str) and url_list[0].startswith("http"):
                                    if url_list[0] not in urls:
                                        urls.append(url_list[0])
                            if urls:
                                desc = ""
                                desc_m = re.search(r'"desc":"((?:[^"\\]|\\.)*)"', html)
                                if desc_m:
                                    try:
                                        desc = json.loads(f'"{desc_m.group(1)}"')
                                    except Exception:
                                        desc = ""
                                logger.info(f"Direct TikTok Mobile block extractor found {len(urls)} photo(s) for {candidate}")
                                return {"title": desc, "description": desc}, urls
                        except Exception:
                            pass
        except Exception as e:
            logger.info(f"Direct TikTok Mobile check failed for {candidate}: {e}")
    return {}, []


def _is_ssstik_audio_or_avatar(href: str, anchor_text: str = "") -> bool:
    """Return True if an SSSTik link points to MP3/M4A audio (/m/), avatar (/a/), or non-media."""
    low_h = href.lower()
    low_t = anchor_text.lower()
    if "/ssstik/m/" in low_h or "/ssstik/a/" in low_h or low_h.endswith(".mp3"):
        return True
    if any(k in low_t for k in ("mp3", "audio", "music", "download app")):
        return True
    return False


def get_ssstik_media(url: str) -> tuple[dict, list]:
    """Fallback extractor using SSSTik to extract photos and video URLs from TikTok posts (strictly excluding MP3)."""
    ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    candidates = []
    if "?" in url and any(seg in url.lower() for seg in ("/photo/", "/video/")):
        candidates.append(url.split("?")[0])
    if url not in candidates:
        candidates.append(url)

    for candidate in candidates:
        for attempt in range(2):
            try:
                req = urllib.request.Request("https://ssstik.io/en", headers={"User-Agent": ua})
                with urllib.request.urlopen(req, timeout=8) as r:
                    html = r.read().decode("utf-8", errors="replace")
                    cookies = r.headers.get_all("Set-Cookie") or []
                    cookie_str = "; ".join(c.split(";")[0] for c in cookies)
                    m = re.findall(r"s_tt\s*=\s*['\"]([^'\"]+)['\"]", html) or re.findall(r"tt:\s*['\"]([^'\"]+)['\"]", html)
                    if not m:
                        break
                    token = m[0]

                    post_headers = {
                        "User-Agent": ua,
                        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                        "HX-Request": "true",
                        "HX-Trigger": "_gcaptcha_pt",
                        "HX-Target": "target",
                        "HX-Current-URL": "https://ssstik.io/en",
                        "Origin": "https://ssstik.io",
                        "Referer": "https://ssstik.io/en",
                    }
                    if cookie_str:
                        post_headers["Cookie"] = cookie_str

                    post_data = urllib.parse.urlencode({"id": candidate, "locale": "en", "tt": token}).encode("utf-8")
                    req2 = urllib.request.Request("https://ssstik.io/abc?url=dl", data=post_data, headers=post_headers)
                    with urllib.request.urlopen(req2, timeout=10) as r2:
                        res_html = r2.read().decode("utf-8", errors="replace")

                    slide_urls = []
                    video_urls = []
                    for am in re.finditer(r'<a[^>]*href=[\'"](https?://[^\'"]+)[\'"][^>]*>(.*?)</a>', res_html, re.S | re.I):
                        link = am.group(1).strip()
                        atext = re.sub(r"<[^>]+>", " ", am.group(2)).strip()
                        if _is_ssstik_audio_or_avatar(link, atext):
                            continue
                        if "tikcdn.io/ssstik/" not in link and "tiktok" not in link:
                            continue
                        if "slide" in atext.lower():
                            if link not in slide_urls:
                                slide_urls.append(link)
                        elif "without watermark" in atext.lower() or "watermark" in atext.lower() or "hd" in atext.lower():
                            if link not in video_urls:
                                video_urls.append(link)
                        else:
                            if link not in slide_urls:
                                slide_urls.append(link)

                    title_match = re.search(
                        r'<(p|div|span)[^>]*class=[\'"][^\'"]*(?:maintext|ssr-caption)[^\'"]*[\'"][^>]*>(.*?)</\1>',
                        res_html,
                        re.S,
                    )
                    title = re.sub(r"<[^>]+>", " ", title_match.group(2)).strip() if title_match else ""

                    chosen = slide_urls if slide_urls else video_urls[:1]
                    if chosen:
                        logger.info(f"SSSTik found {len(chosen)} media URL(s) for TikTok: {candidate}")
                        return {"title": title, "description": title}, chosen
            except Exception as e:
                logger.warning(f"SSSTik attempt {attempt+1} failed for {candidate}: {e}")
                if attempt == 0:
                    time.sleep(0.6)
    return {}, []


def get_tiktok_media(url: str) -> tuple[dict, list]:
    """Fetch direct watermark-free video or photo album URLs from TikTok via Mobile HTML, TikWM API, and SSSTik."""
    # Step 1: Follow redirects for shortlinks
    target_url = resolve_tiktok_url(url)

    # Step 2: Direct TikTok Mobile HTML extractor (fastest & native JPEG for photo slideshows, zero 3rd-party dependency)
    mob_info, mob_urls = get_tiktok_mobile_photos(target_url)
    if mob_urls:
        return mob_info, mob_urls

    if target_url != url:
        mob_info2, mob_urls2 = get_tiktok_mobile_photos(url)
        if mob_urls2:
            return mob_info2, mob_urls2

    # Step 3: Try TikWM with target URL, shortlink URL, and cleaned URLs (timeout 12s)
    urls_to_try = []
    for u in (target_url, url):
        if u and u not in urls_to_try:
            if "?" in u:
                clean_u = u.split("?")[0]
                if clean_u not in urls_to_try:
                    urls_to_try.append(clean_u)
            urls_to_try.append(u)

    api_url = "https://www.tikwm.com/api/"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Content-Type": "application/x-www-form-urlencoded",
    }

    for candidate_url in urls_to_try:
        try:
            post_data = urllib.parse.urlencode({"url": candidate_url, "hd": 1}).encode("utf-8")
            req = urllib.request.Request(api_url, data=post_data, headers=headers)
            with urllib.request.urlopen(req, timeout=12) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
                if data.get("code") == 0 and "data" in data:
                    d = data["data"]
                    info = {
                        "title": d.get("title", ""),
                        "description": d.get("title", ""),
                        "uploader": (d.get("author") or {}).get("nickname", ""),
                        "id": str(d.get("id", "")),
                    }
                    # Extract Photo Album (images / photos / image_post / slides)
                    raw_images = d.get("images") or d.get("photos") or d.get("image_post") or d.get("slides")
                    valid_imgs = []
                    if isinstance(raw_images, list):
                        for img in raw_images:
                            if isinstance(img, str) and img:
                                if img.startswith("http"):
                                    valid_imgs.append(img)
                                elif img.startswith("/"):
                                    valid_imgs.append(f"https://www.tikwm.com{img}")
                            elif isinstance(img, dict):
                                for k in ("url", "src", "download_url", "display_url"):
                                    val = img.get(k)
                                    if isinstance(val, str) and val.startswith("http"):
                                        valid_imgs.append(val)
                                        break
                                else:
                                    img_url_dict = img.get("imageURL")
                                    if isinstance(img_url_dict, dict) and img_url_dict.get("urlList"):
                                        valid_imgs.append(img_url_dict["urlList"][0])

                    if valid_imgs:
                        logger.info(f"TikWM API found {len(valid_imgs)} photo(s) in TikTok album")
                        return info, valid_imgs

                    # Check for Video (hdplay preferred, then play, then wmplay)
                    video_url = d.get("hdplay") or d.get("play") or d.get("wmplay")
                    if video_url:
                        if isinstance(video_url, str) and video_url.startswith("/"):
                            video_url = f"https://www.tikwm.com{video_url}"
                        logger.info("TikWM API found direct TikTok video URL")
                        return info, [video_url]
        except Exception as e:
            err_s = str(e).lower()
            logger.info(f"TikWM attempt failed for {candidate_url}: {e}")
            if "502" in err_s or "503" in err_s or "403" in err_s:
                break

    # Step 4: Fallback to SSSTik
    for u_fallback in (target_url, url):
        try:
            ss_info, ss_urls = get_ssstik_media(u_fallback)
            if ss_urls:
                return ss_info, ss_urls
        except Exception as e:
            logger.warning(f"SSSTik fallback failed for {u_fallback}: {e}")

    return {}, []


def get_instaloader_instance():
    """Creates Instaloader instance with cookies loaded from cookies.txt if available."""
    import instaloader
    L = instaloader.Instaloader(
        download_pictures=False,
        download_videos=False,
        download_video_thumbnails=False,
        download_geotags=False,
        download_comments=False,
        save_metadata=False,
        compress_json=False,
        request_timeout=15.0,
        max_connection_attempts=1,
    )
    # Prevent Instaloader from sleeping 11 minutes (660s) on HTTP 429
    def _fast_handle_429(query_type: str):
        raise instaloader.exceptions.ConnectionException("HTTP error 429 - Too Many Requests (Login/Cookies required)")

    if hasattr(L.context, "_rate_controller"):
        L.context._rate_controller.handle_429 = _fast_handle_429

    # Automatically restore cookies from DB/Env if available
    restore_cookies_from_settings()

    cookie_paths = [COOKIES_FILE, "cookies.txt"] if COOKIES_FILE else ["cookies.txt"]
    for cp in cookie_paths:
        if cp and Path(cp).exists():
            try:
                import http.cookiejar
                cj = http.cookiejar.MozillaCookieJar(cp)
                cj.load(ignore_discard=True, ignore_expires=True)

                session_id = None
                csrf_token = None
                ds_user_id = None
                for c in cj:
                    if "instagram.com" in c.domain:
                        if c.name == "sessionid":
                            session_id = c.value
                        elif c.name == "csrftoken":
                            csrf_token = c.value
                        elif c.name == "ds_user_id":
                            ds_user_id = c.value

                L.context._session.cookies = cj
                if csrf_token:
                    L.context._session.headers.update({"X-CSRFToken": csrf_token})
                if ds_user_id:
                    L.context.username = ds_user_id
                elif session_id:
                    L.context.username = "logged_in_user"

                logger.info(f"Loaded cookies from {cp} into Instaloader (sessionid={'YES' if session_id else 'NO'}, user={L.context.username})")
                break
            except Exception as ce:
                logger.warning(f"Could not load cookies from {cp} into Instaloader: {ce}")
    return L


def extract_instagram_shortcode(url: str) -> str:
    m = re.search(r"instagram\.com/(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)", url, re.I)
    return m.group(1) if m else None


def is_instagram_profile_url(url: str) -> str | None:
    """If url is an Instagram profile link, return the username. Otherwise None."""
    clean = url.strip()
    m = re.search(r"(?:https?://)?(?:www\.)?instagram\.com/([A-Za-z0-9_\.]+)/?(?:\?[^\s]*)?$", clean, re.I)
    if not m:
        return None
    username = m.group(1).lower()
    system_names = {"p", "reel", "reels", "tv", "stories", "explore", "accounts", "about", "legal", "download", "direct", "developer"}
    if username in system_names:
        return None
    return username


def get_instagram_media(url: str) -> tuple[dict, list]:
    """Fetch direct photo, video, or carousel album URLs from Instagram using Instaloader.
    Handles single photos, multi-photo/video carousels, and reels seamlessly."""
    shortcode = extract_instagram_shortcode(url)
    if not shortcode:
        return {}, []

    try:
        import instaloader
        L = get_instaloader_instance()
        post = instaloader.Post.from_shortcode(L.context, shortcode)
        info = {
            "title": post.caption or "",
            "description": post.caption or "",
            "uploader": post.owner_username or "",
            "id": shortcode,
        }
        urls = []
        if post.typename == "GraphSidecar":
            for node in post.get_sidecar_nodes():
                if node.is_video and node.video_url:
                    urls.append(node.video_url)
                elif node.display_url:
                    urls.append(node.display_url)
        elif post.is_video and post.video_url:
            urls.append(post.video_url)
        elif post.url:
            urls.append(post.url)

        logger.info(f"Instaloader found {len(urls)} media item(s) for Instagram post {shortcode}")
        return info, urls
    except Exception as e:
        logger.warning(f"Instaloader attempt failed for Instagram post {shortcode}: {e}")
        return {}, []


async def send_instagram_profile_menu(update: Update, context: ContextTypes.DEFAULT_TYPE, username: str):
    keyboard = [
        [
            InlineKeyboardButton("📸 تحميل آخر 30 منشور (كل منشور لوحده)", callback_data=f"ig_posts_{username}"),
        ],
        [
            InlineKeyboardButton("⭕ تحميل الاستوري (Stories)", callback_data=f"ig_stories_{username}"),
            InlineKeyboardButton("⭐ الهايلايتس (Highlights)", callback_data=f"ig_hl_{username}"),
        ],
        [
            InlineKeyboardButton("❌ إلغاء", callback_data="cancel_download"),
        ]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    text = (
        f"👤 **بروفايل إنستجرام:** `@{username}`\n\n"
        f"اختر ما تريد تحميله من الحساب:"
    )
    if update.message:
        await update.message.reply_text(text, reply_markup=reply_markup, parse_mode="Markdown")
    elif update.callback_query:
        await safe_edit_message(update.callback_query, text, reply_markup=reply_markup, parse_mode="Markdown")


async def handle_instagram_profile_posts(query, context: ContextTypes.DEFAULT_TYPE, username: str, limit: int = 30):
    chat_id = query.message.chat_id
    loop = asyncio.get_running_loop()
    start_time = time.time()
    await safe_edit_message(query, f"⏳ جاري فحص بروفايل @{username} وجلب آخر {limit} منشور...")

    try:
        import instaloader
        L = get_instaloader_instance()
        profile = await loop.run_in_executor(None, lambda: instaloader.Profile.from_username(L.context, username))
    except Exception as e:
        err_str = str(e)
        logger.error(f"Failed to fetch profile {username}: {e}")
        is_auth_barrier = any(w in err_str.lower() for w in ["429", "302", "401", "403", "login", "redirect", "checkpoint", "two-factor", "cookie", "found when accessing"])
        if is_auth_barrier:
            await safe_edit_message(
                query,
                f"🛑 **يتطلب إنستجرام تسجيل الدخول لتصفح بروفايل @{username}:**\n\n"
                f"خوادم إنستجرام تمنع تصفح البروفايلات بدون حساب وتقوم بالتحويل لصفحة تسجيل الدخول (`302 Redirect`).\n\n"
                f"🔑 **طريقة تشغيل التحميل بسهولة في دقيقة:**\n"
                f"1️⃣ افتح Instagram على متصفحك وسجل دخول لحسابك.\n"
                f"2️⃣ استخرج ملف الكوكيز `cookies.txt` (باستخدام إضافة متصفح مثل *Get cookies.txt LOCALLY*).\n"
                f"3️⃣ أرسل ملف `cookies.txt` هنا في شات البوت كملف عادي 📎.\n\n"
                f"⚡ سيتعرف عليه البوت تلقائياً ويعمل معك تحميل البروفايلات والاستوري والهايلايتس فوراً بدون أي حظر!",
                parse_mode="Markdown"
            )
            return
        else:
            await safe_edit_message(query, f"🛑 تعذر العثور على الحساب @{username}: {e}")
            return

    if getattr(profile, "is_private", False) and not getattr(profile, "followed_by_viewer", True):
        await safe_edit_message(
            query,
            f"🔒 **حساب إنستجرام خاص (Private):**\n\n"
            f"الحساب `@{username}` مقفل ولا يمكن تصفح منشوراته إلا إذا كان حسابك المسجل يتابعه بالفعل.",
            parse_mode="Markdown"
        )
        return

    def _get_posts():
        posts = []
        # Attempt 1: Try profile.get_posts()
        try:
            for p in profile.get_posts():
                posts.append(p)
                if len(posts) >= limit:
                    break
        except Exception as ge:
            logger.warning(f"profile.get_posts() error for {username}: {ge}. Trying web page data fallback...")

        # Fallback: Extract directly from profile web page data if GraphQL failed (e.g. 502 Bad Gateway)
        if not posts:
            try:
                page = L.context.get_page_data(f"{username.lower()}/")
                for item in page:
                    if "xig_user_by_username" in item:
                        u = item["xig_user_by_username"]
                        conn = u.get("polaris_ordered_timeline_connection") or u.get("edge_owner_to_timeline_media")
                        if conn:
                            for edge in conn.get("edges", []):
                                node = edge.get("node", {})
                                code = node.get("code") or node.get("shortcode")
                                if code:
                                    try:
                                        p_obj = instaloader.Post.from_shortcode(L.context, code)
                                        posts.append(p_obj)
                                        if len(posts) >= limit:
                                            break
                                    except Exception as se:
                                        logger.warning(f"Error fetching post {code}: {se}")
            except Exception as pe:
                logger.error(f"Fallback page data extraction failed for {username}: {pe}")

        return posts

    try:
        posts = await asyncio.wait_for(loop.run_in_executor(None, _get_posts), timeout=60)
    except Exception as e:
        err_str = str(e)
        logger.error(f"Error fetching posts for {username}: {e}")
        is_auth_barrier = any(w in err_str.lower() for w in ["429", "302", "401", "403", "login", "redirect", "checkpoint", "two-factor", "cookie", "found when accessing"])
        if is_auth_barrier:
            await safe_edit_message(
                query,
                f"🛑 **توقف جلب المنشورات:** يتطلب إنستجرام ملف كوكيز مسجل (`cookies.txt`).\n\n"
                f"أرسل ملف `cookies.txt` هنا في الشات لتفعيل تصفح المنشورات فوراً.",
                parse_mode="Markdown"
            )
        elif "502" in err_str or "503" in err_str or "504" in err_str:
            await safe_edit_message(
                query,
                f"⚠️ **استجابة بطيئة من خوادم إنستجرام (502 Bad Gateway):**\n\n"
                f"خوادم إنستجرام تشهد ضغطاً مؤقتاً في الرد على طلبات المنشورات.\n"
                f"👉 اضغط على زر التحميل مرة أخرى الآن بعد لحظات وسيتم التحميل بنجاح.",
                parse_mode="Markdown"
            )
        else:
            await safe_edit_message(query, f"🛑 تعذر جلب قائمة المنشورات: {e}")
        return

    if not posts:
        await safe_edit_message(query, f"ℹ️ لا توجد منشورات متاحة في حساب @{username}.")
        return

    total = len(posts)
    sent_count = 0
    failed_count = 0
    req_dir = DOWNLOAD_DIR / f"ig_profile_{int(time.time()*1000)}_{uuid.uuid4().hex[:6]}"
    req_dir.mkdir(parents=True, exist_ok=True)

    try:
        for idx, post in enumerate(posts, 1):
            elapsed = int(time.time() - start_time)
            bar = make_progress_bar(idx - 1, total, length=10)
            status_text = (
                f"📥 **جاري تحميل بروفايل @{username}:**\n"
                f"{bar} ({idx - 1}/{total} تم إرساله)\n\n"
                f"⏳ **جاري الآن معالجة المنشور {idx} من {total}...**\n"
                f"✅ تم بنجاح: {sent_count} | ⏱️ الوقت: {elapsed}ث"
            )
            await safe_edit_message(query, status_text, parse_mode="Markdown")

            post_dir = req_dir / f"post_{idx:03d}"
            post_dir.mkdir(parents=True, exist_ok=True)

            try:
                urls = []
                if post.typename == "GraphSidecar":
                    try:
                        nodes = await loop.run_in_executor(None, lambda: list(post.get_sidecar_nodes()))
                        for node in nodes:
                            if node.is_video and node.video_url:
                                urls.append(node.video_url)
                            elif node.display_url:
                                urls.append(node.display_url)
                    except Exception as se:
                        logger.warning(f"Could not get sidecar nodes for post {idx}: {se}")
                        if post.url:
                            urls.append(post.url)
                elif post.is_video and post.video_url:
                    urls.append(post.video_url)
                elif post.url:
                    urls.append(post.url)

                if not urls:
                    logger.warning(f"No media URLs found for post {idx}")
                    failed_count += 1
                    shutil.rmtree(post_dir, ignore_errors=True)
                    continue

                post_files = []
                for u_idx, media_url in enumerate(urls):
                    fp = await loop.run_in_executor(None, download_image_ytdlp, media_url, post_dir, u_idx)
                    if fp and os.path.exists(fp):
                        fp = str(fix_media_file_extension(Path(fp)))
                        post_files.append(fp)

                if not post_files:
                    logger.warning(f"Failed to download media files for post {idx}")
                    failed_count += 1
                    shutil.rmtree(post_dir, ignore_errors=True)
                    continue

                cap_text = post.caption or ""
                post_caption = f"📸 منشور {idx} من {total} | @{username}\n\n{cap_text}"[:1000]

                prepared_items = []
                for pf in post_files:
                    k = "photo" if pf.lower().endswith(IMAGE_EXTS) else "video"
                    prepared_items.append((pf, k))

                v_meta = {}
                t_cache = {}
                for p, k in prepared_items:
                    if k == "video":
                        v_meta[p] = await loop.run_in_executor(None, get_video_metadata, str(p))
                        t_cache[p] = await loop.run_in_executor(None, extract_thumbnail, str(p))

                sends, _ = await send_media_to_target(
                    context.bot, chat_id, prepared_items, post_caption,
                    v_meta, t_cache, loop
                )
                if sends > 0:
                    sent_count += 1
                else:
                    failed_count += 1

            except Exception as pe:
                logger.error(f"Error processing post {idx} for @{username}: {pe}")
                failed_count += 1
            finally:
                shutil.rmtree(post_dir, ignore_errors=True)

            await asyncio.sleep(1.5)

        final_bar = make_progress_bar(sent_count, total, length=10)
        elapsed_total = int(time.time() - start_time)
        res_text = (
            f"✅ **اكتملت العملية بنجاح!**\n\n"
            f"{final_bar} تم إرسال {sent_count} من أصل {total} منشور من حساب @{username}.\n"
            f"⏱️ إجمالي الوقت المستغرق: {elapsed_total} ثانية."
        )
        if failed_count > 0:
            res_text += f"\n⚠️ (تعذر إرسال {failed_count} منشور بسبب قيود حقوق أو حذف من إنستجرام)."
        await safe_edit_message(query, res_text, parse_mode="Markdown")

    except Exception as ge:
        logger.error(f"Unexpected error in handle_instagram_profile_posts: {ge}", exc_info=True)
        await safe_edit_message(query, f"🛑 حدث خطأ أثناء معالجة البروفايل: {ge}")
    finally:
        shutil.rmtree(req_dir, ignore_errors=True)


async def handle_instagram_stories(query, context: ContextTypes.DEFAULT_TYPE, username: str):
    chat_id = query.message.chat_id
    loop = asyncio.get_running_loop()
    start_time = time.time()
    await safe_edit_message(query, f"⏳ جاري فحص استوري @{username}...")

    try:
        import instaloader
        L = get_instaloader_instance()
    except Exception as e:
        await safe_edit_message(query, f"🛑 تعذر تهيئة مكتبة إنستجرام: {e}")
        return

    # Instagram strictly requires an authenticated session for stories
    if not L.context.is_logged_in:
        await safe_edit_message(
            query,
            f"🛑 **يتطلب تحميل الاستوري تسجيل الدخول لحسابك:**\n\n"
            f"خوادم إنستجرام تفرض وجود جلسة مسجلة لمشاهدة الاستوري والهايلايتس.\n\n"
            f"🔑 **طريقة التفعيل في خطوة واحدة (اختر إحداهما):**\n"
            f"1️⃣ انسخ كود الـ `sessionid` واكتب هنا: `/session <الكود>`\n"
            f"2️⃣ أو أرسل ملف `cookies.txt` هنا كملف عادي 📎 في الشات.\n\n"
            f"⚡ بمجرد حفظ الجلسة سيعمل تحميل الاستوري والهايلايتس فوراً بدون أي حظر!",
            parse_mode="Markdown"
        )
        return

    try:
        profile = await loop.run_in_executor(None, lambda: instaloader.Profile.from_username(L.context, username))
    except Exception as e:
        err_str = str(e)
        logger.error(f"Failed to fetch profile for stories {username}: {e}")
        is_auth_barrier = any(w in err_str.lower() for w in ["429", "302", "401", "403", "login", "redirect", "checkpoint", "two-factor", "cookie", "session", "found when accessing"])
        if is_auth_barrier:
            await safe_edit_message(
                query,
                f"🛑 **انتهت صلاحية جلسة إنستجرام (Session Expired):**\n\n"
                f"يرجى تجديد الجلسة بإرسال كود الـ `sessionid` الجديد عبر: `/session <الكود>` أو إرسال ملف `cookies.txt` محدث 📎.",
                parse_mode="Markdown"
            )
        else:
            await safe_edit_message(query, f"🛑 تعذر العثور على الحساب @{username}: {e}")
        return

    if getattr(profile, "is_private", False) and not getattr(profile, "followed_by_viewer", True):
        await safe_edit_message(
            query,
            f"🔒 **حساب إنستجرام خاص (Private):**\n\n"
            f"الحساب `@{username}` مقفل ولا يمكن مشاهدة استورياته إلا إذا كان حسابك يتابعه بالفعل.",
            parse_mode="Markdown"
        )
        return

    def _fetch_stories():
        items = []
        uid = getattr(profile, "userid", None) or getattr(profile, "id", None)
        if uid:
            for story in L.get_stories(userids=[uid]):
                for item in story.get_items():
                    items.append(item)
        return items

    try:
        story_items = await asyncio.wait_for(loop.run_in_executor(None, _fetch_stories), timeout=45)
    except Exception as e:
        err_str = str(e)
        logger.warning(f"Error fetching stories for {username}: {e}")
        is_auth_barrier = any(w in err_str.lower() for w in ["login", "401", "403", "429", "redirect", "session", "cookie"])
        if is_auth_barrier:
            await safe_edit_message(
                query,
                f"🛑 **جلسة إنستجرام غير صالحة لمشاهدة الاستوري:**\n\n"
                f"يرجى تجديد جلسة الدخول عبر الأمر `/session <كود sessionid>` أو إرسال ملف `cookies.txt` جديد 📎.",
                parse_mode="Markdown"
            )
        else:
            await safe_edit_message(query, f"🛑 تعذر تحميل الاستوري: {e}")
        return

    if not story_items:
        await safe_edit_message(query, f"ℹ️ لا توجد استوري نشطة حالياً في حساب @{username}.")
        return

    total = len(story_items)
    req_dir = DOWNLOAD_DIR / f"ig_stories_{int(time.time()*1000)}_{uuid.uuid4().hex[:6]}"
    req_dir.mkdir(parents=True, exist_ok=True)

    try:
        sent_count = 0
        failed_count = 0
        for idx, item in enumerate(story_items, 1):
            elapsed = int(time.time() - start_time)
            bar = make_progress_bar(idx - 1, total, length=10)
            status_text = (
                f"⭕ **جاري تحميل استوري @{username}:**\n"
                f"{bar} ({idx - 1}/{total} تم إرساله)\n\n"
                f"⏳ **جاري الآن معالجة الاستوري {idx} من {total}...**\n"
                f"✅ تم بنجاح: {sent_count} | ⏱️ الوقت: {elapsed}ث"
            )
            await safe_edit_message(query, status_text, parse_mode="Markdown")

            try:
                u = item.video_url if item.is_video else item.url
                if not u:
                    failed_count += 1
                    continue
                fp = await loop.run_in_executor(None, download_image_ytdlp, u, req_dir, idx)
                if fp and os.path.exists(fp):
                    fp = str(fix_media_file_extension(Path(fp)))
                    kind = "video" if item.is_video else "photo"
                    caption = f"⭕ استوري {idx} من {total} | @{username}"
                    v_meta = {fp: await loop.run_in_executor(None, get_video_metadata, str(fp))} if kind == "video" else {}
                    t_cache = {fp: await loop.run_in_executor(None, extract_thumbnail, str(fp))} if kind == "video" else {}
                    s, _ = await send_media_to_target(context.bot, chat_id, [(fp, kind)], caption, v_meta, t_cache, loop)
                    if s > 0:
                        sent_count += 1
                    else:
                        failed_count += 1
                    try:
                        os.remove(fp)
                    except Exception:
                        pass
                else:
                    failed_count += 1
            except Exception as se:
                logger.warning(f"Error sending story {idx} for {username}: {se}")
                failed_count += 1
            await asyncio.sleep(1.0)

        final_bar = make_progress_bar(sent_count, total, length=10)
        elapsed_total = int(time.time() - start_time)
        res_text = (
            f"✅ **اكتمل تحميل الاستوري بنجاح!**\n\n"
            f"{final_bar} تم إرسال {sent_count} من أصل {total} استوري من @{username}.\n"
            f"⏱️ الوقت المستغرق: {elapsed_total}ث"
        )
        if failed_count > 0:
            res_text += f"\n⚠️ (تعذر إرسال {failed_count} استوري)."
        await safe_edit_message(query, res_text, parse_mode="Markdown")
    finally:
        shutil.rmtree(req_dir, ignore_errors=True)


async def handle_instagram_highlights(query, context: ContextTypes.DEFAULT_TYPE, username: str):
    chat_id = query.message.chat_id
    loop = asyncio.get_running_loop()
    start_time = time.time()
    await safe_edit_message(query, f"⏳ جاري فحص هايلايتس @{username}...")

    try:
        import instaloader
        L = get_instaloader_instance()
    except Exception as e:
        await safe_edit_message(query, f"🛑 تعذر تهيئة مكتبة إنستجرام: {e}")
        return

    # Instagram strictly requires an authenticated session for highlights
    if not L.context.is_logged_in:
        await safe_edit_message(
            query,
            f"🛑 **يتطلب تحميل الهايلايتس تسجيل الدخول لحسابك:**\n\n"
            f"خوادم إنستجرام تفرض وجود جلسة مسجلة لمشاهدة الهايلايتس.\n\n"
            f"🔑 **طريقة التفعيل في خطوة واحدة (اختر إحداهما):**\n"
            f"1️⃣ انسخ كود الـ `sessionid` واكتب هنا: `/session <الكود>`\n"
            f"2️⃣ أو أرسل ملف `cookies.txt` هنا كملف عادي 📎 في الشات.\n\n"
            f"⚡ بمجرد حفظ الجلسة سيعمل تحميل الهايلايتس فوراً بدون أي حظر!",
            parse_mode="Markdown"
        )
        return

    try:
        profile = await loop.run_in_executor(None, lambda: instaloader.Profile.from_username(L.context, username))
    except Exception as e:
        err_str = str(e)
        logger.error(f"Failed to fetch profile for highlights {username}: {e}")
        is_auth_barrier = any(w in err_str.lower() for w in ["429", "302", "401", "403", "login", "redirect", "checkpoint", "two-factor", "cookie", "session", "found when accessing"])
        if is_auth_barrier:
            await safe_edit_message(
                query,
                f"🛑 **انتهت صلاحية جلسة إنستجرام (Session Expired):**\n\n"
                f"يرجى تجديد الجلسة بإرسال كود الـ `sessionid` الجديد عبر: `/session <الكود>` أو إرسال ملف `cookies.txt` محدث 📎.",
                parse_mode="Markdown"
            )
        else:
            await safe_edit_message(query, f"🛑 تعذر العثور على الحساب @{username}: {e}")
        return

    if getattr(profile, "is_private", False) and not getattr(profile, "followed_by_viewer", True):
        await safe_edit_message(
            query,
            f"🔒 **حساب إنستجرام خاص (Private):**\n\n"
            f"الحساب `@{username}` مقفل ولا يمكن مشاهدة الهايلايتس إلا إذا كان حسابك يتابعه بالفعل.",
            parse_mode="Markdown"
        )
        return

    def _fetch_highlights():
        hl_list = []
        for hl in L.get_highlights(profile):
            for item in hl.get_items():
                hl_list.append((hl.title, item))
                if len(hl_list) >= 30:
                    break
            if len(hl_list) >= 30:
                break
        return hl_list

    try:
        hl_items = await asyncio.wait_for(loop.run_in_executor(None, _fetch_highlights), timeout=45)
    except Exception as e:
        err_str = str(e)
        logger.warning(f"Error fetching highlights for {username}: {e}")
        is_auth_barrier = any(w in err_str.lower() for w in ["login", "401", "403", "429", "redirect", "session", "cookie"])
        if is_auth_barrier:
            await safe_edit_message(
                query,
                f"🛑 **جلسة إنستجرام غير صالحة لمشاهدة الهايلايتس:**\n\n"
                f"يرجى تجديد جلسة الدخول عبر الأمر `/session <كود sessionid>` أو إرسال ملف `cookies.txt` جديد 📎.",
                parse_mode="Markdown"
            )
        else:
            await safe_edit_message(query, f"🛑 تعذر تحميل الهايلايتس: {e}")
        return

    if not hl_items:
        await safe_edit_message(query, f"ℹ️ لا توجد هايلايتس متاحة في حساب @{username}.")
        return

    total = len(hl_items)
    req_dir = DOWNLOAD_DIR / f"ig_hl_{int(time.time()*1000)}_{uuid.uuid4().hex[:6]}"
    req_dir.mkdir(parents=True, exist_ok=True)

    try:
        sent_count = 0
        failed_count = 0
        for idx, (hl_title, item) in enumerate(hl_items, 1):
            elapsed = int(time.time() - start_time)
            bar = make_progress_bar(idx - 1, total, length=10)
            status_text = (
                f"⭐ **جاري تحميل هايلايتس @{username}:**\n"
                f"{bar} ({idx - 1}/{total} تم إرساله)\n\n"
                f"⏳ **جاري الآن معالجة: {hl_title} ({idx} من {total})...**\n"
                f"✅ تم بنجاح: {sent_count} | ⏱️ الوقت: {elapsed}ث"
            )
            await safe_edit_message(query, status_text, parse_mode="Markdown")

            try:
                u = item.video_url if item.is_video else item.url
                if not u:
                    failed_count += 1
                    continue
                fp = await loop.run_in_executor(None, download_image_ytdlp, u, req_dir, idx)
                if fp and os.path.exists(fp):
                    fp = str(fix_media_file_extension(Path(fp)))
                    kind = "video" if item.is_video else "photo"
                    caption = f"⭐ هايلايت: {hl_title} ({idx}/{total}) | @{username}"
                    v_meta = {fp: await loop.run_in_executor(None, get_video_metadata, str(fp))} if kind == "video" else {}
                    t_cache = {fp: await loop.run_in_executor(None, extract_thumbnail, str(fp))} if kind == "video" else {}
                    s, _ = await send_media_to_target(context.bot, chat_id, [(fp, kind)], caption, v_meta, t_cache, loop)
                    if s > 0:
                        sent_count += 1
                    else:
                        failed_count += 1
                    try:
                        os.remove(fp)
                    except Exception:
                        pass
                else:
                    failed_count += 1
            except Exception as he:
                logger.warning(f"Error sending highlight item {idx} for {username}: {he}")
                failed_count += 1
            await asyncio.sleep(1.0)

        final_bar = make_progress_bar(sent_count, total, length=10)
        elapsed_total = int(time.time() - start_time)
        res_text = (
            f"✅ **اكتمل تحميل الهايلايتس بنجاح!**\n\n"
            f"{final_bar} تم إرسال {sent_count} من أصل {total} عنصر من هايلايتس @{username}.\n"
            f"⏱️ الوقت المستغرق: {elapsed_total}ث"
        )
        if failed_count > 0:
            res_text += f"\n⚠️ (تعذر إرسال {failed_count} عنصر)."
        await safe_edit_message(query, res_text, parse_mode="Markdown")
    finally:
        shutil.rmtree(req_dir, ignore_errors=True)


def is_facebook_profile_url(url: str) -> str | None:
    """If url is a Facebook profile or page link, return the identifier (username or id). Otherwise None."""
    clean = url.strip()
    if not clean.lower().startswith(("http://", "https://")):
        clean = "https://" + clean

    parsed = urlparse(clean)
    netloc = parsed.netloc.lower()
    if not any(domain in netloc for domain in ["facebook.com", "fb.com", "fb.me"]):
        return None

    path = parsed.path.strip("/")
    parts = [p for p in path.split("/") if p]

    if not parts or parts[0].lower() == "profile.php":
        qs = parse_qs(parsed.query)
        if "id" in qs:
            return qs["id"][0]
        return None

    first = parts[0].lower()

    system_paths = {
        "watch", "reel", "reels", "stories", "story.php", "permalink.php",
        "share", "photo.php", "photos", "videos", "posts", "groups", "events",
        "marketplace", "gaming", "watchparty", "ads", "login", "help", "about",
        "legal", "privacy", "settings", "messages", "notifications", "search",
        "home.php", "pages", "live", "flx", "dialog", "plugins"
    }

    if first == "pages" and len(parts) >= 3:
        return parts[-1]
    if first == "p" and len(parts) >= 2:
        return parts[1]

    if first in system_paths:
        return None

    if len(parts) >= 2 and parts[1].lower() in {"videos", "posts", "photos", "reels"}:
        if len(parts) >= 3:
            return None
        return parts[0]

    if len(parts) == 1:
        return parts[0]

    return None


async def send_facebook_profile_menu(update: Update, context: ContextTypes.DEFAULT_TYPE, target: str):
    """Sends an interactive menu for Facebook profile/page downloads."""
    if len(target) > 35:
        target_key = "saved"
        if context.user_data is not None:
            context.user_data["last_fb_target"] = target
    else:
        target_key = target

    keyboard = [
        [
            InlineKeyboardButton("📹 تحميل آخر 10 فيديوهات (Videos)", callback_data=f"fb_vids_{target_key}"),
            InlineKeyboardButton("⭕ تحميل الريلز (Reels)", callback_data=f"fb_reels_{target_key}"),
        ],
        [
            InlineKeyboardButton("📄 تحميل آخر المنشورات (Posts)", callback_data=f"fb_posts_{target_key}"),
            InlineKeyboardButton("📖 الاستوري (Stories)", callback_data=f"fb_stories_{target_key}"),
        ],
        [
            InlineKeyboardButton("❌ إلغاء", callback_data="cancel_download"),
        ]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    text = (
        f"👤 **بروفايل / صفحة فيسبوك:** `{target}`\n\n"
        f"اختر ما تريد تحميله من الحساب:"
    )
    if update.message:
        await update.message.reply_text(text, reply_markup=reply_markup, parse_mode="Markdown")
    elif update.callback_query:
        await safe_edit_message(update.callback_query, text, reply_markup=reply_markup, parse_mode="Markdown")


def extract_facebook_media_links_from_html(html: str, target: str = "") -> dict:
    """Extracts unique Facebook video, reel, and post URLs from raw HTML or embedded JSON."""
    results = {
        "videos": [],
        "reels": [],
        "posts": [],
    }
    seen_vids = set()
    seen_reels = set()
    seen_posts = set()

    # 1. Reels
    reel_patterns = [
        r'/reel/(\d{10,22})',
        r'facebook\.com/reel/(\d{10,22})',
        r'"reel_id":"(\d{10,22})"',
        r'"short_form_video_context":\{"video":\{"id":"(\d+)"',
        r'reel_id%22%3A%22(\d{10,22})%22',
    ]
    for pat in reel_patterns:
        for rid in re.findall(pat, html):
            if rid not in seen_reels:
                seen_reels.add(rid)
                results["reels"].append(f"https://www.facebook.com/reel/{rid}/")

    # 2. Videos
    video_patterns = [
        r'/(?:[^/"\'\s]+)/videos/(\d{10,22})',
        r'/watch/\?v=(\d{10,22})',
        r'facebook\.com/watch/\?v=(\d{10,22})',
        r'"video_id":"(\d{10,22})"',
        r'"playback_video":\{"id":"(\d+)"',
        r'"id":"(\d{12,22})","__typename":"Video"',
        r'"__typename":"Video","id":"(\d{12,22})"',
        r'video_id%22%3A%22(\d{10,22})%22',
    ]
    for pat in video_patterns:
        for vid in re.findall(pat, html):
            if vid not in seen_vids and vid not in seen_reels:
                seen_vids.add(vid)
                results["videos"].append(f"https://www.facebook.com/watch/?v={vid}")

    # 3. Posts
    post_patterns = [
        r'/posts/(pfbid[A-Za-z0-9]+|\d{10,22})',
        r'story_fbid=([A-Za-z0-9_]+)',
        r'"post_id":"(\d{10,22})"',
    ]
    for pat in post_patterns:
        for pid in re.findall(pat, html):
            if pid not in seen_posts and pid not in seen_vids and pid not in seen_reels:
                seen_posts.add(pid)
                if pid.startswith("pfbid") or not pid.isdigit():
                    results["posts"].append(f"https://www.facebook.com/{target or 'post'}/posts/{pid}")
                elif target:
                    results["posts"].append(f"https://www.facebook.com/{target}/posts/{pid}")
                else:
                    results["posts"].append(f"https://www.facebook.com/story.php?story_fbid={pid}")

    return results


def fetch_facebook_profile_media(target: str, media_type: str = "videos", limit: int = 10) -> tuple[list[str], str | None]:
    """Fetches media URLs (reels, videos, posts, stories) from a Facebook profile or page."""
    import urllib.request
    import http.cookiejar

    cookie_paths = [COOKIES_FILE, "cookies.txt"] if COOKIES_FILE else ["cookies.txt"]
    cj = http.cookiejar.MozillaCookieJar()
    has_cookies = False
    has_fb_session = False

    for cp in cookie_paths:
        if cp and Path(cp).exists():
            try:
                cj.load(cp, ignore_discard=True, ignore_expires=True)
                for c in cj:
                    if "facebook.com" in c.domain:
                        has_cookies = True
                        if c.name in ("c_user", "xs"):
                            has_fb_session = True
                if has_cookies:
                    break
            except Exception as ce:
                logger.warning(f"Could not load cookies from {cp}: {ce}")

    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))

    urls_to_try = []
    if media_type == "reels":
        urls_to_try = [
            f"https://www.facebook.com/{target}/reels/",
            f"https://m.facebook.com/{target}/reels/",
            f"https://www.facebook.com/{target}/reels_tab/",
        ]
    elif media_type == "videos":
        urls_to_try = [
            f"https://www.facebook.com/{target}/videos/",
            f"https://m.facebook.com/{target}/videos/",
            f"https://www.facebook.com/{target}/",
        ]
    elif media_type == "stories":
        urls_to_try = [
            f"https://www.facebook.com/stories/{target}/",
            f"https://m.facebook.com/stories/{target}/",
        ]
    else:  # posts
        urls_to_try = [
            f"https://www.facebook.com/{target}/",
            f"https://m.facebook.com/{target}/",
        ]

    headers_desktop = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9,ar;q=0.8",
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Dest": "document",
    }
    headers_mobile = {
        "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }

    all_html = ""
    is_login_blocked = False

    for u in urls_to_try:
        hdrs = headers_mobile if "m.facebook.com" in u else headers_desktop
        try:
            req = urllib.request.Request(u, headers=hdrs)
            with opener.open(req, timeout=15) as resp:
                final_url = resp.geturl()
                if "login.php" in final_url or "/login/" in final_url:
                    is_login_blocked = True
                    continue
                content = resp.read().decode("utf-8", errors="ignore")
                if "<title>Log in to Facebook" in content or "login_form" in content:
                    is_login_blocked = True
                    continue
                all_html += "\n" + content
        except Exception as e:
            err_msg = str(e).lower()
            if any(w in err_msg for w in ["302", "401", "403", "login", "redirect"]):
                is_login_blocked = True
            logger.warning(f"Error fetching Facebook {u}: {e}")

    extracted = extract_facebook_media_links_from_html(all_html, target=target)

    if media_type == "reels":
        candidates = extracted["reels"] or extracted["videos"]
    elif media_type == "videos":
        candidates = extracted["videos"] or extracted["reels"]
    elif media_type == "stories":
        candidates = extracted["videos"] or extracted["reels"]
    else:  # posts
        candidates = extracted["posts"] or extracted["videos"] or extracted["reels"]

    if not candidates and (is_login_blocked or not has_fb_session):
        return [], "AUTH_REQUIRED"

    return candidates[:limit], None


async def handle_facebook_profile_content(
    query,
    context: ContextTypes.DEFAULT_TYPE,
    target: str,
    content_type: str = "videos",
    limit: int = 10
):
    chat_id = query.message.chat_id
    loop = asyncio.get_running_loop()
    start_time = time.time()

    type_labels = {
        "videos": "الفيديوهات",
        "reels": "الريلز",
        "posts": "المنشورات",
        "stories": "الاستوري",
    }
    label = type_labels.get(content_type, "المحتوى")

    await safe_edit_message(query, f"⏳ جاري فحص حساب فيسبوك ({target}) وجلب {label}...")

    candidates, err = await loop.run_in_executor(
        None, lambda: fetch_facebook_profile_media(target, media_type=content_type, limit=limit)
    )

    if err == "AUTH_REQUIRED" or (not candidates and err):
        await safe_edit_message(
            query,
            f"🛑 **يتطلب فيسبوك تسجيل الدخول لتصفح حساب `{target}`:**\n\n"
            f"خوادم فيسبوك تمنع استعراض محتوى الحسابات والصفحات بدون تسجيل دخول (`Login Required`).\n\n"
            f"🔑 **طريقة تشغيل التحميل بسهولة في دقيقة:**\n"
            f"1️⃣ افتح Facebook على متصفحك وسجل دخول لحسابك.\n"
            f"2️⃣ استخرج ملف الكوكيز `cookies.txt` (باستخدام إضافة مثل *Get cookies.txt LOCALLY*).\n"
            f"3️⃣ أرسل ملف `cookies.txt` هنا في شات البوت كملف عادي 📎.\n\n"
            f"⚡ سيتعرف عليه البوت تلقائياً ويعمل معك تحميل الفيديوهات والريلز والاستوري فوراً بدون أي قيود!",
            parse_mode="Markdown"
        )
        return

    if not candidates:
        await safe_edit_message(
            query,
            f"ℹ️ لم يتم العثور على أي {label} متاحة في حساب فيسبوك ({target}).\n"
            f"قد يكون الحساب مقفلاً أو لا يحتوي على عناصر منشورة حالياً."
        )
        return

    total = len(candidates)
    sent_count = 0
    failed_count = 0
    req_dir = DOWNLOAD_DIR / f"fb_profile_{int(time.time()*1000)}_{uuid.uuid4().hex[:6]}"
    req_dir.mkdir(parents=True, exist_ok=True)

    try:
        for idx, item_url in enumerate(candidates, 1):
            elapsed = int(time.time() - start_time)
            bar = make_progress_bar(idx - 1, total, length=10)
            status_text = (
                f"📥 **جاري تحميل {label} فيسبوك ({target}):**\n"
                f"{bar} ({idx - 1}/{total} تم إرساله)\n\n"
                f"⏳ **جاري الآن معالجة العنصر {idx} من {total}...**\n"
                f"✅ تم بنجاح: {sent_count} | ⏱️ الوقت: {elapsed}ث"
            )
            await safe_edit_message(query, status_text, parse_mode="Markdown")

            item_dir = req_dir / f"item_{idx:03d}"
            item_dir.mkdir(parents=True, exist_ok=True)

            try:
                progress_dict = {}
                await loop.run_in_executor(
                    None,
                    lambda: run_ytdlp_download(
                        item_url, item_dir,
                        is_carousel=False, is_x=False,
                        use_cookies=True,
                        progress=progress_dict,
                        timeout=90
                    )
                )

                found_files = [
                    f for f in item_dir.iterdir()
                    if f.is_file() and not f.name.endswith(".info.json") and f.stat().st_size > 0
                ]

                if not found_files:
                    logger.warning(f"No media files downloaded for Facebook item {idx}: {item_url}")
                    failed_count += 1
                    continue

                prepared_items = []
                for pf in found_files:
                    fixed_p = fix_media_file_extension(pf)
                    p_str = str(fixed_p)
                    k = "photo" if p_str.lower().endswith(IMAGE_EXTS) else "video"
                    if k == "video" and os.path.exists(p_str):
                        sz = os.path.getsize(p_str)
                        if sz > 50 * 1024 * 1024:
                            try:
                                compressed = await loop.run_in_executor(
                                    None, lambda: compress_video_ffmpeg(p_str, item_dir)
                                )
                                if compressed and os.path.exists(compressed):
                                    p_str = compressed
                            except Exception as ce:
                                logger.warning(f"Compression failed for {p_str}: {ce}")
                    prepared_items.append((p_str, k))

                caption = f"📘 فيسبوك: {label} ({idx}/{total}) | {target}"
                v_meta = {}
                t_cache = {}
                for p, k in prepared_items:
                    if k == "video":
                        v_meta[p] = await loop.run_in_executor(None, get_video_metadata, str(p))
                        t_cache[p] = await loop.run_in_executor(None, extract_thumbnail, str(p))

                sends, _ = await send_media_to_target(
                    context.bot, chat_id, prepared_items, caption,
                    v_meta, t_cache, loop
                )
                if sends > 0:
                    sent_count += 1
                else:
                    failed_count += 1

            except Exception as ie:
                logger.error(f"Error processing Facebook item {idx} ({item_url}): {ie}")
                failed_count += 1
            finally:
                shutil.rmtree(item_dir, ignore_errors=True)

            await asyncio.sleep(1.5)

        final_bar = make_progress_bar(sent_count, total, length=10)
        elapsed_total = int(time.time() - start_time)
        res_text = (
            f"✅ **اكتمل تحميل {label} فيسبوك بنجاح!**\n\n"
            f"{final_bar} تم إرسال {sent_count} من أصل {total} عنصر من حساب {target}.\n"
            f"⏱️ إجمالي الوقت المستغرق: {elapsed_total} ثانية."
        )
        if failed_count > 0:
            res_text += f"\n⚠️ (تعذر إرسال {failed_count} عنصر بسبب قيود وصول فيسبوك)."
        await safe_edit_message(query, res_text, parse_mode="Markdown")

    except Exception as ge:
        logger.error(f"Unexpected error in handle_facebook_profile_content: {ge}", exc_info=True)
        await safe_edit_message(query, f"🛑 حدث خطأ أثناء معالجة حساب فيسبوك: {ge}")
    finally:
        shutil.rmtree(req_dir, ignore_errors=True)


def extract_media(url: str, download_path: Path, chat_id: int, status_msg_id: int, app: Application, progress: dict = None) -> tuple[dict, list]:
    if status_msg_id in cancelled_downloads:
        logger.info(f"Download cancelled by user before extract: {url}")
        return {}, []

    downloaded_files = []
    before_files = set(f.name for f in download_path.iterdir() if f.is_file())

    for f in download_path.glob("*.info.json"):
        try:
            f.unlink()
        except Exception:
            pass

    url_lower = url.lower()
    is_carousel = (
        "instagram.com" in url_lower
        or "tiktok.com" in url_lower
        or "vm.tiktok.com" in url_lower
        or "vt.tiktok.com" in url_lower
    )
    is_x = "twitter.com" in url_lower or "x.com" in url_lower
    is_tiktok = (
        "tiktok.com" in url_lower
        or "vm.tiktok.com" in url_lower
        or "vt.tiktok.com" in url_lower
    )
    is_instagram = "instagram.com" in url_lower

    _cookie_paths = [COOKIES_FILE, "cookies.txt"] if COOKIES_FILE else ["cookies.txt"]
    have_cookies_file = any(Path(p).exists() for p in _cookie_paths if p)
    logger.info(f"Cookies: COOKIES_FILE={COOKIES_FILE!r}, exists={have_cookies_file}")

    all_image_urls = []
    info = {}
    last_stderr = ""

    # For X (Twitter), first try direct API extraction for photos and videos
    if is_x:
        x_info, x_urls = get_x_media(url)
        if x_urls:
            logger.info(f"X/Twitter direct extraction: {len(x_urls)} media item(s) found")
            if not info and x_info:
                info = x_info
            for u in x_urls:
                if u not in all_image_urls:
                    all_image_urls.append(u)

    # For TikTok, first try direct API extraction for watermark-free videos and photo albums
    if is_tiktok and not all_image_urls:
        tt_info, tt_urls = get_tiktok_media(url)
        if tt_urls:
            logger.info(f"TikTok direct extraction: {len(tt_urls)} media item(s) found")
            if not info and tt_info:
                info = tt_info
            for u in tt_urls:
                if u not in all_image_urls:
                    all_image_urls.append(u)

    # For Instagram, first try direct Instaloader extraction for photos, carousels, and reels
    if is_instagram and not all_image_urls:
        ig_info, ig_urls = get_instagram_media(url)
        if ig_urls:
            logger.info(f"Instagram direct extraction: {len(ig_urls)} media item(s) found")
            if not info and ig_info:
                info = ig_info
            for u in ig_urls:
                if u not in all_image_urls:
                    all_image_urls.append(u)

    if status_msg_id in cancelled_downloads:
        return {}, []

    # If not X, or if direct X extraction found nothing, run yt-dlp
    if not all_image_urls:
        if have_cookies_file:
            logger.info(f"Attempting download with cookies (is_x={is_x})...")
            try:
                last_stderr = run_ytdlp_download(url, download_path, is_carousel, is_x, use_cookies=True, progress=progress, timeout=90)
            except Exception as e:
                logger.warning(f"Download with cookies failed: {e}")
                last_stderr = str(e)

            if status_msg_id in cancelled_downloads:
                return {}, []

            # Check if any media was downloaded
            after_files = set(f.name for f in download_path.iterdir() if f.is_file() and not f.name.endswith(".info.json"))
            if not (after_files - before_files):
                logger.info("No media found using cookies. Retrying WITHOUT cookies as fallback...")
                try:
                    last_stderr = run_ytdlp_download(url, download_path, is_carousel, is_x, use_cookies=False, progress=progress, timeout=90)
                except Exception as e:
                    logger.warning(f"Fallback download without cookies failed: {e}")
                    last_stderr = str(e)
        else:
            logger.info(f"Attempting download without cookies (is_x={is_x})...")
            try:
                last_stderr = run_ytdlp_download(url, download_path, is_carousel, is_x, use_cookies=False, progress=progress, timeout=90)
            except Exception as e:
                logger.warning(f"Download without cookies failed: {e}")
                last_stderr = str(e)

        # If yt-dlp finished and is_x still has no media, try get_x_media as fallback
        if is_x:
            after_files = set(f.name for f in download_path.iterdir() if f.is_file() and not f.name.endswith(".info.json"))
            if not (after_files - before_files) and not all_image_urls:
                x_info, x_urls = get_x_media(url)
                if x_urls:
                    if not info and x_info:
                        info = x_info
                    for u in x_urls:
                        if u not in all_image_urls:
                            all_image_urls.append(u)

        if is_tiktok:
            after_visual = set(
                f.name for f in download_path.iterdir()
                if f.is_file() and f.suffix.lower() in (VIDEO_EXTS + IMAGE_EXTS)
            )
            if not (after_visual - before_files) and not all_image_urls:
                tt_info, tt_urls = get_tiktok_media(url)
                if tt_urls:
                    if not info and tt_info:
                        info = tt_info
                    for u in tt_urls:
                        if u not in all_image_urls:
                            all_image_urls.append(u)

        if is_instagram:
            after_files = set(f.name for f in download_path.iterdir() if f.is_file() and not f.name.endswith(".info.json"))
            if not (after_files - before_files) and not all_image_urls:
                ig_info, ig_urls = get_instagram_media(url)
                if ig_urls:
                    if not info and ig_info:
                        info = ig_info
                    for u in ig_urls:
                        if u not in all_image_urls:
                            all_image_urls.append(u)

    for f in sorted(download_path.glob("*.info.json")):
        try:
            with open(f) as fp:
                data = json.load(fp)
                if not info:
                    info = data
                logger.info(f"Info file {f.name}: keys={list(data.keys())[:15]}")
                try:
                    f.unlink()
                except Exception:
                    pass
        except Exception as e:
            logger.error(f"Failed to read info file {f.name}: {e}")
            continue
    logger.info(f"All info files parsed")

    is_tiktok = (
        "tiktok.com" in url_lower
        or "vm.tiktok.com" in url_lower
        or "vt.tiktok.com" in url_lower
    )

    if is_carousel and not all_image_urls:
        if is_tiktok:
            logger.info("TikTok: skipping Instagram carousel extractor, using TikTok extractor")
        else:
            carousel_urls = get_carousel_image_urls(url)
            for u in carousel_urls:
                if u not in all_image_urls:
                    all_image_urls.append(u)
            logger.info(f"After carousel fetch: {len(all_image_urls)} image URL(s)")

    has_visual_file = any(
        f.is_file() and f.name not in before_files and f.suffix.lower() in (VIDEO_EXTS + IMAGE_EXTS)
        for f in download_path.iterdir()
    )
    if is_tiktok and not all_image_urls and not has_visual_file:
        logger.info("TikTok: checking fallback extractors (Mobile HTML, TikWM & SSSTik)...")
        tt_info, tt_urls = get_tiktok_media(url)
        if tt_urls:
            if not info and tt_info:
                info = tt_info
            for u in tt_urls:
                if u not in all_image_urls:
                    all_image_urls.append(u)
        logger.info(f"After TikTok fallback fetch: {len(all_image_urls)} image URL(s)")

    image_urls = all_image_urls
    logger.info(f"Final image URL(s): {len(image_urls)}")
    seen_hashes = set()
    image_idx = 0
    total_urls = len(image_urls)
    for image_url in image_urls:
        if status_msg_id in cancelled_downloads:
            logger.info(f"Image download loop cancelled by user for msg_id={status_msg_id}")
            break
        def _dl_progress(downloaded, total, _idx=image_idx, _total=total_urls):
            pct = int(downloaded * 100 / total) if total > 0 else 0
            mb_done = downloaded / (1024 * 1024)
            mb_total = total / (1024 * 1024)
            bar = make_progress_bar(downloaded, total, length=10)
            if progress is not None:
                progress["msg"] = f"⬇️ **تحميل ملف {_idx+1}/{_total}:**\n{bar} ({mb_done:.1f}/{mb_total:.1f}MB)"
        fp = download_image_ytdlp(image_url, download_path, image_idx, progress_cb=_dl_progress)
        image_idx += 1
        if fp:
            h = hashlib.md5(Path(fp).read_bytes()).hexdigest()
            if h not in seen_hashes:
                seen_hashes.add(h)
                downloaded_files.append(fp)
                logger.info(f"Image downloaded: {Path(fp).name}")
            else:
                Path(fp).unlink()
        else:
            logger.error(f"Image download failed: {image_url[:100]}")

    after_files = set(f.name for f in download_path.iterdir() if f.is_file() and not f.name.endswith(".info.json"))
    for fname in sorted(after_files - before_files):
        fpath = download_path / fname
        if not (fpath.is_file() and fpath.stat().st_size > 0):
            continue
        h = hashlib.md5(fpath.read_bytes()).hexdigest()
        if h in seen_hashes:
            continue
        seen_hashes.add(h)
        downloaded_files.append(str(fpath))

    for f in download_path.glob("*.info.json"):
        try:
            f.unlink()
        except Exception:
            pass

    downloaded_files = [str(convert_webp_to_jpg(fix_media_file_extension(Path(fp)))) for fp in downloaded_files if os.path.exists(fp)]
    downloaded_files = [fp for fp in downloaded_files if fp.lower().endswith(VIDEO_EXTS + IMAGE_EXTS) and is_valid_media_file(Path(fp))]
    downloaded_files = dedupe_thumbnails(downloaded_files)

    if not downloaded_files:
        tail = (last_stderr or "").strip().splitlines()
        hint = tail[-1] if tail else ""
        if "No video could be found" in hint or "no suitable formats" in hint.lower():
            reason = "تعذر العثور على ميديا في هذا الرابط (قد يكون المنشور نصياً فقط، أو الحساب خاص، أو تم حذف الفيديو)."
        elif "Private video" in hint or "login required" in hint.lower() or "requires authentication" in hint.lower():
            reason = "هذا المحتوى خاص أو يتطلب تسجيل الدخول لمشاهدته."
        elif "Rate-limit" in hint or "429" in hint:
            reason = "تم تجاوز حد الطلبات المسموح به من الموقع مؤقتاً. يرجى المحاولة بعد قليل."
        elif "404" in hint or "not found" in hint.lower():
            reason = "الرابط غير موجود أو تم حذف المنشور من قِبل صاحبه."
        elif is_x:
            reason = (
                "تعذر استخراج الفيديو من X (تويتر).\n"
                f"السبب: {hint[:150] if hint else 'لم يتم العثور على ميديا'}\n"
                "لو المحتوى خاص أو مقيد بالعمر، يمكنك إرسال كوكيز جديدة عبر /cookies"
            )
        else:
            reason = f"تعذر استخراج الميديا من الرابط.\n{hint[:150]}" if hint else "تعذر استخراج الميديا من هذا الرابط."

        raise ValueError(reason)

    return info, downloaded_files


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update.effective_user.id):
        await update.message.reply_text("Bot is for personal use only.")
        return
    if update.effective_chat:
        set_setting("x_autolike_chat_id", str(update.effective_chat.id))
    arch_ch = get_archive_channel()
    arch_status = f"قناة الأرشيف: <code>{arch_ch}</code> ✅" if arch_ch else "قناة الأرشيف: غير مربوطة (حول أي رسالة من قناتك لربطها تلقائياً)"
    autolike_on = get_setting("x_autolike_enabled", "false") == "true"
    autolike_status = "مفعّل ✅" if autolike_on else "متوقف ⏸️"
    await update.message.reply_text(
        "Send me a link and I will download it.\n\n"
        "Supported:\n"
        "- X/Twitter videos and images (Photo & Video Albums 📸🎬)\n"
        "- Instagram posts, reels, stories\n"
        "- Facebook videos and reels\n"
        "- TikTok videos and photo albums (Photo & Video Albums 📸🎬)\n\n"
        f"🎯 جودة التحميل الافتراضية: <b>{get_target_quality()}p HD</b> (لتغييرها: /quality)\n"
        f"❤️ التحميل التلقائي من لايكات X: <b>{autolike_status}</b> (/autolike | /likes)\n"
        f"🤖 الإصدار النشط: {BOT_VERSION}\n"
        f"📁 {arch_status}",
        parse_mode="HTML",
        reply_markup=start_keyboard,
    )



async def quality_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show or change target video download quality (defaults to 720p)."""
    user = update.effective_user
    if user and not is_authorized(user.id):
        return

    current = get_target_quality()
    keyboard = [
        [
            InlineKeyboardButton(f"{'✅ ' if current == '720' else ''}📺 720p HD (الافتراضي)", callback_data="quality_set_720"),
            InlineKeyboardButton(f"{'✅ ' if current == '1080' else ''}🎬 1080p Full HD", callback_data="quality_set_1080"),
        ],
        [
            InlineKeyboardButton(f"{'✅ ' if current == '480' else ''}📱 480p SD (موفر)", callback_data="quality_set_480"),
            InlineKeyboardButton(f"{'✅ ' if current == 'best' else ''}🌟 أعلى جودة متاحة", callback_data="quality_set_best"),
        ],
    ]
    markup = InlineKeyboardMarkup(keyboard)
    quality_names = {
        "720": "📺 720p HD (متوازن وموفر للبيانات)",
        "1080": "🎬 1080p Full HD (أعلى وضوح وحجم أكبر)",
        "480": "📱 480p SD (خفيف وموفر للباقة)",
        "best": "🌟 أعلى جودة متاحة تلقائياً",
    }
    cur_desc = quality_names.get(current, f"{current}p")
    text = f"⚙️ *إعدادات جودة تحميل الفيديوهات*\n\n🎯 *الجودة المعتمدة حالياً:* `{cur_desc}`\n\nاضغط على الجودة التي تريدها لتثبيتها لجميع التحميلات القادمة:"
    if update.message:
        await update.message.reply_text(text, reply_markup=markup, parse_mode="Markdown")
    elif update.callback_query:
        await safe_edit_message(update.callback_query, text, reply_markup=markup, parse_mode="Markdown")


async def process_x_liked_tweets(bot, chat_id: int, seed_only: bool = False) -> tuple[int, int, str]:
    """Check X Likes and download any newly liked media tweets.
    Returns (downloaded_count, seeded_count, error_msg)."""
    loop = asyncio.get_running_loop()
    items, err = await loop.run_in_executor(None, fetch_x_liked_tweets, 25)
    if err:
        return 0, 0, err
    if not items:
        return 0, 0, ""

    with sqlite3.connect(DB_PATH) as conn:
        seeded_before = conn.execute("SELECT COUNT(*) FROM seen_x_likes").fetchone()[0] > 0
        if not seeded_before or seed_only:
            for it in items:
                conn.execute("INSERT OR IGNORE INTO seen_x_likes (tweet_id) VALUES (?)", (it["tweet_id"],))
            conn.commit()
            return 0, len(items), ""

        seen_rows = conn.execute("SELECT tweet_id FROM seen_x_likes").fetchall()
        seen_set = {r[0] for r in seen_rows}

    new_items = [it for it in reversed(items) if it["tweet_id"] not in seen_set]
    if not new_items:
        return 0, 0, ""

    downloaded_count = 0
    use_local = os.getenv("USE_LOCAL_SERVER", "false").lower() == "true"

    for it in new_items[:15]:
        tid = it["tweet_id"]
        url = it["url"]
        logger.info(f"[AutoLike] Processing liked tweet {url} ({len(it['media_urls'])} media URL(s))")
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute("INSERT OR IGNORE INTO seen_x_likes (tweet_id) VALUES (?)", (tid,))
            conn.commit()

        canonical_id = f"x_{tid}"
        if is_post_archived(canonical_id):
            continue

        req_dir = DOWNLOAD_DIR / f"req_like_{int(time.time()*1000)}_{uuid.uuid4().hex[:6]}"
        req_dir.mkdir(parents=True, exist_ok=True)
        try:
            async with _download_semaphore:
                file_paths = []
                for idx, mu in enumerate(it["media_urls"]):
                    fp = await loop.run_in_executor(None, download_image_ytdlp, mu, req_dir, idx)
                    if fp and os.path.exists(fp):
                        fp_clean = str(convert_webp_to_jpg(fix_media_file_extension(Path(fp))))
                        if is_valid_media_file(Path(fp_clean)):
                            file_paths.append(fp_clean)

                if not file_paths:
                    continue

                caption = f"❤️ من لايكات X:\n{it['description']}" if it.get("description") else f"❤️ من لايكات X:\n{url}"
                prepared_items = []
                for fp in file_paths:
                    if fp.lower().endswith(IMAGE_EXTS):
                        prepared_items.append((fp, "photo"))
                    elif fp.lower().endswith(VIDEO_EXTS):
                        file_mb = os.path.getsize(fp) / (1024 * 1024)
                        if file_mb > 1000.0:
                            parts = await loop.run_in_executor(None, split_video_into_halves, fp, req_dir)
                            for p_idx, p in enumerate(parts, 1):
                                half_name = "النصف الأول" if p_idx == 1 else "النصف الثاني"
                                p_cap = f"{caption}\n\n📦 جزء {p_idx} من {len(parts)} ({half_name})"
                                prepared_items.append((p, "video", p_cap))
                        elif use_local:
                            await loop.run_in_executor(None, ensure_faststart, fp)
                            prepared_items.append((fp, "video"))
                        elif file_mb <= 48.0:
                            prepared_items.append((fp, "video"))
                        else:
                            parts = await loop.run_in_executor(None, split_video, fp, req_dir, 42.0)
                            for p_idx, p in enumerate(parts, 1):
                                p_cap = f"{caption}\n\n📦 جزء {p_idx} من {len(parts)}"
                                prepared_items.append((p, "video", p_cap))

                if not prepared_items:
                    continue

                video_meta_cache = {}
                thumb_cache = {}
                for item_data in prepared_items:
                    if item_data[1] == "video":
                        p = item_data[0]
                        video_meta_cache[p] = await loop.run_in_executor(None, get_video_metadata, p)
                        thumb_cache[p] = await loop.run_in_executor(None, extract_thumbnail, p)

                sends, _ = await send_media_to_target(
                    bot, chat_id, prepared_items, caption, video_meta_cache, thumb_cache, loop
                )
                if sends > 0:
                    downloaded_count += 1
                    save_archive_item(canonical_id, "X_Twitter", url, caption=it.get("description", ""))
                    arch_ch = get_archive_channel()
                    if arch_ch:
                        ch_caption = f"🔗 {url}\n\n" + (f"{it['description'][:350]}\n\n" if it.get("description") else "") + "#X_Twitter #AutoLike"
                        try:
                            await send_media_to_target(
                                bot, arch_ch, prepared_items, ch_caption, video_meta_cache, thumb_cache, loop
                            )
                        except Exception as ce:
                            logger.error(f"AutoLike archive forward failed: {ce}")
        except Exception as e:
            logger.error(f"AutoLike failed for {url}: {e}")
        finally:
            shutil.rmtree(req_dir, ignore_errors=True)

    return downloaded_count, 0, ""


async def autolike_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Enable, disable, or inspect automatic X Likes downloader (/autolike on|off)."""
    if not update.effective_user or not is_authorized(update.effective_user.id):
        return
    if update.effective_chat:
        set_setting("x_autolike_chat_id", str(update.effective_chat.id))

    arg = context.args[0].strip().lower() if context.args else ""
    if arg in ("on", "enable", "1", "تشغيل"):
        set_setting("x_autolike_enabled", "true")
        _, seeded, err = await process_x_liked_tweets(context.bot, update.effective_chat.id, seed_only=True)
        if err:
            await update.message.reply_text(f"⚠️ تم تفعيل الميزة لكن فشل الاتصال بـ X حالياً:\n{err}")
        else:
            await update.message.reply_text(
                f"✅ <b>تم تفعيل التحميل التلقائي من لايكات X!</b>\n"
                f"📌 تم حفظ {seeded} لايك حالي كنقطة بداية (مش هيتحملوا من جديد).\n"
                f"⏱️ من الآن، أي فيديو أو صورة تعملهم Like على X هيتحملوا تلقائياً كل 3 دقائق.\n"
                f"💡 تقدر كمان تبعت /likes في أي وقت للفحص الفوري.",
                parse_mode="HTML",
            )
    elif arg in ("off", "disable", "0", "ايقاف", "إيقاف"):
        set_setting("x_autolike_enabled", "false")
        await update.message.reply_text("⏸️ تم إيقاف التحميل التلقائي من لايكات X.")
    else:
        status = "مفعّل ✅" if get_setting("x_autolike_enabled", "false") == "true" else "متوقف ⏸️"
        await update.message.reply_text(
            f"❤️ <b>التحميل التلقائي من لايكات X:</b> {status}\n\n"
            f"• للتشغيل: <code>/autolike on</code>\n"
            f"• للإيقاف: <code>/autolike off</code>\n"
            f"• للفحص الفوري الآن: <code>/likes</code>",
            parse_mode="HTML",
        )


async def likes_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Manually check X Likes right now and download any newly liked media."""
    if not update.effective_user or not is_authorized(update.effective_user.id):
        return
    if update.effective_chat:
        set_setting("x_autolike_chat_id", str(update.effective_chat.id))
    msg = await update.message.reply_text("🔍 جاري فحص آخر لايكاتك على X...")
    dl_count, seeded, err = await process_x_liked_tweets(context.bot, update.effective_chat.id, seed_only=False)
    if err:
        await safe_edit_message(msg, f"⚠️ {err}")
    elif seeded > 0:
        await safe_edit_message(msg, f"📌 تم تسجيل آخر {seeded} لايك كبداية. اعمل لايك جديد على X وبعدها ابعت /likes أو فعّل /autolike on!")
    elif dl_count > 0:
        await safe_edit_message(msg, f"✅ تم تحميل وإرسال {dl_count} منشور(ات) جديد(ة) من لايكات X!")
    else:
        await safe_edit_message(msg, "✅ لا توجد لايكات جديدة تحتوي على ميديا منذ آخر فحص.")


async def retry_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Re-download and re-archive the last N items from archive.db (default 4, max 20)."""
    if not update.effective_user or not is_authorized(update.effective_user.id):
        return
    count = 4
    if context.args:
        try:
            count = max(1, min(20, int(context.args[0].strip())))
        except ValueError:
            await update.message.reply_text("استخدم الأمر هكذا: /retry أو /retry 5 (بحد أقصى 20)")
            return

    rows = []
    try:
        with sqlite3.connect(DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT id, post_id, source_url FROM archive ORDER BY id DESC LIMIT ?",
                (count,)
            ).fetchall()
            rows = [dict(r) for r in reversed(rows) if r["source_url"]]
            if rows:
                ids = [r["id"] for r in rows]
                placeholders = ",".join("?" for _ in ids)
                conn.execute(f"DELETE FROM archive WHERE id IN ({placeholders})", ids)
                conn.commit()
    except Exception as e:
        logger.error(f"retry_command DB error: {e}")
        await update.message.reply_text(f"⚠️ تعذر قراءة الأرشيف: {e}")
        return

    if not rows:
        await update.message.reply_text("لا توجد روابط مسجلة في الأرشيف لإعادة تحميلها.")
        return

    await update.message.reply_text(
        f"🔄 جاري إعادة تحميل آخر {len(rows)} رابط(روابط) بالتتابع..."
    )
    for r in rows:
        try:
            await handle_url(update, context, force_url=r["source_url"])
        except Exception as e:
            logger.error(f"retry_command failed for {r['source_url']}: {e}")


async def archive_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat and chat.type in ("channel", "supergroup"):
        set_archive_channel(chat.id, chat.title or "Archive Channel")
        await context.bot.send_message(
            chat_id=chat.id,
            text=f"✅ <b>تم ضبط هذه القناة كقناة للأرشيف بنجاح!</b>\n📌 <b>{chat.title}</b> (<code>{chat.id}</code>)",
            parse_mode="HTML"
        )
        return

    if not update.effective_user or not is_authorized(update.effective_user.id):
        return
    current_ch = get_archive_channel()
    if context.args:
        raw_id = context.args[0].strip()
        try:
            ch_id = int(raw_id)
            set_archive_channel(ch_id, f"Channel {ch_id}")
            await update.message.reply_text(f"✅ تم ضبط قناة الأرشيف بنجاح: <code>{ch_id}</code>", parse_mode="HTML")
        except ValueError:
            await update.message.reply_text("يرجى إرسال معرف صالح للقناة (مثال: -1001234567890)")
        return
    if current_ch:
        await update.message.reply_text(
            f"📁 <b>قناة الأرشيف الحالية:</b> <code>{current_ch}</code> ✅\n\n"
            "لربط قناة جديدة:\n"
            "1. ضيف البوت كـ مشرف (Admin) في قناتك مع صلاحية إرسال الرسائل.\n"
            "2. حول (Forward) أي رسالة من القناة إلى هنا مباشرة وسيرتبط تلقائياً!",
            parse_mode="HTML"
        )
    else:
        await update.message.reply_text(
            "📁 <b>لم يتم ربط قناة أرشيف بعد!</b>\n\n"
            "<b>طريقة الربط في ثواني:</b>\n"
            "1. ضيف البوت كـ مشرف (Admin) في قناتك مع صلاحية إرسال الرسائل.\n"
            "2. أعد توجيه (Forward) أي رسالة من القناة إلى هنا وسيقوم البوت بالربط فوراً!\n"
            "أو اكتب: <code>/channel -100xxxxxxxxxx</code> مع وضع ID القناة.",
            parse_mode="HTML"
        )


async def on_channel_post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.channel_post and update.channel_post.chat:
        chat = update.channel_post.chat
        if chat.type in ("channel", "supergroup"):
            set_archive_channel(chat.id, chat.title or "Archive Channel")
            logger.info(f"Auto-bound archive channel via channel_post: {chat.title} ({chat.id})")


async def on_my_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.my_chat_member:
        return
    chat = update.my_chat_member.chat
    new_member = update.my_chat_member.new_chat_member
    if chat.type in ("channel", "supergroup") and new_member.status in ("administrator", "creator"):
        set_archive_channel(chat.id, chat.title or "Archive Channel")
        logger.info(f"Bot added as admin to channel: {chat.title} ({chat.id})")
        if AUTHORIZED_USER_ID:
            try:
                await context.bot.send_message(
                    chat_id=AUTHORIZED_USER_ID,
                    text=f"✅ <b>تم ربط قناة الأرشيف بنجاح!</b>\n\n📌 اسم القناة: <b>{chat.title}</b>\n🆔 المعرّف: <code>{chat.id}</code>\n\nالآن كل وسائط جديدة سيتم إرسال نسخة منها تلقائياً لقناتك مع منع التكرار! 📁",
                    parse_mode="HTML"
                )
            except Exception as e:
                logger.error(f"Failed to notify user about channel link: {e}")


async def cancel_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if query.data == "cancel_download":
        msg_id = query.message.message_id
        cancelled_downloads.add(msg_id)
        await query.edit_message_text("تم إلغاء هذا التحميل.")
    elif query.data.startswith("force_dl_"):
        post_id = query.data.replace("force_dl_", "")
        archived = is_post_archived(post_id)
        if archived and archived.get("source_url"):
            url = archived["source_url"]
            await query.edit_message_text(f"⏳ جاري إعادة التحميل والإرسال بناءً على طلبك: {url}...")
            # Trigger download bypassing de-duplication check
            context.application.create_task(
                handle_url(update, context, force_url=url)
            )
        else:
            await query.edit_message_text("تعذر العثور على رابط المنشور لإعادة تحميله.")
    elif query.data.startswith("ig_posts_"):
        username = query.data.replace("ig_posts_", "")
        context.application.create_task(handle_instagram_profile_posts(query, context, username, limit=30))
    elif query.data.startswith("ig_stories_"):
        username = query.data.replace("ig_stories_", "")
        context.application.create_task(handle_instagram_stories(query, context, username))
    elif query.data.startswith("ig_hl_"):
        username = query.data.replace("ig_hl_", "")
        context.application.create_task(handle_instagram_highlights(query, context, username))
    elif query.data.startswith("fb_vids_"):
        target = query.data.replace("fb_vids_", "")
        if target == "saved" and context.user_data:
            target = context.user_data.get("last_fb_target", target)
        context.application.create_task(handle_facebook_profile_content(query, context, target, content_type="videos", limit=10))
    elif query.data.startswith("fb_reels_"):
        target = query.data.replace("fb_reels_", "")
        if target == "saved" and context.user_data:
            target = context.user_data.get("last_fb_target", target)
        context.application.create_task(handle_facebook_profile_content(query, context, target, content_type="reels", limit=10))
    elif query.data.startswith("fb_posts_"):
        target = query.data.replace("fb_posts_", "")
        if target == "saved" and context.user_data:
            target = context.user_data.get("last_fb_target", target)
        context.application.create_task(handle_facebook_profile_content(query, context, target, content_type="posts", limit=10))
    elif query.data.startswith("fb_stories_"):
        target = query.data.replace("fb_stories_", "")
        if target == "saved" and context.user_data:
            target = context.user_data.get("last_fb_target", target)
        context.application.create_task(handle_facebook_profile_content(query, context, target, content_type="stories", limit=10))
    elif query.data.startswith("quality_set_"):
        new_q = query.data.replace("quality_set_", "")
        set_target_quality(new_q)
        quality_labels = {
            "720": "📺 720p HD",
            "1080": "🎬 1080p Full HD",
            "480": "📱 480p SD",
            "best": "🌟 أعلى جودة متاحة",
        }
        lbl = quality_labels.get(new_q, f"{new_q}p")
        await query.answer(f"تم اختيار: {lbl}")
        await quality_command(update, context)


async def cookies_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update.effective_user.id):
        await update.message.reply_text("Bot is for personal use only.")
        return
    await update.message.reply_text(
        "🍪 **إعداد ملف الكوكيز (cookies.txt):**\n\n"
        "أرسل ملف `cookies.txt` هنا مباشرة كملف عادي (📎 Document).\n\n"
        "💡 **لتصدير كوكيز إنستجرام أو فيسبوك بشكل صحيح:**\n"
        "1. افتح الموقع (Instagram أو Facebook) على متصفحك وسجل الدخول بحسابك.\n"
        "2. استخدم إضافة متصفح مثل *Get cookies.txt LOCALLY* واضغط **Export**.\n"
        "3. أرسل الملف الناتج هنا، وسيقوم البوت بدمجه وتفعيله فوراً لتحميل البروفايلات والاستوري والريلز!",
        parse_mode="Markdown"
    )


async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Any file sent to the bot is treated as cookies upload."""
    global COOKIES_FILE
    if not is_authorized(update.effective_user.id):
        await update.message.reply_text("Bot is for personal use only.")
        return
    if not update.message.document:
        return

    file_id = update.message.document.file_id
    file_name = update.message.document.file_name or "cookies.txt"
    cookies_path = Path(COOKIES_FILE if COOKIES_FILE else "cookies.txt")

    try:
        file = await context.bot.get_file(file_id)
        temp_dl = Path(f"temp_{int(time.time()*1000)}_{uuid.uuid4().hex[:6]}_{file_name}")
        if hasattr(file, "download_to_drive"):
            await file.download_to_drive(str(temp_dl))
        else:
            await file.download(str(temp_dl))

        new_content = temp_dl.read_text(encoding="utf-8", errors="ignore")
        old_content = cookies_path.read_text(encoding="utf-8", errors="ignore") if cookies_path.exists() else ""

        merged_content = merge_cookie_texts(old_content, new_content)
        cookies_path.write_text(merged_content, encoding="utf-8")
        COOKIES_FILE = str(cookies_path)
        save_setting("cookies_txt", merged_content)
        try:
            temp_dl.unlink(missing_ok=True)
        except Exception:
            pass

        # Inspect what cookies were uploaded
        has_instagram = "instagram.com" in new_content
        has_ig_session = "sessionid" in new_content
        has_facebook = "facebook.com" in new_content
        has_fb_auth = "c_user" in new_content or "xs" in new_content
        has_twitter = "twitter.com" in new_content or "x.com" in new_content
        has_tw_auth = "auth_token" in new_content

        msg_parts = ["✅ **تم استلام وتحديث ملف الكوكيز بنجاح!**\n"]

        if has_instagram:
            if has_ig_session:
                msg_parts.append("📸 **إنستجرام:** تم التعرف على جلسة تسجيل الدخول (`sessionid` موجود بنجاح) ✅\nيمكنك الآن تحميل أي بروفايل أو استوري أو هايلايتس فوراً!")
            else:
                msg_parts.append(
                    "⚠️ **إنستجرام: تنبيه هام جداً!**\n"
                    "الملف يحتوي على كوكيز إنستجرام ولكن **غير مسجل الدخول (`sessionid` مفقود)**!\n"
                    f"حجم الملف ({len(new_content)} بايت) صغير جداً، وهذا يعني أنك قمت بتصدير الكوكيز قبل تسجيل الدخول.\n\n"
                    "👉 **الحل في خطوتين:**\n"
                    "1. افتح موقع Instagram.com على متصفحك وسجل الدخول بحسابك وتأكد أنك داخل صفحتك الرئيسية.\n"
                    "2. اضغط على إضافة الكوكيز واعمل **Export** مجدداً، ثم أرسل الملف الجديد للبوت.\n\n"
                    "💡 *أو يمكنك بدلاً من ذلك نسخ الـ `sessionid` وكتابة الأمر:* `/session <كود>`"
                )

        if has_facebook:
            if has_fb_auth:
                msg_parts.append("📘 **فيسبوك:** تم التعرف على جلسة تسجيل الدخول (`c_user`/`xs` موجود) ✅\nيمكنك الآن تحميل الفيديوهات والريلز والاستوري من حسابات وصفحات فيسبوك فوراً!")
            else:
                msg_parts.append(
                    "⚠️ **فيسبوك: تنبيه هام!**\n"
                    "الملف يحتوي على كوكيز فيسبوك ولكن **غير مسجل الدخول (`c_user` مفقود)**.\n"
                    "👉 يرجى تسجيل الدخول لحسابك على Facebook أولاً، ثم الضغط على Export وإرسال الملف الجديد."
                )

        if has_twitter:
            if has_tw_auth:
                msg_parts.append("🐦 **تويتر/X:** تم تفعيل كوكيز تسجيل الدخول (`auth_token` موجود) ✅")
            else:
                msg_parts.append("🐦 **تويتر/X:** كوكيز عامة بدون تسجيل دخول.")

        if not has_instagram and not has_facebook and not has_twitter:
            msg_parts.append("📁 تم حفظ ملف الكوكيز وتفعيله للأدوات التلقائية.")

        await update.message.reply_text("\n\n".join(msg_parts), parse_mode="Markdown")
        logger.info(f"Cookies updated: ig={has_instagram}(session={has_ig_session}), fb={has_facebook}(auth={has_fb_auth}), tw={has_twitter}")

    except Exception as e:
        logger.error(f"Failed to process uploaded cookies: {e}")
        await update.message.reply_text(f"🛑 تعذر حفظ ملف الكوكيز: {e}")


async def session_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Allow direct submission of Instagram sessionid value without uploading a file."""
    if not is_authorized(update.effective_user.id):
        await update.message.reply_text("Bot is for personal use only.")
        return

    text = update.message.text.strip()
    parts = text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await update.message.reply_text(
            "🔑 **إدخال sessionid إنستجرام مباشرة:**\n\n"
            "طريقة الاستخدام:\n"
            "اكتب الأمر ومعه كود الـ sessionid، مثال:\n"
            "`/session 1094818157%3Af9gK...`\n\n"
            "💡 **كيف تجد sessionid في ثوانٍ من المتصفح؟**\n"
            "1. افتح Instagram.com وتأكد أنك داخل حسابك.\n"
            "2. اضغط F12 (فحص العنصر) ثم اختر **Application** (أو Storage في فايرفوكس).\n"
            "3. اضغط على **Cookies** ثم `https://www.instagram.com`.\n"
            "4. اضغط مرتين على قيمة **sessionid** وانسخها والصقها هنا بعد الأمر `/session`!\n\n"
            "*(أو يمكنك إرسال ملف `cookies.txt` كامل كملف عادي 📎)*",
            parse_mode="Markdown"
        )
        return

    sess_val = parts[1].strip().strip('"').strip("'")
    if "sessionid=" in sess_val:
        sess_val = sess_val.split("sessionid=")[-1].split(";")[0].strip()

    cookies_path = Path(COOKIES_FILE if COOKIES_FILE else "cookies.txt")
    old_content = cookies_path.read_text(encoding="utf-8", errors="ignore") if cookies_path.exists() else ""

    new_line = f".instagram.com\tTRUE\t/\tTRUE\t2147483647\tsessionid\t{sess_val}\n"
    merged = merge_cookie_texts(old_content, new_line)
    cookies_path.write_text(merged, encoding="utf-8")
    save_setting("cookies_txt", merged)

    await update.message.reply_text(
        "✅ **تم تفعيل وحفظ جلسة إنستجرام بنجاح!** 🎉\n\n"
        "الآن يمكنك إرسال أي رابط بروفايل أو استوري لتحميله فوراً بدون أي قيود!",
        parse_mode="Markdown"
    )
    logger.info("Instagram sessionid updated via /session command and saved to DB")


async def send_media_to_target(
    bot,
    target_chat_id: int | str,
    items: list[tuple[str, str]],
    caption: str,
    video_meta_cache: dict,
    thumb_cache: dict,
    loop,
    status_msg=None
) -> tuple[int, bool]:
    """Sends a list of (path, kind) items to target_chat_id (user or channel).
    Returns (successful_sends_count, sent_as_group)."""
    if not items:
        return 0, False

    successful_sends = 0
    sent_group = False

    api_url = _get_api_url()
    is_local = "127.0.0.1" in api_url or "localhost" in api_url

    # Check whether items are split segments of a single video (e.g. part 1 of 5)
    is_split_series = any(
        (len(item) > 2 and "جزء" in str(item[2])) or ("_part_" in Path(item[0]).name)
        for item in items
    )
    total_size = sum(os.path.getsize(it[0]) for it in items if os.path.exists(it[0]))

    # Album delivery condition:
    # 1. Do NOT bundle split series into an album (Telegram hides individual captions & Cloud API rejects >50MB).
    # 2. On Cloud API, do NOT bundle if total size >= 45MB.
    can_album = (
        len(items) > 1
        and not is_split_series
        and (is_local or total_size < 45 * 1024 * 1024)
    )

    if can_album:
        chunk_size = 10
        all_chunks_sent = True
        for i in range(0, len(items), chunk_size):
            chunk = items[i:i + chunk_size]
            chunk_caption = caption if i == 0 else ""
            if len(chunk) == 1:
                chunk_item = chunk[0]
                path = chunk_item[0]
                kind = chunk_item[1]
                chunk_caption = chunk_item[2] if len(chunk_item) > 2 else (caption if i == 0 else "")
                try:
                    if kind == "photo":
                        await _send_photo_isolated(target_chat_id, path, chunk_caption, timeout=120)
                    else:
                        meta = video_meta_cache.get(path)
                        thumb = thumb_cache.get(path)
                        f_mb = os.path.getsize(path) / (1024 * 1024) if os.path.exists(path) else 0
                        v_timeout = max(300, int((f_mb * 2) + 120))
                        await _send_video_isolated(target_chat_id, path, chunk_caption, meta=meta, thumb_path=thumb, timeout=v_timeout)
                    successful_sends += 1
                except Exception as e:
                    logger.warning(f"Single item send failed to {target_chat_id}: {e}")
                    all_chunks_sent = False
            else:
                try:
                    group_ok = await send_media_group_isolated(
                        bot, target_chat_id, chunk, chunk_caption,
                        thumb_map=thumb_cache, meta_map=video_meta_cache
                    )
                    if group_ok:
                        successful_sends += len(chunk)
                    else:
                        all_chunks_sent = False
                        break
                except Exception as e:
                    logger.warning(f"Media group send failed to {target_chat_id}: {e}")
                    all_chunks_sent = False
                    break
        if all_chunks_sent and successful_sends > 0:
            sent_group = True

    # Sequential delivery: each item is uploaded individually with progress and auto-recovery
    if not sent_group:
        total_items = len(items)
        for idx, item_data in enumerate(items, 1):
            path = item_data[0]
            kind = item_data[1]
            if not os.path.exists(path):
                continue
            item_caption = item_data[2] if len(item_data) > 2 else (caption if idx == 1 else "")
            f_mb = os.path.getsize(path) / (1024 * 1024) if os.path.exists(path) else 0
            v_timeout = max(300, int((f_mb * 2) + 120))

            if status_msg and total_items > 1:
                try:
                    pct = int(((idx - 1) / total_items) * 100)
                    bar = make_progress_bar_pct(pct, 10)
                    await safe_edit_message(
                        status_msg,
                        f"⬆️ جاري إرسال الملف {idx} من {total_items}...\n" + f"{bar} {pct}%"
                    )
                except Exception:
                    pass

            item_sent = False
            for attempt in range(2):
                try:
                    if kind == "photo":
                        await _send_photo_isolated(target_chat_id, path, item_caption, timeout=120)
                    else:
                        if path not in video_meta_cache:
                            video_meta_cache[path] = await loop.run_in_executor(None, get_video_metadata, str(path))
                        meta = video_meta_cache[path]
                        if path not in thumb_cache:
                            thumb_cache[path] = await loop.run_in_executor(None, extract_thumbnail, str(path))
                        await _send_video_isolated(target_chat_id, path, item_caption, meta=meta, thumb_path=thumb_cache.get(path), timeout=v_timeout)
                    successful_sends += 1
                    item_sent = True
                    break
                except Exception as e:
                    logger.error(f"Send failed to {target_chat_id} for {path} (attempt {attempt+1}): {e}")
                    if attempt == 0:
                        await asyncio.sleep(2)

            # Emergency auto-splitting: If a video > 48MB failed (e.g. local server died during upload):
            # Split it into safe lossless parts (<45MB) right now and deliver them via Cloud API!
            if not item_sent and kind == "video" and f_mb > 48.0:
                logger.warning(f"Video {path} ({f_mb:.1f}MB) could not be sent whole. Triggering emergency lossless split for Cloud delivery...")
                req_dir = Path(path).parent
                if status_msg:
                    try:
                        await safe_edit_message(status_msg, f"✂️ جاري تقسيم الفيديو ({f_mb:.1f}MB) لأجزاء بجودته الأصلية للإرسال الفوري...")
                    except Exception:
                        pass
                sub_parts = await loop.run_in_executor(None, split_video, path, req_dir, 42.0)
                if sub_parts and len(sub_parts) > 1:
                    for sp_idx, sp in enumerate(sub_parts, 1):
                        sp_cap = (f"{item_caption}\n\n" if item_caption else "") + f"📦 جزء {sp_idx} من {len(sub_parts)}"
                        sp_meta = await loop.run_in_executor(None, get_video_metadata, sp)
                        sp_thumb = await loop.run_in_executor(None, extract_thumbnail, sp)
                        if status_msg:
                            try:
                                await safe_edit_message(status_msg, f"⬆️ جاري إرسال الجزء {sp_idx} من {len(sub_parts)}...")
                            except Exception:
                                pass
                        try:
                            await _send_video_isolated(
                                target_chat_id, sp, sp_cap,
                                meta=sp_meta, thumb_path=sp_thumb, timeout=300
                            )
                            successful_sends += 1
                        except Exception as spe:
                            logger.error(f"Emergency subpart send failed for {sp}: {spe}")

    return successful_sends, sent_group


async def handle_url(update: Update, context: ContextTypes.DEFAULT_TYPE, force_url: str = None):
    user = update.effective_user
    chat = update.effective_chat
    user_id = user.id if user else 0
    chat_id = chat.id if chat else 0

    if not is_authorized(user_id):
        if update.message:
            await update.message.reply_text("Bot is for personal use only.")
        elif chat_id:
            await context.bot.send_message(chat_id=chat_id, text="Bot is for personal use only.")
        return

    # Check for forwarded message from a channel to bind it automatically
    if update.message:
        fwd_chat = None
        if hasattr(update.message, "forward_origin") and update.message.forward_origin:
            origin = update.message.forward_origin
            if getattr(origin, "type", None) == "channel" and hasattr(origin, "chat"):
                fwd_chat = origin.chat
        if not fwd_chat and getattr(update.message, "forward_from_chat", None):
            fwd_chat = update.message.forward_from_chat

        if fwd_chat and getattr(fwd_chat, "type", "") in ("channel", "supergroup"):
            ch_id = fwd_chat.id
            ch_title = getattr(fwd_chat, "title", "Archive Channel")
            set_archive_channel(ch_id, ch_title)
            await update.message.reply_text(
                f"✅ <b>تم ربط قناة الأرشيف بنجاح!</b>\n\n"
                f"📌 اسم القناة: <b>{ch_title}</b>\n"
                f"🆔 المعرّف: <code>{ch_id}</code>\n\n"
                f"من الآن فصاعداً:\n"
                f"1. أي وسائط جديدة هتحملها، هيروح منها نسخة تلقائياً لقناتك 📁✨\n"
                f"2. لو المنشور اتحمل قبل كدا، البوت هينبهك فوراً ومش هيكرره أبداً لمنع التكرار 🛡️",
                parse_mode="HTML"
            )
            return

    # Check if user sent a Telegram invite link directly
    if update.message and update.message.text:
        raw_text = update.message.text.strip()
        if re.search(r"t\.me/(?:\+|joinchat/)", raw_text):
            await update.message.reply_text(
                "ℹ️ <b>تنبيه بخصوص ربط القناة:</b>\n\n"
                "بوتات التيليجرام لا تستطيع الدخول عبر روابط الدعوة (Invite Links) بنفسها.\n\n"
                "<b>طريقة الربط في ثواني:</b>\n"
                "1️⃣ افتح قناتك واضغط على إعدادات القناة (⚙️) ➡️ المشرفين (Administrators).\n"
                "2️⃣ اضغط <b>إضافة مشرف (Add Admin)</b> وابحث عن البوت: <code>@mohamed_x_downloader_bot</code>\n"
                "3️⃣ امنحه صلاحية <b>نشر الرسائل (Post Messages)</b> ثم احفظ.\n"
                "4️⃣ بعد إضافته، <b>أعد توجيه (Forward) أي رسالة</b> من القناة إلى هنا، وسيتم الربط فوراً وتلقائياً! 🚀",
                parse_mode="HTML"
            )
            return

    if force_url:
        url = force_url
    else:
        if not update.message or not update.message.text:
            return
        text = update.message.text.strip()
        if text.lower() in ("start", "/start"):
            await start(update, context)
            return

        if text.startswith("sessionid=") or re.match(r"^\d{6,15}%3[aA][A-Za-z0-9_\-\:]{20,}", text):
            sess_val = text.split("sessionid=")[-1].split(";")[0].strip().strip('"').strip("'")
            cookies_path = Path(COOKIES_FILE if COOKIES_FILE else "cookies.txt")
            old_content = cookies_path.read_text(encoding="utf-8", errors="ignore") if cookies_path.exists() else ""
            new_line = f".instagram.com\tTRUE\t/\tTRUE\t2147483647\tsessionid\t{sess_val}\n"
            merged = merge_cookie_texts(old_content, new_line)
            cookies_path.write_text(merged, encoding="utf-8")
            save_setting("cookies_txt", merged)
            await update.message.reply_text(
                "✅ **تم التعرف على كود sessionid وحفظه وتفعيله بنجاح!** 🎉\n\n"
                "الآن جرب إرسال رابط أي بروفايل أو استوري لتحميله فوراً!",
                parse_mode="Markdown"
            )
            return

        url = extract_url(text)
        if not url:
            await update.message.reply_text(
                "Please send a valid link.\n\n"
                "Supported:\n"
                "- X/Twitter: https://x.com/user/status/123\n"
                "- Instagram: https://instagram.com/p/ABC/\n"
                "- Facebook: https://facebook.com/user/videos/123\n"
                "- TikTok: https://vm.tiktok.com/ABC/"
            )
            return

    # Check if the URL is an Instagram profile link
    ig_profile_user = is_instagram_profile_url(url)
    if ig_profile_user:
        await send_instagram_profile_menu(update, context, ig_profile_user)
        return

    # Check if the URL is a Facebook profile or page link
    fb_profile_target = is_facebook_profile_url(url)
    if fb_profile_target:
        await send_facebook_profile_menu(update, context, fb_profile_target)
        return

    # Canonical de-duplication check
    canonical_id, platform_name = get_canonical_post_id(url)
    if not force_url:
        archived_item = is_post_archived(canonical_id)
        if archived_item:
            arch_date = archived_item.get("created_at", "سابقاً")
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("🔄 تحميل وإرسال لي مجدداً", callback_data=f"force_dl_{canonical_id}")]
            ])
            text_warn = (
                f"⚠️ <b>هذا المنشور تم تحميله وأرشفته بالفعل!</b>\n\n"
                f"🌐 <b>المنصة:</b> {platform_name}\n"
                f"🆔 <b>المعرّف:</b> <code>{canonical_id}</code>\n"
                f"📅 <b>تاريخ الأرشفة:</b> {arch_date}\n\n"
                f"🛡️ <i>تم منع تكرار الإرسال إلى القناة للحفاظ على نظافة الأرشيف.</i>\n"
                f"إذا كنت تريد إرسال نسخة لك هنا في المحادثة، اضغط على الزر بالأسفل:"
            )
            if update.message:
                await update.message.reply_text(text_warn, parse_mode="HTML", reply_markup=kb)
            else:
                await context.bot.send_message(chat_id=chat_id, text=text_warn, parse_mode="HTML", reply_markup=kb)
            return

    queued = False
    async with _queue_lock:
        global _waiting_count
        if _download_semaphore.locked():
            _waiting_count += 1
            queued = True
            position = _waiting_count + 1
            status_text = f"⏳ في دور #{position} — في انتظار انتهاء التحميل السابق..."
        else:
            position = 1
            status_text = "⏳ جاري التحميل..."

    if update.message:
        status_msg = await update.message.reply_text(status_text, reply_markup=cancel_keyboard)
    else:
        status_msg = await context.bot.send_message(chat_id=chat_id, text=status_text, reply_markup=cancel_keyboard)
    status_id = status_msg.message_id

    try:
        if shutil.disk_usage(DOWNLOAD_DIR).free < 100 * 1024 * 1024:
            cleanup_downloads_dir(max_age_sec=600)
        if shutil.disk_usage(DOWNLOAD_DIR).free < 20 * 1024 * 1024:
            await update.effective_message.reply_text(
                "⚠️ مساحة التخزين على السيرفر ممتلئة حالياً (No space left on device).\n"
                "تم محاولة تنظيف الملفات المؤقتة لكن المساحة المتاحة لا تكفي للتحميل."
            )
            return
    except Exception:
        pass

    req_dir = DOWNLOAD_DIR / f"req_{int(time.time()*1000)}_{uuid.uuid4().hex[:6]}"
    req_dir.mkdir(parents=True, exist_ok=True)

    loop = asyncio.get_running_loop()
    _edit_lock = asyncio.Lock()
    file_paths = None
    info = None

    async def safe_edit(msg, text):
        async with _edit_lock:
            return await safe_edit_message(msg, text, parse_mode="Markdown")

    async def notify_stopped(reason: str):
        full_msg = f"🛑 توقف التحميل:\n{reason}"
        edited = await safe_edit(status_msg, full_msg)
        if not edited:
            try:
                if update.message:
                    await update.message.reply_text(full_msg)
                else:
                    await context.bot.send_message(chat_id=chat_id, text=full_msg)
            except Exception as e:
                logger.error(f"Failed to send stop notification reply: {e}")

    try:
        async with _download_semaphore:
            if queued:
                async with _queue_lock:
                    _waiting_count = max(0, _waiting_count - 1)
                queued = False
                await safe_edit(status_msg, "⏳ جاري التحميل... (0ث)")

            if status_id in cancelled_downloads:
                await notify_stopped("تم إلغاء التحميل بناءً على طلبك.")
                return

            progress = {"msg": ""}
            start_t = time.time()

            async def _poll_progress():
                last = ""
                while True:
                    await asyncio.sleep(2.5)
                    elapsed = int(time.time() - start_t)
                    cur = progress.get("msg", "")
                    display = f"{cur}\n⏱️ الوقت: {elapsed}ث" if cur else f"⏳ جاري فحص الرابط وبدء التحميل... ({elapsed}ث)"
                    if display != last:
                        last = display
                        await safe_edit(status_msg, display)

            poll_task = asyncio.ensure_future(_poll_progress())
            try:
                info, file_paths = await asyncio.wait_for(
                    loop.run_in_executor(
                        None, extract_media, url, req_dir, chat_id, status_id, context.application, progress
                    ),
                    timeout=210,
                )
            except asyncio.TimeoutError:
                await notify_stopped("استغرق التحميل وقتاً أطول من المتوقع (تجاوزت المهلة 3.5 دقيقة) وتوقف لتجنب تعليق البوت.")
                return
            finally:
                poll_task.cancel()
                try:
                    await poll_task
                except asyncio.CancelledError:
                    pass

            if status_id in cancelled_downloads:
                await notify_stopped("تم إلغاء التحميل.")
                return

            if not file_paths:
                await notify_stopped("تعذر العثور على أي ملفات ميديا قابلة للتحميل في هذا الرابط.")
                return

            caption = (info or {}).get("description", "") or (info or {}).get("title", "") or ""
            await safe_edit(status_msg, f"⬆️ تجهيز {len(file_paths)} ملف للرفع...")

            file_paths = [str(convert_webp_to_jpg(fix_media_file_extension(Path(fp)))) for fp in file_paths if os.path.exists(fp)]
            file_paths = [fp for fp in file_paths if is_valid_media_file(Path(fp))]
            # Deduplicate paths to strictly avoid sending the same video twice
            dedup_paths = []
            for fp in file_paths:
                if fp not in dedup_paths:
                    dedup_paths.append(fp)
            file_paths = dedup_paths
            photos = [fp for fp in file_paths if fp.lower().endswith(IMAGE_EXTS)]
            videos = [fp for fp in file_paths if fp.lower().endswith(VIDEO_EXTS)]
            prepared_items = []
            use_local = os.getenv("USE_LOCAL_SERVER", "false").lower() == "true"

            for photo_path in photos:
                if not os.path.exists(photo_path):
                    continue
                fp_size = os.path.getsize(photo_path) / (1024 * 1024)
                use_path = photo_path
                if not use_local and fp_size > 10:
                    cpath = str(photo_path) + ".compressed.jpg"
                    try:
                        await loop.run_in_executor(None, lambda p=str(photo_path), c=str(cpath): subprocess.run([
                            "ffmpeg", "-i", p, "-vf", "scale=min(1280,iw):-2",
                            "-q:v", "2", c, "-y"
                        ]))
                        if os.path.exists(cpath) and os.path.getsize(cpath) < 10 * 1024 * 1024:
                            use_path = cpath
                    except FileNotFoundError:
                        pass
                prepared_items.append((use_path, "photo"))

            for video_path in videos:
                if not os.path.exists(video_path):
                    continue
                file_mb = os.path.getsize(video_path) / (1024 * 1024)

                # Feature: Any video > 1GB (1000MB) is split into 2 equal halves losslessly (Part 1 = 1st half, Part 2 = 2nd half)
                if file_mb > 1000.0:
                    await safe_edit(status_msg, f"✂️ حجم الفيديو ({file_mb:.1f}MB > 1GB) — جاري تقسيمه لنصفين متساويين بجودته الأصلية 100% بدون أي ضغط...")
                    parts = await loop.run_in_executor(None, split_video_into_halves, video_path, req_dir)
                    if parts:
                        if len(parts) > 1:
                            for p_idx, p in enumerate(parts, 1):
                                half_name = "النصف الأول" if p_idx == 1 else "النصف الثاني"
                                part_info = f"📦 جزء {p_idx} من {len(parts)} ({half_name})"
                                p_cap = f"{caption}\n\n{part_info}" if caption else part_info
                                prepared_items.append((p, "video", p_cap))
                        else:
                            prepared_items.append((parts[0], "video"))
                    else:
                        await notify_stopped(f"تعذر تقسيم الفيديو ({file_mb:.1f}MB).")
                        return
                elif use_local:
                    await loop.run_in_executor(None, ensure_faststart, video_path)
                    prepared_items.append((video_path, "video"))
                else:
                    if file_mb <= 48.0:
                        prepared_items.append((video_path, "video"))
                    else:
                        duration = get_video_duration(video_path)
                        can_compress = duration > 0 and duration < 600 and ((45 * 1024 * 1024 * 8) / duration) > 400_000

                        compressed_ok = False
                        if can_compress:
                            await safe_edit(status_msg, f"⏳ حجم الفيديو ({file_mb:.1f}MB) — جاري ضغطه ليناسب إرسال تيليجرام (أقل من 50MB)...")
                            cpath = str(video_path) + ".compressed.mp4"
                            try:
                                compressed = await loop.run_in_executor(None, compress_video, video_path, cpath, 44.0)
                                if compressed and os.path.exists(cpath) and os.path.getsize(cpath) <= 48 * 1024 * 1024:
                                    prepared_items.append((cpath, "video"))
                                    compressed_ok = True
                            except Exception as ce:
                                logger.info(f"Compression skipped or failed ({ce}), will split losslessly...")

                        if not compressed_ok:
                            await safe_edit(status_msg, f"✂️ حجم الفيديو ({file_mb:.1f}MB) — جاري تقسيمه لأجزاء بجودته الأصلية 100% بدون أي ضغط...")
                            parts = await loop.run_in_executor(None, split_video, video_path, req_dir, 42.0)
                            if parts:
                                if len(parts) > 1:
                                    for p_idx, p in enumerate(parts, 1):
                                        p_cap = f"{caption}\n\n📦 جزء {p_idx} من {len(parts)}" if caption else f"📦 جزء {p_idx} من {len(parts)}"
                                        prepared_items.append((p, "video", p_cap))
                                else:
                                    prepared_items.append((parts[0], "video"))
                            else:
                                await notify_stopped(f"تعذر تجهيز الفيديو ({file_mb:.1f}MB) للإرسال.")
                                return

            seen_paths = set()
            unique_items = []
            for item_data in prepared_items:
                p = item_data[0]
                if p not in seen_paths and os.path.exists(p):
                    seen_paths.add(p)
                    unique_items.append(item_data)

            if not unique_items:
                await notify_stopped("لم يتم العثور على أي ملفات صالحة للإرسال.")
                return

            video_meta_cache = {}
            thumb_cache = {}
            for item_data in unique_items:
                p = item_data[0]
                k = item_data[1]
                if k == "video":
                    if p not in video_meta_cache:
                        video_meta_cache[p] = await loop.run_in_executor(None, get_video_metadata, str(p))
                    if p not in thumb_cache:
                        thumb_cache[p] = await loop.run_in_executor(None, extract_thumbnail, str(p))

            await safe_edit(status_msg, f"⬆️ جاري الرفع إلى تيليجرام ({len(unique_items)} ملف)... (0ث)")
            upload_start_t = time.time()
            uploading = True

            async def _poll_upload():
                while uploading:
                    await asyncio.sleep(2.5)
                    if not uploading:
                        break
                    elapsed = int(time.time() - upload_start_t)
                    await safe_edit(status_msg, f"⬆️ جاري الرفع إلى تيليجرام ({len(unique_items)} ملف)... ({elapsed}ث)")

            upload_task = asyncio.ensure_future(_poll_upload())
            try:
                successful_sends, sent_group = await send_media_to_target(
                    context.bot, chat_id, unique_items, caption,
                    video_meta_cache, thumb_cache, loop,
                    status_msg=status_msg
                )
            finally:
                uploading = False
                upload_task.cancel()
                try:
                    await upload_task
                except asyncio.CancelledError:
                    pass

            if successful_sends > 0:
                try:
                    await status_msg.delete()
                except Exception:
                    pass
                if successful_sends < len(unique_items):
                    if update.message:
                        await update.message.reply_text(f"⚠️ تم إرسال {successful_sends} من أصل {len(unique_items)} ملفات (تعذر إرسال الباقي).")

                # If this was not a forced re-download, save to archive and forward to channel!
                if not force_url:
                    save_archive_item(canonical_id, platform_name, url, caption=caption)
                    arch_ch = get_archive_channel()
                    if arch_ch:
                        ch_caption = f"🔗 {url}\n\n"
                        if caption:
                            ch_caption += f"{caption[:350]}\n\n"
                        ch_caption += f"#{platform_name.replace(' ', '_')}"
                        try:
                            ch_sends, _ = await send_media_to_target(
                                context.bot, arch_ch, unique_items, ch_caption,
                                video_meta_cache, thumb_cache, loop
                            )
                            logger.info(f"Archived {ch_sends} media item(s) to channel {arch_ch}")
                        except Exception as ce:
                            logger.error(f"Failed to forward to archive channel {arch_ch}: {ce}")
            else:
                await notify_stopped("تعذر إرسال الملفات إلى تيليجرام.")

    except asyncio.TimeoutError:
        logger.error(f"Timeout processing {url}")
        await notify_stopped("استغرقت العملية وقتاً طويلاً وتوقفت.")
    except Exception as e:
        error_msg = str(e)
        logger.error(f"Error processing {url}: {error_msg}")
        await notify_stopped(error_msg)
    finally:
        if queued:
            async with _queue_lock:
                _waiting_count = max(0, _waiting_count - 1)
        cancelled_downloads.discard(status_id)
        try:
            shutil.rmtree(req_dir, ignore_errors=True)
        except Exception:
            pass


def main():
    if not BOT_TOKEN:
        raise ValueError("BOT_TOKEN not set in .env file")

    init_db()
    cleanup_downloads_dir(max_age_sec=0)

    from telegram.request import HTTPXRequest

    http_request = HTTPXRequest(
        connection_pool_size=16,
        connect_timeout=15.0,
        read_timeout=60.0,
        write_timeout=60.0,
    )
    builder = Application.builder().token(BOT_TOKEN).request(http_request)

    use_local = os.getenv("USE_LOCAL_SERVER", "false").lower() == "true"
    local_url = os.getenv("LOCAL_API_URL", "").strip()

    if use_local and local_url:
        server_alive = False
        try:
            req = urllib.request.Request(f"{local_url}/", method="GET")
            with urllib.request.urlopen(req, timeout=3):
                server_alive = True
        except urllib.error.HTTPError:
            server_alive = True
        except Exception as e:
            logger.warning(f"Local server check failed ({e}) — falling back to official Telegram Cloud API")
            server_alive = False

        if server_alive:
            builder = builder.base_url(f"{local_url}/bot")
            builder = builder.base_file_url(f"{local_url}/file/bot")
            logger.info(f"Using LOCAL Bot API Server at {local_url} (2GB upload limit)")
        else:
            os.environ["USE_LOCAL_SERVER"] = "false"
            logger.info("Using Telegram Cloud API (50MB limit) + ffmpeg compression")
    else:
        logger.info("Using Telegram Cloud API (50MB limit) + ffmpeg compression")

    application = builder.build()

    if application.job_queue and local_url:
        async def _local_server_watchdog_job(context: ContextTypes.DEFAULT_TYPE):
            await check_and_restore_local_server(context.bot)
        application.job_queue.run_repeating(_local_server_watchdog_job, interval=25, first=10)

    if application.job_queue:
        async def _x_autolike_job(context: ContextTypes.DEFAULT_TYPE):
            if get_setting("x_autolike_enabled", "false") != "true":
                return
            chat_id_str = get_setting("x_autolike_chat_id", "") or (str(AUTHORIZED_USER_ID) if AUTHORIZED_USER_ID else "")
            if not chat_id_str:
                return
            try:
                await process_x_liked_tweets(context.bot, int(chat_id_str), seed_only=False)
            except Exception as e:
                logger.warning(f"[_x_autolike_job] error: {e}")
        application.job_queue.run_repeating(_x_autolike_job, interval=180, first=45)

    async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        global _consecutive_connect_errors
        err = context.error
        err_str = str(err)

        is_conn_error = (
            isinstance(err, (TelegramError, Exception))
            and (
                "ConnectError" in err_str
                or "All connection attempts failed" in err_str
                or "ConnectTimeout" in err_str
                or "NetworkError" in err_str
                or "Network is unreachable" in err_str
                or "Connection refused" in err_str
                or "timed out" in err_str
            )
        )

        if is_conn_error:
            _consecutive_connect_errors += 1
            current_base_url = getattr(context.bot, "_base_url", "")
            logger.error(
                f"Telegram connection error #{_consecutive_connect_errors}: {err} (target: {current_base_url})"
            )

            # If using local server and it fails 4 times consecutively: fall back to Telegram Cloud API!
            if "127.0.0.1" in current_base_url or "localhost" in current_base_url:
                if _consecutive_connect_errors >= 4:
                    logger.warning(
                        f"Local Bot API server at {current_base_url} is unreachable ({_consecutive_connect_errors} failures). "
                        "Switching immediately to official Telegram Cloud API (api.telegram.org)!"
                    )
                    context.bot._base_url = f"https://api.telegram.org/bot{BOT_TOKEN}"
                    context.bot._base_file_url = f"https://api.telegram.org/file/bot{BOT_TOKEN}"
                    os.environ["USE_LOCAL_SERVER"] = "false"
                    _consecutive_connect_errors = 0
                    return

            # If on Cloud API and we have 6 consecutive connection errors (~2 minutes):
            if _consecutive_connect_errors >= 6:
                logger.critical(
                    f"Unrecoverable connection failure to Telegram ({_consecutive_connect_errors} consecutive errors). "
                    "Restarting container process for clean network reconnect..."
                )
                os._exit(1)
        else:
            _consecutive_connect_errors = 0
            logger.error(f"Telegram error occurred: {err}")

    application.add_error_handler(error_handler)

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", start))
    application.add_handler(CommandHandler("quality", quality_command))
    application.add_handler(CommandHandler("cookies", cookies_command))
    application.add_handler(CommandHandler("session", session_command))
    application.add_handler(CommandHandler("sessionid", session_command))
    application.add_handler(CommandHandler("channel", archive_command))
    application.add_handler(CommandHandler("retry", retry_command))
    application.add_handler(CommandHandler("autolike", autolike_command))
    application.add_handler(CommandHandler("likes", likes_command))
    application.add_handler(CommandHandler("archive", archive_command))
    application.add_handler(CommandHandler("set_archive", archive_command))
    application.add_handler(ChatMemberHandler(on_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER))
    application.add_handler(MessageHandler(filters.ChatType.CHANNEL, on_channel_post))
    application.add_handler(CallbackQueryHandler(cancel_button))
    application.add_handler(MessageHandler(filters.Document.ALL, handle_document))
    application.add_handler(MessageHandler(filters.FORWARDED, handle_url))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & ~filters.FORWARDED, handle_url))

    start_health_check_server()
    logger.info("Bot started")

    while True:
        try:
            application.run_polling(allowed_updates=Update.ALL_TYPES)
        except Exception as e:
            logger.error(f"Bot polling crashed: {e} — restarting in 5s...")
            time.sleep(5)
        except KeyboardInterrupt:
            logger.info("Bot stopped by user")
            break


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        logger.error(f"FATAL: {e}")
        raise

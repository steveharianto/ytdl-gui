import ctypes
import io
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import tkinter as tk
import tkinter.font as tkfont
from tkinter import messagebox, ttk

import yt_dlp

try:
    from PIL import Image, ImageDraw, ImageFont, ImageTk
    from PIL import JpegImagePlugin, PngImagePlugin, WebPImagePlugin  # noqa: F401
    HAS_PIL = True
except ImportError:
    HAS_PIL = False

# ---------------------------------------------------------------------------
# Paths & Constants
# ---------------------------------------------------------------------------

if getattr(sys, "frozen", False):
    APP_DIR = os.path.dirname(sys.executable)
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))

VIDEOS_DIR = os.path.join(APP_DIR, "videos")
AUDIO_DIR = os.path.join(APP_DIR, "audio")
MAX_WORKERS = 3
MB = 1024 * 1024

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
YOUTUBE_HOST_RE = re.compile(r"(^|\.)(youtube\.com|youtu\.be|music\.youtube\.com)$", re.IGNORECASE)
URL_RE = re.compile(r"^https?://\S+$", re.IGNORECASE)
STAGING_PREFIX_RE = re.compile(r"^ytdl_(\d+)_")
DUP_CHANNEL_RE = re.compile(r"^(.+?)\s*-\s*\1\s*-\s*", re.IGNORECASE)

# Windows 11-inspired clean light palette
BG_WINDOW = "#F3F4F6"
BG_CARD = "#FFFFFF"
BG_INPUT = "#FFFFFF"
BG_TRACK = "#E5E7EB"
BG_BTN = "#F3F4F6"
BG_BTN_HOVER = "#E5E7EB"
BORDER = "#E5E7EB"
BORDER_FOCUS = "#2563EB"
ACCENT = "#2563EB"
ACCENT_HOVER = "#1D4ED8"
ACCENT_ACTIVE = "#1E40AF"
GREEN = "#16A34A"
RED = "#DC2626"
RED_BG = "#FEE2E2"
AMBER = "#D97706"
TEXT_PRIMARY = "#111827"
TEXT_SECONDARY = "#6B7280"
TEXT_MUTED = "#9CA3AF"
TEXT_WHITE = "#FFFFFF"

ACTIVE_STATUSES = {"queued", "fetching", "downloading", "merging", "converting", "embedding"}
FINISHED_STATUSES = {"done", "failed", "cancelled"}


def output_dir_for_mode(mode: str) -> str:
    return AUDIO_DIR if mode == "audio" else VIDEOS_DIR


# ---------------------------------------------------------------------------
# Errors & Helpers
# ---------------------------------------------------------------------------

class UserCancelledError(Exception):
    """Custom exception so yt-dlp's _match_entry does not swallow cancellation."""


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text or "").strip()


def format_mb(num_bytes: float | int | None) -> str:
    if num_bytes is None or num_bytes < 0:
        return "0.0 MB"
    return f"{num_bytes / MB:.1f} MB"


def format_speed_mb(bytes_per_sec: float | int | None) -> str:
    if not bytes_per_sec or bytes_per_sec <= 0:
        return "-- MB/s"
    return f"{bytes_per_sec / MB:.2f} MB/s"


def format_eta(seconds: float | int | None) -> str:
    if seconds is None or seconds < 0:
        return "--:--"
    total = int(round(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def format_duration(seconds: float | int | None) -> str:
    if seconds is None or seconds <= 0:
        return ""
    total = int(round(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def is_youtube_url(url: str) -> bool:
    try:
        host = urllib.parse.urlparse(url).hostname or ""
        return bool(YOUTUBE_HOST_RE.search(host))
    except Exception:
        return False


def is_valid_url(url: str) -> bool:
    return bool(URL_RE.match(url.strip()))


def extract_youtube_id(url: str) -> str | None:
    try:
        parsed = urllib.parse.urlparse(url.strip())
    except Exception:
        return None
    host = (parsed.hostname or "").lower()
    if not YOUTUBE_HOST_RE.search(host):
        return None

    path = parsed.path or ""
    if host.endswith("youtu.be"):
        vid = path.strip("/").split("/")[0]
        return vid or None

    if path.rstrip("/") == "/watch":
        qs = urllib.parse.parse_qs(parsed.query)
        vals = qs.get("v")
        return vals[0].strip() if vals and vals[0].strip() else None

    for prefix in ("/shorts/", "/live/", "/embed/"):
        if path.startswith(prefix):
            vid = path[len(prefix):].split("/")[0].strip()
            return vid or None

    return None


def is_playlist_only_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url.strip())
    except Exception:
        return False
    host = (parsed.hostname or "").lower()
    if not YOUTUBE_HOST_RE.search(host):
        return False
    if parsed.path.rstrip("/").lower() != "/playlist":
        return False
    qs = urllib.parse.parse_qs(parsed.query)
    return not bool(qs.get("v"))


def canonical_url_key(url: str) -> str:
    cleaned = url.strip()
    yt_id = extract_youtube_id(cleaned)
    if yt_id:
        return f"yt:{yt_id}"
    try:
        parsed = urllib.parse.urlparse(cleaned)
        no_frag = parsed._replace(fragment="")
        return urllib.parse.urlunparse(no_frag).rstrip("/")
    except Exception:
        return cleaned.rstrip("/")


def normalize_youtube_thumb(url: str) -> str:
    if not url:
        return ""
    # Prefer mqdefault (320x180, native 16:9, no black letterbox bars) over hqdefault (4:3)
    if "i.ytimg.com" in url or "img.youtube.com" in url:
        for bad in ("/hqdefault.jpg", "/sddefault.jpg", "/default.jpg"):
            if bad in url:
                return url.replace(bad, "/mqdefault.jpg")
    return url


def pick_best_thumbnail(info_dict: dict) -> str:
    thumbs = info_dict.get("thumbnails") or []
    best_url = ""
    best_score = -1
    for t in thumbs:
        t_url = t.get("url")
        if not t_url or not isinstance(t_url, str):
            continue
        if not t_url.startswith(("http://", "https://")):
            continue
        w = t.get("width") or 0
        h = t.get("height") or 0
        # Prefer crisp small 16:9 thumbnails in the 160-480px width range
        if 160 <= w <= 480:
            score = 1000 - abs(w - 320)
            if h > 0 and abs((w / h) - (16 / 9)) < 0.12:
                score += 200
        elif w > 480:
            score = 500 - min(400, w // 10)
        elif w > 0:
            score = 100 + w
        else:
            score = 50
        if score > best_score:
            best_score = score
            best_url = t_url
    return best_url or info_dict.get("thumbnail") or ""


def format_display_title(channel: str, title: str) -> str:
    channel = (channel or "").strip()
    title = (title or "").strip()
    if channel and title:
        if title.lower().startswith(f"{channel.lower()} - "):
            return title
        return f"{channel} - {title}"
    return title or channel


def dedupe_channel_prefix(filename: str) -> str:
    stem, ext = os.path.splitext(filename)
    deduped = DUP_CHANNEL_RE.sub(r"\1 - ", stem, count=1)
    return deduped + ext


def unique_dest_path(final_dir: str, filename: str) -> str:
    candidate = os.path.join(final_dir, filename)
    if not os.path.exists(candidate):
        return candidate
    stem, ext = os.path.splitext(filename)
    idx = 2
    while True:
        candidate = os.path.join(final_dir, f"{stem} ({idx}){ext}")
        if not os.path.exists(candidate):
            return candidate
        idx += 1


def build_ydl_opts(
    mode: str,
    output_dir: str,
    progress_hook=None,
    postprocessor_hook=None,
    match_filter=None,
) -> dict:
    """Build clean yt-dlp options without leaking video keys into audio mode."""
    opts = {
        "outtmpl": os.path.join(output_dir, "%(channel,uploader&{} - |)s%(title)s.%(ext)s"),
        "noplaylist": True,
        "playlistend": 1,
        "quiet": True,
        "no_warnings": True,
        "windowsfilenames": True,
        "writethumbnail": True,
    }
    if progress_hook is not None:
        opts["progress_hooks"] = [progress_hook]
    if postprocessor_hook is not None:
        opts["postprocessor_hooks"] = [postprocessor_hook]
    if match_filter is not None:
        opts["match_filter"] = match_filter

    if mode == "audio":
        opts["format"] = "bestaudio/best"
        opts["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            },
            {
                "key": "FFmpegThumbnailsConvertor",
                "format": "jpg",
            },
            {
                "key": "EmbedThumbnail",
                "already_have_thumbnail": False,
            },
        ]
    else:
        opts["format"] = (
            "bv*[height<=1080][vcodec^=avc1][ext=mp4]+ba[acodec^=mp4a]"
            "/bv*[height<=1080][ext=mp4]+ba[ext=m4a]"
            "/b[height<=1080][ext=mp4]"
            "/bv*[height<=1080]+ba"
            "/b[height<=1080]"
            "/bv*+ba/b"
        )
        opts["merge_output_format"] = "mp4"
        opts["postprocessors"] = [
            {
                "key": "FFmpegThumbnailsConvertor",
                "format": "jpg",
            },
            {
                "key": "EmbedThumbnail",
                "already_have_thumbnail": False,
            },
        ]

    return opts


# ---------------------------------------------------------------------------
# Icon & Thumbnail Rendering
# ---------------------------------------------------------------------------

def create_app_icon_image(size: int = 64):
    """Render a crisp blue rounded-square download icon using Pillow."""
    if not HAS_PIL:
        return None
    scale = 4
    hi = size * scale
    img = Image.new("RGBA", (hi, hi), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    pad = int(hi * 0.04)
    radius = int(hi * 0.22)
    draw.rounded_rectangle(
        [pad, pad, hi - pad, hi - pad],
        radius=radius,
        fill=(37, 99, 235, 255),
    )

    cx = hi / 2
    stroke = max(4, int(hi * 0.09))
    shaft_top = int(hi * 0.24)
    shaft_bot = int(hi * 0.56)
    draw.rounded_rectangle(
        [cx - stroke / 2, shaft_top, cx + stroke / 2, shaft_bot],
        radius=stroke / 2,
        fill=(255, 255, 255, 255),
    )
    head_w = int(hi * 0.21)
    head_top = int(hi * 0.45)
    head_bot = int(hi * 0.66)
    draw.polygon(
        [(cx - head_w, head_top), (cx + head_w, head_top), (cx, head_bot)],
        fill=(255, 255, 255, 255),
    )

    tray_w = int(hi * 0.28)
    tray_y = int(hi * 0.72)
    tray_h = max(4, int(hi * 0.075))
    draw.rounded_rectangle(
        [cx - tray_w, tray_y, cx + tray_w, tray_y + tray_h],
        radius=tray_h / 2,
        fill=(255, 255, 255, 255),
    )

    return img.resize((size, size), Image.Resampling.LANCZOS)


def _get_badge_font(size: int):
    if not HAS_PIL:
        return None
    for candidate in ("segoeuib.ttf", "segoeui.ttf", "arialbd.ttf", "arial.ttf"):
        try:
            return ImageFont.truetype(candidate, size=size)
        except Exception:
            continue
    return ImageFont.load_default()


def _center_crop_16_9(img):
    target_ratio = 16 / 9
    w, h = img.size
    if w <= 0 or h <= 0:
        return img
    ratio = w / h
    if abs(ratio - target_ratio) < 0.03:
        return img
    if ratio > target_ratio:
        new_w = int(round(h * target_ratio))
        left = (w - new_w) // 2
        return img.crop((left, 0, left + new_w, h))
    new_h = int(round(w / target_ratio))
    top = (h - new_h) // 2
    return img.crop((0, top, w, top + new_h))


def render_thumbnail_image(
    raw_bytes: bytes | None,
    width: int,
    height: int,
    mode: str,
    duration_text: str = "",
):
    """Build a crisp 16:9 thumbnail PIL image with format badge and optional duration pill."""
    if not HAS_PIL:
        return None

    base = None
    if raw_bytes:
        try:
            loaded = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
            loaded = _center_crop_16_9(loaded)
            base = loaded.resize((width, height), Image.Resampling.LANCZOS).convert("RGBA")
        except Exception:
            base = None

    if base is None:
        base = Image.new("RGBA", (width, height), (229, 231, 235, 255))
        draw_ph = ImageDraw.Draw(base)
        cx, cy = width // 2, height // 2
        tri = max(6, int(height * 0.16))
        if mode == "audio":
            r = max(3, int(height * 0.08))
            draw_ph.ellipse([cx - r * 2, cy + r // 2, cx, cy + r * 2], fill=(156, 163, 175, 255))
            draw_ph.rectangle([cx - r // 3, cy - r * 2, cx + r // 5, cy + r], fill=(156, 163, 175, 255))
            draw_ph.polygon(
                [(cx - r // 3, cy - r * 2), (cx + r * 2, cy - r * 2 + r // 2),
                 (cx + r * 2, cy - r), (cx - r // 3, cy - r - r // 2)],
                fill=(156, 163, 175, 255),
            )
        else:
            draw_ph.polygon(
                [(cx - tri // 2, cy - tri), (cx - tri // 2, cy + tri), (cx + tri, cy)],
                fill=(156, 163, 175, 255),
            )

    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    font_size = max(8, int(round(height * 0.185)))
    font = _get_badge_font(font_size)
    margin = max(2, int(round(height * 0.06)))
    pad_x = max(3, int(round(height * 0.075)))
    pad_y = max(1, int(round(height * 0.03)))

    badge_text = "MP3" if mode == "audio" else "MP4"
    badge_color = (124, 58, 237, 230) if mode == "audio" else (37, 99, 235, 230)
    bbox = draw.textbbox((0, 0), badge_text, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    bx1, by1 = margin, margin
    bx2, by2 = bx1 + tw + pad_x * 2, by1 + th + pad_y * 2
    draw.rounded_rectangle([bx1, by1, bx2, by2], radius=max(2, int(height * 0.06)), fill=badge_color)
    draw.text((bx1 + pad_x - bbox[0], by1 + pad_y - bbox[1]), badge_text, font=font, fill=(255, 255, 255, 255))

    if duration_text:
        dbbox = draw.textbbox((0, 0), duration_text, font=font)
        dtw, dth = dbbox[2] - dbbox[0], dbbox[3] - dbbox[1]
        dx2, dy2 = width - margin, height - margin
        dx1, dy1 = dx2 - dtw - pad_x * 2, dy2 - dth - pad_y * 2
        draw.rounded_rectangle(
            [dx1, dy1, dx2, dy2],
            radius=max(2, int(height * 0.06)),
            fill=(17, 24, 39, 215),
        )
        draw.text((dx1 + pad_x - dbbox[0], dy1 + pad_y - dbbox[1]), duration_text, font=font, fill=(255, 255, 255, 255))

    combined = Image.alpha_composite(base, overlay)

    mask = Image.new("L", (width * 2, height * 2), 0)
    mdraw = ImageDraw.Draw(mask)
    rad = max(6, int(round(height * 0.11))) * 2
    mdraw.rounded_rectangle([0, 0, width * 2, height * 2], radius=rad, fill=255)
    mask = mask.resize((width, height), Image.Resampling.LANCZOS)

    out = Image.new("RGBA", (width, height), (255, 255, 255, 255))
    out.paste(combined, (0, 0), mask)
    return out.convert("RGB")


def _http_get_bytes(url: str, timeout: float = 5.0) -> bytes:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


# ---------------------------------------------------------------------------
# Staging Isolation & Orphan Cleanup
# ---------------------------------------------------------------------------

def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if sys.platform == "win32":
        process_query_limited = 0x1000
        still_active = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(process_query_limited, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong(0)
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == still_active
            return False
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def sweep_orphaned_staging_dirs(temp_root: str | None = None):
    """Delete leftover ytdl_<pid>_* temp directories whose owner process has exited."""
    root_dir = temp_root or tempfile.gettempdir()
    try:
        entries = os.listdir(root_dir)
    except OSError:
        return
    for name in entries:
        match = STAGING_PREFIX_RE.match(name)
        if not match:
            continue
        pid = int(match.group(1))
        if _is_pid_alive(pid):
            continue
        full = os.path.join(root_dir, name)
        if os.path.isdir(full):
            shutil.rmtree(full, ignore_errors=True)


def cleanup_staging_dir(staging_dir: str | None):
    """Best-effort full removal of an isolated per-job staging directory."""
    if not staging_dir or not os.path.isdir(staging_dir):
        return
    for attempt in range(5):
        if not os.path.exists(staging_dir):
            return
        try:
            shutil.rmtree(staging_dir)
            return
        except OSError:
            if attempt < 4:
                time.sleep(0.25)


def move_finished_file(src: str, dst: str) -> str:
    """Atomically move a completed file into its destination folder (safe across drives)."""
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    try:
        os.replace(src, dst)
        return dst
    except OSError:
        tmp_dst = dst + ".ytdl_tmp"
        try:
            shutil.copy2(src, tmp_dst)
            os.replace(tmp_dst, dst)
        except Exception:
            try:
                if os.path.exists(tmp_dst):
                    os.remove(tmp_dst)
            except OSError:
                pass
            raise
        try:
            os.remove(src)
        except OSError:
            pass
        return dst


def resolve_final_filepath(
    ydl,
    info_dict: dict | None,
    tracked_path: str | None,
    staging_dir: str | None = None,
    mode: str = "video",
) -> str | None:
    if tracked_path and os.path.isfile(tracked_path):
        return tracked_path
    if info_dict:
        reqs = info_dict.get("requested_downloads") or []
        for req in reqs:
            fp = req.get("filepath")
            if fp and os.path.isfile(fp):
                return fp
        fp = info_dict.get("filepath")
        if fp and os.path.isfile(fp):
            return fp
        try:
            prep = ydl.prepare_filename(info_dict)
            if prep and os.path.isfile(prep):
                return prep
            stem, _ = os.path.splitext(prep)
            for ext in (".mp4", ".mp3", ".mkv", ".webm", ".m4a"):
                cand = stem + ext
                if os.path.isfile(cand):
                    return cand
        except Exception:
            pass
    if staging_dir and os.path.isdir(staging_dir):
        preferred_exts = (".mp3",) if mode == "audio" else (".mp4", ".mkv", ".webm", ".m4a")
        excluded_exts = (".part", ".ytdl", ".webp", ".jpg", ".jpeg", ".png")
        candidates = []
        try:
            for name in os.listdir(staging_dir):
                low = name.lower()
                if low.endswith(excluded_exts) or ".temp." in low:
                    continue
                full = os.path.join(staging_dir, name)
                if os.path.isfile(full) and low.endswith(preferred_exts):
                    candidates.append(full)
        except OSError:
            candidates = []
        if candidates:
            candidates.sort(key=lambda p: os.path.getsize(p), reverse=True)
            return candidates[0]
    return tracked_path


# ---------------------------------------------------------------------------
# Download Job Data Structure
# ---------------------------------------------------------------------------

@dataclass
class DownloadJob:
    job_id: int
    url: str
    url_key: str
    mode: str  # "video" | "audio"
    cancel_event: threading.Event = field(default_factory=threading.Event)
    status: str = "queued"
    title: str = ""
    duration_text: str = ""
    detail_text: str = "Waiting in queue..."
    metric_text: str = "Queued"
    error_full: str = ""
    filepath: str | None = None
    speed_bps: float = 0.0
    thumb_bytes: bytes | None = None
    thumb_url: str = ""
    thumb_has_duration: bool = False
    meta_lock: threading.Lock = field(default_factory=threading.Lock)


# ---------------------------------------------------------------------------
# Custom Lightweight Widgets
# ---------------------------------------------------------------------------

class Tooltip:
    """Lightweight floating tooltip shown after a short hover delay."""

    def __init__(self, widget, delay_ms: int = 350):
        self.widget = widget
        self.delay_ms = delay_ms
        self.text = ""
        self._after_id = None
        self._tip_win = None
        self.widget.bind("<Enter>", self._schedule, add="+")
        self.widget.bind("<Leave>", self.hide, add="+")
        self.widget.bind("<ButtonPress>", self.hide, add="+")
        self.widget.bind("<Destroy>", self.hide, add="+")

    def set_text(self, text: str):
        self.text = text or ""
        if not self.text:
            self.hide()

    def _schedule(self, _event=None):
        self.hide()
        if not self.text:
            return
        self._after_id = self.widget.after(self.delay_ms, self._show)

    def _show(self):
        self._after_id = None
        if not self.text or self._tip_win is not None:
            return
        try:
            x = self.widget.winfo_pointerx() + 12
            y = self.widget.winfo_pointery() + 18
            win = tk.Toplevel(self.widget)
            win.wm_overrideredirect(True)
            win.wm_attributes("-topmost", True)
            win.wm_geometry(f"+{x}+{y}")
            lbl = tk.Label(
                win,
                text=self.text,
                bg="#111827",
                fg="#FFFFFF",
                font=("Segoe UI", 8),
                padx=8,
                pady=4,
                wraplength=420,
                justify="left",
            )
            lbl.pack()
            self._tip_win = win
        except Exception:
            self._tip_win = None

    def hide(self, _event=None):
        if self._after_id is not None:
            try:
                self.widget.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None
        if self._tip_win is not None:
            try:
                self._tip_win.destroy()
            except Exception:
                pass
            self._tip_win = None


class SmoothProgressBar(tk.Canvas):
    """Slim custom rounded canvas progress bar supporting determinate & indeterminate modes."""

    def __init__(self, parent, height: int, bg: str = BG_CARD, track: str = BG_TRACK, **kwargs):
        super().__init__(
            parent,
            height=height,
            bg=bg,
            highlightthickness=0,
            bd=0,
            **kwargs,
        )
        self._bar_h = height
        self._track = track
        self._fill = ACCENT
        self._pct = 0.0
        self._indeterminate = False
        self._phase = 0.0
        self.bind("<Configure>", lambda _e: self.redraw())

    def set_state(self, pct: float | None, color: str = ACCENT, indeterminate: bool = False):
        self._fill = color
        self._indeterminate = indeterminate
        if pct is not None:
            self._pct = max(0.0, min(100.0, pct))
        self.redraw()

    def step_animation(self):
        if self._indeterminate:
            self._phase = (self._phase + 0.045) % 1.35
            self.redraw()

    def is_indeterminate(self) -> bool:
        return self._indeterminate

    def redraw(self):
        self.delete("all")
        w = self.winfo_width()
        h = self._bar_h
        if w <= 2 or h <= 1:
            return
        r = h // 2
        self._draw_pill(0, 0, w, h, r, self._track)

        if self._indeterminate:
            seg_w = max(int(w * 0.28), h * 2)
            start = int((self._phase - 0.35) * w)
            x1 = max(0, start)
            x2 = min(w, start + seg_w)
            if x2 - x1 > 1:
                self._draw_pill(x1, 0, x2, h, r, self._fill)
        elif self._pct > 0:
            fw = max(h, int(round(w * (self._pct / 100.0)))) if self._pct >= 1 else int(round(w * (self._pct / 100.0)))
            fw = min(w, fw)
            if fw > 0:
                self._draw_pill(0, 0, fw, h, r, self._fill)

    def _draw_pill(self, x1, y1, x2, y2, r, color):
        if x2 - x1 <= 2 * r:
            self.create_oval(x1, y1, x2, y2, fill=color, outline="")
            return
        self.create_oval(x1, y1, x1 + 2 * r, y2, fill=color, outline="")
        self.create_oval(x2 - 2 * r, y1, x2, y2, fill=color, outline="")
        self.create_rectangle(x1 + r, y1, x2 - r, y2, fill=color, outline="")


class IconActionButton(tk.Label):
    """Flat lightweight button with hover state and optional enabled state."""

    def __init__(
        self,
        parent,
        text: str,
        command,
        bg: str = BG_CARD,
        fg: str = TEXT_SECONDARY,
        hover_bg: str = BG_BTN_HOVER,
        hover_fg: str = TEXT_PRIMARY,
        font=("Segoe UI", 9),
        padx: int = 6,
        pady: int = 2,
    ):
        super().__init__(
            parent,
            text=text,
            bg=bg,
            fg=fg,
            font=font,
            padx=padx,
            pady=pady,
            cursor="hand2",
        )
        self._bg = bg
        self._fg = fg
        self._hover_bg = hover_bg
        self._hover_fg = hover_fg
        self._command = command
        self._enabled = True
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<Button-1>", self._on_click)

    def set_enabled(self, enabled: bool, disabled_fg: str = TEXT_MUTED):
        self._enabled = enabled
        if enabled:
            self.config(fg=self._fg, bg=self._bg, cursor="hand2")
        else:
            self.config(fg=disabled_fg, bg=self._bg, cursor="")

    def _on_enter(self, _e):
        if self._enabled:
            self.config(bg=self._hover_bg, fg=self._hover_fg)

    def _on_leave(self, _e):
        if self._enabled:
            self.config(bg=self._bg, fg=self._fg)

    def _on_click(self, _e):
        if self._enabled and self._command:
            self._command()


# ---------------------------------------------------------------------------
# Download Card Widget
# ---------------------------------------------------------------------------

class DownloadCard(tk.Frame):
    """Single clean card representing one queued, active, or finished download."""

    def __init__(self, parent, app, job: DownloadJob, s):
        super().__init__(
            parent,
            bg=BG_CARD,
            highlightbackground=BORDER,
            highlightthickness=1,
            bd=0,
        )
        self.app = app
        self.job = job
        self.s = s
        self.thumb_photo = None  # Strong ref so Tk doesn't GC the image
        self._raw_title = job.title or job.url
        self._status = job.status

        pad_x = s(10)
        pad_y = s(9)

        body = tk.Frame(self, bg=BG_CARD)
        body.pack(fill="x", padx=pad_x, pady=pad_y)

        tw, th = s(96), s(54)
        self.thumb_label = tk.Label(body, bg=BG_CARD, bd=0, width=tw, height=th)
        self.thumb_label.pack(side="left", padx=(0, s(12)))
        ph_img = render_thumbnail_image(None, tw, th, job.mode, "")
        self.set_thumbnail_pil(ph_img)

        content = tk.Frame(body, bg=BG_CARD)
        content.pack(side="left", fill="both", expand=True)

        top_row = tk.Frame(content, bg=BG_CARD)
        top_row.pack(fill="x")

        self.actions_frame = tk.Frame(top_row, bg=BG_CARD)
        self.actions_frame.pack(side="right", padx=(s(6), 0))

        self.metric_label = tk.Label(
            top_row,
            text=job.metric_text,
            bg=BG_CARD,
            fg=TEXT_SECONDARY,
            font=app.title_font,
            anchor="e",
        )
        self.metric_label.pack(side="right", padx=(s(8), 0))

        self.title_label = tk.Label(
            top_row,
            text=self._raw_title,
            bg=BG_CARD,
            fg=TEXT_PRIMARY,
            font=app.title_font,
            anchor="w",
        )
        self.title_label.pack(side="left", fill="x", expand=True)
        self.title_tooltip = Tooltip(self.title_label)

        self.progress = SmoothProgressBar(content, height=s(6), bg=BG_CARD, track=BG_TRACK)
        self.progress.pack(fill="x", pady=(s(7), s(6)))

        self.detail_label = tk.Label(
            content,
            text=job.detail_text,
            bg=BG_CARD,
            fg=TEXT_SECONDARY,
            font=("Segoe UI", 8),
            anchor="w",
        )
        self.detail_label.pack(fill="x")
        self.detail_label.bind("<Button-1>", self._on_detail_click)

        # Click thumbnail or double-click finished card to play immediately
        self.thumb_label.bind("<Button-1>", self._on_play_click)
        for w in (self, body, content, top_row, self.title_label):
            w.bind("<Double-Button-1>", self._on_play_click)

        self.title_label.bind("<Configure>", self._on_resize)
        self.update_actions()

    def _on_resize(self, _event=None):
        self._refresh_title_text()

    def _refresh_title_text(self):
        try:
            avail_w = self.title_label.winfo_width()
            if avail_w <= 20:
                return
            text = self._raw_title
            font = self.app.title_font
            if font.measure(text) <= avail_w:
                display = text
                self.title_tooltip.set_text("")
            else:
                ellipsis = "…"
                lo, hi = 0, len(text)
                best = ellipsis
                while lo <= hi:
                    mid = (lo + hi) // 2
                    cand = text[:mid].rstrip() + ellipsis
                    if font.measure(cand) <= avail_w:
                        best = cand
                        lo = mid + 1
                    else:
                        hi = mid - 1
                display = best
                self.title_tooltip.set_text(text)

            if self.title_label.cget("text") != display:
                self.title_label.config(text=display)
        except Exception:
            pass

    def _on_play_click(self, _event=None):
        if self._status == "done" and self.job.filepath:
            self.app.open_file(self.job.filepath)

    def _on_detail_click(self, _event=None):
        if self.job.error_full:
            messagebox.showerror("Download Error", self.job.error_full, parent=self.app.root)

    def set_thumbnail_pil(self, pil_img):
        if pil_img is None or not HAS_PIL:
            return
        try:
            photo = ImageTk.PhotoImage(pil_img)
            self.thumb_photo = photo
            self.thumb_label.config(image=photo)
        except Exception:
            pass

    def set_title(self, title: str):
        if title:
            self._raw_title = title
            self.job.title = title
            self._refresh_title_text()

    def update_status(
        self,
        status: str,
        metric: str,
        detail: str,
        pct: float | None = None,
        indeterminate: bool = False,
        error_full: str | None = None,
        filepath: str | None = None,
        speed_bps: float = 0.0,
    ):
        status_changed = status != self._status
        self._status = status
        self.job.status = status
        self.job.speed_bps = speed_bps if status == "downloading" else 0.0
        if error_full is not None:
            self.job.error_full = error_full
        if filepath is not None:
            self.job.filepath = filepath

        if status == "done":
            bar_color = GREEN
            metric_fg = GREEN
            detail_fg = TEXT_SECONDARY
            self.detail_label.config(cursor="")
            self.thumb_label.config(cursor="hand2")
        elif status == "failed":
            bar_color = RED
            metric_fg = RED
            detail_fg = RED
            self.detail_label.config(cursor="hand2")
            self.thumb_label.config(cursor="")
        elif status == "cancelled":
            bar_color = TEXT_MUTED
            metric_fg = TEXT_SECONDARY
            detail_fg = TEXT_MUTED
            self.detail_label.config(cursor="")
            self.thumb_label.config(cursor="")
        elif status in ("merging", "converting", "embedding"):
            bar_color = AMBER
            metric_fg = AMBER
            detail_fg = TEXT_SECONDARY
            self.detail_label.config(cursor="")
            self.thumb_label.config(cursor="")
        elif status == "downloading":
            bar_color = ACCENT
            metric_fg = ACCENT
            detail_fg = TEXT_SECONDARY
            self.detail_label.config(cursor="")
            self.thumb_label.config(cursor="")
        else:
            bar_color = ACCENT
            metric_fg = TEXT_SECONDARY
            detail_fg = TEXT_SECONDARY
            self.detail_label.config(cursor="")
            self.thumb_label.config(cursor="")

        self.metric_label.config(text=metric, fg=metric_fg)
        self.detail_label.config(text=detail, fg=detail_fg)
        self.progress.set_state(pct, color=bar_color, indeterminate=indeterminate)

        if status_changed:
            self.update_actions()

    def update_actions(self):
        for w in self.actions_frame.winfo_children():
            w.destroy()

        s = self.s
        if self._status in ACTIVE_STATUSES:
            IconActionButton(
                self.actions_frame,
                text="✕",
                command=lambda: self.app.cancel_job(self.job.job_id),
                fg=TEXT_SECONDARY,
                hover_bg=RED_BG,
                hover_fg=RED,
                font=("Segoe UI", 9, "bold"),
                padx=s(6),
                pady=s(1),
            ).pack(side="left")
        elif self._status == "done":
            IconActionButton(
                self.actions_frame,
                text="Folder",
                command=lambda: self.app.reveal_file(self.job.filepath, self.job.mode),
                bg=BG_BTN,
                fg=TEXT_PRIMARY,
                hover_bg=BG_BTN_HOVER,
                hover_fg=ACCENT,
                font=("Segoe UI", 8),
                padx=s(6),
                pady=s(2),
            ).pack(side="left", padx=(0, s(4)))
            IconActionButton(
                self.actions_frame,
                text="✕",
                command=lambda: self.app.remove_card(self.job.job_id),
                fg=TEXT_MUTED,
                hover_bg=BG_BTN_HOVER,
                hover_fg=TEXT_PRIMARY,
                font=("Segoe UI", 9),
                padx=s(5),
                pady=s(1),
            ).pack(side="left")
        else:  # failed or cancelled
            IconActionButton(
                self.actions_frame,
                text="↻",
                command=lambda: self.app.retry_job(self.job.job_id),
                fg=ACCENT,
                hover_bg="#DBEAFE",
                hover_fg=ACCENT_HOVER,
                font=("Segoe UI", 10, "bold"),
                padx=s(6),
                pady=s(0),
            ).pack(side="left", padx=(0, s(2)))
            IconActionButton(
                self.actions_frame,
                text="✕",
                command=lambda: self.app.remove_card(self.job.job_id),
                fg=TEXT_MUTED,
                hover_bg=BG_BTN_HOVER,
                hover_fg=TEXT_PRIMARY,
                font=("Segoe UI", 9),
                padx=s(5),
                pady=s(1),
            ).pack(side="left")


# ---------------------------------------------------------------------------
# Main Application
# ---------------------------------------------------------------------------

class YTDLApp:
    APP_TITLE = "ytdl"
    PLACEHOLDER = "Paste video URL and press Enter..."

    def __init__(self, root: tk.Tk):
        self.root = root
        self.closing = False
        self.ui_queue: queue.Queue = queue.Queue()
        self.executor = ThreadPoolExecutor(max_workers=MAX_WORKERS)
        self.jobs: dict[int, DownloadJob] = {}
        self.cards: dict[int, DownloadCard] = {}
        self.card_order: list[int] = []  # newest first
        self._next_id = 1
        self._notice_after_id = None
        self._showing_placeholder = False
        self._staging_dirs: set[str] = set()
        self._staging_lock = threading.Lock()
        self._last_title = ""

        try:
            self._scale = max(1.0, root.winfo_fpixels("1i") / 96.0)
        except Exception:
            self._scale = 1.0

        self.title_font = tkfont.Font(root=root, family="Segoe UI", size=9, weight="bold")

        self.root.title(self.APP_TITLE)
        self.root.geometry(f"{self.s(680)}x{self.s(500)}")
        self.root.minsize(self.s(560), self.s(380))
        self.root.configure(bg=BG_WINDOW)
        self._apply_window_icon()

        self._setup_styles()
        self._build_ui()
        self._update_counts()

        threading.Thread(target=sweep_orphaned_staging_dirs, daemon=True).start()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(50, self._poll_events)
        self.root.after(60, self._animate_bars)

    def s(self, px: float) -> int:
        return max(1, int(round(px * self._scale)))

    def _apply_window_icon(self):
        icon_img = create_app_icon_image(64)
        if icon_img is not None:
            try:
                photo = ImageTk.PhotoImage(icon_img)
                self.root._app_icon_ref = photo  # Strong ref
                self.root.iconphoto(True, photo)
            except Exception:
                pass

    def _setup_styles(self):
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure(
            "App.TRadiobutton",
            background=BG_CARD,
            foreground=TEXT_PRIMARY,
            font=("Segoe UI", 9),
            focuscolor=BG_CARD,
        )
        style.map(
            "App.TRadiobutton",
            background=[("active", BG_CARD)],
            foreground=[("active", TEXT_PRIMARY)],
        )
        style.configure(
            "App.Vertical.TScrollbar",
            gripcount=0,
            background="#D1D5DB",
            darkcolor="#D1D5DB",
            lightcolor="#D1D5DB",
            troughcolor=BG_WINDOW,
            bordercolor=BG_WINDOW,
            arrowcolor=TEXT_SECONDARY,
        )

    def _build_ui(self):
        s = self.s
        outer = tk.Frame(self.root, bg=BG_WINDOW)
        outer.pack(fill="both", expand=True, padx=s(14), pady=(s(12), s(10)))

        # ---- Top Input Card ----
        top_card = tk.Frame(
            outer,
            bg=BG_CARD,
            highlightbackground=BORDER,
            highlightthickness=1,
            bd=0,
        )
        top_card.pack(fill="x", pady=(0, s(10)))

        inner = tk.Frame(top_card, bg=BG_CARD)
        inner.pack(fill="x", padx=s(12), pady=s(11))

        url_row = tk.Frame(inner, bg=BG_CARD)
        url_row.pack(fill="x", pady=(0, s(9)))

        self.entry_border = tk.Frame(
            url_row,
            bg=BG_INPUT,
            highlightbackground="#D1D5DB",
            highlightcolor=BORDER_FOCUS,
            highlightthickness=1,
        )
        self.entry_border.pack(side="left", fill="x", expand=True, padx=(0, s(8)))

        self.url_var = tk.StringVar()
        self.entry = tk.Entry(
            self.entry_border,
            textvariable=self.url_var,
            bg=BG_INPUT,
            fg=TEXT_PRIMARY,
            insertbackground=TEXT_PRIMARY,
            font=("Segoe UI", 9),
            relief="flat",
            bd=0,
        )
        self.entry.pack(fill="x", padx=s(9), pady=s(7))
        self.entry.bind("<Return>", lambda _e: self.add_from_entry())
        self.entry.bind("<Escape>", self._on_entry_escape)
        self.entry.bind("<FocusIn>", self._on_entry_focus_in)
        self.entry.bind("<FocusOut>", self._on_entry_focus_out)
        self.entry.bind("<Control-v>", self._on_entry_paste)
        self.entry.bind("<Control-V>", self._on_entry_paste)

        self.root.bind("<Control-v>", self._on_root_paste)
        self.root.bind("<Control-V>", self._on_root_paste)

        self.paste_btn = tk.Button(
            url_row,
            text="Paste",
            command=self.paste_clipboard,
            bg=BG_BTN,
            fg=TEXT_PRIMARY,
            activebackground=BG_BTN_HOVER,
            activeforeground=TEXT_PRIMARY,
            font=("Segoe UI", 9),
            relief="flat",
            bd=0,
            padx=s(12),
            pady=s(6),
            cursor="hand2",
            highlightthickness=1,
            highlightbackground=BORDER,
        )
        self.paste_btn.pack(side="left", padx=(0, s(6)))
        self.paste_btn.bind("<Enter>", lambda _e: self.paste_btn.config(bg=BG_BTN_HOVER))
        self.paste_btn.bind("<Leave>", lambda _e: self.paste_btn.config(bg=BG_BTN))

        self.download_btn = tk.Button(
            url_row,
            text="Download",
            command=self.add_from_entry,
            bg=ACCENT,
            fg=TEXT_WHITE,
            activebackground=ACCENT_ACTIVE,
            activeforeground=TEXT_WHITE,
            font=("Segoe UI", 9, "bold"),
            relief="flat",
            bd=0,
            padx=s(16),
            pady=s(6),
            cursor="hand2",
        )
        self.download_btn.pack(side="left")
        self.download_btn.bind("<Enter>", lambda _e: self.download_btn.config(bg=ACCENT_HOVER))
        self.download_btn.bind("<Leave>", lambda _e: self.download_btn.config(bg=ACCENT))

        ctrl_row = tk.Frame(inner, bg=BG_CARD)
        ctrl_row.pack(fill="x")

        self.mode_var = tk.StringVar(value="video")
        ttk.Radiobutton(
            ctrl_row,
            text="MP4 (Max 1080p)",
            variable=self.mode_var,
            value="video",
            style="App.TRadiobutton",
            command=self._on_mode_change,
        ).pack(side="left", padx=(0, s(14)))
        ttk.Radiobutton(
            ctrl_row,
            text="MP3 (Audio)",
            variable=self.mode_var,
            value="audio",
            style="App.TRadiobutton",
            command=self._on_mode_change,
        ).pack(side="left", padx=(0, s(12)))

        self.notice_var = tk.StringVar(value="")
        self.notice_label = tk.Label(
            ctrl_row,
            textvariable=self.notice_var,
            bg=BG_CARD,
            fg=AMBER,
            font=("Segoe UI", 8),
        )
        self.notice_label.pack(side="left", fill="x", expand=True)

        self.clear_btn = IconActionButton(
            ctrl_row,
            text="Clear Finished",
            command=self.clear_finished,
            bg=BG_CARD,
            fg=TEXT_SECONDARY,
            hover_bg=BG_BTN_HOVER,
            hover_fg=TEXT_PRIMARY,
            font=("Segoe UI", 8),
            padx=s(8),
            pady=s(3),
        )
        self.clear_btn.pack(side="right", padx=(s(6), 0))

        self.open_folder_btn = IconActionButton(
            ctrl_row,
            text="Open Videos",
            command=self.open_current_folder,
            bg=BG_BTN,
            fg=TEXT_PRIMARY,
            hover_bg=BG_BTN_HOVER,
            hover_fg=ACCENT,
            font=("Segoe UI", 8),
            padx=s(10),
            pady=s(3),
        )
        self.open_folder_btn.pack(side="right")

        # ---- Scrollable Downloads Area ----
        list_container = tk.Frame(outer, bg=BG_WINDOW)
        list_container.pack(fill="both", expand=True)

        self.canvas = tk.Canvas(
            list_container,
            bg=BG_WINDOW,
            highlightthickness=0,
            bd=0,
        )
        self.scrollbar = ttk.Scrollbar(
            list_container,
            orient="vertical",
            command=self.canvas.yview,
            style="App.Vertical.TScrollbar",
        )
        self.canvas.configure(yscrollcommand=self.scrollbar.set)
        self.canvas.pack(side="left", fill="both", expand=True)

        self.list_frame = tk.Frame(self.canvas, bg=BG_WINDOW)
        self._canvas_win = self.canvas.create_window((0, 0), window=self.list_frame, anchor="nw")

        self.list_frame.bind("<Configure>", self._on_list_configure)
        self.canvas.bind("<Configure>", self._on_canvas_configure)
        self.root.bind_all("<MouseWheel>", self._on_mousewheel)

        self.empty_frame = tk.Frame(self.list_frame, bg=BG_WINDOW)
        tk.Label(
            self.empty_frame,
            text="Ready to download",
            bg=BG_WINDOW,
            fg=TEXT_SECONDARY,
            font=("Segoe UI", 10, "bold"),
        ).pack(pady=(s(72), s(4)))
        tk.Label(
            self.empty_frame,
            text="Paste one or more video URLs above — up to 3 download at once.",
            bg=BG_WINDOW,
            fg=TEXT_MUTED,
            font=("Segoe UI", 9),
        ).pack()
        self.empty_frame.pack(fill="x", expand=True)

        # ---- Footer ----
        footer = tk.Frame(outer, bg=BG_WINDOW)
        footer.pack(fill="x", pady=(s(8), 0))

        self.path_label = tk.Label(
            footer,
            text=r"Saves to: .\videos (MP4)  •  .\audio (MP3)",
            bg=BG_WINDOW,
            fg=TEXT_MUTED,
            font=("Segoe UI", 8),
        )
        self.path_label.pack(side="left")

        self.counts_var = tk.StringVar(value="0 active  •  0 queued  •  0 done")
        self.counts_label = tk.Label(
            footer,
            textvariable=self.counts_var,
            bg=BG_WINDOW,
            fg=TEXT_SECONDARY,
            font=("Segoe UI", 8),
        )
        self.counts_label.pack(side="right")

        self._set_placeholder()
        self.entry.focus_set()

    # ------------------------------------------------------------------
    # Placeholder, Entry & Paste Helpers
    # ------------------------------------------------------------------

    def _set_placeholder(self):
        if not self.url_var.get().strip():
            self._showing_placeholder = True
            self.url_var.set(self.PLACEHOLDER)
            self.entry.config(fg=TEXT_MUTED)

    def _clear_placeholder(self):
        if self._showing_placeholder:
            self._showing_placeholder = False
            self.url_var.set("")
            self.entry.config(fg=TEXT_PRIMARY)

    def _on_entry_focus_in(self, _e=None):
        self.entry_border.config(highlightbackground=BORDER_FOCUS)
        self._clear_placeholder()

    def _on_entry_focus_out(self, _e=None):
        self.entry_border.config(highlightbackground="#D1D5DB")
        self._set_placeholder()

    def _on_entry_escape(self, _e=None):
        self._showing_placeholder = False
        self.url_var.set("")
        self.entry.config(fg=TEXT_PRIMARY)
        return "break"

    def _on_entry_paste(self, _e=None):
        try:
            raw = self.root.clipboard_get()
        except tk.TclError:
            return None
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        if len(lines) > 1:
            self._queue_multiple_urls(lines)
            return "break"
        self._clear_placeholder()
        return None

    def _on_root_paste(self, _e=None):
        if self.root.focus_get() is self.entry:
            return None
        self.paste_clipboard()
        return "break"

    def _get_entry_url(self) -> str:
        if self._showing_placeholder:
            return ""
        return self.url_var.get().strip()

    def _show_notice(self, message: str, color: str = AMBER, duration_ms: int = 3500):
        self.notice_label.config(fg=color)
        self.notice_var.set(message)
        if self._notice_after_id is not None:
            try:
                self.root.after_cancel(self._notice_after_id)
            except Exception:
                pass
        self._notice_after_id = self.root.after(
            duration_ms,
            lambda: self.notice_var.set(""),
        )

    def _queue_multiple_urls(self, lines: list[str]):
        mode = self.mode_var.get()
        added = 0
        skipped_playlists = 0
        for ln in lines:
            if not is_valid_url(ln):
                continue
            if is_playlist_only_url(ln):
                skipped_playlists += 1
                continue
            if self.enqueue_url(ln, mode, silent_dup=True):
                added += 1
        if added > 0:
            msg = f"Added {added} URL{'s' if added != 1 else ''} to queue."
            if skipped_playlists:
                msg += f" Skipped {skipped_playlists} playlist{'s' if skipped_playlists != 1 else ''}."
            self._show_notice(msg, GREEN)
        elif skipped_playlists:
            self._show_notice("Playlists aren't supported — paste a single video URL.", AMBER)
        else:
            self._show_notice("No new valid URLs found in clipboard.", AMBER)

    # ------------------------------------------------------------------
    # Scrolling Helpers
    # ------------------------------------------------------------------

    def _on_list_configure(self, _event=None):
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        self._toggle_scrollbar()

    def _on_canvas_configure(self, event):
        self.canvas.itemconfigure(self._canvas_win, width=event.width)
        self._toggle_scrollbar()

    def _toggle_scrollbar(self):
        bbox = self.canvas.bbox("all")
        if not bbox:
            self.scrollbar.pack_forget()
            return
        content_h = bbox[3] - bbox[1]
        canvas_h = self.canvas.winfo_height()
        if content_h > canvas_h + 2:
            if not self.scrollbar.winfo_ismapped():
                self.scrollbar.pack(side="right", fill="y", padx=(self.s(4), 0))
        else:
            if self.scrollbar.winfo_ismapped():
                self.scrollbar.pack_forget()

    def _on_mousewheel(self, event):
        if self.scrollbar.winfo_ismapped():
            self.canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

    # ------------------------------------------------------------------
    # Actions: Add, Paste, Cancel, Retry, Clear, Open
    # ------------------------------------------------------------------

    def paste_clipboard(self):
        try:
            raw = self.root.clipboard_get()
        except tk.TclError:
            self._show_notice("Clipboard is empty.", TEXT_SECONDARY)
            return

        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        if not lines:
            self._show_notice("Clipboard is empty.", TEXT_SECONDARY)
            return

        if len(lines) > 1:
            self._queue_multiple_urls(lines)
            return

        self._clear_placeholder()
        self.url_var.set(lines[0])
        self.entry.focus_set()
        self.entry.icursor("end")

    def add_from_entry(self):
        url = self._get_entry_url()
        mode = self.mode_var.get()
        if not url or not is_valid_url(url):
            self._show_notice("Paste a valid http(s) URL.", RED)
            self.entry.focus_set()
            return

        if is_playlist_only_url(url):
            self._show_notice("Playlists aren't supported — paste a single video URL.", AMBER)
            self.entry.focus_set()
            return

        if self.enqueue_url(url, mode):
            self._showing_placeholder = False
            self.url_var.set("")
            self.entry.config(fg=TEXT_PRIMARY)
            self.entry.focus_set()

    def enqueue_url(self, url: str, mode: str, silent_dup: bool = False) -> bool:
        url = url.strip()
        if is_playlist_only_url(url):
            if not silent_dup:
                self._show_notice("Playlists aren't supported — paste a single video URL.", AMBER)
            return False

        key = canonical_url_key(url)
        for existing in self.jobs.values():
            if existing.url_key == key and existing.mode == mode and existing.status in ACTIVE_STATUSES:
                if not silent_dup:
                    self._show_notice("Already in queue / downloading.", AMBER)
                return False

        job_id = self._next_id
        self._next_id += 1
        job = DownloadJob(job_id=job_id, url=url, url_key=key, mode=mode)
        self.jobs[job_id] = job

        if self.empty_frame.winfo_ismapped():
            self.empty_frame.pack_forget()

        card = DownloadCard(self.list_frame, self, job, self.s)
        self.cards[job_id] = card
        self.card_order.insert(0, job_id)
        self._repack_cards()
        self.canvas.yview_moveto(0)
        self._update_counts()

        if is_youtube_url(url):
            threading.Thread(target=self._oembed_worker, args=(job,), daemon=True).start()

        self.executor.submit(self._download_worker, job)
        return True

    def _repack_cards(self):
        for jid in self.card_order:
            card = self.cards.get(jid)
            if card:
                card.pack_forget()
        pad_b = self.s(7)
        for jid in self.card_order:
            card = self.cards.get(jid)
            if card:
                card.pack(fill="x", pady=(0, pad_b))
        self.list_frame.update_idletasks()
        self._on_list_configure()

    def cancel_job(self, job_id: int):
        job = self.jobs.get(job_id)
        if not job:
            return
        job.cancel_event.set()
        card = self.cards.get(job_id)
        if card and job.status in ACTIVE_STATUSES:
            card.update_status(
                "cancelled",
                metric="Cancelling…",
                detail="Stopping download and cleaning up temp files…",
                pct=0,
                indeterminate=True,
                speed_bps=0.0,
            )
        self._update_counts()

    def retry_job(self, job_id: int):
        old_job = self.jobs.get(job_id)
        if not old_job:
            return
        url, mode = old_job.url, old_job.mode
        self.remove_card(job_id)
        self.enqueue_url(url, mode)

    def remove_card(self, job_id: int):
        card = self.cards.pop(job_id, None)
        if card:
            card.destroy()
        self.jobs.pop(job_id, None)
        if job_id in self.card_order:
            self.card_order.remove(job_id)
        if not self.card_order:
            self.empty_frame.pack(fill="x", expand=True)
        else:
            self._repack_cards()
        self._update_counts()

    def clear_finished(self):
        to_remove = [
            jid for jid, job in list(self.jobs.items())
            if job.status in FINISHED_STATUSES
        ]
        if not to_remove:
            return
        for jid in to_remove:
            card = self.cards.pop(jid, None)
            if card:
                card.destroy()
            self.jobs.pop(jid, None)
            if jid in self.card_order:
                self.card_order.remove(jid)
        if not self.card_order:
            self.empty_frame.pack(fill="x", expand=True)
        else:
            self._repack_cards()
        self._update_counts()

    def _on_mode_change(self):
        label = "Open Audio" if self.mode_var.get() == "audio" else "Open Videos"
        self.open_folder_btn.config(text=label)

    def open_current_folder(self):
        self.open_folder(self.mode_var.get())

    def open_folder(self, mode: str | None = None):
        target_dir = output_dir_for_mode(mode or self.mode_var.get())
        os.makedirs(target_dir, exist_ok=True)
        try:
            os.startfile(target_dir)
        except Exception:
            subprocess.Popen(["explorer", target_dir])

    def open_file(self, filepath: str | None):
        if filepath and os.path.exists(filepath):
            try:
                os.startfile(filepath)
                return
            except Exception:
                pass
        self._show_notice("File not found on disk.", AMBER)

    def reveal_file(self, filepath: str | None, mode: str = "video"):
        if filepath and os.path.exists(filepath):
            try:
                subprocess.Popen(["explorer", "/select,", os.path.normpath(filepath)])
                return
            except Exception:
                pass
        self.open_folder(mode)

    def _update_counts(self):
        active = 0
        queued = 0
        done = 0
        finished = 0
        total_speed_bps = 0.0
        for job in self.jobs.values():
            if job.status == "queued":
                queued += 1
            elif job.status in ("fetching", "downloading", "merging", "converting", "embedding"):
                active += 1
                if job.status == "downloading" and job.speed_bps > 0:
                    total_speed_bps += job.speed_bps
            elif job.status == "done":
                done += 1
                finished += 1
            elif job.status in FINISHED_STATUSES:
                finished += 1

        if active > 0 and total_speed_bps > 0:
            self.counts_var.set(
                f"{active} active ({total_speed_bps / MB:.2f} MB/s)  •  {queued} queued  •  {done} done"
            )
        else:
            self.counts_var.set(f"{active} active  •  {queued} queued  •  {done} done")

        self.clear_btn.set_enabled(finished > 0)

        busy = active + queued
        new_title = f"{self.APP_TITLE} ({busy} active)" if busy > 0 else self.APP_TITLE
        if new_title != self._last_title:
            self._last_title = new_title
            self.root.title(new_title)

    # ------------------------------------------------------------------
    # Background Workers
    # ------------------------------------------------------------------

    def _emit(self, event_type: str, job_id: int, payload: dict):
        if not self.closing:
            self.ui_queue.put((event_type, job_id, payload))

    def _render_and_emit_thumb(self, job: DownloadJob, raw_bytes: bytes | None, duration_text: str):
        if not HAS_PIL or self.closing:
            return
        tw, th = self.s(96), self.s(54)
        pil_img = render_thumbnail_image(raw_bytes, tw, th, job.mode, duration_text)
        if pil_img is not None:
            self._emit("thumb", job.job_id, {"image": pil_img})

    def _oembed_worker(self, job: DownloadJob):
        try:
            oembed_url = (
                "https://www.youtube.com/oembed?url="
                + urllib.parse.quote(job.url, safe="")
                + "&format=json"
            )
            data = json.loads(_http_get_bytes(oembed_url, timeout=4.0).decode("utf-8"))
            author = (data.get("author_name") or "").strip()
            raw_title = (data.get("title") or "").strip()
            title = format_display_title(author, raw_title)
            thumb_url = normalize_youtube_thumb(data.get("thumbnail_url") or "")

            with job.meta_lock:
                if title and not job.title:
                    job.title = title
                    self._emit("meta", job.job_id, {"title": title})
                should_fetch_thumb = bool(thumb_url) and not job.thumb_bytes

            if should_fetch_thumb and not self.closing and not job.cancel_event.is_set():
                raw = _http_get_bytes(thumb_url, timeout=5.0)
                with job.meta_lock:
                    job.thumb_bytes = raw
                    job.thumb_url = thumb_url
                    dur = job.duration_text
                    if dur:
                        job.thumb_has_duration = True
                self._render_and_emit_thumb(job, raw, dur)
        except Exception:
            pass

    def _fetch_info_thumb_worker(self, job: DownloadJob, thumb_url: str, duration_text: str):
        try:
            with job.meta_lock:
                existing_bytes = job.thumb_bytes
                already_has_dur = job.thumb_has_duration

            if existing_bytes and duration_text and not already_has_dur:
                with job.meta_lock:
                    job.thumb_has_duration = True
                self._render_and_emit_thumb(job, existing_bytes, duration_text)
                return

            if existing_bytes or not thumb_url:
                return

            thumb_url = normalize_youtube_thumb(thumb_url)
            raw = _http_get_bytes(thumb_url, timeout=6.0)
            with job.meta_lock:
                job.thumb_bytes = raw
                job.thumb_url = thumb_url
                dur = job.duration_text or duration_text
                if dur:
                    job.thumb_has_duration = True
            self._render_and_emit_thumb(job, raw, dur)
        except Exception:
            pass

    def _download_worker(self, job: DownloadJob):
        if job.cancel_event.is_set() or self.closing:
            self._emit("status", job.job_id, {
                "status": "cancelled",
                "metric": "Cancelled",
                "detail": "Cancelled before starting.",
                "pct": 0,
                "indeterminate": False,
                "speed_bps": 0.0,
            })
            return

        self._emit("status", job.job_id, {
            "status": "fetching",
            "metric": "Fetching",
            "detail": "Fetching video info…",
            "pct": 0,
            "indeterminate": True,
            "speed_bps": 0.0,
        })

        last_progress_emit = 0.0
        tracked_final_path: str | None = None
        staging_dir = tempfile.mkdtemp(prefix=f"ytdl_{os.getpid()}_{job.job_id}_")
        with self._staging_lock:
            self._staging_dirs.add(staging_dir)

        def match_filter(info_dict, incomplete=False):
            if job.cancel_event.is_set() or self.closing:
                raise UserCancelledError("Cancelled by user.")
            raw_title = (info_dict.get("title") or "").strip()
            channel = (info_dict.get("channel") or info_dict.get("uploader") or "").strip()
            title = format_display_title(channel, raw_title)
            dur_text = format_duration(info_dict.get("duration"))
            thumb_url = pick_best_thumbnail(info_dict)

            with job.meta_lock:
                if title:
                    job.title = title
                if dur_text:
                    job.duration_text = dur_text

            if title:
                self._emit("meta", job.job_id, {"title": title})

            if not incomplete and (thumb_url or dur_text):
                threading.Thread(
                    target=self._fetch_info_thumb_worker,
                    args=(job, thumb_url, dur_text),
                    daemon=True,
                ).start()
            return None

        def progress_hook(d):
            nonlocal last_progress_emit, tracked_final_path
            if job.cancel_event.is_set() or self.closing:
                raise UserCancelledError("Cancelled by user.")

            fn = d.get("filename")
            if fn:
                tracked_final_path = fn

            status = d.get("status")
            info = d.get("info_dict") or {}
            vcodec = info.get("vcodec")
            acodec = info.get("acodec")
            is_video_only = (vcodec and vcodec != "none") and (not acodec or acodec == "none")
            is_audio_only = (acodec and acodec != "none") and (not vcodec or vcodec == "none")

            if status == "downloading":
                now = time.monotonic()
                if now - last_progress_emit < 0.08:
                    return
                last_progress_emit = now

                downloaded = d.get("downloaded_bytes") or 0
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                speed = d.get("speed") or 0.0
                eta = d.get("eta")
                frag_idx = d.get("fragment_index")
                frag_cnt = d.get("fragment_count")

                if is_video_only:
                    stage = "Video"
                elif is_audio_only:
                    stage = "Audio"
                else:
                    stage = ""

                speed_txt = format_speed_mb(speed)
                parts = []
                if stage:
                    parts.append(stage)

                pct = None
                indeterminate = False
                if total > 0:
                    pct = min(100.0, (downloaded / total) * 100.0)
                    parts.append(f"{format_mb(downloaded)} / {format_mb(total)}")
                    metric = f"{pct:.1f}%"
                elif frag_idx and frag_cnt:
                    pct = min(100.0, (frag_idx / frag_cnt) * 100.0)
                    parts.append(f"{format_mb(downloaded)}  (frag {frag_idx}/{frag_cnt})")
                    metric = f"{pct:.1f}%"
                else:
                    indeterminate = True
                    parts.append(format_mb(downloaded))
                    metric = "Downloading"

                parts.append(speed_txt)
                if eta is not None and eta >= 0:
                    parts.append(f"ETA {format_eta(eta)}")

                self._emit("status", job.job_id, {
                    "status": "downloading",
                    "metric": metric,
                    "detail": "  •  ".join(parts),
                    "pct": pct if pct is not None else 0,
                    "indeterminate": indeterminate,
                    "speed_bps": float(speed) if speed > 0 else 0.0,
                })

            elif status == "finished":
                last_progress_emit = 0.0
                if is_video_only and job.mode == "video":
                    self._emit("status", job.job_id, {
                        "status": "downloading",
                        "metric": "Video done",
                        "detail": "Video downloaded — fetching audio…",
                        "pct": 100.0,
                        "indeterminate": True,
                        "speed_bps": 0.0,
                    })
                elif job.mode == "audio":
                    self._emit("status", job.job_id, {
                        "status": "converting",
                        "metric": "Converting",
                        "detail": "Converting to MP3…",
                        "pct": 100.0,
                        "indeterminate": True,
                        "speed_bps": 0.0,
                    })
                else:
                    self._emit("status", job.job_id, {
                        "status": "merging",
                        "metric": "Finalizing",
                        "detail": "Preparing final file…",
                        "pct": 100.0,
                        "indeterminate": True,
                        "speed_bps": 0.0,
                    })

        def postprocessor_hook(d):
            nonlocal tracked_final_path
            if job.cancel_event.is_set() or self.closing:
                raise UserCancelledError("Cancelled by user.")

            info = d.get("info_dict") or {}
            fp = info.get("filepath")
            if fp:
                tracked_final_path = fp

            pp = (d.get("postprocessor") or "").lower()
            st = d.get("status")
            if st in ("started", "processing"):
                if "extractaudio" in pp:
                    self._emit("status", job.job_id, {
                        "status": "converting",
                        "metric": "Converting",
                        "detail": "Converting to MP3 (192 kbps)…",
                        "pct": 100.0,
                        "indeterminate": True,
                        "speed_bps": 0.0,
                    })
                elif "merger" in pp:
                    self._emit("status", job.job_id, {
                        "status": "merging",
                        "metric": "Merging",
                        "detail": "Merging video & audio…",
                        "pct": 100.0,
                        "indeterminate": True,
                        "speed_bps": 0.0,
                    })
                elif "embedthumbnail" in pp or "thumbnailsconvertor" in pp:
                    self._emit("status", job.job_id, {
                        "status": "embedding",
                        "metric": "Thumbnail",
                        "detail": "Embedding thumbnail…",
                        "pct": 100.0,
                        "indeterminate": True,
                        "speed_bps": 0.0,
                    })

        try:
            opts = build_ydl_opts(
                mode=job.mode,
                output_dir=staging_dir,
                progress_hook=progress_hook,
                postprocessor_hook=postprocessor_hook,
                match_filter=match_filter,
            )
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(job.url, download=True)
                staged_path = resolve_final_filepath(
                    ydl, info, tracked_final_path, staging_dir=staging_dir, mode=job.mode
                )

            if job.cancel_event.is_set() or self.closing:
                raise UserCancelledError("Cancelled by user.")

            if not staged_path or not os.path.isfile(staged_path):
                raise RuntimeError("Finished output file was not found.")

            final_dir = output_dir_for_mode(job.mode)
            dest_name = dedupe_channel_prefix(os.path.basename(staged_path))
            dest_path = unique_dest_path(final_dir, dest_name)
            final_path = move_finished_file(staged_path, dest_path)

            label = "MP3" if job.mode == "audio" else "MP4"
            detail = f"Saved {label}"
            if final_path and os.path.exists(final_path):
                try:
                    size_bytes = os.path.getsize(final_path)
                    detail = f"Saved {label}  •  {format_mb(size_bytes)}"
                except OSError:
                    pass

            self._emit("status", job.job_id, {
                "status": "done",
                "metric": "Done",
                "detail": detail,
                "pct": 100.0,
                "indeterminate": False,
                "filepath": final_path,
                "speed_bps": 0.0,
            })

        except UserCancelledError:
            self._emit("status", job.job_id, {
                "status": "cancelled",
                "metric": "Cancelled",
                "detail": "Download cancelled.",
                "pct": 0.0,
                "indeterminate": False,
                "speed_bps": 0.0,
            })
        except Exception as exc:
            if job.cancel_event.is_set():
                self._emit("status", job.job_id, {
                    "status": "cancelled",
                    "metric": "Cancelled",
                    "detail": "Download cancelled.",
                    "pct": 0.0,
                    "indeterminate": False,
                    "speed_bps": 0.0,
                })
            else:
                full_err = strip_ansi(str(exc)) or exc.__class__.__name__
                first_line = full_err.splitlines()[0].strip()
                short = first_line[:77].rstrip() + "…" if len(first_line) > 78 else first_line
                self._emit("status", job.job_id, {
                    "status": "failed",
                    "metric": "Failed",
                    "detail": f"{short}  (click for details)",
                    "pct": 0.0,
                    "indeterminate": False,
                    "error_full": full_err,
                    "speed_bps": 0.0,
                })
        finally:
            cleanup_staging_dir(staging_dir)
            with self._staging_lock:
                self._staging_dirs.discard(staging_dir)

    # ------------------------------------------------------------------
    # Main-Thread Event Loop & Animations
    # ------------------------------------------------------------------

    def _poll_events(self):
        if self.closing:
            return

        latest_status: dict[int, dict] = {}
        meta_updates: dict[int, dict] = {}
        thumb_updates: dict[int, dict] = {}

        try:
            while True:
                ev_type, job_id, payload = self.ui_queue.get_nowait()
                if ev_type == "status":
                    latest_status[job_id] = payload
                elif ev_type == "meta":
                    meta_updates[job_id] = payload
                elif ev_type == "thumb":
                    thumb_updates[job_id] = payload
        except queue.Empty:
            pass

        for job_id, payload in meta_updates.items():
            card = self.cards.get(job_id)
            if card:
                card.set_title(payload.get("title", ""))

        for job_id, payload in thumb_updates.items():
            card = self.cards.get(job_id)
            if card:
                card.set_thumbnail_pil(payload.get("image"))

        counts_dirty = False
        for job_id, payload in latest_status.items():
            card = self.cards.get(job_id)
            if not card:
                continue
            prev_status = card.job.status
            prev_speed = card.job.speed_bps
            new_status = payload["status"]
            if card.job.cancel_event.is_set() and new_status not in ("cancelled", "done", "failed"):
                continue
            new_speed = float(payload.get("speed_bps", 0.0))
            card.update_status(
                status=new_status,
                metric=payload["metric"],
                detail=payload["detail"],
                pct=payload.get("pct"),
                indeterminate=payload.get("indeterminate", False),
                error_full=payload.get("error_full"),
                filepath=payload.get("filepath"),
                speed_bps=new_speed,
            )
            if new_status != prev_status or new_speed != prev_speed:
                counts_dirty = True

        if counts_dirty:
            self._update_counts()

        self.root.after(50, self._poll_events)

    def _animate_bars(self):
        if self.closing:
            return
        for card in self.cards.values():
            if card.progress.is_indeterminate():
                card.progress.step_animation()
        self.root.after(60, self._animate_bars)

    def _on_close(self):
        active_count = sum(1 for j in self.jobs.values() if j.status in ACTIVE_STATUSES)
        if active_count > 0:
            ok = messagebox.askyesno(
                "Downloads in Progress",
                f"{active_count} download{'s are' if active_count != 1 else ' is'} still active.\nCancel and exit?",
                parent=self.root,
            )
            if not ok:
                return

        self.closing = True
        for job in self.jobs.values():
            job.cancel_event.set()
        try:
            self.executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
        with self._staging_lock:
            dirs_to_clean = list(self._staging_dirs)
        for sd in dirs_to_clean:
            shutil.rmtree(sd, ignore_errors=True)
        self.root.destroy()


def _enable_dpi_awareness():
    if sys.platform == "win32":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass


def main():
    _enable_dpi_awareness()
    root = tk.Tk()
    YTDLApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()

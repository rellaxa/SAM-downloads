from __future__ import annotations

import atexit
import base64
from collections import OrderedDict
import ctypes
import json
import mimetypes
import math
import os
import queue
import random
import re
import shutil
import socket
import ssl
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import urllib.error
import uuid
import webbrowser
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"
USER_HOME = Path.home()
LEGACY_DEFAULT_ROOT = USER_HOME / "Videos" / "Kick"
DEFAULT_ROOT = Path(r"E:\Stream")
DEFAULT_CHAT = USER_HOME / "Tools" / "KickChat" / ".venv" / "Scripts" / "chat_downloader.exe"
DEFAULT_CHROME = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Google" / "Chrome" / "Application" / "chrome.exe"
DEFAULT_STREAMLINK = Path(r"C:\Program Files\Streamlink\bin\streamlink.exe")
DEFAULT_FFMPEG = Path(r"C:\yt-dlp\ffmpeg\bin\ffmpeg.exe")
DEFAULT_FFPROBE = Path(r"C:\yt-dlp\ffmpeg\bin\ffprobe.exe")
CONFIG_PATH = APP_DIR / "config.json"

# Once a channel is confirmed live, re-check it every five minutes during regular polling.
LIVE_RECHECK_SECONDS = 300


class StoryboardGenerationCancelled(Exception):
    """Raised when a user explicitly cancels a storyboard generation job."""


def read_text_shared_delete(path: Path, encoding: str = "utf-8", errors: str = "strict") -> str:
    """Read a live HLS manifest while allowing FFmpeg to atomically replace it on Windows.

    The HLS EVENT playlist is rewritten through live.m3u8.tmp -> live.m3u8.
    Windows readers that do not grant FILE_SHARE_DELETE can make that rename fail.
    Open this short-lived reader with delete sharing so the muxer can replace the
    manifest even if an archive-list/player request arrives at the same moment.
    """
    path = Path(path)
    if os.name != "nt":
        return path.read_text(encoding=encoding, errors=errors)

    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                            wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create_file.restype = wintypes.HANDLE
    read_file = kernel32.ReadFile
    read_file.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                          ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
    read_file.restype = wintypes.BOOL
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL

    generic_read = 0x80000000
    share_read_write_delete = 0x00000001 | 0x00000002 | 0x00000004
    open_existing = 3
    file_attribute_normal = 0x00000080
    handle = create_file(str(path), generic_read, share_read_write_delete, None,
                         open_existing, file_attribute_normal, None)
    handle_value = handle if isinstance(handle, int) else getattr(handle, "value", None)
    if handle_value == ctypes.c_void_p(-1).value or handle_value is None:
        raise ctypes.WinError(ctypes.get_last_error())

    try:
        chunks: list[bytes] = []
        buffer = ctypes.create_string_buffer(64 * 1024)
        bytes_read = wintypes.DWORD()
        while True:
            if not read_file(handle, buffer, len(buffer), ctypes.byref(bytes_read), None):
                raise ctypes.WinError(ctypes.get_last_error())
            if bytes_read.value == 0:
                break
            chunks.append(buffer.raw[:bytes_read.value])
        return b"".join(chunks).decode(encoding, errors)
    finally:
        close_handle(handle)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_now() -> str:
    return utc_now().astimezone().isoformat(timespec="milliseconds")


def iso_utc() -> str:
    return utc_now().isoformat(timespec="milliseconds").replace("+00:00", "Z")


class DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


def _dpapi_transform(data: bytes, protect: bool) -> bytes:
    """Encrypt/decrypt bytes with Windows DPAPI for the current Windows user."""
    if os.name != "nt":
        raise RuntimeError("Secure token storage is only available on Windows.")
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    source_buffer = ctypes.create_string_buffer(data)
    source = DATA_BLOB(len(data), ctypes.cast(source_buffer, ctypes.POINTER(ctypes.c_ubyte)))
    target = DATA_BLOB()
    flags = 0x1  # CRYPTPROTECT_UI_FORBIDDEN
    if protect:
        function = crypt32.CryptProtectData
        function.argtypes = [ctypes.POINTER(DATA_BLOB), ctypes.c_wchar_p,
                             ctypes.POINTER(DATA_BLOB), ctypes.c_void_p,
                             ctypes.c_void_p, ctypes.c_uint32,
                             ctypes.POINTER(DATA_BLOB)]
        function.restype = ctypes.c_int
        ok = function(ctypes.byref(source), "Stream Archive Manager ReYohoho token",
                      None, None, None, flags, ctypes.byref(target))
    else:
        function = crypt32.CryptUnprotectData
        function.argtypes = [ctypes.POINTER(DATA_BLOB), ctypes.c_void_p,
                             ctypes.POINTER(DATA_BLOB), ctypes.c_void_p,
                             ctypes.c_void_p, ctypes.c_uint32,
                             ctypes.POINTER(DATA_BLOB)]
        function.restype = ctypes.c_int
        ok = function(ctypes.byref(source), None, None,
                      None, None, flags, ctypes.byref(target))
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(target.pbData, target.cbData)
    finally:
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree.restype = ctypes.c_void_p
        kernel32.LocalFree(ctypes.cast(target.pbData, ctypes.c_void_p))


def dpapi_protect_text(value: str) -> str:
    encrypted = _dpapi_transform(value.encode("utf-8"), protect=True)
    return base64.b64encode(encrypted).decode("ascii")


def dpapi_unprotect_text(value: str) -> str:
    encrypted = base64.b64decode(value.encode("ascii"), validate=True)
    return _dpapi_transform(encrypted, protect=False).decode("utf-8")


def reyohoho_quality_names(playlist: str) -> list[str]:
    """Extract Streamlink-style quality names from an HLS master playlist."""
    qualities: list[str] = []
    lines = playlist.splitlines()
    for line in lines:
        if not line.startswith("#EXT-X-STREAM-INF:"):
            continue
        resolution = re.search(r"RESOLUTION=(\d+)x(\d+)", line)
        if not resolution:
            continue
        height = int(resolution.group(2))
        fps_match = re.search(r"FRAME-RATE=([\d.]+)", line)
        fps = float(fps_match.group(1)) if fps_match else 0.0
        quality = f"{height}p{int(round(fps))}" if fps >= 50 else f"{height}p"
        if quality not in qualities:
            qualities.append(quality)
    return sorted(qualities, key=lambda x: (int(re.search(r"(\d+)", x).group(1)), "60" in x), reverse=True)


def resolve_requested_quality(requested: str, available: list[str]) -> str:
    """Resolve a requested resolution cap to an actual Streamlink variant.

    Prefer an exact name. Otherwise use the same height (matching FPS when
    possible), then the highest available height below the requested cap.
    Never silently replace a constrained selection with ``best``.
    """
    requested = str(requested or "best").strip()
    variants = [str(item).strip() for item in (available or []) if str(item).strip()]
    if requested.lower() == "worst":
        # The UI no longer offers "worst"; migrate legacy saved choices to best.
        requested = "best"
    if requested.lower() == "best" or not variants:
        return requested
    if requested in variants:
        return requested

    request_match = re.fullmatch(r"(\d{2,4})(?:p(\d{2,3})?)?", requested, re.IGNORECASE)
    parsed: list[tuple[str, int, int]] = []
    for variant in variants:
        match = re.fullmatch(r"(\d{2,4})(?:p(\d{2,3})?)?", variant, re.IGNORECASE)
        if match:
            parsed.append((variant, int(match.group(1)), int(match.group(2) or 0)))
    if not request_match or not parsed:
        # Unknown/platform-specific labels are passed through to Streamlink.
        return requested

    wanted_height = int(request_match.group(1))
    wanted_fps = int(request_match.group(2) or 0)
    same_height = [item for item in parsed if item[1] == wanted_height]
    if same_height:
        if wanted_fps:
            matching_fps = [item for item in same_height if item[2] == wanted_fps]
            if matching_fps:
                return matching_fps[0][0]
        else:
            no_fps_suffix = [item for item in same_height if item[2] == 0]
            if no_fps_suffix:
                return no_fps_suffix[0][0]
        return max(same_height, key=lambda item: item[2])[0]

    lower_or_equal = [item for item in parsed if item[1] <= wanted_height]
    if lower_or_equal:
        best_lower_height = max(item[1] for item in lower_or_equal)
        same_lower_height = [item for item in lower_or_equal if item[1] == best_lower_height]
        return max(same_lower_height, key=lambda item: item[2])[0]

    available_text = ", ".join(variants)
    raise ValueError(
        f"Requested quality {requested} is not available, and no variant at or below "
        f"that resolution exists. Available qualities: {available_text}."
    )


REYOHOHO_PROXIES = ("proxy5", "proxy4", "proxy7", "proxy6")
REYOHOHO_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"


def describe_network_error(error: BaseException) -> str:
    """Return a useful, token-safe explanation for a network exception."""
    reason = getattr(error, "reason", error)

    if isinstance(reason, ssl.SSLCertVerificationError):
        return "TLS certificate verification failed"
    if isinstance(reason, ssl.SSLError):
        return "TLS handshake failed"
    if isinstance(reason, socket.gaierror):
        return "DNS lookup failed"
    if isinstance(reason, (TimeoutError, socket.timeout)):
        return "Connection timed out"
    if isinstance(reason, ConnectionRefusedError):
        return "Connection refused"
    if isinstance(reason, ConnectionResetError):
        return "Connection reset by peer"
    if isinstance(reason, OSError):
        if reason.errno is not None:
            return f"Network error (OS error {reason.errno})"
        return "Network error (OS-level failure)"
    if isinstance(reason, str):
        lowered = reason.lower()
        if "certificate" in lowered or "cert verify" in lowered:
            return "TLS certificate verification failed"
        if "timed out" in lowered or "timeout" in lowered:
            return "Connection timed out"
        if "name or service not known" in lowered or "getaddrinfo failed" in lowered:
            return "DNS lookup failed"
        if "connection refused" in lowered:
            return "Connection refused"
        if "connection reset" in lowered:
            return "Connection reset by peer"
    return f"Network connection failed ({type(reason).__name__})"


class ReYohohoConnectionError(ValueError):
    def __init__(self, message: str, attempts: list[dict[str, Any]]):
        super().__init__(message)
        self.attempts = [dict(item) for item in attempts]


PLATFORM_LABELS = {"kick": "Kick", "twitch": "Twitch", "wtv": "W.TV", "vk": "VK Video Live"}
WTV_API_BASE = "https://streams-search-service.w.tv/api/v1"
WTV_USER_AGENT = ("Mozilla/5.0 (Linux; Android 14; Pixel 8 Pro) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.6367.82 Mobile Safari/537.36")
WTV_HEADERS = {
    "User-Agent": WTV_USER_AGENT,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://w.tv/",
    "Origin": "https://w.tv",
}
VK_API_BASE = "https://api.live.vkvideo.ru/v1"
VK_USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                 "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
VK_HEADERS = {
    "User-Agent": VK_USER_AGENT,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
    "Origin": "https://live.vkvideo.ru",
}
KICK_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Origin": "https://kick.com",
    "Referer": "https://kick.com/",
}
AVATAR_FIELDS = {
    "avatar_url", "avatarurl", "avatar", "profile_image_url", "profileimageurl",
    "profile_image", "profileimage", "profile_pic", "profilepic",
    "profile_picture", "profilepicture", "channel_avatar_url", "channelavatarurl",
    "picture_url", "pictureurl",
}

def extract_avatar_url(*sources: Any) -> str:
    """Find a public profile image URL in platform API responses."""
    pending = list(sources)
    visited = 0
    while pending and visited < 1200:
        value = pending.pop()
        visited += 1
        if isinstance(value, dict):
            for key, candidate in value.items():
                normalized = re.sub(r"[^a-z0-9_]", "", str(key).lower())
                if normalized in AVATAR_FIELDS:
                    if isinstance(candidate, str):
                        candidate = candidate.strip()
                        try:
                            parsed = urllib.parse.urlsplit(candidate)
                        except ValueError:
                            parsed = None
                        if (parsed and parsed.scheme == "https" and parsed.hostname
                                and not parsed.username and not parsed.password and len(candidate) <= 2048):
                            return candidate
                    elif isinstance(candidate, (dict, list)):
                        pending.append(candidate)
                elif isinstance(candidate, (dict, list)):
                    pending.append(candidate)
        elif isinstance(value, list):
            pending.extend(value[:200])
    return ""


def normalize_platform(value: str | None) -> str:
    platform = (value or "kick").strip().lower()
    if platform not in PLATFORM_LABELS:
        raise ValueError("Platform must be Kick, Twitch, W.TV or VK Video Live.")
    return platform


def safe_channel_name(value: str, platform: str = "kick") -> str:
    platform = normalize_platform(platform)
    value = (value or "").strip()
    hosts = {
        "kick": r"(?:www\.)?kick\.com",
        "twitch": r"(?:www\.)?twitch\.tv",
        "wtv": r"(?:www\.)?w\.tv",
        "vk": r"(?:www\.)?live\.vkvideo\.ru",
    }
    value = re.sub(rf"^https?://{hosts[platform]}/", "", value, flags=re.I)
    value = value.strip("/ ").split("/")[0].split("?")[0]
    if platform == "twitch" and value.startswith("@"):
        value = value[1:]
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,60}", value):
        host = {"kick": "kick.com", "twitch": "twitch.tv", "wtv": "w.tv", "vk": "live.vkvideo.ru"}[platform]
        raise ValueError(f"Enter a channel name {PLATFORM_LABELS[platform]} or a URL like https://{host}/channel.")
    return value.lower()


def safe_archive_folder_title(value: str, fallback: str = "Stream") -> str:
    """Return a readable stream title that is safe as a Windows folder component."""
    title = str(value or "").strip() or str(fallback or "Stream").strip() or "Stream"
    # Windows forbids these characters in path components, along with control chars.
    title = re.sub(r'[\x00-\x1f<>:"/\\|?*]+', " ", title)
    title = re.sub(r"\s+", " ", title).strip(" .")
    # Keep the complete path comfortably below the traditional MAX_PATH limit.
    title = title[:110].rstrip(" .")
    return title or "Stream"


def channel_ref(platform: str, name: str) -> str:
    return f"{normalize_platform(platform)}:{safe_channel_name(name, platform)}"


def parse_channel_ref(value: str) -> tuple[str, str, str]:
    raw = urllib.parse.unquote((value or "").strip())
    if ":" in raw:
        platform, name = raw.split(":", 1)
    else:
        # Backwards compatibility with v1.1 API paths and existing Kick rows.
        platform, name = "kick", raw
    platform = normalize_platform(platform)
    name = safe_channel_name(name, platform)
    return platform, name, channel_ref(platform, name)


def channel_url(platform: str, name: str) -> str:
    host = {"kick": "kick.com", "twitch": "twitch.tv", "wtv": "w.tv", "vk": "live.vkvideo.ru"}[normalize_platform(platform)]
    return f"https://{host}/{name}"

def pretty_size(value: int) -> str:
    size = float(max(0, value))
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{size:.1f} TiB"


def pretty_archive_video_size(value: int) -> str:
    """Format the archive-card video-size metric with stable two-decimal precision."""
    size = float(max(0, value))
    if size < 1024:
        return f"{int(size)} B"
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        size /= 1024
        if size < 1024 or unit == "TiB":
            return f"{size:.2f} {unit}"
    return f"{size:.2f} TiB"


def load_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return default


def atomic_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)


def discover_executable(name: str, fallback: Path | None = None) -> str:
    found = shutil.which(name)
    if found:
        return str(Path(found))
    if fallback and fallback.is_file():
        return str(fallback)
    return ""


def repair_executable_paths(config: dict[str, Any]) -> bool:
    """Repair blank or foreign-machine executable paths using local discovery.

    Config files travel with user data, so never trust a packaged or copied path
    from another OS. Preserve every valid user-selected executable path.
    """
    specifications = (
        ("streamlink_path", "streamlink", DEFAULT_STREAMLINK),
        ("chat_downloader_path", "chat_downloader", DEFAULT_CHAT),
        ("chrome_path", "chrome", DEFAULT_CHROME),
        ("ffmpeg_path", "ffmpeg", DEFAULT_FFMPEG),
        ("ffprobe_path", "ffprobe", DEFAULT_FFPROBE),
    )
    changed = False
    for key, executable, fallback in specifications:
        configured = str(config.get(key) or "").strip()
        if configured and Path(configured).expanduser().is_file():
            continue
        # Repair blank values and obvious paths copied from the other OS only.
        # Preserve a missing custom path so a temporarily disconnected drive or
        # a non-standard installation is not silently forgotten.
        foreign_path = (
            os.name == "nt" and configured.startswith("/") and not configured.startswith("//")
        ) or (
            os.name != "nt" and bool(re.match(r"^[A-Za-z]:[\\/]", configured))
        )
        if configured and not foreign_path:
            continue
        discovered = discover_executable(executable, fallback)
        if configured != discovered:
            config[key] = discovered
            changed = True
    return changed


def default_config() -> dict[str, Any]:
    return {
        "version": 2,
        "archive_root": str(DEFAULT_ROOT),
        "streamlink_path": discover_executable("streamlink", DEFAULT_STREAMLINK),
        "chat_downloader_path": str(DEFAULT_CHAT) if DEFAULT_CHAT.is_file() else "",
        "chrome_path": str(DEFAULT_CHROME) if DEFAULT_CHROME.is_file() else "",
        "ffmpeg_path": discover_executable("ffmpeg", DEFAULT_FFMPEG),
        "ffprobe_path": discover_executable("ffprobe", DEFAULT_FFPROBE),
        "poll_seconds": 45,
        "probe_timeout": 55,
        "max_parallel_recordings": 2,
        "max_parallel_checks": 3,
        "default_quality": "best",
        "message_groups": "messages,subscriptions,moderation,pins,hosts",
        "auto_remux_mp4": True,
        "reyohoho_enabled": False,
        "reyohoho_proxy": "proxy5",
        "reyohoho_consent": False,
        "reyohoho_token_protected": "",
        "monitoring_enabled": False,
        # Seed the channel the user has already tested; automatic recording is deliberately off.
        "channels": [
            {"platform": "kick", "name": "grpzdc", "quality": "1080p60", "enabled": True, "auto_record": False}
        ],
    }


class Manager:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.scan_event = threading.Event()
        # Separate targeted checks (for example, enabling Auto on one row)
        # from explicit full scans and the regular monitoring poll.
        self.pending_channel_checks: set[str] = set()
        self.scan_all_requested = False
        self.config = default_config()
        saved = load_json(CONFIG_PATH, {})
        if isinstance(saved, dict):
            self.config.update(saved)
        # Recover empty or foreign-OS executable paths without replacing valid custom paths.
        repair_executable_paths(self.config)
        # Move only the former built-in default to E:\Stream. Any path the user
        # explicitly selected is preserved unchanged.
        saved_archive_root = str(saved.get("archive_root") or "").strip() if isinstance(saved, dict) else ""
        old_default_key = os.path.normcase(os.path.normpath(str(LEGACY_DEFAULT_ROOT)))
        saved_root_key = os.path.normcase(os.path.normpath(saved_archive_root)) if saved_archive_root else ""
        if not saved_archive_root or saved_root_key == old_default_key:
            self.config["archive_root"] = str(DEFAULT_ROOT)
        self.config.setdefault("channels", [])
        self.config["version"] = 2
        # Migrate v1.1 channel rows to explicit platform identities. Existing
        # rows without a platform are Kick channels and keep their old archives.
        for row in self.config.get("channels", []):
            row["platform"] = normalize_platform(row.get("platform", "kick"))
            row["name"] = safe_channel_name(row.get("name", ""), row["platform"])
        # A checked Auto box is an explicit persistent opt-in. Older v1.0
        # configs could have Auto checked while the channel was disabled, so
        # migrate those rows to enabled before deciding whether to resume.
        for row in self.config.get("channels", []):
            if row.get("auto_record"):
                row["enabled"] = True
        # Monitoring is independent from Auto: every configured channel stays
        # monitored, while confirmed live channels use a slower polling interval.
        # Auto controls recording only.
        for row in self.config.get("channels", []):
            row["enabled"] = True
        self.config["monitoring_enabled"] = True
        self.runtime: dict[str, dict[str, Any]] = {}
        self.recordings: dict[str, dict[str, Any]] = {}
        self.logs: dict[str, list[str]] = {}
        self._archive_cache_time = 0.0
        self._archive_cache: list[dict[str, Any]] = []
        self._avatar_cache: dict[str, tuple[float, str]] = {}
        # Live DVR thumbnails are decoded from individual HLS byte-range segments.
        # Keep a small LRU of all frames from recently visited segments so pointer
        # movement within a segment never starts another FFmpeg process.
        self._live_thumbnail_cache: OrderedDict[tuple[str, int, int], tuple[bytes, ...]] = OrderedDict()
        self._live_thumbnail_inflight: dict[tuple[str, int, int], threading.Event] = {}
        self._live_thumbnail_cache_lock = threading.Lock()
        self._live_thumbnail_decode_lock = threading.Lock()
        self._reyohoho_cache: dict[str, tuple[float, bytes, str, list[str], list[dict[str, Any]]]] = {}
        self._reyohoho_url_map: dict[str, tuple[str, str, str, float]] = {}
        self._reyohoho_last_test: dict[str, Any] | None = None
        self._streamlink_help_cache: tuple[str, str] | None = None
        # Storyboard jobs are deliberately serialized: one FFmpeg process at a time
        # keeps thumbnail generation from competing aggressively with live recording.
        self._storyboard_queue: queue.Queue[tuple[str, str]] = queue.Queue()
        self._storyboard_queued: set[str] = set()
        self._storyboard_status: dict[str, dict[str, Any]] = {}
        self._storyboard_cancel_requested: set[str] = set()
        self._storyboard_processes: dict[str, subprocess.Popen] = {}
        self.storyboard_thread = threading.Thread(
            target=self._storyboard_worker, name="StoryboardGenerator", daemon=True
        )
        self.storyboard_thread.start()
        self.monitor_thread = threading.Thread(target=self._monitor_loop, name="StreamMonitor", daemon=True)
        self._ensure_runtime()
        self._save_config()
        if self.config["monitoring_enabled"]:
            self.scan_all_requested = True
            self.scan_event.set()  # First scan immediately after application startup.
        self.monitor_thread.start()
        self.avatar_thread = threading.Thread(
            target=self._warm_channel_avatars, name="ChannelAvatarWarmup", daemon=True
        )
        self.avatar_thread.start()
        self.recovery_thread = threading.Thread(
            target=self._recover_interrupted_archives, name="ArchiveCrashRecovery", daemon=True
        )
        self.recovery_thread.start()

    def _warm_channel_avatar(self, platform: str, channel: str) -> None:
        """Fetch one profile image in the background without delaying UI actions."""
        try:
            avatar = self._cached_channel_avatar(platform, channel)
        except Exception:
            avatar = ""
        if not avatar:
            return
        ref = channel_ref(platform, channel)
        with self.lock:
            still_present = any(
                normalize_platform(row.get("platform", "kick")) == platform
                and row.get("name") == channel
                for row in self.config.get("channels", [])
            )
            if still_present:
                self.runtime.setdefault(ref, {}).update({"avatar_url": avatar})

    def _warm_channel_avatars(self) -> None:
        """Populate streamer pictures even when monitoring is switched off."""
        with self.lock:
            rows = [(normalize_platform(row.get("platform", "kick")), str(row.get("name") or ""))
                    for row in self.config.get("channels", []) if row.get("name")]
        if not rows:
            return
        with ThreadPoolExecutor(max_workers=min(4, len(rows))) as pool:
            futures = {pool.submit(self._warm_channel_avatar, platform, channel): (platform, channel)
                       for platform, channel in rows}
            for future in as_completed(futures):
                try:
                    future.result()
                except Exception:
                    pass

    def _ensure_runtime(self) -> None:
        for item in self.config.get("channels", []):
            name = item.get("name", "")
            platform = normalize_platform(item.get("platform", "kick"))
            if name:
                ref = channel_ref(platform, name)
                self.runtime.setdefault(ref, {
                    "status": "idle", "is_live": False, "last_checked": None,
                    "last_error": "", "title": "", "category": "", "qualities": [],
                    "next_check": None, "next_check_monotonic": None,
                })

    def _save_config(self) -> None:
        atomic_json(CONFIG_PATH, self.config)

    def _add_log(self, channel: str, message: str) -> None:
        stamp = datetime.now().astimezone().strftime("%H:%M:%S")
        with self.lock:
            entries = self.logs.setdefault(channel, [])
            entries.append(f"[{stamp}] {message}")
            del entries[:-250]

    def _reyohoho_token(self) -> str:
        protected = str(self.config.get("reyohoho_token_protected") or "")
        if not protected:
            raise ValueError("Twitch auth-token is not saved. Add it in ReYohoho settings.")
        try:
            token = dpapi_unprotect_text(protected)
        except Exception:
            raise ValueError("Could not decrypt the saved Twitch token. Enter it again in settings.") from None
        if not re.fullmatch(r"[A-Za-z0-9._-]{20,200}", token):
            raise ValueError("The saved Twitch token has an unsupported format. Enter it again.")
        return token

    def _reyohoho_proxy_order(self) -> list[str]:
        preferred = str(self.config.get("reyohoho_proxy") or "proxy5").lower()
        if preferred not in REYOHOHO_PROXIES:
            preferred = "proxy5"
        return [preferred] + [item for item in REYOHOHO_PROXIES if item != preferred]

    def _fetch_reyohoho_usher(self, channel: str, target_url: str,
                              preferred_proxy: str | None = None) -> tuple[str, str, list[dict[str, Any]]]:
        """Fetch one usher URL through ReYohoho and return safe proxy diagnostics."""
        parsed = urllib.parse.urlsplit(target_url)
        if parsed.scheme != "https" or parsed.hostname != "usher.ttvnw.net":
            raise ValueError("Only HTTPS requests to usher.ttvnw.net are allowed.")
        token = self._reyohoho_token()
        if preferred_proxy in REYOHOHO_PROXIES:
            proxy_order = [preferred_proxy] + [x for x in self._reyohoho_proxy_order() if x != preferred_proxy]
        else:
            proxy_order = self._reyohoho_proxy_order()
        attempts: list[dict[str, Any]] = []
        last_reason = "no response from proxy"
        for proxy in proxy_order:
            request_url = f"https://{proxy}.rte.net.ru/{target_url}"
            separator = "&" if "?" in request_url else "?"
            request_url += separator + "auth=" + urllib.parse.quote(token, safe="")
            request = urllib.request.Request(
                request_url,
                headers={"User-Agent": REYOHOHO_USER_AGENT,
                         "Accept": "application/vnd.apple.mpegurl,application/x-mpegURL,*/*",
                         "Accept-Encoding": "identity"},
                method="GET",
            )
            try:
                with urllib.request.urlopen(request, timeout=max(4, min(int(self.config.get("reyohoho_timeout", 10)), 20))) as response:
                    raw = response.read(4 * 1024 * 1024 + 1)
                    status = getattr(response, "status", 200)
                if status < 200 or status >= 300:
                    last_reason = f"HTTP {status}"
                    attempts.append({"proxy": proxy, "ok": False, "reason": last_reason})
                    continue
                if len(raw) > 4 * 1024 * 1024:
                    last_reason = "response is too large"
                    attempts.append({"proxy": proxy, "ok": False, "reason": last_reason})
                    continue
                text = raw.decode("utf-8-sig", errors="replace")
                if not text.lstrip().startswith("#EXTM3U"):
                    last_reason = "response is not an HLS playlist"
                    attempts.append({"proxy": proxy, "ok": False, "reason": last_reason})
                    continue
                attempts.append({"proxy": proxy, "ok": True, "reason": ""})
                return text, proxy, attempts
            except urllib.error.HTTPError as exc:
                last_reason = f"HTTP {exc.code}"
                attempts.append({"proxy": proxy, "ok": False, "reason": last_reason})
            except Exception as exc:
                # Do not expose exception strings: urllib errors may contain the auth-bearing URL.
                last_reason = describe_network_error(exc)
                attempts.append({"proxy": proxy, "ok": False, "reason": last_reason})
        details = "; ".join(f"{item['proxy']}: {item['reason']}" for item in attempts)
        suffix = f" Attempts: {details}" if details else ""
        raise ReYohohoConnectionError(f"ReYohoho could not retrieve HLS through available servers ({last_reason}).{suffix}", attempts)

    def _rewrite_reyohoho_playlist(self, channel: str, target_url: str,
                                   playlist: str, proxy: str) -> bytes:
        if not playlist.lstrip("\ufeff\r\n \t").startswith("#EXTM3U"):
            raise ValueError("ReYohoho returned a response that is not an HLS playlist.")

        def rewrite_target(uri: str) -> str:
            absolute = urllib.parse.urljoin(target_url, uri)
            parsed = urllib.parse.urlsplit(absolute)
            if parsed.scheme == "https" and parsed.hostname == "usher.ttvnw.net":
                opaque_id = uuid.uuid4().hex
                with self.lock:
                    now = time.monotonic()
                    stale = [key for key, value in self._reyohoho_url_map.items() if now - value[3] > 7200]
                    for key in stale:
                        self._reyohoho_url_map.pop(key, None)
                    self._reyohoho_url_map[opaque_id] = (channel, absolute, proxy, now)
                port = int(os.environ.get("KICK_ARCHIVE_PORT", "8765"))
                return f"http://127.0.0.1:{port}/_internal/reyohoho/manifest/{opaque_id}.m3u8"
            return absolute

        rewritten: list[str] = []
        for raw_line in playlist.splitlines():
            line = raw_line.strip()
            if not line:
                rewritten.append(raw_line)
            elif line.startswith("#"):
                line = re.sub(r'URI="([^"]+)"',
                              lambda match: f'URI="{rewrite_target(match.group(1))}"', line)
                rewritten.append(line)
            else:
                rewritten.append(rewrite_target(line))
        return ("\n".join(rewritten) + "\n").encode("utf-8")

    def get_reyohoho_master(self, channel: str, force: bool = False) -> tuple[bytes, str, list[str], list[dict[str, Any]]]:
        """Fetch/cache ReYohoho master; Streamlink only sees local opaque playlist URLs."""
        channel = safe_channel_name(channel, "twitch")
        with self.lock:
            cached = self._reyohoho_cache.get(channel)
            consent = bool(self.config.get("reyohoho_consent"))
        if not consent:
            raise ValueError("The warning about sending the Twitch token to the ReYohoho server was not acknowledged.")
        if not force and cached and time.monotonic() - cached[0] < 20:
            return cached[1], cached[2], list(cached[3]), [dict(item) for item in cached[4]]

        # Match the current Streamlink Twitch Usher request: advertise modern
        # codecs so enhanced broadcasts can expose their highest-quality renditions.
        # A fresh p value prevents intermediary caches from reusing an old playlist.
        usher_params = {
            "platform": "web",
            "p": str(random.randint(1_000_000, 9_999_999)),
            "allow_source": "true",
            "allow_audio_only": "true",
            "playlist_include_framerate": "true",
            "multigroup_video": "true",
            "supported_codecs": "h264,h265",
        }
        target_url = (f"https://usher.ttvnw.net/api/v2/channel/hls/{channel}.m3u8?"
                      f"{urllib.parse.urlencode(usher_params)}")
        text, proxy, attempts = self._fetch_reyohoho_usher(channel, target_url)
        qualities = reyohoho_quality_names(text)
        if not qualities:
            raise ValueError("No quality variants were found in the ReYohoho HLS master playlist.")
        rewritten = self._rewrite_reyohoho_playlist(channel, target_url, text, proxy)
        with self.lock:
            self._reyohoho_cache[channel] = (time.monotonic(), rewritten, proxy, qualities, attempts)
        return rewritten, proxy, qualities, [dict(item) for item in attempts]

    def get_reyohoho_manifest(self, opaque_id: str) -> bytes:
        if not re.fullmatch(r"[a-f0-9]{32}", opaque_id):
            raise ValueError("Invalid HLS manifest identifier.")
        with self.lock:
            mapping = self._reyohoho_url_map.get(opaque_id)
            enabled = bool(self.config.get("reyohoho_enabled"))
            if mapping:
                self._reyohoho_url_map[opaque_id] = (mapping[0], mapping[1], mapping[2], time.monotonic())
        if not enabled:
            raise ValueError("ReYohoho integration is disabled.")
        if not mapping:
            raise ValueError("The HLS manifest URL has expired. Request the master playlist again.")
        channel, target_url, preferred_proxy, _ = mapping
        text, proxy, _attempts = self._fetch_reyohoho_usher(channel, target_url, preferred_proxy)
        return self._rewrite_reyohoho_playlist(channel, target_url, text, proxy)

    def test_reyohoho(self) -> dict[str, Any]:
        """Check the selected ReYohoho host without depending on a live Twitch channel."""
        with self.lock:
            selected_proxy = str(self.config.get("reyohoho_proxy") or "proxy5").lower()
            timeout = max(4, min(int(self.config.get("reyohoho_timeout", 10)), 20))

        request = urllib.request.Request(
            f"https://{selected_proxy}.rte.net.ru/",
            headers={"User-Agent": REYOHOHO_USER_AGENT, "Accept": "*/*"},
            method="GET",
        )
        try:
            try:
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    status = int(getattr(response, "status", 200))
                    response.read(1024)
            except urllib.error.HTTPError as exc:
                # Even 403/404/405 proves DNS, TCP and TLS reached the host;
                # the root path itself is not expected to be an HLS endpoint.
                status = int(exc.code)
            result = {
                "ok": True,
                "reachable": True,
                "selected_proxy": selected_proxy,
                "http_status": status,
                "attempts": [{"proxy": selected_proxy, "ok": True,
                              "reason": f"HTTP {status} response; host is reachable"}],
                "message": "The selected ReYohoho host is reachable. Twitch HLS and quality are checked when recording starts.",
            }
        except Exception as exc:
            reason = describe_network_error(exc)
            result = {
                "ok": False,
                "reachable": False,
                "selected_proxy": selected_proxy,
                "http_status": None,
                "attempts": [{"proxy": selected_proxy, "ok": False, "reason": reason}],
                "error": reason,
                "message": "The selected ReYohoho host could not be reached.",
            }
        with self.lock:
            self._reyohoho_last_test = dict(result)
        return result

    def local_reyohoho_url(self, channel: str) -> str:
        port = int(os.environ.get("KICK_ARCHIVE_PORT", "8765"))
        return f"http://127.0.0.1:{port}/_internal/reyohoho/{safe_channel_name(channel, 'twitch')}.m3u8"

    def _wtv_request_json(self, path: str) -> dict[str, Any]:
        """Fetch public W.TV channel metadata. Do not log request URLs or response secrets."""
        url = WTV_API_BASE + path
        request = urllib.request.Request(url, headers=WTV_HEADERS, method="GET")
        try:
            with urllib.request.urlopen(request, timeout=18) as response:
                raw = response.read(3 * 1024 * 1024 + 1)
                status = getattr(response, "status", 200)
        except urllib.error.HTTPError as exc:
            raise ValueError(f"W.TV API returned HTTP {exc.code}.") from None
        except Exception as exc:
            raise ValueError(f"Could not connect to the W.TV API ({type(exc).__name__}).") from None
        if status < 200 or status >= 300:
            raise ValueError(f"W.TV API returned HTTP {status}.")
        if len(raw) > 3 * 1024 * 1024:
            raise ValueError("W.TV API returned a response that is too large.")
        try:
            data = json.loads(raw.decode("utf-8-sig", errors="replace"))
        except json.JSONDecodeError:
            raise ValueError("W.TV API returned invalid JSON.") from None
        if not isinstance(data, dict):
            raise ValueError("W.TV API returned an unexpected data format.")
        return data

    def _wtv_fetch_channel(self, channel: str) -> dict[str, Any]:
        """Resolve a W.TV profile into live metadata and an AWS IVS HLS playback URL."""
        channel = safe_channel_name(channel, "wtv")
        data = self._wtv_request_json("/search?text=" + urllib.parse.quote(channel, safe=""))
        channels = data.get("channels") or (data.get("data") or {}).get("channels") or []
        if not isinstance(channels, list):
            channels = []
        selected = next((item for item in channels if isinstance(item, dict)
                         and str(item.get("name") or "").casefold() == channel.casefold()), None)
        if not selected:
            raise ValueError(f"W.TV channel «{channel}» was not found in the platform search.")

        channel_id = selected.get("channelId") or selected.get("id") or selected.get("channel_id")
        detail = selected
        live_stream = selected.get("liveStream") or selected.get("live_stream") or {}
        if not isinstance(live_stream, dict):
            live_stream = {}
        playback_url = str(live_stream.get("playbackUrl") or live_stream.get("playback_url") or "").strip()

        if channel_id and not playback_url:
            details = self._wtv_request_json(
                f"/channels/{urllib.parse.quote(str(channel_id), safe='')}?user_lang=en&platform=web"
            )
            detail = details.get("channel") if isinstance(details.get("channel"), dict) else selected
            candidate = detail.get("liveStream") or detail.get("live_stream") or {}
            if isinstance(candidate, dict):
                live_stream = candidate
                playback_url = str(candidate.get("playbackUrl") or candidate.get("playback_url") or "").strip()

        state = str(live_stream.get("state") or live_stream.get("status") or "").lower()
        is_live = bool(selected.get("live") or detail.get("live") or playback_url or state in {"started", "live"})
        title = str(live_stream.get("title") or "").strip()
        category_value = live_stream.get("category") or live_stream.get("game") or ""
        if isinstance(category_value, dict):
            category_value = category_value.get("name") or category_value.get("title") or ""
        author = str(detail.get("name") or selected.get("name") or channel).strip()

        if is_live and not playback_url:
            raise ValueError(f"W.TV reports that {channel} is live, but playbackUrl is missing.")
        if playback_url:
            parsed = urllib.parse.urlsplit(playback_url)
            if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
                raise ValueError("W.TV returned an unsafe HLS stream URL.")

        return {
            "channel_id": str(channel_id or ""),
            "name": author,
            "is_live": is_live,
            "playback_url": playback_url,
            "title": title or (f"{author} — LIVE" if is_live else ""),
            "category": str(category_value or ""),
            "author": author,
            "avatar_url": extract_avatar_url(detail, selected),
            "viewers": live_stream.get("viewers") or 0,
            "thumbnail": live_stream.get("thumbnailUrl") or live_stream.get("thumbnail_url") or "",
        }

    def _wtv_hls_qualities(self, playback_url: str) -> list[str]:
        if not playback_url:
            return []
        request = urllib.request.Request(
            playback_url,
            headers={**WTV_HEADERS, "Accept": "application/vnd.apple.mpegurl,application/x-mpegURL,*/*"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(request, timeout=12) as response:
                raw = response.read(2 * 1024 * 1024 + 1)
            if len(raw) > 2 * 1024 * 1024:
                return []
            text = raw.decode("utf-8-sig", errors="replace")
            return reyohoho_quality_names(text) if text.lstrip().startswith("#EXTM3U") else []
        except Exception:
            return []

    def _probe_wtv(self, channel: str) -> dict[str, Any]:
        try:
            info = self._wtv_fetch_channel(channel)
            if not info["is_live"]:
                return {"status": "offline", "qualities": [], "title": "", "category": "",
                        "author": info["author"], "avatar_url": info.get("avatar_url", ""), "error": ""}
            qualities = self._wtv_hls_qualities(info["playback_url"])
            if not qualities:
                # Streamlink still gets the HLS URL during recording and can resolve its variants.
                qualities = ["best"]
            return {"status": "live", "qualities": qualities, "title": info["title"],
                    "category": info["category"], "author": info["author"],
                    "avatar_url": info.get("avatar_url", ""), "error": ""}
        except Exception as exc:
            return {"status": "error", "qualities": [], "title": "", "category": "",
                    "author": channel, "avatar_url": "", "error": str(exc)}

    def _vk_request_json(self, path: str, channel: str, timeout: int = 18) -> dict[str, Any]:
        """Fetch the public VK Video Live API used by Streamlink's vkvideolive plugin."""
        referer = channel_url("vk", channel)
        request = urllib.request.Request(
            VK_API_BASE + path,
            headers={**VK_HEADERS, "Referer": referer},
            method="GET",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read(3 * 1024 * 1024 + 1)
                status = getattr(response, "status", 200)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return {"_http_status": 404}
            raise ValueError(f"VK Video Live API returned HTTP {exc.code}.") from None
        except Exception as exc:
            raise ValueError(f"Could not connect to VK Video Live API ({type(exc).__name__}).") from None
        if status < 200 or status >= 300:
            raise ValueError(f"VK Video Live API returned HTTP {status}.")
        if len(raw) > 3 * 1024 * 1024:
            raise ValueError("VK Video Live API returned a response that is too large.")
        try:
            data = json.loads(raw.decode("utf-8-sig", errors="replace"))
        except json.JSONDecodeError:
            raise ValueError("VK Video Live API returned invalid JSON.") from None
        if not isinstance(data, dict):
            raise ValueError("VK Video Live API returned an unexpected response format.")
        if data.get("error_description"):
            raise ValueError(str(data.get("error_description"))[:300])
        if data.get("error") and not data.get("data"):
            raise ValueError(str(data.get("error"))[:300])
        return data

    def _vk_fetch_channel(self, channel: str) -> dict[str, Any]:
        """Resolve public channel metadata and the live HLS URL without browser login."""
        channel = safe_channel_name(channel, "vk")
        path = f"/blog/{urllib.parse.quote(channel, safe='')}/public_video_stream"
        data = self._vk_request_json(path, channel)
        if data.get("_http_status") == 404:
            return {"is_live": False, "title": "", "category": "", "author": channel,
                    "hls_url": "", "qualities": [], "video_id": ""}
        entries = data.get("data") or []
        if not isinstance(entries, list):
            entries = []
        title = str(data.get("title") or "").strip()
        category = data.get("category") or {}
        if isinstance(category, dict):
            category = str(category.get("title") or "").strip()
        else:
            category = str(category or "").strip()
        first = next((item for item in entries if isinstance(item, dict)), {})
        player_urls = first.get("playerUrls") or []
        if not isinstance(player_urls, list):
            player_urls = []
        candidates = {}
        for item in player_urls:
            if isinstance(item, dict):
                kind = str(item.get("type") or "").strip().lower()
                stream_url = str(item.get("url") or "").strip()
                if kind and stream_url:
                    candidates[kind] = stream_url
        # Prefer the source type used by the current Streamlink plugin. The
        # playback/ondemand aliases are accepted for API rollouts/fallbacks.
        source_type = "live_hls" if candidates.get("live_hls") else (
            "live_playback_hls" if candidates.get("live_playback_hls") else
            "live_ondemand_hls" if candidates.get("live_ondemand_hls") else
            "live_dash" if candidates.get("live_dash") else
            "live_playback_dash" if candidates.get("live_playback_dash") else
            "live_ondemand_dash" if candidates.get("live_ondemand_dash") else "")
        source_url = candidates.get(source_type, "") if source_type else ""
        if first and not source_url:
            raise ValueError("VK Video Live reports an active stream, but returned no supported HLS/DASH source URL.")
        if source_url:
            parsed = urllib.parse.urlsplit(source_url)
            if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
                raise ValueError("VK Video Live returned an unsafe media URL.")
        # The public stream endpoint does not always return author display-name.
        author = channel
        return {"is_live": bool(first), "title": title, "category": category,
                "author": author, "avatar_url": extract_avatar_url(data),
                "hls_url": source_url, "source_type": source_type,
                "qualities": list(candidates), "video_id": str(first.get("vid") or "")}

    def _vk_hls_qualities(self, hls_url: str, channel: str) -> list[str]:
        if not hls_url:
            return []
        request = urllib.request.Request(
            hls_url,
            headers={**VK_HEADERS, "Referer": channel_url("vk", channel),
                     "Accept": "application/vnd.apple.mpegurl,application/x-mpegURL,*/*"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(request, timeout=12) as response:
                raw = response.read(2 * 1024 * 1024 + 1)
            if len(raw) > 2 * 1024 * 1024:
                return []
            text = raw.decode("utf-8-sig", errors="replace")
            return reyohoho_quality_names(text) if text.lstrip().startswith("#EXTM3U") else []
        except Exception:
            return []

    def _probe_vk(self, channel: str) -> dict[str, Any]:
        try:
            info = self._vk_fetch_channel(channel)
            if not info["is_live"]:
                return {"status": "offline", "qualities": [], "title": "", "category": "",
                        "author": info["author"], "avatar_url": info.get("avatar_url", ""), "error": ""}
            qualities = self._vk_hls_qualities(info["hls_url"], channel)
            if not qualities:
                qualities = ["best"]
            return {"status": "live", "qualities": qualities, "title": info["title"],
                    "category": info["category"], "author": info["author"],
                    "avatar_url": info.get("avatar_url", ""), "error": ""}
        except Exception as exc:
            return {"status": "error", "qualities": [], "title": "", "category": "",
                    "author": channel, "avatar_url": "", "error": str(exc)}

    def _settings_ready(self, platform: str = "kick") -> list[str]:
        missing = []
        required = [("streamlink_path", "Streamlink"), ("ffmpeg_path", "FFmpeg (required for the live DVR player)")]
        if platform not in {"wtv", "vk"}:
            required.append(("chat_downloader_path", "Chat Downloader"))
        if platform == "wtv":
            required.append(("chrome_path", "Google Chrome (required for W.TV chat capture)"))
        for key, label in required:
            path = Path(str(self.config.get(key, "")))
            if not str(path) or not path.is_file():
                missing.append(label)
        chrome = Path(str(self.config.get("chrome_path", "")))
        if str(self.config.get("chrome_path", "")) and not chrome.is_file():
            missing.append("Chrome (check the path)")
        return missing

    def add_channel(self, payload: dict[str, Any]) -> dict[str, Any]:
        platform = normalize_platform(str(payload.get("platform") or "kick"))
        name = safe_channel_name(str(payload.get("name", "")), platform)
        quality = str(payload.get("quality") or self.config.get("default_quality", "best"))
        if not re.fullmatch(r"[A-Za-z0-9._,-]{1,30}", quality):
            raise ValueError("Invalid quality value.")
        ref = channel_ref(platform, name)
        with self.lock:
            if any(normalize_platform(x.get("platform", "kick")) == platform and x.get("name") == name
                   for x in self.config["channels"]):
                raise ValueError(f"Channel {PLATFORM_LABELS[platform]} / {name} has already been added.")
            row = {"platform": platform, "name": name, "quality": quality, "enabled": True,
                   "auto_record": bool(payload.get("auto_record", False))}
            self.config["channels"].append(row)
            self.runtime[ref] = {
                "status": "idle", "is_live": False, "last_checked": None,
                "last_error": "", "title": "", "category": "", "qualities": [],
                "next_check": None, "next_check_monotonic": None,
            }
            self._save_config()
        self._add_log(ref, "Channel added to monitoring.")
        threading.Thread(
            target=self._warm_channel_avatar, args=(platform, name),
            name=f"Avatar-{platform}-{name}", daemon=True,
        ).start()
        return {**row, "ref": ref}

    def update_channel(self, ref: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Update a platform-qualified channel. Enabling Auto queues only this channel for an immediate check."""
        platform, name, ref = parse_channel_ref(ref)
        monitoring_started = False
        auto_enabled = False
        with self.lock:
            row = next((x for x in self.config["channels"]
                        if normalize_platform(x.get("platform", "kick")) == platform and x["name"] == name), None)
            if not row:
                raise ValueError("Channel not found.")
            if "quality" in payload:
                quality = str(payload["quality"])
                if not re.fullmatch(r"[A-Za-z0-9._,-]{1,30}", quality):
                    raise ValueError("Invalid quality value.")
                row["quality"] = quality
            row["enabled"] = True
            if "auto_record" in payload:
                auto_enabled = bool(payload["auto_record"])
                row["auto_record"] = auto_enabled
                if auto_enabled and not self.config.get("monitoring_enabled"):
                    self.config["monitoring_enabled"] = True
                    monitoring_started = True
            self._save_config()
        if auto_enabled:
            self._queue_channel_check(ref)
            self._add_log(ref, "Auto record enabled; monitoring activated." if monitoring_started
                          else "Auto record enabled; an immediate channel check was requested.")
        elif "auto_record" in payload:
            self._add_log(ref, "Auto record disabled.")
        return {"ok": True, "monitoring_started": monitoring_started,
                "auto_record": auto_enabled if "auto_record" in payload else None}

    def remove_channel(self, ref: str) -> None:
        platform, name, ref = parse_channel_ref(ref)
        with self.lock:
            if ref in self.recordings:
                raise ValueError("Cannot remove a channel while it is recording. Stop the recording first.")
            self.config["channels"] = [x for x in self.config["channels"]
                                       if not (normalize_platform(x.get("platform", "kick")) == platform and x["name"] == name)]
            self.runtime.pop(ref, None)
            self._save_config()
        self._add_log(ref, "Channel removed from the list. Archives were not deleted.")

    def set_monitoring(self, enabled: bool) -> None:
        with self.lock:
            self.config["monitoring_enabled"] = bool(enabled)
            self._save_config()
        if enabled:
            with self.lock:
                self.scan_all_requested = True
            self.scan_event.set()
            self._add_log("manager", "Monitoring started.")
        else:
            self._add_log("manager", "Monitoring stopped. Existing recordings will continue.")

    def request_scan(self) -> None:
        """Request an explicit full scan of all non-recording channels."""
        with self.lock:
            self.scan_all_requested = True
        self.scan_event.set()

    def _queue_channel_check(self, ref: str) -> None:
        """Queue an immediate check for one channel without waking a full scan."""
        with self.lock:
            self.pending_channel_checks.add(ref)
        self.scan_event.set()

    def _regular_check_due_refs(self, channels: list[dict[str, Any]], now: float | None = None) -> set[str]:
        """Return channels whose regular polling deadline has elapsed."""
        current_time = time.monotonic() if now is None else float(now)
        due: set[str] = set()
        with self.lock:
            for row in channels:
                ref = channel_ref(row.get("platform", "kick"), row["name"])
                next_check = self.runtime.get(ref, {}).get("next_check_monotonic")
                if next_check is None or current_time >= float(next_check):
                    due.add(ref)
        return due

    @staticmethod
    def _next_check_delay(status: str, auto_record: bool, poll_seconds: int) -> int:
        """Throttle confirmed live channels unless Auto still needs a recording retry."""
        poll = max(1, int(poll_seconds))
        if status == "live" and not auto_record:
            return max(poll, LIVE_RECHECK_SECONDS)
        return poll

    def browse_path(self, field: str) -> dict[str, Any]:
        """Open a native Windows folder/file picker for one known settings field."""
        definitions = {
            "archive_root": ("directory", "Choose an archive folder"),
            "streamlink_path": ("file", "Choose streamlink.exe"),
            "chat_downloader_path": ("file", "Choose chat_downloader.exe"),
            "chrome_path": ("file", "Choose chrome.exe"),
            "ffmpeg_path": ("file", "Choose ffmpeg.exe"),
            "ffprobe_path": ("file", "Choose ffprobe.exe"),
        }
        if field not in definitions:
            raise ValueError("Path selection is not available for this setting.")
        kind, title = definitions[field]
        current = Path(str(self.config.get(field) or "")).expanduser()
        if kind == "directory":
            initial_dir = current if current.is_dir() else (current.parent if current.parent.is_dir() else USER_HOME)
            initial_file = ""
        else:
            initial_dir = current.parent if current.parent.is_dir() else USER_HOME
            initial_file = current.name if current.is_file() else ""
        try:
            import tkinter as tk
            from tkinter import filedialog
        except Exception as exc:
            raise RuntimeError(f"Could not load the system file picker: {exc}") from None

        root = None
        selected = ""
        try:
            root = tk.Tk()
            root.withdraw()
            try:
                root.attributes("-topmost", True)
            except Exception:
                pass
            root.update_idletasks()
            if kind == "directory":
                selected = filedialog.askdirectory(
                    parent=root, title=title, initialdir=str(initial_dir), mustexist=False
                )
            else:
                selected = filedialog.askopenfilename(
                    parent=root, title=title, initialdir=str(initial_dir), initialfile=initial_file,
                    filetypes=[("Executable files", "*.exe"), ("All files", "*.*")],
                )
        finally:
            if root is not None:
                try:
                    root.destroy()
                except Exception:
                    pass
        if not selected:
            return {"ok": True, "cancelled": True, "path": ""}
        return {"ok": True, "cancelled": False, "path": str(Path(selected).expanduser().resolve())}

    def update_settings(self, payload: dict[str, Any]) -> None:
        with self.lock:
            for key in ("archive_root", "streamlink_path", "chat_downloader_path", "chrome_path", "ffmpeg_path", "ffprobe_path"):
                if key in payload:
                    self.config[key] = str(payload[key]).strip()
            for key, lo, hi in (("poll_seconds", 15, 600), ("probe_timeout", 15, 120), ("max_parallel_recordings", 1, 8), ("max_parallel_checks", 1, 8)):
                if key in payload:
                    value = int(payload[key])
                    if not lo <= value <= hi:
                        raise ValueError(f"{key}: allowed value {lo}–{hi}.")
                    self.config[key] = value
            if "default_quality" in payload:
                q = str(payload["default_quality"])
                if not re.fullmatch(r"[A-Za-z0-9._,-]{1,30}", q):
                    raise ValueError("Invalid default quality.")
                self.config["default_quality"] = q
            if "auto_remux_mp4" in payload:
                self.config["auto_remux_mp4"] = bool(payload["auto_remux_mp4"])
            if "reyohoho_enabled" in payload:
                self.config["reyohoho_enabled"] = bool(payload["reyohoho_enabled"])
                if not self.config["reyohoho_enabled"]:
                    self._reyohoho_last_test = None
            if "reyohoho_proxy" in payload:
                proxy = str(payload["reyohoho_proxy"]).lower()
                if proxy not in REYOHOHO_PROXIES:
                    raise ValueError("Unknown ReYohoho server.")
                if proxy != self.config.get("reyohoho_proxy"):
                    self._reyohoho_cache.clear()
                    self._reyohoho_url_map.clear()
                    self._reyohoho_last_test = None
                self.config["reyohoho_proxy"] = proxy
            if "reyohoho_consent" in payload:
                self.config["reyohoho_consent"] = bool(payload["reyohoho_consent"])
            if payload.get("reyohoho_token"):
                token = str(payload["reyohoho_token"]).strip()
                if not re.fullmatch(r"[A-Za-z0-9._-]{20,200}", token):
                    raise ValueError("Twitch auth-token has an unsupported format.")
                if not payload.get("reyohoho_consent", self.config.get("reyohoho_consent", False)):
                    raise ValueError("Acknowledge the warning about sending the token to the ReYohoho server.")
                self.config["reyohoho_token_protected"] = dpapi_protect_text(token)
                token = ""
                self._reyohoho_last_test = None
                self._reyohoho_cache.clear()
                self._reyohoho_url_map.clear()
            if payload.get("clear_reyohoho_token"):
                self._reyohoho_last_test = None
                self.config["reyohoho_token_protected"] = ""
                self.config["reyohoho_enabled"] = False
                self.config["reyohoho_consent"] = False
                self._reyohoho_cache.clear()
                self._reyohoho_url_map.clear()
            if self.config.get("reyohoho_enabled"):
                if not self.config.get("reyohoho_consent"):
                    raise ValueError("You must acknowledge sending the Twitch token to the ReYohoho server to use ReYohoho.")
                if not self.config.get("reyohoho_token_protected"):
                    raise ValueError("Save the Twitch auth-token before enabling ReYohoho.")
            self._save_config()

    def _streamlink_base(self) -> list[str]:
        path = str(self.config.get("streamlink_path") or "").strip()
        if not path or not Path(path).is_file():
            raise FileNotFoundError(
                "Streamlink executable is not configured or was not found. "
                "Select streamlink.exe in Settings."
            )
        args = [path]
        chrome = str(self.config.get("chrome_path", "")).strip()
        if chrome and Path(chrome).is_file():
            args += ["--webbrowser-executable", chrome]
        return args

    def _streamlink_help_text(self) -> str:
        """Return cached Streamlink CLI help for capability-aware optional arguments."""
        path = str(self.config.get("streamlink_path") or "").strip()
        cached = self._streamlink_help_cache
        if cached and cached[0] == path:
            return cached[1]
        if not path or not Path(path).is_file():
            return ""
        try:
            cp = subprocess.run(
                [path, "--help"], capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            help_text = (cp.stdout or "") + "\n" + (cp.stderr or "")
        except Exception:
            help_text = ""
        self._streamlink_help_cache = (path, help_text)
        return help_text

    def _kick_streamlink_retry_args(self) -> list[str]:
        """Add only retry flags supported by the configured Streamlink build."""
        help_text = self._streamlink_help_text()
        args: list[str] = []
        if "--retry-streams" in help_text and "--retry-max" in help_text:
            args += ["--retry-streams", "3", "--retry-max", "8"]
        if "--retry-open" in help_text:
            args += ["--retry-open", "5"]
        if "--hls-playlist-reload-attempts" in help_text:
            args += ["--hls-playlist-reload-attempts", "8"]
        if "--stream-segment-attempts" in help_text:
            args += ["--stream-segment-attempts", "5"]
        return args

    def _streamlink_can_handle_url(self, url: str) -> bool:
        """Return whether the configured Streamlink build has a matching plugin."""
        try:
            result = subprocess.run(
                self._streamlink_base() + ["--can-handle-url", url],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=12, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return result.returncode == 0
        except Exception:
            return False

    def _fetch_channel_avatar(self, platform: str, channel: str) -> str:
        """Fetch one channel's public avatar. Failures are intentionally non-fatal."""
        try:
            if platform == "kick":
                url = f"https://kick.com/api/v2/channels/{urllib.parse.quote(channel, safe='')}"
                request = urllib.request.Request(url, headers=KICK_HEADERS, method="GET")
                with urllib.request.urlopen(request, timeout=7) as response:
                    raw = response.read(1024 * 1024 + 1)
                if len(raw) > 1024 * 1024:
                    return ""
                payload = json.loads(raw.decode("utf-8-sig", errors="replace"))
                return extract_avatar_url(payload)
            if platform == "twitch":
                return str(self._twitch_stream_metadata(channel).get("avatar_url") or "")
            if platform == "wtv":
                return str(self._wtv_fetch_channel(channel).get("avatar_url") or "")
            if platform == "vk":
                payload = self._vk_request_json(
                    f"/blog/{urllib.parse.quote(channel, safe='')}", channel, timeout=8
                )
                return extract_avatar_url(payload)
        except Exception:
            return ""
        return ""

    def _cached_channel_avatar(self, platform: str, channel: str) -> str:
        ref = channel_ref(platform, channel)
        now = time.monotonic()
        with self.lock:
            cached = self._avatar_cache.get(ref)
            if cached:
                ttl = 6 * 60 * 60 if cached[1] else 10 * 60
                if now - cached[0] < ttl:
                    return cached[1]
        avatar = self._fetch_channel_avatar(platform, channel)
        with self.lock:
            self._avatar_cache[ref] = (time.monotonic(), avatar)
        return avatar

    def _twitch_stream_metadata(self, channel: str) -> dict[str, Any]:
        """Fetch public Twitch stream state/title without probing the video CDN.

        is_live is False only when Twitch GQL answered successfully and confirmed
        that the account has no active stream. None means the lookup itself failed.
        """
        query = ("query VideoPlayerStreamInfoOverlayChannel($channel: String!) { "
                 "user(login: $channel) { id displayName profileImageURL(width: 70) "
                 "stream { title game { name } } } }")
        payload = json.dumps({"query": query, "variables": {"channel": channel}}).encode("utf-8")
        request = urllib.request.Request(
            "https://gql.twitch.tv/gql", data=payload,
            headers={"Client-ID": "kimne78kx3ncx6brgo4mv6wki5h1ko",
                     "Content-Type": "application/json", "Accept": "application/json",
                     "Origin": "https://www.twitch.tv", "User-Agent": "Mozilla/5.0"},
            method="POST")
        try:
            with urllib.request.urlopen(request, timeout=8) as response:
                data = json.loads(response.read(1024 * 1024).decode("utf-8", errors="replace"))
            if data.get("errors"):
                raise ValueError("Twitch GQL returned an error")
            user = (data.get("data") or {}).get("user")
            if not isinstance(user, dict):
                raise ValueError("Twitch GQL did not return a user")
            avatar_url = extract_avatar_url({"profileImageURL": user.get("profileImageURL")})
            stream = user.get("stream")
            if not isinstance(stream, dict):
                return {"title": "", "category": "", "author": channel,
                        "avatar_url": avatar_url, "is_live": False}
            game = stream.get("game") or {}
            return {"title": str(stream.get("title") or "").strip(),
                    "category": str(game.get("name") or "").strip(),
                    "author": str(user.get("displayName") or channel).strip(),
                    "avatar_url": avatar_url, "is_live": True}
        except Exception:
            return {"title": "", "category": "", "author": channel, "avatar_url": "", "is_live": None}

    def _probe_channel(self, row: dict[str, Any]) -> dict[str, Any]:
        platform = normalize_platform(row.get("platform", "kick"))
        channel = safe_channel_name(row.get("name", ""), platform)
        url = channel_url(platform, channel)
        if platform == "wtv":
            result = self._probe_wtv(channel)
            if not result.get("avatar_url"):
                result["avatar_url"] = self._cached_channel_avatar(platform, channel)
            return result
        if platform == "vk":
            result = self._probe_vk(channel)
            if not result.get("avatar_url"):
                result["avatar_url"] = self._cached_channel_avatar(platform, channel)
            return result
        # Profile images are independent of whether the channel is currently live.
        cached_avatar = self._cached_channel_avatar(platform, channel)
        if platform == "twitch" and self.config.get("reyohoho_enabled"):
            # In ReYohoho mode the source of truth must be ReYohoho itself.
            # A direct Twitch probe can be region-limited even when the proxy
            # can retrieve the authenticated HLS master playlist successfully.
            try:
                _playlist, _proxy, qualities, _attempts = self.get_reyohoho_master(channel, force=True)
                metadata = self._twitch_stream_metadata(channel)
                return {
                    "status": "live",
                    "qualities": qualities,
                    "title": metadata["title"],
                    "category": metadata["category"],
                    "author": metadata["author"],
                    "avatar_url": metadata.get("avatar_url", ""),
                    "error": "",
                }
            except Exception as exc:
                # ReYohoho HLS failure alone cannot distinguish an offline
                # channel from a token/proxy failure. Ask Twitch GQL for the
                # public stream state; only a successful explicit offline
                # answer is allowed to turn this into OFFLINE.
                metadata = self._twitch_stream_metadata(channel)
                if metadata.get("is_live") is False:
                    return {"status": "offline", "qualities": [], "title": "",
                            "category": "", "author": metadata.get("author") or channel,
                            "avatar_url": metadata.get("avatar_url", ""), "error": ""}
                return {
                    "status": "error",
                    "qualities": [],
                    "title": metadata.get("title", ""),
                    "category": metadata.get("category", ""),
                    "author": metadata.get("author", channel),
                    "avatar_url": metadata.get("avatar_url", ""),
                    "error": f"Could not verify Twitch HLS via ReYohoho. {str(exc)}",
                }
        streamlink_path = str(self.config.get("streamlink_path") or "").strip()
        if not streamlink_path or not Path(streamlink_path).is_file():
            return {"status": "error", "qualities": [], "title": "", "category": "",
                    "author": channel, "avatar_url": cached_avatar,
                    "error": "Streamlink executable is not configured or was not found. Select streamlink.exe in Settings."}
        cmd = [streamlink_path] + ["--json", "--loglevel", "error"]
        chrome = str(self.config.get("chrome_path", "")).strip()
        if chrome and Path(chrome).is_file():
            cmd += ["--webbrowser-executable", chrome]
        if platform == "twitch":
            cmd += ["--twitch-supported-codecs=h264,h265"]
        cmd += [url]
        try:
            cp = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                timeout=int(self.config.get("probe_timeout", 55)), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            stdout = (cp.stdout or "").strip()
            stderr = (cp.stderr or "").strip()
            parsed = None
            if stdout:
                try:
                    parsed = json.loads(stdout)
                except json.JSONDecodeError:
                    for pos in (stdout.find("{"), stdout.rfind("{")):
                        if pos >= 0:
                            try:
                                parsed = json.loads(stdout[pos:])
                                break
                            except json.JSONDecodeError:
                                pass
            if cp.returncode == 0 and isinstance(parsed, dict):
                streams = parsed.get("streams") or {}
                metadata = parsed.get("metadata") or {}
                if isinstance(streams, dict) and streams:
                    qualities = list(streams.keys())
                    if platform == "twitch" and self.config.get("reyohoho_enabled") and self.config.get("reyohoho_token_protected"):
                        try:
                            _, _, reyo_qualities, _ = self.get_reyohoho_master(channel)
                            qualities = list(dict.fromkeys(reyo_qualities + qualities))
                        except Exception:
                            # Keep native Streamlink detection reliable even if the proxy is temporarily unavailable.
                            pass
                    return {"status": "live", "qualities": qualities,
                            "title": str(metadata.get("title") or ""),
                            "category": str(metadata.get("category") or ""),
                            "author": str(metadata.get("author") or channel),
                            "avatar_url": cached_avatar, "error": ""}
                return {"status": "offline", "qualities": [], "title": "", "category": "", "author": channel, "avatar_url": cached_avatar, "error": ""}
            diagnostic = "\n".join(x for x in (stderr, stdout) if x).strip()
            low = diagnostic.lower()
            offline_markers = ("no playable streams", "no streams found", "no streams available", "no streams on", "no streams for")
            if any(marker in low for marker in offline_markers):
                return {"status": "offline", "qualities": [], "title": "", "category": "", "author": channel, "avatar_url": cached_avatar, "error": ""}
            if cp.returncode == 0:
                return {"status": "offline", "qualities": [], "title": "", "category": "", "author": channel, "avatar_url": cached_avatar, "error": ""}
            return {"status": "error", "qualities": [], "title": "", "category": "", "author": channel, "avatar_url": cached_avatar,
                    "error": diagnostic[-700:] or f"Streamlink exited with code {cp.returncode}."}
        except subprocess.TimeoutExpired:
            return {"status": "error", "qualities": [], "title": "", "category": "", "author": channel, "avatar_url": cached_avatar,
                    "error": "Channel check timed out."}
        except Exception as exc:
            return {"status": "error", "qualities": [], "title": "", "category": "", "author": channel, "avatar_url": cached_avatar, "error": str(exc)}

    def _monitor_loop(self) -> None:
        """Poll enabled Kick, Twitch, W.TV, and VK Video Live channels and launch opted-in recordings."""
        while not self.stop_event.is_set():
            with self.lock:
                enabled = bool(self.config.get("monitoring_enabled"))
                poll = max(1, int(self.config.get("poll_seconds", 45)))

            triggered = self.scan_event.wait(timeout=poll if enabled else None)
            if self.stop_event.is_set():
                break
            self.scan_event.clear()

            with self.lock:
                enabled = bool(self.config.get("monitoring_enabled"))
                channels = [dict(x) for x in self.config.get("channels", [])]
                active = set(self.recordings.keys())
                pending_refs = set(self.pending_channel_checks)
                self.pending_channel_checks.clear()
                scan_all = self.scan_all_requested
                self.scan_all_requested = False

            if not triggered and not enabled:
                continue

            if scan_all:
                # Explicit Check now / monitoring start always performs a full scan.
                selected_refs = None
            elif pending_refs:
                # A row-level Auto toggle must not put every other row into Checking.
                selected_refs = pending_refs
            elif not triggered and enabled:
                # Regular polling skips live channels until their slower deadline.
                selected_refs = self._regular_check_due_refs(channels)
            else:
                continue

            targets = [
                row for row in channels
                if channel_ref(row.get("platform", "kick"), row["name"]) not in active
                and (selected_refs is None or channel_ref(row.get("platform", "kick"), row["name"]) in selected_refs)
            ]
            if not targets:
                continue

            for row in targets:
                ref = channel_ref(row.get("platform", "kick"), row["name"])
                with self.lock:
                    self.runtime.setdefault(ref, {})["status"] = "checking"

            max_workers = max(1, min(int(self.config.get("max_parallel_checks", 3)), len(targets)))
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                futures = {pool.submit(self._probe_channel, row): row for row in targets}
                for future in as_completed(futures):
                    row = futures[future]
                    name = row["name"]
                    platform = normalize_platform(row.get("platform", "kick"))
                    ref = channel_ref(platform, name)
                    try:
                        result = future.result()
                    except Exception as exc:
                        result = {"status": "error", "qualities": [], "title": "", "category": "",
                                  "author": name, "error": str(exc)}

                    with self.lock:
                        rt = self.runtime.setdefault(ref, {})
                        previous_error = str(rt.get("last_error") or "")
                        rt.update(result)
                        rt["last_checked"] = iso_now()
                        if result["status"] == "offline":
                            rt["is_live"] = False
                            rt["last_error"] = ""
                            rt["status"] = "offline"
                        elif result["status"] == "live":
                            rt["is_live"] = True
                            rt["last_error"] = ""
                            rt["status"] = "live"
                        else:
                            rt["is_live"] = False
                            rt["status"] = "error"
                            rt["last_error"] = result.get("error", "")

                        current_row = next((dict(x) for x in self.config.get("channels", [])
                                            if normalize_platform(x.get("platform", "kick")) == platform and x.get("name") == name), None)
                        still_monitoring = bool(self.config.get("monitoring_enabled"))
                        should_auto_record = bool(current_row and current_row.get("auto_record"))
                        check_delay = self._next_check_delay(result["status"], should_auto_record, poll)
                        rt["next_check_monotonic"] = time.monotonic() + check_delay

                    current_error = str(result.get("error") or "").strip()
                    if result["status"] == "error" and current_error and current_error != previous_error:
                        self._add_log(
                            "manager",
                            f"Channel check failed for {PLATFORM_LABELS[platform]} / {name}: {current_error}"
                        )

                    if result["status"] == "live" and still_monitoring and should_auto_record:
                        try:
                            self.start_recording(ref, automatic=True)
                        except Exception as exc:
                            message = str(exc)
                            with self.lock:
                                rt = self.runtime.setdefault(ref, {})
                                rt["status"] = "waiting" if "simultaneous recording limit" in message.lower() else "error"
                                rt["last_error"] = message
                            self._add_log(ref, f"Automatic recording could not be started: {message}")

    def start_recording(self, channel: str, automatic: bool = False) -> dict[str, Any]:
        platform, name, ref = parse_channel_ref(channel)
        with self.lock:
            row = next((dict(x) for x in self.config.get("channels", [])
                        if normalize_platform(x.get("platform", "kick")) == platform and x["name"] == name), None)
            if not row:
                raise ValueError("Channel was not found in the list.")
            if ref in self.recordings:
                return {"ok": True, "message": "Recording is already running."}
            missing = self._settings_ready(platform)
            if missing:
                raise ValueError("Paths are not configured: " + ", ".join(missing) + ". Open the Settings section.")
            active_count = len(self.recordings)
            if active_count >= int(self.config.get("max_parallel_recordings", 2)):
                raise ValueError("The simultaneous recording limit has been reached. Change it in Settings.")
            rt = self.runtime.setdefault(ref, {})
            requested_quality = str(row.get("quality") or self.config.get("default_quality", "best"))
            quality = requested_quality
            url = channel_url(platform, name)
            video_source_url = url
            reyohoho_proxy_used = ""
            reyohoho_fallback = ""
            reyohoho_attempts: list[dict[str, Any]] = []
            reyohoho_qualities: list[str] = []
            kick_qualities: list[str] = list(rt.get("qualities") or []) if platform == "kick" else []
            if platform == "kick" and kick_qualities:
                resolved_quality = resolve_requested_quality(quality, kick_qualities)
                if resolved_quality != quality:
                    self._add_log(ref, f"Kick does not expose {quality}; using {resolved_quality} (the nearest available variant at or below the selected resolution). Available qualities: {', '.join(kick_qualities)}.")
                else:
                    self._add_log(ref, f"Kick quality verified: {quality}. Available qualities: {', '.join(kick_qualities)}.")
                quality = resolved_quality
            wtv_info: dict[str, Any] = {}
            wtv_qualities: list[str] = []
            vk_info: dict[str, Any] = {}
            vk_qualities: list[str] = []
            vk_streamlink_url = ""
            vk_plugin_available = False
            if platform == "vk":
                vk_info = self._vk_fetch_channel(name)
                if not vk_info.get("is_live") or not vk_info.get("hls_url"):
                    raise ValueError(f"VK Video Live channel {name} is not live or its media stream is unavailable.")
                video_source_url = str(vk_info["hls_url"])
                vk_source_type = str(vk_info.get("source_type") or "live_hls")
                vk_qualities = (self._vk_hls_qualities(video_source_url, name)
                                if vk_source_type.endswith("hls") else [])
                if vk_qualities:
                    resolved_quality = resolve_requested_quality(quality, vk_qualities)
                    if resolved_quality != quality:
                        self._add_log(ref, f"VK Video Live does not expose {quality}; using {resolved_quality} (the nearest available variant at or below the selected resolution).")
                    quality = resolved_quality
                vk_plugin_available = self._streamlink_can_handle_url(url)
                if vk_plugin_available:
                    # The built-in vkvideolive plugin handles both HLS and DASH,
                    # including platform-specific quality names and fallbacks.
                    vk_streamlink_url = url
                    self._add_log(ref, f"VK Video Live {vk_source_type} source received; using Streamlink's vkvideolive plugin. Qualities: {', '.join(vk_qualities) if vk_qualities else 'best available'}.")
                else:
                    # Streamlink's built-in HLS/DASH protocols can consume direct
                    # manifests even when the site-specific plugin is unavailable.
                    protocol = "hls" if vk_source_type.endswith("hls") else "dash"
                    vk_streamlink_url = f"{protocol}://{video_source_url}"
                    self._add_log(ref, f"VK Video Live {vk_source_type} source received; vkvideolive plugin is unavailable, using Streamlink's direct {protocol.upper()} protocol. Qualities: {', '.join(vk_qualities) if vk_qualities else 'best available'}.")
            if platform == "wtv":
                wtv_info = self._wtv_fetch_channel(name)
                if not wtv_info.get("is_live") or not wtv_info.get("playback_url"):
                    raise ValueError(f"W.TV channel {name} is not live or its HLS stream is unavailable.")
                video_source_url = str(wtv_info["playback_url"])
                wtv_qualities = self._wtv_hls_qualities(video_source_url)
                if wtv_qualities:
                    resolved_quality = resolve_requested_quality(quality, wtv_qualities)
                    if resolved_quality != quality:
                        self._add_log(ref, f"W.TV does not offer {quality}; using {resolved_quality} (the nearest available variant at or below the selected resolution).")
                    quality = resolved_quality
                self._add_log(ref, f"W.TV HLS received; qualities: {', '.join(wtv_qualities) if wtv_qualities else 'will be determined by Streamlink'}.")
            if platform == "twitch" and self.config.get("reyohoho_enabled"):
                # Preflight before creating the archive folder. If the proxy/token
                # is unavailable, no empty archive directory is left behind.
                try:
                    _, reyohoho_proxy_used, reyohoho_qualities, reyohoho_attempts = self.get_reyohoho_master(name, force=True)
                    resolved_quality = resolve_requested_quality(quality, reyohoho_qualities)
                    if resolved_quality != quality:
                        self._add_log(ref, f"ReYohoho does not expose {quality}; using {resolved_quality} (the nearest available variant at or below the selected resolution).")
                    else:
                        self._add_log(ref, f"ReYohoho will use the selected quality: {quality}.")
                    quality = resolved_quality
                    reyohoho_selected_proxy = str(self.config.get("reyohoho_proxy") or "proxy5").lower()
                    video_source_url = self.local_reyohoho_url(name)
                    if reyohoho_proxy_used != reyohoho_selected_proxy:
                        selected_attempt = next((item for item in reyohoho_attempts if item["proxy"] == reyohoho_selected_proxy), {})
                        reyohoho_fallback = str(selected_attempt.get("reason") or "selected server did not respond")
                        self._add_log(ref, f"Selected ReYohoho server {reyohoho_selected_proxy} failed ({reyohoho_fallback}); connected via {reyohoho_proxy_used}. Available qualities: {', '.join(reyohoho_qualities)}.")
                    else:
                        self._add_log(ref, f"ReYohoho connected via selected server {reyohoho_proxy_used}; qualities: {', '.join(reyohoho_qualities)}.")
                except ValueError as exc:
                    reyohoho_attempts = [dict(item) for item in getattr(exc, "attempts", [])]
                    reyohoho_fallback = str(exc)
                    self._add_log(ref, f"ReYohoho could not provide Twitch HLS; recording was not started. Direct Streamlink fallback is disabled in ReYohoho mode to avoid silently using a potentially region-limited source. Reason: {reyohoho_fallback}")
                    raise ValueError(f"ReYohoho could not provide Twitch HLS. Recording was not started, so the manager will not silently switch to a potentially region-limited source. {reyohoho_fallback}") from exc
            if platform == "twitch" and not str(rt.get("title") or "").strip():
                twitch_metadata = self._twitch_stream_metadata(name)
                if twitch_metadata.get("title"):
                    rt.update(twitch_metadata)
            stream_title = str(wtv_info.get("title") if platform == "wtv" else
                               vk_info.get("title") if platform == "vk" else rt.get("title") or "").strip()
            stream_category = str(wtv_info.get("category") if platform == "wtv" else
                                  vk_info.get("category") if platform == "vk" else rt.get("category") or "").strip()
            root = Path(self.config.get("archive_root") or DEFAULT_ROOT).expanduser()
            now = datetime.now().astimezone()
            # Use a readable Russian-style local date/time and the stream title.
            # Seconds are intentionally omitted; numbered suffixes keep same-minute
            # recordings unique without making the timestamp less readable.
            stamp = now.strftime("%d.%m.%Y %H-%M")
            folder_title = safe_archive_folder_title(stream_title, name)
            folder_base = f"{folder_title} - {stamp}"
            # All new archives use a consistent platform/channel/session hierarchy.
            platform_folder = {"kick": "Kick", "twitch": "Twitch", "wtv": "W.TV", "vk": "VK Video Live"}[platform]
            channel_dir = root / platform_folder / name
            channel_dir.mkdir(parents=True, exist_ok=True)
            session_dir = channel_dir / folder_base
            duplicate_index = 2
            while True:
                try:
                    session_dir.mkdir(exist_ok=False)
                    break
                except FileExistsError:
                    session_dir = channel_dir / f"{folder_base} ({duplicate_index})"
                    duplicate_index += 1
            video_path = session_dir / "video.ts"
            live_playlist_path = session_dir / "live.m3u8"
            chat_path = session_dir / "chat.jsonl"
            metadata_path = session_dir / "metadata.json"
            start_utc = utc_now()
            metadata = {
                "schema_version": 2,
                "platform": PLATFORM_LABELS[platform],
                "platform_key": platform,
                "channel": name,
                "channel_url": url,
                "folder_name": session_dir.name,
                "capture_started_utc": start_utc.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                "capture_started_local": now.isoformat(timespec="milliseconds"),
                "video": {"file": "video.ts", "quality": quality, "requested_quality": requested_quality, "first_bytes_observed_utc": None,
                          "start_detection": "first non-empty HLS single-file video.ts observed by Stream Archive Manager", "exit_code": None,
                          "packager_exit_code": None, "mp4_file": None, "duration_seconds": None, "width": None, "height": None,
                          "live_dvr": {"enabled": True, "manifest_file": "live.m3u8", "segment_seconds": 2,
                                       "storage": "single_file_hls_byte_ranges"}},
                "chat": {"file": "chat.jsonl", "started_utc": None, "timestamp_unit": "Unix milliseconds" if platform == "vk" else "Unix microseconds",
                         "message_groups": (self.config.get("message_groups", "messages,subscriptions,moderation,pins,hosts") if platform == "kick" else
                                            "W.TV rendered web chat via Chrome DevTools Protocol" if platform == "wtv" else
                                            "VK Video Live public chat via Centrifugo WebSocket (read-only)" if platform == "vk" else
                                            "platform defaults (Twitch live IRC)"),
                         "collector": "wtv_chat_capture.py" if platform == "wtv" else "vk_chat_capture.py" if platform == "vk" else "chat-downloader",
                         "log_file": "wtv-chat-capture.log" if platform == "wtv" else "vk-chat-capture.log" if platform == "vk" else "chat-downloader.log",
                         "exit_code": None},
                "stream": {"title": stream_title, "category": stream_category,
                           "author": str(wtv_info.get("author") if platform == "wtv" else
                                          vk_info.get("author") if platform == "vk" else rt.get("author") or name),
                           "avatar_url": str(wtv_info.get("avatar_url") if platform == "wtv" else
                                             vk_info.get("avatar_url") if platform == "vk" else rt.get("avatar_url") or "")},
                "video_source": {"mode": "wtv-public-api-hls" if platform == "wtv" else
                                 ("vkvideolive-streamlink-plugin" if vk_plugin_available else
                                  f"vkvideo-public-api-{vk_info.get('source_type') or 'hls'}-direct") if platform == "vk" else
                                 "reyohoho" if reyohoho_proxy_used else "streamlink",
                                 "selected_proxy": (str(self.config.get("reyohoho_proxy") or "proxy5").lower()
                                                    if platform == "twitch" and self.config.get("reyohoho_enabled") else None),
                                 "proxy": reyohoho_proxy_used or None,
                                 "fallback_reason": reyohoho_fallback or None,
                                 "fallback_attempts": reyohoho_attempts if platform == "twitch" and self.config.get("reyohoho_enabled") else None,
                                 "qualities": (kick_qualities if platform == "kick" else
                                               wtv_qualities if platform == "wtv" else
                                               vk_qualities if platform == "vk" else
                                               reyohoho_qualities if platform == "twitch" and reyohoho_proxy_used else None),
                                 "highest_available_quality": (reyohoho_qualities[0] if platform == "twitch" and reyohoho_qualities else None),
                                 "requested_codecs": ["h264", "h265"] if platform == "twitch" else None},
                "stopped_utc": None,
                "recording_mode": "automatic" if automatic else "manual",
            }
            atomic_json(metadata_path, metadata)
            stream_log_path = session_dir / "streamlink.log"
            ffmpeg_live_log_path = session_dir / "ffmpeg-live.log"
            chat_log_path = session_dir / ("wtv-chat-capture.log" if platform == "wtv" else
                                           "vk-chat-capture.log" if platform == "vk" else "chat-downloader.log")
            stream_log = stream_log_path.open("a", encoding="utf-8", errors="replace")
            ffmpeg_live_log = ffmpeg_live_log_path.open("a", encoding="utf-8", errors="replace")
            chat_log = chat_log_path.open("a", encoding="utf-8", errors="replace")
            creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            stream_cmd = self._streamlink_base()
            if platform == "twitch" and not self.config.get("reyohoho_enabled"):
                stream_cmd += ["--twitch-supported-codecs=h264,h265"]
            if platform == "wtv":
                stream_cmd += ["--http-header=Referer=https://w.tv/", "--http-header=Origin=https://w.tv"]
            elif platform == "vk":
                stream_cmd += [f"--http-header=Referer={url}", "--http-header=Origin=https://live.vkvideo.ru"]
            # Kick can intermittently return an empty stream list or fail to open
            # an otherwise valid HLS rendition immediately after LIVE detection.
            # Keep the independent chat collector running while Streamlink retries.
            if platform == "kick":
                kick_retry_args = self._kick_streamlink_retry_args()
                if kick_retry_args:
                    stream_cmd += kick_retry_args
                    self._add_log(ref, "Kick video startup retries enabled: " + " ".join(kick_retry_args) + ".")
                else:
                    self._add_log(ref, "The configured Streamlink build exposes no supported startup retry options; Kick video startup will use a single attempt.")
            # Streamlink writes MPEG-TS to stdout. FFmpeg stores one growing TS file and
            # an EVENT-style HLS byte-range playlist pointing into that same file.
            stream_input_url = vk_streamlink_url if platform == "vk" else video_source_url
            stream_cmd += ["--stdout", stream_input_url, quality]
            ffmpeg_cmd = [
                str(self.config["ffmpeg_path"]), "-y", "-hide_banner", "-loglevel", "warning",
                "-i", "pipe:0", "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
                "-f", "hls", "-hls_time", "2", "-hls_list_size", "0", "-hls_playlist_type", "event",
                "-hls_flags", "single_file+independent_segments+program_date_time",
                "-hls_segment_filename", str(video_path), str(live_playlist_path),
            ]
            if platform == "wtv":
                profile_root = Path(os.environ.get("LOCALAPPDATA") or (USER_HOME / "AppData" / "Local")) / "StreamArchiveManager" / "WTVChatProfiles" / name
                chat_cmd = [sys.executable, str(APP_DIR / "wtv_chat_capture.py"),
                            "--channel", name, "--output", str(chat_path),
                            "--chrome", str(self.config.get("chrome_path") or ""),
                            "--profile", str(profile_root)]
            elif platform == "vk":
                chat_cmd = [sys.executable, str(APP_DIR / "vk_chat_capture.py"),
                            "--channel", name, "--output", str(chat_path)]
            else:
                chat_cmd = [str(self.config["chat_downloader_path"]), url]
                if platform == "kick":
                    chat_cmd += ["--message_groups", str(self.config.get("message_groups", "messages,subscriptions,moderation,pins,hosts"))]
                # Twitch live chat uses the fork's anonymous Twitch IRC transport.
                chat_cmd += ["--output", str(chat_path), "--quiet"]
            video_proc = None
            packager_proc = None
            chat_proc = None
            try:
                video_proc = subprocess.Popen(stream_cmd, stdout=subprocess.PIPE, stderr=stream_log,
                                              creationflags=creationflags, cwd=str(session_dir), bufsize=0)
                packager_proc = subprocess.Popen(ffmpeg_cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                                 stderr=ffmpeg_live_log, creationflags=creationflags,
                                                 cwd=str(session_dir), bufsize=0)
                chat_proc = subprocess.Popen(chat_cmd, stdout=chat_log, stderr=subprocess.STDOUT,
                                             creationflags=creationflags, cwd=str(session_dir))
            except Exception:
                if video_proc is not None and video_proc.poll() is None:
                    try:
                        video_proc.terminate()
                        video_proc.wait(timeout=4)
                    except Exception:
                        try: video_proc.kill()
                        except Exception: pass
                if video_proc is not None and video_proc.stdout is not None:
                    try: video_proc.stdout.close()
                    except Exception: pass
                if packager_proc is not None and packager_proc.poll() is None:
                    try:
                        if packager_proc.stdin:
                            packager_proc.stdin.close()
                        packager_proc.wait(timeout=4)
                    except Exception:
                        try: packager_proc.kill()
                        except Exception: pass
                for handle in (stream_log, ffmpeg_live_log, chat_log):
                    try: handle.close()
                    except Exception: pass
                metadata["stopped_utc"] = iso_utc()
                metadata["startup_error"] = "Could not start Streamlink, FFmpeg DVR packager and chat collector. Check the tool paths."
                self._save_startup_failure(metadata_path, metadata)
                raise
            stream_log.close()
            ffmpeg_live_log.close()
            chat_log.close()
            metadata["chat"]["started_utc"] = iso_utc()
            atomic_json(metadata_path, metadata)
            record = {
                "channel": ref, "channel_name": name, "platform": platform,
                "session_dir": session_dir, "video_path": video_path, "live_playlist_path": live_playlist_path,
                "chat_path": chat_path, "metadata_path": metadata_path, "metadata": metadata,
                "video_proc": video_proc, "packager_proc": packager_proc, "chat_proc": chat_proc,
                "chat_kind": ("W.TV Chrome chat collector" if platform == "wtv" else
                              "VK Video Live chat collector" if platform == "vk" else "Chat Downloader"),
                "video_first": False, "live_ready": False, "manual_stop": False, "automatic": automatic,
                "started_at": None, "started_monotonic": None, "startup_monotonic": time.monotonic(),
                "stop_requested": False, "finalizing": False, "error": "",
            }
            pump_thread = threading.Thread(target=self._pump_stream_to_packager,
                                           args=(ref, video_proc, packager_proc, record),
                                           name=f"DVR-Pump-{platform}-{name}", daemon=True)
            record["pump_thread"] = pump_thread
            pump_thread.start()
            self.recordings[ref] = record
            self._archive_cache_time = 0.0
            self.runtime[ref].update({"status": "preparing", "is_live": True, "active_archive": str(session_dir), "last_error": ""})
            self._add_log(ref, f"Recording {PLATFORM_LABELS[platform]} started ({quality}); archive: {session_dir}")
            threading.Thread(target=self._record_watch, args=(ref, record), name=f"Record-{platform}-{name}", daemon=True).start()
            return {"ok": True, "message": "Recording started.", "archive": str(session_dir)}

    def _pump_stream_to_packager(self, channel: str, source_proc: subprocess.Popen,
                                 packager_proc: subprocess.Popen, rec: dict[str, Any]) -> None:
        """Forward Streamlink's MPEG-TS stdout into FFmpeg's HLS single-file DVR muxer."""
        try:
            source_stdout = source_proc.stdout
            packager_stdin = packager_proc.stdin
            if source_stdout is None or packager_stdin is None:
                raise RuntimeError("Could not create the video pipe to the DVR packager.")
            while True:
                chunk = source_stdout.read(256 * 1024)
                if not chunk:
                    break
                view = memoryview(chunk)
                while view:
                    written = packager_stdin.write(view)
                    if not written:
                        raise BrokenPipeError("FFmpeg DVR packager closed stdin.")
                    view = view[written:]
                packager_stdin.flush()
                rec["pump_bytes"] = int(rec.get("pump_bytes", 0)) + len(chunk)
        except (BrokenPipeError, OSError, ValueError) as exc:
            if not rec.get("stop_requested"):
                rec["error"] = f"DVR packager pipe: {type(exc).__name__}"
                self._add_log(channel, f"The pipe to the DVR packager was interrupted: {type(exc).__name__}.")
        except Exception as exc:
            rec["error"] = f"DVR packager pump: {type(exc).__name__}"
            self._add_log(channel, f"Error sending video to the DVR packager: {type(exc).__name__}.")
        finally:
            try:
                if source_proc.stdout:
                    source_proc.stdout.close()
            except Exception:
                pass
            try:
                if packager_proc.stdin and not packager_proc.stdin.closed:
                    packager_proc.stdin.close()  # EOF makes FFmpeg flush the final HLS segment and ENDLIST.
            except Exception:
                pass

    def _save_record_metadata(self, rec: dict[str, Any]) -> None:
        atomic_json(rec["metadata_path"], rec["metadata"])

    def _save_startup_failure(self, path: Path, metadata: dict[str, Any]) -> None:
        atomic_json(path, metadata)

    def _signal_process(self, proc: subprocess.Popen | None, timeout: float = 7.0) -> None:
        if proc is None or proc.poll() is not None:
            return
        try:
            if os.name == "nt":
                proc.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                proc.send_signal(signal.SIGINT)
            proc.wait(timeout=timeout)
        except Exception:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def stop_recording(self, channel: str, manual: bool = True) -> dict[str, Any]:
        with self.lock:
            rec = self.recordings.get(channel)
            if not rec:
                raise ValueError("There is no active recording for this channel.")
            if rec.get("stop_requested"):
                return {"ok": True, "message": "Recording is already stopping; files are being closed."}
            rec["stop_requested"] = True
            auto_enabled = False
            if manual:
                rec["manual_stop"] = True
                row = next((x for x in self.config.get("channels", [])
                            if channel_ref(x.get("platform", "kick"), x.get("name", "")) == channel), None)
                auto_enabled = bool(row and row.get("auto_record")
                                    and self.config.get("monitoring_enabled"))
            rt = self.runtime.setdefault(channel, {})
            rt["status"] = "stopping"
            self._archive_cache_time = 0.0

        def signal_children() -> None:
            self._signal_process(rec.get("video_proc"), timeout=10)
            self._signal_process(rec.get("chat_proc"), timeout=8)

        threading.Thread(target=signal_children, name=f"Stop-{channel}", daemon=True).start()
        if manual and auto_enabled:
            message = "Stop requested. After the current archive closes, Auto will start a new recording in a separate folder."
        else:
            message = "Stop requested; files are being closed."
        return {"ok": True, "message": message}

    @staticmethod
    def _live_dvr_is_ready(session_dir: Path) -> bool:
        """Return whether the live archive has a playable first HLS byte-range segment."""
        manifest = Path(session_dir) / "live.m3u8"
        ts_path = Path(session_dir) / "video.ts"
        if not manifest.is_file() or not ts_path.is_file():
            return False
        try:
            raw = read_text_shared_delete(manifest, encoding="utf-8", errors="replace")
            return (raw.lstrip().startswith("#EXTM3U") and "#EXTINF:" in raw
                    and "#EXT-X-BYTERANGE:" in raw and "video.ts" in raw
                    and ts_path.stat().st_size > 1024)
        except (OSError, UnicodeError):
            return False

    def _record_watch(self, channel: str, rec: dict[str, Any]) -> None:
        source_proc = rec["video_proc"]
        packager_proc = rec.get("packager_proc")
        chat_proc = rec["chat_proc"]
        while not self.stop_event.wait(0.7):
            if not rec["video_first"]:
                try:
                    if rec["video_path"].is_file() and rec["video_path"].stat().st_size > 0:
                        rec["video_first"] = True
                        first_video_utc = iso_utc()
                        rec["started_at"] = first_video_utc
                        rec["started_monotonic"] = time.monotonic()
                        rec["metadata"]["video"]["first_bytes_observed_utc"] = first_video_utc
                        self._save_record_metadata(rec)
                        self._archive_cache_time = 0.0
                        self._add_log(channel, "First video bytes received; recording timer started. Live DVR is preparing.")
                except OSError:
                    pass
            if not rec.get("live_ready") and self._live_dvr_is_ready(Path(rec["session_dir"])):
                rec["live_ready"] = True
                with self.lock:
                    if self.recordings.get(channel) is rec and not rec.get("stop_requested"):
                        self.runtime.setdefault(channel, {})["status"] = "recording"
                self._archive_cache_time = 0.0
                self._add_log(channel, "Live DVR is ready; the first HLS segment is available.")
            if packager_proc and packager_proc.poll() is not None and source_proc.poll() is None:
                self._add_log(channel, f"DVR packager exited unexpectedly with code {packager_proc.returncode}; останавливаю источник.")
                self._signal_process(source_proc, timeout=8)
                break
            if source_proc.poll() is not None:
                pump = rec.get("pump_thread")
                if pump and pump.is_alive():
                    pump.join(timeout=20)
                if packager_proc and packager_proc.poll() is None:
                    try:
                        packager_proc.wait(timeout=25)
                    except subprocess.TimeoutExpired:
                        self._add_log(channel, "DVR packager did not exit after the source closed; stopping it forcefully.")
                        try: packager_proc.terminate()
                        except Exception: pass
                        try: packager_proc.wait(timeout=4)
                        except Exception:
                            try: packager_proc.kill()
                            except Exception: pass
                if chat_proc.poll() is None:
                    self._add_log(channel, "Video stream ended; stopping the chat collector.")
                    self._signal_process(chat_proc, timeout=8)
                break
            if chat_proc.poll() is not None and not rec.get("chat_exit_logged"):
                rec["chat_exit_logged"] = True
                self._add_log(channel, f"{rec.get('chat_kind', 'Chat collector')} exited with code {chat_proc.returncode}; video recording continues.")
        self._finalize_recording(channel, rec)

    def _finalize_recording(self, channel: str, rec: dict[str, Any]) -> None:
        with self.lock:
            if rec.get("finalizing"):
                return
            rec["finalizing"] = True
        # Stop Streamlink first. EOF is then forwarded to FFmpeg, which flushes the
        # last HLS byte-range and writes EXT-X-ENDLIST before final MP4 remux begins.
        source_proc = rec.get("video_proc")
        packager_proc = rec.get("packager_proc")
        chat_proc = rec.get("chat_proc")
        if source_proc and source_proc.poll() is None:
            self._signal_process(source_proc, timeout=10)
        pump = rec.get("pump_thread")
        if pump and pump.is_alive():
            pump.join(timeout=20)
        if packager_proc and packager_proc.poll() is None:
            try:
                packager_proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                self._add_log(channel, "DVR packager did not exit normally; stopping the process.")
                try: packager_proc.terminate()
                except Exception: pass
                try: packager_proc.wait(timeout=4)
                except Exception:
                    try: packager_proc.kill()
                    except Exception: pass
        if chat_proc and chat_proc.poll() is None:
            self._signal_process(chat_proc, timeout=8)
        video_proc = source_proc
        rec["metadata"]["video"]["exit_code"] = video_proc.returncode if video_proc else None
        rec["metadata"]["video"]["packager_exit_code"] = packager_proc.returncode if packager_proc else None
        rec["metadata"]["chat"]["exit_code"] = chat_proc.returncode if chat_proc else None
        rec["metadata"]["stopped_utc"] = iso_utc()
        self._save_record_metadata(rec)
        ts_path = rec["video_path"]
        if ts_path.is_file() and ts_path.stat().st_size > 1024 * 1024:
            self._inspect_and_remux(rec)
        self._save_record_metadata(rec)
        should_restart_auto = False
        with self.lock:
            self.recordings.pop(channel, None)
            rt = self.runtime.setdefault(channel, {})
            rt["status"] = "live" if rt.get("is_live") else "offline"
            rt.pop("active_archive", None)
            current_row = next((x for x in self.config.get("channels", [])
                                if channel_ref(x.get("platform", "kick"), x.get("name", "")) == channel), None)
            should_restart_auto = bool(
                rec.get("manual_stop") and rt.get("is_live")
                and self.config.get("monitoring_enabled")
                and current_row and current_row.get("auto_record")
                and not self.stop_event.is_set()
            )
            self._archive_cache_time = 0.0
        self._add_log(channel, f"Recording finished. Archive saved: {rec['session_dir']}")
        if should_restart_auto:
            self._add_log(channel, "Manual recording stopped, but Auto remains enabled. Requesting a new check for the next archive.")
            self._queue_channel_check(channel)

    def _validate_mp4_output(self, mp4_path: Path) -> bool:
        """Return True only when the remuxed MP4 exists and has a readable video stream."""
        if not mp4_path.is_file() or mp4_path.stat().st_size <= 1024:
            return False
        ffprobe = str(self.config.get("ffprobe_path", ""))
        if not ffprobe or not Path(ffprobe).is_file():
            # FFmpeg's successful exit plus a non-trivial output is the fallback
            # when ffprobe has not been configured.
            return True
        try:
            cp = subprocess.run(
                [ffprobe, "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "stream=codec_type", "-of", "json", str(mp4_path)],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
            )
            if cp.returncode != 0:
                return False
            data = json.loads(cp.stdout or "{}")
            return any(item.get("codec_type") == "video" for item in (data.get("streams") or []))
        except Exception:
            return False

    def _probe_video_duration_seconds(self, video_path: Path) -> float | None:
        """Read the selected output video's duration so cards match what the player opens."""
        ffprobe = str(self.config.get("ffprobe_path", ""))
        if not ffprobe or not Path(ffprobe).is_file() or not video_path.is_file():
            return None
        try:
            cp = subprocess.run(
                [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "json", str(video_path)],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if cp.returncode != 0:
                return None
            value = (json.loads(cp.stdout or "{} ").get("format") or {}).get("duration")
            duration = float(value) if value is not None else None
            return duration if duration is not None and math.isfinite(duration) and duration >= 0 else None
        except (OSError, subprocess.SubprocessError, ValueError, TypeError, json.JSONDecodeError):
            return None

    def _remove_ts_after_successful_remux(self, ts_path: Path, video_metadata: dict[str, Any],
                                         channel: str) -> bool:
        """Remove the TS source only after a validated MP4 has been created."""
        try:
            if ts_path.exists():
                ts_path.unlink()
            video_metadata["file"] = "video.mp4"
            video_metadata["ts_file_removed"] = True
            video_metadata.pop("ts_remove_error", None)
            self._add_log(channel, "Source TS deleted: verified MP4 has been created.")
            return True
        except OSError as exc:
            video_metadata["ts_file_removed"] = False
            video_metadata["ts_remove_error"] = str(exc)
            self._add_log(channel, f"MP4 created, but the source TS could not be deleted: {exc}")
            return False

    def _inspect_and_remux(self, rec: dict[str, Any]) -> None:
        ts_path: Path = rec["video_path"]
        ffprobe = str(self.config.get("ffprobe_path", ""))
        ffmpeg = str(self.config.get("ffmpeg_path", ""))
        if ffprobe and Path(ffprobe).is_file():
            try:
                cp = subprocess.run([ffprobe, "-v", "error", "-show_entries", "format=duration",
                                     "-show_entries", "stream=width,height", "-of", "json", str(ts_path)],
                                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
                data = json.loads(cp.stdout or "{}")
                fmt = data.get("format") or {}
                streams = data.get("streams") or []
                rec["metadata"]["video"]["duration_seconds"] = float(fmt.get("duration")) if fmt.get("duration") else None
                for stream in streams:
                    if stream.get("width") and stream.get("height"):
                        rec["metadata"]["video"]["width"] = stream["width"]
                        rec["metadata"]["video"]["height"] = stream["height"]
                        break
            except Exception as exc:
                self._add_log(rec["channel"], f"Could not read video properties: {exc}")
        if self.config.get("auto_remux_mp4") and ffmpeg and Path(ffmpeg).is_file():
            mp4_path = ts_path.with_name("video.mp4")
            try:
                self._add_log(rec["channel"], "Remuxing TS to MP4 without re-encoding…")
                cp = subprocess.run([ffmpeg, "-y", "-hide_banner", "-i", str(ts_path), "-map", "0:v:0", "-map", "0:a:0?",
                                     "-c", "copy", "-movflags", "+faststart", str(mp4_path)],
                                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=1800)
                if cp.returncode == 0 and self._validate_mp4_output(mp4_path):
                    video_metadata = rec["metadata"]["video"]
                    video_metadata["mp4_file"] = "video.mp4"
                    mp4_duration = self._probe_video_duration_seconds(mp4_path)
                    if mp4_duration is not None:
                        video_metadata["duration_seconds"] = mp4_duration
                    self._add_log(rec["channel"], f"MP4 ready: {pretty_size(mp4_path.stat().st_size)}.")
                    self._remove_ts_after_successful_remux(ts_path, video_metadata, rec["channel"])
                else:
                    rec["metadata"]["video"]["remux_error"] = (cp.stderr or "FFmpeg failed or the MP4 did not pass validation")[-1200:]
                    if mp4_path.is_file():
                        try:
                            mp4_path.unlink()
                        except OSError as cleanup_exc:
                            self._add_log(rec["channel"], f"Could not delete incomplete MP4: {cleanup_exc}")
                    self._add_log(rec["channel"], "Could not create a valid MP4; source TS was retained.")
            except Exception as exc:
                rec["metadata"]["video"]["remux_error"] = str(exc)
                self._add_log(rec["channel"], f"FFmpeg error: {exc}")

    @staticmethod
    def _merge_timestamp_ms(value: Any) -> int | None:
        if isinstance(value, (int, float)):
            number = float(value)
            if number > 1e14:
                return int(number / 1000)
            if number > 1e11:
                return int(number)
            if number > 1e9:
                return int(number * 1000)
            return None
        if isinstance(value, str) and value.strip():
            try:
                parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.astimezone()
                return int(parsed.timestamp() * 1000)
            except (ValueError, OverflowError, OSError):
                return None
        return None

    @staticmethod
    def _merge_title_key(value: str) -> str:
        normalized = str(value or "").casefold().strip()
        normalized = re.sub(r"[^\w]+", " ", normalized, flags=re.UNICODE)
        return " ".join(normalized.split())

    def merge_suggestions(self) -> list[dict[str, Any]]:
        """Find completed MP4 archives that look like consecutive parts of one stream."""
        archives = self.list_archives(limit=5000)
        eligible = []
        already_merged_sets: set[tuple[str, ...]] = set()
        for item in archives:
            if not item.get("completed") or item.get("recording") or item.get("stopping"):
                continue
            if item.get("video_name") != "video.mp4" or not item.get("title"):
                continue
            try:
                meta_path = self._archive_session_dir(str(item["key"])) / "metadata.json"
                meta = load_json(meta_path, {}) or {}
                # A merged output is already a complete timeline, not another
                # source segment to be suggested for a second merge.
                if meta.get("merge"):
                    source_keys = meta.get("merge", {}).get("source_archives") or []
                    if len(source_keys) >= 2:
                        already_merged_sets.add(tuple(sorted(str(x) for x in source_keys)))
                    continue
                started_ms = self._merge_timestamp_ms(meta.get("capture_started_utc") or meta.get("capture_started_local"))
                stopped_ms = self._merge_timestamp_ms(meta.get("stopped_utc"))
                duration = (meta.get("video") or {}).get("duration_seconds") or item.get("duration")
                duration = float(duration) if duration is not None else None
                if started_ms is None or not duration or duration <= 0:
                    continue
                if stopped_ms is None:
                    stopped_ms = started_ms + int(duration * 1000)
                eligible.append({**item, "_meta": meta, "_start_ms": started_ms,
                                 "_stop_ms": max(stopped_ms, started_ms), "_duration": duration,
                                 "_title_key": self._merge_title_key(item.get("title", ""))})
            except (OSError, ValueError, TypeError):
                continue

        buckets: dict[tuple[str, str, str, str], list[dict[str, Any]]] = {}
        for item in eligible:
            local_start = datetime.fromtimestamp(item["_start_ms"] / 1000).date().isoformat()
            key = (str(item.get("platform") or ""), str(item.get("channel") or "").casefold(),
                   local_start, item["_title_key"])
            buckets.setdefault(key, []).append(item)

        suggestions = []
        for bucket in buckets.values():
            bucket.sort(key=lambda x: (x["_start_ms"], x["key"]))
            group = []
            for item in bucket:
                if group and (item["_start_ms"] - group[-1]["_stop_ms"]) > 2 * 60 * 60 * 1000:
                    if len(group) >= 2:
                        suggestions.append(group)
                    group = []
                group.append(item)
            if len(group) >= 2:
                suggestions.append(group)

        result = []
        for group in suggestions:
            source_set = tuple(sorted(str(x.get("key") or "") for x in group))
            if source_set in already_merged_sets:
                continue
            parts = []
            for item in group:
                parts.append({"key": item["key"], "title": item["title"], "folder": item["folder"],
                              "started": item.get("started"), "duration_seconds": item["_duration"],
                              "duration": self._format_duration(item["_duration"]),
                              "video_size": item.get("video_size", ""), "messages": item.get("messages", 0)})
            result.append({"channel": group[0]["channel"], "platform": group[0]["platform_label"],
                           "title": group[0]["title"], "date": datetime.fromtimestamp(group[0]["_start_ms"] / 1000).strftime("%d.%m.%Y"),
                           "parts": parts, "total_duration_seconds": sum(x["duration_seconds"] for x in parts)})
        result.sort(key=lambda x: x["parts"][0].get("started") or "", reverse=True)
        return result

    @staticmethod
    def _format_duration(seconds: float) -> str:
        value = max(0, int(seconds))
        hours, remainder = divmod(value, 3600)
        minutes, secs = divmod(remainder, 60)
        return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"

    def merge_archives(self, keys: list[str]) -> dict[str, Any]:
        if not isinstance(keys, list) or len(keys) < 2 or len(keys) > 20:
            raise ValueError("Выбери от 2 до 20 частей одной трансляции.")
        if len(set(keys)) != len(keys):
            raise ValueError("В списке есть повторяющиеся записи.")
        records = []
        for key in keys:
            session_dir = self._archive_session_dir(str(key))
            metadata = load_json(session_dir / "metadata.json", {}) or {}
            if not metadata.get("stopped_utc"):
                raise ValueError("Можно объединять только завершённые записи.")
            video_path = session_dir / "video.mp4"
            if not video_path.is_file():
                raise ValueError(f"В записи «{session_dir.name}» нет готового video.mp4. Сначала создай MP4.")
            start_ms = self._merge_timestamp_ms(metadata.get("capture_started_utc") or metadata.get("capture_started_local"))
            if start_ms is None:
                raise ValueError(f"Не удалось определить время начала записи «{session_dir.name}».")
            duration_value = (metadata.get("video") or {}).get("duration_seconds")
            try:
                duration = float(duration_value) if duration_value is not None else None
            except (TypeError, ValueError):
                duration = None
            if duration is not None and (not math.isfinite(duration) or duration <= 0):
                duration = None
            records.append({"key": str(key), "dir": session_dir, "meta": metadata,
                            "video": video_path, "start_ms": start_ms, "duration": duration})

        records.sort(key=lambda x: (x["start_ms"], x["key"]))
        first_meta = records[0]["meta"]
        first_stream = first_meta.get("stream") or {}
        first_title = str(first_stream.get("title") or first_meta.get("title") or "").strip()
        first_platform = str(first_meta.get("platform_key") or first_meta.get("platform") or "").casefold()
        first_channel = str(first_meta.get("channel") or "").casefold()
        first_date = datetime.fromtimestamp(records[0]["start_ms"] / 1000).date()
        for record in records:
            meta = record["meta"]
            stream = meta.get("stream") or {}
            title = str(stream.get("title") or meta.get("title") or "").strip()
            platform = str(meta.get("platform_key") or meta.get("platform") or "").casefold()
            channel = str(meta.get("channel") or "").casefold()
            date = datetime.fromtimestamp(record["start_ms"] / 1000).date()
            if platform != first_platform or channel != first_channel or date != first_date:
                raise ValueError("Все части должны относиться к одному каналу, платформе и дате.")
            if self._merge_title_key(title) != self._merge_title_key(first_title):
                raise ValueError("Названия стримов отличаются. Автоматическое объединение отменено.")

        ffmpeg = str(self.config.get("ffmpeg_path") or "")
        ffprobe = str(self.config.get("ffprobe_path") or "")
        if not ffmpeg or not Path(ffmpeg).is_file() or not ffprobe or not Path(ffprobe).is_file():
            raise ValueError("Для объединения нужны FFmpeg и FFprobe. Проверь пути в Settings.")

        # Probe all source files concurrently. One compact FFprobe call now
        # validates stream compatibility and supplies a missing duration, instead
        # of doing a separate serial duration probe followed by another probe.
        def probe_merge_record(record: dict[str, Any]) -> tuple[list[tuple[Any, ...]], float | None]:
            cp = subprocess.run(
                [ffprobe, "-v", "error", "-show_entries",
                 "stream=codec_type,codec_name,profile,width,height,pix_fmt,sample_rate,channels,channel_layout:format=duration",
                 "-of", "json", str(record["video"])],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if cp.returncode != 0:
                raise ValueError(f"FFprobe не смог прочитать «{record['dir'].name}».")
            probe_data = json.loads(cp.stdout or "{}")
            streams = probe_data.get("streams") or []
            signature = [
                (x.get("codec_type"), x.get("codec_name"), x.get("profile"), x.get("width"),
                 x.get("height"), x.get("pix_fmt"), x.get("sample_rate"), x.get("channels"),
                 x.get("channel_layout"))
                for x in streams if x.get("codec_type") in {"video", "audio"}
            ]
            if not any(item[0] == "video" for item in signature):
                raise ValueError(f"В «{record['dir'].name}» не найдена видеодорожка.")
            raw_duration = (probe_data.get("format") or {}).get("duration")
            try:
                probed_duration = float(raw_duration) if raw_duration is not None else None
            except (TypeError, ValueError):
                probed_duration = None
            if probed_duration is not None and (not math.isfinite(probed_duration) or probed_duration <= 0):
                probed_duration = None
            return signature, probed_duration

        probe_workers = max(1, min(4, len(records)))
        with ThreadPoolExecutor(max_workers=probe_workers, thread_name_prefix="merge-probe") as pool:
            futures = {pool.submit(probe_merge_record, record): record for record in records}
            for future in as_completed(futures):
                record = futures[future]
                signature, probed_duration = future.result()
                record["stream_signature"] = signature
                if record["duration"] is None:
                    if probed_duration is None:
                        raise ValueError(f"Не удалось определить длительность «{record['dir'].name}».")
                    record["duration"] = probed_duration

        signatures = [record["stream_signature"] for record in records]
        if any(signature != signatures[0] for signature in signatures[1:]):
            raise ValueError("У частей разные параметры видео или аудио. Безопасное объединение без перекодирования невозможно.")

        root = Path(self.config.get("archive_root") or DEFAULT_ROOT).expanduser().resolve()
        # Save the merged archive in exactly the same channel directory as its
        # source parts. Reconstructing this path from platform metadata can
        # create a second, differently-cased platform folder on Windows.
        channel_dir = records[0]["dir"].parent.resolve()
        if any(record["dir"].parent.resolve() != channel_dir for record in records[1:]):
            raise ValueError("Исходные записи находятся в разных папках. Объединение отменено.")
        stamp = datetime.fromtimestamp(records[0]["start_ms"] / 1000).strftime("%d.%m.%Y %H-%M")
        base = safe_archive_folder_title(f"MERGED - {first_title} - {stamp}", "Merged stream")
        output_dir = channel_dir / base
        suffix = 2
        while output_dir.exists():
            output_dir = channel_dir / f"{base} ({suffix})"
            suffix += 1
        output_dir.mkdir(parents=False, exist_ok=False)
        list_path = output_dir / "concat-list.txt"
        output_video = output_dir / "video.mp4"
        try:
            concat_lines = []
            for record in records:
                escaped = record["video"].resolve().as_posix().replace("'", "'\\''")
                concat_lines.append(f"file '{escaped}'")
            list_path.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")
            cp = subprocess.run([ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-f", "concat",
                                 "-safe", "0", "-i", str(list_path), "-map", "0", "-c", "copy",
                                 "-movflags", "+faststart", str(output_video)],
                                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=7200,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if cp.returncode != 0 or not output_video.is_file() or output_video.stat().st_size < 1024:
                raise ValueError((cp.stderr or "FFmpeg не смог объединить записи.")[-1800:])
            duration = self._probe_video_duration_seconds(output_video)
            if not duration:
                raise ValueError("Объединённый файл создан, но FFprobe не смог проверить его длительность.")

            first_video_meta = dict(first_meta.get("video") or {})
            first_video_meta.update({"file": "video.mp4", "mp4_file": "video.mp4", "duration_seconds": duration,
                                     "merged_parts": len(records), "ts_file_removed": False})
            first_video_meta.pop("live_dvr", None)
            first_anchor = first_video_meta.get("first_bytes_observed_utc") or first_meta.get("capture_started_utc")
            first_anchor_ms = self._merge_timestamp_ms(first_anchor) or records[0]["start_ms"]

            chat_output = output_dir / "chat.jsonl"
            total_offset = 0.0
            message_count = 0
            with chat_output.open("w", encoding="utf-8", newline="\n") as out:
                for record in records:
                    source_meta = record["meta"]
                    source_video = source_meta.get("video") or {}
                    source_anchor = self._merge_timestamp_ms(source_video.get("first_bytes_observed_utc") or
                                                              source_meta.get("capture_started_utc") or
                                                              source_meta.get("capture_started_local")) or record["start_ms"]
                    chat_path = record["dir"] / "chat.jsonl"
                    if chat_path.is_file():
                        with chat_path.open("r", encoding="utf-8-sig", errors="replace") as source:
                            for line in source:
                                raw = line.strip()
                                if not raw:
                                    continue
                                try:
                                    item = json.loads(raw)
                                except json.JSONDecodeError:
                                    continue
                                if not isinstance(item, dict):
                                    continue
                                stamp_value = next((item.get(k) for k in ("timestamp", "timestamp_ms", "created_at", "createdAt", "time", "ts") if item.get(k) is not None), None)
                                original_ms = self._merge_timestamp_ms(stamp_value)
                                if original_ms is not None:
                                    mapped_ms = first_anchor_ms + int(total_offset * 1000) + (original_ms - source_anchor)
                                    item["timestamp"] = mapped_ms
                                out.write(json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n")
                                message_count += 1
                    total_offset += record["duration"]

            merged_meta = json.loads(json.dumps(first_meta, ensure_ascii=False))
            merged_meta["folder_name"] = output_dir.name
            merged_meta["capture_started_utc"] = datetime.fromtimestamp(first_anchor_ms / 1000, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            merged_meta["capture_started_local"] = datetime.fromtimestamp(first_anchor_ms / 1000).astimezone().isoformat(timespec="milliseconds")
            merged_meta["stopped_utc"] = records[-1]["meta"].get("stopped_utc") or iso_utc()
            merged_meta["video"] = first_video_meta
            merged_meta["chat"] = dict(merged_meta.get("chat") or {})
            merged_meta["chat"].update({"file": "chat.jsonl", "merged_parts": len(records), "message_count": message_count,
                                          "timestamp_unit": "Unix milliseconds"})
            merged_meta["merge"] = {"source_archives": [x["key"] for x in records], "created_utc": iso_utc(),
                                     "method": "FFmpeg concat demuxer, stream copy", "originals_preserved": True}
            atomic_json(output_dir / "metadata.json", merged_meta)
            list_path.unlink(missing_ok=True)
        except Exception:
            shutil.rmtree(output_dir, ignore_errors=True)
            raise

        with self.lock:
            self._archive_cache_time = 0.0
        self._add_log("manager", f"Объединено {len(records)} частей стрима «{first_title}» в {output_dir}.")
        return {"ok": True, "message": f"Объединено {len(records)} частей. Исходные записи сохранены.",
                "key": "/".join(output_dir.relative_to(root).parts), "duration_seconds": duration,
                "size": pretty_size(output_video.stat().st_size), "messages": message_count}

    def remux_archive(self, key: str) -> dict[str, Any]:
        ts_path = self.archive_file(key, "video.ts")
        with self.lock:
            if any(rec["session_dir"].resolve() == ts_path.parent.resolve() for rec in self.recordings.values()):
                raise ValueError("This stream is still recording. MP4 creation will be available after it stops.")
        mp4_path = ts_path.with_name("video.mp4")
        ffmpeg = str(self.config.get("ffmpeg_path", ""))
        if not ffmpeg or not Path(ffmpeg).is_file():
            raise ValueError("FFmpeg was not found. Set its path in Settings.")
        if ts_path.stat().st_size < 1024 * 1024:
            raise ValueError("The TS file is too small or the recording has not finished yet.")
        cp = subprocess.run([ffmpeg, "-y", "-hide_banner", "-i", str(ts_path), "-map", "0:v:0", "-map", "0:a:0?",
                             "-c", "copy", "-movflags", "+faststart", str(mp4_path)],
                            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=1800)
        if cp.returncode != 0 or not self._validate_mp4_output(mp4_path):
            if mp4_path.is_file():
                try:
                    mp4_path.unlink()
                except OSError:
                    pass
            raise ValueError((cp.stderr or "FFmpeg could not create a valid MP4 containing a video stream.")[-1500:])
        meta_path = ts_path.with_name("metadata.json")
        metadata = load_json(meta_path, {}) or {}
        video_metadata = metadata.setdefault("video", {})
        video_metadata["mp4_file"] = "video.mp4"
        video_metadata["remuxed_utc"] = iso_utc()
        mp4_duration = self._probe_video_duration_seconds(mp4_path)
        if mp4_duration is not None:
            video_metadata["duration_seconds"] = mp4_duration
        self._remove_ts_after_successful_remux(ts_path, video_metadata,
                                               str(metadata.get("channel") or key.split("/")[0]))
        atomic_json(meta_path, metadata)
        with self.lock:
            self._archive_cache_time = 0
        self._add_log(key.split("/")[-2] if len(key.split("/")) == 3 else key.split("/")[0],
                      f"Created MP4 for archive {key} ({pretty_size(mp4_path.stat().st_size)}).")
        ts_removed = bool(video_metadata.get("ts_file_removed"))
        message = ("MP4 created without re-encoding; source TS deleted."
                   if ts_removed else
                   "MP4 created without re-encoding, but the source TS could not be deleted.")
        return {"ok": True, "message": message, "size": pretty_size(mp4_path.stat().st_size),
                "ts_removed": ts_removed}

    @staticmethod
    def _age_label(seconds: float | None) -> str:
        if seconds is None:
            return "not yet"
        value = max(0, int(seconds))
        if value < 60:
            return f"{value}s ago"
        if value < 3600:
            return f"{value // 60}m ago"
        return f"{value // 3600}h {(value % 3600) // 60}m ago"

    def _recording_health_snapshot(self, ref: str, rec: dict[str, Any], now_mono: float) -> dict[str, Any]:
        """Read-only health snapshot. It never signals or stops a recording process."""
        track = rec.setdefault("_health_track", {})

        def sample_file(path: Path, key: str) -> tuple[int, float | None]:
            try:
                file_stat = path.stat()
                size = int(file_stat.st_size)
                modified_age = max(0.0, time.time() - float(file_stat.st_mtime))
            except OSError:
                size = 0
                modified_age = 0.0
            previous = track.get(f"{key}_size")
            if previous is None:
                track[f"{key}_size"] = size
                if size > 0:
                    # If the dashboard is opened mid-recording, use the actual
                    # file modification time rather than pretending it just grew.
                    track[f"{key}_growth_at"] = now_mono - modified_age
            elif size > int(previous):
                track[f"{key}_growth_at"] = now_mono
                track[f"{key}_size"] = size
            elif size < int(previous):
                # A truncate/recreate should reset the activity baseline, not look stalled.
                track[f"{key}_growth_at"] = now_mono if size > 0 else None
                track[f"{key}_size"] = size
            growth_at = track.get(f"{key}_growth_at")
            age = max(0.0, now_mono - float(growth_at)) if growth_at is not None else None
            return size, age

        video_size, video_age = sample_file(Path(rec["video_path"]), "video")
        chat_size, chat_age = sample_file(Path(rec["chat_path"]), "chat")
        started_monotonic = rec.get("started_monotonic")
        elapsed = (max(0.0, now_mono - float(started_monotonic))
                   if started_monotonic is not None else 0.0)
        startup_monotonic = float(rec.get("startup_monotonic", now_mono))
        startup_elapsed = max(0.0, now_mono - startup_monotonic)
        source_proc = rec.get("video_proc")
        packager_proc = rec.get("packager_proc")
        chat_proc = rec.get("chat_proc")
        source_code = source_proc.poll() if source_proc is not None else None
        packager_code = packager_proc.poll() if packager_proc is not None else None
        chat_code = chat_proc.poll() if chat_proc is not None else None
        source_alive = source_proc is not None and source_code is None
        packager_alive = packager_proc is not None and packager_code is None
        chat_alive = chat_proc is not None and chat_code is None
        closing = bool(rec.get("stop_requested") or rec.get("finalizing"))

        if closing:
            video_state, video_label, video_tone = "closing", "Closing recording", "muted"
            video_detail = f"{pretty_size(video_size)} captured"
        elif not packager_alive:
            video_state, video_label, video_tone = "error", "FFmpeg DVR stopped", "bad"
            video_detail = f"Exit code {packager_code}; recording health needs attention"
        elif not source_alive:
            video_state, video_label, video_tone = "error", "Streamlink stopped", "bad"
            video_detail = f"Exit code {source_code}; source process is no longer running"
        elif video_size <= 0:
            if startup_elapsed < 60:
                video_state, video_label, video_tone = "starting", "Waiting for video data", "starting"
                video_detail = f"Streamlink and FFmpeg running · waiting {int(startup_elapsed)}s for first video bytes"
            else:
                video_state, video_label, video_tone = "warning", "No video data yet", "warn"
                video_detail = f"No bytes received after {int(startup_elapsed)}s"
        elif video_age is not None and video_age > 60:
            video_state, video_label, video_tone = "warning", "Video file is not growing", "warn"
            video_detail = f"Last growth {self._age_label(video_age)} · {pretty_size(video_size)} captured"
        else:
            video_state, video_label, video_tone = "healthy", "Video is growing", "good"
            video_detail = f"Streamlink and FFmpeg running · {pretty_size(video_size)} · last growth {self._age_label(video_age)}"

        if closing:
            chat_state, chat_label, chat_tone = "closing", "Chat collector closing", "muted"
            chat_detail = f"{pretty_size(chat_size)} saved"
        elif chat_proc is None:
            chat_state, chat_label, chat_tone = "unknown", "Chat collector unavailable", "warn"
            chat_detail = "No chat process handle is available"
        elif not chat_alive:
            chat_state, chat_label, chat_tone = "stopped", "Chat collector stopped", "warn"
            chat_detail = f"Exit code {chat_code} · {pretty_size(chat_size)} saved; video continues independently"
        elif chat_size <= 0:
            chat_state, chat_label, chat_tone = "waiting", "Chat collector running", "good"
            chat_detail = "Waiting for the first message; a quiet chat is normal"
        else:
            chat_state, chat_label, chat_tone = "healthy", "Chat collector running", "good"
            chat_detail = f"{pretty_size(chat_size)} saved · last message {self._age_label(chat_age)}"

        overall = "warning" if video_tone == "bad" or video_tone == "warn" or chat_tone == "warn" else (
            "starting" if video_tone == "starting" else "healthy")
        platform = str(rec.get("platform") or "")
        return {
            "ref": ref, "platform": platform,
            "platform_label": PLATFORM_LABELS.get(platform, platform.upper()),
            "channel": str(rec.get("channel_name") or ref),
            "elapsed_seconds": elapsed,
            "video": {"state": video_state, "label": video_label, "tone": video_tone,
                      "detail": video_detail, "bytes": video_size},
            "chat": {"state": chat_state, "label": chat_label, "tone": chat_tone,
                     "detail": chat_detail, "bytes": chat_size},
            "overall": overall,
        }

    def _disk_status(self) -> dict[str, Any]:
        """Return free-space information for the volume containing the archive root."""
        root_text = str(self.config.get("archive_root") or DEFAULT_ROOT)
        root = Path(root_text).expanduser()
        probe = root
        try:
            while not probe.exists() and probe.parent != probe:
                probe = probe.parent
            if not probe.exists():
                probe = Path.cwd()
            usage = shutil.disk_usage(str(probe))
            total = int(usage.total)
            free = int(usage.free)
            free_ratio = (free / total) if total else 0.0
            if free < 5 * 1024 ** 3 or free_ratio < 0.03:
                level, label = "critical", "Very low free space"
            elif free < 20 * 1024 ** 3 or free_ratio < 0.10:
                level, label = "warning", "Low free space"
            else:
                level, label = "good", "Storage available"
            return {
                "ok": True, "archive_root": root_text,
                "volume": root.drive or probe.anchor or str(probe),
                "free_bytes": free, "total_bytes": total,
                "used_percent": round((1.0 - free_ratio) * 100.0, 1),
                "free": pretty_size(free), "total": pretty_size(total),
                "level": level, "label": label,
                "note": "Monitoring only. Recording is never stopped automatically due to free-space level.",
            }
        except (OSError, ValueError) as exc:
            return {"ok": False, "archive_root": root_text,
                    "error": f"Could not read disk information: {type(exc).__name__}",
                    "note": "Disk monitoring is read-only and does not affect recording."}

    def state(self) -> dict[str, Any]:
        now_mono = time.monotonic()
        with self.lock:
            channels = []
            for row in self.config.get("channels", []):
                platform = normalize_platform(row.get("platform", "kick"))
                name = row["name"]
                ref = channel_ref(platform, name)
                rt = dict(self.runtime.get(ref, {}))
                rec = self.recordings.get(ref)
                stopping = bool(rec and rec.get("stop_requested"))
                recording = bool(rec and not stopping)
                preparing = bool(recording and not rec.get("live_ready"))
                effective_status = ("stopping" if stopping else
                                    "preparing" if preparing else
                                    "recording" if recording else rt.get("status", "idle"))
                channels.append({**row, **rt, "ref": ref, "platform": platform,
                                 "status": effective_status, "recording": recording,
                                 "preparing": preparing, "live_ready": bool(rec and rec.get("live_ready")),
                                 "stopping": stopping,
                                 "archive": str(rec["session_dir"]) if rec else rt.get("active_archive")})
            monitoring = bool(self.config.get("monitoring_enabled"))
            active_count = len(self.recordings)
            recording_health = [self._recording_health_snapshot(ref, rec, now_mono)
                                for ref, rec in self.recordings.items()]
            settings = {k: v for k, v in self.config.items()
                        if k not in {"channels", "reyohoho_token_protected"}}
            settings["reyohoho_token_set"] = bool(self.config.get("reyohoho_token_protected"))
            settings["reyohoho_last_test"] = dict(self._reyohoho_last_test) if self._reyohoho_last_test else None
        archives = self.list_archives(limit=100)
        return {"monitoring": monitoring, "channels": channels, "archives": archives,
                "active_recordings": active_count, "recording_health": recording_health,
                "disk": self._disk_status(), "settings": settings,
                "tools": self.tool_status(), "logs": self.recent_logs()}

    def tool_status(self) -> dict[str, Any]:
        result = {}
        for key, name in (("streamlink_path", "streamlink"), ("chat_downloader_path", "chat_downloader"),
                          ("chrome_path", "chrome"), ("ffmpeg_path", "ffmpeg"), ("ffprobe_path", "ffprobe")):
            path = str(self.config.get(key, ""))
            result[name] = {"path": path, "ok": bool(path and Path(path).is_file())}
        return result

    def recent_logs(self) -> list[dict[str, Any]]:
        with self.lock:
            result = []
            for channel, lines in self.logs.items():
                for line in lines[-30:]:
                    result.append({"channel": channel, "line": line})
            return result[-120:]

    def channel_logs(self, channel: str) -> list[str]:
        with self.lock:
            return list(self.logs.get(channel, []))

    def _probe_active_video_dimensions(self, active_rec: dict[str, Any], video_path: Path, video_size: int) -> tuple[int | None, int | None]:
        """Read the actual dimensions of a growing TS file, throttled per active recording."""
        metadata = active_rec.get("metadata") or {}
        video_meta = metadata.get("video") or {}
        stored_width = video_meta.get("width")
        stored_height = video_meta.get("height")
        if stored_width and stored_height:
            return int(stored_width), int(stored_height)

        cached_width = active_rec.get("_live_video_width")
        cached_height = active_rec.get("_live_video_height")
        if cached_width and cached_height:
            return int(cached_width), int(cached_height)

        now = time.monotonic()
        last_probe = float(active_rec.get("_live_resolution_probe_at") or 0.0)
        if now - last_probe < 8.0 or video_size < 512 * 1024:
            return None, None
        # Set the throttle before calling ffprobe so concurrent UI refreshes cannot
        # start multiple probes against the same growing file.
        active_rec["_live_resolution_probe_at"] = now
        ffprobe = str(self.config.get("ffprobe_path") or "")
        if not ffprobe or not Path(ffprobe).is_file() or not video_path.is_file():
            return None, None
        try:
            cp = subprocess.run(
                [ffprobe, "-v", "error", "-analyzeduration", "2000000", "-probesize", "5000000",
                 "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "json", str(video_path)],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=4,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if cp.returncode != 0:
                return None, None
            streams = json.loads(cp.stdout or "{}").get("streams") or []
            for stream in streams:
                width, height = stream.get("width"), stream.get("height")
                if width and height:
                    active_rec["_live_video_width"] = int(width)
                    active_rec["_live_video_height"] = int(height)
                    return int(width), int(height)
        except (OSError, subprocess.SubprocessError, ValueError, TypeError, json.JSONDecodeError):
            return None, None
        return None, None

    STORYBOARD_INTERVAL_SECONDS = 2.0
    STORYBOARD_WIDTH = 320
    STORYBOARD_HEIGHT = 180
    STORYBOARD_COLUMNS = 10
    STORYBOARD_ROWS = 10
    STORYBOARD_FRAMES_PER_SHEET = STORYBOARD_COLUMNS * STORYBOARD_ROWS

    def _storyboard_source_path(self, session_dir: Path) -> Path:
        """Return the completed archive MP4 used to build its seek-preview storyboard."""
        return session_dir / "video.mp4"

    def _read_current_storyboard(self, session_dir: Path, video_path: Path) -> dict[str, Any] | None:
        """Read a storyboard only when it was generated from the current MP4 version."""
        index_path = session_dir / "storyboard" / "index.json"
        try:
            stat = video_path.stat()
            index = load_json(index_path, {})
            if (not isinstance(index, dict) or index.get("format_version") != 1
                    or index.get("processing_version") != 3):
                return None
            source = index.get("source") or {}
            if (int(source.get("size_bytes") or -1) != stat.st_size
                    or int(source.get("mtime_ns") or -1) != stat.st_mtime_ns):
                return None
            sheets = index.get("sheets")
            if not isinstance(sheets, list) or not sheets:
                return None
            for sheet in sheets:
                if not isinstance(sheet, dict):
                    return None
                filename = str(sheet.get("file") or "")
                if not re.fullmatch(r"\d{6}\.(?:webp|jpg)", filename):
                    return None
                image_path = (index_path.parent / filename).resolve()
                if index_path.parent.resolve() not in image_path.parents or not image_path.is_file():
                    return None
            if int(index.get("frame_count") or 0) <= 0:
                return None
            return index
        except (OSError, TypeError, ValueError, AttributeError):
            return None

    def _queue_archive_storyboard(self, key: str) -> dict[str, Any]:
        """Queue one completed local MP4, deduplicating requests from startup and the player."""
        try:
            session_dir = self._archive_session_dir(key)
            metadata = load_json(session_dir / "metadata.json", {}) or {}
            if not isinstance(metadata, dict) or not metadata.get("stopped_utc"):
                return {"state": "unavailable", "reason": "recording_not_completed"}
            with self.lock:
                active = any(rec["session_dir"].resolve() == session_dir.resolve()
                             for rec in self.recordings.values())
            if active:
                return {"state": "unavailable", "reason": "recording_active"}
            video_path = self._storyboard_source_path(session_dir)
            if not video_path.is_file():
                return {"state": "unavailable", "reason": "mp4_not_found"}
            index = self._read_current_storyboard(session_dir, video_path)
            if index is not None:
                with self.lock:
                    self._storyboard_status[key] = {"state": "ready", "frame_count": index.get("frame_count"),
                                                     "sheet_count": len(index.get("sheets") or [])}
                return {"state": "ready", "manifest": index}
            with self.lock:
                current = self._storyboard_status.get(key) or {}
                state = current.get("state")
                retry_at = float(current.get("retry_at") or 0)
                if state in {"queued", "generating", "cancelling", "finalizing"}:
                    return {"state": state}
                if state == "error" and time.monotonic() < retry_at:
                    return {"state": "error", "error": current.get("error") or "Storyboard generation failed."}
                if key not in self._storyboard_queued:
                    self._storyboard_queued.add(key)
                    self._storyboard_status[key] = {"state": "queued", "queued_at": time.monotonic()}
                    self._storyboard_queue.put((key, str(session_dir)))
            return {"state": "queued"}
        except FileNotFoundError:
            return {"state": "unavailable", "reason": "archive_not_found"}
        except Exception as exc:
            return {"state": "error", "error": str(exc)}

    def _queue_storyboard_for_session(self, session_dir: Path) -> None:
        """Queue a freshly completed archive without changing its metadata/configuration."""
        try:
            root = Path(self.config.get("archive_root") or DEFAULT_ROOT).expanduser().resolve()
            key = "/".join(session_dir.resolve().relative_to(root).parts)
            result = self._queue_archive_storyboard(key)
            if result.get("state") == "queued":
                self._add_log("manager", f"Storyboard generation queued for {session_dir.name}.")
        except (OSError, ValueError):
            return

    def _queue_existing_storyboards_after_recovery(self) -> None:
        """Backfill all already-completed local MP4 archives after crash recovery settles."""
        recovery = getattr(self, "recovery_thread", None)
        if recovery and recovery.is_alive():
            recovery.join()
        if self.stop_event.is_set():
            return
        root = Path(self.config.get("archive_root") or DEFAULT_ROOT).expanduser().resolve()
        if not root.is_dir():
            return
        try:
            candidates = list(root.rglob("metadata.json"))
            candidates.sort(key=lambda path: path.parent.stat().st_mtime if path.parent.exists() else 0,
                            reverse=True)
        except OSError:
            return
        queued = 0
        for meta_path in candidates:
            if self.stop_event.is_set():
                return
            session_dir = meta_path.parent
            try:
                parts = session_dir.relative_to(root).parts
                if len(parts) not in (2, 3):
                    continue
                metadata = load_json(meta_path, {})
                if not isinstance(metadata, dict) or not metadata.get("stopped_utc"):
                    continue
                video_path = self._storyboard_source_path(session_dir)
                if not video_path.is_file() or self._read_current_storyboard(session_dir, video_path):
                    continue
                key = "/".join(parts)
                result = self._queue_archive_storyboard(key)
                if result.get("state") == "queued":
                    queued += 1
            except (OSError, ValueError):
                continue
        if queued:
            self._add_log("manager", f"Queued storyboard generation for {queued} completed archive(s).")

    def _probe_storyboard_duration(self, video_path: Path, metadata: dict[str, Any]) -> float:
        ffprobe = str(self.config.get("ffprobe_path") or "")
        if ffprobe and Path(ffprobe).is_file():
            try:
                cp = subprocess.run(
                    [ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries", "format=duration:stream=duration", "-of", "json", str(video_path)],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                if cp.returncode == 0:
                    probe_data = json.loads(cp.stdout or "{} ")
                    streams = probe_data.get("streams") or []
                    value = next((item.get("duration") for item in streams if item.get("duration") not in (None, "N/A")), None)
                    if value is None:
                        value = (probe_data.get("format") or {}).get("duration")
                    duration = float(value) if value is not None else 0.0
                    if math.isfinite(duration) and duration > 0:
                        return duration
            except (OSError, subprocess.SubprocessError, ValueError, TypeError, json.JSONDecodeError):
                pass
        try:
            duration = float(((metadata.get("video") or {}).get("duration_seconds")) or 0)
            if math.isfinite(duration) and duration > 0:
                return duration
        except (TypeError, ValueError):
            pass
        raise RuntimeError("Could not determine the MP4 duration with FFprobe or archive metadata.")

    def _remove_queued_storyboard_locked(self, key: str) -> bool:
        """Remove one waiting storyboard task and keep Queue task accounting consistent."""
        pending = self._storyboard_queue
        with pending.mutex:
            for index, item in enumerate(pending.queue):
                if item[0] != key:
                    continue
                del pending.queue[index]
                pending.unfinished_tasks -= 1
                if pending.unfinished_tasks == 0:
                    pending.all_tasks_done.notify_all()
                pending.not_full.notify()
                return True
        return False

    def cancel_archive_storyboard(self, key: str) -> dict[str, Any]:
        """Cancel a queued or running storyboard without touching completed archives."""
        key = str(key or "")
        if not key:
            return {"state": "idle"}

        process = None
        with self.lock:
            current = dict(self._storyboard_status.get(key) or {})
            state = current.get("state")

            if state == "queued":
                removed = self._remove_queued_storyboard_locked(key)
                if removed:
                    self._storyboard_queued.discard(key)
                    self._storyboard_cancel_requested.discard(key)
                else:
                    # The worker has dequeued the item and will observe this flag before work starts.
                    self._storyboard_cancel_requested.add(key)
                self._storyboard_status[key] = {
                    "state": "cancelled",
                    "cancelled_at": time.monotonic(),
                }
                return {"state": "cancelled"}

            if state == "generating":
                self._storyboard_cancel_requested.add(key)
                process = self._storyboard_processes.get(key)
                self._storyboard_status[key] = {**current, "state": "cancelling"}
            elif state in {"cancelling", "finalizing", "cancelled"}:
                return current
            else:
                return {"state": state or "idle"}

        if process is not None:
            try:
                process.terminate()
            except Exception:
                # The process may have exited between the status check and terminate().
                pass
        return {"state": "cancelling"}

    def _raise_if_storyboard_cancelled(self, key: str) -> None:
        with self.lock:
            cancelled = key in self._storyboard_cancel_requested
        if cancelled:
            raise StoryboardGenerationCancelled("Storyboard generation was cancelled by the user.")

    def _begin_storyboard_finalizing(self, key: str) -> None:
        """Close the cancellation window before publishing a completed storyboard."""
        with self.lock:
            if key in self._storyboard_cancel_requested:
                raise StoryboardGenerationCancelled("Storyboard generation was cancelled by the user.")
            current = dict(self._storyboard_status.get(key) or {})
            self._storyboard_status[key] = {**current, "state": "finalizing"}

    @staticmethod
    def _terminate_storyboard_process(process: subprocess.Popen) -> None:
        """Stop FFmpeg and reap it, escalating to kill only if terminate stalls."""
        if process.poll() is not None:
            return
        try:
            process.terminate()
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                process.kill()
                process.wait(timeout=5)
            except Exception:
                pass
        except Exception:
            try:
                process.kill()
                process.wait(timeout=5)
            except Exception:
                pass

    def _run_storyboard_ffmpeg(self, key: str, command: list[str], timeout: int,
                               log_path: Path, capture_benchmark_only: bool = False) -> tuple[int, str]:
        """Run FFmpeg with cancellation and optionally retain only benchmark diagnostics."""
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if os.name == "nt":
            creationflags |= getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0x00004000)
        with log_path.open("w", encoding="utf-8", errors="replace") as log_file:
            process = subprocess.Popen(
                command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE if capture_benchmark_only else log_file,
                creationflags=creationflags,
            )
            stderr_reader = None
            if capture_benchmark_only and process.stderr is not None:
                def collect_benchmark_lines() -> None:
                    try:
                        for raw_line in iter(process.stderr.readline, b""):
                            line = raw_line.decode("utf-8", errors="replace")
                            lowered = line.lower()
                            if ("[bench @" in lowered or "[parsed_bench_" in lowered
                                    or "frames in," in lowered
                                    or lowered.lstrip().startswith("bench:")
                                    or "warning" in lowered or "error" in lowered):
                                log_file.write(line)
                    finally:
                        try:
                            process.stderr.close()
                        except OSError:
                            pass

                stderr_reader = threading.Thread(
                    target=collect_benchmark_lines,
                    name=f"StoryboardFFmpegLog-{key}",
                    daemon=True,
                )
                stderr_reader.start()

            with self.lock:
                self._storyboard_processes[key] = process
                cancelled_before_start = key in self._storyboard_cancel_requested
            try:
                if cancelled_before_start:
                    self._terminate_storyboard_process(process)
                    raise StoryboardGenerationCancelled(
                        "Storyboard generation was cancelled by the user."
                    )

                started = time.monotonic()
                while process.poll() is None:
                    with self.lock:
                        cancelled = key in self._storyboard_cancel_requested
                    if cancelled:
                        self._terminate_storyboard_process(process)
                        raise StoryboardGenerationCancelled(
                            "Storyboard generation was cancelled by the user."
                        )
                    if self.stop_event.is_set():
                        self._terminate_storyboard_process(process)
                        raise RuntimeError(
                            "Storyboard generation was stopped because Stream Archive Manager is shutting down."
                        )
                    if time.monotonic() - started > timeout:
                        self._terminate_storyboard_process(process)
                        raise RuntimeError("FFmpeg exceeded the storyboard generation time limit.")
                    time.sleep(0.25)

                with self.lock:
                    cancelled = key in self._storyboard_cancel_requested
                if cancelled:
                    raise StoryboardGenerationCancelled(
                        "Storyboard generation was cancelled by the user."
                    )
                return_code = int(process.returncode or 0)
            finally:
                if stderr_reader is not None:
                    stderr_reader.join()
                with self.lock:
                    if self._storyboard_processes.get(key) is process:
                        self._storyboard_processes.pop(key, None)

        try:
            detail = log_path.read_text(encoding="utf-8", errors="replace")[-6000:]
        except OSError:
            detail = ""
        return return_code, detail

    @staticmethod
    def _parse_storyboard_benchmark(log_path: Path, mode: str | None = None) -> dict[str, Any]:
        """Aggregate codec calls, per-filter latency, fps throughput and FFmpeg wall time."""
        step_pattern = re.compile(
            r"^\s*bench:\s*(\d+)\s+user\s+(\d+)\s+sys\s+(\d+)\s+real\s+(.+?)\s*$",
            re.IGNORECASE,
        )
        total_pattern = re.compile(
            r"^\s*bench:\s*utime=([\d.]+)s\s+stime=([\d.]+)s\s+rtime=([\d.]+)s\s*$",
            re.IGNORECASE,
        )
        filter_pattern = re.compile(
            r"^\[(?:Parsed_)?bench(?:_(\d+))? @ (?:0[xX])?([0-9a-f]+)\]\s+"
            r"t:([\d.]+)\s+avg:([\d.]+)\s+max:([\d.]+)\s+min:([\d.]+)\s*$",
            re.IGNORECASE,
        )
        fps_pattern = re.compile(
            r"^\[Parsed_fps_\d+ @ [^\]]+\]\s+(\d+) frames in, (\d+) frames out; "
            r"(\d+) frames dropped, (\d+) frames duplicated\.",
            re.IGNORECASE,
        )
        totals = {
            name: {"calls": 0, "user_us": 0, "sys_us": 0, "real_us": 0}
            for name in ("decode", "encode", "flush", "other")
        }
        cuda_mode = mode == "nvdec_cuda_fps_scale"
        filter_order = (
            ("fps", "scale", "download", "pad", "tile")
            if cuda_mode else ("fps", "scale", "pad", "tile")
        )
        # Parsed_bench_N uses graph-node indexes. The CUDA graph has an
        # additional bench pair around hwdownload + format, so its stop nodes
        # are 2, 5, 9, 12 and 15 instead of the CPU graph's 2, 5, 8 and 11.
        parsed_bench_stages = (
            {2: "fps", 5: "scale", 9: "download", 12: "pad", 15: "tile"}
            if cuda_mode else {2: "fps", 5: "scale", 8: "pad", 11: "tile"}
        )
        filter_contexts: list[str] = []
        filter_stats: dict[str, dict[str, Any]] = {}
        fps_flow = None
        ffmpeg_total = None
        try:
            with log_path.open("r", encoding="utf-8", errors="replace") as log_file:
                for line in log_file:
                    match = step_pattern.match(line)
                    if match:
                        label = match.group(4).strip().lower()
                        group = ("decode" if label.startswith("decode") else
                                 "encode" if label.startswith("encode") else
                                 "flush" if label.startswith("flush") else "other")
                        item = totals[group]
                        item["calls"] += 1
                        item["user_us"] += int(match.group(1))
                        item["sys_us"] += int(match.group(2))
                        item["real_us"] += int(match.group(3))
                        continue

                    match = total_pattern.match(line)
                    if match:
                        user_seconds = float(match.group(1))
                        sys_seconds = float(match.group(2))
                        real_seconds = float(match.group(3))
                        cpu_seconds = user_seconds + sys_seconds
                        ffmpeg_total = {
                            "user_seconds": user_seconds,
                            "sys_seconds": sys_seconds,
                            "real_seconds": real_seconds,
                            "cpu_seconds": round(cpu_seconds, 3),
                            "average_cores": round(cpu_seconds / real_seconds, 3) if real_seconds > 0 else None,
                        }
                        continue

                    match = filter_pattern.match(line)
                    if match:
                        parsed_index = match.group(1)
                        context = match.group(2).lower()
                        if parsed_index is not None:
                            stage_name = parsed_bench_stages.get(int(parsed_index))
                        else:
                            if context not in filter_contexts:
                                filter_contexts.append(context)
                            stage_index = filter_contexts.index(context)
                            stage_name = filter_order[stage_index] if stage_index < len(filter_order) else None

                        if stage_name is not None:
                            item = filter_stats.setdefault(stage_name, {"samples": 0})
                            item["samples"] += 1
                            item["last_ms"] = round(float(match.group(3)) * 1000, 3)
                            item["avg_ms"] = round(float(match.group(4)) * 1000, 3)
                            item["max_ms"] = round(float(match.group(5)) * 1000, 3)
                            item["min_ms"] = round(float(match.group(6)) * 1000, 3)
                        continue

                    match = fps_pattern.match(line.strip())
                    if match:
                        fps_flow = {
                            "frames_in": int(match.group(1)),
                            "frames_out": int(match.group(2)),
                            "frames_dropped": int(match.group(3)),
                            "frames_duplicated": int(match.group(4)),
                        }
        except OSError:
            return {"available": False, "reason": "benchmark_log_unavailable"}

        stages = {}
        for name, item in totals.items():
            stages[name] = {
                "calls": item["calls"],
                "user_seconds": round(item["user_us"] / 1_000_000, 3),
                "sys_seconds": round(item["sys_us"] / 1_000_000, 3),
                "real_seconds": round(item["real_us"] / 1_000_000, 3),
            }
        if (not any(item["calls"] for item in totals.values())
                and ffmpeg_total is None and not filter_stats):
            return {"available": False, "reason": "no_benchmark_records"}
        missing_filter_stages = [name for name in filter_order if name not in filter_stats]
        for name, item in filter_stats.items():
            item["timing_scope"] = (
                "per_sheet_batch_latency_including_upstream_wait" if name == "tile" else
                "per_output_frame_latency" if name == "fps" else
                "cuda_filter_submission_latency_only_async_work_may_continue" if cuda_mode and name == "scale" else
                "hwdownload_wait_including_pending_cuda_work_and_host_transfer" if name == "download" else
                "per_frame_latency"
            )
        return {
            "available": True,
            "stages": stages,
            "filter_stages": filter_stats,
            "filter_stages_available": not missing_filter_stages,
            "missing_filter_stages": missing_filter_stages,
            "fps_flow": fps_flow,
            "ffmpeg_total": ffmpeg_total,
            "note": (
                "Filter bench values are latency measurements, not exclusive CPU totals. "
                "The fps stage samples frames emitted by fps, not every dropped input frame. "
                "The tile value is per-sheet batch latency and includes upstream processing/waiting; "
                "it is not tile-only CPU time. "
                + ("The CUDA scale value measures host-side submission only; the separate hwdownload value "
                   "includes waiting for pending CUDA work and copying frames to system memory. "
                   if cuda_mode else "")
                + "Summed codec-call real times may overlap during concurrent processing. "
                "FFmpeg average_cores is (user_seconds + sys_seconds) / real_seconds."
            ),
        }

    def _generate_archive_storyboard(self, key: str, session_dir: Path,
                                     generation_started: float | None = None) -> dict[str, Any]:
        """Create tiled WebP storyboard sheets using the original CPU-only FFmpeg path."""
        started_at = time.monotonic() if generation_started is None else generation_started
        video_path = self._storyboard_source_path(session_dir)
        metadata = load_json(session_dir / "metadata.json", {}) or {}
        if not isinstance(metadata, dict) or not metadata.get("stopped_utc"):
            raise RuntimeError("Storyboard generation is allowed only after the recording has completed.")
        with self.lock:
            if any(rec["session_dir"].resolve() == session_dir.resolve() for rec in self.recordings.values()):
                raise RuntimeError("The recording is still active.")
        if not video_path.is_file():
            raise FileNotFoundError("The completed archive MP4 was not found.")
        ffmpeg = str(self.config.get("ffmpeg_path") or "")
        if not ffmpeg or not Path(ffmpeg).is_file():
            raise RuntimeError("FFmpeg was not found. Set its path in Settings to generate storyboards.")

        duration = self._probe_storyboard_duration(video_path, metadata)
        self._raise_if_storyboard_cancelled(key)
        source_stat = video_path.stat()
        interval = float(self.STORYBOARD_INTERVAL_SECONDS)
        frame_count = max(1, int(math.ceil(duration / interval - 1e-9)))
        frame_count = min(frame_count, 10_000_000)
        final_dir = session_dir / "storyboard"
        for stale_dir in list(session_dir.glob(".storyboard-tmp-*")) + list(session_dir.glob(".storyboard-old-*")):
            if stale_dir.is_dir():
                shutil.rmtree(stale_dir, ignore_errors=True)
        temp_dir = session_dir / f".storyboard-tmp-{uuid.uuid4().hex}"
        temp_dir.mkdir(parents=True, exist_ok=False)
        try:
            image_extension = "webp"
            fps_filter = f"fps=1/{interval:g}:round=down"
            scale_filter = (
                f"scale={self.STORYBOARD_WIDTH}:{self.STORYBOARD_HEIGHT}:"
                "force_original_aspect_ratio=decrease"
            )
            pad_filter = (
                f"pad={self.STORYBOARD_WIDTH}:{self.STORYBOARD_HEIGHT}:(ow-iw)/2:(oh-ih)/2"
            )
            tile_filter = (
                f"tile={self.STORYBOARD_COLUMNS}x{self.STORYBOARD_ROWS}:padding=0:margin=0"
            )
            cpu_video_filter = ",".join((fps_filter, scale_filter, pad_filter, tile_filter))
            cuda_scale_filter = (
                f"scale_cuda={self.STORYBOARD_WIDTH}:{self.STORYBOARD_HEIGHT}:"
                "force_original_aspect_ratio=decrease:format=nv12"
            )
            # Keep timestamp-only frame selection on CUDA surfaces. The old
            # order downloaded every scaled frame before fps discarded ~99%.
            # fps is metadata-only, so only selected 2-second frames are scaled
            # and transferred to system memory.
            cuda_video_filter = ",".join((
                fps_filter,
                cuda_scale_filter,
                "hwdownload",
                "format=nv12",
                pad_filter,
                tile_filter,
            ))
            timeout = max(1800, min(86400, int(duration * 3 + 600)))
            # Reserve roughly half the logical cores for filters and half for encoding.
            thread_count = max(1, min((os.cpu_count() or 2) // 2, 8))
            benchmark_enabled = str(os.environ.get("SAM_STORYBOARD_BENCHMARK_ALL") or "").strip().lower() in {
                "1", "true", "yes", "on"
            }
            decoder_threads: int | None = None
            if benchmark_enabled:
                raw_decoder_threads = str(os.environ.get("SAM_STORYBOARD_DECODER_THREADS") or "").strip()
                if raw_decoder_threads:
                    try:
                        decoder_threads = int(raw_decoder_threads)
                    except ValueError as exc:
                        raise RuntimeError("Decoder benchmark threads must be an integer (1 or 8).") from exc
                    if decoder_threads not in (1, 8):
                        raise RuntimeError("Decoder benchmark threads must be 1 or 8.")
            benchmark_options = ["-benchmark_all", "-benchmark", "-nostats"] if benchmark_enabled else []
            benchmark_summary: dict[str, Any] | None = None

            def make_benchmark_filter(mode: str, base_filter: str) -> str:
                if not benchmark_enabled:
                    return base_filter
                if mode == "nvdec_cuda_fps_scale":
                    return ",".join((
                        f"bench=start,{fps_filter},bench=stop",
                        f"bench=start,{cuda_scale_filter},bench=stop",
                        "bench=start,hwdownload,format=nv12,bench=stop",
                        f"bench=start,{pad_filter},bench=stop",
                        f"bench=start,{tile_filter},bench=stop",
                    ))
                return ",".join((
                    f"bench=start,{fps_filter},bench=stop",
                    f"bench=start,{scale_filter},bench=stop",
                    f"bench=start,{pad_filter},bench=stop",
                    f"bench=start,{tile_filter},bench=stop",
                ))

            def run_storyboard_attempt(
                mode: str,
                input_options: list[str],
                base_filter: str,
                extension: str,
            ) -> tuple[int, str, Path, list[Path]]:
                nonlocal benchmark_summary
                attempt_dir = temp_dir / f"{mode}-{extension}"
                attempt_dir.mkdir(parents=True, exist_ok=True)
                pattern = str(attempt_dir / f"%06d.{extension}")
                if extension == "webp":
                    codec_args = ["-c:v", "libwebp", "-quality", "76", "-compression_level", "4"]
                else:
                    codec_args = ["-c:v", "mjpeg", "-q:v", "5"]
                video_filter = make_benchmark_filter(mode, base_filter)
                command = [
                    ffmpeg, "-hide_banner", "-loglevel", "debug" if benchmark_enabled else "error",
                    "-nostdin", "-y", *benchmark_options,
                    *(["-threads:v", str(decoder_threads)] if decoder_threads is not None else []),
                    *input_options, "-i", str(video_path),
                    "-map", "0:v:0", "-an", "-sn", "-dn", "-vf", video_filter, "-fps_mode", "vfr",
                    "-filter_threads", str(thread_count), "-threads:v", str(thread_count),
                    *codec_args, "-f", "image2", pattern,
                ]
                benchmark_log = attempt_dir / f"ffmpeg-{mode}-{extension}.log"
                return_code, detail = self._run_storyboard_ffmpeg(
                    key, command, timeout, benchmark_log,
                    capture_benchmark_only=benchmark_enabled,
                )
                if benchmark_enabled:
                    benchmark_summary = self._parse_storyboard_benchmark(benchmark_log, mode)
                sheet_paths = sorted(attempt_dir.glob(f"*.{extension}"))
                if return_code == 0 and not sheet_paths:
                    return_code = 1
                    detail = "FFmpeg completed without producing storyboard sheets."
                return return_code, detail, attempt_dir, sheet_paths

            def missing_webp_encoder(detail: str) -> bool:
                lowered = detail.lower()
                return any(token in lowered for token in (
                    "unknown encoder 'libwebp'",
                    "encoder 'libwebp' not found",
                    "unknown encoder: libwebp",
                ))

            acceleration_modes = (
                (
                    "nvdec_cuda_fps_scale",
                    ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"],
                    cuda_video_filter,
                ),
                ("nvdec", ["-hwaccel", "cuda"], cpu_video_filter),
                ("cpu", [], cpu_video_filter),
            )
            selected_attempt: tuple[str, str, Path, list[Path]] | None = None
            last_ffmpeg_detail = ""
            for mode, input_options, base_filter in acceleration_modes:
                self._raise_if_storyboard_cancelled(key)
                for extension in ("webp", "jpg"):
                    return_code, ffmpeg_detail, attempt_dir, sheet_paths = run_storyboard_attempt(
                        mode, input_options, base_filter, extension
                    )
                    self._raise_if_storyboard_cancelled(key)
                    if return_code == 0:
                        selected_attempt = (mode, extension, attempt_dir, sheet_paths)
                        break
                    last_ffmpeg_detail = ffmpeg_detail or last_ffmpeg_detail
                    if extension == "webp" and missing_webp_encoder(ffmpeg_detail):
                        continue
                    break
                if selected_attempt is not None:
                    break

            if selected_attempt is None:
                detail = (last_ffmpeg_detail or "FFmpeg could not generate storyboard images.")[-1800:]
                raise RuntimeError(detail)

            processing_mode, image_extension, selected_dir, selected_paths = selected_attempt
            decoder_threads_metadata: int | str = (
                (decoder_threads if decoder_threads is not None else "auto")
                if processing_mode == "cpu" else "hardware"
            )
            sheet_paths = []
            for source_path in selected_paths:
                destination = temp_dir / source_path.name
                source_path.replace(destination)
                sheet_paths.append(destination)
            # Discard failed attempt logs and temporary folders before committing
            # the completed storyboard directory.
            for child_dir in list(temp_dir.iterdir()):
                if child_dir.is_dir():
                    shutil.rmtree(child_dir, ignore_errors=True)
            sheet_paths.sort(key=lambda path: path.name)

            self._begin_storyboard_finalizing(key)
            sheet_paths = sorted(sheet_paths, key=lambda path: path.name)
            latest_stat = video_path.stat()
            if latest_stat.st_size != source_stat.st_size or latest_stat.st_mtime_ns != source_stat.st_mtime_ns:
                raise RuntimeError("The source MP4 changed during storyboard generation; the result was discarded.")
            expected_sheets = int(math.ceil(frame_count / self.STORYBOARD_FRAMES_PER_SHEET))
            if len(sheet_paths) != expected_sheets:
                # Trust the actual output count if a demuxer reports a slightly different
                # end timestamp than the container duration estimate.
                frame_count = min(frame_count, len(sheet_paths) * self.STORYBOARD_FRAMES_PER_SHEET)
            sheets = []
            remaining = frame_count
            for source_path in sheet_paths:
                destination = temp_dir / source_path.name
                if source_path != destination:
                    source_path.replace(destination)
                count = min(self.STORYBOARD_FRAMES_PER_SHEET, remaining)
                sheets.append({
                    "file": destination.name,
                    "start_frame": len(sheets) * self.STORYBOARD_FRAMES_PER_SHEET,
                    "frames": max(0, count),
                })
                remaining -= count

            # Remove the per-encoder temporary folders after moving the sheets.
            for child_dir in list(temp_dir.iterdir()):
                if child_dir.is_dir():
                    shutil.rmtree(child_dir, ignore_errors=True)

            index = {
                "format_version": 1,
                "processing_version": 3,
                "interval_seconds": interval,
                "thumbnail_width": self.STORYBOARD_WIDTH,
                "thumbnail_height": self.STORYBOARD_HEIGHT,
                "columns": self.STORYBOARD_COLUMNS,
                "rows": self.STORYBOARD_ROWS,
                "frames_per_sheet": self.STORYBOARD_FRAMES_PER_SHEET,
                "frame_count": frame_count,
                "duration_seconds": duration,
                "image_format": image_extension,
                "processing_mode": processing_mode,
                "processing_threads": thread_count,
                "decoder_threads": decoder_threads_metadata,
                "generation_seconds": round(max(0.0, time.monotonic() - started_at), 3),
                "source": {
                    "file": video_path.name,
                    "size_bytes": source_stat.st_size,
                    "mtime_ns": source_stat.st_mtime_ns,
                },
                "sheets": sheets,
                "created_utc": iso_utc(),
            }
            if benchmark_enabled:
                index["ffmpeg_benchmark"] = benchmark_summary or {
                    "available": False, "reason": "benchmark_summary_missing"
                }
            atomic_json(temp_dir / "index.json", index)
            backup_dir = session_dir / f".storyboard-old-{uuid.uuid4().hex}"
            if final_dir.exists():
                final_dir.rename(backup_dir)
            try:
                temp_dir.rename(final_dir)
            except Exception:
                if backup_dir.exists() and not final_dir.exists():
                    backup_dir.rename(final_dir)
                raise
            if backup_dir.exists():
                shutil.rmtree(backup_dir, ignore_errors=True)
            result = {
                "state": "ready",
                "frame_count": frame_count,
                "sheet_count": len(sheets),
                "duration_seconds": duration,
                "image_format": image_extension,
                "processing_mode": processing_mode,
                "processing_threads": thread_count,
                "decoder_threads": decoder_threads_metadata,
            }
            if benchmark_enabled:
                result["ffmpeg_benchmark"] = benchmark_summary or {
                    "available": False, "reason": "benchmark_summary_missing"
                }
            return result
        finally:
            if temp_dir.exists():
                shutil.rmtree(temp_dir, ignore_errors=True)

    def _storyboard_worker(self) -> None:
        """Run queued storyboard jobs sequentially in the background."""
        while not self.stop_event.is_set():
            try:
                key, raw_session_dir = self._storyboard_queue.get(timeout=0.5)
            except queue.Empty:
                continue

            session_dir = Path(raw_session_dir)
            with self.lock:
                cancelled_before_start = key in self._storyboard_cancel_requested
                if cancelled_before_start:
                    self._storyboard_cancel_requested.discard(key)
                    self._storyboard_queued.discard(key)
                    current = dict(self._storyboard_status.get(key) or {})
                    self._storyboard_status[key] = {
                        **current,
                        "state": "cancelled",
                        "cancelled_at": time.monotonic(),
                    }
                else:
                    generation_started = time.monotonic()
                    self._storyboard_status[key] = {
                        "state": "generating",
                        "started_at": generation_started,
                    }

            if cancelled_before_start:
                self._add_log("manager", f"Storyboard generation cancelled before start for {session_dir.name}.")
                self._storyboard_queue.task_done()
                continue

            generation_started_utc = iso_utc()
            try:
                result = self._generate_archive_storyboard(key, session_dir, generation_started)
                completed_at = time.monotonic()
                generation_seconds = max(0.0, completed_at - generation_started)
                completed_utc = iso_utc()
                index_path = session_dir / "storyboard" / "index.json"
                try:
                    index = load_json(index_path, {})
                    if isinstance(index, dict) and index.get("processing_version") == 3:
                        index["generation_seconds"] = round(generation_seconds, 3)
                        index["generation_started_utc"] = generation_started_utc
                        index["generation_completed_utc"] = completed_utc
                        atomic_json(index_path, index)
                    else:
                        raise RuntimeError("The completed storyboard index is missing or outdated.")
                except Exception as metric_exc:
                    self._add_log(
                        "manager",
                        f"Could not persist storyboard timing for {session_dir.name}: {metric_exc}"
                    )
                result = {**result, "generation_seconds": round(generation_seconds, 3)}
                with self.lock:
                    self._storyboard_status[key] = {
                        **result,
                        "started_at": generation_started,
                        "completed_at": completed_at,
                    }
                benchmark_note = ""
                benchmark = result.get("ffmpeg_benchmark")
                if isinstance(benchmark, dict):
                    if benchmark.get("available"):
                        stages = benchmark.get("stages") or {}
                        benchmark_parts = []
                        for stage_name in ("decode", "other", "encode", "flush"):
                            metrics = stages.get(stage_name) or {}
                            calls = int(metrics.get("calls") or 0)
                            if calls:
                                stage_seconds = float(metrics.get("real_seconds") or 0.0)
                                label = "other (unclassified labelled steps)" if stage_name == "other" else stage_name
                                benchmark_parts.append(
                                    f"{label} Σreal {stage_seconds:.2f} s / {calls:,} calls"
                                )
                        filters = benchmark.get("filter_stages") or {}
                        is_cuda_pipeline = result.get("processing_mode") == "nvdec_cuda_fps_scale"
                        filter_order = (
                            ("fps", "scale", "download", "pad", "tile")
                            if is_cuda_pipeline else ("fps", "scale", "pad", "tile")
                        )
                        filter_labels = {
                            "fps": "fps per-frame",
                            "scale": "CUDA scale submit" if is_cuda_pipeline else "scale per-frame",
                            "download": "hwdownload wait+transfer",
                            "pad": "pad per-frame",
                            "tile": "tile batch latency",
                        }
                        for filter_name in filter_order:
                            filter_metrics = filters.get(filter_name) or {}
                            if filter_metrics.get("samples"):
                                filter_label = filter_labels[filter_name]
                                benchmark_parts.append(
                                    f"{filter_label} avg {float(filter_metrics.get('avg_ms') or 0):.3f} ms "
                                    f"(n={int(filter_metrics['samples']):,})"
                                )
                        missing_filters = benchmark.get("missing_filter_stages") or []
                        if missing_filters:
                            benchmark_parts.append("filter timings missing: " + ", ".join(missing_filters))
                        fps_flow = benchmark.get("fps_flow") or {}
                        if fps_flow:
                            benchmark_parts.append(
                                f"fps {int(fps_flow.get('frames_in') or 0):,} in → "
                                f"{int(fps_flow.get('frames_out') or 0):,} out · "
                                f"{int(fps_flow.get('frames_dropped') or 0):,} dropped"
                            )
                        total = benchmark.get("ffmpeg_total") or {}
                        if total.get("real_seconds") is not None:
                            total_note = f"FFmpeg wall {float(total['real_seconds']):.2f} s"
                            if total.get("cpu_seconds") is not None:
                                total_note += f" · process CPU {float(total['cpu_seconds']):.2f} s"
                            if total.get("average_cores") is not None:
                                total_note += f" · {float(total['average_cores']):.2f} cores avg"
                            benchmark_parts.append(total_note)
                        benchmark_note = " · FFmpeg benchmark: " + (
                            " · ".join(benchmark_parts) if benchmark_parts else "no codec timing records"
                        )
                    else:
                        benchmark_note = " · FFmpeg benchmark unavailable"
                processing_mode = str(result.get("processing_mode") or "cpu")
                mode_label = {
                    "nvdec_cuda_fps_scale": "NVDEC + CUDA (fps → scale → download)",
                    "nvdec": "NVDEC + CPU filters",
                    "cpu": "CPU",
                }.get(processing_mode, processing_mode)
                decoder_label = (
                    "hardware decoder"
                    if processing_mode in {"nvdec_cuda_fps_scale", "nvdec"}
                    else f"software decoder ({result.get('decoder_threads', 'auto')} threads)"
                )
                self._add_log(
                    "manager",
                    f"Storyboard ready for {session_dir.name}: {result.get('sheet_count')} sheet(s) · "
                    f"{mode_label} · {decoder_label} · "
                    f"filters/encoder {result.get('processing_threads', 1)} threads · "
                    f"{generation_seconds:.2f} s.{benchmark_note}"
                )
            except StoryboardGenerationCancelled:
                completed_at = time.monotonic()
                generation_seconds = max(0.0, completed_at - generation_started)
                with self.lock:
                    self._storyboard_status[key] = {
                        "state": "cancelled",
                        "generation_seconds": round(generation_seconds, 3),
                        "started_at": generation_started,
                        "completed_at": completed_at,
                        "cancelled_at": completed_at,
                    }
                self._add_log(
                    "manager",
                    f"Storyboard generation cancelled for {session_dir.name} after {generation_seconds:.2f} s."
                )
            except Exception as exc:
                message = str(exc).strip() or type(exc).__name__
                completed_at = time.monotonic()
                generation_seconds = max(0.0, completed_at - generation_started)
                with self.lock:
                    self._storyboard_status[key] = {
                        "state": "error",
                        "error": message,
                        "generation_seconds": round(generation_seconds, 3),
                        "started_at": generation_started,
                        "completed_at": completed_at,
                        "retry_at": completed_at + 60.0,
                    }
                self._add_log(
                    "manager",
                    f"Storyboard generation failed for {session_dir.name} after "
                    f"{generation_seconds:.2f} s: {message[-500:]}"
                )
            finally:
                with self.lock:
                    self._storyboard_cancel_requested.discard(key)
                    self._storyboard_processes.pop(key, None)
                    self._storyboard_queued.discard(key)
                self._storyboard_queue.task_done()

    def archive_storyboard_status(self, key: str) -> dict[str, Any]:
        """Read storyboard state without starting generation as a side effect."""
        session_dir = self._archive_session_dir(key)
        video_path = self._storyboard_source_path(session_dir)
        if not video_path.is_file():
            return {"state": "unavailable", "reason": "mp4_not_found"}
        manifest = self._read_current_storyboard(session_dir, video_path)
        if manifest is not None:
            return {"state": "ready", "manifest": manifest}
        with self.lock:
            current = dict(self._storyboard_status.get(key) or {})
        if current.get("state") in {"queued", "generating", "cancelling", "finalizing", "cancelled", "error"}:
            return current
        return {"state": "idle"}

    def request_archive_storyboard(self, key: str) -> dict[str, Any]:
        """Explicitly request storyboard generation for one completed local VOD."""
        return self._queue_archive_storyboard(key)

    def archive_storyboard_file(self, key: str, filename: str) -> Path:
        if not re.fullmatch(r"\d{6}\.(?:webp|jpg)", str(filename or "")):
            raise ValueError("Invalid storyboard image name.")
        session_dir = self._archive_session_dir(key)
        video_path = self._storyboard_source_path(session_dir)
        index = self._read_current_storyboard(session_dir, video_path)
        if index is None or filename not in {str(item.get("file") or "") for item in index.get("sheets", [])}:
            raise FileNotFoundError("Storyboard image not found.")
        target = (session_dir / "storyboard" / filename).resolve()
        if (session_dir / "storyboard").resolve() not in target.parents or not target.is_file():
            raise FileNotFoundError("Storyboard image not found.")
        return target

    def _archive_file_signature(self, session_dir: Path) -> tuple[tuple[str, int, int], ...]:
        """Return a cheap signature for files that may still be written by orphaned children."""
        signature: list[tuple[str, int, int]] = []
        for name in ("video.ts", "video.mp4", "live.m3u8", "chat.jsonl"):
            path = session_dir / name
            try:
                stat = path.stat()
                signature.append((name, int(stat.st_size), int(stat.st_mtime_ns)))
            except OSError:
                signature.append((name, -1, -1))
        return tuple(signature)

    def _wait_for_interrupted_archive_quiet(self, session_dir: Path,
                                            quiet_seconds: float = 4.0,
                                            timeout_seconds: float = 30.0) -> bool:
        """Wait until video/manifest/chat files have stopped changing before touching them."""
        deadline = time.monotonic() + timeout_seconds
        previous = None
        stable_since = None
        while time.monotonic() < deadline and not self.stop_event.is_set():
            current = self._archive_file_signature(session_dir)
            now = time.monotonic()
            if current == previous:
                if stable_since is not None and now - stable_since >= quiet_seconds:
                    return True
            else:
                previous = current
                stable_since = now
            time.sleep(1.0)
        return False

    def _inspect_recovered_video(self, video_path: Path, video_metadata: dict[str, Any]) -> None:
        """Populate duration and dimensions for a recovered MP4/TS when ffprobe is configured."""
        ffprobe = str(self.config.get("ffprobe_path", ""))
        if not ffprobe or not Path(ffprobe).is_file() or not video_path.is_file():
            return
        try:
            cp = subprocess.run(
                [ffprobe, "-v", "error", "-show_entries", "format=duration",
                 "-show_entries", "stream=width,height", "-of", "json", str(video_path)],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
            )
            if cp.returncode != 0:
                return
            data = json.loads(cp.stdout or "{}")
            duration = (data.get("format") or {}).get("duration")
            if duration:
                video_metadata["duration_seconds"] = float(duration)
            for stream in data.get("streams") or []:
                if stream.get("width") and stream.get("height"):
                    video_metadata["width"] = int(stream["width"])
                    video_metadata["height"] = int(stream["height"])
                    break
        except Exception:
            return

    def _recover_interrupted_archive(self, session_dir: Path, meta_path: Path,
                                     metadata: dict[str, Any]) -> None:
        """Finalize an orphaned archive and salvage its TS without re-encoding."""
        video_metadata = metadata.setdefault("video", {})
        if not isinstance(video_metadata, dict):
            video_metadata = {}
            metadata["video"] = video_metadata
        ts_path = session_dir / "video.ts"
        mp4_path = session_dir / "video.mp4"
        channel = str(metadata.get("channel") or session_dir.parent.name)
        platform_raw = str(metadata.get("platform_key") or metadata.get("platform") or "kick").strip().lower()
        platform_aliases = {"w.tv": "wtv", "w-tv": "wtv", "vk video live": "vk",
                            "vkvideo": "vk", "vkplay": "vk", "vk play live": "vk"}
        platform = platform_aliases.get(platform_raw, platform_raw)
        if platform not in PLATFORM_LABELS:
            platform = "kick"
        log_ref = channel_ref(platform, channel)
        recovered_video = False
        remux_error = ""

        # An application can crash after FFmpeg wrote a valid MP4 but before the
        # metadata's stopped_utc field was updated. Trust a verified MP4 first.
        if mp4_path.is_file() and self._validate_mp4_output(mp4_path):
            recovered_video = True
            video_metadata["mp4_file"] = "video.mp4"
            video_metadata["file"] = "video.mp4"
            self._inspect_recovered_video(mp4_path, video_metadata)
            if ts_path.is_file():
                self._remove_ts_after_successful_remux(ts_path, video_metadata, log_ref)
        else:
            if mp4_path.exists():
                try:
                    mp4_path.unlink()
                except OSError:
                    pass
            try:
                ts_size = ts_path.stat().st_size if ts_path.is_file() else 0
            except OSError:
                ts_size = 0
            ffmpeg = str(self.config.get("ffmpeg_path", ""))
            if ts_size > 1024 and ffmpeg and Path(ffmpeg).is_file():
                # First try the ordinary stream-copy remux. If the crash left a
                # damaged final packet/table, retry while discarding corrupt input.
                attempts = [
                    [ffmpeg, "-y", "-hide_banner", "-i", str(ts_path), "-map", "0:v:0",
                     "-map", "0:a:0?", "-c", "copy", "-movflags", "+faststart", str(mp4_path)],
                    [ffmpeg, "-y", "-hide_banner", "-fflags", "+genpts+discardcorrupt",
                     "-err_detect", "ignore_err", "-i", str(ts_path), "-map", "0:v:0",
                     "-map", "0:a:0?", "-c", "copy", "-avoid_negative_ts", "make_zero",
                     "-movflags", "+faststart", str(mp4_path)],
                ]
                for attempt_index, command in enumerate(attempts, start=1):
                    try:
                        cp = subprocess.run(command, capture_output=True, text=True,
                                            encoding="utf-8", errors="replace", timeout=1800)
                        if cp.returncode == 0 and self._validate_mp4_output(mp4_path):
                            recovered_video = True
                            video_metadata["mp4_file"] = "video.mp4"
                            video_metadata["file"] = "video.mp4"
                            video_metadata["recovery_remux_attempt"] = attempt_index
                            self._inspect_recovered_video(mp4_path, video_metadata)
                            self._remove_ts_after_successful_remux(ts_path, video_metadata, log_ref)
                            break
                        remux_error = (cp.stderr or f"FFmpeg exited with code {cp.returncode}")[-1600:]
                    except Exception as exc:
                        remux_error = str(exc)
                    if mp4_path.exists():
                        try:
                            mp4_path.unlink()
                        except OSError:
                            pass
                if not recovered_video:
                    video_metadata["mp4_file"] = None
                    video_metadata["file"] = "video.ts" if ts_path.is_file() else None
                    if remux_error:
                        video_metadata["recovery_remux_error"] = remux_error
            else:
                video_metadata["mp4_file"] = None
                video_metadata["file"] = "video.ts" if ts_path.is_file() else None
                if ts_size and not ffmpeg:
                    remux_error = "FFmpeg is not configured; the original TS file was kept."
                    video_metadata["recovery_remux_error"] = remux_error
                elif ts_size <= 1024:
                    remux_error = "The interrupted recording did not contain enough video data to remux."
                    video_metadata["recovery_remux_error"] = remux_error

        if recovered_video:
            recovery_status = "recovered_mp4"
            self._add_log(log_ref, f"Recovered interrupted archive and restored MP4: {session_dir}.")
        elif ts_path.is_file():
            recovery_status = "recovered_ts_only"
            self._add_log(log_ref, f"Interrupted archive recovered; TS preserved for manual MP4 creation: {session_dir}.")
        else:
            recovery_status = "recovered_without_video"
            self._add_log(log_ref, f"Interrupted archive closed, but no usable video file was found: {session_dir}.")

        # Use the last observed media-file timestamp where available, not the later
        # recovery time, to avoid inflating the recorded duration after a crash.
        try:
            end_mtime = max((p.stat().st_mtime for p in (mp4_path, ts_path) if p.is_file()), default=0.0)
            stopped_value = (datetime.fromtimestamp(end_mtime, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
                             if end_mtime else iso_utc())
        except (OSError, OverflowError, ValueError):
            stopped_value = iso_utc()
        metadata["stopped_utc"] = metadata.get("stopped_utc") or stopped_value
        metadata["recovery"] = {
            "status": recovery_status,
            "reason": "application_exit_before_recording_finalization",
            "recovered_utc": iso_utc(),
            "remux_error": remux_error or None,
        }
        if recovered_video:
            self._inspect_recovered_video(mp4_path, video_metadata)
        atomic_json(meta_path, metadata)
        with self.lock:
            self._archive_cache_time = 0.0

    def _recover_interrupted_archives(self) -> None:
        """Recover recordings left without stopped_utc by an unclean application exit."""
        # Let the initial monitor cycle settle so a brand-new recording cannot be
        # mistaken for an orphan just between metadata creation and process registration.
        if self.stop_event.wait(6.0):
            return
        root = Path(self.config.get("archive_root") or DEFAULT_ROOT).expanduser().resolve()
        if not root.is_dir():
            return
        try:
            candidates = list(root.rglob("metadata.json"))
        except OSError:
            return
        for meta_path in candidates:
            if self.stop_event.is_set():
                return
            session_dir = meta_path.parent
            try:
                rel_parts = session_dir.relative_to(root).parts
                if len(rel_parts) not in (2, 3):
                    continue
                # Do not gate recovery on directory age: users may restart the
                # manager immediately after a crash. Active sessions are excluded
                # below and checked again after the stability window.
            except (OSError, ValueError):
                continue
            with self.lock:
                resolved = str(session_dir.resolve())
                if any(str(rec["session_dir"].resolve()) == resolved for rec in self.recordings.values()):
                    continue
            metadata = load_json(meta_path, {})
            if not isinstance(metadata, dict) or metadata.get("stopped_utc"):
                continue
            if not metadata.get("channel"):
                continue
            if not self._wait_for_interrupted_archive_quiet(session_dir):
                self._add_log("manager", f"Recovery deferred because files are still changing: {session_dir}.")
                continue
            # A recording may have started while the stability check was running.
            with self.lock:
                if any(str(rec["session_dir"].resolve()) == resolved for rec in self.recordings.values()):
                    continue
            # Re-read metadata in case a concurrent normal finalizer completed it.
            latest = load_json(meta_path, {})
            if not isinstance(latest, dict) or latest.get("stopped_utc"):
                continue
            try:
                self._recover_interrupted_archive(session_dir, meta_path, latest)
            except Exception as exc:
                self._add_log("manager", f"Could not recover interrupted archive {session_dir}: {type(exc).__name__}: {exc}")

    def list_archives(self, limit: int = 100) -> list[dict[str, Any]]:
        with self.lock:
            cache_ttl = 1.0 if self.recordings else 8.0
            if time.monotonic() - self._archive_cache_time < cache_ttl:
                return [dict(x) for x in self._archive_cache[:limit]]
            active_paths = {
                str(rec["session_dir"].resolve()): rec
                for rec in self.recordings.values()
            }

        root = Path(self.config.get("archive_root") or DEFAULT_ROOT).expanduser().resolve()
        if not root.is_dir():
            with self.lock:
                self._archive_cache = []
                self._archive_cache_time = time.monotonic()
            return []

        items: list[dict[str, Any]] = []
        try:
            for meta_path in root.rglob("metadata.json"):
                rel_parts = meta_path.parent.relative_to(root).parts
                # Legacy Kick: channel/session. Current layout: Platform/channel/session.
                if len(rel_parts) not in (2, 3):
                    continue
                meta = load_json(meta_path, {})
                if not isinstance(meta, dict):
                    continue

                session_dir = meta_path.parent
                active_rec = active_paths.get(str(session_dir.resolve()))
                video_meta = meta.get("video") or {}
                stream_meta = meta.get("stream") or {}
                video_name = video_meta.get("mp4_file")
                video_path = session_dir / video_name if video_name and (session_dir / video_name).is_file() else session_dir / "video.mp4"
                if not video_path.is_file():
                    video_path = session_dir / str(video_meta.get("file") or "video.ts")

                chat_path = session_dir / "chat.jsonl"
                total_size = 0
                try:
                    total_size = sum(f.stat().st_size for f in session_dir.iterdir() if f.is_file())
                except OSError:
                    pass
                # The archive card's size metric is the video file only, not the
                # whole session directory (which also contains chat and metadata).
                video_size = 0
                try:
                    if video_path.is_file():
                        video_size = video_path.stat().st_size
                except OSError:
                    pass
                live_width = live_height = None
                if active_rec and not (video_meta.get("width") and video_meta.get("height")):
                    live_width, live_height = self._probe_active_video_dimensions(active_rec, video_path, video_size)
                try:
                    if chat_path.is_file():
                        with chat_path.open("rb") as chat_file:
                            messages = sum(1 for _ in chat_file)
                    else:
                        messages = 0
                except OSError:
                    messages = 0
                try:
                    modified = session_dir.stat().st_mtime
                except OSError:
                    modified = 0

                # Folder modification time is not a stable recording order: files
                # can be created while a session is active, and equal timestamps
                # can inherit arbitrary filesystem traversal order. Use the actual
                # capture start time, with the timestamped folder name as fallback.
                started_value = meta.get("capture_started_utc") or meta.get("capture_started_local")
                started_sort = 0.0
                if isinstance(started_value, (int, float)):
                    started_sort = float(started_value)
                    if started_sort > 100_000_000_000:
                        started_sort /= 1000.0
                elif isinstance(started_value, str) and started_value.strip():
                    try:
                        parsed_started = datetime.fromisoformat(started_value.strip().replace("Z", "+00:00"))
                        if parsed_started.tzinfo is None:
                            parsed_started = parsed_started.astimezone()
                        started_sort = parsed_started.timestamp()
                    except (ValueError, OverflowError, OSError):
                        started_sort = 0.0
                if not started_sort:
                    try:
                        parsed_folder = datetime.strptime(session_dir.name, "%Y-%m-%d_%H-%M-%S")
                        started_sort = parsed_folder.astimezone().timestamp()
                    except (ValueError, OverflowError, OSError):
                        # New folders end with DD.MM.YYYY HH-MM; an optional
                        # "(n)" suffix distinguishes recordings started in one minute.
                        folder_stamp = re.search(
                            r"(\d{2}\.\d{2}\.\d{4}) (\d{2})-(\d{2})(?: \(\d+\))?$",
                            session_dir.name,
                        )
                        if folder_stamp:
                            try:
                                parsed_folder = datetime.strptime(
                                    f"{folder_stamp.group(1)} {folder_stamp.group(2)}-{folder_stamp.group(3)}",
                                    "%d.%m.%Y %H-%M",
                                )
                                started_sort = parsed_folder.astimezone().timestamp()
                            except (ValueError, OverflowError, OSError):
                                started_sort = float(modified or 0)
                        else:
                            started_sort = float(modified or 0)

                key = "/".join(rel_parts)
                first_part = rel_parts[0].lower()
                inferred = ("wtv" if first_part in {"w.tv", "wtv"} else
                            "vk" if first_part in {"vk video live", "vkvideo", "vk"} else
                            "twitch" if first_part == "twitch" else "kick")
                platform_value = str(meta.get("platform_key") or meta.get("platform") or inferred).lower()
                if platform_value in {"w.tv", "w-tv"}:
                    platform_value = "wtv"
                if platform_value in {"vk video live", "vkvideo", "vkplay", "vk play live"}:
                    platform_value = "vk"
                if platform_value not in PLATFORM_LABELS:
                    platform_value = inferred

                channel_name = str(meta.get("channel") or (rel_parts[-2] if len(rel_parts) == 3 else rel_parts[0]))
                avatar_url = str(stream_meta.get("avatar_url") or "").strip()
                if not avatar_url:
                    # Older archives may not have stored the avatar in metadata.
                    # Reuse an already warmed in-memory URL without making a
                    # network request while rendering the archive library.
                    avatar_ref = channel_ref(platform_value, channel_name)
                    with self.lock:
                        runtime_avatar = str((self.runtime.get(avatar_ref) or {}).get("avatar_url") or "")
                        cached_avatar = self._avatar_cache.get(avatar_ref)
                    avatar_url = runtime_avatar or (cached_avatar[1] if cached_avatar else "")
                recording = bool(active_rec and not active_rec.get("stop_requested"))
                stopping = bool(active_rec and active_rec.get("stop_requested"))
                started_monotonic = active_rec.get("started_monotonic") if active_rec else None
                elapsed = (max(0.0, time.monotonic() - float(started_monotonic))
                           if started_monotonic is not None else None) if active_rec else None
                live_ready = bool(active_rec and (
                    active_rec.get("live_ready") or self._live_dvr_is_ready(session_dir)))
                if active_rec and live_ready:
                    active_rec["live_ready"] = True
                duration = video_meta.get("duration_seconds")
                if duration is None and active_rec:
                    duration = elapsed
                items.append({
                    "key": key,
                    "platform": platform_value,
                    "platform_label": PLATFORM_LABELS[platform_value],
                    "channel": channel_name,
                    "channel_ref": channel_ref(platform_value, channel_name),
                    "avatar_url": avatar_url,
                    "title": str(stream_meta.get("title") or meta.get("title") or "").strip(),
                    "category": str(stream_meta.get("category") or "").strip(),
                    "quality": str(video_meta.get("quality") or ""),
                    "folder": session_dir.name,
                    "started": meta.get("capture_started_local") or meta.get("capture_started_utc"),
                    "stopped": meta.get("stopped_utc"),
                    "completed": bool(meta.get("stopped_utc")) and not active_rec,
                    "recording": recording,
                    "stopping": stopping,
                    "live_ready": live_ready,
                    "elapsed_seconds": elapsed,
                    "stream_url": channel_url(platform_value, channel_name),
                    "size_bytes": total_size,
                    "size": pretty_size(total_size),
                    "video_size_bytes": video_size,
                    "video_size": pretty_archive_video_size(video_size),
                    "messages": messages,
                    "video_name": video_path.name if video_path.is_file() else None,
                    "has_video": video_path.is_file(),
                    "has_chat": chat_path.is_file(),
                    "duration": duration,
                    "width": live_width or video_meta.get("width"),
                    "height": live_height or video_meta.get("height"),
                    "modified": modified,
                    "_started_sort": started_sort,
                })
        except OSError:
            return []

        items.sort(
            key=lambda x: (
                bool(x.get("recording") or x.get("stopping")),
                float(x.get("_started_sort") or x.get("modified") or 0),
                str(x.get("key") or ""),
            ),
            reverse=True,
        )
        for item in items:
            item.pop("_started_sort", None)
        with self.lock:
            self._archive_cache = items
            self._archive_cache_time = time.monotonic()
        return items[:limit]

    def _archive_session_dir(self, key: str) -> Path:
        # Archive identifiers are root-relative paths, not opaque ASCII IDs.
        # Newer archive folder names contain the stream title and local
        # timestamp, so the final component may include Unicode and exceed 100 characters.
        # Validate path components independently while still rejecting Windows
        # path separators, reserved punctuation, control characters and traversal.
        parts = str(key or "").split("/")

        def safe_component(part: str) -> bool:
            if not part or part in {".", ".."} or part != part.rstrip(" ."):
                return False
            if any(ord(char) < 32 or ord(char) == 127 or char in '<>:\"/\\|?*' for char in part):
                return False
            try:
                # Windows limits a single component to 255 UTF-16 code units.
                # Leave headroom for compatibility with tools and filesystem APIs.
                return len(part.encode("utf-16-le")) // 2 <= 250
            except UnicodeEncodeError:
                return False

        if len(parts) not in (2, 3) or not all(safe_component(part) for part in parts):
            raise ValueError("Invalid archive identifier.")
        root = Path(self.config.get("archive_root") or DEFAULT_ROOT).expanduser().resolve()
        target = (root.joinpath(*parts)).resolve()
        # The resolved target must remain strictly below the configured root.
        # This also protects against symlinks placed inside an archive directory.
        if root not in target.parents or not target.is_dir():
            raise FileNotFoundError("Archive folder not found.")
        return target

    def archive_file(self, key: str, filename: str) -> Path:
        if filename not in {"video.mp4", "video.ts", "chat.jsonl", "metadata.json"}:
            raise ValueError("Invalid archive file.")
        session_dir = self._archive_session_dir(key)
        target = (session_dir / filename).resolve()
        if session_dir.resolve() not in target.parents or not target.is_file():
            raise FileNotFoundError("Archive file not found.")
        return target

    def _decode_live_thumbnail_segment(self, segment_data: bytes, duration: float) -> tuple[bytes, ...]:
        """Decode a small set of preview frames from one independent HLS TS segment."""
        ffmpeg = str(self.config.get("ffmpeg_path") or "").strip()
        if not ffmpeg or not Path(ffmpeg).is_file():
            raise FileNotFoundError("FFmpeg is not configured for Live DVR thumbnails.")

        thumbnail_fps = min(2.0, 32.0 / max(0.1, duration))
        frame_count = max(1, min(32, int(math.ceil(max(0.1, duration) * thumbnail_fps - 1e-6))))
        command = [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-threads", "1",
            "-i", "pipe:0", "-map", "0:v:0", "-an", "-sn",
            "-vf", f"fps={thumbnail_fps:.8f},scale=352:198:force_original_aspect_ratio=decrease,pad=352:198:(ow-iw)/2:(oh-ih)/2,format=yuvj420p",
            "-frames:v", str(frame_count), "-q:v", "5", "-f", "image2pipe", "-c:v", "mjpeg", "pipe:1",
        ]
        try:
            result = subprocess.run(command, input=segment_data, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, timeout=12, check=False)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("FFmpeg timed out while decoding a Live DVR thumbnail segment.") from exc
        if result.returncode != 0:
            detail = (result.stderr or b"").decode("utf-8", errors="replace")[-600:]
            raise RuntimeError("FFmpeg could not decode a Live DVR thumbnail segment." + (" " + detail if detail else ""))

        # image2pipe writes consecutive JPEG files. Split them by their SOI/EOI markers.
        frames: list[bytes] = []
        cursor = 0
        data = result.stdout or b""
        while len(frames) < frame_count:
            start = data.find(b"\xff\xd8", cursor)
            if start < 0:
                break
            end = data.find(b"\xff\xd9", start + 2)
            if end < 0:
                break
            frames.append(data[start:end + 2])
            cursor = end + 2
        if not frames:
            raise RuntimeError("FFmpeg did not produce a Live DVR thumbnail frame.")
        return tuple(frames)

    def live_thumbnail(self, key: str, target_time: float) -> bytes:
        """Return a cached frame from the HLS byte-range segment nearest target_time.

        Each cache miss decodes the selected independent TS segment once and stores
        its 2-fps preview frames. It does not create or seek a second HLS video element.
        """
        if not math.isfinite(target_time):
            raise ValueError("Invalid Live DVR thumbnail time.")
        target_time = max(0.0, float(target_time))
        session_dir = self._archive_session_dir(key)
        manifest_path = session_dir / "live.m3u8"
        ts_path = session_dir / "video.ts"
        if not manifest_path.is_file() or not ts_path.is_file():
            raise FileNotFoundError("Live DVR thumbnails are not ready yet.")
        try:
            manifest = read_text_shared_delete(manifest_path, encoding="utf-8", errors="replace")
        except OSError:
            raise FileNotFoundError("Live DVR playlist is being updated. Try again shortly.") from None

        segments: list[dict[str, float | int]] = []
        pending_duration: float | None = None
        pending_range: tuple[int, int] | None = None
        next_byte_offset = 0
        timeline = 0.0
        for raw_line in manifest.splitlines():
            line = raw_line.strip().strip('"')
            if line.startswith("#EXTINF:"):
                try:
                    pending_duration = max(0.05, float(line.split(":", 1)[1].split(",", 1)[0]))
                except (TypeError, ValueError):
                    pending_duration = None
            elif line.startswith("#EXT-X-BYTERANGE:"):
                spec = line.split(":", 1)[1].strip()
                try:
                    if "@" in spec:
                        length_text, offset_text = spec.split("@", 1)
                        pending_range = (int(length_text), int(offset_text))
                    else:
                        length = int(spec)
                        pending_range = (length, next_byte_offset)
                except (TypeError, ValueError):
                    pending_range = None
            elif line and not line.startswith("#"):
                if (Path(line.replace("\\", "/")).name == "video.ts"
                        and pending_duration is not None and pending_range is not None):
                    length, offset = pending_range
                    if 0 < length <= 128 * 1024 * 1024 and offset >= 0:
                        segments.append({
                            "index": len(segments), "start": timeline, "duration": pending_duration,
                            "length": length, "offset": offset,
                        })
                        timeline += pending_duration
                        next_byte_offset = offset + length
                pending_duration = None
                pending_range = None

        if not segments:
            raise FileNotFoundError("Live DVR does not contain a completed HLS segment yet.")

        selected = segments[-1]
        for segment in segments:
            start = float(segment["start"])
            end = start + float(segment["duration"])
            if target_time < end:
                selected = segment
                break
        segment_start = float(selected["start"])
        segment_duration = float(selected["duration"])
        relative_time = max(0.0, min(segment_duration - 0.05, target_time - segment_start))
        thumbnail_fps = min(2.0, 32.0 / max(0.1, segment_duration))
        frame_index = int(round(relative_time * thumbnail_fps))
        cache_key = (str(session_dir.resolve()), int(selected["offset"]), int(selected["length"]))

        with self._live_thumbnail_cache_lock:
            cached_frames = self._live_thumbnail_cache.get(cache_key)
            if cached_frames is not None:
                self._live_thumbnail_cache.move_to_end(cache_key)
                return cached_frames[min(frame_index, len(cached_frames) - 1)]
            inflight = self._live_thumbnail_inflight.get(cache_key)
            generate_here = inflight is None
            if generate_here:
                inflight = threading.Event()
                self._live_thumbnail_inflight[cache_key] = inflight

        if not generate_here:
            if not inflight.wait(timeout=13):
                raise FileNotFoundError("Live DVR thumbnail is still being prepared.")
            with self._live_thumbnail_cache_lock:
                cached_frames = self._live_thumbnail_cache.get(cache_key)
                if cached_frames is not None:
                    self._live_thumbnail_cache.move_to_end(cache_key)
                    return cached_frames[min(frame_index, len(cached_frames) - 1)]
            raise FileNotFoundError("Live DVR thumbnail is not available yet.")

        try:
            length = int(selected["length"])
            offset = int(selected["offset"])
            file_size = ts_path.stat().st_size
            if offset + length > file_size:
                raise FileNotFoundError("The latest Live DVR segment is still being written.")
            with ts_path.open("rb") as handle:
                handle.seek(offset)
                segment_data = handle.read(length)
            if len(segment_data) != length:
                raise FileNotFoundError("The latest Live DVR segment is still being written.")
            # Serialize cache misses across sessions so preview decoding cannot
            # create a burst of simultaneous FFmpeg processes during rapid scrubbing.
            with self._live_thumbnail_decode_lock:
                frames = self._decode_live_thumbnail_segment(segment_data, segment_duration)
            with self._live_thumbnail_cache_lock:
                self._live_thumbnail_cache[cache_key] = frames
                self._live_thumbnail_cache.move_to_end(cache_key)
                while len(self._live_thumbnail_cache) > 180:
                    self._live_thumbnail_cache.popitem(last=False)
            return frames[min(frame_index, len(frames) - 1)]
        finally:
            with self._live_thumbnail_cache_lock:
                event = self._live_thumbnail_inflight.pop(cache_key, None)
                if event is not None:
                    event.set()

    def live_manifest(self, key: str) -> bytes:
        """Return a no-store HLS playlist whose single-file segment points to this local archive."""
        session_dir = self._archive_session_dir(key)
        manifest = session_dir / "live.m3u8"
        ts_path = session_dir / "video.ts"
        if not manifest.is_file() or not ts_path.is_file():
            raise FileNotFoundError("Live DVR is still preparing. Wait for the first HLS segment.")
        try:
            raw = read_text_shared_delete(manifest, encoding="utf-8", errors="replace")
        except (OSError, UnicodeError):
            raise FileNotFoundError("Live DVR is updating its playlist. Try opening it again in a few seconds.") from None
        if (not raw.lstrip().startswith("#EXTM3U") or "#EXTINF:" not in raw
                or "#EXT-X-BYTERANGE:" not in raw or "video.ts" not in raw):
            raise FileNotFoundError("Live DVR is waiting for the first segment to finish. Try again in a few seconds.")
        encoded_key = urllib.parse.quote(key, safe="")
        segment_url = f"/api/archive-file?key={encoded_key}&file=video.ts"
        output = []
        replaced_uri = False
        for line in raw.splitlines():
            trimmed = line.strip().strip('"')
            if trimmed and not trimmed.startswith("#") and Path(trimmed.replace("\\", "/")).name == "video.ts":
                output.append(segment_url)
                replaced_uri = True
            else:
                output.append(line)
        if not replaced_uri:
            raise ValueError("The Live DVR playlist does not contain a reference to the single video.ts file.")
        return ("\n".join(output) + "\n").encode("utf-8")

    def live_chat_chunk(self, key: str, offset: int = 0, max_bytes: int = 1024 * 1024) -> dict[str, Any]:
        """Read only complete appended JSONL lines so polling never splits a UTF-8 message."""
        chat_path = self.archive_file(key, "chat.jsonl")
        size = chat_path.stat().st_size
        offset = max(0, min(int(offset or 0), size))
        with chat_path.open("rb") as handle:
            handle.seek(offset)
            chunk = handle.read(max(4096, min(int(max_bytes), 2 * 1024 * 1024)))
        if not chunk:
            complete = b""
            next_offset = offset
        else:
            last_newline = chunk.rfind(b"\n")
            if last_newline < 0:
                complete = b""
                next_offset = offset
            else:
                complete = chunk[:last_newline + 1]
                next_offset = offset + last_newline + 1
        return {"data": complete.decode("utf-8", errors="replace"), "offset": next_offset,
                "file_size": size, "has_more": next_offset < size}

    def live_session_state(self, key: str) -> dict[str, Any]:
        session_dir = self._archive_session_dir(key)
        resolved = session_dir.resolve()
        with self.lock:
            active = next((rec for rec in self.recordings.values()
                           if rec["session_dir"].resolve() == resolved), None)
        metadata = load_json(session_dir / "metadata.json", {}) or {}
        mp4 = session_dir / "video.mp4"
        ts = session_dir / "video.ts"
        return {"active": bool(active and not active.get("stop_requested")),
                "stopping": bool(active and active.get("stop_requested")),
                "completed": bool(not active and metadata.get("stopped_utc")),
                "mp4_available": mp4.is_file(), "ts_available": ts.is_file(),
                "title": str((metadata.get("stream") or {}).get("title") or ""),
                "elapsed_seconds": (max(0.0, time.monotonic() - float(active["started_monotonic"]))
                                    if active and active.get("started_monotonic") is not None else None),
                "dvr_bytes": int(ts.stat().st_size) if ts.is_file() else 0,
                "chat_bytes": int((session_dir / "chat.jsonl").stat().st_size) if (session_dir / "chat.jsonl").is_file() else 0}

    def open_archive_source(self, key: str) -> dict[str, Any]:
        """Open any recognized archive folder, even if its media is still being recovered."""
        session_dir = self._archive_session_dir(key)
        if not (session_dir / "metadata.json").is_file():
            raise FileNotFoundError("Archive metadata was not found in this folder.")
        try:
            if os.name == "nt":
                explorer = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "explorer.exe")
                # Ask Explorer to create a separate folder window in restored mode.
                params = f'/n,/e,"{session_dir}"'
                result = ctypes.windll.shell32.ShellExecuteW(None, "open", explorer, params, None, 9)
                if result <= 32:
                    raise OSError(f"Explorer ShellExecute failed: {result}")

                # Explorer may route the request to its already-running process and ignore
                # ShellExecute's nShowCmd. Restore the actual folder window after it appears.
                from ctypes import wintypes

                user32 = ctypes.WinDLL("user32", use_last_error=True)
                enum_proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
                user32.IsWindowVisible.argtypes = [wintypes.HWND]
                user32.IsWindowVisible.restype = wintypes.BOOL
                user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
                user32.GetClassNameW.restype = ctypes.c_int
                user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
                user32.GetWindowTextW.restype = ctypes.c_int
                user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
                user32.ShowWindow.restype = wintypes.BOOL
                target_name = session_dir.name.casefold()

                for attempt in range(18):
                    explorer_windows: list[tuple[int, str]] = []

                    @enum_proc_type
                    def collect_window(hwnd: int, _lparam: int) -> bool:
                        if not user32.IsWindowVisible(hwnd):
                            return True
                        class_buffer = ctypes.create_unicode_buffer(128)
                        user32.GetClassNameW(hwnd, class_buffer, len(class_buffer))
                        if class_buffer.value not in ("CabinetWClass", "ExploreWClass"):
                            return True
                        title_buffer = ctypes.create_unicode_buffer(512)
                        user32.GetWindowTextW(hwnd, title_buffer, len(title_buffer))
                        explorer_windows.append((int(hwnd), title_buffer.value))
                        return True

                    user32.EnumWindows.argtypes = [enum_proc_type, wintypes.LPARAM]
                    user32.EnumWindows.restype = wintypes.BOOL
                    user32.EnumWindows(collect_window, 0)
                    matching = next((hwnd for hwnd, title in explorer_windows
                                     if target_name and target_name in title.casefold()), None)
                    # EnumWindows returns windows from front to back. If Explorer hides the
                    # folder name in its title (for example with tabs), use the frontmost
                    # Explorer window only after giving the new folder window time to appear.
                    candidate = matching or (explorer_windows[0][0] if attempt == 17 and explorer_windows else None)
                    if candidate:
                        user32.ShowWindow(wintypes.HWND(candidate), 9)  # SW_RESTORE
                        break
                    time.sleep(0.1)
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(session_dir)])
            else:
                subprocess.Popen(["xdg-open", str(session_dir)])
        except Exception as exc:
            raise RuntimeError(f"Не удалось открыть папку архива: {exc}") from None
        return {"ok": True, "message": "Открываю папку записи в Проводнике.", "folder": str(session_dir)}

    def delete_archive(self, key: str) -> None:
        session_dir = self._archive_session_dir(key)
        with self.lock:
            if any(rec["session_dir"].resolve() == session_dir.resolve() for rec in self.recordings.values()):
                raise ValueError("Нельзя удалить архив, пока трансляция записывается.")
        meta_path = session_dir / "metadata.json"
        if not meta_path.is_file():
            raise ValueError("В папке нет metadata.json. Удаление разрешено только для распознанных архивов.")
        metadata = load_json(meta_path, {}) or {}
        if not isinstance(metadata, dict) or not metadata.get("channel"):
            raise ValueError("Не удалось подтвердить, что папка является архивом Stream Archive Manager.")
        shutil.rmtree(session_dir)
        with self.lock:
            self._archive_cache_time = 0.0
        platform = str(metadata.get("platform") or "Kick")
        channel = str(metadata.get("channel") or session_dir.parent.name)
        self._add_log("manager", f"Удалён архив {platform} / {channel} / {session_dir.name}.")

    def shutdown(self) -> None:
        self.stop_event.set()
        # Wake the monitor thread immediately even if it is waiting for the next poll.
        self.scan_event.set()
        with self.lock:
            channels = list(self.recordings.keys())
        for channel in channels:
            try:
                self.stop_recording(channel, manual=False)
            except Exception:
                pass


MANAGER = Manager()
atexit.register(MANAGER.shutdown)


PLAYER_BOOTSTRAP = r"""
<script>
(async () => {
  const params = new URLSearchParams(location.search);
  const archiveKey = params.get('archive');
  const liveKey = params.get('live');
  if (!archiveKey && !liveKey) return;
  const key = liveKey || archiveKey;
  const status = document.getElementById('loadStatus');
  const setStatus = (text, error = false) => {
    if (status) { status.textContent = text; status.className = 'status ' + (error ? 'error' : ''); }
  };
  const fileUrl = (file) => '/api/archive-file?' + new URLSearchParams({key, file});
  const fetchFile = async (file) => {
    let response;
    try { response = await fetch(fileUrl(file), {cache:'no-store'}); }
    catch (error) { throw new Error(`Не удалось связаться с локальным менеджером при загрузке ${file}: ${error.message || error}`); }
    if (!response.ok) {
      let detail = '';
      try { const data = await response.json(); detail = data.error || ''; } catch (_) {}
      throw new Error(`Не удалось загрузить ${file} (HTTP ${response.status})${detail ? ': ' + detail : ''}`);
    }
    return response;
  };
  async function ensureHlsLibrary() {
    if (window.Hls) return;
    const sources = [
      'https://cdn.jsdelivr.net/npm/hls.js@1.7.5/dist/hls.min.js',
      'https://unpkg.com/hls.js@1.7.5/dist/hls.min.js'
    ];
    let lastError = null;
    for (const src of sources) {
      try {
        await new Promise((resolve, reject) => {
          const script = document.createElement('script');
          script.src = src;
          script.async = true;
          script.onload = resolve;
          script.onerror = () => { script.remove(); reject(new Error('HLS.js CDN недоступен')); };
          document.head.appendChild(script);
        });
        if (window.Hls) return;
      } catch (error) { lastError = error; }
    }
    throw new Error('Не удалось загрузить HLS.js. Проверь доступ к cdn.jsdelivr.net или unpkg.com через браузер.');
  }
  try {
    setStatus(liveKey ? 'Открываю live DVR: готовлю видео и чат…' : 'Загружаю архив из Stream Archive Manager…');
    let initialLiveChatOffset = 0;
    let chatBlob;
    if (liveKey) {
      try {
        const initialChatResponse = await fetch('/api/live-chat?' + new URLSearchParams({key, offset:'0'}), {cache:'no-store'});
        if (initialChatResponse.ok) {
          const initialChat = await initialChatResponse.json();
          chatBlob = new Blob([String(initialChat.data || '')], {type:'application/json'});
          initialLiveChatOffset = Number(initialChat.offset || 0);
        } else {
          chatBlob = new Blob([], {type:'application/json'});
        }
      } catch (_) {
        chatBlob = new Blob([], {type:'application/json'});
      }
    } else {
      const chatResponse = await fetchFile('chat.jsonl');
      chatBlob = await chatResponse.blob();
    }
    const metaBlob = await (await fetchFile('metadata.json')).blob();
    const makeFileList = (input, file) => { const dt = new DataTransfer(); dt.items.add(file); input.files = dt.files; input.dispatchEvent(new Event('change', {bubbles:true})); };
    makeFileList(document.getElementById('chatFile'), new File([chatBlob], 'chat.jsonl', {type:'application/json'}));
    makeFileList(document.getElementById('metadataFile'), new File([metaBlob], 'metadata.json', {type:'application/json'}));
    if (liveKey) {
      await ensureHlsLibrary();
      const [manifestResponse, stateResponse] = await Promise.all([
        fetch('/api/live-manifest?' + new URLSearchParams({key}), {cache:'no-store'}),
        fetch('/api/live-state?' + new URLSearchParams({key}), {cache:'no-store'})
      ]);
      if (!manifestResponse.ok) {
        let detail = ''; try { detail = (await manifestResponse.text()).slice(0, 300); } catch (_) {}
        throw new Error(`Live DVR пока не готов (HTTP ${manifestResponse.status}). ${detail}`);
      }
      if (!stateResponse.ok) throw new Error('Не удалось получить состояние активной записи.');
      const state = await stateResponse.json();
      window.__SAM_LIVE_MODE = true;
      window.__SAM_LIVE_HLS_URL = '/api/live-manifest?' + new URLSearchParams({key});
      window.__SAM_LIVE_THUMBNAIL_URL = '/api/live-thumbnail?' + new URLSearchParams({key});
      window.__SAM_LIVE_CHAT_URL = '/api/live-chat?' + new URLSearchParams({key});
      window.__SAM_LIVE_STATE_URL = '/api/live-state?' + new URLSearchParams({key});
      window.__SAM_LIVE_MP4_URL = fileUrl('video.mp4');
      window.__SAM_LIVE_CHAT_OFFSET = initialLiveChatOffset;
      makeFileList(document.getElementById('videoFile'), new File([], 'LIVE-DVR.m3u8', {type:'application/vnd.apple.mpegurl'}));
      if (typeof window.__samLoadArchive !== 'function') throw new Error('Не удалось инициализировать проигрыватель.');
      await window.__samLoadArchive();
      setStatus(state.stopping ? 'Recording завершается. Доступен просмотр уже записанной части.' : 'Live DVR подключён. Можно перематывать назад в пределах текущей записи.', 'ok');
      return;
    }
    const videoResponse = await fetchFile('video-info');
    const videoInfo = await videoResponse.json();
    makeFileList(document.getElementById('videoFile'), new File([], videoInfo.name || 'video.mp4', {type:'video/mp4'}));
    window.__SAM_REMOTE_VIDEO_URL = fileUrl(videoInfo.name || 'video.mp4');
    window.__SAM_REMOTE_STORYBOARD_KEY = key;
    window.__SAM_REMOTE_STORYBOARD_URL = '/api/archive-storyboard?' + new URLSearchParams({key});
    if (typeof window.__samLoadArchive !== 'function') throw new Error('Не удалось инициализировать проигрыватель.');
    await window.__samLoadArchive();
  } catch (error) {
    setStatus(error.message || String(error), true);
  }
})();
</script>
"""


class Handler(BaseHTTPRequestHandler):
    server_version = "StreamArchiveManager/2.4.14"

    def log_message(self, fmt: str, *args: Any) -> None:
        # Keep the terminal quiet; application logs live in the dashboard.
        return

    def _send_json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length > 1024 * 1024:
            raise ValueError("Слишком большой запрос.")
        raw = self.rfile.read(length) if length else b"{}"
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Ожидался JSON-объект.")
        return data

    def _send_file(self, path: Path, content_type: str | None = None, range_enabled: bool = False) -> None:
        size = path.stat().st_size
        content_type = content_type or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        range_header = self.headers.get("Range") if range_enabled else None
        start, end, status = 0, max(0, size - 1), 200
        if range_header:
            match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
            if match:
                if match.group(1):
                    start = int(match.group(1))
                if match.group(2):
                    end = min(int(match.group(2)), size - 1)
                if not match.group(1) and match.group(2):
                    length = int(match.group(2))
                    start = max(0, size - length)
                if start > end or start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
                status = 206
        length = max(0, end - start + 1)
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes" if range_enabled else "none")
        self.send_header("Cache-Control", "no-store")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with path.open("rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(1024 * 1024, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    # Browsers routinely cancel media range requests when seeking or switching archives.
                    return
                remaining -= len(chunk)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path == "/" or path == "/index.html":
            self._send_file(STATIC_DIR / "index.html", "text/html; charset=utf-8")
            return
        if path == "/player":
            player_path = STATIC_DIR / "SAM-VOD-Player-v30.html"
            html = player_path.read_text(encoding="utf-8")
            html = html.replace("videoObjectUrl = URL.createObjectURL(videoFile);", "videoObjectUrl = window.__SAM_REMOTE_VIDEO_URL || URL.createObjectURL(videoFile);")
            html = html.replace("  updatePlaybackButton();\n  updateVolumeControls();", "  window.__samLoadArchive = loadArchive;\n  updatePlaybackButton();\n  updateVolumeControls();")
            html = html.replace("</body>", PLAYER_BOOTSTRAP + "\n</body>")
            body = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if path.startswith("/_internal/reyohoho/") and path.endswith(".m3u8"):
            try:
                if not MANAGER.config.get("reyohoho_enabled"):
                    raise ValueError("ReYohoho disabled")
                manifest_id = re.fullmatch(r"/_internal/reyohoho/manifest/([a-f0-9]{32})\.m3u8", path)
                if manifest_id:
                    body = MANAGER.get_reyohoho_manifest(manifest_id.group(1))
                else:
                    raw_channel = path[len("/_internal/reyohoho/"):-len(".m3u8")]
                    channel = safe_channel_name(urllib.parse.unquote(raw_channel), "twitch")
                    body, proxy, qualities, _attempts = MANAGER.get_reyohoho_master(channel)
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.apple.mpegurl; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
            except Exception:
                # Do not expose proxy URLs, OAuth tokens, or upstream exception strings.
                message = b"ReYohoho playlist is unavailable. Check Stream Archive Manager settings."
                self.send_response(502)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(message)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(message)
            return
        if path == "/api/live-manifest":
            query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            key = query.get("key", [""])[0]
            try:
                body = MANAGER.live_manifest(key)
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.apple.mpegurl; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.send_header("Pragma", "no-cache")
                self.end_headers()
                self.wfile.write(body)
            except FileNotFoundError as exc:
                self._send_json({"error": str(exc)}, 404)
            except Exception as exc:
                self._send_json({"error": str(exc)}, 400)
            return
        if path == "/api/live-thumbnail":
            query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            key = query.get("key", [""])[0]
            try:
                target_time = float(query.get("time", ["0"])[0] or 0)
                body = MANAGER.live_thumbnail(key, target_time)
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(body)
            except FileNotFoundError as exc:
                self._send_json({"error": str(exc)}, 404)
            except Exception as exc:
                self._send_json({"error": str(exc)}, 400)
            return
        if path == "/api/live-chat":
            query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            key = query.get("key", [""])[0]
            try:
                offset = int(query.get("offset", ["0"])[0] or 0)
                self._send_json(MANAGER.live_chat_chunk(key, offset))
            except Exception as exc:
                self._send_json({"error": str(exc)}, 400)
            return
        if path == "/api/live-state":
            query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            key = query.get("key", [""])[0]
            try:
                self._send_json(MANAGER.live_session_state(key))
            except Exception as exc:
                self._send_json({"error": str(exc)}, 400)
            return
        if path == "/api/state":
            self._send_json(MANAGER.state())
            return
        if path == "/api/logs":
            channel = urllib.parse.parse_qs(parsed.query).get("channel", [""])[0]
            self._send_json({"lines": MANAGER.channel_logs(channel)})
            return
        if path == "/api/archive-storyboard":
            query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            key = query.get("key", [""])[0]
            try:
                self._send_json(MANAGER.archive_storyboard_status(key))
            except FileNotFoundError:
                self._send_json({"state": "unavailable", "reason": "archive_not_found"}, 404)
            except Exception as exc:
                self._send_json({"state": "error", "error": str(exc)}, 400)
            return
        if path == "/api/archive-storyboard-file":
            query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            key = query.get("key", [""])[0]
            filename = query.get("file", [""])[0]
            try:
                file_path = MANAGER.archive_storyboard_file(key, filename)
                self._send_file(file_path, "image/webp" if filename.endswith(".webp") else "image/jpeg")
            except FileNotFoundError:
                self._send_json({"error": "Storyboard image is not ready."}, 404)
            except Exception as exc:
                self._send_json({"error": str(exc)}, 400)
            return
        if path == "/api/archive-file":
            query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            key = query.get("key", [""])[0]
            filename = query.get("file", [""])[0]
            try:
                if filename == "video-info":
                    mp4 = MANAGER.archive_file(key, "video.mp4")
                    self._send_json({"name": mp4.name, "size": mp4.stat().st_size})
                    return
                if filename not in {"video.mp4", "video.ts", "chat.jsonl", "metadata.json"}:
                    self._send_json({"error": "Invalid archive file."}, 400)
                    return
                file_path = MANAGER.archive_file(key, filename)
                ctype = "video/mp4" if filename == "video.mp4" else "video/mp2t" if filename == "video.ts" else None
                self._send_file(file_path, ctype, range_enabled=filename in {"video.mp4", "video.ts"})
            except FileNotFoundError:
                self._send_json({"error": "Archive file not found. Проверьте, что запись завершена и MP4 создан."}, 404)
            except Exception as exc:
                self._send_json({"error": str(exc)}, 400)
            return
        if path.startswith("/api/archive/"):
            tail = path[len("/api/archive/"):]
            segments = tail.split("/")
            if len(segments) < 2:
                self._send_json({"error": "Некорректный адрес архива."}, 400); return
            key = urllib.parse.unquote(segments[0])
            if len(segments) == 2 and segments[1] == "video-info":
                try:
                    mp4 = MANAGER.archive_file(key, "video.mp4")
                    self._send_json({"name": mp4.name, "size": mp4.stat().st_size})
                except FileNotFoundError:
                    self._send_json({"error": "MP4 не найден. Recording могла ещё не завершиться."}, 404)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, 400)
                return
            if len(segments) == 2 and segments[1] in {"video.mp4", "video.ts", "chat.jsonl", "metadata.json"}:
                try:
                    file_path = MANAGER.archive_file(key, segments[1])
                    ctype = "video/mp4" if segments[1] == "video.mp4" else "video/mp2t" if segments[1] == "video.ts" else None
                    self._send_file(file_path, ctype, range_enabled=segments[1] in {"video.mp4", "video.ts"})
                except FileNotFoundError:
                    self._send_json({"error": "Файл не найден."}, 404)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, 400)
                return
        if path.startswith("/static/"):
            rel = path[len("/static/"):]
            if ".." in Path(rel).parts:
                self._send_json({"error": "Недопустимый путь."}, 400); return
            file_path = (STATIC_DIR / rel).resolve()
            if STATIC_DIR.resolve() not in file_path.parents or not file_path.is_file():
                self._send_json({"error": "Файл не найден."}, 404); return
            self._send_file(file_path)
            return
        self._send_json({"error": "Not found"}, 404)

    def do_POST(self) -> None:
        path = urllib.parse.urlparse(self.path).path
        try:
            payload = self._read_json()
            if path == "/api/channels":
                self._send_json({"channel": MANAGER.add_channel(payload)})
                return
            if path.startswith("/api/channels/"):
                tail = urllib.parse.unquote(path[len("/api/channels/"):])
                parts = tail.split("/")
                channel = parse_channel_ref(parts[0])[2]
                if len(parts) == 1:
                    result = MANAGER.update_channel(channel, payload)
                    self._send_json(result); return
                if len(parts) == 2 and parts[1] == "start":
                    self._send_json(MANAGER.start_recording(channel)); return
                if len(parts) == 2 and parts[1] == "stop":
                    self._send_json(MANAGER.stop_recording(channel)); return
            if path == "/api/archive-storyboard-generate":
                key = str(payload.get("key") or "")
                self._send_json(MANAGER.request_archive_storyboard(key))
                return
            if path == "/api/archive-storyboard-cancel":
                key = str(payload.get("key") or "")
                self._send_json(MANAGER.cancel_archive_storyboard(key))
                return
            if path == "/api/archive/merge-suggestions":
                self._send_json({"groups": MANAGER.merge_suggestions()})
                return
            if path == "/api/archive/merge":
                self._send_json(MANAGER.merge_archives(payload.get("keys") or []))
                return
            if path.startswith("/api/archive/") and path.endswith("/remux"):
                key = urllib.parse.unquote(path[len("/api/archive/"):-len("/remux")].strip("/"))
                self._send_json(MANAGER.remux_archive(key))
                return
            if path == "/api/monitoring":
                MANAGER.set_monitoring(bool(payload.get("enabled")))
                self._send_json({"ok": True}); return
            if path == "/api/scan":
                MANAGER.request_scan()
                self._send_json({"ok": True}); return
            if path == "/api/settings":
                MANAGER.update_settings(payload)
                self._send_json({"ok": True}); return
            if path == "/api/browse":
                result = MANAGER.browse_path(str(payload.get("field") or ""))
                self._send_json(result); return
            if path.startswith("/api/archive/") and path.endswith("/open-source"):
                key = urllib.parse.unquote(path[len("/api/archive/"):-len("/open-source")].strip("/"))
                self._send_json(MANAGER.open_archive_source(key)); return
            if path == "/api/reyohoho/test":
                self._send_json(MANAGER.test_reyohoho()); return
            self._send_json({"error": "Not found"}, 404)
        except (ValueError, KeyError, json.JSONDecodeError) as exc:
            self._send_json({"error": str(exc)}, 400)
        except Exception as exc:
            self._send_json({"error": f"Внутренняя ошибка: {exc}"}, 500)

    def do_DELETE(self) -> None:
        path = urllib.parse.urlparse(self.path).path
        if path.startswith("/api/channels/"):
            try:
                channel = parse_channel_ref(path[len("/api/channels/"):])[2]
                MANAGER.remove_channel(channel)
                self._send_json({"ok": True})
            except Exception as exc:
                self._send_json({"error": str(exc)}, 400)
            return
        if path.startswith("/api/archive/"):
            try:
                key = urllib.parse.unquote(path[len("/api/archive/"):].strip("/"))
                MANAGER.delete_archive(key)
                self._send_json({"ok": True, "message": "Архив удалён."})
            except Exception as exc:
                self._send_json({"error": str(exc)}, 400)
            return
        self._send_json({"error": "Not found"}, 404)


def main() -> None:
    host = "127.0.0.1"
    port = int(os.environ.get("KICK_ARCHIVE_PORT", "8765"))
    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    url = f"http://{host}:{port}"
    print("=" * 64)
    chrome_mode = "--chrome" in sys.argv or "--html5" in sys.argv
    print("Stream Archive Manager 2.4.15")
    print(f"Local dashboard: {url}")
    if chrome_mode:
        print("Playback engine: Google Chrome HTML5 Video (Chromium media pipeline)")
    print(f"Archive folder:  {MANAGER.config.get('archive_root')}")
    if MANAGER.config.get("monitoring_enabled"):
        print("Monitoring is ON: at least one channel has Auto enabled.")
    else:
        print("Monitoring is OFF: enable Auto on a channel or start monitoring from the dashboard.")
    print("Keep this window open while the manager is running.")
    print("Press Ctrl+C to stop the manager.")
    print("=" * 64)
    if chrome_mode:
        configured_chrome = str(MANAGER.config.get("chrome_path") or "").strip()
        env_chrome = os.environ.get("SAM_CHROME", "").strip()
        chrome_candidates = [
            Path(env_chrome).expanduser() if env_chrome else None,
            Path(configured_chrome).expanduser() if configured_chrome else None,
            DEFAULT_CHROME,
        ]
        chrome_exe = next((candidate for candidate in chrome_candidates
                           if candidate is not None and candidate.is_file()), None)
        if chrome_exe is None:
            chrome_command = (shutil.which("chrome.exe") or shutil.which("chrome"))
            chrome_exe = Path(chrome_command) if chrome_command else None

        if chrome_exe is not None:
            try:
                subprocess.Popen(
                    [str(chrome_exe), url],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    close_fds=True,
                )
                print(f"Opened Stream Archive Manager in a Chrome browser tab: {chrome_exe}")
            except OSError as exc:
                print(f"Could not open a Chrome browser tab: {exc}")
                print("Opening the local dashboard in the default browser instead.")
                threading.Timer(1.0, lambda: webbrowser.open(url)).start()
        else:
            print("Google Chrome was not found. Opening the dashboard in the default browser.")
            threading.Timer(1.0, lambda: webbrowser.open(url)).start()

        try:
            server.serve_forever(poll_interval=0.5)
        except KeyboardInterrupt:
            print("\nStopping manager…")
        finally:
            MANAGER.shutdown()
            server.server_close()
        return
    if "--no-browser" not in sys.argv:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\nStopping manager…")
    finally:
        MANAGER.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()

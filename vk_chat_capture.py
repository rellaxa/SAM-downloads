from __future__ import annotations

"""Read-only VK Video Live public chat collector.

Uses the platform's public blog/connect endpoints and its Centrifugo WebSocket.
No VK ID login, browser profile, access token, or third-party package is required.
Messages are appended to Chat Archive Manager's common chat.jsonl format.
"""

import argparse
import base64
import hashlib
import html as html_lib
import json
import re
import os
import secrets
import signal
import socket
import ssl
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from pathlib import Path

API_BASE = "https://api.live.vkvideo.ru/v1"
WS_HOST = "pubsub.live.vkvideo.ru"
WS_PATH = "/connection/websocket?cf_protocol_version=v2"
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
STOP = threading.Event()


def log(message: str) -> None:
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{stamp}] {message}", flush=True)


def request_json(path: str, channel: str, timeout: float = 18.0) -> dict:
    url = API_BASE + path
    referer = f"https://live.vkvideo.ru/{urllib.parse.quote(channel, safe='')}"
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
            "Origin": "https://live.vkvideo.ru",
            "Referer": referer,
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(2 * 1024 * 1024 + 1)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"VK API returned HTTP {exc.code}.") from None
    except Exception as exc:
        raise RuntimeError(f"Could not connect to VK API ({type(exc).__name__}).") from None
    if len(raw) > 2 * 1024 * 1024:
        raise RuntimeError("VK API response exceeded the 2 MiB safety limit.")
    try:
        data = json.loads(raw.decode("utf-8-sig", errors="replace"))
    except json.JSONDecodeError:
        raise RuntimeError("VK API returned invalid JSON.") from None
    if not isinstance(data, dict):
        raise RuntimeError("VK API returned an unexpected response format.")
    return data


def request_app_config_token(timeout: float = 15.0) -> str:
    """Read the same anonymous WebSocket token embedded in VK Live's web app config."""
    request = urllib.request.Request(
        "https://live.vkvideo.ru/",
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
        },
        method="GET",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read(5 * 1024 * 1024 + 1)
    if len(raw) > 5 * 1024 * 1024:
        raise RuntimeError("VK Live page exceeded the 5 MiB safety limit.")
    page = raw.decode("utf-8-sig", errors="replace")
    match = re.search(
        r"<script\b[^>]*\bid=[\"']app-config[\"'][^>]*>(.*?)</script\s*>",
        page,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if not match:
        raise RuntimeError("VK Live page does not contain its app-config script.")
    try:
        config = json.loads(html_lib.unescape(match.group(1)).strip())
    except json.JSONDecodeError:
        raise RuntimeError("VK Live app-config contains invalid JSON.") from None
    websocket = config.get("websocket") if isinstance(config, dict) else None
    token = str(websocket.get("token") or "").strip() if isinstance(websocket, dict) else ""
    if not token:
        raise RuntimeError("VK Live app-config does not contain a WebSocket token.")
    return token


def _read_message_block(block: dict) -> tuple[str, dict | None]:
    kind = str(block.get("type") or "")
    if kind in {"text", "link"}:
        value = block.get("content")
        if isinstance(value, str):
            parsed = _decode_json_value(value)
            if isinstance(parsed, list) and parsed:
                return str(parsed[0] or ""), None
            if isinstance(parsed, dict):
                return str(parsed.get("text") or parsed.get("value") or ""), None
            return value, None
        if isinstance(value, list):
            return str(value[0] or "") if value else "", None
        if isinstance(value, dict):
            nested = value.get("text") or value.get("value") or value.get("content") or ""
            if isinstance(nested, list):
                nested = nested[0] if nested else ""
            return str(nested), None
    if kind == "mention":
        return str(block.get("displayName") or block.get("name") or block.get("nick") or ""), None
    if kind == "smile":
        name = str(block.get("name") or "")
        image_url = str(block.get("mediumUrl") or block.get("largeUrl") or block.get("smallUrl") or "")
        if name and image_url.startswith("https://"):
            return name, {"name": name, "url": image_url}
        return name, None
    return "", None


def _utf16_length(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


def _build_message(event: dict) -> dict | None:
    if str(event.get("type") or "").lower() not in {"message", "new_message"}:
        return None
    data = event.get("data")
    if not isinstance(data, dict):
        return None
    blocks = data.get("data") or data.get("blocks") or []
    if isinstance(blocks, dict):
        blocks = blocks.get("data") or blocks.get("blocks") or blocks.get("items") or []
    if not isinstance(blocks, list):
        blocks = []

    parts: list[str] = []
    emote_specs: list[tuple[int, int, str, str]] = []
    cursor = 0
    for block in blocks:
        if not isinstance(block, dict):
            continue
        text, emote = _read_message_block(block)
        text = text.strip()
        if not text:
            continue
        if parts:
            parts.append(" ")
            cursor += 1
        start = cursor
        parts.append(text)
        cursor += _utf16_length(text)
        if emote:
            emote_specs.append((start, max(start, cursor - 1), emote["name"], emote["url"]))

    message_text = "".join(parts).strip()
    if not message_text:
        fallback_text = data.get("text") or data.get("message") or ""
        if isinstance(fallback_text, dict):
            fallback_text = fallback_text.get("text") or fallback_text.get("content") or ""
        message_text = str(fallback_text or "").strip()
        emote_specs = []

    author_data = data.get("author") or data.get("user") or data.get("sender") or {}
    if not isinstance(author_data, dict):
        author_data = {}
    nick = str(author_data.get("nick") or author_data.get("name") or "").strip()
    display_name = str(author_data.get("displayName") or nick or "Unknown user").strip()
    color = author_data.get("nickColor")
    colour = ""
    if isinstance(color, int) and 0 <= color <= 0xFFFFFF and color:
        colour = f"#{color:06x}"
    elif isinstance(color, str) and re.fullmatch(r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})", color):
        colour = color

    # VK occasionally returns black/dark nickname colors, which disappear on
    # the player's dark chat background. Keep readable platform colors stable
    # per user so the same viewer keeps the same color throughout the archive.
    normalized = colour.lstrip("#")
    if len(normalized) == 3:
        normalized = "".join(char * 2 for char in normalized)
    rgb = tuple(int(normalized[index:index + 2], 16) for index in (0, 2, 4)) if len(normalized) == 6 else None
    brightness = (0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]) if rgb else 0
    if not rgb or brightness < 112:
        palette = ("#8FC7FF", "#FFB49D", "#BCA6FF", "#7EDDB7", "#FFD078", "#F39BC7", "#83DCE2", "#C6DA8A")
        identity = str(author_data.get("id") or nick or display_name or "vk-viewer").casefold()
        color_index = int.from_bytes(hashlib.sha256(identity.encode("utf-8", errors="replace")).digest()[:4], "big") % len(palette)
        colour = palette[color_index]

    # VK role icons look like decorative emoji beside the nickname in this
    # player. Keep chat lines clean; message emotes themselves are preserved.
    badges = []

    emotes = []
    for start, end, name, image_url in emote_specs:
        emotes.append({
            "name": name,
            "images": [{"url": image_url}],
            "locations": [f"{start}-{end}"],
        })

    created_at = data.get("createdAt") or data.get("created_at") or data.get("timestamp")
    if isinstance(created_at, str):
        try:
            from datetime import datetime
            created_at = int(datetime.fromisoformat(created_at.replace("Z", "+00:00")).timestamp() * 1000)
        except (ValueError, TypeError):
            created_at = 0
    if not isinstance(created_at, (int, float)) or created_at <= 0:
        created_at = int(time.time() * 1000)
    elif created_at < 100_000_000_000:
        created_at = int(created_at * 1000)
    else:
        created_at = int(created_at)

    return {
        "timestamp": created_at,
        "author": {
            "name": nick or display_name,
            "display_name": display_name,
            "colour": colour,
            "badges": badges,
            "user_id": author_data.get("id"),
            "avatar_url": author_data.get("avatarUrl") or "",
        },
        "message": message_text,
        "emotes": emotes,
        "message_type": "text_message",
        "platform": "VK Video Live",
        "message_id": data.get("id"),
        "is_private": bool(data.get("isPrivate", False)),
        "thread_id": data.get("threadId"),
    }


class WebSocketConnection:
    def __init__(self) -> None:
        raw = socket.create_connection((WS_HOST, 443), timeout=15)
        self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=WS_HOST)
        self.sock.settimeout(1.0)
        self.buffer = bytearray()
        self._handshake()

    def _handshake(self) -> None:
        key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
        request = (
            f"GET {WS_PATH} HTTP/1.1\r\n"
            f"Host: {WS_HOST}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "Origin: https://live.vkvideo.ru\r\n"
            f"User-Agent: {USER_AGENT}\r\n\r\n"
        )
        self.sock.sendall(request.encode("ascii"))
        response = bytearray()
        deadline = time.monotonic() + 15
        while b"\r\n\r\n" not in response:
            if time.monotonic() >= deadline:
                raise TimeoutError("VK chat WebSocket handshake timed out.")
            try:
                chunk = self.sock.recv(4096)
            except socket.timeout:
                continue
            if not chunk:
                raise ConnectionError("VK chat server closed the handshake.")
            response.extend(chunk)
            if len(response) > 16384:
                raise RuntimeError("VK chat WebSocket handshake was too large.")
        # bytearray.split() returns bytearray parts. Header names are used as
        # dictionary keys below, and bytearray is unhashable, so freeze the
        # complete response before splitting it into header fields.
        response_bytes = bytes(response)
        header, remainder = response_bytes.split(b"\r\n\r\n", 1)
        first_line = header.split(b"\r\n", 1)[0]
        if b" 101 " not in first_line:
            raise ConnectionError("VK chat WebSocket upgrade was rejected.")
        accept_expected = base64.b64encode(hashlib.sha1((key + WS_GUID).encode("ascii")).digest())
        headers = {}
        for line in header.split(b"\r\n")[1:]:
            if b":" in line:
                name, value = line.split(b":", 1)
                headers[name.strip().lower()] = value.strip()
        if headers.get(b"sec-websocket-accept") != accept_expected:
            raise ConnectionError("VK chat WebSocket returned an invalid handshake signature.")
        self.buffer.extend(remainder)

    def _send_frame(self, opcode: int, payload: bytes = b"") -> None:
        mask = secrets.token_bytes(4)
        size = len(payload)
        first = bytes((0x80 | (opcode & 0x0F),))
        if size < 126:
            header = first + bytes((0x80 | size,))
        elif size <= 0xFFFF:
            header = first + bytes((0x80 | 126,)) + struct.pack("!H", size)
        else:
            header = first + bytes((0x80 | 127,)) + struct.pack("!Q", size)
        masked = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
        self.sock.sendall(header + mask + masked)

    def send_json(self, value: dict) -> None:
        self._send_frame(1, json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    def _read_exact(self, size: int, initial_timeout: float | None = None) -> bytes | None:
        deadline = time.monotonic() + initial_timeout if initial_timeout is not None else None
        received_any = bool(self.buffer)
        while len(self.buffer) < size:
            if STOP.is_set():
                return None
            try:
                chunk = self.sock.recv(max(4096, size - len(self.buffer)))
            except socket.timeout:
                if not received_any and deadline is not None and time.monotonic() >= deadline:
                    return None
                continue
            if not chunk:
                return None
            received_any = True
            self.buffer.extend(chunk)
        result = bytes(self.buffer[:size])
        del self.buffer[:size]
        return result

    def receive_text(self, timeout: float = 2.0) -> str | None:
        fragments = bytearray()
        initial = True
        message_opcode = 0
        while not STOP.is_set():
            head = self._read_exact(2, timeout if initial else None)
            if head is None:
                return None
            initial = False
            first, second = head
            fin = bool(first & 0x80)
            opcode = first & 0x0F
            masked = bool(second & 0x80)
            length = second & 0x7F
            if length == 126:
                ext = self._read_exact(2)
                if ext is None:
                    return None
                length = struct.unpack("!H", ext)[0]
            elif length == 127:
                ext = self._read_exact(8)
                if ext is None:
                    return None
                length = struct.unpack("!Q", ext)[0]
            if length > 4 * 1024 * 1024:
                raise RuntimeError("VK chat sent a frame larger than 4 MiB.")
            mask = self._read_exact(4) if masked else b""
            if masked and mask is None:
                return None
            payload = self._read_exact(length) if length else b""
            if payload is None:
                return None
            if masked:
                payload = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))

            if opcode == 8:
                raise ConnectionError("VK chat WebSocket was closed by the server.")
            if opcode == 9:
                self._send_frame(10, payload)
                continue
            if opcode == 10:
                continue
            if opcode == 1:
                message_opcode = 1
                fragments.extend(payload)
            elif opcode == 0 and message_opcode == 1:
                fragments.extend(payload)
            else:
                continue

            if fin and message_opcode == 1:
                return fragments.decode("utf-8", errors="replace")
        return None

    def close(self) -> None:
        try:
            self._send_frame(8, b"")
        except Exception:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def _wait_for_method(ws: WebSocketConnection, method_id: int, timeout: float = 18.0) -> None:
    deadline = time.monotonic() + timeout
    while not STOP.is_set() and time.monotonic() < deadline:
        remaining = max(0.1, deadline - time.monotonic())
        raw = ws.receive_text(timeout=min(2.0, remaining))
        if raw is None:
            continue
        if raw == "{}":
            ws.send_json({})
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict) or data.get("id") != method_id:
            continue
        error = data.get("error")
        if error:
            code = error.get("code") if isinstance(error, dict) else "unknown"
            raise RuntimeError(f"VK chat server rejected a connection command (code {code}).")
        return
    if not STOP.is_set():
        raise TimeoutError("VK chat server did not acknowledge a connection command.")


def _chat_owner_id(chat_user: dict) -> str:
    """Return the owner ID used by VK's public channel-chat WebSocket topic."""
    candidates = [chat_user]
    for key in ("data", "blog", "channel"):
        nested = chat_user.get(key)
        if isinstance(nested, dict):
            candidates.append(nested)
    for item in list(candidates):
        owner = item.get("owner")
        if isinstance(owner, dict):
            candidates.append(owner)
    for item in candidates:
        value = item.get("id")
        if value not in (None, "") and str(value).isdigit():
            return str(value)
    raise RuntimeError("VK chat-user API response does not contain data.owner.id.")


def _legacy_public_chat_channel(blog: dict) -> str:
    """Keep the old public-chat topic as a secondary compatibility subscription."""
    candidates = [blog]
    nested = blog.get("data")
    if isinstance(nested, dict):
        candidates.append(nested)
        if isinstance(nested.get("blog"), dict):
            candidates.append(nested["blog"])
    if isinstance(blog.get("blog"), dict):
        candidates.append(blog["blog"])
    value = ""
    for item in candidates:
        value = str(item.get("publicWebSocketChannel") or item.get("public_web_socket_channel") or "").strip()
        if value:
            break
    if not value:
        return ""
    if ":" not in value:
        return f"public-chat:{value}"
    prefix, channel_id = value.split(":", 1)
    if prefix in {"public-chat", "channel-chat"} and channel_id:
        return f"{prefix}:{channel_id}"
    return ""


def _decode_json_value(value):
    """Decode JSON encoded inside JSON fields without assuming one envelope depth."""
    for _ in range(2):
        if not isinstance(value, str):
            break
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            break
    return value


def _iter_vk_events(packet):
    """Yield (channel, event) entries from Centrifugo single or batched push packets."""
    packet = _decode_json_value(packet)
    entries = packet if isinstance(packet, list) else [packet]
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        push_value = entry.get("push")
        pushes = push_value if isinstance(push_value, list) else [push_value]
        if push_value is None and isinstance(entry.get("pub"), dict):
            pushes = [entry]
        for push in pushes:
            if not isinstance(push, dict):
                continue
            pub = push.get("pub")
            if not isinstance(pub, dict):
                continue
            publication = _decode_json_value(pub.get("data"))
            events = publication if isinstance(publication, list) else [publication]
            channel = str(push.get("channel") or "")
            for event in events:
                event = _decode_json_value(event)
                if isinstance(event, dict):
                    yield channel, event


def run_collector(channel: str, output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    seen_ids: set[str] = set()
    seen_order: deque[str] = deque(maxlen=5000)
    retry_delay = 2.0

    with output.open("a", encoding="utf-8", errors="replace", buffering=1) as target:
        while not STOP.is_set():
            ws = None
            try:
                # VK's public chat endpoint identifies the channel by owner ID.
                # The actual Centrifugo topic is channel-chat:<owner_id>.
                blog = {}
                try:
                    chat_user = request_json(
                        f"/blog/{urllib.parse.quote(channel, safe='')}/public_video_stream/chat/user/",
                        channel,
                    )
                    owner_id = _chat_owner_id(chat_user)
                except Exception as chat_user_error:
                    # Some API deployments expose owner.id directly on the blog
                    # payload. Keep this fallback, but never fall back to the old
                    # topic unless no owner ID can be resolved.
                    blog = request_json(f"/blog/{urllib.parse.quote(channel, safe='')}", channel)
                    try:
                        owner_id = _chat_owner_id(blog)
                    except Exception:
                        raise RuntimeError(
                            f"Could not resolve VK chat owner ID ({chat_user_error})."
                        ) from None

                if not blog:
                    try:
                        blog = request_json(f"/blog/{urllib.parse.quote(channel, safe='')}", channel)
                    except Exception:
                        blog = {}
                channels = [f"channel-chat:{owner_id}"]
                legacy_channel = _legacy_public_chat_channel(blog)
                if legacy_channel and legacy_channel not in channels:
                    channels.append(legacy_channel)

                try:
                    token = request_app_config_token()
                except Exception as app_config_error:
                    token_data = request_json("/ws/connect", channel)
                    token_payload = token_data.get("data") if isinstance(token_data.get("data"), dict) else token_data
                    token = str(token_payload.get("token") or "").strip()
                    if not token:
                        raise RuntimeError(
                            f"Could not get VK WebSocket token from app-config or API ({app_config_error})."
                        ) from None
                    log("VK Live app-config token unavailable; using the public API token fallback.")

                ws = WebSocketConnection()
                ws.send_json({"connect": {"token": token, "name": "js"}, "id": 1})
                _wait_for_method(ws, 1)

                for subscription_id, chat_channel in enumerate(channels, start=2):
                    ws.send_json({"subscribe": {"channel": chat_channel}, "id": subscription_id})
                    try:
                        _wait_for_method(ws, subscription_id)
                    except Exception as subscription_error:
                        if subscription_id == 2:
                            raise
                        log(f"VK compatibility subscription {chat_channel} was rejected: {subscription_error}")
                        continue
                    log(f"Subscribed to VK chat channel {chat_channel}.")

                log("Connected to the VK Video Live public chat (read-only mode); waiting for new messages.")
                retry_delay = 2.0
                packet_count = 0
                publication_count = 0
                message_event_count = 0
                saved_count = 0
                last_diagnostic = time.monotonic()
                first_unrecognized_logged = False

                while not STOP.is_set():
                    raw = ws.receive_text(timeout=2.0)
                    if raw is None:
                        now = time.monotonic()
                        if now - last_diagnostic >= 60:
                            log(
                                "VK chat connection is alive: "
                                f"{packet_count} WebSocket packets, {publication_count} publications, "
                                f"{message_event_count} message events, {saved_count} messages saved."
                            )
                            last_diagnostic = now
                        continue
                    if raw == "{}":
                        ws.send_json({})
                        continue
                    try:
                        packet = json.loads(raw)
                    except json.JSONDecodeError:
                        continue

                    packet_count += 1
                    for chat_channel, event_item in _iter_vk_events(packet):
                        publication_count += 1
                        event_type = str(event_item.get("type") or "").lower()
                        if event_type not in {"message", "new_message"}:
                            continue
                        message_event_count += 1
                        item = _build_message(event_item)
                        if not item:
                            if not first_unrecognized_logged:
                                data = event_item.get("data")
                                data_keys = sorted(data.keys()) if isinstance(data, dict) else []
                                log(
                                    "VK chat received a message event but could not normalize it "
                                    f"(channel={chat_channel or 'unknown'}, data keys={data_keys})."
                                )
                                first_unrecognized_logged = True
                            continue
                        message_id = str(item.get("message_id") or "")
                        if message_id and message_id in seen_ids:
                            continue
                        if message_id:
                            if len(seen_order) == seen_order.maxlen:
                                expired = seen_order.popleft()
                                seen_ids.discard(expired)
                            seen_order.append(message_id)
                            seen_ids.add(message_id)
                        target.write(json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n")
                        target.flush()
                        saved_count += 1
                        if saved_count == 1:
                            log("First VK chat message was saved to chat.jsonl.")
                        elif saved_count % 50 == 0:
                            log(f"Saved {saved_count} VK chat messages to chat.jsonl.")

                    now = time.monotonic()
                    if now - last_diagnostic >= 60:
                        log(
                            "VK chat connection is alive: "
                            f"{packet_count} WebSocket packets, {publication_count} publications, "
                            f"{message_event_count} message events, {saved_count} messages saved."
                        )
                        last_diagnostic = now
            except Exception as exc:
                if not STOP.is_set():
                    log(f"VK chat connection failed: {exc}")
            finally:
                if ws is not None:
                    ws.close()
            if STOP.is_set():
                break
            log(f"Reconnecting to VK chat in {retry_delay:g} seconds.")
            STOP.wait(retry_delay)
            retry_delay = min(30.0, retry_delay * 1.7)

    log("VK Video Live chat collector stopped.")


def request_stop(_signum=None, _frame=None) -> None:
    STOP.set()


def main() -> int:
    parser = argparse.ArgumentParser(description="Capture VK Video Live public chat to JSONL.")
    parser.add_argument("--channel", required=True, help="VK Video Live channel slug")
    parser.add_argument("--output", required=True, help="Destination chat.jsonl path")
    args = parser.parse_args()

    signal.signal(signal.SIGINT, request_stop)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, request_stop)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, request_stop)

    channel = args.channel.strip()
    if not channel or any(char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-" for char in channel):
        parser.error("Channel name contains unsupported characters.")
    try:
        log(f"Starting VK Video Live chat capture for {channel}.")
        run_collector(channel, Path(args.output))
        return 0
    except Exception as exc:
        log(f"VK chat collector failed: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

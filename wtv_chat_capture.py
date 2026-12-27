from __future__ import annotations

"""Capture the rendered W.TV live chat into Chat-Downloader-compatible JSONL.

Uses a dedicated Chrome profile + the local Chrome DevTools Protocol. No browser
cookies/tokens are read or exported by this helper. The user can sign in or
complete a browser verification in the dedicated Chrome window if W.TV asks.
"""

import argparse
from collections import deque
import base64
import hashlib
import json
import os
import secrets
import signal
import socket
import struct
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

STOP = False


def log(message: str) -> None:
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{stamp}] {message}", flush=True)


def request_json(url: str, timeout: float = 2.0):
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.loads(response.read(2_000_000).decode("utf-8", "replace"))


def choose_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class CDPWebSocket:
    def __init__(self, url: str, timeout: float = 1.0):
        parsed = urlsplit(url)
        if parsed.scheme != "ws" or parsed.hostname not in {"127.0.0.1", "localhost"}:
            raise RuntimeError("Chrome DevTools returned an unexpected WebSocket address.")
        self.sock = socket.create_connection((parsed.hostname, parsed.port or 80), timeout=5)
        self.sock.settimeout(timeout)
        path = parsed.path + (("?" + parsed.query) if parsed.query else "")
        key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {parsed.hostname}:{parsed.port or 80}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "Origin: http://127.0.0.1\r\n\r\n"
        )
        self.sock.sendall(request.encode("ascii"))
        response = b""
        while b"\r\n\r\n" not in response:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("Chrome DevTools closed the WebSocket handshake.")
            response += chunk
            if len(response) > 16384:
                raise RuntimeError("Chrome DevTools handshake was too large.")
        header, remainder = response.split(b"\r\n\r\n", 1)
        if b" 101 " not in header.split(b"\r\n", 1)[0]:
            raise RuntimeError("Chrome DevTools did not accept the WebSocket connection.")
        self._buffer = bytearray(remainder)
        self._pending_messages = deque()

    def send_text(self, text: str) -> None:
        payload = text.encode("utf-8")
        mask = secrets.token_bytes(4)
        first = 0x81
        length = len(payload)
        if length < 126:
            header = bytes((first, 0x80 | length))
        elif length < 65536:
            header = bytes((first, 0x80 | 126)) + struct.pack("!H", length)
        else:
            header = bytes((first, 0x80 | 127)) + struct.pack("!Q", length)
        masked = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
        self.sock.sendall(header + mask + masked)

    def _recv_exact(self, size: int) -> bytes:
        while len(self._buffer) < size:
            chunk = self.sock.recv(max(4096, size - len(self._buffer)))
            if not chunk:
                raise ConnectionError("Chrome DevTools WebSocket disconnected.")
            self._buffer.extend(chunk)
        result = bytes(self._buffer[:size])
        del self._buffer[:size]
        return result

    def _recv_socket_text(self):
        while True:
            try:
                head = self._recv_exact(2)
            except socket.timeout:
                return None
            b1, b2 = head
            opcode = b1 & 0x0F
            length = b2 & 0x7F
            masked = bool(b2 & 0x80)
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            if length > 8 * 1024 * 1024:
                raise RuntimeError("Chrome DevTools sent an oversized frame.")
            mask = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length) if length else b""
            if masked:
                payload = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
            if opcode == 8:
                raise ConnectionError("Chrome DevTools closed the WebSocket.")
            if opcode == 9:
                self._send_control(10, payload)
                continue
            if opcode == 1:
                return payload.decode("utf-8", "replace")

    def recv_text(self):
        if self._pending_messages:
            return self._pending_messages.popleft()
        return self._recv_socket_text()

    def call(self, command_id: int, method: str, params: dict | None = None, timeout: float = 12.0) -> dict:
        command = {"id": command_id, "method": method}
        if params is not None:
            command["params"] = params
        self.send_text(json.dumps(command))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            raw = self._recv_socket_text()
            if raw is None:
                continue
            try:
                message = json.loads(raw)
            except json.JSONDecodeError:
                self._pending_messages.append(raw)
                continue
            if message.get("id") == command_id:
                if message.get("error"):
                    error = message["error"]
                    raise RuntimeError(f"Chrome DevTools {method} failed (code {error.get('code', 'unknown')}).")
                return message.get("result") or {}
            # Runtime.bindingCalled can arrive before Runtime.evaluate's response.
            # Preserve it for the normal capture loop instead of discarding it.
            self._pending_messages.append(raw)
        raise TimeoutError(f"Chrome DevTools did not answer {method} within {timeout:g} seconds.")

    def _send_control(self, opcode: int, payload: bytes = b"") -> None:
        mask = secrets.token_bytes(4)
        length = len(payload)
        header = bytes((0x80 | opcode, 0x80 | length))
        masked = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
        self.sock.sendall(header + mask + masked)

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


CAPTURE_JS = r"""(() => {
  if (window.__samWtvCaptureInstalled) return 'already-installed';
  if (typeof window.wtvCapture !== 'function') return 'binding-missing';
  window.__samWtvCaptureInstalled = true;
  const seen = new Set();
  let container = null;
  let activeRoot = document;
  let observer = null;
  let count = 0;
  let initialised = false;
  let primingUntil = 0;
  let lastDiagnostic = 0;
  let lastContainerSignature = '';

  function sendStatus(payload) {
    try { window.wtvCapture(JSON.stringify(payload)); } catch (_) {}
  }

  function rootsToSearch() {
    const roots = [document];
    const visited = new Set(roots);
    // W.TV normally renders chat in the main document. Include same-origin
    // frames and open shadow roots to survive layout changes between releases.
    for (let i = 0; i < roots.length; i++) {
      const root = roots[i];
      let elements = [];
      try { elements = root.querySelectorAll ? root.querySelectorAll('*') : []; } catch (_) {}
      for (const element of elements) {
        try {
          if (element.shadowRoot && !visited.has(element.shadowRoot)) {
            visited.add(element.shadowRoot);
            roots.push(element.shadowRoot);
          }
          if (element.tagName === 'IFRAME' && element.contentDocument && !visited.has(element.contentDocument)) {
            visited.add(element.contentDocument);
            roots.push(element.contentDocument);
          }
        } catch (_) {}
      }
    }
    return roots;
  }

  function collectContent(root) {
    const result = { text: '', emotes: [] };
    function walk(node) {
      if (node.nodeType === Node.TEXT_NODE) {
        result.text += node.nodeValue || '';
        return;
      }
      if (node.nodeType !== Node.ELEMENT_NODE) return;
      const tag = node.tagName;
      if (/^(SCRIPT|STYLE|IFRAME|OBJECT|SVG|BUTTON)$/.test(tag)) return;
      if (tag === 'BR') { result.text += '\n'; return; }
      if (tag === 'IMG') {
        const alt = (node.getAttribute('alt') || '').trim();
        const src = node.getAttribute('src') || '';
        const start = result.text.length;
        result.text += alt;
        const end = result.text.length;
        if (alt && /^https?:/.test(src)) result.emotes.push({name: alt, src, start, end});
        return;
      }
      for (const child of node.childNodes) walk(child);
    }
    walk(root);
    const untrimmed = result.text;
    const leading = untrimmed.length - untrimmed.trimStart().length;
    result.text = untrimmed.trim();
    result.emotes = result.emotes.map(e => ({...e, start: e.start - leading, end: e.end - 1 - leading}))
      .filter(e => e.start >= 0 && e.end >= e.start && e.end < result.text.length);
    return result;
  }

  function findRows(root) {
    if (!root || !root.querySelectorAll) return [];
    let rows = Array.from(root.querySelectorAll('[data-testid^="message-"]'));
    if (rows.length) return rows;
    // Fallback: W.TV message rows have a username link beside a .break-words node.
    // Use the nearest shared parent, then de-duplicate candidates.
    const candidates = Array.from(root.querySelectorAll('.break-words'));
    const result = [];
    const added = new Set();
    for (const text of candidates) {
      let row = text.closest('[data-testid]') || text.parentElement;
      if (!row || !row.querySelector('a[href]')) continue;
      if (!added.has(row)) { added.add(row); result.push(row); }
    }
    return result;
  }

  function findContainer() {
    const roots = rootsToSearch();
    for (const root of roots) {
      try {
        const preferred = root.querySelector && root.querySelector('[data-chat-scroll-container]');
        if (preferred) return {root, container: preferred, selector: '[data-chat-scroll-container]'};
      } catch (_) {}
    }
    // Fallback if the data attribute changes: find message rows and walk up to
    // their nearest scrollable ancestor.
    for (const root of roots) {
      const rows = findRows(root);
      for (const row of rows) {
        let parent = row.parentElement;
        while (parent && parent !== document.body && parent !== document.documentElement) {
          try {
            const style = getComputedStyle(parent);
            const scrollable = /(auto|scroll)/.test(style.overflowY) || parent.scrollHeight > parent.clientHeight + 40;
            if (scrollable && parent.clientHeight > 40) return {root, container: parent, selector: 'scrollable-ancestor-fallback'};
          } catch (_) {}
          parent = parent.parentElement;
        }
      }
    }
    return null;
  }

  function diagnostic() {
    const now = Date.now();
    if (now - lastDiagnostic < 15000) return;
    lastDiagnostic = now;
    const roots = rootsToSearch();
    const summary = roots.map((root, index) => {
      let rows = 0, breaks = 0, links = 0, containers = 0, tooltips = 0;
      try { rows = root.querySelectorAll('[data-testid^="message-"]').length; } catch (_) {}
      try { breaks = root.querySelectorAll('.break-words').length; } catch (_) {}
      try { links = root.querySelectorAll('a[href]').length; } catch (_) {}
      try { containers = root.querySelectorAll('[data-chat-scroll-container]').length; } catch (_) {}
      try { tooltips = root.querySelectorAll('[data-testid="ui-tooltip"]').length; } catch (_) {}
      return {root: index, rows, breakWords: breaks, links, containers, tooltips};
    });
    const body = document.body;
    const pageText = (body && body.innerText ? body.innerText : '').toLowerCase();
    const pagePath = location.pathname || '';
    const chatRoute = /^\/[^/]+\/chat\/?$/.test(pagePath);
    const hasChallenge = /captcha|verify (that )?you are human|checking your browser|browser verification|cloudflare/.test(pageText);
    const hasSignIn = pageText.length < 1200 && /sign in|log in|войти|авторизац/.test(pageText);
    let pageState = 'page-loaded-chat-dom-not-found';
    if (!chatRoute) pageState = 'redirected-away-from-chat-route';
    else if (hasChallenge) pageState = 'browser-verification';
    else if (hasSignIn) pageState = 'sign-in-may-be-required';
    else if (!body || (!body.childElementCount && !pageText.trim())) pageState = 'blank-or-still-loading';
    else if (document.querySelector('[data-testid="chat-empty-state"]')) pageState = 'chat-open-but-empty';
    else if (document.querySelector('.chat-input-scrollable[contenteditable="true"]')) pageState = 'chat-input-present-but-message-list-not-found';
    const testIds = [];
    try {
      document.querySelectorAll('[data-testid]').forEach(element => {
        const value = element.getAttribute('data-testid');
        if (value && testIds.length < 12 && !testIds.includes(value)) testIds.push(value);
      });
    } catch (_) {}
    sendStatus({__status: 'diagnostic', href: location.href, title: document.title || '',
      ready: document.readyState, binding: typeof window.wtvCapture, pageState,
      bodyCharacters: (body && body.innerText ? body.innerText.length : 0),
      bodyElements: body ? body.querySelectorAll('*').length : 0,
      iframes: document.querySelectorAll('iframe').length,
      appRoots: document.querySelectorAll('#root,#__next,[data-reactroot],main').length,
      chatInput: !!document.querySelector('.chat-input-scrollable[contenteditable="true"]'),
      chatEmptyState: !!document.querySelector('[data-testid="chat-empty-state"]'),
      testIds, roots: summary});
  }

  function rowData(row) {
    const nameLink = row.querySelector('a[href]');
    if (!nameLink) return null;
    const nameElement = nameLink.querySelector('[data-testid="ui-tooltip"]')
      || row.querySelector('[data-testid="ui-tooltip"]')
      || nameLink;
    let textElement = nameLink.nextElementSibling;
    if (!textElement || !textElement.classList.contains('break-words')) {
      textElement = row.querySelector('.break-words');
    }
    if (!textElement) return null;
    const author = (nameElement.textContent || nameLink.textContent || '').trim().replace(/:\s*$/, '');
    const content = collectContent(textElement);
    if (!author || !content.text) return null;
    const colorRaw = getComputedStyle(nameElement).color || '';
    const rgb = colorRaw.match(/^rgba?\((\d+),\s*(\d+),\s*(\d+)/i);
    const color = rgb ? '#' + [rgb[1], rgb[2], rgb[3]].map(v => Number(v).toString(16).padStart(2, '0')).join('').toUpperCase() : colorRaw;
    const rowId = row.getAttribute('data-testid') || '';
    const emoteKey = content.emotes.map(e => e.name + '|' + e.src).join(';');
    const key = rowId + '|' + author + '|' + content.text + '|' + emoteKey;
    return {author, color, content, key};
  }

  function emitRow(row) {
    const item = rowData(row);
    if (!item || seen.has(item.key)) return;
    seen.add(item.key);
    if (seen.size > 5000) seen.delete(seen.values().next().value);
    const emotes = item.content.emotes.map(e => ({
      name: e.name, images: [{url: e.src}], locations: [e.start + '-' + e.end],
      original_marker: e.name, source: 'wtv'
    }));
    const timestampMs = Date.now();
    const record = {
      platform: 'wtv', type: 'wtv', message_type: 'text_message', message_id: null,
      timestamp: timestampMs * 1000, timestamp_ms: timestampMs,
      message: item.content.text, chatmessage: item.content.text, chatname: item.author,
      nameColor: item.color,
      author: {name: item.author.toLowerCase().replace(/\s+/g, '_'), display_name: item.author, colour: item.color}
    };
    if (emotes.length) record.emotes = emotes;
    window.wtvCapture(JSON.stringify(record));
    count++;
    if (count === 1 || count % 25 === 0) sendStatus({__status: 'captured', count});
  }

  function attach() {
    // Once attached, do not rescan the entire page DOM on every one-second tick.
    // Only search again if W.TV replaced or removed the active chat container.
    if (container && container.isConnected) {
      if (initialised && container.scrollHeight - container.scrollTop - container.clientHeight < 220) {
        container.scrollTop = container.scrollHeight;
      }
      return;
    }
    const found = findContainer();
    const next = found && found.container;
    if (!next) { diagnostic(); return; }
    if (next !== container) {
      if (observer) observer.disconnect();
      container = next;
      activeRoot = found.root;
      initialised = false;
      try { container.scrollTop = container.scrollHeight; } catch (_) {}
      primingUntil = Date.now() + 1800;
      findRows(container).forEach(row => { const item = rowData(row); if (item) seen.add(item.key); });
      initialised = true;
      observer = new MutationObserver(() => {
        if (!container) return;
        if (container.scrollHeight - container.scrollTop - container.clientHeight < 220) container.scrollTop = container.scrollHeight;
        findRows(container).forEach(row => {
          if (Date.now() < primingUntil) { const item = rowData(row); if (item) seen.add(item.key); }
          else emitRow(row);
        });
      });
      observer.observe(container, {childList: true, subtree: true, characterData: true});
      const rows = findRows(container);
      let matching = 0;
      rows.forEach(row => { if (rowData(row)) matching++; });
      const signature = (found.selector || '') + ':' + rows.length + ':' + matching;
      if (signature !== lastContainerSignature) {
        lastContainerSignature = signature;
        sendStatus({__status: 'container-found', selector: found.selector, rows: rows.length, matching});
      }
    }
    if (container && initialised && container.scrollHeight - container.scrollTop - container.clientHeight < 220) {
      container.scrollTop = container.scrollHeight;
    }
  }

  window.addEventListener('error', event => sendStatus({__status: 'js-error', message: String(event.message || 'unknown')}));
  attach();
  window.__samWtvCaptureTimer = setInterval(attach, 1000);
  return 'capture-installed; binding=' + typeof window.wtvCapture;
})()"""


def append_jsonl(path: Path, data: dict) -> None:
    with path.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n")
        stream.flush()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--channel", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--chrome", required=True)
    parser.add_argument("--profile", required=True)
    parser.add_argument("--wait-seconds", type=int, default=180)
    args = parser.parse_args()

    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.touch(exist_ok=True)
    chrome = Path(args.chrome)
    if not chrome.is_file():
        log("Chrome executable was not found. Configure chrome_path in Stream Archive Manager.")
        return 2

    def stop_handler(_sig, _frame):
        global STOP
        STOP = True

    signal.signal(signal.SIGINT, stop_handler)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, stop_handler)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, stop_handler)

    profile = Path(args.profile)
    profile.mkdir(parents=True, exist_ok=True)
    port = choose_port()
    chat_url = f"https://w.tv/{args.channel}/chat"
    command = [
        str(chrome),
        f"--user-data-dir={profile}",
        f"--remote-debugging-port={port}",
        "--remote-allow-origins=*",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-networking",
        "--disable-session-crashed-bubble",
        "--new-window",
        "--window-size=520,900",
        chat_url,
    ]

    chrome_proc = None
    ws = None
    try:
        log(f"Opening dedicated W.TV chat window for {args.channel}.")
        chrome_proc = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                       creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
        deadline = time.monotonic() + 40
        target = None
        launcher_exit_at = None
        launcher_exit_code = None
        while time.monotonic() < deadline and not STOP:
            try:
                targets = request_json(f"http://127.0.0.1:{port}/json/list", timeout=1.5)
                pages = [x for x in targets if x.get("type") == "page"]
                target = next((x for x in pages if "w.tv" in str(x.get("url", ""))), None)
                if target and target.get("webSocketDebuggerUrl"):
                    break
            except Exception:
                pass
            # Chrome may hand the launch request to another browser process and
            # exit its original launcher PID. Do not mistake that for the chat
            # window closing: DevTools availability is the source of truth.
            if chrome_proc.poll() is not None:
                if launcher_exit_at is None:
                    launcher_exit_at = time.monotonic()
                    launcher_exit_code = chrome_proc.returncode
                    log(
                        "Chrome launcher process exited "
                        f"(code {launcher_exit_code}); waiting for the browser DevTools target."
                    )
                elif time.monotonic() - launcher_exit_at >= 12:
                    log(
                        "Chrome launcher exited, but no W.TV DevTools target appeared "
                        f"within 12 seconds (exit code {launcher_exit_code})."
                    )
                    return 3
            time.sleep(0.5)
        if not target:
            if STOP:
                return 0
            log("Could not connect to the W.TV chat tab in Chrome within 40 seconds.")
            return 4

        ws = CDPWebSocket(target["webSocketDebuggerUrl"])
        ws.call(1, "Page.enable")
        ws.call(2, "Runtime.enable")
        log("Chrome DevTools Page and Runtime domains enabled.")

        # A Chrome page target can be published while its first document is
        # still about:blank. Evaluating CAPTURE_JS at that moment installs the
        # observer in the temporary document; the real navigation then destroys
        # the observer. Navigate explicitly and wait for a completed document
        # before installing the binding and capture script.
        navigation = ws.call(3, "Page.navigate", {"url": chat_url})
        if navigation.get("errorText"):
            log("Chrome reported a navigation warning: " + str(navigation["errorText"])[:180])

        page_ready = None
        last_page_info = None
        page_deadline = time.monotonic() + 40
        probe_id = 10
        while time.monotonic() < page_deadline and not STOP:
            try:
                probe = ws.call(probe_id, "Runtime.evaluate", {
                    "expression": "JSON.stringify({href: location.href, ready: document.readyState, title: document.title || ''})",
                    "awaitPromise": False,
                    "returnByValue": True,
                }, timeout=4.0)
                probe_id += 1
                remote = probe.get("result") or {}
                raw_info = remote.get("value")
                if isinstance(raw_info, str):
                    try:
                        last_page_info = json.loads(raw_info)
                    except json.JSONDecodeError:
                        last_page_info = None
                if isinstance(last_page_info, dict):
                    current_url = str(last_page_info.get("href") or "")
                    current_ready = str(last_page_info.get("ready") or "")
                    if current_url and current_url != "about:blank" and current_ready == "complete":
                        page_ready = last_page_info
                        break
            except Exception:
                # The execution context can be replaced while Chrome navigates.
                # Retry until the new document reaches readyState=complete.
                probe_id += 1
            time.sleep(0.5)

        if STOP:
            return 0
        if not page_ready:
            last_url = str((last_page_info or {}).get("href") or "unknown")
            last_ready = str((last_page_info or {}).get("ready") or "unknown")
            log(
                "W.TV page did not finish navigation within 40 seconds; "
                f"last URL={last_url[:180]!r}, ready={last_ready}."
            )
            return 4

        page_url = urlsplit(str(page_ready.get("href") or ""))
        safe_page_location = (page_url.hostname or "unknown") + (page_url.path or "/")
        log(f"W.TV page navigation completed: {safe_page_location}; ready={page_ready.get('ready')}.")

        ws.call(4, "Runtime.addBinding", {"name": "wtvCapture"})
        log("Chrome DevTools capture binding registered.")
        evaluate = ws.call(5, "Runtime.evaluate", {
            "expression": CAPTURE_JS,
            "awaitPromise": True,
            "returnByValue": True,
        })
        exception = evaluate.get("exceptionDetails")
        if exception:
            details = exception.get("exception") or {}
            description = str(details.get("description") or exception.get("text") or "JavaScript error")
            log("W.TV capture script failed during installation: " + description.splitlines()[0][:240])
            return 6
        result = (evaluate.get("result") or {}).get("value")
        log(f"W.TV capture script evaluated: {result or 'no return value'}.")
        if result == "binding-missing":
            log("Chrome did not expose the wtvCapture binding in this page context.")
            return 7
        log("Existing chat history is skipped; new messages are recorded when the chat DOM is detected.")
        log("If W.TV asks for sign-in or a browser check, complete it in the opened Chrome window.")

        container_seen = False
        started = time.monotonic()
        last_wait_notice = 0.0
        last_message_at = time.monotonic()
        no_message_notice_sent = False
        while not STOP:
            try:
                raw = ws.recv_text()
            except socket.timeout:
                raw = None
            except Exception as exc:
                if not STOP:
                    log(f"Chrome DevTools connection ended: {type(exc).__name__}.")
                break
            if not raw:
                # The launcher PID can exit while the actual Chrome browser
                # process remains alive. The DevTools socket disconnect below
                # is the reliable indication that the user closed the window.
                elapsed = time.monotonic() - started
                if not container_seen and elapsed > args.wait_seconds:
                    log("W.TV chat container was not found. Check the page diagnostic above: complete sign-in/browser verification if shown; if messages are already visible in Chrome, the chat DOM needs a selector update.")
                    started = time.monotonic()  # Avoid repeating the notice every loop.
                elif container_seen and not no_message_notice_sent and time.monotonic() - last_message_at > 60:
                    log("W.TV chat container is visible, but no new messages have been captured for 60 seconds. Check whether chat is live and messages are appearing in the browser.")
                    no_message_notice_sent = True
                continue
            try:
                message = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if message.get("method") == "Runtime.bindingCalled":
                params = message.get("params") or {}
                if params.get("name") != "wtvCapture":
                    continue
                try:
                    payload = json.loads(params.get("payload") or "{}")
                except json.JSONDecodeError:
                    continue
                if payload.get("__status") == "container-found":
                    if not container_seen:
                        log(f"W.TV chat container detected; visible rows: {payload.get('rows', 0)}, matching rows: {payload.get('matching', 0)}.")
                    container_seen = True
                elif payload.get("__status") == "captured":
                    last_message_at = time.monotonic()
                    no_message_notice_sent = False
                    log(f"Captured chat messages: {payload.get('count', 0)}")
                elif payload.get("__status") == "diagnostic":
                    roots = payload.get("roots") or []
                    summary = "; ".join(
                        f"root#{item.get('root')}: containers={item.get('containers', 0)}, "
                        f"rows={item.get('rows', 0)}, break-words={item.get('breakWords', 0)}, "
                        f"links={item.get('links', 0)}, tooltips={item.get('tooltips', 0)}"
                        for item in roots[:8]
                    )
                    test_ids = ",".join(str(value) for value in (payload.get("testIds") or [])[:12]) or "none"
                    log(
                        "W.TV page diagnostic: "
                        f"state={payload.get('pageState', 'unknown')}, "
                        f"url={payload.get('href', 'unknown')}, title={str(payload.get('title', ''))[:100]!r}, "
                        f"ready={payload.get('ready')}, binding={payload.get('binding')}, "
                        f"body_elements={payload.get('bodyElements', 0)}, body_chars={payload.get('bodyCharacters', 0)}, "
                        f"iframes={payload.get('iframes', 0)}, app_roots={payload.get('appRoots', 0)}, "
                        f"chat_input={payload.get('chatInput', False)}, empty_state={payload.get('chatEmptyState', False)}, "
                        f"testids={test_ids}; {summary or 'no searchable document roots'}."
                    )
                elif payload.get("__status") == "js-error":
                    log(f"W.TV page capture JavaScript error: {str(payload.get('message', 'unknown'))[:240]}")
                elif payload.get("message") and payload.get("author") and payload.get("timestamp"):
                    append_jsonl(output, payload)
                    last_message_at = time.monotonic()
                    no_message_notice_sent = False
            elif message.get("id") == 3 and message.get("error"):
                log("Could not install the chat capture script in the page.")
            if container_seen and not no_message_notice_sent and time.monotonic() - last_message_at > 60:
                log("W.TV chat container is visible, but no new messages have been captured for 60 seconds. Check whether chat is live and messages are appearing in the browser.")
                no_message_notice_sent = True
        return 0
    except Exception as exc:
        log(f"W.TV chat collector error: {type(exc).__name__}: {exc}")
        return 5
    finally:
        if ws:
            ws.close()
        if chrome_proc and chrome_proc.poll() is None:
            try:
                chrome_proc.terminate()
                chrome_proc.wait(timeout=5)
            except Exception:
                try:
                    chrome_proc.kill()
                except Exception:
                    pass
        log("W.TV chat collector stopped.")


if __name__ == "__main__":
    raise SystemExit(main())

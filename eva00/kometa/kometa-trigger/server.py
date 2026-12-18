#!/usr/bin/env python3
"""kometa-trigger: refresh Kometa's Overseerr "<user>'s Requests" collections on import.

Radarr, Radarr-ru, Sonarr and Sonarr-ru send their "Kometa requests" Webhook
connection here (On Import; Sonarr also On Import Complete). When the imported
movie/show was requested in Overseerr, a run is scheduled DEBOUNCE_SECONDS later
(sliding window, capped at MAX_WAIT_SECONDS after the first event) so Plex can
finish scanning the new file and a season pack becomes a single run. The run
docker-execs into the kometa container:

  1. python3 /config/scripts/gen_overseerr_requests.py   (refresh the request lists)
  2. python3 kometa.py --run --run-libraries <libs> --run-files <files> --collections-only

It waits while any other Kometa run is active (Ofelia's nightly run, collecta,
Kometa's built-in scheduler).

Endpoints:
  POST /webhook[?source=<label>]  *arr webhook; HTTP Basic auth, password = TRIGGER_TOKEN
  GET  /health

Env:
  TRIGGER_TOKEN       Basic-auth password (empty = no auth; not recommended: Docker socket)
  OVERSEERR_URL       e.g. http://192.168.0.237:5055
  OVERSEERR_API_KEY   Overseerr API key
  KOMETA_CONTAINER    container to exec into (default: kometa)
  KOMETA_LOG          Kometa's meta.log, mounted read-only (default: /kometa-logs/meta.log)
  DEBOUNCE_SECONDS    default 180
  MAX_WAIT_SECONDS    default 900
  PORT                default 5056

Standard library only.
"""

import base64
import hmac
import http.client
import json
import os
import re
import signal
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "5056"))
TOKEN = os.environ.get("TRIGGER_TOKEN", "")
OVERSEERR_URL = os.environ.get("OVERSEERR_URL", "").rstrip("/")
OVERSEERR_API_KEY = os.environ.get("OVERSEERR_API_KEY", "")
KOMETA_CONTAINER = os.environ.get("KOMETA_CONTAINER", "kometa")
KOMETA_LOG = os.environ.get("KOMETA_LOG", "/kometa-logs/meta.log")
DEBOUNCE = int(os.environ.get("DEBOUNCE_SECONDS", "180"))
MAX_WAIT = int(os.environ.get("MAX_WAIT_SECONDS", "900"))

DOCKER_SOCK = "/var/run/docker.sock"
# Media kind (also Overseerr's route name) -> (library mapping in Kometa's config.yml,
# collection file without .yml). Keep in sync with config.yml.
TARGETS = {
    "movie": ("Films", "overseerr-movie-requests"),
    "tv": ("TV", "overseerr-tv-requests"),
}
GENERATOR = ["python3", "/config/scripts/gen_overseerr_requests.py"]
DECLINED = 3  # Overseerr request status
LOOKUP_TTL = 600  # Sonarr sends one event per episode; reuse Overseerr answers meanwhile
LOG_ACTIVE_SECONDS = 120  # meta.log written this recently => a Kometa run is in progress
BUSY_POLL_SECONDS = 30
RUN_TIMEOUT = 3600
MAX_BODY = 4 * 1024 * 1024

COLLECTION_RE = re.compile(r"^\|\s*(.+?) Collection in (.+?)\s*\|$")
CHANGE_RE = re.compile(r"\b(\d+) \w+ (Added|Removed)\b")


def log(msg):
    print(f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S} UTC  {msg}", flush=True)


def text(value, limit=100):
    """Printable, length-limited version of an untrusted value for logging."""
    return "".join(c if c.isprintable() else "?" for c in str(value))[:limit]


# --- Docker Engine API over the unix socket ----------------------------------------


class _DockerConnection(http.client.HTTPConnection):
    def __init__(self, timeout):
        super().__init__("localhost", timeout=timeout)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(DOCKER_SOCK)


def docker(method, path, body=None, timeout=30, raw=False):
    conn = _DockerConnection(timeout)
    try:
        payload = None if body is None else json.dumps(body).encode()
        headers = {} if payload is None else {"Content-Type": "application/json"}
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
    finally:
        conn.close()
    if resp.status >= 300:
        detail = data[:200].decode(errors="replace").strip()
        raise RuntimeError(f"Docker API {method} {path}: HTTP {resp.status} {detail}")
    if raw:
        return data
    return json.loads(data) if data else None


def _demux(stream):
    """Split Docker's multiplexed exec stream: frames of [type,0,0,0,size(4, big-endian)] + payload."""
    chunks, i = [], 0
    while i + 8 <= len(stream):
        size = int.from_bytes(stream[i + 4 : i + 8], "big")
        chunks.append(stream[i + 8 : i + 8 + size])
        i += 8 + size
    return b"".join(chunks).decode(errors="replace")


def kometa_exec(cmd, timeout):
    """Run cmd in the Kometa container; return (exit code, combined stdout/stderr)."""
    exec_id = docker(
        "POST",
        f"/containers/{KOMETA_CONTAINER}/exec",
        {"Cmd": cmd, "AttachStdout": True, "AttachStderr": True},
    )["Id"]
    stream = docker("POST", f"/exec/{exec_id}/start", {"Detach": False, "Tty": False}, timeout=timeout, raw=True)
    return docker("GET", f"/exec/{exec_id}/json").get("ExitCode"), _demux(stream)


def kometa_busy():
    """True while another Kometa run is active in the Kometa container."""
    try:
        top = docker("GET", f"/containers/{KOMETA_CONTAINER}/top?ps_args=" + urllib.parse.quote("-eo pid,args"))
        if any("kometa.py" in p[-1] and "--run" in p[-1] for p in top.get("Processes") or []):
            return True
    except (OSError, RuntimeError, ValueError) as exc:
        log(f"warning: cannot list Kometa processes: {exc}")
    # Kometa's built-in scheduler runs inside its long-lived `kometa.py` process
    # (no --run flag), so its runs only show up as meta.log activity.
    try:
        return time.time() - os.stat(KOMETA_LOG).st_mtime < LOG_ACTIVE_SECONDS
    except OSError:
        return False


# --- Overseerr -------------------------------------------------------------------------

_lookups = {}
_lookups_lock = threading.Lock()


def requested_in_overseerr(kind, tmdb_id):
    """True if Overseerr has a non-declined request for this title. Fails open."""
    if not tmdb_id or not OVERSEERR_URL:
        return True
    key = (kind, tmdb_id)
    now = time.monotonic()
    with _lookups_lock:
        cached = _lookups.get(key)
        if cached and cached[1] > now:
            return cached[0]

    path = f"/api/v1/{kind}/{tmdb_id}"
    req = urllib.request.Request(
        OVERSEERR_URL + path, headers={"X-Api-Key": OVERSEERR_API_KEY, "Accept": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.load(resp)
        media_info = (data.get("mediaInfo") if isinstance(data, dict) else None) or {}
        requested = any(r.get("status") != DECLINED for r in media_info.get("requests") or [])
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            log(f"warning: Overseerr {path} returned HTTP {exc.code}; treating as requested")
            return True
        requested = False
    except (urllib.error.URLError, OSError, ValueError, AttributeError) as exc:
        log(f"warning: Overseerr {path} failed ({exc}); treating as requested")
        return True

    with _lookups_lock:
        for expired in [k for k, (_, exp) in _lookups.items() if exp <= now]:
            del _lookups[expired]
        _lookups[key] = (requested, now + LOOKUP_TTL)
    return requested


# --- Debounced runner ------------------------------------------------------------------


class Debouncer:
    """Collects media kinds; releases them DEBOUNCE s after the latest event (max MAX_WAIT s)."""

    def __init__(self):
        self._cond = threading.Condition()
        self._kinds = set()
        self._first = self._due = 0.0

    def add(self, kind):
        with self._cond:
            now = time.monotonic()
            if not self._kinds:
                self._first = now
            self._kinds.add(kind)
            self._due = min(now + DEBOUNCE, self._first + MAX_WAIT)
            self._cond.notify()
            return self._due - now

    def take(self):
        with self._cond:
            while not self._kinds or time.monotonic() < self._due:
                self._cond.wait(self._due - time.monotonic() if self._kinds else None)
            kinds, self._kinds = self._kinds, set()
            return kinds


def summarize(output):
    """Best-effort ["<library>: <collection> +added/-removed", ...] from Kometa's console output."""
    changes, current = {}, None
    for line in output.splitlines():
        line = line.strip()
        header = COLLECTION_RE.match(line)
        if header:
            current = f"{header.group(2)}: {header.group(1)}"
            continue
        for count, action in CHANGE_RE.findall(line) if current else []:
            added, removed = changes.get(current, (0, 0))
            if action == "Added":
                added += int(count)
            else:
                removed += int(count)
            changes[current] = (added, removed)
    return [f"{name} +{a}/-{r}" for name, (a, r) in changes.items() if a or r]


def run(kinds):
    kinds = sorted(kinds)
    libraries = "|".join(TARGETS[k][0] for k in kinds)
    files = "|".join(TARGETS[k][1] for k in kinds)

    code, output = kometa_exec(GENERATOR, timeout=300)
    for line in output.strip().splitlines():
        log(f"generator: {line}")
    if code != 0:
        log(f"generator exited {code}; Kometa will use the last generated files")

    log(f"running Kometa for {files}")
    cmd = ["python3", "kometa.py", "--run", "--run-libraries", libraries, "--run-files", files, "--collections-only"]
    code, output = kometa_exec(cmd, timeout=RUN_TIMEOUT)
    run_times = re.findall(r"Run Time: ([\d:]+)", output)  # the last one is the whole run
    run_time = run_times[-1] if run_times else "?"
    if code == 0:
        changes = summarize(output)
        log(f"Kometa finished in {run_time}: " + (", ".join(changes) if changes else "no items added/removed"))
    else:
        tail = [line for line in output.splitlines() if line.strip(" |")][-15:]
        log(f"Kometa exited {code}; last lines:\n" + "\n".join(tail))


def worker(debouncer):
    while True:
        kinds = debouncer.take()
        try:
            waited = 0
            while waited < RUN_TIMEOUT and kometa_busy():
                if not waited:
                    log("another Kometa run is active; waiting for it to finish")
                time.sleep(BUSY_POLL_SECONDS)
                waited += BUSY_POLL_SECONDS
            run(kinds)
        except Exception as exc:  # keep the worker alive; the nightly run catches up
            log(f"error: Kometa run for {', '.join(sorted(kinds))} failed: {exc}")


debouncer = Debouncer()


# --- HTTP ------------------------------------------------------------------------------


def handle_event(payload, source):
    event = payload.get("eventType")
    source = text(source or payload.get("instanceName") or "unknown", 40)
    if event == "Test":
        log(f"{source}: connection test OK")
        return 200, {"status": "ok"}
    if event != "Download":
        return 200, {"status": "ignored", "reason": f"event {text(event, 40)}"}
    if payload.get("isUpgrade"):
        return 200, {"status": "ignored", "reason": "upgrade"}
    if isinstance(payload.get("movie"), dict):
        kind, media = "movie", payload["movie"]
    elif isinstance(payload.get("series"), dict):
        kind, media = "tv", payload["series"]
    else:
        return 400, {"error": "payload has no movie or series"}
    try:
        tmdb_id = int(media.get("tmdbId") or 0)
    except (TypeError, ValueError):
        tmdb_id = 0

    label = f"{source}: {kind} {text(media.get('title'))!r} (tmdb {tmdb_id})"
    if not requested_in_overseerr(kind, tmdb_id):
        log(f"{label} imported; not an Overseerr request, ignoring")
        return 200, {"status": "ignored", "reason": "not requested in Overseerr"}
    delay = debouncer.add(kind)
    log(f"{label} imported; Kometa run in {delay:.0f}s")
    return 202, {"status": "scheduled", "in_seconds": round(delay)}


class Handler(BaseHTTPRequestHandler):
    server_version = "kometa-trigger"
    sys_version = ""

    def log_message(self, fmt, *args):
        pass  # handle_event logs what matters

    def _reply(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        if status == 401:
            self.send_header("WWW-Authenticate", 'Basic realm="kometa-trigger"')
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _authorized(self):
        if not TOKEN:
            return True
        scheme, _, value = self.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "basic":
            return False
        try:
            password = base64.b64decode(value, validate=True).decode().partition(":")[2]
        except ValueError:
            return False
        return hmac.compare_digest(password.encode(), TOKEN.encode())

    def do_GET(self):
        if self.path == "/health":
            return self._reply(200, {"status": "ok"})
        self._reply(404, {"error": "not found"})

    def do_POST(self):
        url = urllib.parse.urlsplit(self.path)
        if url.path != "/webhook":
            return self._reply(404, {"error": "not found"})
        if not self._authorized():
            log(f"rejected unauthorized request from {self.client_address[0]}")
            return self._reply(401, {"error": "unauthorized"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 < length <= MAX_BODY:
                raise ValueError(f"bad Content-Length {length}")
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError("not a JSON object")
        except ValueError as exc:
            return self._reply(400, {"error": f"invalid body: {exc}"})
        source = urllib.parse.parse_qs(url.query).get("source", [""])[0]
        self._reply(*handle_event(payload, source))


def main():
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    if not TOKEN:
        log("warning: TRIGGER_TOKEN is empty; /webhook accepts unauthenticated requests")
    if not (OVERSEERR_URL and OVERSEERR_API_KEY):
        log("warning: OVERSEERR_URL/OVERSEERR_API_KEY not set; every import will trigger a run")
    threading.Thread(target=worker, args=(debouncer,), daemon=True).start()
    server = ThreadingHTTPServer(("", PORT), Handler)
    log(f"listening on :{PORT}; debounce {DEBOUNCE}s (max {MAX_WAIT}s); exec into {KOMETA_CONTAINER!r}")
    server.serve_forever()


if __name__ == "__main__":
    main()

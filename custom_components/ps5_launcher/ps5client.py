"""Blocking client for a jailbroken PS5: state, wake from rest mode, Remote Play login, app launch.

Waking a PS5 from rest mode over the network leaves it at the "press the PS button" screen, where
ps5-payload-websrv's /launch fails because no user is signed in. A Remote Play control connection signs
the registered user in, so start() holds one open while it asks websrv to launch the title.

The Remote Play handshake, constants and key tables follow chiaki-ng (lib/src/session.c, ctrl.c,
rpcrypt.c, discovery.c; AGPL-3.0). Only the PS5 / RP 1.0 path is implemented. Every method blocks:
call them through hass.async_add_executor_job.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import socket
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms

try:  # newer cryptography moved the legacy CFB mode here
    from cryptography.hazmat.decrepit.ciphers.modes import CFB
except ImportError:  # pragma: no cover
    from cryptography.hazmat.primitives.ciphers.modes import CFB

from .metrics import first, parse_prometheus
from .ps5_keys import KEYS_A, KEYS_B

_LOGGER = logging.getLogger(__name__)

DISCOVERY_PORT = 9302
RP_PORT = 9295
PROTO = "00030010"
READY_TIMEOUT = 420  # seconds from the app's start until the ready URL must answer
READY_CHECK_EVERY = 15  # seconds between checks that the console and PS5LM are still there while the model loads
LAUNCH_SETTLE = 25  # seconds to wait for a launch to show before launching again (each launch closes the running app)
RESUME_SIGN_IN = 90  # seconds to wait for the sign-in that resumes a PS5LM suspended by rest mode
RESUME_SETTLE = 40  # seconds a resumed PS5LM gets to answer its ready URL before it is launched again
IN_USE_HINT = " (close chiaki-ng or the PS Remote Play app and try again)"
HMAC_KEY_PS5 = bytes([0x46, 0x46, 0x87, 0xB3, 0x49, 0xCA, 0x8C, 0xE8, 0x59, 0xC5, 0x27, 0x0F, 0x5D, 0x7A, 0x69, 0xD6])
OSTYPE = b"Win10.0.0\0"
DID_PREFIX = bytes([0x00, 0x18, 0x00, 0x00, 0x00, 0x07, 0x00, 0x40, 0x00, 0x80])

_discovery_lock = threading.Lock()

# PS5LM's files on the console. app-args.txt, when it exists, is the launch command line, one argument per line, so a
# flag's value is the line after it. A tuned command line per model can be kept as PROFILES_DIR/<model file>.args.
# The file manager (a payload separate from websrv) is the only way in that still answers while PS5LM is stopped.
MODELS_DIR = "/data/PS5LM/models"
PROFILES_DIR = "/data/PS5LM/profiles"
ARGS_DIR = "/data/PS5LM"
ARGS_NAME = "app-args.txt"
ARGS_FILE = f"{ARGS_DIR}/{ARGS_NAME}"
FILE_MANAGER_PORT = 8888

# PS5LM v0.11 can run as a fleet (RPC) worker for another machine's llama.cpp: when this file exists the app serves
# no model API at all, so there is no /health to wait for. Its first line is the RPC endpoint ("ip:port"), the second
# the worker's acknowledgement. Deleting the file and restarting the app is how PS5LM goes back to a normal server.
FLEET_WORKER_FILE = f"{ARGS_DIR}/fleet-worker.txt"
FLEET_CHECK_EVERY = 60  # seconds a read of that file is reused by the polling (a start always reads it again)

# For a model with no profile: a context and cache small enough that most models which fit at all will start.
FALLBACK_CONTEXT = "8192"
FALLBACK_CACHE = "q4_0"
FALLBACK_ARGS = [
    "--log-file", "/data/PS5LM/llama.log", "-m", "", "-ngl", "999", "-fit", "off", "-c", FALLBACK_CONTEXT,
    "-fa", "on", "-ctk", FALLBACK_CACHE, "-ctv", FALLBACK_CACHE, "-np", "1", "--host", "0.0.0.0", "--port", "8081",
    "--metrics", "--tools", "read_file,write_file,edit_file,file_glob_search,grep_search,get_info",
]


def parse_fleet_endpoint(text: str) -> tuple[str, int] | None:
    """The RPC endpoint in fleet-worker.txt's first line, "ip:port", or None when it is not one the app would accept."""
    lines = text.strip().splitlines()
    host, sep, port = lines[0].strip().rpartition(":") if lines else ("", "", "")
    if not sep or not port.isdigit() or not 0 < int(port) < 65536:
        return None
    try:
        ipaddress.IPv4Address(host)
    except ValueError:
        return None
    return host, int(port)


def should_scrape_console(now: float, last_at: float | None, interval: float, busy: bool) -> bool:
    """Whether to read the console exporter now. Reading it makes the console stall the model for several seconds, so it
    is read rarely, and not while a request is running (unless the values are more than 5 intervals old)."""
    if last_at is None:
        return True
    age = now - last_at
    return age >= 5 * interval or (age >= interval and not busy)


class PS5Error(Exception):
    """Raised when a step of the start sequence fails."""


class PS5Interrupted(PS5Error):
    """The console changed under a running operation (rest mode, power off, another app started): not a failure to
    show, the status should show what the console does now."""


def parse_credentials(regist_key: str, morning: str) -> tuple[bytes, bytes]:
    """Validate the Remote Play credentials. Returns (regist key as ASCII bytes, 16 byte morning key)."""
    regist_key = regist_key.strip()
    morning = morning.strip()
    if not 1 <= len(regist_key) <= 16 or any(c not in "0123456789abcdefABCDEF" for c in regist_key):
        raise ValueError("regist_key must be 1 to 16 hex characters")
    if len(morning) != 32 or any(c not in "0123456789abcdefABCDEF" for c in morning):
        raise ValueError("morning must be 32 hex characters")
    return regist_key.encode(), bytes.fromhex(morning)


def discover(host: str, timeout: float = 2.0) -> str | None:
    """Ask the console for its state on the Remote Play discovery port: 'ready', 'standby' or None (no answer)."""
    with _discovery_lock:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            try:
                sock.bind(("", 9303))
            except OSError:
                sock.bind(("", 0))
            sock.sendto(f"SRCH * HTTP/1.1\ndevice-discovery-protocol-version:{PROTO}\n".encode() + b"\0", (host, DISCOVERY_PORT))
            end = time.monotonic() + timeout
            while (remaining := end - time.monotonic()) > 0:
                sock.settimeout(remaining)
                try:
                    data, _ = sock.recvfrom(2048)
                except TimeoutError:
                    return None
                first = data.decode(errors="replace").splitlines()[0] if data else ""
                if first.startswith("HTTP/1.1"):
                    if " 200" in first:
                        return "ready"
                    if " 620" in first:
                        return "standby"
                    return first
        finally:
            sock.close()
    return None


def send_wake(host: str, regist_key: bytes) -> None:
    """Send the Remote Play wake-up packet (same as chiaki-ng) a few times."""
    credential = int(regist_key.decode(), 16)
    packet = (
        "WAKEUP * HTTP/1.1\nclient-type:vr\nauth-type:R\nmodel:w\napp-type:r\n"
        f"user-credential:{credential}\ndevice-discovery-protocol-version:{PROTO}\n"
    ).encode() + b"\0"
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        for _ in range(3):
            sock.sendto(packet, (host, DISCOVERY_PORT))
            time.sleep(0.3)
    finally:
        sock.close()


def _recv_headers(sock: socket.socket, timeout: float = 8.0) -> tuple[str, dict[str, str], bytes]:
    sock.settimeout(timeout)
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            break
        buf += chunk
    head, _, rest = buf.partition(b"\r\n\r\n")
    lines = head.decode(errors="replace").split("\r\n")
    headers = {line.split(":", 1)[0].strip().lower(): line.split(":", 1)[1].strip() for line in lines[1:] if ":" in line}
    return lines[0], headers, rest


REFUSAL_REASONS = {
    0x80108B10: "Remote Play is in use (another session is open or still closing)",
    0x80108B09: "registration rejected (register the console again)",
    0x80108B02: "invalid PSN ID",
    0x80108B11: "Remote Play version mismatch",
    0x80108B15: "Remote Play crashed on the console",
}


class SessionRefused(Exception):
    """The console refused the Remote Play session request."""

    def __init__(self, reason: int | None) -> None:
        self.reason = reason
        super().__init__(REFUSAL_REASONS.get(reason, f"session request refused (reason {reason:#x})" if reason else "session request refused"))

    @property
    def in_use(self) -> bool:
        return self.reason in (0x80108B10, None)


def _session_request(host: str, regist_key: bytes) -> bytes:
    """HTTP session request on port 9295. Returns the 16 byte nonce or raises SessionRefused.

    The console handles one session at a time: while one is open, or for a while after a request that was not followed
    by a control connection, it answers 403 with reason 0x80108b10 (in use)."""
    request = (
        f"GET /sie/ps5/rp/sess/init HTTP/1.1\r\nHost: {host}:{RP_PORT}\r\nUser-Agent: remoteplay Windows\r\n"
        f"Connection: close\r\nContent-Length: 0\r\nRP-Registkey: {regist_key.hex()}\r\nRp-Version: 1.0\r\n\r\n"
    ).encode()
    sock = socket.create_connection((host, RP_PORT), timeout=5)
    try:
        sock.sendall(request)
        status, headers, _ = _recv_headers(sock)
    finally:
        sock.close()
    if " 200" not in status or "rp-nonce" not in headers:
        try:
            reason = int(headers.get("rp-application-reason", ""), 16)
        except ValueError:
            reason = None
        raise SessionRefused(reason)
    return base64.b64decode(headers["rp-nonce"])


class _Crypt:
    """The Remote Play auth cipher (AES-128-CFB, IV from an HMAC over the counter)."""

    def __init__(self, nonce: bytes, morning: bytes) -> None:
        key_a = KEYS_A[(nonce[0] >> 3) * 0x70 :][:0x70]
        key_b = KEYS_B[(nonce[7] >> 3) * 0x70 :][:0x70]
        self.ambassador = bytes(((nonce[i] - 0x2D - i) & 0xFF) ^ key_a[i] for i in range(16))
        self.bright = bytes((((morning[i] + 0x18 + i) & 0xFF) ^ nonce[i] ^ key_b[i]) for i in range(16))

    def encrypt(self, counter: int, data: bytes) -> bytes:
        iv = hmac.new(HMAC_KEY_PS5, self.ambassador + counter.to_bytes(8, "big"), hashlib.sha256).digest()[:16]
        encryptor = Cipher(algorithms.AES(self.bright), CFB(iv)).encryptor()
        return encryptor.update(data) + encryptor.finalize()


def _control_connect(host: str, nonce: bytes, regist_key: bytes, morning: bytes) -> tuple[socket.socket, str]:
    """Open the control connection. The console needs a moment after the session request before it listens for it
    (connecting at once gets 'connection refused'), so wait a little and retry the TCP connect a few times."""
    crypt = _Crypt(nonce, morning)
    b64 = lambda data: base64.b64encode(data).decode()  # noqa: E731
    did = DID_PREFIX + os.urandom(16) + bytes(6)
    auth, did_e, os_e, bitrate, stream_type = (
        b64(crypt.encrypt(0, regist_key.ljust(16, b"\0"))),
        b64(crypt.encrypt(1, did)),
        b64(crypt.encrypt(2, OSTYPE)),
        b64(crypt.encrypt(3, bytes(4))),
        b64(crypt.encrypt(4, (1).to_bytes(4, "little"))),
    )
    request = (
        f"GET /sie/ps5/rp/sess/ctrl HTTP/1.1\r\nHost: {host}:{RP_PORT}\r\nUser-Agent: remoteplay Windows\r\n"
        f"Connection: keep-alive\r\nContent-Length: 0\r\nRP-Auth: {auth}\r\nRP-Version: 1.0\r\nRP-Did: {did_e}\r\n"
        f"RP-ControllerType: 3\r\nRP-ClientType: 11\r\nRP-OSType: {os_e}\r\nRP-ConPath: 1\r\n"
        f"RP-StartBitrate: {bitrate}\r\nRP-StreamingType: {stream_type}\r\n\r\n"
    ).encode()
    time.sleep(0.5)
    last_error: OSError | None = None
    for _ in range(12):
        try:
            sock = socket.create_connection((host, RP_PORT), timeout=5)
        except ConnectionRefusedError as err:
            last_error = err
            time.sleep(0.4)
            continue
        sock.sendall(request)
        status, _, _ = _recv_headers(sock)
        return sock, status
    raise last_error or OSError("control connection refused")


def remote_play_login(host: str, regist_key: bytes, morning: bytes, hold: float, stop: threading.Event,
                      signed_in: threading.Event | None = None) -> str:
    """Open a Remote Play control connection (this signs the registered user in) and hold it until `stop` or `hold` s.

    `signed_in` is set as soon as the console accepts the connection, since the function itself returns only when the
    hold ends. Returns the control response status line, or a short error text."""
    try:
        nonce = _session_request(host, regist_key)
    except SessionRefused as err:
        return f"session request refused: {err}"
    except OSError as err:
        return f"session request failed: {err}"
    try:
        sock, status = _control_connect(host, nonce, regist_key, morning)
    except OSError as err:
        return f"control connection failed: {err}"
    if signed_in is not None and " 200" in status:
        signed_in.set()
    end = time.monotonic() + hold
    sock.settimeout(1.0)
    try:
        while time.monotonic() < end and not stop.is_set():
            try:
                if not sock.recv(4096):  # the console closed the connection
                    break
            except TimeoutError:
                pass
            except OSError:
                break
    finally:
        sock.close()
    return status


def goto_bed(host: str, regist_key: bytes, morning: bytes, wait: float = 6.0, busy_limit: float = 90.0) -> str:
    """Put the console in rest mode: the Remote Play control message chiaki-ng's 'Sleep' sends (type 0x50, no payload).

    While Remote Play is in use the session request is retried every 5 s for up to `busy_limit` seconds.
    Returns the control response status line, or a short error text."""
    end = time.monotonic() + busy_limit
    while True:
        try:
            nonce = _session_request(host, regist_key)
            break
        except SessionRefused as err:
            if not err.in_use or time.monotonic() > end:
                return str(err)
            time.sleep(5)
        except OSError as err:
            return f"session request failed: {err}"
    try:
        sock, status = _control_connect(host, nonce, regist_key, morning)
    except OSError as err:
        return f"control connection failed: {err}"
    try:
        sock.sendall(struct.pack(">IHH", 0, 0x50, 0))
        sock.settimeout(1.0)
        end = time.monotonic() + wait
        while time.monotonic() < end:
            try:
                if not sock.recv(4096):
                    break
            except TimeoutError:
                pass
            except OSError:
                break
    finally:
        sock.close()
    return status


class PS5Client:
    """One PS5 plus the websrv payload that launches apps on it."""

    def __init__(self, host: str, regist_key: str, morning: str, title_id: str, web_port: int = 8080, ready_url: str = "", exporter_port: int = 9100,
                 llm_metrics: bool = True, console_metrics: bool = True, api_key: str = "") -> None:
        self.host = host
        self.regist_key, self.morning = parse_credentials(regist_key, morning)
        self.title_id = title_id
        self.web_port = web_port
        self.ready_url = ready_url
        self._api_key = api_key
        self._health_denied: int | None = None  # 401 or 403 from the last request, else None
        self._props_denied: int | None = None
        self.exporter_port = exporter_port
        self.llm_metrics = llm_metrics
        self.console_metrics = console_metrics
        self._counters: dict[str, tuple[float, float]] = {}
        self._last_speed: dict[str, float] = {}
        self._fleet_text: str | None = None
        self._fleet_at: float | None = None

    # -- reads -------------------------------------------------------------------------------------------------
    def state(self) -> str | None:
        return discover(self.host)

    def _http(self, url: str, timeout: float = 4.0) -> int | None:
        try:
            with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310 (local network URL)
                return response.status
        except urllib.error.HTTPError as err:
            return err.code
        except (OSError, ValueError):
            return None

    @property
    def auth_denied(self) -> bool:
        """The model API rejected the most recent health or model-info request."""
        return self.denied_reason is not None

    @property
    def denied_reason(self) -> str | None:
        """Why the model API rejected the most recent request. A wrong or missing key is a 401; since v0.13 PS5LM without
        a key answers 403 when it is called by a public domain name."""
        code = self._health_denied or self._props_denied
        if code is None:
            return None
        if code == 403:
            return "PS5LM refused the request (HTTP 403); use an IP address or a local name in the API URL"
        return "PS5LM authentication failed; check the API key"

    def _api_request(self, url: str, timeout: float, read: bool = False) -> int | str | None:
        """Request a model endpoint without forwarding the key on a redirect."""
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None

        request = urllib.request.Request(url, headers={"Authorization": f"Bearer {self._api_key}"})
        try:
            with urllib.request.build_opener(NoRedirect()).open(request, timeout=timeout) as response:
                if read and url == f"{self.llama_base}/props":
                    self._props_denied = None
                return response.read().decode(errors="replace") if read else response.status
        except urllib.error.HTTPError as err:
            if read and url == f"{self.llama_base}/props":
                self._props_denied = err.code if err.code in (401, 403) else None
            return None if read else err.code
        except (OSError, ValueError):
            if read and url == f"{self.llama_base}/props":
                self._props_denied = None
            return None

    def _ready_status(self, url: str, timeout: float = 4.0) -> int | None:
        """Authenticate only the configured model health URL, not service overrides."""
        if url != self.ready_url:
            return self._http(url) if timeout == 4.0 else self._http(url, timeout=timeout)
        status = self._api_request(url, timeout) if self._api_key else self._http(url, timeout=timeout)
        self._health_denied = status if status in (401, 403) else None
        if status != 200:
            self._props_denied = None
        return status

    def _model_text(self, url: str) -> str | None:
        return self._api_request(url, 3.0, read=True) if self._api_key else self._get_text(url)

    def _check_ready(self, url: str) -> bool:
        status = self._ready_status(url)
        if url == self.ready_url and self._health_denied:
            raise PS5Error(self.denied_reason)
        return status == 200

    @staticmethod
    def _tcp_open(host: str, port: int, timeout: float = 3.0) -> bool:
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            return False

    def fleet_worker(self, fresh: bool = False) -> str | None:
        """The text of fleet-worker.txt when PS5LM is set up as a fleet worker, None when it is a normal model server.

        The answer is reused for FLEET_CHECK_EVERY seconds so the polling adds no request per scan; `fresh` reads it
        again. A console that does not answer counts as "not a worker", which keeps the old behaviour (wait for the
        model server).
        """
        now = time.monotonic()
        if fresh or self._fleet_at is None or now - self._fleet_at >= FLEET_CHECK_EVERY:
            self._fleet_text = self.read_console_file(FLEET_WORKER_FILE)
            self._fleet_at = now
        return self._fleet_text

    def is_ready(self) -> bool:
        """True when the model server's ready URL (for example /health) answers 200, or, for a fleet worker, when its
        RPC endpoint accepts a connection (a worker has no model API, so /health never answers)."""
        if (fleet := self.fleet_worker()) is not None:
            endpoint = parse_fleet_endpoint(fleet)
            return endpoint is not None and self._tcp_open(*endpoint)
        return bool(self.ready_url) and self._ready_status(self.ready_url, timeout=3) == 200

    @property
    def llama_base(self) -> str | None:
        """Base URL of the PS5LM server, taken from the health URL (for example http://192.168.1.50:8081)."""
        match = re.match(r"^(https?://[^/]+)", self.ready_url or "")
        return match.group(1) if match else None

    def _get_text(self, url: str, timeout: float = 3.0) -> str | None:
        try:
            with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310
                if url == f"{self.llama_base}/props":
                    self._props_denied = None
                return response.read().decode(errors="replace")
        except urllib.error.HTTPError as err:
            if url == f"{self.llama_base}/props":
                self._props_denied = err.code if err.code in (401, 403) else None
            return None
        except (OSError, ValueError):
            if url == f"{self.llama_base}/props":
                self._props_denied = None
            return None

    def fetch_metrics(self, console_ready: bool, app_running: bool, scrape_console: bool = True) -> dict[str, float | str]:
        """Flat dict of numbers for the sensors: console (ps5-exporter) and model server (llama.cpp /metrics, /props).

        `scrape_console=False` skips the exporter (see should_scrape_console); the caller keeps the last console values."""
        out: dict[str, float | str] = {}
        if console_ready and self.console_metrics and scrape_console:
            text = self._get_text(f"http://{self.host}:{self.exporter_port}/metrics")
            if text:
                m = parse_prometheus(text)
                temps = [v for labels, v in m.get("ps5_temperature_celsius", []) if labels.get("sensor", "").startswith("soc")]
                if (v := first(m, "ps5_temperature_celsius", sensor="cpu")) is not None:
                    out["cpu_temp"] = v
                if temps:
                    out["soc_temp_max"] = max(temps)
                if (v := first(m, "ps5_fan_duty_ratio")) is not None:
                    out["fan_pct"] = round(v * 100, 1)
                if (v := first(m, "ps5_uptime_seconds")) is not None:
                    out["uptime_s"] = v
                if app_running and (v := first(m, "ps5_process_resident_bytes", name="eboot.bin")) is not None:
                    out["app_memory"] = v
                if (v := first(m, "ps5_filesystem_avail_bytes", mountpoint="/user")) is not None:
                    out["internal_free"] = v
                if (v := first(m, "ps5_filesystem_avail_bytes", mountpoint="/mnt/usb0")) is not None:
                    out["usb_free"] = v
        base = self.llama_base
        if app_running and base and self.llm_metrics:
            text = self._model_text(f"{base}/metrics")
            if text:
                m = parse_prometheus(text)
                # llama.cpp's own tok/s gauges reset on every scrape, so derive the speeds from the running counters
                # and keep the last value seen (the speed of the most recent work, not 0 while idle).
                for key, tokens_name, seconds_name in (
                    ("gen_speed", "llamacpp:tokens_predicted_total", "llamacpp:tokens_predicted_seconds_total"),
                    ("prompt_speed", "llamacpp:prompt_tokens_total", "llamacpp:prompt_seconds_total"),
                ):
                    tokens, seconds = first(m, tokens_name), first(m, seconds_name)
                    if tokens is None or seconds is None:
                        continue
                    prev = self._counters.get(key)
                    self._counters[key] = (tokens, seconds)
                    if prev and tokens > prev[0] and seconds > prev[1]:
                        self._last_speed[key] = (tokens - prev[0]) / (seconds - prev[1])
                    elif prev is None and tokens > 0 and seconds > 0 and key not in self._last_speed:
                        self._last_speed[key] = tokens / seconds  # first poll: average since PS5LM started
                    if key in self._last_speed:
                        out[key] = round(self._last_speed[key], 1)
                for key, name in (
                    ("requests_active", "llamacpp:requests_processing"),
                    ("requests_queued", "llamacpp:requests_deferred"),
                    ("tokens_generated", "llamacpp:tokens_predicted_total"),
                    ("prompt_tokens", "llamacpp:prompt_tokens_total"),
                    ("prompt_cached", "llamacpp:prompt_tokens_cached_total"),
                ):
                    if (v := first(m, name)) is not None:
                        out[key] = v
                if "prompt_tokens" in out and "prompt_cached" in out:
                    total = out["prompt_tokens"] + out["prompt_cached"]
                    if total:
                        out["cache_hit_pct"] = round(100 * out["prompt_cached"] / total, 1)
        if app_running and base:
            props = self._model_text(f"{base}/props")
            if props and self.llm_metrics:
                try:
                    data = json.loads(props)
                    out["model"] = os.path.basename(data["model_path"]).removesuffix(".gguf")
                    out["context_size"] = data["default_generation_settings"]["n_ctx"]
                except (ValueError, KeyError):
                    pass
        return out

    def websrv_up(self) -> bool:
        return self._http(f"http://{self.host}:{self.web_port}/version") == 200

    def app_running(self, title_id: str | None = None) -> bool | None:
        """True when the title's sandbox exists (a successful launch creates it); None when websrv does not answer."""
        title = title_id or self.title_id
        try:
            with urllib.request.urlopen(f"http://{self.host}:{self.web_port}/fs/mnt/sandbox/?fmt=json", timeout=4) as response:  # noqa: S310
                return any(entry.get("name", "").startswith(title) for entry in json.load(response))
        except (OSError, ValueError):
            return None

    def app_process_alive(self, title_id: str | None = None) -> bool | None:
        """Whether the app itself runs, from the console exporter; None when that cannot be told.

        The sandbox alone is not proof: it outlives the app (after rest mode, or when another app was started from the
        controller). The process name is no proof either, since every app's main process is called eboot.bin. What is
        specific to the title is its private download0 filesystem, /mnt/sandbox/download/<title id>: the system mounts it
        while the app runs and unmounts it when the app closes (measured on the console: mounted while PS5LM showed its
        dashboard and while the model was ready, absent while another game ran). When the exporter's filesystem collector
        did not report, the eboot.bin check is used as before. Every exporter read stalls a running model for seconds, so
        callers only ask while the model is not answering."""
        if not self.console_metrics:
            return None
        text = self._get_text(f"http://{self.host}:{self.exporter_port}/metrics")
        if not text:
            return None
        m = parse_prometheus(text)
        if first(m, "ps5_exporter_collector_success", collector="filesystems") == 1 and "ps5_filesystem_avail_bytes" in m:
            mount = f"/mnt/sandbox/download/{title_id or self.title_id}"
            return any(labels.get("mountpoint") == mount for labels, _ in m["ps5_filesystem_avail_bytes"])
        if "ps5_process_instances" not in m:  # an exporter without process metrics
            return None
        return bool(first(m, "ps5_process_instances", name="eboot.bin"))

    def app_started(self, title_id: str | None = None) -> bool:
        """The sandbox exists and the process runs (or the exporter cannot tell, then the sandbox decides)."""
        return bool(self.app_running(title_id)) and self.app_process_alive(title_id) is not False

    # -- actions -----------------------------------------------------------------------------------------------
    def wake(self) -> None:
        send_wake(self.host, self.regist_key)

    def standby(self) -> None:
        """Put the console in rest mode (it must be awake)."""
        if self.state() != "ready":
            return
        result = goto_bed(self.host, self.regist_key, self.morning)
        if " 200" not in result:
            hint = IN_USE_HINT if "in use" in result else ""
            raise PS5Error(f"could not send the console to rest mode: {result}{hint}")
        self._wait(lambda: self.state() != "ready", 40, step=2.0)  # it answers for a few more seconds

    def _wake_until_ready(self, limit: float = 120) -> bool:
        """Send the wake packet and repeat it every 10 s until the console is ready. A console that entered rest mode
        less than about a minute ago ignores wake packets, so a single packet is not enough."""
        end = time.monotonic() + limit
        while time.monotonic() < end:
            self.wake()
            if self._wait(lambda: self.state() == "ready", min(10, max(end - time.monotonic(), 0)), step=2.0):
                return True
        return False

    def wake_and_wait(self) -> None:
        """Wake the console and wait until it reports ready (no app launch)."""
        if self.state() == "ready":
            return
        if not self._wake_until_ready():
            raise PS5Error("the console did not wake within 120 s (is 'Enable turning on PS5 from network' on?)")

    def stop_app(self) -> None:
        """Close the running app. websrv kills the running app before it launches the requested title, so asking for an
        empty title closes the app and then fails harmlessly (a made-up title id would show a 'not found' dialog)."""
        if not self.websrv_up():
            raise PS5Error("websrv is not answering")
        if not self.app_started():
            return  # PS5LM is not running; what runs (a game) is not ours to close
        self._http(f"http://{self.host}:{self.web_port}/launch?titleId=", timeout=20)
        if not self._wait(lambda: not self.app_started(), 30, step=1.0):
            raise PS5Error("PS5LM did not stop")

    def launch_once(self, title_id: str | None = None) -> None:
        """Ask websrv to launch the title. Its HTTP status is meaningless (503 even on success)."""
        self._http(f"http://{self.host}:{self.web_port}/launch?titleId={title_id or self.title_id}", timeout=20)

    def _wait(self, test: Callable[[], bool], limit: float, step: float = 3.0, stop: threading.Event | None = None) -> bool:
        end = time.monotonic() + limit
        while time.monotonic() < end:
            if test():
                return True
            if stop is not None and stop.wait(step):
                return False
            if stop is None:
                time.sleep(step)
        return False

    def _wait_until_ready(self, ready: str, title: str, cancel: threading.Event | None = None) -> None:
        """Wait for the ready URL, but follow the console meanwhile: if it goes to rest mode or off, or PS5LM is closed
        (another app started from the controller), stop waiting at once. Each change must be seen twice in a row, 15 s
        apart, so one lost discovery packet or a slow mount does not end a good start.

        A fleet worker has no model API: it is ready when its RPC endpoint accepts a connection. `cancel` ends the wait
        at once, so a stop request does not have to sit out the timeout."""
        if (fleet := self.fleet_worker(fresh=True)) is not None:
            endpoint = parse_fleet_endpoint(fleet)
            if endpoint is None:
                raise PS5Error(f"{FLEET_WORKER_FILE} has no valid ip:port on its first line, so the worker cannot start (delete it for a normal model server)")
            is_up: Callable[[], bool] = lambda: self._tcp_open(*endpoint)  # noqa: E731
            waiting_for = f"the fleet worker at {endpoint[0]}:{endpoint[1]} did not accept a connection"
        else:
            is_up = lambda: self._check_ready(ready)  # noqa: E731
            waiting_for = f"{ready} did not answer 200"
        end = time.monotonic() + READY_TIMEOUT
        next_check = time.monotonic() + READY_CHECK_EVERY
        gone: dict[str, int] = {"console": 0, "app": 0}
        while True:
            if cancel is not None and cancel.is_set():
                raise PS5Interrupted("the start was cancelled while waiting for PS5LM")
            if is_up():
                return
            now = time.monotonic()
            if now >= end:
                raise PS5Error(f"{waiting_for} within {READY_TIMEOUT} s")
            if now >= next_check:
                next_check = now + READY_CHECK_EVERY
                state = self.state()
                gone["console"] = gone["console"] + 1 if state != "ready" else 0
                if gone["console"] >= 2:
                    raise PS5Interrupted("the console went to rest mode or off while the model was loading")
                alive = self.app_process_alive(title) if state == "ready" else None
                gone["app"] = gone["app"] + 1 if alive is False else 0
                if gone["app"] >= 2:
                    raise PS5Interrupted("PS5LM was closed while the model was loading (another app was started)")
            if cancel is not None:
                cancel.wait(3)
            else:
                time.sleep(3)

    def _resume(self, title: str, ready: str, signed_in: threading.Event, sign_in_failures: list[str],
                cancel: threading.Event | None, say: Callable[[str], None]) -> None:
        """Bring back a PS5LM that rest mode suspended, or launch it once if its sandbox was only left behind.

        With PS5LM on the console's internal storage, rest mode suspends the app instead of closing it: the process,
        the loaded model and the sandbox stay, and the app runs again once a user is signed in. A launch would close it
        and load the model again, so the sign-in comes first, then the app gets RESUME_SETTLE seconds to answer its
        ready URL. Without a sign-in nothing is launched: the launch could not work, and it would close an app that the
        next start can still resume. A failed sign-in names the console's last answer (for example "Remote Play is in
        use"), which `sign_in_failures` collects."""
        say("resuming the app")
        end = time.monotonic() + RESUME_SIGN_IN
        while not signed_in.is_set():
            if cancel is not None and cancel.is_set():
                raise PS5Interrupted("the start was cancelled while resuming PS5LM")
            if time.monotonic() >= end:
                last = sign_in_failures[-1] if sign_in_failures else ""
                reason = f": {last}{IN_USE_HINT if 'in use' in last else ''}" if last else ""
                raise PS5Error(f"the Remote Play sign-in did not succeed within {RESUME_SIGN_IN} s, so PS5LM was not resumed{reason}")
            signed_in.wait(1.0)
        if not ready or self.fleet_worker(fresh=True) is not None:
            return  # nothing to probe: the wait for the model or the worker decides
        if self._wait(lambda: self._check_ready(ready), RESUME_SETTLE, step=2.0, stop=cancel):
            return
        if cancel is not None and cancel.is_set():
            raise PS5Interrupted("the start was cancelled while resuming PS5LM")
        say("launching the app")  # no answer: the sandbox outlived an app that has since closed
        self.launch_once(title)
        self._wait(lambda: self.app_started(title), LAUNCH_SETTLE, step=2.0)

    def start(self, title_id: str | None = None, ready_url: str | None = None, progress: Callable[[str], None] | None = None,
              cancel: threading.Event | None = None) -> dict[str, float]:
        """Wake the console if needed, sign the user in, launch the title, optionally wait for a URL. Returns step timings.

        `cancel`, once set, ends the launch loop and the wait for the model or worker with PS5Interrupted."""
        title = title_id or self.title_id
        ready = self.ready_url if ready_url is None else ready_url
        say = progress or (lambda message: _LOGGER.debug("%s", message))
        timings: dict[str, float] = {}
        t_start = time.monotonic()

        if self.app_started(title):
            say("app already running")
        else:
            if self.state() != "ready":
                say("waking the console")
                if not self._wake_until_ready():
                    raise PS5Error("the console did not wake within 120 s (is 'Enable turning on PS5 from network' on?)")
                timings["wake"] = time.monotonic() - t_start
                say("console awake")
            say("waiting for websrv")
            if not self._wait(self.websrv_up, 90):
                raise PS5Error("websrv is not answering (send websrv-ps5.elf to the console again after a jailbreak)")
            timings["websrv"] = time.monotonic() - t_start

            stop = threading.Event()
            signed_in = threading.Event()
            sign_in_failures: list[str] = []

            def login_worker() -> None:
                # Right after a wake the Remote Play control port is not listening yet, and the console refuses
                # repeated session requests, so retry with a pause that depends on the failure.
                for attempt in range(1, 13):
                    if stop.is_set():
                        return
                    say(f"signing in via Remote Play (attempt {attempt})")
                    result = remote_play_login(self.host, self.regist_key, self.morning, 120, stop, signed_in)
                    if stop.is_set() or " 200" in result:
                        say("signed in via Remote Play" if " 200" in result else "sign-in no longer needed")
                        return
                    sign_in_failures.append(result)
                    say(f"Remote Play sign-in failed: {result}")
                    stop.wait(20 if "session request refused" in result else 10)

            worker = threading.Thread(target=login_worker, name="ps5-login", daemon=True)
            worker.start()
            try:
                if self.app_started(title):
                    # Seen only now that the console is awake: rest mode suspended the app instead of closing it.
                    self._resume(title, ready, signed_in, sign_in_failures, cancel, say)
                else:
                    say("launching the app")
                t_launch = time.monotonic()
                while not self.app_started(title):
                    if cancel is not None and cancel.is_set():
                        raise PS5Interrupted("the start was cancelled while launching PS5LM")
                    if time.monotonic() - t_launch > 150:
                        raise PS5Error("PS5LM did not start within 150 s (no user signed in? wrong title id?)")
                    self.launch_once(title)
                    self._wait(lambda: self.app_started(title), LAUNCH_SETTLE, step=2.0)
            finally:
                stop.set()
            timings["launch"] = time.monotonic() - t_start
            say("app launched")

        if ready:
            # Counted from the moment the app really runs; a large model cold-started from rest mode needs a few minutes.
            say("waiting for the fleet worker" if self.fleet_worker(fresh=True) is not None else "waiting for the ready URL")
            self._wait_until_ready(ready, title, cancel)
            timings["ready"] = time.monotonic() - t_start
        timings["total"] = time.monotonic() - t_start
        say("done")
        return timings

    # -- models ------------------------------------------------------------------------------------------------------
    def list_models(self) -> list[str]:
        """The models on the console from websrv, sorted A to Z, without the .gguf suffix; [] when it does not answer.

        The listing also holds "." and ".." and whatever else is in the folder, so only .gguf files count, and a
        projector (mmproj) is part of a vision model rather than a model to load.
        """
        data = self._get_text(f"http://{self.host}:{self.web_port}/fs{MODELS_DIR}/?fmt=json")
        if not data:
            return []
        try:
            names = [os.path.basename(entry.get("name", "")) for entry in json.loads(data)]
        except (ValueError, TypeError, AttributeError):
            return []
        models = [n.removesuffix(".gguf") for n in names if n.lower().endswith(".gguf") and "mmproj" not in n.lower()]
        return sorted(models, key=str.lower)

    def loaded_model(self) -> str | None:
        """The model the server reports as loaded, without the .gguf suffix; None when it does not answer."""
        base = self.llama_base
        props = self._model_text(f"{base}/props") if base else None
        if not props:
            return None
        try:
            return os.path.basename(json.loads(props)["model_path"]).removesuffix(".gguf")
        except (ValueError, KeyError, TypeError):
            return None

    def read_console_file(self, path: str) -> str | None:
        """A text file from the console through websrv; None when it is missing or websrv does not answer."""
        return self._get_text(f"http://{self.host}:{self.web_port}/fs{path}")

    def upload_file(self, remote_dir: str, name: str, content: str) -> None:
        """Write a file on the console through its web file manager, overwriting it.

        Three requests, the same ones the file manager's own page sends: reserve a task, send the bytes, finish it.
        Raises PS5Error if any of them fails.
        """
        data = content.encode()
        base = f"http://{self.host}:{FILE_MANAGER_PORT}/api"

        def call(path: str, form: dict[str, object] | None = None, body: bytes | None = None,
                 headers: dict[str, str] | None = None) -> dict:
            request = urllib.request.Request(  # noqa: S310 (local network URL)
                base + path,
                data=urllib.parse.urlencode(form).encode() if form is not None else body,
                headers={"Content-Type": "application/x-www-form-urlencoded"} if form is not None else (headers or {}),
                method="POST",
            )
            try:
                with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 (local network URL)
                    text = response.read().decode(errors="replace")
            except OSError as err:
                raise PS5Error(f"the file manager did not answer {path}: {err}") from err
            try:
                answer = json.loads(text)
            except ValueError:
                return {}  # a step that answers with no JSON body
            if isinstance(answer, dict) and answer.get("ok") is False:
                raise PS5Error(f"the file manager refused {path}: {answer.get('error') or text[:120]}")
            return answer if isinstance(answer, dict) else {}

        task = call("/upload/prepare", form={"path": remote_dir, "src": name, "total": len(data), "count": 1,
                                             "rels": name, "sizes": len(data), "overwrite": "1"})
        task_id = task.get("task_id")
        if task_id is None:
            raise PS5Error("the file manager returned no upload task id")
        call("/upload-file", body=data, headers={
            "Content-Type": "application/octet-stream",
            "X-WFM-Task-ID": str(task_id),
            "X-WFM-Path": urllib.parse.quote(remote_dir, safe=""),
            "X-WFM-Rel": urllib.parse.quote(name, safe=""),
            "X-WFM-Size": str(len(data)),
            "X-WFM-Overwrite": "1",
        })
        call("/upload/finish?" + urllib.parse.urlencode({"task_id": task_id}), body=b"")

    def build_app_args_for_model(self, file_name: str, current_app_args: str | None = None) -> str:
        """The app-args.txt content that starts PS5LM with `file_name` (a model file name, with .gguf).

        A tuned profile for the model is used as it is. Otherwise the current app-args.txt is adapted: the same flags,
        the new model, and a smaller context and cache, since the settings that suit one model can be too large for
        the next. `current_app_args` is read from the console when not given.
        """
        profile = self.read_console_file(f"{PROFILES_DIR}/{file_name}.args")
        if profile and profile.strip():
            return profile if profile.endswith("\n") else profile + "\n"

        text = current_app_args if current_app_args is not None else self.read_console_file(ARGS_FILE)
        lines = [line for line in (text or "").splitlines() if line.strip()] or list(FALLBACK_ARGS)

        def set_value(flag: str, value: str) -> None:
            """Set the line after `flag`. Whole lines are compared: "-c" must not match -ctk, -ctv, -ctxcp or -cram."""
            if flag not in lines:
                lines.extend([flag, value])
                return
            index = lines.index(flag)
            if index + 1 < len(lines):
                lines[index + 1] = value
            else:
                lines.append(value)

        set_value("-m", f"{MODELS_DIR}/{file_name}")
        set_value("-c", FALLBACK_CONTEXT)
        set_value("-ctk", FALLBACK_CACHE)
        set_value("-ctv", FALLBACK_CACHE)
        return "\n".join(lines) + "\n"

import asyncio
import base64
import fcntl
import hashlib
import hmac
import json
import os
import pty
import re
import secrets
import shutil
import signal
import socket
import struct
import subprocess
import termios
import threading
import time
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime
from aiohttp import WSMsgType, web
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_ssh_public_key
from fm_backend import FMError, FileManagerBackend

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "panel_static")
SNIPPETS_FILE = os.path.join(BASE_DIR, "snippets.json")
PREFS_FILE = os.path.join(BASE_DIR, "panel_prefs.json")
BOT_LOG_FILE = os.path.join(BASE_DIR, "logs", "bot.log")
BOT_PID_FILE = os.path.join(BASE_DIR, "bot.pid")
START_SH_FILE = os.path.join(BASE_DIR, "start.sh")
CONTAINER_INFO_SCRIPT = "/root/container_info.py"
QUICKTUNNEL_API = "http://127.0.0.1:20241/quicktunnel"
PANEL_PREFIX_FILE = os.path.join(BASE_DIR, ".panel_prefix")
PANEL_URL_FILE = "/root/.panel_url"
PANEL_URL_PLAIN_FILE = "/root/panel_url.txt"
PANEL_SSH_KEYS_FILE = os.path.join(BASE_DIR, "panel_authorized_keys")
SYSTEM_SSH_KEYS_FILE = "/root/.ssh/authorized_keys"
SSH_CHALLENGE_TTL_SECONDS = 120
SSH_SIGN_DOMAIN = "altare-panel-ssh-v1:"
VNC_DISPLAY = ":1"
VNC_PORT = 5900
VNC_PULSE_PORT = 4713
VNC_PULSE_SINK = "vnc_sink"
VNC_PID_FILE = os.path.join(BASE_DIR, ".vnc.pid")
VNC_XFCE_PID_FILE = os.path.join(BASE_DIR, ".vnc_xfce.pid")
VNC_DBUS_PID_FILE = os.path.join(BASE_DIR, ".vnc_dbus.pid")
VNC_DBUS_CONF_FILE = os.path.join(BASE_DIR, "vnc_dbus.conf")
VNC_PULSE_PID_FILE = os.path.join(BASE_DIR, ".vnc_pulse.pid")
VNC_PULSE_CONF_FILE = os.path.join(BASE_DIR, "vnc_pulse.conf")
VNC_LOG_FILE = os.path.join(BASE_DIR, "logs", "vnc.log")
VNC_TICKET_TTL_SECONDS = 60

VNC_PULSE_CONF = f"""load-module module-null-sink sink_name={VNC_PULSE_SINK} rate=48000 channels=2 sink_properties=device.description=VNC_Audio
set-default-sink {VNC_PULSE_SINK}
load-module module-native-protocol-tcp auth-anonymous=1 listen=127.0.0.1 port={VNC_PULSE_PORT}
load-module module-always-sink
"""

VNC_DBUS_CONF = """<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <type>session</type>
  <listen>tcp:host=127.0.0.1,bind=127.0.0.1,port=0</listen>
  <auth>ANONYMOUS</auth>
  <allow_anonymous/>
  <standard_session_servicedirs/>
  <policy context="default">
    <allow send_destination="*"/>
    <allow eavesdrop="true"/>
    <allow own="*"/>
  </policy>
</busconfig>
"""

INIT_DATA_MAX_AGE_SECONDS = 86400
KB_TOKEN_TTL_SECONDS = 2 * 86400
SESSION_TOKEN_TTL_SECONDS = 7200
MAX_PTY_SESSIONS = 4
PTY_IDLE_TIMEOUT_SECONDS = 1800

QUICK_COMMANDS = [
    {"label": "disk-15G", "cmd": "python3 /root/container_info.py --disk-limit 15G"},
    {"label": "ls -la", "cmd": "ls -la"},
    {"label": "ps aux", "cmd": "ps aux"},
    {"label": "bot.log", "cmd": "tail -n 40 /root/python-docker-test/logs/bot.log"},
]

LOG_SOURCES = [
    {"id": "bot", "label": "bot.log"},
    {"id": "tasks", "label": "tasks.log"},
    {"id": "cloudflared", "label": "cloudflared.log"},
    {"id": "nginx", "label": "nginx error.log"},
]

DEFAULT_DISK_LIMITS = {"local_gb": 15.0, "u3_gb": 10.0}

DEFAULT_PTY_KEYS = [
    {"id": "k_ctrl_c", "label": "Ctrl+C", "seq": "\\x03", "repeat": False},
    {"id": "k_tab", "label": "Tab", "seq": "\\t", "repeat": False},
    {"id": "k_esc", "label": "Esc", "seq": "\\x1b", "repeat": False},
    {"id": "k_up", "label": "↑", "seq": "\\x1b[A", "repeat": True},
    {"id": "k_down", "label": "↓", "seq": "\\x1b[B", "repeat": True},
    {"id": "k_left", "label": "←", "seq": "\\x1b[D", "repeat": True},
    {"id": "k_right", "label": "→", "seq": "\\x1b[C", "repeat": True},
]


def get_panel_prefix() -> str:
    """Return persistent secret URL prefix (e.g. '/p_...') stored in .panel_prefix."""
    if os.path.exists(PANEL_PREFIX_FILE):
        try:
            raw = open(PANEL_PREFIX_FILE, "r", encoding="utf-8").read().strip().rstrip("/")
            if raw.startswith("/") and len(raw) >= 8:
                return raw
        except Exception:
            pass
    prefix = "/p_" + secrets.token_hex(10)
    with open(PANEL_PREFIX_FILE, "w", encoding="utf-8") as f:
        f.write(prefix)
    os.chmod(PANEL_PREFIX_FILE, 0o600)
    return prefix


PANEL_PREFIX = get_panel_prefix()

DEFAULT_SNIPPETS = [
    {
        "id": "disk-quota",
        "title": "Квота диска (15 GB)",
        "category": "Мониторинг",
        "description": "Точный расход диска в рамках квоты Altare",
        "command": "python3 /root/container_info.py --disk-limit 15G",
        "confirm": False,
    },
    {
        "id": "bot-logs-tail",
        "title": "Логи бота (50 строк)",
        "category": "Бот",
        "description": "Последние строки bot.log",
        "command": "tail -n 50 /root/python-docker-test/logs/bot.log",
        "confirm": False,
    },
    {
        "id": "top-processes",
        "title": "Топ процессов (RAM/CPU)",
        "category": "Мониторинг",
        "description": "15 самых тяжёлых процессов по памяти",
        "command": "ps -eo pid,ppid,comm,%cpu,%mem,rss --sort=-rss | head -n 16",
        "confirm": False,
    },
    {
        "id": "listening-ports",
        "title": "Открытые порты",
        "category": "Сеть",
        "description": "Локальные сокеты и процессы",
        "command": "ss -tulpn",
        "confirm": False,
    },
    {
        "id": "tunnel-url",
        "title": "URL Cloudflare Tunnel",
        "category": "Сеть",
        "description": "Текущий Quick Tunnel домен",
        "command": "curl -s http://127.0.0.1:20241/quicktunnel",
        "confirm": False,
    },
    {
        "id": "clean-caches",
        "title": "Очистка кэшей",
        "category": "Обслуживание",
        "description": "Очищает apt/pip/uv/tmp кэши для экономии квоты",
        "command": "rm -rf ~/.cache/pip ~/.cache/uv /tmp/* && apt-get clean 2>/dev/null || true",
        "confirm": True,
    },
]


def _persist_panel_url(url: str):
    """Persist current Quick Tunnel URL atomically to /root/.panel_url and /root/panel_url.txt for Altare Files API auto-discovery."""
    if not url:
        return
    for target, mode in ((PANEL_URL_FILE, 0o600), (PANEL_URL_PLAIN_FILE, 0o644)):
        try:
            prev = ""
            if os.path.exists(target):
                with open(target, "r", encoding="utf-8") as f:
                    prev = f.read().strip()
            if prev == url:
                continue
            tmp = target + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(url + "\n")
            os.chmod(tmp, mode)
            os.replace(tmp, target)
        except Exception:
            pass


def load_authorized_ed25519_keys() -> list[dict]:
    """Load allowed OpenSSH Ed25519 public keys from panel_authorized_keys and /root/.ssh/authorized_keys."""
    keys: list[dict] = []
    seen: set[bytes] = set()
    for path in (PANEL_SSH_KEYS_FILE, SYSTEM_SSH_KEYS_FILE):
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
        except Exception:
            continue
        for raw in lines:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            m = re.search(r"(ssh-ed25519\s+[A-Za-z0-9+/=]+(?:\s+.*)?)$", line)
            if not m:
                continue
            key_line = m.group(1).strip()
            parts = key_line.split(None, 2)
            if len(parts) < 2:
                continue
            ssh_key_bytes = f"{parts[0]} {parts[1]}".encode("ascii", errors="ignore")
            comment = parts[2].strip() if len(parts) > 2 else ""
            try:
                pub = load_ssh_public_key(ssh_key_bytes)
            except Exception:
                continue
            if not isinstance(pub, Ed25519PublicKey):
                continue
            raw_blob = base64.b64decode(parts[1])
            if raw_blob in seen:
                continue
            seen.add(raw_blob)
            fp = "SHA256:" + base64.b64encode(hashlib.sha256(raw_blob).digest()).decode("ascii").rstrip("=")
            keys.append({"pub": pub, "fingerprint": fp, "comment": comment, "source": os.path.basename(path)})
    return keys


def get_quicktunnel_url(timeout: float = 1.5) -> str | None:
    """Return current https://<host><PANEL_PREFIX>/ URL from local cloudflared metrics API."""
    try:
        req = urllib.request.Request(QUICKTUNNEL_API, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        hostname = (payload.get("hostname") or "").strip()
        if hostname and "." in hostname:
            url = f"https://{hostname}{PANEL_PREFIX}/"
            _persist_panel_url(url)
            return url
    except Exception:
        return None
    return None


def verify_telegram_init_data(init_data: str, bot_token: str, admin_ids: set[int]) -> dict | None:
    """Verify Telegram WebApp initData HMAC-SHA256 signature, freshness, and admin membership."""
    if not init_data or not bot_token or not admin_ids:
        return None

    try:
        parsed = dict(urllib.parse.parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
    except Exception:
        return None

    received_hash = parsed.pop("hash", None)
    if not received_hash or len(received_hash) != 64:
        return None

    auth_date_raw = parsed.get("auth_date")
    if not auth_date_raw or not auth_date_raw.isdigit():
        return None
    auth_date = int(auth_date_raw)
    now = int(time.time())
    if auth_date > now + 300 or (now - auth_date) > INIT_DATA_MAX_AGE_SECONDS:
        return None

    data_check_string = "\n".join(f"{k}={parsed[k]}" for k in sorted(parsed.keys()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    expected_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected_hash, received_hash.lower()):
        return None

    user_raw = parsed.get("user")
    if not user_raw:
        return None
    try:
        user = json.loads(user_raw)
        user_id = int(user["id"])
    except Exception:
        return None

    if user_id not in admin_ids:
        return None

    return {
        "id": user_id,
        "username": user.get("username", ""),
        "first_name": user.get("first_name", ""),
        "auth_date": auth_date,
    }


def create_kb_token(admin_id: int, bot_token: str, ttl_seconds: int = KB_TOKEN_TTL_SECONDS) -> str:
    """Create HMAC-signed token for ReplyKeyboardMarkup web_app launch (where initData is empty)."""
    exp = int(time.time()) + ttl_seconds
    nonce = secrets.token_hex(6)
    payload = f"kb:{admin_id}:{exp}:{nonce}"
    sig = hmac.new(bot_token.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    return f"{admin_id}.{exp}.{nonce}.{sig}"


def verify_kb_token(token: str, bot_token: str, admin_ids: set[int]) -> dict | None:
    """Verify HMAC-signed ReplyKeyboard web_app token."""
    if not token or not bot_token or not admin_ids:
        return None
    parts = token.strip().split(".")
    if len(parts) != 4:
        return None
    uid_raw, exp_raw, nonce, sig = parts
    if not (uid_raw.lstrip("-").isdigit() and exp_raw.isdigit() and len(nonce) == 12):
        return None
    uid = int(uid_raw)
    exp = int(exp_raw)
    if uid not in admin_ids or exp < int(time.time()):
        return None
    payload = f"kb:{uid}:{exp}:{nonce}"
    expected = hmac.new(bot_token.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(expected, sig):
        return None
    return {"id": uid, "username": "", "first_name": "Admin", "auth_date": int(time.time())}


def _read_proc_stat_totals() -> tuple[int, int] | None:
    """Read aggregate CPU (total, idle) ticks from /proc/stat."""
    try:
        with open("/proc/stat", "r", encoding="utf-8") as f:
            first_line = f.readline()
        parts = first_line.split()
        if not parts or parts[0] != "cpu":
            return None
        nums = [int(x) for x in parts[1:]]
        idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
        total = sum(nums)
        return total, idle
    except Exception:
        return None


def _tail_lines(path: str, max_lines: int) -> list[str]:
    """Read up to max_lines trailing lines from a text file without loading whole file."""
    if not os.path.exists(path):
        return []
    dq: deque[str] = deque(maxlen=max_lines)
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            dq.append(line.rstrip("\n"))
    return list(dq)


def _ensure_snippets_file():
    if os.path.exists(SNIPPETS_FILE):
        return
    now_iso = datetime.now().isoformat(timespec="seconds")
    initial = [{**item, "updated_at": now_iso} for item in DEFAULT_SNIPPETS]
    with open(SNIPPETS_FILE, "w", encoding="utf-8") as f:
        json.dump(initial, f, ensure_ascii=False, indent=2)


def _load_snippets() -> list[dict]:
    _ensure_snippets_file()
    with open(SNIPPETS_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data if isinstance(data, list) else []


def _save_snippets(snippets: list[dict]):
    tmp_path = SNIPPETS_FILE + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(snippets, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, SNIPPETS_FILE)


def _load_prefs() -> dict:
    defaults = {
        "pty_keys": [dict(x) for x in DEFAULT_PTY_KEYS],
        "disk_limits": dict(DEFAULT_DISK_LIMITS),
    }
    if not os.path.exists(PREFS_FILE):
        return defaults
    try:
        with open(PREFS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            if not isinstance(data.get("pty_keys"), list):
                data["pty_keys"] = defaults["pty_keys"]
            dl = data.get("disk_limits")
            if isinstance(dl, dict):
                cleaned, err = _sanitize_disk_limits(dl)
                data["disk_limits"] = cleaned if not err else defaults["disk_limits"]
            else:
                data["disk_limits"] = defaults["disk_limits"]
            return data
    except Exception:
        pass
    return defaults


def _sanitize_disk_limits(raw) -> tuple[dict | None, str | None]:
    if not isinstance(raw, dict):
        return None, "Некорректный формат лимитов"
    try:
        local_gb = float(raw.get("local_gb", DEFAULT_DISK_LIMITS["local_gb"]))
        u3_gb = float(raw.get("u3_gb", DEFAULT_DISK_LIMITS["u3_gb"]))
    except (TypeError, ValueError):
        return None, "Лимиты должны быть числами (в GB)"
    if not (0.1 <= local_gb <= 100000) or not (0.1 <= u3_gb <= 100000):
        return None, "Лимиты должны быть в диапазоне от 0.1 до 100000 GB"
    return {"local_gb": round(local_gb, 2), "u3_gb": round(u3_gb, 2)}, None


def _save_prefs(prefs: dict):
    tmp_path = PREFS_FILE + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(prefs, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, PREFS_FILE)


def _sanitize_pty_keys(raw_keys) -> tuple[list[dict] | None, str | None]:
    if not isinstance(raw_keys, list) or len(raw_keys) > 40:
        return None, "Список клавиш должен содержать до 40 элементов"
    cleaned = []
    for item in raw_keys:
        if not isinstance(item, dict):
            return None, "Некорректный формат кнопки"
        label = str(item.get("label", "")).strip()
        seq = str(item.get("seq", ""))
        if not label or len(label) > 24:
            return None, "Название кнопки должно быть от 1 до 24 символов"
        if not seq or len(seq) > 256:
            return None, "Последовательность должна быть от 1 до 256 символов"
        kid = str(item.get("id", "")).strip() or f"k_{secrets.token_hex(4)}"
        repeat = bool(item.get("repeat", False))
        cleaned.append({"id": kid[:32], "label": label, "seq": seq, "repeat": repeat})
    return cleaned, None


def _sanitize_snippet_payload(body: dict, existing_id: str | None = None) -> tuple[dict | None, str | None]:
    if not isinstance(body, dict):
        return None, "Некорректный JSON"
    title = str(body.get("title", "")).strip()
    command = str(body.get("command", "")).strip()
    category = str(body.get("category", "Общее")).strip() or "Общее"
    description = str(body.get("description", "")).strip()
    confirm = bool(body.get("confirm", False))

    if not title or len(title) > 80:
        return None, "Название должно быть от 1 до 80 символов"
    if not command or len(command) > 4000:
        return None, "Команда должна быть от 1 до 4000 символов"
    if len(category) > 40:
        return None, "Категория не должна превышать 40 символов"
    if len(description) > 240:
        return None, "Описание не должно превышать 240 символов"

    snippet_id = existing_id or secrets.token_hex(6)
    return {
        "id": snippet_id,
        "title": title,
        "category": category,
        "description": description,
        "command": command,
        "confirm": confirm,
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }, None


class PanelApp:
    """Authenticated Mini App HTTP/WebSocket backend."""

    def __init__(self, bot_token: str, admin_ids: set[int], bot_hooks: dict | None = None):
        self.bot_token = bot_token
        self.admin_ids = set(admin_ids)
        self.bot_hooks = bot_hooks or {}
        self.snippets_lock = threading.Lock()
        self.prefs_lock = threading.Lock()
        self.prev_cpu_sample = _read_proc_stat_totals()
        self.metrics_cache = {"ts": 0.0, "data": None}
        self.active_pty_count = 0
        self.session_secret = secrets.token_bytes(32)
        self.ssh_challenges: dict[str, dict] = {}
        self.vnc_tickets: dict[str, float] = {}
        self.vnc_geometry: str = "1280x720"
        self.fm = FileManagerBackend(secret_key=self.session_secret)
        with self.prefs_lock:
            init_limits = _load_prefs().get("disk_limits", DEFAULT_DISK_LIMITS)
        self.fm.warm_local_usage_async(float(init_limits["local_gb"]))

    def _issue_session_token(self, user: dict) -> str:
        exp = int(time.time()) + SESSION_TOKEN_TTL_SECONDS
        uid = int(user["id"])
        nonce = secrets.token_hex(6)
        payload = f"sess:{uid}:{exp}:{nonce}"
        sig = hmac.new(self.session_secret, payload.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{uid}.{exp}.{nonce}.{sig}"

    def _verify_session_token(self, token: str) -> dict | None:
        if not token:
            return None
        parts = token.strip().split(".")
        if len(parts) != 4:
            return None
        uid_raw, exp_raw, nonce, sig = parts
        if not (uid_raw.lstrip("-").isdigit() and exp_raw.isdigit() and len(nonce) == 12):
            return None
        uid = int(uid_raw)
        exp = int(exp_raw)
        if uid not in self.admin_ids or exp < int(time.time()):
            return None
        payload = f"sess:{uid}:{exp}:{nonce}"
        expected = hmac.new(self.session_secret, payload.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, sig):
            return None
        return {"id": uid, "username": "", "first_name": "Admin", "auth_date": int(time.time())}

    def _authenticate_credentials(self, init_data: str = "", session_token: str = "") -> dict | None:
        if init_data:
            user = verify_telegram_init_data(init_data, self.bot_token, self.admin_ids)
            if user:
                return user
        if session_token:
            return self._verify_session_token(session_token)
        return None

    def _authenticate_request(self, request: web.Request) -> dict:
        init_data = request.headers.get("X-Telegram-Init-Data", "")
        session_token = request.headers.get("X-Panel-Session", "")
        if not session_token:
            auth_hdr = request.headers.get("Authorization", "")
            if auth_hdr.lower().startswith("bearer "):
                session_token = auth_hdr[7:].strip()
        user = self._authenticate_credentials(init_data=init_data, session_token=session_token)
        if not user:
            raise web.HTTPUnauthorized(
                text=json.dumps({"error": "Unauthorized: invalid Telegram or SSH credentials"}),
                content_type="application/json",
            )
        return user

    async def handle_redirect_slash(self, request: web.Request) -> web.StreamResponse:
        qs = f"?{request.query_string}" if request.query_string else ""
        raise web.HTTPFound(location=f"{PANEL_PREFIX}/{qs}")

    async def handle_index(self, request: web.Request) -> web.StreamResponse:
        index_path = os.path.join(STATIC_DIR, "index.html")
        with open(index_path, "r", encoding="utf-8") as f:
            html_text = f.read()
        css_ver = int(os.path.getmtime(os.path.join(STATIC_DIR, "styles.css")))
        js_ver = int(os.path.getmtime(os.path.join(STATIC_DIR, "app.js")))
        html_text = html_text.replace("static/styles.css", f"static/styles.css?v={css_ver}")
        html_text = html_text.replace("static/app.js", f"static/app.js?v={js_ver}")
        return web.Response(
            text=html_text,
            content_type="text/html",
            charset="utf-8",
            headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
        )

    async def handle_auth_kb(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)
        token = str(body.get("token", ""))
        user = verify_kb_token(token, self.bot_token, self.admin_ids)
        if not user:
            return web.json_response({"error": "Недействительная или просроченная ссылка панели"}, status=401)
        session_token = self._issue_session_token(user)
        with self.prefs_lock:
            prefs = _load_prefs()
            pty_keys = prefs.get("pty_keys", DEFAULT_PTY_KEYS)
            disk_limits = prefs.get("disk_limits", DEFAULT_DISK_LIMITS)
        return web.json_response({
            "ok": True,
            "user": user,
            "sessionToken": session_token,
            "tunnel_url": get_quicktunnel_url(),
            "quickCommands": QUICK_COMMANDS,
            "logSources": LOG_SOURCES,
            "ptyKeys": pty_keys,
            "diskLimits": disk_limits,
        })

    async def handle_ping(self, request: web.Request) -> web.Response:
        keys = load_authorized_ed25519_keys()
        return web.json_response({
            "ok": True,
            "sshAuth": True,
            "keysCount": len(keys),
            "tunnel_url": get_quicktunnel_url(),
        })

    def _prune_ssh_challenges(self):
        now = time.time()
        expired = [k for k, v in self.ssh_challenges.items() if v.get("exp", 0) < now]
        for k in expired:
            self.ssh_challenges.pop(k, None)
        while len(self.ssh_challenges) > 100:
            oldest = min(self.ssh_challenges.items(), key=lambda kv: kv[1].get("exp", 0))[0]
            self.ssh_challenges.pop(oldest, None)

    async def handle_auth_ssh_challenge(self, request: web.Request) -> web.Response:
        self._prune_ssh_challenges()
        keys = load_authorized_ed25519_keys()
        if not keys:
            return web.json_response({
                "error": f"На сервере нет разрешённых Ed25519 ключей. Добавьте публичный ключ в {PANEL_SSH_KEYS_FILE} или {SYSTEM_SSH_KEYS_FILE}.",
                "code": "NO_SSH_KEYS",
            }, status=503)
        nonce = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii").rstrip("=")
        self.ssh_challenges[nonce] = {"exp": time.time() + SSH_CHALLENGE_TTL_SECONDS}
        return web.json_response({
            "ok": True,
            "challenge": nonce,
            "domain": SSH_SIGN_DOMAIN,
            "expiresIn": SSH_CHALLENGE_TTL_SECONDS,
            "keysCount": len(keys),
        })

    async def handle_auth_ssh_verify(self, request: web.Request) -> web.Response:
        self._prune_ssh_challenges()
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)
        challenge = str(body.get("challenge", "")).strip()
        sig_b64 = str(body.get("signature", "")).strip()
        if not challenge or not sig_b64:
            return web.json_response({"error": "Отсутствует challenge или signature"}, status=400)
        rec = self.ssh_challenges.pop(challenge, None)
        if not rec or rec.get("exp", 0) < time.time():
            return web.json_response({"error": "Challenge истёк или уже использован", "code": "CHALLENGE_EXPIRED"}, status=401)
        try:
            sig_bytes = base64.b64decode(sig_b64, validate=True)
        except Exception:
            return web.json_response({"error": "Некорректный формат подписи (base64)"}, status=400)
        if len(sig_bytes) != 64:
            return web.json_response({"error": "Неверная длина подписи Ed25519"}, status=400)

        msg = (SSH_SIGN_DOMAIN + challenge).encode("utf-8")
        matched = None
        for entry in load_authorized_ed25519_keys():
            try:
                entry["pub"].verify(sig_bytes, msg)
                matched = entry
                break
            except InvalidSignature:
                continue

        if not matched:
            return web.json_response({"error": "Подпись не совпала ни с одним разрешённым Ed25519 ключом", "code": "SSH_KEY_DENIED"}, status=401)

        admin_uid = next(iter(sorted(self.admin_ids)), 0)
        user = {
            "id": admin_uid,
            "username": "ssh",
            "first_name": f"SSH · {matched['comment'] or matched['fingerprint'][:16]}",
            "auth_date": int(time.time()),
            "fingerprint": matched["fingerprint"],
        }
        session_token = self._issue_session_token(user)
        with self.prefs_lock:
            prefs = _load_prefs()
            pty_keys = prefs.get("pty_keys", DEFAULT_PTY_KEYS)
            disk_limits = prefs.get("disk_limits", DEFAULT_DISK_LIMITS)
        return web.json_response({
            "ok": True,
            "user": user,
            "sessionToken": session_token,
            "ttlSeconds": SESSION_TOKEN_TTL_SECONDS,
            "tunnel_url": get_quicktunnel_url(),
            "quickCommands": QUICK_COMMANDS,
            "logSources": LOG_SOURCES,
            "ptyKeys": pty_keys,
            "diskLimits": disk_limits,
        })

    async def handle_me(self, request: web.Request) -> web.Response:
        user = self._authenticate_request(request)
        with self.prefs_lock:
            prefs = _load_prefs()
            pty_keys = prefs.get("pty_keys", DEFAULT_PTY_KEYS)
            disk_limits = prefs.get("disk_limits", DEFAULT_DISK_LIMITS)
        return web.json_response({
            "ok": True,
            "user": user,
            "tunnel_url": get_quicktunnel_url(),
            "quickCommands": QUICK_COMMANDS,
            "logSources": LOG_SOURCES,
            "ptyKeys": pty_keys,
            "diskLimits": disk_limits,
        })

    async def handle_save_disk_limits(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)
        cleaned, err = _sanitize_disk_limits(body)
        if err:
            return web.json_response({"error": err}, status=400)
        with self.prefs_lock:
            prefs = _load_prefs()
            prefs["disk_limits"] = cleaned
            _save_prefs(prefs)
        self.metrics_cache = {"ts": 0.0, "data": None}
        self.fm.invalidate_local_usage()
        return web.json_response({"diskLimits": cleaned})

    async def handle_save_pty_keys(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)
        raw_keys = body.get("ptyKeys") if isinstance(body, dict) else None
        cleaned, err = _sanitize_pty_keys(raw_keys)
        if err:
            return web.json_response({"error": err}, status=400)
        with self.prefs_lock:
            prefs = _load_prefs()
            prefs["pty_keys"] = cleaned
            _save_prefs(prefs)
        return web.json_response({"ptyKeys": cleaned})

    async def handle_metrics(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        now = time.time()
        if self.metrics_cache["data"] and (now - self.metrics_cache["ts"]) < 1.0:
            return web.json_response(self.metrics_cache["data"])

        # CPU delta from /proc/stat
        cur_cpu = _read_proc_stat_totals()
        cpu_pct = 0.0
        if self.prev_cpu_sample and cur_cpu:
            d_total = cur_cpu[0] - self.prev_cpu_sample[0]
            d_idle = cur_cpu[1] - self.prev_cpu_sample[1]
            if d_total > 0:
                cpu_pct = round(max(0.0, min(100.0, (1.0 - d_idle / d_total) * 100.0)), 1)
        if cur_cpu:
            self.prev_cpu_sample = cur_cpu

        # container_info.py --no-du --disk-limit <local_gb>G --json (fast ~0.15s)
        # Reuses single-flight cached du measurement so metrics polling never starves CPU or times out
        with self.prefs_lock:
            disk_limits = _load_prefs().get("disk_limits", DEFAULT_DISK_LIMITS)
        local_limit_gb = float(disk_limits["local_gb"])
        local_limit_bytes = int(round(local_limit_gb * (1024 ** 3)))
        local_limit_arg = f"{local_limit_gb:g}G"
        cinfo = {}
        try:
            proc = await asyncio.create_subprocess_exec(
                "/usr/bin/python3", CONTAINER_INFO_SCRIPT, "--no-du", "--disk-limit", local_limit_arg, "--json",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5.0)
            if proc.returncode == 0 and stdout:
                cinfo = json.loads(stdout.decode("utf-8", errors="replace"))
        except Exception as e:
            cinfo = {"error": str(e)}

        used_bytes, inodes = self.fm.get_cached_local_usage(local_limit_gb, max_age=30.0)
        if isinstance(cinfo, dict):
            storage = cinfo.setdefault("storage", {})
            if used_bytes is not None:
                storage["container_usage"] = {
                    "used_bytes": used_bytes,
                    "apparent_bytes": used_bytes,
                    "inodes": inodes,
                }
                storage["disk_limit_bytes"] = local_limit_bytes
                storage["container_available_bytes"] = max(0, local_limit_bytes - used_bytes)

        # Top processes
        processes = []
        try:
            ps_proc = await asyncio.create_subprocess_exec(
                "ps", "-eo", "pid,ppid,comm,%cpu,%mem,rss", "--sort=-rss",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            ps_out, _ = await asyncio.wait_for(ps_proc.communicate(), timeout=3.0)
            lines = ps_out.decode("utf-8", errors="replace").splitlines()[1:13]
            for line in lines:
                parts = line.split(None, 5)
                if len(parts) == 6:
                    processes.append({
                        "pid": int(parts[0]),
                        "ppid": int(parts[1]),
                        "cmd": parts[2],
                        "cpu": float(parts[3]),
                        "mem": float(parts[4]),
                        "rss_mb": round(int(parts[5]) / 1024.0, 1),
                    })
        except Exception:
            pass

        # Services status
        services = await self._check_services()

        payload = {
            "timestamp": int(now),
            "cpu_pct": cpu_pct,
            "container": cinfo,
            "processes": processes,
            "services": services,
            "tunnel_url": get_quicktunnel_url(),
        }
        self.metrics_cache = {"ts": now, "data": payload}
        return web.json_response(payload)

    async def _check_services(self) -> dict:
        def _proc_exists(pattern: str) -> bool:
            try:
                import subprocess
                res = subprocess.run(["pgrep", "-f", pattern], capture_output=True, timeout=1.5)
                return res.returncode == 0
            except Exception:
                return False

        bot_pid = None
        if os.path.exists(BOT_PID_FILE):
            try:
                with open(BOT_PID_FILE, "r", encoding="utf-8") as f:
                    raw = f.read().strip()
                if raw.isdigit():
                    pid = int(raw)
                    os.kill(pid, 0)
                    bot_pid = pid
            except Exception:
                bot_pid = None

        return {
            "bot": {"label": "TG Бот", "running": bot_pid is not None, "pid": bot_pid},
            "nginx": {"label": "Nginx", "running": _proc_exists("nginx: master")},
            "singbox": {"label": "sing-box", "running": _proc_exists("sing-box run")},
            "cloudflared": {"label": "Cloudflare Tunnel", "running": _proc_exists("cloudflared tunnel")},
            "pinchtab": {"label": "PinchTab", "running": _proc_exists("pinchtab")},
            "tailscaled": {"label": "Tailscale", "running": _proc_exists("tailscaled")},
        }

    # ── Snippets CRUD ──────────────────────────────────────────────
    async def handle_snippets_list(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        with self.snippets_lock:
            snippets = _load_snippets()
        return web.json_response({"snippets": snippets})

    async def handle_snippets_create(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)
        item, err = _sanitize_snippet_payload(body)
        if err:
            return web.json_response({"error": err}, status=400)
        with self.snippets_lock:
            snippets = _load_snippets()
            if len(snippets) >= 200:
                return web.json_response({"error": "Достигнут лимит сниппетов (200)"}, status=400)
            snippets.insert(0, item)
            _save_snippets(snippets)
        return web.json_response({"snippet": item}, status=201)

    async def handle_snippets_update(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        snippet_id = request.match_info.get("id", "")
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)
        item, err = _sanitize_snippet_payload(body, existing_id=snippet_id)
        if err:
            return web.json_response({"error": err}, status=400)
        with self.snippets_lock:
            snippets = _load_snippets()
            for idx, existing in enumerate(snippets):
                if existing.get("id") == snippet_id:
                    snippets[idx] = item
                    _save_snippets(snippets)
                    return web.json_response({"snippet": item})
        return web.json_response({"error": "Сниппет не найден"}, status=404)

    async def handle_snippets_delete(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        snippet_id = request.match_info.get("id", "")
        with self.snippets_lock:
            snippets = _load_snippets()
            filtered = [s for s in snippets if s.get("id") != snippet_id]
            if len(filtered) == len(snippets):
                return web.json_response({"error": "Сниппет не найден"}, status=404)
            _save_snippets(filtered)
        return web.json_response({"ok": True})

    # ── Bot Management ─────────────────────────────────────────────
    async def handle_bot_status(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        info_fn = self.bot_hooks.get("get_bot_info")
        bot_info = info_fn() if callable(info_fn) else {}

        tasks_list = []
        tasks_log = []
        get_tasks_fn = self.bot_hooks.get("get_tasks")
        if callable(get_tasks_fn):
            tasks_list = get_tasks_fn()

        tasks_log_path = "/app/downloads/tasks/tasks.log"
        tasks_log = _tail_lines(tasks_log_path, 40)

        return web.json_response({
            "bot": bot_info,
            "tasks": tasks_list,
            "tasks_log": tasks_log,
            "services": await self._check_services(),
            "tunnel_url": get_quicktunnel_url(),
        })

    async def handle_bot_logs(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        source = request.query.get("source", "bot")
        try:
            lines_count = max(10, min(600, int(request.query.get("lines", "150"))))
        except ValueError:
            lines_count = 150

        source_map = {
            "bot": BOT_LOG_FILE,
            "tasks": "/app/downloads/tasks/tasks.log",
            "nginx": "/var/log/nginx/error.log",
            "cloudflared": "/var/log/cloudflared.log",
        }
        target_path = source_map.get(source)
        if not target_path:
            return web.json_response({"error": "Unknown log source"}, status=400)

        lines = _tail_lines(target_path, lines_count)
        return web.json_response({"source": source, "lines": lines})

    async def handle_bot_delete_task(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        task_id = request.match_info.get("task_id", "")
        del_fn = self.bot_hooks.get("delete_task")
        if not callable(del_fn):
            return web.json_response({"error": "Scheduler hook unavailable"}, status=500)
        ok = del_fn(task_id)
        if not ok:
            return web.json_response({"error": "Задача не найдена"}, status=404)
        return web.json_response({"ok": True})

    async def handle_bot_update_task(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        task_id = request.match_info.get("task_id", "")
        update_fn = self.bot_hooks.get("update_task")
        if not callable(update_fn):
            return web.json_response({"error": "Scheduler hook unavailable"}, status=500)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"error": "Invalid JSON"}, status=400)
        cron_expr = str(body.get("cron", "")).strip()
        model = str(body.get("model", "")).strip()
        prompt = str(body.get("prompt", "")).strip()
        protected = bool(body["protected"]) if "protected" in body else None
        updated, err = update_fn(task_id, cron_expr, prompt, model, protected=protected)
        if err:
            status = 404 if err == "Задача не найдена" else 400
            return web.json_response({"error": err}, status=status)
        return web.json_response({"task": updated})

    async def handle_bot_restart(self, request: web.Request) -> web.Response:
        user = self._authenticate_request(request)
        log_fn = self.bot_hooks.get("log_admin_action")
        if callable(log_fn):
            log_fn(user["id"], "Перезапуск бота из Mini App")

        if not os.path.exists(START_SH_FILE):
            return web.json_response({"error": "start.sh not found"}, status=500)

        # Spawn detached restart slightly delayed so HTTP response finishes first
        import subprocess
        subprocess.Popen(
            ["bash", "-c", f"sleep 0.6 && {START_SH_FILE} restart >/dev/null 2>&1"],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return web.json_response({"ok": True, "message": "Бот уходит на перезапуск..."})

    # ── File Manager (Local + Altare U3 via u3cli) ─────────────────
    async def _fm_call(self, fn, *args, **kwargs) -> web.Response:
        try:
            result = await asyncio.to_thread(fn, *args, **kwargs)
            return web.json_response(result)
        except FMError as exc:
            return web.json_response({"error": exc.message}, status=exc.status)
        except Exception as exc:
            return web.json_response({"error": f"Ошибка ФМ: {exc}"}, status=500)

    async def handle_fm_list(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        fs = request.query.get("fs", "local")
        path = request.query.get("path", "")
        force = request.query.get("force", "0") in ("1", "true", "yes")
        return await self._fm_call(self.fm.list_entries, fs, path, force)

    async def handle_fm_usage(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        force = request.query.get("force", "0") in ("1", "true", "yes")
        with self.prefs_lock:
            disk_limits = _load_prefs().get("disk_limits", DEFAULT_DISK_LIMITS)
        return await self._fm_call(
            self.fm.get_usage,
            float(disk_limits["local_gb"]),
            float(disk_limits["u3_gb"]),
            force,
        )

    async def handle_fm_info(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        fs = request.query.get("fs", "local")
        path = request.query.get("path", "")
        force = request.query.get("force", "0") in ("1", "true", "yes")
        return await self._fm_call(self.fm.get_info, fs, path, force)

    async def handle_fm_disk_map(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        fs = request.query.get("fs", "local")
        path = request.query.get("path", "")
        force = request.query.get("force", "0") in ("1", "true", "yes")
        try:
            top_n = int(request.query.get("top", "35"))
        except ValueError:
            top_n = 35
        return await self._fm_call(self.fm.get_disk_map, fs, path, top_n, force)

    async def handle_fm_read(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        fs = request.query.get("fs", "local")
        path = request.query.get("path", "")
        return await self._fm_call(self.fm.read_file, fs, path)

    async def handle_fm_write(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)
        return await self._fm_call(
            self.fm.write_file,
            str(body.get("fs", "local")),
            str(body.get("path", "")),
            str(body.get("content", "")),
        )

    async def handle_fm_mkdir(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)
        return await self._fm_call(
            self.fm.mkdir,
            str(body.get("fs", "local")),
            str(body.get("path", "")),
            str(body.get("name", "")),
        )

    async def handle_fm_touch(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)
        return await self._fm_call(
            self.fm.touch,
            str(body.get("fs", "local")),
            str(body.get("path", "")),
            str(body.get("name", "")),
            str(body.get("content", "")),
        )

    async def handle_fm_rename(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)
        return await self._fm_call(
            self.fm.rename,
            str(body.get("fs", "local")),
            str(body.get("path", "")),
            str(body.get("new_name", "")),
        )

    async def handle_fm_delete(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)
        paths = body.get("paths") or []
        if not isinstance(paths, list):
            return web.json_response({"error": "paths должен быть списком"}, status=400)
        return await self._fm_call(self.fm.delete, str(body.get("fs", "local")), [str(x) for x in paths])

    async def handle_fm_transfer(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)
        src_paths = body.get("src_paths") or []
        if not isinstance(src_paths, list):
            return web.json_response({"error": "src_paths должен быть списком"}, status=400)
        return await self._fm_call(
            self.fm.transfer,
            str(body.get("src_fs", "local")),
            [str(x) for x in src_paths],
            str(body.get("dst_fs", "local")),
            str(body.get("dst_dir", "")),
            str(body.get("mode", "copy")),
        )

    async def handle_fm_archive_create(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)
        src_paths = body.get("src_paths") or []
        if not isinstance(src_paths, list):
            return web.json_response({"error": "src_paths должен быть списком"}, status=400)
        return await self._fm_call(
            self.fm.archive_create,
            str(body.get("src_fs", "local")),
            [str(x) for x in src_paths],
            str(body.get("dst_fs", "local")),
            str(body.get("dst_dir", "")),
            str(body.get("name", "")),
            str(body.get("format", "zip")),
        )

    async def handle_fm_archive_extract(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)
        return await self._fm_call(
            self.fm.archive_extract,
            str(body.get("src_fs", "local")),
            str(body.get("src_path", "")),
            str(body.get("dst_fs", "local")),
            str(body.get("dst_dir", "")),
        )

    async def handle_fm_upload_init(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)
        return await self._fm_call(
            self.fm.upload_init,
            str(body.get("fs", "local")),
            str(body.get("path", "")),
            str(body.get("name", "")),
            int(body.get("size", 0) or 0),
        )

    async def handle_fm_upload_chunk(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        upload_id = request.query.get("id", "")
        try:
            index = int(request.query.get("index", "-1"))
        except ValueError:
            return web.json_response({"error": "Некорректный index"}, status=400)
        chunk = await request.read()
        return await self._fm_call(self.fm.upload_chunk, upload_id, index, chunk)

    async def handle_fm_upload_finish(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)
        return await self._fm_call(self.fm.upload_finish, str(body.get("upload_id", "")))

    async def handle_fm_upload_abort(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)
        return await self._fm_call(self.fm.upload_abort, str(body.get("upload_id", "")))

    async def handle_fm_download_token(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)
        try:
            token = self.fm.create_download_token(
                str(body.get("fs", "local")),
                str(body.get("path", "")),
            )
            return web.json_response({"token": token})
        except FMError as exc:
            return web.json_response({"error": exc.message}, status=exc.status)

    async def handle_fm_download(self, request: web.Request) -> web.StreamResponse:
        token = request.query.get("token", "")
        try:
            fs, path = self.fm.verify_download_token(token)
            local_path, filename, should_delete = await asyncio.to_thread(self.fm.prepare_download, fs, path)
        except FMError as exc:
            return web.json_response({"error": exc.message}, status=exc.status)
        except Exception as exc:
            return web.json_response({"error": f"Ошибка скачивания: {exc}"}, status=500)

        safe_name = filename.replace('"', "").replace("\r", "").replace("\n", "")
        encoded_name = urllib.parse.quote(safe_name)
        headers = {
            "Content-Disposition": f"attachment; filename=\"{safe_name}\"; filename*=UTF-8''{encoded_name}",
            "Cache-Control": "no-store",
        }
        try:
            resp = web.StreamResponse(status=200, headers=headers)
            resp.content_type = "application/octet-stream"
            resp.content_length = os.path.getsize(local_path)
            await resp.prepare(request)
            with open(local_path, "rb") as f:
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    await resp.write(chunk)
            await resp.write_eof()
            return resp
        finally:
            if should_delete and os.path.exists(local_path):
                try:
                    os.unlink(local_path)
                except OSError:
                    pass

    # ── Server Backup to U3 (u3backup) ────────────────────────────
    _BACKUP_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,120}$")
    _U3BACKUP_BIN = "/root/.local/bin/u3backup"
    _U3BACKUP_PY = "/usr/bin/python3"
    _U3BACKUP_STATE_DIR = "/root/.local/state/u3backup"
    _U3BACKUP_STATE = f"{_U3BACKUP_STATE_DIR}/state.json"

    def _backup_seed_state(self, data: dict) -> None:
        try:
            os.makedirs(self._U3BACKUP_STATE_DIR, mode=0o700, exist_ok=True)
            tmp_state = f"{self._U3BACKUP_STATE}.seed"
            fd = os.open(tmp_state, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(json.dumps(data, ensure_ascii=False))
            os.replace(tmp_state, self._U3BACKUP_STATE)
        except OSError:
            pass

    def _backup_read_state(self) -> dict:
        if not os.path.isfile(self._U3BACKUP_STATE):
            return {"status": "idle"}
        try:
            with open(self._U3BACKUP_STATE, "r", encoding="utf-8") as f:
                data = json.load(f)
            pid = data.get("pid")
            if data.get("status") == "running" and isinstance(pid, int):
                try:
                    os.kill(pid, 0)
                except OSError:
                    data["status"] = "failed"
                    data["error"] = data.get("error") or "Процесс завершился неожиданно"
            return data
        except Exception as exc:
            return {"status": "idle", "error": str(exc)}

    def _backup_run_json(self, args: list[str], timeout: float = 90.0) -> dict:
        res = subprocess.run(
            [self._U3BACKUP_PY, self._U3BACKUP_BIN, *args, "--json"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if res.returncode != 0:
            err = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
            raise FMError(err, 502)
        return json.loads(res.stdout or "{}")

    async def handle_fm_backup_estimate(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        profile = request.query.get("profile", "full")
        if profile not in ("full", "data"):
            return web.json_response({"error": "Неизвестный профиль"}, status=400)
        return await self._fm_call(self._backup_run_json, ["estimate", "--profile", profile], 90.0)

    async def handle_fm_backup_list(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        return await self._fm_call(self._backup_run_json, ["list"], 45.0)

    async def handle_fm_backup_status(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        st = self._backup_read_state()
        return web.json_response(st)

    async def handle_fm_backup_create(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        cur = self._backup_read_state()
        if cur.get("status") == "running":
            return web.json_response({"error": "Уже выполняется операция бекапа/восстановления"}, status=409)
        try:
            body = await request.json()
        except Exception:
            body = {}
        profile = str(body.get("profile", "full"))
        if profile not in ("full", "data"):
            return web.json_response({"error": "Неизвестный профиль"}, status=400)
        try:
            level = max(1, min(9, int(body.get("level", 3))))
        except (TypeError, ValueError):
            level = 3
        try:
            keep = max(0, min(50, int(body.get("keep", 0))))
        except (TypeError, ValueError):
            keep = 0
        name = re.sub(r"[^A-Za-z0-9_-]", "", str(body.get("name", "")))[:40]
        cmd = [self._U3BACKUP_PY, self._U3BACKUP_BIN, "create", "--profile", profile, "--level", str(level)]
        if keep > 0:
            cmd.extend(["--keep", str(keep)])
        if name:
            cmd.extend(["--name", name])
        if body.get("force"):
            cmd.append("--force")

        proc = subprocess.Popen(
            cmd,
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self._backup_seed_state({
            "status": "running",
            "action": "create",
            "pid": proc.pid,
            "profile": profile,
            "stage": "Запуск...",
            "percent": 0.0,
            "compressed_bytes": 0,
            "estimated_bytes": 0,
        })
        return web.json_response({"ok": True, "pid": proc.pid})

    async def handle_fm_backup_restore(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        cur = self._backup_read_state()
        if cur.get("status") == "running":
            return web.json_response({"error": "Уже выполняется операция бекапа/восстановления"}, status=409)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)
        backup_id = str(body.get("backup_id", "")).strip()
        if not self._BACKUP_ID_RE.match(backup_id):
            return web.json_response({"error": "Некорректный ID бекапа"}, status=400)
        target = str(body.get("target", "")).strip() or f"/root/restore-{backup_id}"
        if "\x00" in target or not target.startswith("/"):
            return web.json_response({"error": "Целевой путь должен быть абсолютным (начинаться с /)"}, status=400)
        target = os.path.normpath(target)
        if target == "/":
            return web.json_response(
                {
                    "error": (
                        "Восстановление поверх '/' запрещено из веб-панели. "
                        f"Укажите отдельную папку или выполните в CLI: u3backup restore {backup_id} --target / --yes"
                    )
                },
                status=403,
            )
        cmd = [self._U3BACKUP_PY, self._U3BACKUP_BIN, "restore", backup_id, "--target", target, "--yes"]
        proc = subprocess.Popen(
            cmd,
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self._backup_seed_state({
            "status": "running",
            "action": "restore",
            "pid": proc.pid,
            "backup_id": backup_id,
            "target": target,
            "stage": "Запуск восстановления...",
            "percent": 0.0,
            "compressed_bytes": 0,
            "estimated_bytes": 0,
        })
        return web.json_response({"ok": True, "pid": proc.pid, "target": target})

    async def handle_fm_backup_prune(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)
        try:
            keep = int(body.get("keep", 0))
        except (TypeError, ValueError):
            return web.json_response({"error": "keep должен быть числом"}, status=400)
        if keep < 1 or keep > 50:
            return web.json_response({"error": "keep должен быть от 1 до 50"}, status=400)
        profile = str(body.get("profile", "all"))
        if profile not in ("full", "data", "all"):
            return web.json_response({"error": "Неизвестный профиль"}, status=400)
        res = await self._fm_call(self._backup_run_json, ["prune", "--keep", str(keep), "--profile", profile], 60.0)
        self.fm._u3_invalidate()
        return res

    async def handle_fm_backup_delete(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)
        backup_id = str(body.get("backup_id", "")).strip()
        if not self._BACKUP_ID_RE.match(backup_id):
            return web.json_response({"error": "Некорректный ID бекапа"}, status=400)
        res = await self._fm_call(self._backup_run_json, ["delete", backup_id], 60.0)
        self.fm._u3_invalidate()
        return res

    async def handle_fm_backup_cancel(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        cur = self._backup_read_state()
        pid = cur.get("pid")
        if cur.get("status") != "running" or not isinstance(pid, int):
            return web.json_response({"ok": True, "message": "Активных операций нет"})
        try:
            cmdline = open(f"/proc/{pid}/cmdline", "rb").read().decode("utf-8", "ignore")
            if "u3backup" not in cmdline:
                return web.json_response({"error": "PID не принадлежит u3backup"}, status=400)
            os.kill(pid, signal.SIGTERM)
            return web.json_response({"ok": True})
        except OSError as exc:
            return web.json_response({"ok": True, "message": str(exc)})

    # ── WebSocket Auth Helper ──────────────────────────────────────
    async def _ws_authenticate(self, ws: web.WebSocketResponse) -> dict | None:
        try:
            msg = await ws.receive(timeout=5.0)
        except Exception:
            await ws.close(code=4001, message=b"Auth timeout")
            return None

        if msg.type != WSMsgType.TEXT:
            await ws.close(code=4002, message=b"Auth message expected")
            return None

        try:
            payload = json.loads(msg.data)
        except Exception:
            await ws.close(code=4002, message=b"Invalid JSON")
            return None

        if payload.get("type") != "auth":
            await ws.close(code=4002, message=b"Auth required")
            return None

        user = self._authenticate_credentials(
            init_data=payload.get("initData", ""),
            session_token=payload.get("sessionToken", ""),
        )
        if not user:
            await ws.send_json({"type": "error", "message": "Unauthorized"})
            await ws.close(code=4003, message=b"Unauthorized")
            return None

        await ws.send_json({"type": "auth_ok", "user": user})
        return user

    # ── Terminal Mode 1: Interactive PTY WebSocket ───────────────────
    async def handle_ws_pty(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=15.0, max_msg_size=64 * 1024)
        await ws.prepare(request)

        user = await self._ws_authenticate(ws)
        if not user:
            return ws

        if self.active_pty_count >= MAX_PTY_SESSIONS:
            await ws.send_json({"type": "error", "message": "Слишком много открытых PTY-сессий"})
            await ws.close(code=4008, message=b"Too many PTY sessions")
            return ws

        self.active_pty_count += 1
        loop = asyncio.get_running_loop()
        master_fd, slave_fd = pty.openpty()
        proc = None
        last_activity = time.time()

        def _preexec():
            os.setsid()
            fcntl.ioctl(slave_fd, termios.TIOCSCTTY, 0)

        try:
            import subprocess
            env = os.environ.copy()
            env["TERM"] = "xterm-256color"
            env["COLORTERM"] = "truecolor"
            env.pop("NO_COLOR", None)
            env.setdefault("LANG", "C.UTF-8")

            proc = subprocess.Popen(
                ["/bin/bash", "-l"],
                cwd="/root",
                env=env,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                preexec_fn=_preexec,
                close_fds=True,
            )
            os.close(slave_fd)
            slave_fd = -1

            os.set_blocking(master_fd, False)
            winsize = struct.pack("HHHH", 28, 96, 0, 0)
            fcntl.ioctl(master_fd, termios.TIOCSWINSZ, winsize)

            output_queue: asyncio.Queue[bytes | None] = asyncio.Queue()

            def _on_pty_readable():
                nonlocal last_activity
                try:
                    chunk = os.read(master_fd, 4096)
                    if chunk:
                        last_activity = time.time()
                        output_queue.put_nowait(chunk)
                    else:
                        output_queue.put_nowait(None)
                except BlockingIOError:
                    pass
                except OSError:
                    output_queue.put_nowait(None)

            loop.add_reader(master_fd, _on_pty_readable)

            async def _pump_output():
                while True:
                    chunk = await output_queue.get()
                    if chunk is None:
                        break
                    await ws.send_json({
                        "type": "output",
                        "data": chunk.decode("utf-8", errors="replace"),
                    })

            async def _idle_watchdog():
                while not ws.closed:
                    await asyncio.sleep(30)
                    if time.time() - last_activity > PTY_IDLE_TIMEOUT_SECONDS:
                        await ws.send_json({"type": "error", "message": "PTY сессия закрыта по неактивности"})
                        await ws.close()
                        break

            pump_task = asyncio.create_task(_pump_output())
            watchdog_task = asyncio.create_task(_idle_watchdog())

            try:
                async for msg in ws:
                    last_activity = time.time()
                    if msg.type == WSMsgType.TEXT:
                        try:
                            data = json.loads(msg.data)
                        except Exception:
                            continue
                        mtype = data.get("type")
                        if mtype == "input":
                            text = str(data.get("data", ""))
                            if text:
                                os.write(master_fd, text.encode("utf-8", errors="ignore"))
                        elif mtype == "resize":
                            cols = max(20, min(300, int(data.get("cols", 80))))
                            rows = max(8, min(120, int(data.get("rows", 24))))
                            fcntl.ioctl(master_fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
                        elif mtype == "ping":
                            await ws.send_json({"type": "pong"})
                    elif msg.type in (WSMsgType.ERROR, WSMsgType.CLOSE):
                        break
            finally:
                pump_task.cancel()
                watchdog_task.cancel()
                try:
                    loop.remove_reader(master_fd)
                except Exception:
                    pass
        finally:
            self.active_pty_count = max(0, self.active_pty_count - 1)
            if slave_fd >= 0:
                try:
                    os.close(slave_fd)
                except OSError:
                    pass
            try:
                os.close(master_fd)
            except OSError:
                pass
            if proc and proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except Exception:
                    pass
                await asyncio.sleep(0.2)
                if proc.poll() is None:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except Exception:
                        pass
            if not ws.closed:
                await ws.close()

        return ws

    # ── Terminal Mode 2: Mobile Command Runner WebSocket ───────────
    async def handle_ws_runner(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=15.0, max_msg_size=64 * 1024)
        await ws.prepare(request)

        user = await self._ws_authenticate(ws)
        if not user:
            return ws

        cwd = "/root"
        await ws.send_json({"type": "ready", "cwd": cwd})

        active_proc: asyncio.subprocess.Process | None = None
        exec_task: asyncio.Task | None = None

        async def _run_command(cmd_text: str, run_cwd: str):
            nonlocal active_proc, cwd
            started = time.time()
            marker = f"__PANEL_CWD_{secrets.token_hex(8)}__"
            wrapped = f"{cmd_text}\n__panel_rc=$?\nprintf '\\n{marker}%s\\n' \"$PWD\"\nexit $__panel_rc"

            try:
                cmd_env = {**os.environ, "TERM": "xterm", "COLORTERM": "truecolor", "LANG": "C.UTF-8"}
                cmd_env.pop("NO_COLOR", None)
                proc = await asyncio.create_subprocess_exec(
                    "/bin/bash", "-c", wrapped,
                    cwd=run_cwd if os.path.isdir(run_cwd) else "/root",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                    start_new_session=True,
                    env=cmd_env,
                )
                active_proc = proc

                pending_tail = ""
                assert proc.stdout is not None
                while True:
                    chunk = await proc.stdout.read(4096)
                    if not chunk:
                        break
                    text = pending_tail + chunk.decode("utf-8", errors="replace")
                    if marker in text:
                        before, after = text.split(marker, 1)
                        if before:
                            await ws.send_json({"type": "output", "data": before})
                        new_cwd = after.strip().splitlines()[0].strip() if after.strip() else ""
                        if new_cwd and os.path.isdir(new_cwd):
                            cwd = new_cwd
                        pending_tail = ""
                    else:
                        # Hold back potential partial marker suffix
                        hold = len(marker) + 128
                        if len(text) > hold:
                            await ws.send_json({"type": "output", "data": text[:-hold]})
                            pending_tail = text[-hold:]
                        else:
                            pending_tail = text

                if pending_tail:
                    if marker in pending_tail:
                        before, after = pending_tail.split(marker, 1)
                        if before:
                            await ws.send_json({"type": "output", "data": before})
                        new_cwd = after.strip().splitlines()[0].strip() if after.strip() else ""
                        if new_cwd and os.path.isdir(new_cwd):
                            cwd = new_cwd
                    else:
                        await ws.send_json({"type": "output", "data": pending_tail})

                rc = await proc.wait()
                await ws.send_json({
                    "type": "done",
                    "code": rc,
                    "cwd": cwd,
                    "duration_ms": int((time.time() - started) * 1000),
                })
            except asyncio.CancelledError:
                raise
            except Exception as e:
                await ws.send_json({"type": "error", "message": str(e)})
                await ws.send_json({"type": "done", "code": -1, "cwd": cwd, "duration_ms": 0})
            finally:
                active_proc = None

        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                try:
                    data = json.loads(msg.data)
                except Exception:
                    continue
                mtype = data.get("type")
                if mtype == "exec":
                    cmd_text = str(data.get("command", "")).strip()
                    if not cmd_text:
                        continue
                    if active_proc is not None and active_proc.returncode is None:
                        await ws.send_json({"type": "error", "message": "Предыдущая команда ещё выполняется"})
                        continue
                    req_cwd = str(data.get("cwd") or cwd)
                    exec_task = asyncio.create_task(_run_command(cmd_text, req_cwd))
                elif mtype == "signal":
                    if active_proc is not None and active_proc.returncode is None:
                        sig_name = data.get("sig", "SIGINT")
                        sig = signal.SIGKILL if sig_name == "SIGKILL" else (
                            signal.SIGTERM if sig_name == "SIGTERM" else signal.SIGINT
                        )
                        try:
                            os.killpg(active_proc.pid, sig)
                        except Exception:
                            pass
                elif mtype == "ping":
                    await ws.send_json({"type": "pong"})
        finally:
            if active_proc is not None and active_proc.returncode is None:
                try:
                    os.killpg(active_proc.pid, signal.SIGKILL)
                except Exception:
                    pass
            if exec_task and not exec_task.done():
                exec_task.cancel()

        return ws

    # ── noVNC Desktop Management & Binary WS Proxy ─────────────────
    def _vnc_port_open(self, timeout: float = 0.35) -> bool:
        # Prefer passive /proc/net/tcp lookup so status polls don't hit Xtigervnc and trigger its blacklist.
        hex_port = f"{VNC_PORT:04X}"
        for proc_path in ("/proc/net/tcp", "/proc/net/tcp6"):
            try:
                with open(proc_path, "r", encoding="utf-8") as f:
                    for line in f.readlines()[1:]:
                        parts = line.split()
                        if len(parts) >= 4 and parts[3] == "0A" and parts[1].endswith(f":{hex_port}"):
                            return True
            except OSError:
                continue
        if os.path.isfile("/proc/net/tcp"):
            return False
        try:
            with socket.create_connection(("127.0.0.1", VNC_PORT), timeout=timeout):
                return True
        except OSError:
            return False

    def _read_pid_file(self, path: str) -> int | None:
        try:
            if not os.path.isfile(path):
                return None
            raw = open(path, "r", encoding="utf-8").read().strip()
            pid = int(raw)
            os.kill(pid, 0)
            return pid
        except Exception:
            return None

    def _pulse_port_open(self, timeout: float = 0.25) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", VNC_PULSE_PORT), timeout=timeout):
                return True
        except OSError:
            return False

    def _normalize_vnc_geometry(self, raw: str | None, default: str = "1280x720") -> str:
        geom = str(raw or default or "1280x720").strip().lower()
        m = re.match(r"^(\d{3,4})x(\d{3,4})$", geom)
        if not m:
            return default if re.match(r"^\d{3,4}x\d{3,4}$", str(default or "")) else "1280x720"
        w = max(640, min(1920, int(m.group(1))))
        h = max(480, min(1920, int(m.group(2))))
        w -= w % 2
        h -= h % 2
        return f"{w}x{h}"

    def _detect_vnc_geometry(self) -> str:
        if not self._vnc_port_open() or not shutil.which("xrandr"):
            return self.vnc_geometry
        try:
            out = subprocess.check_output(
                ["xrandr"],
                env={**os.environ, "DISPLAY": VNC_DISPLAY},
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=2,
            )
            m = re.search(r"current\s+(\d+)\s*x\s*(\d+)", out)
            if m:
                return f"{m.group(1)}x{m.group(2)}"
        except Exception:
            pass
        return self.vnc_geometry

    def _resize_vnc_sync(self, geom: str) -> tuple[bool, str]:
        if not self._vnc_port_open() or not shutil.which("xrandr"):
            return False, "VNC не запущен или xrandr не найден"
        m = re.match(r"^(\d+)x(\d+)$", geom)
        if not m:
            return False, f"Некорректное разрешение: {geom}"
        w, h = int(m.group(1)), int(m.group(2))
        env = {**os.environ, "DISPLAY": VNC_DISPLAY}
        try:
            # First try built-in mode list directly
            r = subprocess.run(["xrandr", "-s", f"{w}x{h}"], env=env, capture_output=True, text=True, timeout=4)
            if r.returncode == 0:
                self.vnc_geometry = f"{w}x{h}"
                return True, self._detect_vnc_geometry()

            # Mode not listed yet (e.g., portrait 720x1640 / 640x1456): add a clean CVT-style modeline
            out_info = subprocess.check_output(["xrandr"], env=env, text=True, stderr=subprocess.DEVNULL, timeout=3)
            out_m = re.search(r"^(\S+)\s+connected", out_info, re.MULTILINE)
            output_name = out_m.group(1) if out_m else "VNC-0"
            mode_name = f"{w}x{h}"
            if not re.search(rf"^\s+{re.escape(mode_name)}\s+", out_info, re.MULTILINE):
                htotal = w + 160
                vtotal = h + 40
                pclk = (htotal * vtotal * 60.0) / 1_000_000.0
                subprocess.run(
                    [
                        "xrandr", "--newmode", mode_name,
                        f"{pclk:.2f}",
                        str(w), str(w + 48), str(w + 80), str(htotal),
                        str(h), str(h + 3), str(h + 13), str(vtotal),
                        "+hsync", "-vsync",
                    ],
                    env=env, capture_output=True, text=True, timeout=4,
                )
                subprocess.run(
                    ["xrandr", "--addmode", output_name, mode_name],
                    env=env, capture_output=True, text=True, timeout=4,
                )
            r2 = subprocess.run(
                ["xrandr", "--output", output_name, "--mode", mode_name],
                env=env, capture_output=True, text=True, timeout=4,
            )
            if r2.returncode == 0:
                self.vnc_geometry = f"{w}x{h}"
                return True, self._detect_vnc_geometry()
            return False, (r2.stderr or r.stderr or "xrandr failed").strip()
        except Exception as e:
            return False, str(e)

    def _vnc_status_dict(self) -> dict:
        vnc_bin = shutil.which("Xtigervnc")
        xfce_bin = shutil.which("startxfce4")
        pa_bin = shutil.which("pulseaudio")
        parec_bin = shutil.which("parec")
        ffmpeg_bin = shutil.which("ffmpeg")
        pid = self._read_pid_file(VNC_PID_FILE)
        running = self._vnc_port_open()
        cur_geom = self._detect_vnc_geometry() if running else self.vnc_geometry
        return {
            "ok": True,
            "installed": bool(vnc_bin and xfce_bin),
            "running": running,
            "vncPid": pid if running else None,
            "display": VNC_DISPLAY,
            "port": VNC_PORT,
            "geometry": cur_geom,
            "audioAvailable": bool(pa_bin and parec_bin),
            "audioMp3Available": bool(pa_bin and parec_bin and ffmpeg_bin),
            "audioRunning": self._pulse_port_open(),
        }

    def _stop_vnc_sync(self):
        for pf in (VNC_XFCE_PID_FILE, VNC_PULSE_PID_FILE, VNC_DBUS_PID_FILE, VNC_PID_FILE):
            pid = self._read_pid_file(pf)
            if pid:
                try:
                    os.killpg(pid, signal.SIGTERM)
                except Exception:
                    try:
                        os.kill(pid, signal.SIGTERM)
                    except Exception:
                        pass
        for _ in range(10):
            if not self._vnc_port_open(0.15) and not self._pulse_port_open(0.15):
                break
            time.sleep(0.15)
        for pf in (VNC_XFCE_PID_FILE, VNC_PULSE_PID_FILE, VNC_DBUS_PID_FILE, VNC_PID_FILE):
            pid = self._read_pid_file(pf)
            if pid:
                try:
                    os.killpg(pid, signal.SIGKILL)
                except Exception:
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except Exception:
                        pass
            try:
                if os.path.exists(pf):
                    os.unlink(pf)
            except Exception:
                pass
        # Clean stale X lock files for :1 if not running
        if not self._vnc_port_open(0.15):
            for lock in ("/tmp/.X1-lock", "/tmp/.X11-unix/X1"):
                try:
                    if os.path.exists(lock):
                        os.unlink(lock)
                except Exception:
                    pass

    async def handle_vnc_status(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        return web.json_response(self._vnc_status_dict())

    def _detect_effective_threads(self) -> str:
        """Read actual cgroup CPU quota (instead of host /proc/cpuinfo 160 threads) for llvmpipe/OMP."""
        try:
            with open("/sys/fs/cgroup/cpu.max", "r", encoding="utf-8") as f:
                parts = f.read().strip().split()
            if len(parts) >= 2 and parts[0] != "max":
                quota, period = int(parts[0]), int(parts[1])
                if quota > 0 and period > 0:
                    return str(max(1, min(16, (quota + period - 1) // period)))
        except Exception:
            pass
        return str(max(1, min(8, os.cpu_count() or 2)))

    async def handle_vnc_start(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        if not shutil.which("Xtigervnc") or not shutil.which("startxfce4"):
            return web.json_response({"error": "Xtigervnc или xfce4 не установлены"}, status=503)
        try:
            body = await request.json()
        except Exception:
            body = {}
        geom = self._normalize_vnc_geometry(body.get("geometry"), self.vnc_geometry or "1280x720")

        if self._vnc_port_open() and geom == self._detect_vnc_geometry():
            self.vnc_geometry = geom
            return web.json_response(self._vnc_status_dict())

        # Stop previous instance if geometry changed or stale
        await asyncio.to_thread(self._stop_vnc_sync)
        self.vnc_geometry = geom
        os.makedirs(os.path.dirname(VNC_LOG_FILE), exist_ok=True)
        log_f = open(VNC_LOG_FILE, "a", encoding="utf-8")
        eff_threads = self._detect_effective_threads()
        thread_env = {
            "LP_NUM_THREADS": eff_threads,
            "OMP_NUM_THREADS": eff_threads,
            "OPENBLAS_NUM_THREADS": eff_threads,
            "NUMEXPR_NUM_THREADS": eff_threads,
        }

        vnc_proc = subprocess.Popen(
            [
                "Xtigervnc", VNC_DISPLAY,
                "-localhost", "yes",
                "-rfbport", str(VNC_PORT),
                "-SecurityTypes", "None",
                "-geometry", geom,
                "-depth", "24",
                "-AlwaysShared",
                "-AcceptKeyEvents", "on",
                "-AcceptPointerEvents", "on",
                "-AcceptSetDesktopSize", "on",
                "-UseBlacklist=0",
                "-nolisten", "tcp",
            ],
            env={**os.environ, **thread_env},
            stdout=log_f, stderr=log_f,
            start_new_session=True,
        )
        with open(VNC_PID_FILE, "w", encoding="utf-8") as f:
            f.write(str(vnc_proc.pid))

        # Wait up to 6s for Xtigervnc RFB port 5900
        ready = False
        for _ in range(30):
            if vnc_proc.poll() is not None:
                break
            if self._vnc_port_open(0.2):
                ready = True
                break
            await asyncio.sleep(0.2)
        if not ready:
            return web.json_response({"error": "Не удалось запустить Xtigervnc. Проверьте logs/vnc.log"}, status=500)

        # Start a local TCP-loopback D-Bus daemon (proot blocks SCM_CREDENTIALS on Unix sockets)
        dbus_addr = ""
        if shutil.which("dbus-daemon"):
            with open(VNC_DBUS_CONF_FILE, "w", encoding="utf-8") as cf:
                cf.write(VNC_DBUS_CONF)
            dbus_proc = subprocess.Popen(
                ["dbus-daemon", f"--config-file={VNC_DBUS_CONF_FILE}", "--print-address=1", "--nofork"],
                stdout=subprocess.PIPE, stderr=log_f, text=True,
                start_new_session=True,
            )
            with open(VNC_DBUS_PID_FILE, "w", encoding="utf-8") as f:
                f.write(str(dbus_proc.pid))
            try:
                line = await asyncio.wait_for(asyncio.to_thread(dbus_proc.stdout.readline), timeout=3.0)
                dbus_addr = line.strip()
            except Exception:
                dbus_addr = ""

        # Start a local TCP-loopback PulseAudio daemon with virtual null-sink (proot blocks Unix SCM_CREDENTIALS)
        pulse_addr = ""
        os.makedirs("/tmp/xdg-vnc", mode=0o700, exist_ok=True)
        if shutil.which("pulseaudio"):
            with open(VNC_PULSE_CONF_FILE, "w", encoding="utf-8") as pcf:
                pcf.write(VNC_PULSE_CONF)
            pa_env = {
                **os.environ,
                "HOME": "/root",
                "XDG_RUNTIME_DIR": "/tmp/xdg-vnc",
                "PULSE_SERVER": f"tcp:127.0.0.1:{VNC_PULSE_PORT}",
            }
            if dbus_addr:
                pa_env["DBUS_SESSION_BUS_ADDRESS"] = dbus_addr
            pa_proc = subprocess.Popen(
                [
                    "pulseaudio",
                    "--system=false",
                    "--disallow-exit",
                    "--exit-idle-time=-1",
                    "--disable-shm",
                    "--no-cpu-limit",
                    "-n",
                    "-F", VNC_PULSE_CONF_FILE,
                    "--daemonize=no",
                ],
                env=pa_env,
                stdout=log_f, stderr=log_f,
                start_new_session=True,
            )
            with open(VNC_PULSE_PID_FILE, "w", encoding="utf-8") as f:
                f.write(str(pa_proc.pid))
            for _ in range(20):
                if pa_proc.poll() is not None:
                    break
                if self._pulse_port_open(0.15):
                    pulse_addr = f"tcp:127.0.0.1:{VNC_PULSE_PORT}"
                    break
                await asyncio.sleep(0.15)

        # Start XFCE4 desktop session connected to the TCP D-Bus session and PulseAudio null-sink
        env = {
            **os.environ,
            **thread_env,
            "DISPLAY": VNC_DISPLAY,
            "HOME": "/root",
            "XDG_RUNTIME_DIR": "/tmp/xdg-vnc",
            "LANG": "ru_RU.UTF-8",
            "LC_ALL": "ru_RU.UTF-8",
            "LANGUAGE": "ru:en",
            "NO_AT_BRIDGE": "1",
        }
        if dbus_addr:
            env["DBUS_SESSION_BUS_ADDRESS"] = dbus_addr
        if pulse_addr:
            env["PULSE_SERVER"] = pulse_addr
        xfce_proc = subprocess.Popen(
            ["startxfce4"],
            env=env,
            stdout=log_f, stderr=log_f,
            start_new_session=True,
        )
        with open(VNC_XFCE_PID_FILE, "w", encoding="utf-8") as f:
            f.write(str(xfce_proc.pid))

        await asyncio.sleep(0.4)
        return web.json_response(self._vnc_status_dict())

    async def handle_vnc_resize(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        geom = self._normalize_vnc_geometry(body.get("geometry"), self.vnc_geometry or "1280x720")
        if not self._vnc_port_open():
            self.vnc_geometry = geom
            return web.json_response(self._vnc_status_dict())
        ok, info = await asyncio.to_thread(self._resize_vnc_sync, geom)
        if not ok:
            return web.json_response({"ok": False, "error": info}, status=500)
        return web.json_response(self._vnc_status_dict())

    async def handle_vnc_stop(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        await asyncio.to_thread(self._stop_vnc_sync)
        return web.json_response(self._vnc_status_dict())

    async def handle_vnc_ticket(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        now = time.time()
        self.vnc_tickets = {k: v for k, v in self.vnc_tickets.items() if v > now}
        ticket = secrets.token_urlsafe(24)
        self.vnc_tickets[ticket] = now + VNC_TICKET_TTL_SECONDS
        return web.json_response({"ok": True, "ticket": ticket, "expiresIn": VNC_TICKET_TTL_SECONDS})

    async def handle_vnc_audio_ticket(self, request: web.Request) -> web.Response:
        self._authenticate_request(request)
        now = time.time()
        self.vnc_tickets = {k: v for k, v in self.vnc_tickets.items() if v > now}
        ticket = secrets.token_urlsafe(24)
        self.vnc_tickets[ticket] = now + VNC_TICKET_TTL_SECONDS
        return web.json_response({"ok": True, "ticket": ticket, "expiresIn": VNC_TICKET_TTL_SECONDS})

    async def handle_ws_audio(self, request: web.Request) -> web.WebSocketResponse:
        ticket = request.query.get("ticket", "").strip()
        exp = self.vnc_tickets.pop(ticket, None)
        if not ticket or not exp or exp < time.time():
            return web.json_response({"error": "Invalid or expired audio ticket"}, status=401)
        if not self._pulse_port_open(0.4):
            return web.json_response({"error": "PulseAudio is not running; restart XFCE4"}, status=503)
        if not shutil.which("parec"):
            return web.json_response({"error": "parec is not installed"}, status=503)

        codec = request.query.get("codec", "mp3").strip().lower()
        if codec not in ("mp3", "pcm"):
            codec = "mp3"
        if codec == "mp3" and not shutil.which("ffmpeg"):
            codec = "pcm"

        ws = web.WebSocketResponse(heartbeat=20.0, max_msg_size=1024 * 1024)
        await ws.prepare(request)

        pa_env = {
            **os.environ,
            "HOME": "/root",
            "XDG_RUNTIME_DIR": "/tmp/xdg-vnc",
            "PULSE_SERVER": f"tcp:127.0.0.1:{VNC_PULSE_PORT}",
        }

        parec_proc = None
        ffmpeg_proc = None
        try:
            if codec == "pcm":
                # 24 kHz mono s16le (48 kB/s = 384 kbps), low latency
                parec_proc = await asyncio.create_subprocess_exec(
                    "parec",
                    "--format=s16le",
                    "--rate=24000",
                    "--channels=1",
                    "--latency-msec=40",
                    "-d", f"{VNC_PULSE_SINK}.monitor",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=pa_env,
                )
                stream_reader = parec_proc.stdout
                chunk_size = 1920  # 40 ms
                await ws.send_json({"type": "meta", "codec": "pcm", "sampleRate": 24000, "channels": 1})
            else:
                # 44.1 kHz mono MP3 64 kbps via parec -> ffmpeg pipe
                parec_proc = await asyncio.create_subprocess_exec(
                    "parec",
                    "--format=s16le",
                    "--rate=44100",
                    "--channels=1",
                    "--latency-msec=40",
                    "-d", f"{VNC_PULSE_SINK}.monitor",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=pa_env,
                )
                ffmpeg_proc = await asyncio.create_subprocess_exec(
                    "ffmpeg",
                    "-loglevel", "error",
                    "-fflags", "nobuffer",
                    "-flags", "low_delay",
                    "-probesize", "32",
                    "-analyzeduration", "0",
                    "-f", "s16le",
                    "-ar", "44100",
                    "-ch_layout", "mono",
                    "-i", "pipe:0",
                    "-codec:a", "libmp3lame",
                    "-b:a", "64k",
                    "-reservoir", "0",
                    "-write_xing", "0",
                    "-id3v2_version", "0",
                    "-flush_packets", "1",
                    "-f", "mp3",
                    "pipe:1",
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                stream_reader = ffmpeg_proc.stdout
                await ws.send_json({"type": "meta", "codec": "mp3", "mime": "audio/mpeg", "sampleRate": 44100, "channels": 1})

                async def _pump_parec_to_ffmpeg():
                    try:
                        while not ws.closed and parec_proc.stdout and ffmpeg_proc.stdin:
                            data = await parec_proc.stdout.read(3528)  # 40 ms @ 44.1 kHz s16le mono
                            if not data:
                                break
                            ffmpeg_proc.stdin.write(data)
                            await ffmpeg_proc.stdin.drain()
                    except Exception:
                        pass
                    finally:
                        try:
                            if ffmpeg_proc.stdin:
                                ffmpeg_proc.stdin.close()
                        except Exception:
                            pass

                pump_task = asyncio.create_task(_pump_parec_to_ffmpeg())
                chunk_size = 1024

            async def _stream_to_ws():
                try:
                    while not ws.closed and stream_reader:
                        data = await stream_reader.read(chunk_size)
                        if not data:
                            break
                        await ws.send_bytes(data)
                except Exception:
                    pass
                finally:
                    if not ws.closed:
                        await ws.close()

            async def _read_ws_close():
                try:
                    async for msg in ws:
                        if msg.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
                            break
                except Exception:
                    pass

            t1 = asyncio.create_task(_stream_to_ws())
            t2 = asyncio.create_task(_read_ws_close())
            done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
        finally:
            if codec == "mp3" and "pump_task" in locals():
                pump_task.cancel()
            for proc in (ffmpeg_proc, parec_proc):
                if proc and proc.returncode is None:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
            for proc in (ffmpeg_proc, parec_proc):
                if proc and proc.returncode is None:
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=1.5)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
            if not ws.closed:
                await ws.close()
        return ws

    async def handle_ws_vnc(self, request: web.Request) -> web.WebSocketResponse:
        ticket = request.query.get("ticket", "").strip()
        exp = self.vnc_tickets.pop(ticket, None)
        if not ticket or not exp or exp < time.time():
            return web.json_response({"error": "Invalid or expired VNC ticket"}, status=401)
        if not self._vnc_port_open(0.4):
            return web.json_response({"error": "VNC server is not running"}, status=503)

        ws = web.WebSocketResponse(heartbeat=20.0, max_msg_size=4 * 1024 * 1024, protocols=("binary",))
        await ws.prepare(request)

        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", VNC_PORT)
        except Exception as exc:
            await ws.close(code=1011, message=str(exc).encode("utf-8", "ignore")[:120])
            return ws

        async def _tcp_to_ws():
            try:
                while not ws.closed:
                    data = await reader.read(65536)
                    if not data:
                        break
                    await ws.send_bytes(data)
            except Exception:
                pass
            finally:
                if not ws.closed:
                    await ws.close()

        async def _ws_to_tcp():
            try:
                async for msg in ws:
                    if msg.type == WSMsgType.BINARY:
                        writer.write(msg.data)
                        await writer.drain()
                    elif msg.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
                        break
            except Exception:
                pass

        t1 = asyncio.create_task(_tcp_to_ws())
        t2 = asyncio.create_task(_ws_to_tcp())
        try:
            done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass
            if not ws.closed:
                await ws.close()
        return ws

    async def _on_response_prepare(self, request: web.Request, response: web.StreamResponse):
        if request.path.endswith(("/static/app.js", "/static/styles.css")):
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
        elif "/api/" in request.path and "/api/ws/" not in request.path and not response.prepared:
            response.headers.setdefault("Cache-Control", "no-store, no-cache, must-revalidate")

    @web.middleware
    async def _cors_middleware(self, request: web.Request, handler):
        cors_headers = {
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "GET, POST, PUT, PATCH, DELETE, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type, Authorization, X-Panel-Session, X-Telegram-Init-Data",
            "Access-Control-Max-Age": "600",
        }
        if request.method == "OPTIONS":
            return web.Response(status=204, headers=cors_headers)
        try:
            resp = await handler(request)
        except web.HTTPException as ex:
            for k, v in cors_headers.items():
                ex.headers.setdefault(k, v)
            raise
        if not resp.prepared:
            for k, v in cors_headers.items():
                resp.headers.setdefault(k, v)
        return resp

    def build_aiohttp_app(self) -> web.Application:
        p = PANEL_PREFIX
        app = web.Application(client_max_size=256 * 1024, middlewares=[self._cors_middleware])
        app.on_response_prepare.append(self._on_response_prepare)
        app.router.add_get(p, self.handle_redirect_slash)
        app.router.add_get(f"{p}/", self.handle_index)
        app.router.add_static(f"{p}/static/", STATIC_DIR, show_index=False)

        app.router.add_get(f"{p}/api/ping", self.handle_ping)
        app.router.add_post(f"{p}/api/auth/kb", self.handle_auth_kb)
        app.router.add_post(f"{p}/api/auth/ssh/challenge", self.handle_auth_ssh_challenge)
        app.router.add_post(f"{p}/api/auth/ssh/verify", self.handle_auth_ssh_verify)
        app.router.add_get(f"{p}/api/me", self.handle_me)
        app.router.add_put(f"{p}/api/prefs/pty-keys", self.handle_save_pty_keys)
        app.router.add_put(f"{p}/api/prefs/disk-limits", self.handle_save_disk_limits)
        app.router.add_get(f"{p}/api/metrics", self.handle_metrics)

        app.router.add_get(f"{p}/api/snippets", self.handle_snippets_list)
        app.router.add_post(f"{p}/api/snippets", self.handle_snippets_create)
        app.router.add_put(f"{p}/api/snippets/{{id}}", self.handle_snippets_update)
        app.router.add_delete(f"{p}/api/snippets/{{id}}", self.handle_snippets_delete)

        app.router.add_get(f"{p}/api/bot/status", self.handle_bot_status)
        app.router.add_get(f"{p}/api/bot/logs", self.handle_bot_logs)
        app.router.add_put(f"{p}/api/bot/tasks/{{task_id}}", self.handle_bot_update_task)
        app.router.add_delete(f"{p}/api/bot/tasks/{{task_id}}", self.handle_bot_delete_task)
        app.router.add_post(f"{p}/api/bot/restart", self.handle_bot_restart)

        app.router.add_get(f"{p}/api/fm/list", self.handle_fm_list)
        app.router.add_get(f"{p}/api/fm/usage", self.handle_fm_usage)
        app.router.add_get(f"{p}/api/fm/info", self.handle_fm_info)
        app.router.add_get(f"{p}/api/fm/disk-map", self.handle_fm_disk_map)
        app.router.add_get(f"{p}/api/fm/read", self.handle_fm_read)
        app.router.add_post(f"{p}/api/fm/write", self.handle_fm_write)
        app.router.add_post(f"{p}/api/fm/mkdir", self.handle_fm_mkdir)
        app.router.add_post(f"{p}/api/fm/touch", self.handle_fm_touch)
        app.router.add_post(f"{p}/api/fm/rename", self.handle_fm_rename)
        app.router.add_post(f"{p}/api/fm/delete", self.handle_fm_delete)
        app.router.add_post(f"{p}/api/fm/transfer", self.handle_fm_transfer)
        app.router.add_post(f"{p}/api/fm/archive/create", self.handle_fm_archive_create)
        app.router.add_post(f"{p}/api/fm/archive/extract", self.handle_fm_archive_extract)
        app.router.add_post(f"{p}/api/fm/upload/init", self.handle_fm_upload_init)
        app.router.add_post(f"{p}/api/fm/upload/chunk", self.handle_fm_upload_chunk)
        app.router.add_post(f"{p}/api/fm/upload/finish", self.handle_fm_upload_finish)
        app.router.add_post(f"{p}/api/fm/upload/abort", self.handle_fm_upload_abort)
        app.router.add_post(f"{p}/api/fm/download-token", self.handle_fm_download_token)
        app.router.add_get(f"{p}/api/fm/download", self.handle_fm_download)
        app.router.add_get(f"{p}/api/fm/backup/estimate", self.handle_fm_backup_estimate)
        app.router.add_get(f"{p}/api/fm/backup/list", self.handle_fm_backup_list)
        app.router.add_get(f"{p}/api/fm/backup/status", self.handle_fm_backup_status)
        app.router.add_post(f"{p}/api/fm/backup/create", self.handle_fm_backup_create)
        app.router.add_post(f"{p}/api/fm/backup/restore", self.handle_fm_backup_restore)
        app.router.add_post(f"{p}/api/fm/backup/prune", self.handle_fm_backup_prune)
        app.router.add_post(f"{p}/api/fm/backup/delete", self.handle_fm_backup_delete)
        app.router.add_post(f"{p}/api/fm/backup/cancel", self.handle_fm_backup_cancel)

        app.router.add_get(f"{p}/api/vnc/status", self.handle_vnc_status)
        app.router.add_post(f"{p}/api/vnc/start", self.handle_vnc_start)
        app.router.add_post(f"{p}/api/vnc/resize", self.handle_vnc_resize)
        app.router.add_post(f"{p}/api/vnc/stop", self.handle_vnc_stop)
        app.router.add_post(f"{p}/api/vnc/ticket", self.handle_vnc_ticket)
        app.router.add_post(f"{p}/api/vnc/audio-ticket", self.handle_vnc_audio_ticket)

        app.router.add_get(f"{p}/api/ws/pty", self.handle_ws_pty)
        app.router.add_get(f"{p}/api/ws/runner", self.handle_ws_runner)
        app.router.add_get(f"{p}/api/ws/vnc", self.handle_ws_vnc)
        app.router.add_get(f"{p}/api/ws/audio", self.handle_ws_audio)
        return app


def start_panel_server_thread(
    bot_token: str,
    admin_ids: set[int],
    bot_hooks: dict | None = None,
    host: str = "127.0.0.1",
    port: int = 8765,
) -> threading.Thread:
    """Start the Mini App aiohttp server on a dedicated background daemon thread."""

    def _runner():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        panel = PanelApp(bot_token=bot_token, admin_ids=admin_ids, bot_hooks=bot_hooks)
        app = panel.build_aiohttp_app()

        async def _serve():
            runner = web.AppRunner(app, access_log=None)
            await runner.setup()
            site = web.TCPSite(runner, host=host, port=port, reuse_address=True)
            await site.start()
            print(f"[MiniApp] Панель управления запущена на http://{host}:{port}{PANEL_PREFIX}/")
            while True:
                get_quicktunnel_url(timeout=1.5)
                await asyncio.sleep(30)

        try:
            loop.run_until_complete(_serve())
        except Exception as e:
            print(f"[MiniApp] Ошибка веб-сервера панели: {e}")

    thread = threading.Thread(target=_runner, name="miniapp-panel-server", daemon=True)
    thread.start()
    return thread

import os
import io
import re
import time
import json
import uuid
import math
import random
import secrets
import hmac
import base64
import shutil
import asyncio
import threading
import signal
from datetime import datetime
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from typing import List, Optional, Dict, Set, Tuple

import qrcode
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from telethon import TelegramClient, events, Button
from telethon.errors import SessionPasswordNeededError
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

try:
    import psutil
except ImportError:
    psutil = None

try:
    from telethon.tl.functions.messages import GetForumTopicsRequest as MessagesGetForumTopicsRequest
except ImportError:
    MessagesGetForumTopicsRequest = None

try:
    from telethon.tl.functions.channels import GetForumTopicsRequest as ChannelsGetForumTopicsRequest
except ImportError:
    ChannelsGetForumTopicsRequest = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TENANTS_DIR = os.path.join(BASE_DIR, "tenants")
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
LICENSES_PATH = os.path.join(BASE_DIR, "licenses.json")

LEGACY_SESSIONS_DIR = os.path.join(BASE_DIR, "sessions")
LEGACY_SESSION = os.path.join(BASE_DIR, "telegram_session.session")
LEGACY_LAST_MSGS = os.path.join(BASE_DIR, "last_messages.json")
LEGACY_AUTORESPONDER = os.path.join(BASE_DIR, "autoresponder.json")
LEGACY_TASKS_STATE = os.path.join(BASE_DIR, "tasks_state.json")
LEGACY_FEATURES = os.path.join(BASE_DIR, "bot_features.json")
LEGACY_ADMIN_BOT_SESSION = os.path.join(BASE_DIR, "admin_bot_session.session")

os.makedirs(TENANTS_DIR, exist_ok=True)

DEFAULT_API_ID = int(os.environ.get("FXT_API_ID", "2040"))
DEFAULT_API_HASH = os.environ.get("FXT_API_HASH", "b18441a1ff607e10a989891a5462e627")

# Режим "только Telegram-бот" для Termux (без FastAPI и обязательного секрета)
BOT_ONLY = os.environ.get("FXT_BOT_ONLY", "").strip().lower() in ("1", "true", "yes")
API_SECRET = os.environ.get("FXT_API_SECRET", "").strip()
if not BOT_ONLY and (not API_SECRET or len(API_SECRET) < 32):
    raise RuntimeError(
        "❌ FXT_API_SECRET не задан или короче 32 символов!\n"
        "Установите переменную окружения или запустите с FXT_BOT_ONLY=1 для режима только бота."
    )

HIDDEN_PHONES = {"+447553071514"}

DEFAULT_OWNER_BOT_TOKEN = os.environ.get("FXT_BOT_TOKEN", os.environ.get("FXT_ADMIN_BOT_TOKEN", "")).strip()
OWNER_ADMIN_IDS: Set[int] = {8773453751}
DEFAULT_OWNER_LICENSE_KEY = ""

BOT_START_TIME = time.time()

INTERVAL_OPTIONS = [
    "Каждый час в 00 минут",
    "2 минуты",
    "5 минут",
    "10 минут",
    "15 минут",
    "20 минут",
    "30 минут",
    "40 минут",
    "50 минут",
    "Час",
    "Два часа",
    "Три часа",
]

DEFAULT_FEATURES_TEMPLATE = {
    "quiet_hours": {"enabled": False, "start": 23, "end": 8},
    "radar": {"enabled": False, "keywords": []},
    "reply_notify": {"enabled": True},
    "warmup": {"enabled": False, "interval_min": 45},
    "snippets": [
        {"name": "Актуально", "text": "Здравствуйте! Да, предложение актуально. Напишите, что именно интересует."},
        {"name": "Условия", "text": "Привет! Подробности и условия могу скинуть сюда, подскажите ваш бюджет."},
    ],
}

if os.path.exists(CONFIG_PATH):
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
            if cfg.get("api_id"):
                DEFAULT_API_ID = int(cfg["api_id"])
            if cfg.get("api_hash"):
                DEFAULT_API_HASH = str(cfg["api_hash"])
            if cfg.get("bot_token") and not DEFAULT_OWNER_BOT_TOKEN:
                DEFAULT_OWNER_BOT_TOKEN = str(cfg["bot_token"]).strip()
            if cfg.get("owner_license_key"):
                DEFAULT_OWNER_LICENSE_KEY = str(cfg["owner_license_key"]).strip().upper()
            if cfg.get("admin_id"):
                OWNER_ADMIN_IDS.add(int(cfg["admin_id"]))
            if isinstance(cfg.get("admin_ids"), list):
                for aid in cfg["admin_ids"]:
                    OWNER_ADMIN_IDS.add(int(aid))
    except Exception:
        pass

if os.environ.get("FXT_API_ID"):
    DEFAULT_API_ID = int(os.environ["FXT_API_ID"])
if os.environ.get("FXT_API_HASH"):
    DEFAULT_API_HASH = os.environ["FXT_API_HASH"]


def esc_html(text: str) -> str:
    return str(text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def load_json(path: str, default):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return json.loads(json.dumps(default))


def save_json(path: str, data):
    os.makedirs(os.path.dirname(path) or BASE_DIR, exist_ok=True)
    tmp_path = f"{path}.{uuid.uuid4().hex}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, ensure_ascii=False, indent=4)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    finally:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass


def generate_license_key() -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    parts = ["".join(secrets.choice(alphabet) for _ in range(4)) for _ in range(3)]
    return f"FXT-{parts[0]}-{parts[1]}-{parts[2]}"


def generate_master_key() -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    parts = ["".join(secrets.choice(alphabet) for _ in range(5)) for _ in range(4)]
    return f"FXT-M-{parts[0]}-{parts[1]}-{parts[2]}-{parts[3]}"


SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def validate_session_id(session_id: str) -> str:
    sid = str(session_id or "").strip()
    if not SESSION_ID_RE.fullmatch(sid):
        raise HTTPException(status_code=400, detail="Некорректный идентификатор сессии.")
    return sid


_FAILED_LICENSE_ATTEMPTS: Dict[str, deque] = defaultdict(deque)
RATE_LIMIT_MAX_FAILS = 10
RATE_LIMIT_WINDOW_SEC = 600


def get_client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()
    real = request.headers.get("x-real-ip")
    if real:
        return real.strip()
    return request.client.host if request.client else "unknown"


def is_ip_rate_limited(ip: str) -> bool:
    now = time.time()
    q = _FAILED_LICENSE_ATTEMPTS[ip]
    while q and now - q[0] > RATE_LIMIT_WINDOW_SEC:
        q.popleft()
    if not q:
        _FAILED_LICENSE_ATTEMPTS.pop(ip, None)
        return False
    return len(q) >= RATE_LIMIT_MAX_FAILS


def record_failed_license_attempt(ip: str):
    now = time.time()
    q = _FAILED_LICENSE_ATTEMPTS[ip]
    while q and now - q[0] > RATE_LIMIT_WINDOW_SEC:
        q.popleft()
    q.append(now)


def clear_failed_license_attempts(ip: str):
    _FAILED_LICENSE_ATTEMPTS.pop(ip, None)


def mask_token(token: str) -> str:
    token = str(token or "").strip()
    if len(token) <= 12:
        return "*" * len(token)
    return f"{token[:8]}...{token[-4:]}"


def format_ts(ts: Optional[float]) -> str:
    if not ts:
        return "—"
    return datetime.fromtimestamp(ts).strftime("%d.%m.%Y %H:%M")


def format_remaining_license(lic: dict) -> str:
    if lic.get("blocked"):
        return "Заблокирован"
    exp = lic.get("expires_at")
    dur = lic.get("duration_days")
    if not lic.get("activated_at") and not lic.get("is_owner"):
        return "Не активирован (Навсегда)" if not dur else f"Не активирован ({dur} дн.)"
    if exp is None:
        return "♾ Навсегда"
    rem = int(exp - time.time())
    if rem <= 0:
        return "⌛ Истёк"
    days, r = divmod(rem, 86400)
    hours, r = divmod(r, 3600)
    mins = r // 60
    if days > 0:
        return f"{days} дн. {hours} ч."
    if hours > 0:
        return f"{hours} ч. {mins} мин."
    return f"{max(1, mins)} мин."


def make_qr_base64(url: str) -> str:
    qr = qrcode.QRCode(version=1, box_size=8, border=2)
    qr.add_data(url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("utf-8")


def resolve_spintax(text: str) -> str:
    pattern = re.compile(r"\{([^{}]+)\}")
    for _ in range(10):
        new_text, count = pattern.subn(
            lambda m: random.choice([x for x in m.group(1).split("|") if x] or [""]),
            text,
        )
        if count == 0:
            return new_text
        text = new_text
    return text


def prepare_message_text(raw_text: str, formatting: str = "html") -> str:
    text = resolve_spintax(raw_text)
    if formatting.lower() == "html":
        text = re.sub(r"\|\|(.+?)\|\|", r"<tg-spoiler>\1</tg-spoiler>", text, flags=re.DOTALL)
    return text


def build_trigger(interval_str: str):
    low = (interval_str or "").strip().lower()
    m = re.match(r"^каждый час в (\d{1,2})\s*минут", low)
    if m:
        return CronTrigger(minute=int(m.group(1)) % 60)
    if "два часа" in low:
        return IntervalTrigger(hours=2)
    if "три часа" in low:
        return IntervalTrigger(hours=3)
    if "час" in low:
        return IntervalTrigger(hours=1)
    if "минут" in low:
        digits = "".join(filter(str.isdigit, low))
        return IntervalTrigger(minutes=max(1, int(digits)) if digits else 5)
    return CronTrigger(minute=0)


def parse_target(raw_link: str):
    raw_link = str(raw_link).strip()
    reply_to = None
    if "web.telegram.org" in raw_link and "/#" in raw_link:
        tail = raw_link.split("/#", 1)[-1]
        m = re.search(r"[?&]p=([^&]+)", tail)
        if m:
            raw_link = m.group(1)
        elif tail.startswith("@"):
            raw_link = tail
    if "t.me/" in raw_link:
        parts = raw_link.split("t.me/")[-1].strip("/").split("/")
        if parts[0].startswith("+") or "joinchat" in raw_link:
            return raw_link, None
        username = "@" + parts[0].lstrip("@")
        if len(parts) > 1 and parts[1].isdigit():
            reply_to = int(parts[1])
        return username, reply_to
    if "_" in raw_link and not raw_link.startswith("http"):
        parts = raw_link.split("_")
        return int(parts[0]), int(parts[1])
    if raw_link.startswith("-100") or raw_link.lstrip("-").isdigit():
        return int(raw_link), None
    if not raw_link.startswith("@") and not raw_link.startswith("+"):
        return "@" + raw_link, None
    return raw_link, None


def make_msg_link(chat, msg_id: int) -> str:
    username = getattr(chat, "username", None)
    if username:
        return f"https://t.me/{username}/{msg_id}"
    cid = getattr(chat, "id", None)
    if cid:
        raw_id = str(cid)
        if raw_id.startswith("-100"):
            raw_id = raw_id[4:]
        elif raw_id.startswith("-"):
            raw_id = raw_id[1:]
        return f"https://t.me/c/{raw_id}/{msg_id}"
    return ""


scheduler = AsyncIOScheduler()
licenses_db: Dict[str, dict] = {}
tenants: Dict[str, "TenantContext"] = {}
_master_key_rotated_notice: Optional[str] = None
_licenses_lock = threading.RLock()
_tenant_init_locks: Dict[str, asyncio.Lock] = {}
_tenant_init_locks_guard = threading.Lock()


def load_licenses_db():
    global licenses_db, _master_key_rotated_notice
    with _licenses_lock:
        raw = load_json(LICENSES_PATH, {})
        licenses_db = raw["keys"] if isinstance(raw, dict) and isinstance(raw.get("keys"), dict) else (raw if isinstance(raw, dict) else {})
        if not any(v.get("is_owner") for v in licenses_db.values()):
            owner_key = DEFAULT_OWNER_LICENSE_KEY or generate_master_key()
            while owner_key in licenses_db:
                owner_key = generate_master_key()
            licenses_db[owner_key] = {
                "key": owner_key,
                "tenant_id": "owner",
                "is_owner": True,
                "label": "Владелец (Master)",
                "created_at": int(time.time()),
                "activated_at": int(time.time()),
                "duration_days": 0,
                "expires_at": None,
                "hwid": None,
                "hwid_bypass": True,
                "blocked": False,
            }
            save_licenses_db()
            _master_key_rotated_notice = owner_key


def save_licenses_db():
    with _licenses_lock:
        save_json(LICENSES_PATH, {"keys": licenses_db})


def get_tenant_init_lock(tenant_id: str) -> asyncio.Lock:
    with _tenant_init_locks_guard:
        lock = _tenant_init_locks.get(tenant_id)
        if lock is None:
            lock = asyncio.Lock()
            _tenant_init_locks[tenant_id] = lock
        return lock


def get_license_by_tenant(tenant_id: str) -> Optional[dict]:
    with _licenses_lock:
        for lic in licenses_db.values():
            if lic.get("tenant_id") == tenant_id:
                return lic
    return None


def is_license_currently_active(lic: Optional[dict]) -> Tuple[bool, str, str]:
    if not lic:
        return False, "invalid", "Ключ подписки не найден."
    if lic.get("blocked"):
        return False, "blocked", "Ключ подписки заблокирован администратором."
    exp = lic.get("expires_at")
    if exp is not None and time.time() > float(exp):
        return False, "expired", f"Срок действия подписки истёк ({format_ts(exp)})."
    return True, "ok", "Активна"


def validate_license_with_hwid(key: str, hwid: str, allow_bind: bool = False) -> Tuple[bool, str, str, Optional[dict]]:
    with _licenses_lock:
        norm_key = str(key or "").strip().upper()
        norm_hwid = str(hwid or "").strip().upper()
        if not norm_key:
            return False, "missing", "Не указан ключ подписки.", None
        lic = licenses_db.get(norm_key)
        if not lic:
            return False, "invalid", "Неверный ключ подписки.", None
        if lic.get("blocked"):
            return False, "blocked", "Ключ заблокирован администратором.", lic
        now = int(time.time())
        if not lic.get("activated_at"):
            if not allow_bind:
                return False, "not_activated", "Ключ ещё не активирован.", lic
            if not norm_hwid and not lic.get("hwid_bypass"):
                return False, "hwid_missing", "Не удалось определить HWID.", lic
            lic["activated_at"] = now
            dur = int(lic.get("duration_days") or 0)
            lic["expires_at"] = (now + dur * 86400) if dur > 0 else None
            if not lic.get("hwid_bypass"):
                lic["hwid"] = norm_hwid
            save_licenses_db()
        exp = lic.get("expires_at")
        if exp is not None and time.time() > float(exp):
            return False, "expired", f"Срок действия подписки истёк ({format_ts(exp)}).", lic
        if not lic.get("hwid_bypass"):
            if not norm_hwid:
                return False, "hwid_missing", "Отсутствует HWID.", lic
            bound_hwid = lic.get("hwid")
            if not bound_hwid:
                if allow_bind:
                    lic["hwid"] = norm_hwid
                    save_licenses_db()
                else:
                    return False, "hwid_unbound", "Требуется повторная активация ключа.", lic
            elif bound_hwid != norm_hwid:
                return False, "hwid_mismatch", "Ключ привязан к другому ПК (HWID).", lic
        return True, "ok", "Подписка активна", lic


def build_license_public_info(lic: dict) -> dict:
    valid, code, msg = is_license_currently_active(lic)
    return {
        "valid": valid,
        "code": code,
        "message": msg,
        "key": lic.get("key", ""),
        "tenant_id": lic.get("tenant_id", ""),
        "is_owner": bool(lic.get("is_owner", False)),
        "label": lic.get("label", ""),
        "activated_at": lic.get("activated_at"),
        "expires_at": lic.get("expires_at"),
        "expires_str": format_ts(lic.get("expires_at")) if lic.get("expires_at") else "Навсегда",
        "remaining": format_remaining_license(lic),
        "hwid_bound": bool(lic.get("hwid")),
        "hwid_bypass": bool(lic.get("hwid_bypass", False)),
        "blocked": bool(lic.get("blocked", False)),
    }


def migrate_legacy_to_owner():
    owner_dir = os.path.join(TENANTS_DIR, "owner")
    if os.path.exists(owner_dir):
        return
    os.makedirs(os.path.join(owner_dir, "sessions"), exist_ok=True)
    if os.path.isdir(LEGACY_SESSIONS_DIR):
        for fname in os.listdir(LEGACY_SESSIONS_DIR):
            src = os.path.join(LEGACY_SESSIONS_DIR, fname)
            if os.path.isfile(src):
                shutil.copy2(src, os.path.join(owner_dir, "sessions", fname))
    if os.path.exists(LEGACY_SESSION) and not os.path.exists(os.path.join(owner_dir, "sessions", "default.session")):
        shutil.copy2(LEGACY_SESSION, os.path.join(owner_dir, "sessions", "default.session"))
        save_json(
            os.path.join(owner_dir, "sessions", "default.json"),
            {"id": "default", "api_id": DEFAULT_API_ID, "api_hash": DEFAULT_API_HASH, "status": "active"},
        )
    for src, dst_name in [
        (LEGACY_LAST_MSGS, "last_messages.json"),
        (LEGACY_AUTORESPONDER, "autoresponder.json"),
        (LEGACY_TASKS_STATE, "tasks_state.json"),
        (LEGACY_FEATURES, "bot_features.json"),
    ]:
        if os.path.exists(src):
            shutil.copy2(src, os.path.join(owner_dir, dst_name))
    if os.path.exists(LEGACY_ADMIN_BOT_SESSION):
        shutil.copy2(LEGACY_ADMIN_BOT_SESSION, os.path.join(owner_dir, "bot_session.session"))
    save_json(
        os.path.join(owner_dir, "bot_config.json"),
        {
            "enabled": bool(DEFAULT_OWNER_BOT_TOKEN),
            "bot_token": DEFAULT_OWNER_BOT_TOKEN,
            "admin_ids": sorted(list(OWNER_ADMIN_IDS)),
        },
    )
    print("🔄 [Миграция] Данные перенесены в tenants/owner/")
class TenantContext:
    AUTH_RATE_MAX = 3
    AUTH_RATE_WINDOW = 300
    AUTH_TTL_SEC = 300

    def __init__(self, tenant_id: str, is_owner: bool = False):
        self.tenant_id = tenant_id
        self.is_owner = is_owner
        self.dir_path = os.path.join(TENANTS_DIR, tenant_id)
        self.sessions_dir = os.path.join(self.dir_path, "sessions")
        os.makedirs(self.sessions_dir, exist_ok=True)

        self.last_msgs_path = os.path.join(self.dir_path, "last_messages.json")
        self.autoresponder_path = os.path.join(self.dir_path, "autoresponder.json")
        self.tasks_state_path = os.path.join(self.dir_path, "tasks_state.json")
        self.features_path = os.path.join(self.dir_path, "bot_features.json")
        self.bot_config_path = os.path.join(self.dir_path, "bot_config.json")
        self.bot_session_base = os.path.join(self.dir_path, "bot_session")
        self.replied_users_path = os.path.join(self.dir_path, "replied_users.json")

        self.active_clients: Dict[str, TelegramClient] = {}
        self.pending_auths: Dict[str, dict] = {}
        self._pending_auths_created: Dict[str, float] = {}
        self.pending_dm_replies: Dict[str, Set[int]] = defaultdict(set)
        self.admin_input_state: Dict[int, dict] = {}
        self.server_logs: deque = deque(maxlen=80)

        self._pending_lock = threading.Lock()
        self._auth_attempts: Dict[str, deque] = defaultdict(deque)
        self._mailing_stop_event = asyncio.Event()
        self._spambot_last_check: Dict[str, float] = {}
        self._spambot_lock = asyncio.Lock()
        self._qr_tasks: Set[asyncio.Task] = set()

        self.tg_bot: Optional[TelegramClient] = None
        self.tg_bot_status: str = "stopped"
        self.tg_bot_error: str = ""
        self.tg_bot_username: str = ""
        self._bot_lock = asyncio.Lock()

        _raw_replied = load_json(self.replied_users_path, {})
        _persisted_replied: Dict[str, Set[int]] = defaultdict(set)
        if isinstance(_raw_replied, dict):
            for _sid, _uids in _raw_replied.items():
                try:
                    _persisted_replied[_sid] = set(int(x) for x in _uids)
                except Exception:
                    pass
        self.replied_users: Dict[str, Set[int]] = _persisted_replied

        self.last_messages: Dict[str, int] = load_json(self.last_msgs_path, {})
        self.autoresponder_cfg: dict = load_json(
            self.autoresponder_path,
            {"enabled": False, "text": "Здравствуйте! Скоро отвечу вам.", "delay_sec": 3, "once_per_user": True},
        )
        self.mailing_state: dict = load_json(
            self.tasks_state_path,
            {"tasks": [], "account_id": "default", "human_mode": True, "is_running": False},
        )
        self.features_cfg: dict = load_json(self.features_path, DEFAULT_FEATURES_TEMPLATE)
        for _k, _v in DEFAULT_FEATURES_TEMPLATE.items():
            self.features_cfg.setdefault(_k, json.loads(json.dumps(_v)))

        default_bot_cfg = {
            "enabled": bool(DEFAULT_OWNER_BOT_TOKEN) if is_owner else False,
            "bot_token": DEFAULT_OWNER_BOT_TOKEN if is_owner else "",
            "admin_ids": sorted(list(OWNER_ADMIN_IDS)) if is_owner else [],
        }
        self.bot_cfg: dict = load_json(self.bot_config_path, default_bot_cfg)

    def add_log(self, msg: str):
        ts = datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}] {msg}"
        print(f"[{self.tenant_id}] {line}")
        self.server_logs.append(line)

    def save_replied_users(self):
        try:
            with self._pending_lock:
                snapshot = {sid: list(uids) for sid, uids in self.replied_users.items()}
            save_json(self.replied_users_path, snapshot)
        except Exception as e:
            self.add_log(f"⚠️ Не удалось сохранить replied_users: {e}")

    def check_auth_rate_limit(self, ip: str) -> bool:
        now = time.time()
        with self._pending_lock:
            q = self._auth_attempts[ip]
            while q and now - q[0] > self.AUTH_RATE_WINDOW:
                q.popleft()
            if len(q) >= self.AUTH_RATE_MAX:
                return False
            q.append(now)
            return True

    async def cleanup_stale_auths(self):
        now = time.time()
        with self._pending_lock:
            stale = [sid for sid, ts in self._pending_auths_created.items() if now - ts > self.AUTH_TTL_SEC]
        for sid in stale:
            with self._pending_lock:
                entry = self.pending_auths.pop(sid, None)
                self._pending_auths_created.pop(sid, None)
            if entry:
                client = entry.get("client")
                if client and sid not in self.active_clients:
                    try:
                        if client.is_connected():
                            await client.disconnect()
                    except Exception:
                        pass
                self.add_log(f"🧹 [{sid}] Просроченная сессия авторизации очищена")

    def save_mailing_state(self):
        save_json(self.tasks_state_path, self.mailing_state)

    def save_features_cfg(self):
        save_json(self.features_path, self.features_cfg)

    def save_bot_cfg(self):
        save_json(self.bot_config_path, self.bot_cfg)

    def get_license(self) -> Optional[dict]:
        return get_license_by_tenant(self.tenant_id)

    def check_active_license(self) -> Tuple[bool, str]:
        if self.is_owner or BOT_ONLY:
            return True, "Активна"
        valid, _, msg = is_license_currently_active(self.get_license())
        return valid, msg

    def get_bot_admin_ids(self) -> Set[int]:
        ids = set()
        for aid in self.bot_cfg.get("admin_ids", []):
            try:
                ids.add(int(aid))
            except Exception:
                pass
        if self.is_owner:
            ids.update(OWNER_ADMIN_IDS)
        return ids

    async def notify_admins(self, text: str, buttons=None):
        if not self.tg_bot or not self.tg_bot.is_connected():
            return
        for aid in self.get_bot_admin_ids():
            try:
                await self.tg_bot.send_message(aid, text, buttons=buttons, parse_mode="html", link_preview=False)
            except Exception:
                pass

    def get_meta_path(self, session_id: str) -> str:
        return os.path.join(self.sessions_dir, f"{session_id}.json")

    def get_session_base(self, session_id: str) -> str:
        return os.path.join(self.sessions_dir, session_id)

    def load_account_meta(self, session_id: str) -> dict:
        return load_json(
            self.get_meta_path(session_id),
            {"id": session_id, "api_id": DEFAULT_API_ID, "api_hash": DEFAULT_API_HASH, "status": "active"},
        )

    def save_account_meta(self, session_id: str, meta: dict):
        save_json(self.get_meta_path(session_id), meta)

    def get_visible_accounts(self) -> List[dict]:
        accounts = []
        if not os.path.isdir(self.sessions_dir):
            return accounts
        with self._pending_lock:
            pending_snapshot = dict(self.pending_auths)
        for fname in sorted(os.listdir(self.sessions_dir)):
            if fname.endswith(".session"):
                sid = fname[:-8]
                if sid in pending_snapshot and pending_snapshot[sid].get("status") != "authorized":
                    continue
                if not os.path.exists(self.get_session_base(sid) + ".session"):
                    continue
                meta = self.load_account_meta(sid)
                if meta.get("phone") in HIDDEN_PHONES or meta.get("hidden"):
                    continue
                accounts.append(meta)
        return accounts

    def is_quiet_hours_now(self) -> bool:
        qh = self.features_cfg.get("quiet_hours", {})
        if not qh.get("enabled"):
            return False
        start_h = int(qh.get("start", 23)) % 24
        end_h = int(qh.get("end", 8)) % 24
        now_h = datetime.now().hour
        if start_h == end_h:
            return False
        if start_h > end_h:
            return now_h >= start_h or now_h < end_h
        return start_h <= now_h < end_h

    async def run_account_warmup(self):
        valid, _ = self.check_active_license()
        if not valid:
            self.remove_warmup_job()
            return
        if not self.active_clients:
            return
        self.add_log("🔥 [Прогрев] Запуск фонового цикла прогрева аккаунтов...")
        for sid, client in list(self.active_clients.items()):
            try:
                if not client.is_connected():
                    await client.connect()
                if not await client.is_user_authorized():
                    continue
                dialogs = [d async for d in client.iter_dialogs(limit=20) if d.is_channel or d.is_group]
                if not dialogs:
                    continue
                sample = random.sample(dialogs, min(2, len(dialogs)))
                for d in sample:
                    try:
                        await client.send_read_acknowledge(d.entity)
                        await asyncio.sleep(random.uniform(2.0, 5.0))
                    except Exception:
                        pass
                self.add_log(f"🔥 [Прогрев] [{sid}] Просмотрено чатов/каналов: {len(sample)}")
            except Exception as e:
                self.add_log(f"⚠️ [Прогрев] [{sid}] Ошибка: {e}")

    def remove_warmup_job(self):
        try:
            scheduler.remove_job(f"warmup_job_{self.tenant_id}")
        except Exception:
            pass

    def sync_warmup_job(self):
        self.remove_warmup_job()
        valid, _ = self.check_active_license()
        if not valid:
            return
        w_cfg = self.features_cfg.get("warmup", {})
        if w_cfg.get("enabled"):
            mins = max(10, int(w_cfg.get("interval_min", 45)))
            scheduler.add_job(
                self.run_account_warmup,
                IntervalTrigger(minutes=mins),
                id=f"warmup_job_{self.tenant_id}",
                max_instances=1,
                coalesce=True,
                misfire_grace_time=300,
            )

    def has_mailing_jobs(self) -> bool:
        prefix = f"mailing_job_{self.tenant_id}_"
        return any(j.id.startswith(prefix) for j in scheduler.get_jobs())

    def remove_mailing_jobs(self):
        prefix = f"mailing_job_{self.tenant_id}_"
        for job in list(scheduler.get_jobs()):
            if job.id.startswith(prefix):
                try:
                    scheduler.remove_job(job.id)
                except Exception:
                    pass

    def schedule_tasks_jobs(self, tasks_data: list, account_id: str, human_mode: bool) -> int:
        self._mailing_stop_event.set()
        self.remove_mailing_jobs()
        self._mailing_stop_event.clear()

        active_tasks = [
            t for t in tasks_data
            if t.get("enabled", True) and str(t.get("link", "")).strip() and str(t.get("text", "")).strip()
        ]
        grouped = defaultdict(list)
        for task in active_tasks:
            grouped[task.get("interval") or "Каждый час в 00 минут"].append(task)

        for idx, (interval_str, group_tasks) in enumerate(grouped.items()):
            scheduler.add_job(
                self.send_messages_async,
                build_trigger(interval_str),
                args=[group_tasks, account_id, human_mode, True],
                id=f"mailing_job_{self.tenant_id}_{idx}",
                max_instances=1,
                coalesce=True,
                misfire_grace_time=60,
            )
        return len(active_tasks)

    def attach_autoresponder(self, session_id: str, client: TelegramClient):
        if getattr(client, "_ar_attached", False):
            return
        client._ar_attached = True

        @client.on(events.NewMessage(incoming=True))
        async def incoming_handler(event):
            try:
                valid, _ = self.check_active_license()
                if not valid:
                    return

                sender = await event.get_sender()
                if not sender or getattr(sender, "bot", False) or getattr(sender, "is_self", False):
                    return

                if event.is_private:
                    if not self.autoresponder_cfg.get("enabled"):
                        return
                    uid = sender.id
                    if uid in self.pending_dm_replies[session_id]:
                        return
                    if self.autoresponder_cfg.get("once_per_user", True) and uid in self.replied_users[session_id]:
                        return

                    reply_text = prepare_message_text(self.autoresponder_cfg.get("text", ""), "html")
                    if not reply_text.strip():
                        return

                    self.pending_dm_replies[session_id].add(uid)
                    if self.autoresponder_cfg.get("once_per_user", True):
                        self.replied_users[session_id].add(uid)
                        self.save_replied_users()

                    try:
                        delay = max(1, int(self.autoresponder_cfg.get("delay_sec", 3)))
                        await asyncio.sleep(random.uniform(delay, delay + 2.5))
                        async with client.action(uid, "typing"):
                            await asyncio.sleep(random.uniform(1.5, 3.0))
                        await event.respond(reply_text, parse_mode="html")
                        self.add_log(f"💬 [{session_id}] Автоответ отправлен пользователю {uid}")
                    except Exception as e:
                        self.replied_users[session_id].discard(uid)
                        self.save_replied_users()
                        raise e
                    finally:
                        self.pending_dm_replies[session_id].discard(uid)
                    return

                raw_text = (event.raw_text or "").strip()
                if not raw_text:
                    return

                chat = await event.get_chat()
                chat_title = getattr(chat, "title", None) or str(event.chat_id)
                sender_name = f"{getattr(sender, 'first_name', '') or ''} {getattr(sender, 'last_name', '') or ''}".strip() or "Пользователь"
                sender_un = f" (@{sender.username})" if getattr(sender, "username", None) else ""
                msg_link = make_msg_link(chat, event.id)
                link_html = f'\n🔗 <a href="{esc_html(msg_link)}">Открыть сообщение</a>' if msg_link else ""
                reply_btn = [[Button.inline("💬 Ответить с аккаунта", f"qreply:{session_id}:{event.chat_id}:{event.id}".encode())]]

                if self.features_cfg.get("reply_notify", {}).get("enabled", True) and event.is_reply:
                    try:
                        replied = await event.get_reply_message()
                        if replied and replied.out:
                            alert = (
                                f"🔔 <b>Ответ на ваше сообщение!</b>\n"
                                f"👤 Аккаунт: <code>{esc_html(session_id)}</code>\n"
                                f"💬 Чат: <b>{esc_html(chat_title)}</b>\n"
                                f"✍️ От: <b>{esc_html(sender_name)}</b>{esc_html(sender_un)}\n\n"
                                f"<blockquote>{esc_html(raw_text[:600])}</blockquote>{link_html}"
                            )
                            await self.notify_admins(alert, buttons=reply_btn)
                    except Exception:
                        pass

                radar_cfg = self.features_cfg.get("radar", {})
                keywords = radar_cfg.get("keywords", [])
                if radar_cfg.get("enabled") and keywords:
                    low_txt = raw_text.lower()
                    matched = next((kw for kw in keywords if kw.lower() in low_txt), None)
                    if matched:
                        alert = (
                            f"📡 <b>Радар поймал клиента!</b>\n"
                            f"🔑 Ключ: <code>{esc_html(matched)}</code>\n"
                            f"💬 Чат: <b>{esc_html(chat_title)}</b>\n"
                            f"✍️ От: <b>{esc_html(sender_name)}</b>{esc_html(sender_un)}\n\n"
                            f"<blockquote>{esc_html(raw_text[:600])}</blockquote>{link_html}"
                        )
                        await self.notify_admins(alert, buttons=reply_btn)
            except Exception as e:
                self.add_log(f"⚠️ [{session_id}] Ошибка обработчика входящих: {e}")

    async def init_saved_clients(self):
        if not os.path.isdir(self.sessions_dir):
            return
        sem = asyncio.Semaphore(5)

        async def init_one(fname: str):
            async with sem:
                session_id = fname[:-8]
                try:
                    meta = self.load_account_meta(session_id)
                    client = TelegramClient(
                        self.get_session_base(session_id),
                        int(meta.get("api_id") or DEFAULT_API_ID),
                        str(meta.get("api_hash") or DEFAULT_API_HASH),
                    )
                    await asyncio.wait_for(client.connect(), timeout=15)
                    if await asyncio.wait_for(client.is_user_authorized(), timeout=10):
                        me = await asyncio.wait_for(client.get_me(), timeout=10)
                        meta["title"] = f"{me.first_name or ''} {me.last_name or ''}".strip() or session_id
                        meta["username"] = me.username or ""
                        meta["phone"] = f"+{me.phone}" if me.phone else ""
                        if meta.get("status") == "unauthorized":
                            meta["status"] = "active"
                        self.save_account_meta(session_id, meta)
                        self.attach_autoresponder(session_id, client)
                        self.active_clients[session_id] = client
                        self.add_log(f"✅ Аккаунт загружен: {meta['title']} ({session_id})")
                    else:
                        meta["status"] = "unauthorized"
                        self.save_account_meta(session_id, meta)
                        try:
                            await client.disconnect()
                        except Exception:
                            pass
                except Exception as e:
                    self.add_log(f"⚠️ Ошибка загрузки сессии {session_id}: {e}")

        tasks = [init_one(f) for f in os.listdir(self.sessions_dir) if f.endswith(".session")]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def finalize_authorized_client(self, session_id: str, client: TelegramClient, api_id: int, api_hash: str):
        me = await client.get_me()
        meta = {
            "id": session_id,
            "api_id": api_id,
            "api_hash": api_hash,
            "title": f"{me.first_name or ''} {me.last_name or ''}".strip() or session_id,
            "username": me.username or "",
            "phone": f"+{me.phone}" if me.phone else "",
            "status": "active",
            "spam_details": "Ограничений не обнаружено",
        }
        self.save_account_meta(session_id, meta)
        self.attach_autoresponder(session_id, client)
        self.active_clients[session_id] = client
        self.add_log(f"✅ Аккаунт авторизован и подключён: {meta['title']} ({session_id})")
        return meta

    async def check_spambot_for_client(self, session_id: str, client: TelegramClient) -> dict:
        async with self._spambot_lock:
            meta = self.load_account_meta(session_id)
            if time.time() - self._spambot_last_check.get(session_id, 0) < 300:
                return meta
            self._spambot_last_check[session_id] = time.time()
            try:
                if not client.is_connected():
                    await client.connect()
                async with client.conversation("SpamBot", timeout=12) as conv:
                    await conv.send_message("/start")
                    resp = await conv.get_response()
                    txt = resp.raw_text or ""
                low = txt.lower()
                no_limits = any(x in low for x in ("свободен от каких-либо ограничений", "no limits", "good news", "not limited"))
                has_limits = any(x in low for x in ("limited", "restricted", "ограничен"))
                if no_limits or not has_limits:
                    meta["status"] = "active"
                    meta["spam_details"] = "Аккаунт чист (без ограничений)"
                else:
                    meta["status"] = "spam_block"
                    meta["spam_details"] = (txt.splitlines()[0] if txt else "Ограничения")[:90]
            except Exception as e:
                meta["spam_details"] = f"Ошибка проверки: {str(e)[:50]}"
            self.save_account_meta(session_id, meta)
            return meta

    def resolve_client(self, account_id: Optional[str]):
        if account_id and account_id in self.active_clients:
            return account_id, self.active_clients[account_id]
        if account_id in (None, "", "default") and self.active_clients:
            k = next(iter(self.active_clients))
            return k, self.active_clients[k]
        raise RuntimeError("На сервере нет авторизованных аккаунтов.")

    async def send_messages_async(self, tasks: list, account_id: str = "default", human_mode: bool = True, is_scheduled: bool = False):
        if self._mailing_stop_event.is_set():
            return 0, []
        valid, reason = self.check_active_license()
        if not valid:
            self.remove_mailing_jobs()
            self.mailing_state["is_running"] = False
            self.save_mailing_state()
            return 0, [reason]
        if is_scheduled and self.is_quiet_hours_now():
            self.add_log("🌙 Тихие часы активны — плановая отправка пропущена.")
            return 0, []
        try:
            resolved_id, client = self.resolve_client(account_id)
        except RuntimeError as e:
            self.add_log(f"❌ {e}")
            return 0, [str(e)]
        if not client.is_connected():
            await client.connect()
        sent_count, errors = 0, []
        for task in tasks:
            if self._mailing_stop_event.is_set():
                break
            if not task.get("enabled", True):
                continue
            raw_link = str(task.get("link", "")).strip()
            raw_text = str(task.get("text", "")).strip()
            formatting = str(task.get("formatting", "html")).lower()
            delete_prev = bool(task.get("delete_previous", False))
            if not raw_link or not raw_text:
                continue
            final_text = prepare_message_text(raw_text, formatting)
            try:
                chat_id, reply_to = parse_target(raw_link)
                norm_key = f"{resolved_id}:{str(chat_id).lower()}:{reply_to or 0}"
                legacy_key = f"{resolved_id}:{raw_link}"
                if delete_prev:
                    ids = {int(self.last_messages[k]) for k in (norm_key, legacy_key) if k in self.last_messages}
                    if ids:
                        try:
                            await client.delete_messages(chat_id, list(ids), revoke=True)
                        except Exception:
                            pass
                if human_mode:
                    try:
                        await client.send_read_acknowledge(chat_id)
                    except Exception:
                        pass
                    async with client.action(chat_id, "typing"):
                        await asyncio.sleep(random.uniform(2.0, 4.5))
                sent_msg = await client.send_message(chat_id, final_text, reply_to=reply_to, parse_mode=formatting)
                if sent_msg and getattr(sent_msg, "id", None):
                    self.last_messages[norm_key] = sent_msg.id
                    self.last_messages.pop(legacy_key, None)
                    await asyncio.to_thread(save_json, self.last_msgs_path, self.last_messages)
                sent_count += 1
                self.add_log(f"✅ [{resolved_id}] Отправлено в {raw_link}")
                await asyncio.sleep(random.uniform(3.0, 7.0) if human_mode else 2.0)
            except Exception as e:
                err_msg = f"Ошибка отправки в {raw_link}: {e}"
                self.add_log(f"❌ [{resolved_id}] {err_msg}")
                errors.append(err_msg)
        return sent_count, errors

    def get_status_text(self) -> str:
        up = int(time.time() - BOT_START_TIME)
        h, r = divmod(up, 3600)
        m, s = divmod(r, 60)
        jobs = sum(1 for j in scheduler.get_jobs() if j.id.startswith(f"mailing_job_{self.tenant_id}_"))
        ram_str = "н/д"
        if psutil:
            vm = psutil.virtual_memory()
            ram_str = f"{vm.used / (1024**3):.2f} / {vm.total / (1024**3):.2f} ГБ ({vm.percent:.0f}%)"
        elif os.path.exists("/proc/meminfo"):
            try:
                mem = {}
                with open("/proc/meminfo") as f:
                    for line in f:
                        p = line.split()
                        if len(p) >= 2:
                            mem[p[0].rstrip(":")] = int(p[1])
                tot = mem.get("MemTotal", 0) / (1024 * 1024)
                avail = mem.get("MemAvailable", mem.get("MemFree", 0)) / (1024 * 1024)
                used = max(0.0, tot - avail)
                ram_str = f"{used:.2f} / {tot:.2f} ГБ"
            except Exception:
                pass
        return (
            f"🖥 <b>Статус FXT1337</b>\n"
            f"⏱ Аптайм: <code>{h}ч {m}м {s}с</code>\n"
            f"🧠 RAM: <code>{ram_str}</code>\n"
            f"👤 Сессий: <b>{len(self.active_clients)}</b>\n"
            f"📅 Задач рассылки: <b>{jobs}</b>"
        )

    def build_main_menu(self):
        running = self.has_mailing_jobs()
        acc_id = self.mailing_state.get("account_id", "default")
        tasks = self.mailing_state.get("tasks", [])
        active_cnt = sum(1 for t in tasks if t.get("enabled", True) and str(t.get("link", "")).strip())
        hm = bool(self.mailing_state.get("human_mode", True))
        rn = bool(self.features_cfg.get("reply_notify", {}).get("enabled", True))
        ar = bool(self.autoresponder_cfg.get("enabled", False))
        rd = bool(self.features_cfg.get("radar", {}).get("enabled", False))
        qh = bool(self.features_cfg.get("quiet_hours", {}).get("enabled", False))
        text = (
            f"🤖 <b>FXT1337 — Панель управления</b>\n"
            f"📡 Рассылка: {'🟢 24/7' if running else '🔴 Остановлена'}\n"
            f"👤 Аккаунт: <code>{esc_html(acc_id)}</code> | 💬 Чатов: <b>{active_cnt}</b>/{len(tasks)}\n"
            f"🧠 Антифрод: {'ВКЛ' if hm else 'ВЫКЛ'} | 🤖 Автоответ: {'ВКЛ' if ar else 'ВЫКЛ'}\n"
            f"📡 Радар: {'ВКЛ' if rd else 'ВЫКЛ'} | 🌙 Тихие часы: {'ВКЛ' if qh else 'ВЫКЛ'}"
        )
        buttons = [
            [Button.inline("⏹ Остановить" if running else "▶️ Запустить 24/7", b"cmd:stop" if running else b"cmd:start"), Button.inline("⚡ Сейчас", b"cmd:once")],
            [Button.inline("💬 Чаты", b"menu:chats"), Button.inline("👤 Аккаунты", b"menu:accounts")],
            [Button.inline("🤖 Автоответ", b"menu:ar"), Button.inline("📡 Радар", b"menu:radar")],
            [Button.inline("🌙 Тихие часы", b"menu:quiet"), Button.inline("🔥 Прогрев", b"menu:warmup")],
            [Button.inline(f"🧠 Антифрод: {'ВКЛ' if hm else 'ВЫКЛ'}", b"cmd:toggle_human"), Button.inline(f"🔔 Reply: {'ВКЛ' if rn else 'ВЫКЛ'}", b"cmd:toggle_reply")],
            [Button.inline("📝 Сниппеты", b"menu:snippets"), Button.inline("🖥 Статус", b"menu:server")],
            [Button.inline("📋 Логи", b"menu:logs"), Button.inline("🔄 Обновить", b"menu:main")],
        ]
        if self.is_owner and not BOT_ONLY:
            buttons.append([Button.inline("👑 Админ-панель", b"adm:menu")])
        return text, buttons

    def build_chats_menu(self):
        tasks = self.mailing_state.get("tasks", [])
        if not tasks:
            return "💬 <b>Список чатов пуст.</b>", [[Button.inline("➕ Добавить чат", b"chat:add")], [Button.inline("⬅️ Назад", b"menu:main")]]
        buttons = [[Button.inline(f"{'✅' if t.get('enabled', True) else '⏸'} {str(t.get('link',''))[:24]}", f"chat_view:{i}".encode())] for i, t in enumerate(tasks[:25])]
        buttons.append([Button.inline("➕ Добавить чат", b"chat:add"), Button.inline("⬅️ Назад", b"menu:main")])
        return "💬 <b>Чаты</b>", buttons

    def build_chat_detail_menu(self, idx: int):
        tasks = self.mailing_state.get("tasks", [])
        if not (0 <= idx < len(tasks)):
            return self.build_chats_menu()
        t = tasks[idx]
        text = (
            f"💬 <b>Чат #{idx+1}</b>\n🔗 <code>{esc_html(t.get('link',''))}</code>\n"
            f"⏱ {esc_html(t.get('interval',''))} | 🗑 {'ВКЛ' if t.get('delete_previous') else 'ВЫКЛ'}\n"
            f"<blockquote>{esc_html(str(t.get('text',''))[:700])}</blockquote>"
        )
        buttons = [
            [Button.inline("⏸/▶️", f"toggle_chat:{idx}".encode()), Button.inline("🗑 Удалять", f"toggle_delprev:{idx}".encode())],
            [Button.inline("✏️ Текст", f"edit_chat_text:{idx}".encode()), Button.inline("⏱ Интервал", f"cycle_chat_int:{idx}".encode())],
            [Button.inline("❌ Удалить", f"del_chat:{idx}".encode()), Button.inline("⬅️ К чатам", b"menu:chats")],
        ]
        return text, buttons

    def build_ar_menu(self):
        en = bool(self.autoresponder_cfg.get("enabled", False))
        return (
            f"🤖 Автоответчик: {'ВКЛ' if en else 'ВЫКЛ'} (задержка {self.autoresponder_cfg.get('delay_sec', 3)}с)\n"
            f"<blockquote>{esc_html(self.autoresponder_cfg.get('text',''))}</blockquote>",
            [[Button.inline("Переключить", b"ar:toggle"), Button.inline("✏️ Текст", b"ar:edit_text")], [Button.inline("⬅️ Назад", b"menu:main")]],
        )

    def build_quiet_menu(self):
        qh = self.features_cfg.get("quiet_hours", {})
        return (
            f"🌙 Тихие часы: {'ВКЛ' if qh.get('enabled') else 'ВЫКЛ'} ({qh.get('start',23)}:00–{qh.get('end',8)}:00)",
            [[Button.inline("Переключить", b"quiet:toggle"), Button.inline("🕒 Часы", b"quiet:edit")], [Button.inline("⬅️ Назад", b"menu:main")]],
        )

    def build_radar_menu(self):
        rc = self.features_cfg.get("radar", {})
        kws = ", ".join(rc.get("keywords", [])) or "нет"
        return (
            f"📡 Радар: {'ВКЛ' if rc.get('enabled') else 'ВЫКЛ'}\nКлючи: <code>{esc_html(kws)}</code>",
            [[Button.inline("Переключить", b"radar:toggle"), Button.inline("➕ Слова", b"radar:add"), Button.inline("🗑 Очистить", b"radar:clear")], [Button.inline("⬅️ Назад", b"menu:main")]],
        )

    def build_warmup_menu(self):
        wc = self.features_cfg.get("warmup", {})
        return (
            f"🔥 Прогрев: {'ВКЛ' if wc.get('enabled') else 'ВЫКЛ'} ({wc.get('interval_min',45)} мин)",
            [[Button.inline("Переключить", b"warmup:toggle"), Button.inline("⚡ Сейчас", b"warmup:now")], [Button.inline("⬅️ Назад", b"menu:main")]],
        )

    def build_snippets_menu(self):
        snips = self.features_cfg.get("snippets", [])
        btns = [[Button.inline(f"📌 {s.get('name','')[:28]}", f"snip_view:{i}".encode())] for i, s in enumerate(snips[:20])]
        btns.append([Button.inline("➕ Новый", b"snip:add"), Button.inline("⬅️ Назад", b"menu:main")])
        return "📝 <b>Сниппеты</b>", btns

    def build_snippet_detail_menu(self, idx: int):
        snips = self.features_cfg.get("snippets", [])
        if not (0 <= idx < len(snips)):
            return self.build_snippets_menu()
        s = snips[idx]
        return (
            f"📌 <b>{esc_html(s.get('name',''))}</b>\n<code>{esc_html(s.get('text',''))}</code>",
            [[Button.inline("🗑 Удалить", f"snip_del:{idx}".encode()), Button.inline("⬅️ Назад", b"menu:snippets")]],
        )

    def build_accounts_menu(self):
        accs = self.get_visible_accounts()
        sel = self.mailing_state.get("account_id", "default")
        btns = [[Button.inline(f"{'🔘 ' if a['id']==sel else ''}{a.get('title') or a['id']}", f"sel_acc:{a['id']}".encode())] for a in accs]
        btns.append([Button.inline("🛡 @SpamBot", b"cmd:check_spam"), Button.inline("⬅️ Назад", b"menu:main")])
        return "👤 <b>Аккаунты</b>", btns

    def build_logs_menu(self):
        body = esc_html("\n".join(list(self.server_logs)[-25:]) or "Пусто")
        return f"<pre>{body[-3500:]}</pre>", [[Button.inline("🔄 Обновить", b"menu:logs"), Button.inline("⬅️ Назад", b"menu:main")]]

    async def stop_tg_bot(self):
        async with self._bot_lock:
            if self.tg_bot:
                try:
                    if self.tg_bot.is_connected():
                        await self.tg_bot.disconnect()
                except Exception:
                    pass
                self.tg_bot = None
            self.tg_bot_status = "stopped"
            self.tg_bot_username = ""

    async def start_tg_bot(self, reset_session: bool = False) -> Tuple[bool, str]:
        async with self._bot_lock:
            await self.stop_tg_bot()
            if not self.bot_cfg.get("enabled"):
                return True, "Бот остановлен"
            token = str(self.bot_cfg.get("bot_token") or "").strip()
            if not token or ":" not in token:
                self.tg_bot_status = "error"
                return False, "Некорректный токен бота"
            if reset_session:
                for ext in (".session", ".session-journal"):
                    p = f"{self.bot_session_base}{ext}"
                    if os.path.exists(p):
                        os.remove(p)
            bot_client = TelegramClient(self.bot_session_base, DEFAULT_API_ID, DEFAULT_API_HASH)
            await bot_client.start(bot_token=token)
            me = await bot_client.get_me()
            self.tg_bot = bot_client
            self.tg_bot_username = f"@{me.username}" if getattr(me, "username", None) else str(me.id)
            self.tg_bot_status = "running"
            self._bind_tg_bot_handlers(bot_client)
            self.add_log(f"🤖 Личный бот запущен: {self.tg_bot_username}")
            return True, f"Бот {self.tg_bot_username} запущен"

    def _bind_tg_bot_handlers(self, bot_client: TelegramClient):
        @bot_client.on(events.NewMessage(pattern=r"^/(start|menu)$"))
        async def on_start(event):
            if event.sender_id not in self.get_bot_admin_ids():
                return
            self.admin_input_state.pop(event.sender_id, None)
            text, buttons = self.build_main_menu()
            await event.respond(text, buttons=buttons, parse_mode="html")

        @bot_client.on(events.NewMessage(pattern=r"^/cancel$"))
        async def on_cancel(event):
            if event.sender_id not in self.get_bot_admin_ids():
                return
            self.admin_input_state.pop(event.sender_id, None)
            await event.respond("❌ Отменено.")

        @bot_client.on(events.NewMessage())
        async def on_text(event):
            if event.sender_id not in self.get_bot_admin_ids() or not event.is_private:
                return
            msg = (event.raw_text or "").strip()
            if not msg or msg.startswith("/"):
                return
            st = self.admin_input_state.get(event.sender_id)
            if not st:
                return
            act = st.get("action")
            if act == "edit_chat_text":
                idx = st["idx"]
                tasks = self.mailing_state.get("tasks", [])
                if 0 <= idx < len(tasks):
                    tasks[idx]["text"] = msg
                    self.save_mailing_state()
                self.admin_input_state.pop(event.sender_id, None)
                text, buttons = self.build_chat_detail_menu(idx)
                await event.respond("✅ Обновлено.\n\n" + text, buttons=buttons, parse_mode="html")
            elif act == "add_chat_link":
                st["action"] = "add_chat_text"
                st["link"] = msg
                await event.respond("Отправьте текст сообщения:")
            elif act == "add_chat_text":
                tasks = self.mailing_state.setdefault("tasks", [])
                tasks.append({"link": st["link"], "text": msg, "formatting": "HTML", "interval": INTERVAL_OPTIONS[0], "enabled": True, "delete_previous": False})
                self.save_mailing_state()
                self.admin_input_state.pop(event.sender_id, None)
                await event.respond("✅ Чат добавлен.")
            elif act == "ar_edit_text":
                self.autoresponder_cfg["text"] = msg
                save_json(self.autoresponder_path, self.autoresponder_cfg)
                self.admin_input_state.pop(event.sender_id, None)
                await event.respond("✅ Автоответчик обновлён.")
            elif act == "quiet_edit":
                m = re.match(r"^\s*(\d{1,2})\s*[-–:\s]\s*(\d{1,2})\s*$", msg)
                if m:
                    self.features_cfg["quiet_hours"]["start"] = int(m.group(1)) % 24
                    self.features_cfg["quiet_hours"]["end"] = int(m.group(2)) % 24
                    self.save_features_cfg()
                    self.admin_input_state.pop(event.sender_id, None)
                    await event.respond("✅ Тихие часы обновлены.")
            elif act == "radar_add":
                kws = self.features_cfg["radar"].setdefault("keywords", [])
                existing = {k.lower() for k in kws}
                for w in re.split(r"[,;\n]+", msg):
                    w = w.strip()
                    if w and w.lower() not in existing:
                        kws.append(w)
                        existing.add(w.lower())
                self.save_features_cfg()
                self.admin_input_state.pop(event.sender_id, None)
                await event.respond("✅ Ключи добавлены.")
            elif act == "snip_add_name":
                st["action"] = "snip_add_text"
                st["name"] = msg[:40]
                await event.respond("Отправьте текст шаблона:")
            elif act == "snip_add_text":
                self.features_cfg.setdefault("snippets", []).append({"name": st["name"], "text": msg})
                self.save_features_cfg()
                self.admin_input_state.pop(event.sender_id, None)
                await event.respond("✅ Сниппет сохранён.")
            elif act == "quick_reply":
                self.admin_input_state.pop(event.sender_id, None)
                client = self.active_clients.get(st["session_id"])
                if client:
                    await client.send_message(st["chat_id"], prepare_message_text(msg, "html"), reply_to=st["msg_id"], parse_mode="html")
                    await event.respond("✅ Ответ отправлен.")

        @bot_client.on(events.CallbackQuery)
        async def on_cb(event):
            if event.sender_id not in self.get_bot_admin_ids():
                await event.answer("⛔ Нет доступа", alert=True)
                return
            data = event.data.decode("utf-8", errors="ignore")
            try:
                if data == "menu:main":
                    text, buttons = self.build_main_menu()
                elif data == "menu:chats":
                    text, buttons = self.build_chats_menu()
                elif data.startswith("chat_view:"):
                    text, buttons = self.build_chat_detail_menu(int(data.split(":")[1]))
                elif data == "chat:add":
                    self.admin_input_state[event.sender_id] = {"action": "add_chat_link"}
                    await event.answer()
                    await event.respond("Введите ссылку на чат:")
                    return
                elif data.startswith("edit_chat_text:"):
                    self.admin_input_state[event.sender_id] = {"action": "edit_chat_text", "idx": int(data.split(":")[1])}
                    await event.answer()
                    await event.respond("Введите новый текст:")
                    return
                elif data.startswith("toggle_chat:"):
                    idx = int(data.split(":")[1])
                    tasks = self.mailing_state.get("tasks", [])
                    if 0 <= idx < len(tasks):
                        tasks[idx]["enabled"] = not tasks[idx].get("enabled", True)
                        self.save_mailing_state()
                    text, buttons = self.build_chat_detail_menu(idx)
                elif data.startswith("toggle_delprev:"):
                    idx = int(data.split(":")[1])
                    tasks = self.mailing_state.get("tasks", [])
                    if 0 <= idx < len(tasks):
                        tasks[idx]["delete_previous"] = not bool(tasks[idx].get("delete_previous", False))
                        self.save_mailing_state()
                    text, buttons = self.build_chat_detail_menu(idx)
                elif data.startswith("cycle_chat_int:"):
                    idx = int(data.split(":")[1])
                    tasks = self.mailing_state.get("tasks", [])
                    if 0 <= idx < len(tasks):
                        cur = tasks[idx].get("interval", INTERVAL_OPTIONS[0])
                        nxt = (INTERVAL_OPTIONS.index(cur) + 1) % len(INTERVAL_OPTIONS) if cur in INTERVAL_OPTIONS else 0
                        tasks[idx]["interval"] = INTERVAL_OPTIONS[nxt]
                        self.save_mailing_state()
                    text, buttons = self.build_chat_detail_menu(idx)
                elif data.startswith("del_chat:"):
                    idx = int(data.split(":")[1])
                    tasks = self.mailing_state.get("tasks", [])
                    if 0 <= idx < len(tasks):
                        tasks.pop(idx)
                        self.save_mailing_state()
                    text, buttons = self.build_chats_menu()
                elif data == "menu:accounts":
                    text, buttons = self.build_accounts_menu()
                elif data.startswith("sel_acc:"):
                    self.mailing_state["account_id"] = data.split(":", 1)[1]
                    self.save_mailing_state()
                    text, buttons = self.build_accounts_menu()
                elif data == "cmd:check_spam":
                    await event.answer("⏳ Проверяю...")
                    for sid, client in self.active_clients.items():
                        await self.check_spambot_for_client(sid, client)
                    text, buttons = self.build_accounts_menu()
                elif data == "menu:ar":
                    text, buttons = self.build_ar_menu()
                elif data == "ar:toggle":
                    self.autoresponder_cfg["enabled"] = not bool(self.autoresponder_cfg.get("enabled", False))
                    save_json(self.autoresponder_path, self.autoresponder_cfg)
                    text, buttons = self.build_ar_menu()
                elif data == "ar:edit_text":
                    self.admin_input_state[event.sender_id] = {"action": "ar_edit_text"}
                    await event.answer()
                    await event.respond("Введите текст автоответчика:")
                    return
                elif data == "menu:quiet":
                    text, buttons = self.build_quiet_menu()
                elif data == "quiet:toggle":
                    self.features_cfg["quiet_hours"]["enabled"] = not bool(self.features_cfg["quiet_hours"].get("enabled", False))
                    self.save_features_cfg()
                    text, buttons = self.build_quiet_menu()
                elif data == "quiet:edit":
                    self.admin_input_state[event.sender_id] = {"action": "quiet_edit"}
                    await event.answer()
                    await event.respond("Введите интервал, например 23-8:")
                    return
                elif data == "menu:radar":
                    text, buttons = self.build_radar_menu()
                elif data == "radar:toggle":
                    self.features_cfg["radar"]["enabled"] = not bool(self.features_cfg["radar"].get("enabled", False))
                    self.save_features_cfg()
                    text, buttons = self.build_radar_menu()
                elif data == "radar:add":
                    self.admin_input_state[event.sender_id] = {"action": "radar_add"}
                    await event.answer()
                    await event.respond("Введите слова через запятую:")
                    return
                elif data == "radar:clear":
                    self.features_cfg["radar"]["keywords"] = []
                    self.save_features_cfg()
                    text, buttons = self.build_radar_menu()
                elif data == "menu:warmup":
                    text, buttons = self.build_warmup_menu()
                elif data == "warmup:toggle":
                    self.features_cfg["warmup"]["enabled"] = not bool(self.features_cfg["warmup"].get("enabled", False))
                    self.save_features_cfg()
                    self.sync_warmup_job()
                    text, buttons = self.build_warmup_menu()
                elif data == "warmup:now":
                    asyncio.create_task(self.run_account_warmup())
                    await event.answer("🔥 Запущено")
                    return
                elif data == "menu:snippets":
                    text, buttons = self.build_snippets_menu()
                elif data == "snip:add":
                    self.admin_input_state[event.sender_id] = {"action": "snip_add_name"}
                    await event.answer()
                    await event.respond("Введите название сниппета:")
                    return
                elif data.startswith("snip_view:"):
                    text, buttons = self.build_snippet_detail_menu(int(data.split(":")[1]))
                elif data.startswith("snip_del:"):
                    idx = int(data.split(":")[1])
                    snips = self.features_cfg.get("snippets", [])
                    if 0 <= idx < len(snips):
                        snips.pop(idx)
                        self.save_features_cfg()
                    text, buttons = self.build_snippets_menu()
                elif data == "menu:server":
                    text, buttons = self.get_status_text(), [[Button.inline("⬅️ Назад", b"menu:main")]]
                elif data == "menu:logs":
                    text, buttons = self.build_logs_menu()
                elif data.startswith("qreply:"):
                    _, sid, cid_s, mid_s = data.split(":", 3)
                    self.admin_input_state[event.sender_id] = {"action": "quick_reply", "session_id": sid, "chat_id": int(cid_s), "msg_id": int(mid_s)}
                    await event.answer()
                    await event.respond("Введите текст ответа:")
                    return
                elif data == "cmd:toggle_human":
                    self.mailing_state["human_mode"] = not bool(self.mailing_state.get("human_mode", True))
                    self.save_mailing_state()
                    text, buttons = self.build_main_menu()
                elif data == "cmd:toggle_reply":
                    self.features_cfg["reply_notify"]["enabled"] = not bool(self.features_cfg["reply_notify"].get("enabled", True))
                    self.save_features_cfg()
                    text, buttons = self.build_main_menu()
                elif data == "cmd:start":
                    tasks = self.mailing_state.get("tasks", [])
                    self.schedule_tasks_jobs(tasks, self.mailing_state.get("account_id", "default"), bool(self.mailing_state.get("human_mode", True)))
                    self.mailing_state["is_running"] = True
                    self.save_mailing_state()
                    text, buttons = self.build_main_menu()
                elif data == "cmd:stop":
                    self._mailing_stop_event.set()
                    self.remove_mailing_jobs()
                    self.mailing_state["is_running"] = False
                    self.save_mailing_state()
                    text, buttons = self.build_main_menu()
                elif data == "cmd:once":
                    tasks = self.mailing_state.get("tasks", [])
                    await event.answer("⚡ Отправляю...")
                    sent, errs = await self.send_messages_async(tasks, self.mailing_state.get("account_id", "default"), bool(self.mailing_state.get("human_mode", True)), is_scheduled=False)
                    await self.notify_admins(f"⚡ Отправлено: {sent}, ошибок: {len(errs)}")
                    text, buttons = self.build_main_menu()
                else:
                    text, buttons = self.build_main_menu()
                await event.edit(text, buttons=buttons, parse_mode="html")
            except Exception as e:
                if "not modified" not in str(e).lower():
                    await event.answer(f"Ошибка: {str(e)[:120]}", alert=True)

    async def shutdown(self):
        self._mailing_stop_event.set()
        self.remove_mailing_jobs()
        self.remove_warmup_job()
        await self.stop_tg_bot()
        for client in list(self.active_clients.values()):
            try:
                if client.is_connected():
                    await client.disconnect()
            except Exception:
                pass
        self.active_clients.clear()
async def get_or_init_tenant(tenant_id: str, is_owner: bool = False) -> TenantContext:
    if tenant_id in tenants:
        return tenants[tenant_id]

    lock = get_tenant_init_lock(tenant_id)
    async with lock:
        if tenant_id in tenants:
            return tenants[tenant_id]

        t = TenantContext(tenant_id, is_owner=is_owner)
        tenants[tenant_id] = t
        await t.init_saved_clients()
        t.sync_warmup_job()

        if t.mailing_state.get("is_running") and t.mailing_state.get("tasks"):
            active = [
                x for x in t.mailing_state["tasks"]
                if x.get("enabled", True)
                and str(x.get("link", "")).strip()
                and str(x.get("text", "")).strip()
            ]
            if active:
                t.schedule_tasks_jobs(
                    t.mailing_state["tasks"],
                    t.mailing_state.get("account_id", "default"),
                    bool(t.mailing_state.get("human_mode", True)),
                )
                t.add_log(f"♻️ Рассылка автоматически возобновлена ({len(active)} чатов)")
            else:
                t.mailing_state["is_running"] = False
                t.save_mailing_state()
                t.add_log("⚠️ Рассылка не возобновлена: нет активных чатов")

        if t.bot_cfg.get("enabled") and t.bot_cfg.get("bot_token"):
            await t.start_tg_bot()
        return t


async def check_subscriptions_job():
    if BOT_ONLY:
        return
    for tid, t in list(tenants.items()):
        if t.is_owner:
            continue
        valid, reason = t.check_active_license()
        if not valid:
            if t.has_mailing_jobs():
                t._mailing_stop_event.set()
                t.remove_mailing_jobs()
                t.mailing_state["is_running"] = False
                t.save_mailing_state()
                t.add_log(f"⛔ Автостоп рассылки: {reason}")
                try:
                    await t.notify_admins(f"⛔ <b>Рассылка остановлена</b>\n{esc_html(reason)}")
                except Exception:
                    pass
            t.remove_warmup_job()
            if t.tg_bot_status == "running":
                await t.stop_tg_bot()


@asynccontextmanager
async def lifespan(app: FastAPI):
    print("🚀 Инициализация мультипользовательского сервера Telegram (FXT1337)...")
    migrate_legacy_to_owner()
    load_licenses_db()

    scheduler.start()
    scheduler.add_job(
        check_subscriptions_job, IntervalTrigger(minutes=5),
        id="global_license_check", max_instances=1, coalesce=True, misfire_grace_time=60,
    )

    async def _auth_cleanup_task():
        for t in list(tenants.values()):
            try:
                await t.cleanup_stale_auths()
            except Exception:
                pass

    scheduler.add_job(
        _auth_cleanup_task, IntervalTrigger(minutes=1),
        id="global_auth_cleanup", max_instances=1, coalesce=True,
    )

    seen_tenants = set()
    for lic in list(licenses_db.values()):
        tid = lic.get("tenant_id")
        if not tid or tid in seen_tenants:
            continue
        valid, _, _ = is_license_currently_active(lic)
        if lic.get("is_owner") or (valid and os.path.exists(os.path.join(TENANTS_DIR, tid))):
            seen_tenants.add(tid)
            try:
                await get_or_init_tenant(tid, is_owner=bool(lic.get("is_owner")))
            except Exception as e:
                print(f"⚠️ Ошибка инициализации тенанта {tid}: {e}")

    print(f"✅ Сервер готов! Загружено профилей: {len(tenants)}")
    yield

    scheduler.shutdown(wait=True)
    for tid, t in list(tenants.items()):
        try:
            await t.shutdown()
        except Exception:
            pass
    print("🛑 Сервер остановлен.")


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
LICENSE_EXEMPT_PATHS = {"/health", "/license/activate", "/license/status"}


@app.middleware("http")
async def verify_api_and_license(request: Request, call_next):
    client_key = request.headers.get("X-API-Key", "")
    if not hmac.compare_digest(client_key, API_SECRET):
        return JSONResponse(status_code=403, content={"detail": "Доступ запрещён"})
    if request.url.path in LICENSE_EXEMPT_PATHS:
        return await call_next(request)
    ip = get_client_ip(request)
    if is_ip_rate_limited(ip):
        return JSONResponse(status_code=429, content={"detail": "Слишком много попыток."})
    lic_key = request.headers.get("X-License-Key", "")
    hwid = request.headers.get("X-HWID", "")
    ok, code, msg, lic = validate_license_with_hwid(lic_key, hwid, allow_bind=False)
    if not ok or not lic:
        if code in ("invalid", "hwid_mismatch", "hwid_unbound"):
            record_failed_license_attempt(ip)
        return JSONResponse(status_code=402, content={"detail": msg, "license_error": code})
    clear_failed_license_attempts(ip)
    tenant = await get_or_init_tenant(lic["tenant_id"], is_owner=bool(lic.get("is_owner")))
    request.state.tenant = tenant
    request.state.license = lic
    return await call_next(request)


def get_req_tenant(request: Request) -> TenantContext:
    return request.state.tenant


class LicenseActivateRequest(BaseModel):
    license_key: str = Field(max_length=64)
    hwid: str = Field(max_length=64)


class Task(BaseModel):
    link: str = Field(max_length=2048)
    text: str = Field(max_length=4096)
    formatting: Optional[str] = Field(default="HTML", max_length=32)
    interval: Optional[str] = Field(default="Каждый час в 00 минут", max_length=80)
    enabled: Optional[bool] = True
    delete_previous: Optional[bool] = False


class MailingRequest(BaseModel):
    tasks: List[Task] = Field(min_length=1, max_length=500)
    account_id: Optional[str] = Field(default="default", max_length=64)
    human_mode: Optional[bool] = True


class AutoResponderConfig(BaseModel):
    enabled: bool
    text: str = Field(max_length=4096)
    delay_sec: Optional[int] = 3
    once_per_user: Optional[bool] = True


@app.get("/health")
async def health_check():
    return {"status": "ok"}


@app.get("/accounts")
async def get_accounts(request: Request):
    return {"accounts": get_req_tenant(request).get_visible_accounts()}


@app.get("/autoresponder")
async def get_autoresponder(request: Request):
    return get_req_tenant(request).autoresponder_cfg


@app.post("/autoresponder")
async def set_autoresponder(cfg: AutoResponderConfig, request: Request):
    t = get_req_tenant(request)
    t.autoresponder_cfg.update(cfg.model_dump())
    save_json(t.autoresponder_path, t.autoresponder_cfg)
    return {"success": True, "config": t.autoresponder_cfg}


@app.post("/start_mailing")
async def start_mailing(req: MailingRequest, request: Request):
    t = get_req_tenant(request)
    all_tasks = [task.model_dump() for task in req.tasks]
    resolved_id, _ = t.resolve_client(req.account_id)
    t.mailing_state["tasks"] = all_tasks
    t.mailing_state["account_id"] = resolved_id
    t.mailing_state["human_mode"] = bool(req.human_mode)
    t.mailing_state["is_running"] = True
    t.save_mailing_state()
    t.schedule_tasks_jobs(all_tasks, resolved_id, bool(req.human_mode))
    return {"success": True}


@app.post("/stop_mailing")
async def stop_mailing(request: Request):
    t = get_req_tenant(request)
    t._mailing_stop_event.set()
    t.remove_mailing_jobs()
    t.mailing_state["is_running"] = False
    t.save_mailing_state()
    return {"success": True}


async def run_bot_only():
    print("🚀 Запуск FXT1337 в автономном режиме (только Telegram-бот)...")
    migrate_legacy_to_owner()
    load_licenses_db()

    scheduler.start()
    scheduler.add_job(
        check_subscriptions_job,
        IntervalTrigger(minutes=5),
        id="global_license_check",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=60,
    )

    owner_lic = next((l for l in licenses_db.values() if l.get("is_owner")), None)
    tid = owner_lic["tenant_id"] if owner_lic else "owner"
    tenant = await get_or_init_tenant(tid, is_owner=True)

    token = (
        os.environ.get("FXT_BOT_TOKEN")
        or os.environ.get("FXT_ADMIN_BOT_TOKEN")
        or tenant.bot_cfg.get("bot_token")
    )
    if token:
        tenant.bot_cfg["enabled"] = True
        tenant.bot_cfg["bot_token"] = token.strip()
        tenant.save_bot_cfg()
        ok, detail = await tenant.start_tg_bot()
        print(f"🤖 Статус бота: {ok} — {detail}")
    else:
        print("❌ Не задан токен бота (FXT_BOT_TOKEN / FXT_ADMIN_BOT_TOKEN / bot_config.json)")
        return

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    await stop_event.wait()
    scheduler.shutdown(wait=False)
    await tenant.shutdown()


if __name__ == "__main__":
    if BOT_ONLY:
        asyncio.run(run_bot_only())
    else:
        import uvicorn
        uvicorn.run(
            app,
            host="127.0.0.1",
            port=int(os.environ.get("FXT_PORT", "8000")),
            proxy_headers=True,
            forwarded_allow_ips="127.0.0.1",
        )

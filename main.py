import os
import re
import time
import asyncio
import logging
import secrets
import string
import datetime
import urllib.request
from threading import Thread
from flask import Flask
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.types import MessageEntityBold
from telethon.errors import (
    SessionPasswordNeededError,
    FloodWaitError,
    AuthKeyUnregisteredError,
    UserDeactivatedError,
    UserDeactivatedBanError,
    ChatWriteForbiddenError,
)
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    filters,
)
import database as db

app_web = Flask(__name__)


@app_web.route("/")
def home_web():
    return "💎 FARKETMEZDA PLATINUM REKLAM BOTU AKTİF!"


@app_web.route("/health")
def health_web():
    return "OK", 200


def run_web():
    port = int(os.environ.get("PORT", 10000))
    app_web.run(host="0.0.0.0", port=port, use_reloader=False)


def _keep_alive_worker():
    port = int(os.environ.get("PORT", 10000))
    render_url = os.environ.get("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
    target_url = f"{render_url}/health" if render_url else f"http://127.0.0.1:{port}/health"
    while True:
        try:
            time.sleep(180)
            req = urllib.request.Request(target_url, method="GET")
            with urllib.request.urlopen(req, timeout=5):
                pass
        except Exception:
            pass


logging.basicConfig(level=logging.INFO)
log = logging.getLogger("farketmezda")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("telegram").setLevel(logging.WARNING)
logging.getLogger("telethon.network.mtprotosender").setLevel(logging.WARNING)

BOT_TOKEN = os.environ["BOT_TOKEN"]
API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
ADMIN_ID = int(os.environ["ADMIN_ID"])

clients, pending, tasks, blacklisted_groups, failed_reports_cache = {}, {}, {}, {}, {}
restricted_groups_by_account: dict[str, dict[str, dict[str, str]]] = {}
_active_single_accounts: set[str] = set()
_explicitly_stopped_users: set[int] = set()
_user_last_chat_id: dict[int, int] = {}

# KEY bazlı hesap limiti, kullanıcı limiti ve key çıkış/devir kayıtları
_key_account_limits: dict[str, int] = {}
_key_metadata_cache: dict[str, dict] = {}
_user_account_limits: dict[int, int] = {}
_user_active_keys: dict[int, str] = {}
_released_keys_remaining_sec: dict[str, dict] = {}


def is_admin(uid):
    return int(uid) == ADMIN_ID


def has_valid_access(uid):
    return is_admin(uid) or db.license_valid(uid, ADMIN_ID)


def parse_bold_markdown_and_entities(raw_text: str):
    """
    Metindeki **kalın** ifadeleri temiz metne çevirirken tam karakter/UTF-16
    offset ve length hesaplayarak MessageEntityBold listesi üretir.
    """
    if not raw_text:
        return "", []

    clean_chars = []
    bold_spans = []
    i = 0
    n = len(raw_text)

    while i < n:
        if raw_text[i:i + 2] == "**":
            close_idx = raw_text.find("**", i + 2)
            if close_idx != -1 and close_idx > i + 2:
                inner = raw_text[i + 2:close_idx]
                start_clean_idx = len(clean_chars)
                clean_chars.extend(list(inner))
                end_clean_idx = len(clean_chars)
                bold_spans.append((start_clean_idx, end_clean_idx))
                i = close_idx + 2
                continue
        clean_chars.append(raw_text[i])
        i += 1

    clean_text = "".join(clean_chars)

    def _utf16_len(s: str) -> int:
        return len(s.encode("utf-16-le")) // 2

    entities = []
    for start_idx, end_idx in bold_spans:
        offset_16 = _utf16_len(clean_text[:start_idx])
        length_16 = _utf16_len(clean_text[start_idx:end_idx])
        if length_16 > 0:
            entities.append(MessageEntityBold(offset=offset_16, length=length_16))

    return clean_text, entities


def clean_bold_stars(raw_text: str) -> str:
    clean_text, _ = parse_bold_markdown_and_entities(raw_text)
    return clean_text


def _sanitize_notify_text(raw: str) -> str:
    txt = str(raw or "").replace("`", "'").replace("*", "").replace("_", "-")
    return txt[:600]


def _is_connection_drop_error(err: Exception) -> bool:
    if isinstance(err, (ConnectionError, TimeoutError, OSError, asyncio.TimeoutError, asyncio.IncompleteReadError)):
        return True
    msg = str(err or "").lower()
    return any(
        token in msg
        for token in (
            "server closed the connection",
            "connection closed",
            "receiving data",
            "disconnected",
            "connection reset",
            "broken pipe",
            "timed out",
            "timeout",
            "cannot send requests while disconnected",
            "incompletereaderror",
            "automatic reconnection failed",
            "expected bytes",
        )
    )


def _is_write_restricted_error(err: Exception) -> bool:
    if isinstance(err, ChatWriteForbiddenError):
        return True
    msg = str(err or "").lower()
    return any(
        token in msg
        for token in (
            "chatwriteforbidden",
            "you can't write in this chat",
            "write is forbidden",
            "user is banned in the channel",
            "chat_send_plain_forbidden",
            "chat_guest_send_forbidden",
            "channel_private",
        )
    )


def _add_restricted_group(s_name: str, group_id: str, title: str, reason: str):
    acc_map = restricted_groups_by_account.setdefault(s_name, {})
    acc_map[str(group_id)] = {
        "title": title or str(group_id),
        "reason": _sanitize_notify_text(reason),
    }


def _remove_restricted_group(s_name: str, group_id: str) -> bool:
    acc_map = restricted_groups_by_account.get(s_name)
    if not acc_map:
        return False
    return acc_map.pop(str(group_id), None) is not None


def _set_single_account_state(s_name: str, active: bool):
    if active:
        _active_single_accounts.add(s_name)
    else:
        _active_single_accounts.discard(s_name)
    for fn_name in ("set_account_running", "set_session_running"):
        fn = getattr(db, fn_name, None)
        if callable(fn):
            try:
                fn(s_name, 1 if active else 0)
                return
            except Exception:
                pass


def _get_running_single_accounts_for_user(uid: int) -> list[str]:
    found = set()
    for fn_name in ("get_running_sessions_db", "get_running_accounts_db", "get_active_sessions_db"):
        fn = getattr(db, fn_name, None)
        if callable(fn):
            try:
                rows = fn(uid) or []
                for r in rows:
                    if isinstance(r, (tuple, list)) and r:
                        found.add(str(r[0]))
                    elif isinstance(r, dict) and r.get("session_name"):
                        found.add(str(r["session_name"]))
                    elif isinstance(r, str):
                        found.add(r)
            except Exception:
                pass
    try:
        user_sessions = db.get_user_sessions_db(uid) or []
        for row in user_sessions:
            s_name = str(row[0])
            if s_name in _active_single_accounts:
                found.add(s_name)
            elif len(row) >= 4 and row[3] in (1, True, "1"):
                found.add(s_name)
    except Exception:
        pass
    return list(found)


def _safe_create_license(code: str, days: int, note: str, account_limit: int):
    lim = max(1, int(account_limit))
    days_int = max(1, int(days))
    _key_account_limits[code] = lim
    _key_account_limits[code.upper()] = lim
    _key_metadata_cache[code.upper()] = {
        "code": code,
        "note": note or "İsimsiz",
        "duration_days": days_int,
        "account_limit": lim,
        "created_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
        "is_used": False,
        "used_by": None,
    }
    for kwargs in (
        {"note": note, "account_limit": lim},
        {"note": note, "max_accounts": lim},
        {"note": note},
    ):
        try:
            db.create_license(code, days_int, **kwargs)
            return
        except TypeError:
            continue
    db.create_license(code, days_int)


def _get_all_licenses_merged() -> list[dict]:
    merged: dict[str, dict] = {}
    for key_u, meta in _key_metadata_cache.items():
        merged[key_u.upper()] = dict(meta)

    try:
        rows = db.list_licenses() or []
        for r in rows:
            if not isinstance(r, dict):
                continue
            c = str(r.get("code") or "").strip()
            if not c:
                continue
            key_u = c.upper()
            base = merged.get(key_u, {})
            lim = _get_key_account_limit(r)
            dur = r.get("duration_days")
            try:
                dur_int = int(dur) if dur is not None else int(base.get("duration_days", 0))
            except Exception:
                dur_int = int(base.get("duration_days", 0))

            merged[key_u] = {
                "code": c,
                "note": r.get("note") or base.get("note") or "İsimsiz",
                "duration_days": dur_int,
                "account_limit": lim,
                "is_used": bool(r.get("is_used", base.get("is_used", False))),
                "used_by": r.get("used_by") or r.get("user_id") or r.get("owner_id") or base.get("used_by"),
                "created_at": r.get("created_at") or base.get("created_at", ""),
            }
    except Exception:
        pass

    return list(merged.values())


def _get_key_account_limit(key_row: dict) -> int:
    code = str((key_row or {}).get("code") or "")
    if code in _key_account_limits:
        return max(1, int(_key_account_limits[code]))
    if code.upper() in _key_account_limits:
        return max(1, int(_key_account_limits[code.upper()]))
    for field in ("account_limit", "max_accounts", "session_limit", "limit"):
        val = (key_row or {}).get(field)
        if val is not None and str(val).strip() != "":
            try:
                return max(1, int(val))
            except Exception:
                pass
    return 1


def _get_user_account_limit(uid: int) -> int:
    uid_int = int(uid)
    if is_admin(uid_int):
        return 999999

    if uid_int in _user_account_limits:
        return max(1, int(_user_account_limits[uid_int]))

    for fn_name in ("get_user_account_limit", "get_account_limit", "get_max_accounts"):
        fn = getattr(db, fn_name, None)
        if callable(fn):
            try:
                val = fn(uid_int)
                if val is not None and int(val) > 0:
                    _user_account_limits[uid_int] = int(val)
                    return int(val)
            except Exception:
                pass

    try:
        u_info = db.get_user(uid_int) or {}
        for field in ("account_limit", "max_accounts", "session_limit"):
            if u_info.get(field) is not None and int(u_info[field]) > 0:
                _user_account_limits[uid_int] = int(u_info[field])
                return int(u_info[field])
    except Exception:
        pass

    try:
        rows = _get_all_licenses_merged()
        for r in rows:
            used_by = r.get("used_by")
            if r.get("is_used") and used_by is not None and str(used_by) == str(uid_int):
                lim = _get_key_account_limit(r)
                _user_account_limits[uid_int] = lim
                return lim
    except Exception:
        pass

    return 1


def _set_user_limit_value(uid: int, lim: int):
    final_lim = max(1, int(lim))
    _user_account_limits[int(uid)] = final_lim
    for fn_name in ("set_user_account_limit", "set_account_limit"):
        fn = getattr(db, fn_name, None)
        if callable(fn):
            try:
                fn(int(uid), final_lim)
                break
            except Exception:
                pass


def _update_key_and_user_account_limit(raw_input: str) -> tuple[str, int]:
    """
    KEY veya KullanıcıID üzerinden hesap limitini artırır (+1, 1), düşürür (-1)
    veya doğrudan eşitler (=3). En az 1 hesap sınırı uygulanır.
    """
    txt = (raw_input or "").strip()
    if not txt:
        raise ValueError("Lütfen KEY kodu ve limit bilgisini yazın.")

    parts = [p.strip() for p in txt.split(",")]
    first_tok = parts[0]
    limit_arg = parts[1] if len(parts) >= 2 and parts[1] else "+1"

    def _compute_new_limit(cur_val: int, arg_str: str) -> int:
        s = (arg_str or "").strip()
        if s.startswith("="):
            val = int(s[1:].strip())
            if val <= 0:
                raise ValueError("Hesap limiti 1 veya daha büyük olmalıdır.")
            return max(1, val)
        if s.startswith("+") or s.startswith("-"):
            delta = int(s)
            return max(1, int(cur_val) + delta)
        delta = int(s)
        if delta == 0:
            raise ValueError("Değişim değeri 0 olamaz.")
        return max(1, int(cur_val) + delta)

    if first_tok.isdigit():
        target_uid = int(first_tok)
        cur_lim = _get_user_account_limit(target_uid)
        new_lim = _compute_new_limit(cur_lim, limit_arg)
        _set_user_limit_value(target_uid, new_lim)
        active_k = _user_active_keys.get(target_uid)
        if active_k:
            _key_account_limits[active_k] = new_lim
            _key_account_limits[active_k.upper()] = new_lim
            if active_k.upper() in _key_metadata_cache:
                _key_metadata_cache[active_k.upper()]["account_limit"] = new_lim
        return f"Kullanıcı `{target_uid}`" + (f" (KEY `{active_k}`)" if active_k else ""), new_lim

    key_code = first_tok.upper()

    if key_code in _released_keys_remaining_sec:
        tr = _released_keys_remaining_sec[key_code]
        cur_lim = max(1, int(tr.get("account_limit") or 1))
        new_lim = _compute_new_limit(cur_lim, limit_arg)
        tr["account_limit"] = new_lim
        _key_account_limits[key_code] = new_lim
        if key_code in _key_metadata_cache:
            _key_metadata_cache[key_code]["account_limit"] = new_lim
        return f"Devir KEY `{key_code}`", new_lim

    if key_code in _user_active_keys and _user_active_keys[key_code]:
        u_id = int(_user_active_keys[key_code])
        cur_lim = max(1, int(_key_account_limits.get(key_code) or _get_user_account_limit(u_id)))
        new_lim = _compute_new_limit(cur_lim, limit_arg)
        _key_account_limits[key_code] = new_lim
        _set_user_limit_value(u_id, new_lim)
        if key_code in _key_metadata_cache:
            _key_metadata_cache[key_code]["account_limit"] = new_lim
        return f"KEY `{key_code}` (Kullanıcı `{u_id}`)", new_lim

    all_rows = _get_all_licenses_merged()
    for r in all_rows:
        if str(r.get("code") or "").strip().upper() == key_code:
            cur_lim = _get_key_account_limit(r)
            new_lim = _compute_new_limit(cur_lim, limit_arg)
            _key_account_limits[key_code] = new_lim
            r["account_limit"] = new_lim
            if key_code in _key_metadata_cache:
                _key_metadata_cache[key_code]["account_limit"] = new_lim
            used_by = r.get("used_by")
            if used_by is not None and str(used_by).isdigit():
                u_id = int(used_by)
                _user_active_keys[u_id] = key_code
                _set_user_limit_value(u_id, new_lim)
                return f"KEY `{key_code}` (Kullanıcı `{u_id}`)", new_lim
            return f"KEY `{key_code}`", new_lim

    raise ValueError(f"`{key_code}` koduna ait bir KEY bulunamadı.")


def _can_user_add_more_accounts(uid: int) -> tuple[bool, int, int]:
    uid_int = int(uid)
    sessions = db.get_user_sessions_db(uid_int) or []
    current_count = len(sessions)
    limit = _get_user_account_limit(uid_int)
    if is_admin(uid_int):
        return True, current_count, limit
    return current_count < limit, current_count, limit


def _parse_expiry_dt(expiry_val) -> datetime.datetime | None:
    if not expiry_val:
        return None
    if isinstance(expiry_val, datetime.datetime):
        return expiry_val
    s = str(expiry_val).strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.datetime.strptime(s, fmt)
        except ValueError:
            continue
    try:
        return datetime.datetime.fromisoformat(s)
    except Exception:
        return None


def _format_expiry_text(uid: int) -> str:
    if is_admin(uid):
        return "👑 Sınırsız Yönetici Yetkisi"
    try:
        expiry = db.get_user_expiry(uid)
        exp_dt = _parse_expiry_dt(expiry)
        if not exp_dt:
            return "Süre Bulunmuyor ❌"
        remaining = exp_dt - datetime.datetime.now()
        if remaining.total_seconds() > 0:
            days = remaining.days
            hours = remaining.seconds // 3600
            return f"🟢 Aktif ({days} Gün, {hours} Saat Kaldı)"
        return "🔴 Süresi Dolmuş"
    except Exception:
        return "🟢 Aktif"


def _extend_user_license_days(target_uid: int, extra_days: int) -> str:
    uid_int = int(target_uid)
    days_int = int(extra_days)
    db.ensure_user(uid_int, None)

    applied = False
    for fn_name in ("add_license_time_db", "extend_license_db", "add_license_days"):
        fn = getattr(db, fn_name, None)
        if callable(fn):
            try:
                fn(uid_int, days_int)
                applied = True
                break
            except Exception:
                pass

    if not applied:
        for fn_name in ("set_user_expiry", "update_user_expiry"):
            fn = getattr(db, fn_name, None)
            if callable(fn):
                try:
                    cur_exp = _parse_expiry_dt(db.get_user_expiry(uid_int))
                    base_dt = cur_exp if (cur_exp and cur_exp > datetime.datetime.now()) else datetime.datetime.now()
                    new_dt = base_dt + datetime.timedelta(days=days_int)
                    fn(uid_int, new_dt.strftime("%Y-%m-%d %H:%M:%S"))
                    break
                except Exception:
                    pass

    return _format_expiry_text(uid_int)


def _update_user_license_days(target_uid: int, days_arg: str) -> str:
    uid_int = int(target_uid)
    db.ensure_user(uid_int, None)
    raw = (days_arg or "").strip()
    is_exact = raw.startswith("=")
    num_val = int(raw[1:].strip() if is_exact else raw)
    if num_val <= 0:
        raise ValueError("Gün sayısı 1 veya daha büyük olmalıdır.")

    if is_exact:
        new_dt = datetime.datetime.now() + datetime.timedelta(days=num_val)
        for fn_name in ("set_user_expiry", "update_user_expiry"):
            fn = getattr(db, fn_name, None)
            if callable(fn):
                try:
                    fn(uid_int, new_dt.strftime("%Y-%m-%d %H:%M:%S"))
                    return _format_expiry_text(uid_int)
                except Exception:
                    pass
        _clear_user_license_on_release(uid_int)
        return _extend_user_license_days(uid_int, num_val)

    return _extend_user_license_days(uid_int, num_val)


def _resolve_target_from_key_or_input(raw_text: str) -> tuple[str, int | None, str, str]:
    """
    Yönetici süre güncellemesinde yalnızca KEY kodunu (örn: FKD-ABC123),
    KEY,Gün / KEY,=Gün veya KullanıcıID,Gün / KullanıcıID,=Gün girişlerini çözümler.
    Döndürür: (etiket, target_uid_veya_None, days_arg, key_kodu_veya_bos)
    """
    txt = (raw_text or "").strip()
    if not txt:
        raise ValueError("Lütfen KEY kodunu veya süreyi yazın.")

    parts = [p.strip() for p in txt.split(",")]
    first_tok = parts[0]

    if len(parts) == 1:
        if re.fullmatch(r"[+=]?\d+", first_tok):
            candidates = []
            for k_code, u_id in _user_active_keys.items():
                if u_id and not is_admin(u_id):
                    candidates.append((int(u_id), k_code))
            if len(candidates) == 1:
                u_id, k_code = candidates[0]
                return f"KEY `{k_code}` (Kullanıcı `{u_id}`)", u_id, first_tok, k_code
            raise ValueError(
                "Birden fazla kullanıcı/KEY bulunduğu için KEY kodunu da yazın. Örnek: `FKD-XXXXXXXXXX` veya `FKD-XXXXXXXXXX,15`"
            )
        key_code = first_tok.upper()
        days_arg = "15"
    else:
        if first_tok.isdigit():
            target_uid = int(first_tok)
            days_arg = parts[1]
            k_code = _user_active_keys.get(target_uid, "")
            return f"Kullanıcı `{target_uid}`", target_uid, days_arg, k_code
        key_code = first_tok.upper()
        days_arg = parts[1] if len(parts) >= 2 and parts[1] else "15"

    if key_code in _released_keys_remaining_sec:
        tr = _released_keys_remaining_sec[key_code]
        raw_d = days_arg.strip()
        is_exact = raw_d.startswith("=")
        num_d = int(raw_d[1:].strip() if is_exact else raw_d)
        if num_d <= 0:
            raise ValueError("Gün sayısı 1 veya daha büyük olmalıdır.")
        add_sec = float(num_d) * 86400.0
        if is_exact:
            tr["remaining_sec"] = add_sec
        else:
            tr["remaining_sec"] = max(0.0, float(tr.get("remaining_sec") or 0.0)) + add_sec
        rem_d = int(tr["remaining_sec"] // 86400)
        rem_h = int((tr["remaining_sec"] % 86400) // 3600)
        return f"Devir KEY `{key_code}`", None, f"Kalan: {rem_d} Gün, {rem_h} Saat", key_code

    if key_code in _user_active_keys and _user_active_keys[key_code]:
        u_id = int(_user_active_keys[key_code])
        return f"KEY `{key_code}` (Kullanıcı `{u_id}`)", u_id, days_arg, key_code

    all_rows = _get_all_licenses_merged()
    for r in all_rows:
        if str(r.get("code") or "").strip().upper() == key_code:
            used_by = r.get("used_by")
            if used_by is not None and str(used_by).isdigit():
                u_id = int(used_by)
                _user_active_keys[u_id] = key_code
                return f"KEY `{key_code}` (Kullanıcı `{u_id}`)", u_id, days_arg, key_code
            raw_d = days_arg.strip()
            is_exact = raw_d.startswith("=")
            num_d = int(raw_d[1:].strip() if is_exact else raw_d)
            if num_d <= 0:
                raise ValueError("Gün sayısı 1 veya daha büyük olmalıdır.")
            cur_dur = int(r.get("duration_days") or 0)
            new_dur = num_d if is_exact else (cur_dur + num_d)
            r["duration_days"] = new_dur
            if key_code in _key_metadata_cache:
                _key_metadata_cache[key_code]["duration_days"] = new_dur
            return f"KEY `{key_code}` (Henüz Kullanılmadı)", None, f"Yeni Süre: {new_dur} Gün", key_code

    raise ValueError(f"`{key_code}` koduna bağlı aktif bir KEY veya kullanıcı bulunamadı.")


def _apply_seconds_to_user_license(target_uid: int, seconds_to_add: float):
    uid_int = int(target_uid)
    sec_float = max(60.0, float(seconds_to_add))
    db.ensure_user(uid_int, None)

    cur_exp = _parse_expiry_dt(db.get_user_expiry(uid_int))
    base_dt = cur_exp if (cur_exp and cur_exp > datetime.datetime.now()) else datetime.datetime.now()
    new_dt = base_dt + datetime.timedelta(seconds=sec_float)

    for fn_name in ("set_user_expiry", "update_user_expiry"):
        fn = getattr(db, fn_name, None)
        if callable(fn):
            try:
                fn(uid_int, new_dt.strftime("%Y-%m-%d %H:%M:%S"))
                return new_dt
            except Exception:
                pass

    days_ceil = max(1, int((sec_float + 86399) // 86400))
    for fn_name in ("add_license_time_db", "extend_license_db", "add_license_days"):
        fn = getattr(db, fn_name, None)
        if callable(fn):
            try:
                fn(uid_int, days_ceil)
                return new_dt
            except Exception:
                pass
    return new_dt


def _clear_user_license_on_release(uid: int):
    uid_int = int(uid)
    for fn_name in ("set_user_expiry", "update_user_expiry"):
        fn = getattr(db, fn_name, None)
        if callable(fn):
            try:
                past_dt = (datetime.datetime.now() - datetime.timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
                fn(uid_int, past_dt)
                return
            except Exception:
                pass
    try:
        db.set_user(uid_int, is_running=0)
    except Exception:
        pass


def _release_key_for_user(uid: int) -> tuple[bool, str]:
    uid_int = int(uid)
    exp_dt = _parse_expiry_dt(db.get_user_expiry(uid_int))
    remaining_sec = 0.0
    if exp_dt:
        diff = (exp_dt - datetime.datetime.now()).total_seconds()
        if diff > 0:
            remaining_sec = diff

    if remaining_sec <= 0:
        return False, "Çıkış yapılabilecek aktif veya kalan süreli bir lisansınız bulunmuyor."

    user_lim = _get_user_account_limit(uid_int)
    matched_code = _user_active_keys.pop(uid_int, None)
    note_txt = "KEY"
    duration_days = max(1, int((remaining_sec + 86399) // 86400))

    try:
        rows = _get_all_licenses_merged()
        for r in rows:
            c = str(r.get("code") or "").strip()
            used_by = r.get("used_by")
            if (matched_code and c.upper() == matched_code.upper()) or (
                r.get("is_used") and used_by is not None and str(used_by) == str(uid_int)
            ):
                matched_code = c
                note_txt = r.get("note") or note_txt
                user_lim = _get_key_account_limit(r)
                for fn_name in ("release_license", "unassign_license", "reset_license"):
                    fn = getattr(db, fn_name, None)
                    if callable(fn):
                        try:
                            fn(c)
                        except Exception:
                            pass
                break
    except Exception:
        pass

    if not matched_code:
        matched_code = "DEVIR-" + "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(8))
        try:
            _safe_create_license(matched_code, duration_days, note_txt, user_lim)
        except Exception:
            pass

    _released_keys_remaining_sec[matched_code.upper()] = {
        "code": matched_code,
        "remaining_sec": remaining_sec,
        "account_limit": user_lim,
        "note": note_txt,
    }
    _key_account_limits[matched_code] = user_lim
    _key_account_limits[matched_code.upper()] = user_lim
    _user_account_limits.pop(uid_int, None)

    try:
        sessions = db.get_user_sessions_db(uid_int) or []
        for s_row in sessions:
            s_name = str(s_row[0])
            restricted_groups_by_account.pop(s_name, None)
            _set_single_account_state(s_name, False)
            try:
                db.delete_session_db(s_name)
            except Exception:
                pass
    except Exception:
        pass

    _clear_user_license_on_release(uid_int)
    rem_days = int(remaining_sec // 86400)
    rem_hours = int((remaining_sec % 86400) // 3600)
    return True, (
        f"🔓 **KEY Çıkışı Tamamlandı!**\n\n"
        f"• KEY Kodu: `{matched_code}`\n"
        f"• Aktarılan Kalan Süre: **{rem_days} Gün, {rem_hours} Saat**\n"
        f"• Hesap Limiti: **{user_lim} Hesap**\n\n"
        f"Yeni hesabına geçip **🔑 KEY Aktif Et** menüsünden bu KEY'i girerek kalan süreni kullanmaya devam edebilirsin."
    )


def _sync_user_limit_and_transferred_time_on_redeem(uid: int, code_text: str):
    uid_int = int(uid)
    clean_code = (code_text or "").strip().upper()
    transferred = _released_keys_remaining_sec.pop(clean_code, None)

    lim = None
    if transferred and transferred.get("account_limit"):
        lim = transferred["account_limit"]
    if lim is None:
        lim = _key_account_limits.get(clean_code) or _key_account_limits.get((code_text or "").strip())
    if lim is None:
        try:
            for r in _get_all_licenses_merged():
                if str(r.get("code", "")).strip().upper() == clean_code:
                    lim = _get_key_account_limit(r)
                    break
        except Exception:
            pass

    final_lim = max(1, int(lim if lim is not None else 1))
    _set_user_limit_value(uid_int, final_lim)
    _user_active_keys[uid_int] = clean_code
    _user_active_keys[clean_code] = uid_int

    if clean_code in _key_metadata_cache:
        _key_metadata_cache[clean_code]["is_used"] = True
        _key_metadata_cache[clean_code]["used_by"] = uid_int

    if transferred and float(transferred.get("remaining_sec") or 0) > 0:
        _apply_seconds_to_user_license(uid_int, float(transferred["remaining_sec"]))


async def _build_licensed_users_report() -> str:
    lines = ["📊 **TÜM KEY'LER, İSİMLER VE KALAN SÜRELER**\n"]
    all_keys = _get_all_licenses_merged()

    if all_keys:
        lines.append("🔑 **Oluşturulan / Verilen Tüm KEY'ler:**")
        for r in all_keys[:25]:
            k_code = str(r.get("code") or "-")
            note_txt = str(r.get("note") or "İsimsiz")
            dur_days = r.get("duration_days", 0)
            lim_cnt = _get_key_account_limit(r)
            used_by = r.get("used_by")
            is_used = bool(r.get("is_used"))

            if used_by is not None and str(used_by).isdigit():
                u_int = int(used_by)
                exp_txt = _format_expiry_text(u_int)
                try:
                    sess_cnt = len(db.get_user_sessions_db(u_int) or [])
                except Exception:
                    sess_cnt = 0
                durum_satiri = f"Kullanıcı `{u_int}` | {exp_txt} | Eklenen Hesap: `{sess_cnt}/{lim_cnt}`"
            elif k_code.upper() in _released_keys_remaining_sec:
                tr = _released_keys_remaining_sec[k_code.upper()]
                rem_d = int(float(tr.get("remaining_sec", 0)) // 86400)
                rem_h = int((float(tr.get("remaining_sec", 0)) % 86400) // 3600)
                durum_satiri = f"Devre Hazır ({rem_d} Gün, {rem_h} Saat Kaldı) | Hesap Limiti: `{lim_cnt}`"
            elif is_used:
                durum_satiri = f"Kullanıldı ({dur_days} Günlük) | Hesap Limiti: `{lim_cnt}`"
            else:
                durum_satiri = f"Henüz Kullanılmadı ({dur_days} Günlük) | Hesap Limiti: `{lim_cnt}`"

            lines.append(
                f"• İsim/Not: **{note_txt}** | Süre: **{dur_days} Gün** | Hesap Limiti: **{lim_cnt} Hesap**\n"
                f"  KEY: `{k_code}` | Durum: {durum_satiri}"
            )
    else:
        lines.append("Henüz kayıtlı KEY bulunmuyor.")

    lines.append("\n👤 **Aktif / Süreli Kullanıcılar:**")
    users = []
    for fn_name in ("get_all_users", "list_users"):
        fn = getattr(db, fn_name, None)
        if callable(fn):
            try:
                raw_u = fn() or []
                for item in raw_u:
                    if isinstance(item, (tuple, list)) and item:
                        users.append({"user_id": item[0]})
                    elif isinstance(item, dict) and (item.get("user_id") or item.get("id")):
                        users.append({"user_id": item.get("user_id") or item.get("id")})
                    elif isinstance(item, (int, str)) and str(item).isdigit():
                        users.append({"user_id": int(item)})
                break
            except Exception:
                pass

    user_lines = []
    for u in users:
        u_int = int(u["user_id"])
        if is_admin(u_int):
            continue
        exp_dt = _parse_expiry_dt(db.get_user_expiry(u_int))
        if exp_dt:
            exp_txt = _format_expiry_text(u_int)
            k_code = _user_active_keys.get(u_int, "-")
            lim_cnt = _get_user_account_limit(u_int)
            try:
                sess_cnt = len(db.get_user_sessions_db(u_int) or [])
            except Exception:
                sess_cnt = 0
            user_lines.append(
                f"• ID: `{u_int}` | {exp_txt} | Hesap: `{sess_cnt}/{lim_cnt}` | KEY: `{k_code}`"
            )

    if user_lines:
        lines.extend(user_lines[:20])
    else:
        lines.append("Aktif süreli kullanıcı bulunmuyor.")

    return "\n".join(lines)


async def _notify_issue(context, chat_id, message: str):
    if not context or not chat_id:
        return
    try:
        await context.bot.send_message(chat_id=chat_id, text=message[:3900])
    except Exception:
        pass


async def _notify_error(
    context,
    chat_id,
    stage: str,
    exc: Exception,
    action_note: str = "Bağlantı yenilendi, reklama kaldığı yerden kesintisiz devam ediliyor.",
):
    err_type = type(exc).__name__ if exc else "Error"
    err_detail = _sanitize_notify_text(exc)
    msg = (
        f"⚠️ ŞU SORUN ÇIKTI ({_sanitize_notify_text(stage)}):\n"
        f"Hata: {err_type}\n"
        f"Detay: {err_detail}\n"
        f"Durum: {_sanitize_notify_text(action_note)}"
    )
    await _notify_issue(context, chat_id, msg)


async def _notify_admin_start_command(context, user):
    if not context or not user or is_admin(user.id):
        return
    full_name = f"{user.first_name or ''} {user.last_name or ''}".strip() or "İsimsiz"
    uname_str = f"@{user.username}" if user.username else "Kullanıcı Adı Yok"
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    msg = (
        f"🟢 **BİR KULLANICI BOTA START VERDİ**\n\n"
        f"• Ad Soyad: **{full_name}**\n"
        f"• Kullanıcı Adı: `{uname_str}`\n"
        f"• Kullanıcı ID: `{user.id}`\n"
        f"• Tarih / Saat: `{now_str}`"
    )
    try:
        await context.bot.send_message(chat_id=ADMIN_ID, text=msg, parse_mode="Markdown")
    except Exception:
        pass


def get_keyboard(uid):
    rows = [
        [InlineKeyboardButton("💎 ABONELİK & FİYATLAR", callback_data="pricing_panel")],
        [
            InlineKeyboardButton("➕ Hesap Ekle", callback_data="add"),
            InlineKeyboardButton("👤 Hesaplarım", callback_data="accounts"),
        ],
        [InlineKeyboardButton("▶️ Başlat / ⏹ Durdur", callback_data="start_stop_menu")],
        [InlineKeyboardButton("📩 Hesaba Özel Metin & Süreler", callback_data="account_config_menu")],
        [InlineKeyboardButton("🚧 Yazılamayan / Muteli Gruplar", callback_data="restricted_groups_menu")],
        [InlineKeyboardButton("📊 Başarısız Raporlar", callback_data="failed_reports")],
        [InlineKeyboardButton("📖 Kurulum & Ödeme Rehberi", callback_data="guide_menu")],
        [
            InlineKeyboardButton("🚫 Genel Grup Engel", callback_data="blacklist"),
            InlineKeyboardButton("🔑 KEY Aktif Et", callback_data="redeem"),
        ],
        [InlineKeyboardButton("🔓 KEY Çıkışı / Devret", callback_data="release_key_menu")],
        [InlineKeyboardButton("💬 Canlı Destek", url="https://t.me/farketmezda")],
    ]
    if is_admin(uid):
        rows.append([InlineKeyboardButton("👑 YÖNETİCİ LİSANS İPTAL & İSİMLİ KEY ÜRET", callback_data="admin")])
    return InlineKeyboardMarkup(rows)


def sub_menu_keyboard():
    return InlineKeyboardMarkup([[InlineKeyboardButton("⬅ Geri / Ana Menü", callback_data="home")]])


def admin_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("➕ İsimli KEY Üret", callback_data="key_create"),
            InlineKeyboardButton("⏳ Süre Güncelle", callback_data="extend_user_time"),
        ],
        [
            InlineKeyboardButton("🔢 Hesap Limiti Yönet", callback_data="manage_key_limit"),
            InlineKeyboardButton("📊 Kalan Süreler", callback_data="admin_remaining_times"),
        ],
        [
            InlineKeyboardButton("📋 KEY Listesi & Sahipleri", callback_data="key_list"),
            InlineKeyboardButton("📢 Duyuru Geç", callback_data="admin_broadcast"),
        ],
        [InlineKeyboardButton("⬅ Ana Menü", callback_data="home")],
    ])


async def show_home(update, context):
    uid = update.effective_user.id
    username = update.effective_user.username
    if update.effective_chat:
        _user_last_chat_id[int(uid)] = int(update.effective_chat.id)

    asyncio.create_task(asyncio.to_thread(db.ensure_user, uid, username))
    expiry_str = await asyncio.to_thread(_format_expiry_text, uid)

    text = (
        "⚡ **FARKETMEZDA PLATINUM OTO REKLAM** ⚡\n"
        "_Sınırsız Güç, Kesintisiz Tanıtım Altyapısı_\n\n"
        f"👤 **Kullanıcı ID:** `{uid}`\n"
        f"🛡 **Lisans Durumu:** {expiry_str}\n\n"
        "> 👑 **\"Hedef kitlene doğrudan ulaş, reklamlarını otomatik olarak zirveye taşı.\"**\n\n"
        "Aşağıdaki yönetim panelinden hesaplarınızı bağlayabilir, reklam akışını başlatabilir "
        "veya durdurabilirsiniz. Tüm işlemleriniz güvenli altyapımızla koruma altındadır. 👇"
    )
    if update.callback_query:
        try:
            await update.callback_query.answer()
        except Exception:
            pass
        await update.callback_query.edit_message_text(text, parse_mode="Markdown", reply_markup=get_keyboard(uid))
    else:
        await update.effective_message.reply_text(text, parse_mode="Markdown", reply_markup=get_keyboard(uid))


async def start(update, context):
    context.user_data.clear()
    if update.effective_chat and update.effective_user:
        _user_last_chat_id[int(update.effective_user.id)] = int(update.effective_chat.id)
    await _notify_admin_start_command(context, update.effective_user)
    await show_home(update, context)


async def unmute_group_command(update, context):
    uid = update.effective_user.id
    args = context.args or []
    query_txt = " ".join(args).strip().lower()
    db_sessions = await asyncio.to_thread(db.get_user_sessions_db, uid) or []
    s_names = [str(row[0]) for row in db_sessions]

    if not query_txt:
        await update.effective_message.reply_text(
            "ℹ️ Mute/engel kaldırmak için komutla birlikte grup ID veya grup adını yazın.\n"
            "Örnek: `/unmute_group -1001234567890` veya `/unmute_group Arayış Grubu`",
            parse_mode="Markdown",
        )
        return

    removed_items = []
    for s_name in s_names:
        acc_map = restricted_groups_by_account.get(s_name, {})
        for g_id, info in list(acc_map.items()):
            title_low = str(info.get("title", "")).lower()
            if query_txt == g_id.lower() or query_txt in title_low:
                _remove_restricted_group(s_name, g_id)
                removed_items.append(f"{info.get('title', g_id)} (`{g_id}`)")

    if removed_items:
        await update.effective_message.reply_text(
            "✅ **Mute/kısıt kaldırıldı, reklam listesine geri eklendi:**\n• " + "\n• ".join(removed_items[:15]),
            parse_mode="Markdown",
        )
    else:
        await update.effective_message.reply_text("⚠️ Yazılamayan gruplar listesinde eşleşen bir grup bulunamadı.")


async def show_guide(update, context):
    q = update.callback_query
    guide_text = (
        "📖 **FARKETMEZDA PLATINUM | KURULUM VE ÖDEME REHBERİ**\n\n"
        "> **1️⃣ Paket Fiyatları ve Ek Hesap Ücreti**\n"
        "• **Günlük Paket:** `100 TL`\n"
        "• **Haftalık Paket:** `300 TL`\n"
        "• **Aylık Paket:** `800 TL`\n"
        "• **Ek Hesap Ücreti:** Her fazladan hesap için **`+150 TL`** ek ücret uygulanır.\n\n"
        "> **2️⃣ Ödeme Nasıl Yapılır?**\n"
        "• **Abonelik & Fiyatlar** menüsünden paketinizi seçin ve ekrandaki **İBAN** ile **Açıklama** kodunu birebir yazarak havale/FAST işlemini tamamlayın.\n"
        "• Ödeme sonrası **Dekont Gönder** butonuna basarak dekont fotoğrafını bota yükleyin; onaylandığında süreniz tanımlanır veya canlı destek **`@farketmezda`** üzerinden KEY teslim alabilirsiniz.\n\n"
        "> **3️⃣ Bot Kurulumu ve Kullanımı Nasıl Yapılır?**\n"
        "• **Adım 1 (Lisans Aktifleştirme):** Ana menüden **🔑 KEY Aktif Et** butonuna basın ve size verilen KEY kodunu girin.\n"
        "• **Adım 2 (Hesap Bağlama):** **➕ Hesap Ekle** butonuna basıp `+90...` formatında telefon numaranızı girin, Telegram'a gelen kodu (varsa 2FA şifrenizi) onaylayın. Hesabınız key limitiniz dahilinde otomatik kaydedilir.\n"
        "• **Adım 3 (Reklam Metni & Süre Ayarı):** **📩 Hesaba Özel Metin & Süreler** menüsünden hesaba özel metin (kalın metin ve premium emoji destekli) veya Kayıtlı Mesaj (`Saved Messages`) ayarlayın; grup arası ve tur dinlenme sürelerini belirleyin.\n"
        "• **Adım 4 (Başlatma, Takip & KEY Devri):** **▶️ Başlat / ⏹ Durdur** menüsünden reklamı başlatın; **🚧 Yazılamayan / Muteli Gruplar** ve **📊 Başarısız Raporlar** ekranlarından takip edin. Hesabınız spam yerse **🔓 KEY Çıkışı / Devret** ile çıkış yapıp başka hesapta aynı KEY ile kalan sürenize devam edebilirsiniz.\n"
        "• **Destek Hattı:** **`@farketmezda`** 💬"
    )
    await q.edit_message_text(guide_text, parse_mode="Markdown", reply_markup=sub_menu_keyboard())


async def _cancel_task_immediately(task_key: str):
    task = tasks.pop(task_key, None)
    if task and not task.done():
        task.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=2.0)
        except Exception:
            pass


async def _purge_user_stale_runs(uid: int, target_s_name: str | None = None):
    if not target_s_name:
        stale_keys = [k for k in list(tasks.keys()) if k.startswith(f"{uid}_")]
        for k in stale_keys:
            await _cancel_task_immediately(k)
    else:
        await _cancel_task_immediately(f"{uid}_acc_{target_s_name}")

    try:
        user_sessions = await asyncio.to_thread(db.get_user_sessions_db, uid)
        for s_name, _, _ in user_sessions or []:
            if not target_s_name or s_name == target_s_name:
                old_c = clients.pop(s_name, None)
                await _safe_disconnect(old_c)
    except Exception:
        pass


async def start_sender(uid, chat_id, context, target_s_name=None, force_restart=True):
    uid_int = int(uid)
    if chat_id:
        _user_last_chat_id[uid_int] = int(chat_id)

    valid = await asyncio.to_thread(has_valid_access, uid_int)
    if not valid:
        return

    _explicitly_stopped_users.discard(uid_int)
    await _purge_user_stale_runs(uid_int, target_s_name=target_s_name)

    await asyncio.to_thread(db.set_user, uid_int, is_running=1)
    if not target_s_name:
        task_key = f"{uid_int}_auto_all_accounts"
    else:
        await asyncio.to_thread(_set_single_account_state, target_s_name, True)
        task_key = f"{uid_int}_acc_{target_s_name}"

    tasks[task_key] = asyncio.create_task(sender_loop(uid_int, context, chat_id or uid_int, target_s_name))


async def _build_telethon_client(s_string):
    clean_string = (s_string or "").strip().strip('"').strip("'").replace("\n", "").strip()
    return TelegramClient(
        StringSession(clean_string),
        API_ID,
        API_HASH,
        connection_retries=5,
        retry_delay=2,
        auto_reconnect=True,
        timeout=25,
    )


async def _safe_disconnect(client):
    if client is None:
        return
    try:
        if client.is_connected():
            await asyncio.wait_for(client.disconnect(), timeout=3)
    except Exception:
        pass


def _normalize_phone_input(raw_phone: str) -> str:
    cleaned = re.sub(r"[^\d+]", "", (raw_phone or "").strip())
    if not cleaned:
        return ""
    if cleaned.startswith("00"):
        cleaned = "+" + cleaned[2:]
    elif not cleaned.startswith("+"):
        if len(cleaned) == 10 and cleaned.startswith("5"):
            cleaned = "+90" + cleaned
        else:
            cleaned = "+" + cleaned
    return cleaned


async def _cleanup_pending_login(uid: int):
    state = pending.pop(uid, None)
    if isinstance(state, dict):
        await _safe_disconnect(state.get("client"))


async def _send_login_code_to_phone(uid: int, raw_phone: str):
    phone_clean = _normalize_phone_input(raw_phone)
    digits_only = re.sub(r"\D", "", phone_clean)
    if len(digits_only) < 8:
        raise RuntimeError("Geçerli bir telefon numarası girin (örnek: +905XXXXXXXXX).")

    await _cleanup_pending_login(uid)
    login_client = TelegramClient(
        StringSession(),
        API_ID,
        API_HASH,
        connection_retries=4,
        retry_delay=2,
        auto_reconnect=True,
        timeout=25,
    )
    try:
        await asyncio.wait_for(login_client.connect(), timeout=25)
        sent = await asyncio.wait_for(login_client.send_code_request(phone_clean), timeout=25)
        pending[uid] = {
            "client": login_client,
            "phone": phone_clean,
            "phone_code_hash": sent.phone_code_hash,
        }
        return phone_clean
    except Exception:
        await _safe_disconnect(login_client)
        raise


async def _finalize_logged_in_client(uid: int, login_client: TelegramClient, fallback_phone: str):
    can_add, cur_cnt, limit_cnt = await asyncio.to_thread(_can_user_add_more_accounts, uid)
    if not can_add:
        raise RuntimeError(f"Hesap ekleme limitiniz dolu ({cur_cnt}/{limit_cnt}). Yeni hesap için ek hesap hakkı tanımlanmalıdır.")

    me_user = await asyncio.wait_for(login_client.get_me(), timeout=15)
    if me_user is None:
        raise RuntimeError("Oturum doğrulaması tamamlanamadı.")

    s_name = f"SESSION_{uid}_{me_user.id}"
    existing_sessions = await asyncio.to_thread(db.get_user_sessions_db, uid) or []
    existing_names = {str(row[0]) for row in existing_sessions}
    if s_name not in existing_names:
        can_add_now, cur_now, lim_now = await asyncio.to_thread(_can_user_add_more_accounts, uid)
        if not can_add_now:
            raise RuntimeError(f"Hesap ekleme limitiniz dolu ({cur_now}/{lim_now}).")

    raw_phone = getattr(me_user, "phone", None) or fallback_phone
    phone_clean = str(raw_phone).strip()
    if phone_clean and not phone_clean.startswith("+"):
        phone_clean = f"+{phone_clean}"
    display_phone = phone_clean or (
        f"@{me_user.username}" if getattr(me_user, "username", None) else f"ID:{me_user.id}"
    )

    final_string = login_client.session.save()
    if not final_string or len(str(final_string).strip()) < 20:
        raise RuntimeError("StringSession metni oluşturulamadı.")
    username = me_user.username if me_user.username else ""

    await asyncio.to_thread(db.save_session_db, uid, s_name, display_phone, final_string, username=username)
    clients.pop(s_name, None)
    return s_name, display_phone, username


async def _verify_and_save_string_session(uid, s_string):
    can_add, cur_cnt, limit_cnt = await asyncio.to_thread(_can_user_add_more_accounts, uid)
    if not can_add:
        raise RuntimeError(f"Hesap ekleme limitiniz dolu ({cur_cnt}/{limit_cnt}). Yeni hesap için ek hesap hakkı tanımlanmalıdır.")

    clean_string = (s_string or "").strip().strip('"').strip("'").replace("\n", "").replace(" ", "").strip()
    if not clean_string or len(clean_string) < 20:
        raise RuntimeError("Geçersiz veya eksik StringSession metni.")

    verify_client = TelegramClient(
        StringSession(clean_string),
        API_ID,
        API_HASH,
        connection_retries=4,
        retry_delay=2,
        auto_reconnect=True,
        timeout=25,
    )
    try:
        await asyncio.wait_for(verify_client.connect(), timeout=25)
        return await _finalize_logged_in_client(uid, verify_client, "")
    finally:
        await _safe_disconnect(verify_client)


async def _ensure_client_connected(client, s_string, phone):
    if client is None:
        client = await _build_telethon_client(s_string)
    if not client.is_connected():
        await asyncio.wait_for(client.connect(), timeout=25)

    last_exc = None
    for _ in range(3):
        try:
            me = await asyncio.wait_for(client.get_me(), timeout=15)
            if me is not None:
                return client
        except (AuthKeyUnregisteredError, UserDeactivatedError, UserDeactivatedBanError) as auth_err:
            await _safe_disconnect(client)
            raise RuntimeError(f"Oturum yetkisiz ({phone}): {auth_err}")
        except asyncio.CancelledError:
            await _safe_disconnect(client)
            raise
        except Exception as exc:
            last_exc = exc
            if _is_connection_drop_error(exc):
                await _safe_disconnect(client)
                client = await _build_telethon_client(s_string)
            if not client.is_connected():
                try:
                    await asyncio.wait_for(client.connect(), timeout=25)
                except Exception:
                    pass
            await asyncio.sleep(1.5)

    try:
        await asyncio.wait_for(client.get_messages("me", limit=1), timeout=15)
        return client
    except (AuthKeyUnregisteredError, UserDeactivatedError, UserDeactivatedBanError) as auth_err:
        await _safe_disconnect(client)
        raise RuntimeError(f"Oturum yetkisiz ({phone}): {auth_err}")
    except asyncio.CancelledError:
        await _safe_disconnect(client)
        raise
    except Exception as exc:
        last_exc = exc

    try:
        authorized = await asyncio.wait_for(client.is_user_authorized(), timeout=12)
        if authorized:
            return client
    except (AuthKeyUnregisteredError, UserDeactivatedError, UserDeactivatedBanError) as auth_err:
        await _safe_disconnect(client)
        raise RuntimeError(f"Oturum yetkisiz ({phone}): {auth_err}")
    except asyncio.CancelledError:
        await _safe_disconnect(client)
        raise
    except Exception as exc:
        last_exc = exc

    await _safe_disconnect(client)
    raise RuntimeError(f"Geçici bağlantı/doğrulama yenileniyor ({phone}): {last_exc}")


async def _send_single_message(client, s_string, phone, group_id, ad_text, ad_entities):
    client = await _ensure_client_connected(client, s_string, phone)
    if ad_entities:
        payload_text = ad_text
        kwargs = {"formatting_entities": ad_entities, "parse_mode": None}
    else:
        payload_text, parsed_entities = parse_bold_markdown_and_entities(ad_text)
        kwargs = {"formatting_entities": parsed_entities, "parse_mode": None} if parsed_entities else {"parse_mode": None}

    try:
        await asyncio.wait_for(client.send_message(group_id, payload_text, **kwargs), timeout=15)
        return client
    except asyncio.CancelledError:
        raise
    except (FloodWaitError, ChatWriteForbiddenError):
        raise
    except Exception as exc:
        if _is_write_restricted_error(exc):
            raise
        if _is_connection_drop_error(exc):
            log.warning(f"Bağlantı koptu ({phone}), temiz oturumla yenilenip reklama devam ediliyor: {exc}")
        await _safe_disconnect(client)
        await asyncio.sleep(2.0)
        client = await _ensure_client_connected(None, s_string, phone)
        await asyncio.wait_for(client.send_message(group_id, payload_text, **kwargs), timeout=15)
        return client


async def _sleep_exact_seconds(seconds, uid, task_key, target_s_name):
    total = max(0, int(seconds or 0))
    if total <= 0:
        return
    start_mono = time.monotonic()
    target_mono = start_mono + float(total)
    last_running_check = 0.0

    while True:
        if int(uid) in _explicitly_stopped_users:
            raise asyncio.CancelledError()
        if task_key not in tasks or tasks.get(task_key) is not asyncio.current_task():
            raise asyncio.CancelledError()

        now_mono = time.monotonic()
        if (now_mono - last_running_check) >= 2.0:
            last_running_check = now_mono
            u_info = await asyncio.to_thread(db.get_user, uid)
            if (u_info or {}).get("is_running", 0) == 0 and int(uid) in _explicitly_stopped_users:
                raise asyncio.CancelledError()

        remaining = target_mono - time.monotonic()
        if remaining <= 0.0:
            break
        await asyncio.sleep(min(0.25, remaining))


async def _get_effective_delay(uid: int, s_name: str) -> int:
    val = await asyncio.to_thread(db.get_account_delay, s_name)
    if val is not None:
        return max(0, int(val))
    u_info = await asyncio.to_thread(db.get_user, uid) or {}
    raw_user_delay = u_info.get("interval_seconds")
    if raw_user_delay is not None:
        return max(0, int(raw_user_delay))
    return 15


async def _get_effective_loop(uid: int, s_name: str) -> int:
    val = await asyncio.to_thread(db.get_account_loop, s_name)
    if val is not None:
        return max(0, int(val))
    u_info = await asyncio.to_thread(db.get_user, uid) or {}
    raw_user_loop = u_info.get("loop_interval_seconds")
    if raw_user_loop is not None:
        return max(0, int(raw_user_loop))
    return 240


def _is_unauthorized_session_error(err: Exception) -> bool:
    msg = str(err or "").lower()
    return any(
        token in msg
        for token in (
            "oturum yetkisiz",
            "key is not registered",
            "deleted/deactivated",
            "user_deactivated",
            "auth_key_unregistered",
        )
    )


async def sender_loop(uid, context, chat_id, target_s_name=None):
    uid_int = int(uid)
    task_key = f"{uid_int}_auto_all_accounts" if not target_s_name else f"{uid_int}_acc_{target_s_name}"
    active_clients = {}
    tour_index = 0

    try:
        while True:
            if uid_int in _explicitly_stopped_users:
                break
            if tasks.get(task_key) is not asyncio.current_task():
                break

            valid = await asyncio.to_thread(has_valid_access, uid_int)
            if not valid:
                await _notify_issue(
                    context,
                    chat_id,
                    "⚠️ ŞU SORUN ÇIKTI (Lisans Kontrolü):\nHata: LicenseExpiredOrMissing\nDetay: Aktif lisans bulunamadi\nDurum: 15 saniye sonra tekrar kontrol edilecek, sistem kapanmiyor.",
                )
                await _sleep_exact_seconds(15, uid_int, task_key, target_s_name)
                continue

            await asyncio.to_thread(db.set_user, uid_int, is_running=1)

            try:
                db_sessions = await asyncio.to_thread(db.get_user_sessions_db, uid_int)
                if target_s_name:
                    active_sessions = [
                        (s[0], s[1], s[2])
                        for s in (db_sessions or [])
                        if s[0] == target_s_name and s[2] and len(s[2].strip()) > 20
                    ]
                else:
                    active_sessions = [
                        (s[0], s[1], s[2])
                        for s in (db_sessions or [])
                        if s[2] and len(s[2].strip()) > 20
                    ]

                if not active_sessions:
                    await _sleep_exact_seconds(15, uid_int, task_key, target_s_name)
                    continue

                tour_index += 1
                log.info(f"[{task_key}] Tur #{tour_index} başladı | hesap sayısı: {len(active_sessions)}")

                for s_name, phone, s_string in active_sessions:
                    if uid_int in _explicitly_stopped_users:
                        raise asyncio.CancelledError()
                    if tasks.get(task_key) is not asyncio.current_task():
                        raise asyncio.CancelledError()

                    client = active_clients.get(s_name)
                    try:
                        client = await _ensure_client_connected(client, s_string, phone)
                        active_clients[s_name] = client
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        log.error(f"Client bağlantı hatası ({phone}), oturum yenilenip devam edilecek: {e}")
                        await _safe_disconnect(client)
                        active_clients.pop(s_name, None)
                        clients.pop(s_name, None)
                        if _is_unauthorized_session_error(e):
                            await asyncio.to_thread(_set_single_account_state, s_name, False)
                            try:
                                await asyncio.to_thread(db.delete_session_db, s_name)
                            except Exception:
                                pass
                            await _notify_error(
                                context,
                                chat_id,
                                f"Oturum - {phone}",
                                e,
                                "Bu oturum devre disi birakildi, diger hesaplarla reklama devam ediliyor.",
                            )
                        else:
                            await _notify_error(
                                context,
                                chat_id,
                                f"Baglanti Yenileme - {phone}",
                                e,
                                "Oturum yenileniyor, reklama kaldigi yerden devam ediliyor.",
                            )
                        continue

                    custom_text = await asyncio.to_thread(db.get_account_custom_text, s_name)
                    ad_text = ""
                    ad_entities = None

                    if custom_text:
                        ad_text, ad_entities = parse_bold_markdown_and_entities(custom_text)
                    else:
                        try:
                            messages = await asyncio.wait_for(client.get_messages("me", limit=1), timeout=15)
                            if messages and messages[0]:
                                msg = messages[0]
                                ad_text = getattr(msg, "text", "") or getattr(msg, "message", "") or ""
                                raw_ents = getattr(msg, "entities", None)
                                if raw_ents:
                                    ad_entities = list(raw_ents)
                                if not ad_entities and ad_text:
                                    ad_text, ad_entities = parse_bold_markdown_and_entities(ad_text)
                        except asyncio.CancelledError:
                            raise
                        except Exception as e:
                            await _safe_disconnect(client)
                            active_clients.pop(s_name, None)
                            await _notify_error(
                                context,
                                chat_id,
                                f"Kayitli Mesaj - {phone}",
                                e,
                                "Baglanti yenilenip reklama kaldigi yerden devam ediliyor.",
                            )

                    if not ad_text:
                        await _notify_issue(
                            context,
                            chat_id,
                            f"⚠️ ŞU SORUN ÇIKTI (Reklam Metni - {phone}):\nHata: MissingAdText\nDetay: Ozel metin veya kayitli mesaj bulunamadi\nDurum: Sonraki turda tekrar denenecek, reklama devam ediliyor.",
                        )
                        continue

                    try:
                        groups = []
                        async for dialog in client.iter_dialogs():
                            if uid_int in _explicitly_stopped_users:
                                raise asyncio.CancelledError()
                            if tasks.get(task_key) is not asyncio.current_task():
                                raise asyncio.CancelledError()
                            if dialog.is_group or (dialog.is_channel and getattr(dialog.entity, "megagroup", False)):
                                groups.append(dialog)
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        await _safe_disconnect(client)
                        active_clients.pop(s_name, None)
                        await _notify_error(
                            context,
                            chat_id,
                            f"Grup Listesi - {phone}",
                            e,
                            "Baglanti yenilenip reklama devam ediliyor.",
                        )
                        continue

                    if not groups:
                        continue

                    user_bl = blacklisted_groups.get(uid_int, set())
                    acc_bl_raw = await asyncio.to_thread(db.get_account_blacklist_db, s_name)
                    acc_bl_ids = set(acc_bl_raw or [])
                    acc_restricted = restricted_groups_by_account.get(s_name, {})
                    success_count, fail_count, skipped_count = 0, 0, 0
                    failed_group_list = []

                    for idx, group in enumerate(groups):
                        if uid_int in _explicitly_stopped_users:
                            raise asyncio.CancelledError()
                        if tasks.get(task_key) is not asyncio.current_task():
                            raise asyncio.CancelledError()

                        g_id, g_title = str(group.id), getattr(group, "title", "Grup")
                        entity = getattr(group, "entity", None)
                        g_username = f"@{entity.username}".lower() if entity and getattr(entity, "username", None) else ""

                        did_send = False
                        if (
                            g_id in user_bl
                            or (g_username and g_username in user_bl)
                            or g_id in acc_bl_ids
                            or g_id in acc_restricted
                        ):
                            skipped_count += 1
                        else:
                            while True:
                                try:
                                    client = await _send_single_message(
                                        client, s_string, phone, group.id, ad_text, ad_entities
                                    )
                                    active_clients[s_name] = client
                                    success_count += 1
                                    did_send = True
                                    break
                                except asyncio.CancelledError:
                                    raise
                                except FloodWaitError as exc:
                                    wait_sec = int(getattr(exc, "seconds", 30)) + 2
                                    await _notify_error(
                                        context,
                                        chat_id,
                                        f"FloodWait - {phone} ({g_title})",
                                        exc,
                                        f"{wait_sec} saniye bekleniyor, bitince ayni gruptan reklama devam edecek.",
                                    )
                                    await _sleep_exact_seconds(wait_sec, uid_int, task_key, target_s_name)
                                except Exception as exc:
                                    if _is_write_restricted_error(exc):
                                        _add_restricted_group(s_name, g_id, g_title, str(exc))
                                        fail_count += 1
                                        failed_group_list.append(g_title)
                                        await _notify_error(
                                            context,
                                            chat_id,
                                            f"Yazma Kisiti / Mute - {phone} ({g_title})",
                                            exc,
                                            "Grup 'Yazilamayan / Muteli Gruplar' listesine alindi, reklama devam ediliyor.",
                                        )
                                        break

                                    await _safe_disconnect(client)
                                    active_clients.pop(s_name, None)
                                    await _sleep_exact_seconds(2, uid_int, task_key, target_s_name)
                                    try:
                                        client = await _ensure_client_connected(None, s_string, phone)
                                        active_clients[s_name] = client
                                        client = await _send_single_message(
                                            client, s_string, phone, group.id, ad_text, ad_entities
                                        )
                                        active_clients[s_name] = client
                                        success_count += 1
                                        did_send = True
                                        break
                                    except asyncio.CancelledError:
                                        raise
                                    except FloodWaitError:
                                        continue
                                    except Exception as retry_exc:
                                        if _is_write_restricted_error(retry_exc):
                                            _add_restricted_group(s_name, g_id, g_title, str(retry_exc))
                                        await _safe_disconnect(client)
                                        active_clients.pop(s_name, None)
                                        fail_count += 1
                                        failed_group_list.append(g_title)
                                        await _notify_error(
                                            context,
                                            chat_id,
                                            f"Oturum Yenilendi - {phone} ({g_title})",
                                            retry_exc,
                                            "Baglanti sifirlandi, siradaki grupla reklama kesintisiz devam ediliyor.",
                                        )
                                        break

                        group_interval = await _get_effective_delay(uid_int, s_name)
                        if did_send and group_interval > 0 and idx < len(groups) - 1:
                            await _sleep_exact_seconds(group_interval, uid_int, task_key, target_s_name)

                    failed_reports_cache[s_name] = failed_group_list
                    loop_interval = await _get_effective_loop(uid_int, s_name)

                    if uid_int in _explicitly_stopped_users:
                        raise asyncio.CancelledError()
                    if tasks.get(task_key) is not asyncio.current_task():
                        raise asyncio.CancelledError()

                    report_text = (
                        f"📊 **[{phone}] REKLAM TURU TAMAMLANDI**\n"
                        f"✅ Başarılı: {success_count} | ❌ Hatalı: {fail_count} | 🚫 Atlanan: {skipped_count}\n"
                        f"⏳ *Sonraki tur {loop_interval} saniye sonra başlayacak.*"
                    )
                    try:
                        await context.bot.send_message(chat_id=chat_id, text=report_text, parse_mode="Markdown")
                    except Exception:
                        pass

                    await _safe_disconnect(active_clients.pop(s_name, None))
                    if loop_interval > 0:
                        await _sleep_exact_seconds(loop_interval, uid_int, task_key, target_s_name)

            except asyncio.CancelledError:
                raise
            except Exception as tour_err:
                for _, c in list(active_clients.items()):
                    await _safe_disconnect(c)
                active_clients.clear()
                await _notify_error(
                    context,
                    chat_id,
                    "Tur Dongusu",
                    tour_err,
                    "Baglanti yenileniyor, 5 saniye sonra reklama kaldigi yerden devam edilecek.",
                )
                await asyncio.sleep(5)

    except asyncio.CancelledError:
        pass
    except Exception as e:
        await _notify_error(
            context,
            chat_id,
            "Ana Dongu",
            e,
            "5 saniye sonra dongu yeniden baslatilip reklama devam edilecek.",
        )
        await asyncio.sleep(5)
    finally:
        for _, c in list(active_clients.items()):
            await _safe_disconnect(c)
        active_clients.clear()
        if tasks.get(task_key) is asyncio.current_task():
            tasks.pop(task_key, None)

        if uid_int not in _explicitly_stopped_users:
            await asyncio.sleep(2)
            still_valid = await asyncio.to_thread(has_valid_access, uid_int)
            if still_valid and uid_int not in _explicitly_stopped_users:
                new_key = f"{uid_int}_auto_all_accounts" if not target_s_name else f"{uid_int}_acc_{target_s_name}"
                if new_key not in tasks or tasks[new_key].done():
                    tasks[new_key] = asyncio.create_task(sender_loop(uid_int, context, chat_id, target_s_name))


async def stop_sender(uid, chat_id, context, target_s_name=None):
    uid_int = int(uid)
    if not target_s_name:
        _explicitly_stopped_users.add(uid_int)
        await asyncio.to_thread(db.set_user, uid_int, is_running=0)
        try:
            user_sessions = await asyncio.to_thread(db.get_user_sessions_db, uid_int)
            for s_name, _, _ in user_sessions or []:
                await asyncio.to_thread(_set_single_account_state, str(s_name), False)
        except Exception:
            pass
        keys_to_stop = [k for k in list(tasks.keys()) if k.startswith(f"{uid_int}_")]
    else:
        await asyncio.to_thread(_set_single_account_state, target_s_name, False)
        keys_to_stop = [f"{uid_int}_acc_{target_s_name}"]
        remaining_running = await asyncio.to_thread(_get_running_single_accounts_for_user, uid_int)
        if not remaining_running and f"{uid_int}_auto_all_accounts" not in tasks:
            _explicitly_stopped_users.add(uid_int)
            await asyncio.to_thread(db.set_user, uid_int, is_running=0)

    for key in keys_to_stop:
        await _cancel_task_immediately(key)

    try:
        await context.bot.send_message(
            chat_id=chat_id,
            text="⏹ **Reklam otomasyonu anında ve güvenli bir şekilde durduruldu.**",
            parse_mode="Markdown",
        )
    except Exception:
        pass


async def _background_auto_keepalive_watcher(application):
    """Deploy veya restart sonrası aktif kullanıcıların reklam döngülerinin kesintisiz devam etmesini sağlar."""
    await asyncio.sleep(4)
    while True:
        try:
            raw_users = []
            for fn_name in ("get_all_users", "list_users"):
                fn = getattr(db, fn_name, None)
                if callable(fn):
                    res = await asyncio.to_thread(fn) or []
                    for item in res:
                        if isinstance(item, (tuple, list)) and item:
                            raw_users.append(int(item[0]))
                        elif isinstance(item, dict) and (item.get("user_id") or item.get("id")):
                            raw_users.append(int(item.get("user_id") or item.get("id")))
                        elif isinstance(item, (int, str)) and str(item).isdigit():
                            raw_users.append(int(item))
                    break

            for u_int in set(raw_users):
                if u_int in _explicitly_stopped_users:
                    continue
                u_info = await asyncio.to_thread(db.get_user, u_int) or {}
                if u_info.get("is_running", 0) == 1 and await asyncio.to_thread(has_valid_access, u_int):
                    has_live_task = any(
                        k.startswith(f"{u_int}_") and t and not t.done()
                        for k, t in list(tasks.items())
                    )
                    if not has_live_task:
                        target_chat = _user_last_chat_id.get(u_int, u_int)
                        log.info(f"Deploy/restart sonrası kullanıcı {u_int} için reklam otomatik başlatılıyor...")
                        await start_sender(u_int, target_chat, application, target_s_name=None, force_restart=True)
        except Exception as watch_err:
            log.warning(f"Otomatik devam kontrolü: {watch_err}")
        await asyncio.sleep(15)


async def resume_active_users_background(application):
    asyncio.create_task(_background_auto_keepalive_watcher(application))


async def post_init(application):
    asyncio.create_task(resume_active_users_background(application))


async def _restart_running_account_task_if_active(uid: int, s_name: str, chat_id: int, context):
    acc_key = f"{uid}_acc_{s_name}"
    all_key = f"{uid}_auto_all_accounts"
    if acc_key in tasks and not tasks[acc_key].done():
        await start_sender(uid, chat_id, context, target_s_name=s_name, force_restart=True)
    elif all_key in tasks and not tasks[all_key].done():
        await start_sender(uid, chat_id, context, target_s_name=None, force_restart=True)


async def _render_restricted_groups_menu(q, uid: int):
    db_sessions = await asyncio.to_thread(db.get_user_sessions_db, uid) or []
    rows = []
    lines = ["🚧 **YAZILAMAYAN / MUTELİ GRUPLAR LİSTESİ**\n"]
    total_found = 0

    for s_name, phone, _ in db_sessions:
        acc_map = restricted_groups_by_account.get(s_name, {})
        if not acc_map:
            continue
        lines.append(f"📱 `{phone}`:")
        for g_id, info in list(acc_map.items())[:15]:
            total_found += 1
            g_title = info.get("title", g_id)
            lines.append(f"  • {g_title} (`{g_id}`)")
            rows.append([
                InlineKeyboardButton(
                    f"✅ Muteyi Aç / Tekrar Dene: {g_title[:24]}",
                    callback_data=f"unmute_grp_{s_name}_{g_id}",
                )
            ])

    if total_found == 0:
        lines.append("Şu an yazılamayan/muteli listesinde bekleyen grup yok.")
    else:
        lines.append("\nKurucu muteyi kaldırdıktan sonra ilgili butona basarak grubu tekrar reklam listesine alabilirsin.")

    rows.append([InlineKeyboardButton("⬅ Ana Menü", callback_data="home")])
    await q.edit_message_text("\n".join(lines), parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(rows))


async def button(update, context):
    q = update.callback_query
    try:
        await q.answer()
    except Exception:
        pass
    uid, action = q.from_user.id, q.data
    if q.message:
        _user_last_chat_id[int(uid)] = int(q.message.chat_id)
    asyncio.create_task(asyncio.to_thread(db.ensure_user, uid, q.from_user.username))

    if action == "ignore":
        return
    elif action == "home":
        await _cleanup_pending_login(uid)
        await show_home(update, context)
    elif action == "guide_menu":
        await show_guide(update, context)
    elif action == "restricted_groups_menu":
        await _render_restricted_groups_menu(q, uid)
    elif action.startswith("unmute_grp_"):
        payload = action.replace("unmute_grp_", "", 1)
        if "_" in payload:
            s_name, g_id = payload.rsplit("_", 1)
            ok = _remove_restricted_group(s_name, g_id)
            if ok:
                try:
                    await q.answer("✅ Grup listeden çıkarıldı, tekrar reklam atılacak!", show_alert=False)
                except Exception:
                    pass
        await _render_restricted_groups_menu(q, uid)
    elif action == "pricing_panel":
        text = (
            "💎 **ABONELİK VE FİYAT LİSTESİ**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "📅 **Günlük Paket:** 100 TL\n"
            "📆 **Haftalık Paket:** 300 TL\n"
            "🗓 **Aylık Paket:** 800 TL\n"
            "➕ **Ek Hesap Ücreti:** Her fazladan hesap için **+150 TL** ek ücret\n\n"
            "Satın almak istediğiniz paketi seçin:"
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("💳 Günlük (100 TL) Satın Al", callback_data="buy_daily")],
            [InlineKeyboardButton("💳 Haftalık (300 TL) Satın Al", callback_data="buy_weekly")],
            [InlineKeyboardButton("💳 Aylık (800 TL) Satın Al", callback_data="buy_monthly")],
            [InlineKeyboardButton("🔑 KEY'im Var (Kod Gir)", callback_data="redeem")],
            [InlineKeyboardButton("⬅ Ana Menü", callback_data="home")],
        ])
        await q.edit_message_text(text, parse_mode="Markdown", reply_markup=kb)
    elif action in ["buy_daily", "buy_weekly", "buy_monthly"]:
        p_name, p_price, days = (
            ("Günlük Paket", "100 TL", 1)
            if action == "buy_daily"
            else (("Haftalık Paket", "300 TL", 7) if action == "buy_weekly" else ("Aylık Paket", "800 TL", 30))
        )
        context.user_data["pending_buy_days"] = days
        context.user_data["pending_buy_name"] = p_name

        pay_text = (
            f"💳 **ÖDEME BİLDİRİMİ VE DETAYLARI**\n"
            f"📦 Paket: **{p_name}** | Tutar: **{p_price}**\n"
            f"➕ *Her fazladan hesap için **+150 TL** ek ücret uygulanır.*\n\n"
            f"🏦 **İBAN:** `TR100006200091000006969709`\n"
            f"• **Alıcı:** Garanti Ödeme ve Elektronik Para Hizmetleri A.Ş.\n"
            f"• **Açıklama:** `TAMİ7696919784875077`"
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("📤 Dekont Gönder", callback_data="send_receipt_prompt")],
            [InlineKeyboardButton("⬅ Geri", callback_data="pricing_panel")],
        ])
        await q.edit_message_text(pay_text, parse_mode="Markdown", reply_markup=kb)
    elif action == "send_receipt_prompt":
        context.user_data["flow"] = "awaiting_receipt"
        await q.edit_message_text(
            "📤 Lütfen yaptığınız ödemenin **dekont fotoğrafını** bota doğrudan gönderin:",
            parse_mode="Markdown",
            reply_markup=sub_menu_keyboard(),
        )
    elif action == "release_key_menu":
        exp_txt = await asyncio.to_thread(_format_expiry_text, uid)
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🔓 Mevcut Hesaptan KEY Çıkışı Yap", callback_data="confirm_release_key")],
            [InlineKeyboardButton("⬅ Ana Menü", callback_data="home")],
        ])
        await q.edit_message_text(
            f"🔓 **KEY ÇIKIŞI VE BAŞKA HESABA DEVİR**\n\n"
            f"Hesabınız spam yerse veya kapanırsa bu menüden çıkış yaparak kalan sürenizi "
            f"aynı KEY ile başka bir hesapta kullanmaya devam edebilirsiniz.\n\n"
            f"🛡 Mevcut Durum: {exp_txt}",
            parse_mode="Markdown",
            reply_markup=kb,
        )
    elif action == "confirm_release_key":
        await stop_sender(uid, q.message.chat_id, context, target_s_name=None)
        ok, msg = await asyncio.to_thread(_release_key_for_user, uid)
        await q.edit_message_text(msg, parse_mode="Markdown", reply_markup=get_keyboard(uid))
    elif action == "add":
        if not await asyncio.to_thread(has_valid_access, uid):
            await q.edit_message_text("❌ Aktif lisansınız yok.", reply_markup=sub_menu_keyboard())
            return
        can_add, cur_cnt, limit_cnt = await asyncio.to_thread(_can_user_add_more_accounts, uid)
        if not can_add:
            await q.edit_message_text(
                f"🚫 **Hesap Ekleme Limiti Doldu!**\n\n"
                f"Mevcut hesabınız: `{cur_cnt}/{limit_cnt}`\n"
                f"Ek hesap hakkı için `+150 TL` ek hesap ücreti ile iletişime geçin.",
                parse_mode="Markdown",
                reply_markup=sub_menu_keyboard(),
            )
            return
        await _cleanup_pending_login(uid)
        context.user_data["flow"] = "awaiting_phone"
        await q.edit_message_text(
            f"➕ **Telefon Numarası ile Hesap Ekle** (`{cur_cnt}/{limit_cnt}`)\n\n"
            "Eklenecek Telegram hesabının numarasını yazın (örnek: `+905XXXXXXXXX`).\n"
            "Kod gönderildikten sonra gelen kodu ve varsa 2FA şifrenizi yazacaksınız; oturum otomatik kaydedilir:",
            parse_mode="Markdown",
            reply_markup=sub_menu_keyboard(),
        )
    elif action == "accounts":
        db_sessions = await asyncio.to_thread(db.get_user_sessions_db, uid)
        if not db_sessions:
            await q.edit_message_text("👤 Kayıtlı hesabınız yok.", reply_markup=get_keyboard(uid))
            return
        rows = []
        for s_name, phone, _ in db_sessions:
            uname = await asyncio.to_thread(db.get_account_username, s_name)
            display_str = f"@{uname} | {phone}" if uname else f"Kullanıcı Adı Yok | {phone}"
            rows.append([InlineKeyboardButton(f"📱 {display_str}", callback_data=f"manage_{s_name}")])
        rows.append([InlineKeyboardButton("⬅ Ana Menü", callback_data="home")])
        await q.edit_message_text(
            "👤 **HESAPLARIM VE KULLANICI ADLARI**",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(rows),
        )
    elif action.startswith("manage_"):
        s_name = action.replace("manage_", "")
        cur_delay = await _get_effective_delay(uid, s_name)
        cur_loop = await _get_effective_loop(uid, s_name)
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("▶️ Başlat", callback_data=f"start_one_{s_name}"),
                InlineKeyboardButton("⏹ Durdur", callback_data=f"stop_one_{s_name}"),
            ],
            [InlineKeyboardButton("✍️ Bu Hesaba Özel Metin Gir", callback_data=f"set_acc_text_{s_name}")],
            [InlineKeyboardButton("⏱ Süreleri Ayarla", callback_data=f"set_acc_times_{s_name}")],
            [InlineKeyboardButton("🚧 Yazılamayan / Muteli Gruplar", callback_data="restricted_groups_menu")],
            [InlineKeyboardButton("🚫 Gruba Özel Engel", callback_data=f"acc_bl_{s_name}")],
            [InlineKeyboardButton("❌ Hesabı Sil", callback_data=f"del_{s_name}")],
            [InlineKeyboardButton("⬅ Geri", callback_data="accounts")],
        ])
        await q.edit_message_text(
            f"📱 **Hesap Yönetim Paneli**\n⏱ Grup Arası: `{cur_delay}s` | 🔄 Tur Dinlenme: `{cur_loop}s`",
            parse_mode="Markdown",
            reply_markup=kb,
        )
    elif action == "account_config_menu":
        db_sessions = await asyncio.to_thread(db.get_user_sessions_db, uid)
        if not db_sessions:
            await q.edit_message_text("❌ Yapılandırılacak hesabınız yok.", reply_markup=get_keyboard(uid))
            return
        rows = []
        for s_name, phone, _ in db_sessions:
            uname = await asyncio.to_thread(db.get_account_username, s_name)
            disp = f"@{uname}" if uname else phone
            rows.append([InlineKeyboardButton(f"⚙️ Ayarla: {disp}", callback_data=f"manage_{s_name}")])
        rows.append([InlineKeyboardButton("⬅ Ana Menü", callback_data="home")])
        await q.edit_message_text(
            "📩 **HESABA ÖZEL METİN VE SÜRE YAPILANDIRMASI**\n\nİşlem yapmak istediğiniz hesabı seçin:",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(rows),
        )
    elif action.startswith("start_one_"):
        s_name = action.replace("start_one_", "")
        await start_sender(uid, q.message.chat_id, context, target_s_name=s_name, force_restart=True)
        await q.message.reply_text("▶️ **Seçilen hesap için reklam başlatıldı!**", parse_mode="Markdown")
    elif action.startswith("stop_one_"):
        s_name = action.replace("stop_one_", "")
        await stop_sender(uid, q.message.chat_id, context, target_s_name=s_name)
    elif action.startswith("set_acc_text_"):
        s_name = action.replace("set_acc_text_", "")
        context.user_data["flow"] = f"acc_text_input_{s_name}"
        await q.edit_message_text(
            "✍️ Bu hesabın göndereceği **özel reklam metnini** yazın.\n"
            "Kalın metin (`**metin**`) biçimlendirmeniz bozulmadan gönderilir.\n\n"
            "💡 _Kayıtlı Mesajlar (premium emoji/özel biçimli mesajlar dahil) kullanmak için `sil` yazın._",
            parse_mode="Markdown",
            reply_markup=sub_menu_keyboard(),
        )
    elif action.startswith("set_acc_times_"):
        s_name = action.replace("set_acc_times_", "")
        context.user_data["flow"] = f"acc_times_delay_{s_name}"
        await q.edit_message_text(
            "⏱ Bu hesap için **grup arası bekleme süresini (saniye)** yazın:",
            parse_mode="Markdown",
            reply_markup=sub_menu_keyboard(),
        )
    elif action == "start_stop_menu":
        db_sessions = await asyncio.to_thread(db.get_user_sessions_db, uid)
        if not db_sessions:
            await q.edit_message_text("❌ Yönetilecek hesabınız yok.", reply_markup=get_keyboard(uid))
            return
        rows = [
            [
                InlineKeyboardButton("▶️ Tümünü Başlat", callback_data="start_all_acc"),
                InlineKeyboardButton("⏹ Tümünü Anında Durdur", callback_data="stop_all_acc"),
            ]
        ]
        for s_name, phone, _ in db_sessions:
            uname = await asyncio.to_thread(db.get_account_username, s_name)
            disp = f"@{uname}" if uname else phone
            rows.append([
                InlineKeyboardButton(f"▶️ Başlat: {disp}", callback_data=f"start_one_{s_name}"),
                InlineKeyboardButton(f"⏹ Durdur: {disp}", callback_data=f"stop_one_{s_name}"),
            ])
        rows.append([InlineKeyboardButton("⬅ Ana Menü", callback_data="home")])
        await q.edit_message_text(
            "▶️ **ANA PANELDEN BAŞLAT / DURDUR KONTROLÜ**",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(rows),
        )
    elif action == "start_all_acc":
        await start_sender(uid, q.message.chat_id, context, target_s_name=None, force_restart=True)
        await q.message.reply_text("▶️ **Tüm hesaplar için reklam otomasyonu başlatıldı!**", parse_mode="Markdown")
    elif action == "stop_all_acc":
        await stop_sender(uid, q.message.chat_id, context, target_s_name=None)
    elif action == "failed_reports":
        db_sessions = await asyncio.to_thread(db.get_user_sessions_db, uid)
        report_lines = ["📊 **BAŞARISIZ GÖNDERİM RAPORLARI**\n"]
        for s_name, phone, _ in db_sessions or []:
            fails = failed_reports_cache.get(s_name, [])
            muted_cnt = len(restricted_groups_by_account.get(s_name, {}))
            report_lines.append(f"📱 `{phone}` -> Başarısız Grup: {len(fails)} | Muteli/Yazılamayan: {muted_cnt}")
            if fails:
                report_lines.append(f"  • Hata Alınanlar: {', '.join(fails[:5])}")
        await q.edit_message_text("\n".join(report_lines), parse_mode="Markdown", reply_markup=sub_menu_keyboard())
    elif action.startswith("acc_bl_"):
        s_name = action.replace("acc_bl_", "")
        context.user_data["flow"] = f"acc_blacklist_add_{s_name}"
        await q.edit_message_text(
            "🚫 Bu hesabın mesaj atmayacağı grubun linkini veya kullanıcı adını gönderin:",
            reply_markup=sub_menu_keyboard(),
        )
    elif action.startswith("del_"):
        s_name = action.replace("del_", "")
        restricted_groups_by_account.pop(s_name, None)
        await asyncio.to_thread(_set_single_account_state, s_name, False)
        await _cancel_task_immediately(f"{uid}_acc_{s_name}")
        await asyncio.to_thread(db.delete_session_db, s_name)
        await _safe_disconnect(clients.pop(s_name, None))
        await q.edit_message_text("✅ Hesap silindi.", reply_markup=get_keyboard(uid))
    elif action == "blacklist":
        context.user_data["flow"] = "blacklist"
        await q.edit_message_text(
            "🚫 Genel engellenecek grup linkini veya kullanıcı adını gönderin:",
            reply_markup=sub_menu_keyboard(),
        )
    elif action == "redeem":
        context.user_data["flow"] = "redeem"
        await q.edit_message_text("🔑 KEY kodunu girin:", reply_markup=sub_menu_keyboard())
    elif action == "admin" and is_admin(uid):
        await q.edit_message_text(
            "👑 **YÖNETİCİ LİSANS & İSİMLİ KEY ÜRETİM PANELİ**",
            parse_mode="Markdown",
            reply_markup=admin_keyboard(),
        )
    elif action == "key_create" and is_admin(uid):
        context.user_data["flow"] = "key_note_and_days"
        await q.edit_message_text(
            "➕ **İsimli KEY Üretimi**\n\n"
            "Format: `İsim,GünSayısı,HesapLimiti`\n"
            "Örnek: `Ahmet,30,1` veya `Mehmet,7,2`\n"
            "_(Hesap limiti yazılmazsa varsayılan `1` hesap sınırı tanımlanır.)_",
            parse_mode="Markdown",
            reply_markup=admin_keyboard(),
        )
    elif action == "extend_user_time" and is_admin(uid):
        context.user_data["flow"] = "admin_extend_user_days"
        await q.edit_message_text(
            "⏳ **KEY ile Hızlı Süre Güncelleme (İptal Etmeden)**\n\n"
            "ID ile uğraşmadan doğrudan KEY kodunu yazabilirsin:\n"
            "• Sadece KEY yazarsan varsayılan `+15 Gün` eklenir: `FKD-XXXXXXXXXX`\n"
            "• Gün eklemek için: `FKD-XXXXXXXXXX,15`\n"
            "• Süreyi doğrudan eşitlemek için: `FKD-XXXXXXXXXX,=20`",
            parse_mode="Markdown",
            reply_markup=admin_keyboard(),
        )
    elif action == "manage_key_limit" and is_admin(uid):
        context.user_data["flow"] = "admin_manage_account_limit"
        await q.edit_message_text(
            "🔢 **KEY Hesap Limitini Artır / Düşür / Eşitle**\n\n"
            "KEY kodunu yazıp hesap hakkını sonradan kolayca yönetebilirsin:\n"
            "• `+1` hesap eklemek için: `FKD-XXXXXXXXXX,+1` veya `FKD-XXXXXXXXXX,1`\n"
            "• `-1` hesap düşürmek için: `FKD-XXXXXXXXXX,-1`\n"
            "• Doğrudan sayıya eşitlemek için: `FKD-XXXXXXXXXX,=3`",
            parse_mode="Markdown",
            reply_markup=admin_keyboard(),
        )
    elif action == "admin_remaining_times" and is_admin(uid):
        report_txt = await asyncio.to_thread(_build_licensed_users_report)
        await q.edit_message_text(report_txt[:3900], parse_mode="Markdown", reply_markup=admin_keyboard())
    elif action.startswith("view_key_") and is_admin(uid):
        target_code = action.replace("view_key_", "", 1)
        all_rows = await asyncio.to_thread(_get_all_licenses_merged)
        matched = next((r for r in all_rows if str(r.get("code")) == target_code), None)
        if matched:
            detail_txt = (
                f"🔑 **KEY DETAYI (KOPYALANABİLİR)**\n\n"
                f"• Kod: `{matched['code']}`\n"
                f"• İsim / Not: **{matched.get('note', 'İsimsiz')}**\n"
                f"• Tanımlı Süre: **{matched.get('duration_days', 0)} Gün**\n"
                f"• Eklenebilecek Hesap Limiti: **{_get_key_account_limit(matched)} Hesap**\n"
                f"• Kullanım Sahibi: `{matched.get('used_by') or 'Henüz Kullanılmadı'}`"
            )
        else:
            detail_txt = f"🔑 **KEY KODU:** `{target_code}`"
        kb_det = InlineKeyboardMarkup([
            [InlineKeyboardButton("🗑 Bu KEY'i İptal Et", callback_data=f"rev_key_{target_code}")],
            [InlineKeyboardButton("⬅ KEY Listesine Dön", callback_data="key_list")],
        ])
        await q.edit_message_text(detail_txt, parse_mode="Markdown", reply_markup=kb_det)
    elif action == "key_list" and is_admin(uid):
        await admin_panel_refresh(q)
    elif action.startswith("rev_key_") and is_admin(uid):
        k_code = action.replace("rev_key_", "")
        await asyncio.to_thread(db.revoke_license, k_code)
        _key_metadata_cache.pop(k_code, None)
        _key_metadata_cache.pop(k_code.upper(), None)
        try:
            await q.answer(f"🔑 Key iptal edildi: {k_code}", show_alert=True)
        except Exception:
            pass
        await admin_panel_refresh(q)
    elif action == "admin_broadcast" and is_admin(uid):
        context.user_data["flow"] = "admin_broadcast_msg"
        await q.edit_message_text("📢 Tüm kullanıcılara duyuru mesajını yazın:", reply_markup=admin_keyboard())
    elif action.startswith("approve_pay_") and is_admin(uid):
        target_uid = int(action.replace("approve_pay_", ""))
        await asyncio.to_thread(db.add_license_time_db, target_uid, 30)
        await q.edit_message_text("✅ Ödeme onaylandı.")
        try:
            await context.bot.send_message(chat_id=target_uid, text="🎉 Ödemeniz onaylandı!")
        except Exception:
            pass
    elif action.startswith("reject_pay_") and is_admin(uid):
        target_uid = int(action.replace("reject_pay_", ""))
        await q.edit_message_text("❌ Ödeme reddedildi.")
        try:
            await context.bot.send_message(chat_id=target_uid, text="❌ Ödemeniz onaylanmadı.")
        except Exception:
            pass


async def admin_panel_refresh(q):
    rows = await asyncio.to_thread(_get_all_licenses_merged)
    kb_list = []
    lines = ["📋 **KEY LİSTESİ VE SAHİPLERİ (KOPYALANABİLİR)**\n"]
    for r in rows or []:
        code = r["code"]
        note = r.get("note", "İsimsiz")
        lim = _get_key_account_limit(r)
        status_icon = "🟢 Aktif" if not r["is_used"] else "🔴 Kullanıldı"
        lines.append(f"• **{note}** (`{r['duration_days']}g`, **{lim} Hesap Limiti**) - {status_icon}\n  Kopyala: `{code}`")
        kb_list.append([
            InlineKeyboardButton(
                f"🔎 {note[:14]} | {code}",
                callback_data=f"view_key_{code}",
            ),
            InlineKeyboardButton("🗑 İptal Et", callback_data=f"rev_key_{code}"),
        ])
    kb_list.append([InlineKeyboardButton("⬅ Ana Menü", callback_data="home")])
    await q.edit_message_text(
        "\n".join(lines)[:3900],
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(kb_list),
    )


async def text_handler(update, context):
    uid = update.effective_user.id
    if update.effective_chat:
        _user_last_chat_id[int(uid)] = int(update.effective_chat.id)
    raw_input = update.effective_message.text if update.effective_message.text else ""
    text = raw_input.strip()
    flow = context.user_data.get("flow")

    if update.effective_message.photo and flow == "awaiting_receipt":
        photo = update.effective_message.photo[-1]
        context.user_data.clear()
        await update.effective_message.reply_text("✅ Dekont yöneticiye iletildi.", reply_markup=get_keyboard(uid))
        kb_admin = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("✅ Onayla", callback_data=f"approve_pay_{uid}"),
                InlineKeyboardButton("❌ Reddet", callback_data=f"reject_pay_{uid}"),
            ]
        ])
        try:
            await context.bot.send_photo(
                chat_id=ADMIN_ID,
                photo=photo.file_id,
                caption=f"🚨 **ÖDEME TALEBİ**\nKullanıcı: `{uid}`",
                parse_mode="Markdown",
                reply_markup=kb_admin,
            )
        except Exception:
            pass
        return

    if not flow:
        return

    if flow.startswith("acc_text_input_"):
        s_name = flow.replace("acc_text_input_", "")
        if text.lower() == "sil":
            await asyncio.to_thread(db.set_account_custom_text, s_name, "")
            await update.effective_message.reply_text(
                "✅ Özel metin kaldırıldı (Kayıtlı Mesajlara dönüldü).",
                reply_markup=get_keyboard(uid),
            )
        else:
            await asyncio.to_thread(db.set_account_custom_text, s_name, raw_input)
            await update.effective_message.reply_text(
                "✅ Özel reklam metni kaydedildi! (`**kalın**` biçimleri korunur)",
                parse_mode="Markdown",
                reply_markup=get_keyboard(uid),
            )
        context.user_data.clear()
        return

    if flow.startswith("acc_times_delay_"):
        s_name = flow.replace("acc_times_delay_", "")
        try:
            val = int(text)
            if val < 0:
                await update.effective_message.reply_text("Lütfen 0 veya daha büyük bir sayı girin.")
                return
            await asyncio.to_thread(db.set_account_delay, s_name, val)
            context.user_data["flow"] = f"acc_times_loop_{s_name}"
            await update.effective_message.reply_text(
                f"✅ Grup arası bekleme süresi `{val}` saniye kaydedildi.\n\n"
                "⏱ Şimdi **Tur Dinlenme Süresini (saniye)** yazın:",
                parse_mode="Markdown",
                reply_markup=sub_menu_keyboard(),
            )
        except ValueError:
            await update.effective_message.reply_text("Lütfen geçerli bir sayı girin.")
        return

    if flow.startswith("acc_times_loop_"):
        s_name = flow.replace("acc_times_loop_", "")
        try:
            val = int(text)
            if val < 0:
                await update.effective_message.reply_text("Lütfen 0 veya daha büyük bir sayı girin.")
                return
            await asyncio.to_thread(db.set_account_loop, s_name, val)
            saved_delay = await _get_effective_delay(uid, s_name)
            context.user_data.clear()
            await _restart_running_account_task_if_active(uid, s_name, update.effective_message.chat_id, context)
            await update.effective_message.reply_text(
                f"✅ Süreler güncellendi!\n• Grup Arası: `{saved_delay}s`\n• Tur Dinlenme: `{val}s`",
                parse_mode="Markdown",
                reply_markup=get_keyboard(uid),
            )
        except ValueError:
            await update.effective_message.reply_text("Lütfen geçerli bir sayı girin.")
        return

    if flow == "key_note_and_days" and is_admin(uid):
        try:
            parts = [p.strip() for p in text.split(",")]
            if len(parts) < 2:
                await update.effective_message.reply_text(
                    "❌ Hatalı format! `İsim,GünSayısı,HesapLimiti` şeklinde yazın (örnek: `Ahmet,30,1`).",
                    parse_mode="Markdown",
                )
                return
            note = parts[0]
            days = int(parts[1])
            account_limit = int(parts[2]) if len(parts) >= 3 and parts[2] else 1
            if days <= 0 or account_limit <= 0:
                await update.effective_message.reply_text("❌ Gün sayısı ve hesap limiti 1 veya daha büyük olmalıdır.")
                return
            code = "FKD-" + "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(10))
            await asyncio.to_thread(_safe_create_license, code, days, note, account_limit)
            context.user_data.clear()
            await update.effective_message.reply_text(
                f"✅ **KEY Üretildi (Kopyalamak için dokun):**\n`{code}`\n\n"
                f"• Sahip/Not: **{note}**\n"
                f"• Süre: **{days} Gün**\n"
                f"• Eklenebilecek Hesap Limiti: **{account_limit} Hesap**",
                parse_mode="Markdown",
                reply_markup=admin_keyboard(),
            )
        except ValueError:
            await update.effective_message.reply_text("❌ Gün sayısı ve hesap limiti sayı olmalıdır.")
        return

    if flow == "admin_manage_account_limit" and is_admin(uid):
        try:
            etiket, new_lim = await asyncio.to_thread(_update_key_and_user_account_limit, text)
            context.user_data.clear()
            await update.effective_message.reply_text(
                f"✅ **KEY Hesap Limiti Güncellendi!**\n\n"
                f"• Hedef: {etiket}\n"
                f"• Yeni Eklenebilecek Hesap Limiti: **{new_lim} Hesap**",
                parse_mode="Markdown",
                reply_markup=admin_keyboard(),
            )
        except ValueError as ve:
            await update.effective_message.reply_text(f"❌ {ve}", parse_mode="Markdown")
        return

    if flow == "admin_extend_user_days" and is_admin(uid):
        try:
            etiket, target_uid, days_arg, _ = await asyncio.to_thread(_resolve_target_from_key_or_input, text)
            if target_uid is not None:
                new_expiry_txt = await asyncio.to_thread(_update_user_license_days, target_uid, days_arg)
                try:
                    await context.bot.send_message(
                        chat_id=target_uid,
                        text=f"🎉 Lisans süreniz güncellendi (`{days_arg}`)!\n🛡 Yeni Durum: {new_expiry_txt}",
                        parse_mode="Markdown",
                    )
                except Exception:
                    pass
            else:
                new_expiry_txt = f"🟢 Güncellendi ({days_arg})"

            context.user_data.clear()
            await update.effective_message.reply_text(
                f"✅ **Süre Güncellendi (KEY İptal Edilmedi)!**\n"
                f"• Hedef: {etiket}\n"
                f"• İşlem: `{days_arg}`\n"
                f"• Yeni Durum: {new_expiry_txt}",
                parse_mode="Markdown",
                reply_markup=admin_keyboard(),
            )
        except ValueError as ve:
            await update.effective_message.reply_text(f"❌ {ve}")
        return

    if flow == "admin_broadcast_msg" and is_admin(uid):
        users = await asyncio.to_thread(db.get_all_users)
        for u_id in users or []:
            try:
                await context.bot.send_message(chat_id=u_id, text=f"📢 **DUYURU**\n\n{text}", parse_mode="Markdown")
            except Exception:
                pass
        context.user_data.clear()
        await update.effective_message.reply_text("✅ Duyuru iletildi.", reply_markup=admin_keyboard())
        return

    if flow == "awaiting_phone":
        if not await asyncio.to_thread(has_valid_access, uid):
            await _cleanup_pending_login(uid)
            context.user_data.clear()
            await update.effective_message.reply_text("❌ Aktif lisansınız yok.", reply_markup=get_keyboard(uid))
            return
        can_add, cur_cnt, limit_cnt = await asyncio.to_thread(_can_user_add_more_accounts, uid)
        if not can_add:
            await _cleanup_pending_login(uid)
            context.user_data.clear()
            await update.effective_message.reply_text(
                f"🚫 **Hesap ekleme limitiniz dolu (`{cur_cnt}/{limit_cnt}`).** Ek hesap için `+150 TL` ek ücret uygulanır.",
                parse_mode="Markdown",
                reply_markup=get_keyboard(uid),
            )
            return
        try:
            phone_clean = await _send_login_code_to_phone(uid, text)
            context.user_data["flow"] = "awaiting_code"
            await update.effective_message.reply_text(
                f"📩 **Giriş kodu gönderildi!** (`{phone_clean}`)\n\n"
                "Telegram'a gelen doğrulama kodunu yazın (örnek: `12345` veya `1-2-3-4-5`):",
                parse_mode="Markdown",
                reply_markup=sub_menu_keyboard(),
            )
        except Exception as e:
            await _cleanup_pending_login(uid)
            await update.effective_message.reply_text(
                f"❌ **Kod gönderilemedi:** `{_sanitize_notify_text(e)}`\n"
                "Numarayı kontrol edip tekrar deneyin (örnek: `+905XXXXXXXXX`).",
                parse_mode="Markdown",
                reply_markup=sub_menu_keyboard(),
            )
        return

    if flow == "awaiting_code":
        state = pending.get(uid)
        if not state or not isinstance(state, dict) or not state.get("client"):
            context.user_data.clear()
            await update.effective_message.reply_text(
                "⚠️ Oturum isteği zaman aşımına uğradı. Lütfen **➕ Hesap Ekle** üzerinden yeniden numara girin.",
                reply_markup=get_keyboard(uid),
            )
            return
        code_clean = re.sub(r"[^0-9]", "", text)
        if not code_clean:
            await update.effective_message.reply_text(
                "❌ Lütfen geçerli doğrulama kodunu yazın:",
                reply_markup=sub_menu_keyboard(),
            )
            return
        login_client = state["client"]
        phone_clean = state["phone"]
        phone_code_hash = state["phone_code_hash"]
        try:
            await asyncio.wait_for(
                login_client.sign_in(phone=phone_clean, code=code_clean, phone_code_hash=phone_code_hash),
                timeout=20,
            )
            _, display_phone, username = await _finalize_logged_in_client(uid, login_client, phone_clean)
            await _cleanup_pending_login(uid)
            context.user_data.clear()
            etiket = f"@{username} | {display_phone}" if username else display_phone
            await update.effective_message.reply_text(
                f"✅ **Hesap veritabanına kaydedildi!**\n📱 Hesap: `{etiket}`\n"
                "♻️ *Deploy gerekmez; Başlat menüsünden hemen çalıştırabilirsin.*",
                parse_mode="Markdown",
                reply_markup=get_keyboard(uid),
            )
        except SessionPasswordNeededError:
            context.user_data["flow"] = "awaiting_2fa"
            await update.effective_message.reply_text(
                "🔐 Bu hesapta **İki Adımlı Doğrulama (2FA)** açık.\n"
                "Lütfen 2FA şifrenizi yazın:",
                parse_mode="Markdown",
                reply_markup=sub_menu_keyboard(),
            )
        except Exception as e:
            await _cleanup_pending_login(uid)
            context.user_data.clear()
            await update.effective_message.reply_text(
                f"❌ **Giriş doğrulanamadı:** `{_sanitize_notify_text(e)}`\n"
                "Lütfen **➕ Hesap Ekle** üzerinden işlemi yeniden başlatın.",
                parse_mode="Markdown",
                reply_markup=get_keyboard(uid),
            )
        return

    if flow == "awaiting_2fa":
        state = pending.get(uid)
        if not state or not isinstance(state, dict) or not state.get("client"):
            context.user_data.clear()
            await update.effective_message.reply_text(
                "⚠️ Oturum isteği zaman aşımına uğradı. Lütfen **➕ Hesap Ekle** üzerinden yeniden numara girin.",
                reply_markup=get_keyboard(uid),
            )
            return
        login_client = state["client"]
        phone_clean = state["phone"]
        try:
            await asyncio.wait_for(login_client.sign_in(password=text), timeout=20)
            _, display_phone, username = await _finalize_logged_in_client(uid, login_client, phone_clean)
            await _cleanup_pending_login(uid)
            context.user_data.clear()
            etiket = f"@{username} | {display_phone}" if username else display_phone
            await update.effective_message.reply_text(
                f"✅ **Hesap veritabanına kaydedildi!**\n📱 Hesap: `{etiket}`\n"
                "♻️ *Deploy gerekmez; Başlat menüsünden hemen çalıştırabilirsin.*",
                parse_mode="Markdown",
                reply_markup=get_keyboard(uid),
            )
        except Exception as e:
            await _cleanup_pending_login(uid)
            context.user_data.clear()
            await update.effective_message.reply_text(
                f"❌ **2FA doğrulaması başarısız:** `{_sanitize_notify_text(e)}`\n"
                "Lütfen **➕ Hesap Ekle** üzerinden işlemi yeniden başlatın.",
                parse_mode="Markdown",
                reply_markup=get_keyboard(uid),
            )
        return

    if flow == "awaiting_string_session":
        if not await asyncio.to_thread(has_valid_access, uid):
            context.user_data.clear()
            await update.effective_message.reply_text("❌ Aktif lisansınız yok.", reply_markup=get_keyboard(uid))
            return
        can_add, cur_cnt, limit_cnt = await asyncio.to_thread(_can_user_add_more_accounts, uid)
        if not can_add:
            context.user_data.clear()
            await update.effective_message.reply_text(
                f"🚫 **Hesap ekleme limitiniz dolu (`{cur_cnt}/{limit_cnt}`).** Ek hesap için `+150 TL` ek ücret uygulanır.",
                parse_mode="Markdown",
                reply_markup=get_keyboard(uid),
            )
            return
        try:
            _, display_phone, username = await _verify_and_save_string_session(uid, text)
            context.user_data.clear()
            etiket = f"@{username} | {display_phone}" if username else display_phone
            await update.effective_message.reply_text(
                f"✅ **Hesap veritabanına kaydedildi!**\n📱 Hesap: `{etiket}`\n"
                "♻️ *Deploy gerekmez; Başlat menüsünden hemen çalıştırabilirsin.*",
                parse_mode="Markdown",
                reply_markup=get_keyboard(uid),
            )
        except Exception as e:
            await update.effective_message.reply_text(
                f"❌ **Oturum eklenemedi:** `{_sanitize_notify_text(e)}`\n"
                "StringSession metnini eksiksiz yapıştırıp tekrar dene.",
                parse_mode="Markdown",
                reply_markup=sub_menu_keyboard(),
            )

    elif flow.startswith("acc_blacklist_add_"):
        s_name = flow.replace("acc_blacklist_add_", "")
        target = text.replace("https://t.me/", "").replace("t.me/", "").strip().lstrip("@").lower()
        await asyncio.to_thread(db.add_account_blacklist_db, s_name, target)
        context.user_data.clear()
        await update.effective_message.reply_text(f"✅ Engellendi: {target}", reply_markup=get_keyboard(uid))

    elif flow == "blacklist":
        target = "@" + text.replace("https://t.me/", "").replace("t.me/", "").strip().lstrip("@").lower()
        if uid not in blacklisted_groups:
            blacklisted_groups[uid] = set()
        blacklisted_groups[uid].add(target)
        context.user_data.clear()
        await update.effective_message.reply_text(f"✅ Engellendi: {target}", reply_markup=get_keyboard(uid))

    elif flow == "redeem":
        _, msg = await asyncio.to_thread(db.use_license, uid, text)
        await asyncio.to_thread(_sync_user_limit_and_transferred_time_on_redeem, uid, text)
        context.user_data.clear()
        await update.effective_message.reply_text(msg, reply_markup=get_keyboard(uid))


def main():
    db.init_db()
    Thread(target=run_web, daemon=True).start()
    Thread(target=_keep_alive_worker, daemon=True).start()

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .connect_timeout(15)
        .read_timeout(20)
        .write_timeout(20)
        .pool_timeout(10)
        .build()
    )
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("unmute_group", unmute_group_command))
    app.add_handler(CallbackQueryHandler(button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_handler))
    app.add_handler(MessageHandler(filters.PHOTO, text_handler))
    app.run_polling(drop_pending_updates=True, poll_interval=0.5, timeout=15)


if __name__ == "__main__":
    main()

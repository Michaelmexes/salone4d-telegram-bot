"""
==========================================
SALONE 4D - Website Winners Auto-Poster
==========================================
www.salone4d.com (api.salone4d.com/api/v1) မှ နောက်ဆုံးပွဲစဉ် အနိုင်ရသူစာရင်းကို
4D Result ထွက်ပြီး မိနစ် ၂၀ အကြာတွင် Telegram Group (WINNER_GROUP_ID) သို့
အလိုအလျောက် ပို့ပေးသော Module
"""

import html
import json
import logging
import os
import re
import sys
import threading
import time
import traceback
from datetime import datetime, timedelta

import httpx
import pytz

import config

logger = logging.getLogger(__name__)

MYANMAR_TZ = pytz.timezone("Asia/Yangon")
DRAW_WEEKDAYS = {2, 5, 6}  # Wednesday, Saturday, Sunday
MAX_TELEGRAM_LEN = 3800

HTTPX_TIMEOUT = httpx.Timeout(connect=6.0, read=10.0, write=6.0, pool=6.0)

_cached_token = ""
_token_lock = threading.Lock()
_status_lock = threading.Lock()
_active_thread_id = None
_POSTED_SITE_WINNER_KEYS = set()
LAST_RUN_STATUS = {"state": "idle", "http_client": "httpx"}


def _http_request(method: str, url: str, headers: dict = None, json_body: dict = None) -> httpx.Response:
    """Fresh, strictly timed-out httpx request with no stale connection pool state."""
    with httpx.Client(timeout=HTTPX_TIMEOUT, follow_redirects=True, http2=False) as client:
        return client.request(method, url, headers=headers, json=json_body)


def _set_run_status(**kwargs):
    """Thread-safe non-secret telemetry updater for /trigger/site-winners GET status."""
    with _status_lock:
        LAST_RUN_STATUS.update(kwargs)


def _now_mmt_str() -> str:
    return datetime.now(MYANMAR_TZ).isoformat()


def get_status() -> dict:
    with _status_lock:
        last_run_copy = dict(LAST_RUN_STATUS)
        tid = _active_thread_id

    if last_run_copy.get("state") == "running" and tid is not None:
        frame = sys._current_frames().get(tid)
        if frame is not None:
            last_run_copy["active_thread_stack"] = [
                f"{os.path.basename(f.filename)}:{f.lineno} in {f.name}"
                for f in traceback.extract_stack(frame)[-8:]
            ]

    return {
        **is_configured(),
        "last_posted_key": get_last_posted_key(),
        "pending_draw": load_pending_draw(),
        "last_run": last_run_copy,
    }

BASE_HEADERS = {
    "Accept": "application/json",
    "Accept-Language": "my",
    "User-Agent": "Mozilla/5.0",
    "Connection": "close",
}


def _api_base() -> str:
    return (
        getattr(config, "SALONE4D_SITE_API_URL", None)
        or os.getenv("SALONE4D_SITE_API_URL", "https://api.salone4d.com/api/v1")
    ).rstrip("/")


def _sanitize_env(val) -> str:
    return str(val or "").strip().strip("'\"")


def _get_group_id(chat_id: str = None) -> str:
    """Default target is the official channel (config.CHANNEL_ID, e.g. @salone4d) like all other scheduled jobs."""
    if chat_id:
        return _sanitize_env(chat_id)
    return _sanitize_env(
        getattr(config, "CHANNEL_ID", "")
        or os.getenv("CHANNEL_ID", "@salone4d")
    )


def _start_date_str() -> str:
    return _sanitize_env(
        getattr(config, "SITE_WINNER_START_DATE", None)
        or os.getenv("SITE_WINNER_START_DATE", "2027-01-02")
    )


def _is_before_start_date(now=None) -> bool:
    """SITE_WINNER_START_DATE (YYYY-MM-DD) မတိုင်မီ ဖြစ်ပါက True ပြန်သည်"""
    raw = _start_date_str()
    if not raw:
        return False
    try:
        start_dt = datetime.strptime(raw, "%Y-%m-%d").date()
        current_dt = (now or datetime.now(MYANMAR_TZ)).date()
        return current_dt < start_dt
    except Exception as e:
        logger.warning(f"Invalid SITE_WINNER_START_DATE '{raw}': {e}")
        return False


def _get_credentials() -> tuple[str, str, str]:
    phone = _sanitize_env(
        getattr(config, "SALONE4D_SITE_PHONE", "")
        or os.getenv("SALONE4D_SITE_PHONE", "")
    )
    password = _sanitize_env(
        getattr(config, "SALONE4D_SITE_PASSWORD", "")
        or os.getenv("SALONE4D_SITE_PASSWORD", "")
    )
    static_token = _sanitize_env(
        getattr(config, "SALONE4D_SITE_TOKEN", "")
        or os.getenv("SALONE4D_SITE_TOKEN", "")
    )
    return phone, password, static_token


def _last_posted_file() -> str:
    return getattr(
        config,
        "LAST_POSTED_SITE_WINNER_FILE",
        "data/last_posted_site_winner_draw.txt",
    )


def _pending_file() -> str:
    return getattr(
        config,
        "PENDING_SITE_WINNER_FILE",
        "data/pending_site_winner.json",
    )


def _delay_mins() -> int:
    try:
        return int(getattr(config, "SITE_WINNER_DELAY_MINS", os.getenv("SITE_WINNER_DELAY_MINS", "20")))
    except Exception:
        return 20


def normalize_phone(phone: str) -> str:
    """Myanmar ဖုန်းနံပါတ်ကို API လက်ခံသည့် '09xxxxxxxxx' ပုံစံသို့ ပြောင်းသည်"""
    cleaned = re.sub(r"[\s\-\(\)]+", "", str(phone or ""))
    if cleaned.startswith("+959"):
        return "09" + cleaned[4:]
    if cleaned.startswith("959"):
        return "09" + cleaned[3:]
    if cleaned.startswith("09"):
        return cleaned
    if cleaned.startswith("9"):
        return "0" + cleaned
    digits = re.sub(r"\D+", "", cleaned)
    return "09" + digits if digits else ""


def is_configured() -> dict:
    """Credential မဖော်ပြဘဲ configuration အခြေအနေကို ပြန်ပေးသည်"""
    phone, password, static_token = _get_credentials()
    target = _get_group_id()
    group_id_hint = f"len={len(target)}, starts={target[:4]}..." if target else ""
    return {
        "target_channel": target,
        "start_date": _start_date_str(),
        "group_configured": bool(target),
        "group_id_hint": group_id_hint,
        "auth_configured": bool((phone and password) or static_token),
        "delay_mins": _delay_mins(),
    }


def get_auth_token(force_refresh: bool = False) -> str:
    """Salone4D site API Bearer token ကို cache ဖြင့် ရယူ/အသစ်ယူသည်"""
    global _cached_token

    with _token_lock:
        phone, password, static_token = _get_credentials()

        if not force_refresh:
            if _cached_token:
                return _cached_token
            if static_token and not (phone and password):
                _cached_token = static_token
                return _cached_token

        if not (phone and password):
            if static_token:
                _cached_token = static_token
                return _cached_token
            logger.warning("SALONE4D_SITE_PHONE / SALONE4D_SITE_PASSWORD are not configured.")
            return ""

        login_url = f"{_api_base()}/login"
        payload = {
            "username": normalize_phone(phone),
            "password": password,
        }
        try:
            _set_run_status(step="login")
            resp = _http_request("POST", login_url, headers=BASE_HEADERS, json_body=payload)
            _set_run_status(login_status=resp.status_code)
            if resp.status_code != 200:
                logger.error(f"Salone4D site login failed: HTTP {resp.status_code} ({resp.text[:160]})")
                _set_run_status(last_error=f"login_http_{resp.status_code}: {resp.text[:160]}")
                return static_token if (not force_refresh and static_token) else ""

            data = resp.json() if resp.content else {}
            token = ""
            if isinstance(data, dict):
                token = data.get("token") or (
                    data.get("data", {}).get("token") if isinstance(data.get("data"), dict) else ""
                )

            if token:
                _cached_token = str(token).strip()
                logger.info("✅ Salone4D site login succeeded and Bearer token cached.")
                return _cached_token

            logger.error("Salone4D site login response did not include a token.")
            return ""
        except Exception as e:
            logger.error(f"Salone4D site login error: {e}")
            _set_run_status(last_error=f"login_exception: {str(e)[:160]}")
            return ""


def _auth_get(path: str, status_key: str = None) -> dict:
    """Bearer token ဖြင့် GET request ပို့ပြီး 401 ဖြစ်ပါက တစ်ကြိမ် auto re-login ပြုလုပ်သည်"""
    token = get_auth_token(force_refresh=False)
    if not token:
        return {}

    url = f"{_api_base()}/{path.lstrip('/')}"
    for attempt in range(2):
        headers = dict(BASE_HEADERS)
        headers["Authorization"] = f"Bearer {token}"
        try:
            resp = _http_request("GET", url, headers=headers)
            if status_key:
                _set_run_status(**{status_key: resp.status_code})
            if resp.status_code == 401 and attempt == 0:
                logger.info("Salone4D site token returned 401; refreshing token and retrying...")
                token = get_auth_token(force_refresh=True)
                if not token:
                    return {}
                continue

            if resp.status_code != 200:
                logger.error(f"GET {path} failed: HTTP {resp.status_code} ({resp.text[:160]})")
                _set_run_status(last_error=f"get_{path}_http_{resp.status_code}: {resp.text[:160]}")
                return {}

            data = resp.json()
            return data if isinstance(data, dict) else {}
        except Exception as e:
            logger.error(f"GET {path} error: {e}")
            _set_run_status(last_error=f"get_{path}_exception: {str(e)[:160]}")
            return {}
    return {}


def fetch_site_latest_result() -> dict:
    """Login မလိုဘဲ salone4d.com မှ latest-result ကို ဆွဲယူသည်"""
    url = f"{_api_base()}/four-d/game/latest-result"
    try:
        _set_run_status(step="fetch_latest_result")
        resp = _http_request("GET", url, headers=BASE_HEADERS)
        _set_run_status(latest_result_status=resp.status_code)
        if resp.status_code != 200:
            logger.error(f"fetch_site_latest_result failed: HTTP {resp.status_code} ({resp.text[:160]})")
            _set_run_status(last_error=f"latest_result_http_{resp.status_code}: {resp.text[:160]}")
            return None
        payload = resp.json()
        data = payload.get("data") if isinstance(payload, dict) else None
        return data if isinstance(data, dict) else None
    except Exception as e:
        logger.error(f"fetch_site_latest_result error: {e}")
        _set_run_status(last_error=f"latest_result_exception: {str(e)[:160]}")
        return None


def fetch_latest_game_and_winners() -> tuple:
    """နောက်ဆုံးပွဲစဉ် game object နှင့် winners sections စာရင်းကို ဆွဲယူသည်"""
    _set_run_status(step="fetch_games")
    games_res = _auth_get("four-d/game/latest-game-dates", status_key="games_status")
    games = games_res.get("data") if isinstance(games_res, dict) else None
    if not isinstance(games, list) or not games:
        logger.warning("No games returned from four-d/game/latest-game-dates.")
        return None, None

    latest_game = games[0]
    game_id = latest_game.get("id")
    if not game_id:
        logger.warning(f"Latest game entry missing id: {latest_game}")
        return None, None

    _set_run_status(step="fetch_winners")
    winners_res = _auth_get(f"four-d/game/{game_id}/winners", status_key="winners_status")
    if not isinstance(winners_res, dict) or "data" not in winners_res:
        logger.warning(f"Failed to fetch winners for game_id={game_id}.")
        return None, None

    sections = winners_res.get("data")
    if not isinstance(sections, list):
        logger.warning(f"Unexpected winners data format for game_id={game_id}: {type(sections)}")
        return None, None

    return latest_game, sections


def parse_iso_to_mmt(iso_str: str):
    """ISO timestamp သို့မဟုတ် YYYY-MM-DD ကို Myanmar timezone aware datetime အဖြစ် ပြောင်းသည်"""
    if not iso_str:
        return None
    s = str(iso_str).strip()
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = MYANMAR_TZ.localize(dt)
        else:
            dt = dt.astimezone(MYANMAR_TZ)
        return dt
    except Exception:
        pass

    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(s, fmt)
            return MYANMAR_TZ.localize(dt)
        except Exception:
            continue
    return None


def _prize_emoji(label: str) -> str:
    low = str(label or "").lower()
    if any(k in low for k in ("1st", "first", "ပထမ")):
        return "🥇"
    if any(k in low for k in ("2nd", "second", "ဒုတိယ")):
        return "🥈"
    if any(k in low for k in ("3rd", "third", "တတိယ")):
        return "🥉"
    return "🎖️"


def _space_number(num_str: str) -> str:
    cleaned = str(num_str or "").strip()
    if len(cleaned) == 4 and cleaned.isdigit():
        return " ".join(cleaned)
    return cleaned


def _parse_amount(val) -> int:
    if val is None or val == "":
        return 0
    try:
        if isinstance(val, (int, float)):
            return int(round(val))
        cleaned = re.sub(r"[^\d.\-]", "", str(val))
        return int(round(float(cleaned))) if cleaned else 0
    except Exception:
        return 0


def _build_header(latest_game: dict, latest_result: dict = None, part_idx: int = None, total_parts: int = None) -> str:
    part_suffix = f" ({part_idx}/{total_parts})" if (part_idx and total_parts and total_parts > 1) else ""
    title = f"🏆 <b>SALONE4D အနိုင်ရသူများ စာရင်း{part_suffix}</b> 🏆"

    raw_date = (latest_game or {}).get("date") or (latest_result or {}).get("result_date") or ""
    dt = parse_iso_to_mmt(raw_date)
    date_str = dt.strftime("%d %b %Y (%a)") if dt else str(raw_date).split("T")[0]

    draw_no = ""
    if isinstance(latest_result, dict) and latest_result.get("draw_number"):
        draw_no = f"Draw No. {latest_result.get('draw_number')}"
    elif isinstance(latest_game, dict) and latest_game.get("draw_number"):
        draw_no = f"Draw No. {latest_game.get('draw_number')}"

    lines = [title]
    if date_str:
        lines.append(f"📅 {date_str}")
    if draw_no:
        lines.append(f"🔢 {draw_no}")
    lines.append("──────────────")
    return "\n".join(lines)


def _format_prize_label(raw_label: str) -> str:
    """API prize type ကို မြန်မာ + အင်္ဂလိပ် label အဖြစ် လှပစွာ ပြောင်းသည်"""
    cleaned = str(raw_label or "Prize").strip()
    low = cleaned.lower()
    mapping = {
        "first": "ပထမဆု",
        "1st": "ပထမဆု",
        "1st prize": "ပထမဆု",
        "second": "ဒုတိယဆု",
        "2nd": "ဒုတိယဆု",
        "2nd prize": "ဒုတိယဆု",
        "third": "တတိယဆု",
        "3rd": "တတိယဆု",
        "3rd prize": "တတိယဆု",
        "starter": "အထူးဆု (Starter)",
        "starter prize": "အထူးဆု (Starter)",
        "con": "နှစ်သိမ့်ဆု (Consolation)",
        "consolation": "နှစ်သိမ့်ဆု (Consolation)",
        "consolation prize": "နှစ်သိမ့်ဆု (Consolation)",
        "round": "အပတ်လည်ဆု (Round)",
        "round prize": "အပတ်လည်ဆု (Round)",
    }
    return mapping.get(low, cleaned)


def format_winner_messages(latest_game: dict, sections: list, latest_result: dict = None) -> list:
    """
    Salone4D website winners စာရင်းကို Telegram HTML messages များအဖြစ် ဖန်တီးသည်
    (4,096 chars ကန့်သတ်ချက်အောက် ရှိစေရန် 3,800 chars ဖြင့် အလိုအလျောက် ခွဲပေးသည်)
    """
    sections = sections or []
    total_winners = 0
    blocks = []

    for sec in sections:
        if not isinstance(sec, dict):
            continue
        winners = sec.get("winners") or []
        if not isinstance(winners, list) or not winners:
            continue

        prize_type_raw = str(sec.get("result_number_type") or "Prize").strip()
        prize_type = html.escape(_format_prize_label(prize_type_raw))
        raw_num = str(sec.get("result_number") or "").strip()
        result_num = html.escape(raw_num)
        emoji = _prize_emoji(prize_type_raw)

        if result_num:
            sec_header = f"\n{emoji} <b>{prize_type}</b> — 【<b>{result_num}</b>】"
        else:
            sec_header = f"\n{emoji} <b>{prize_type}</b>"
        sec_lines = [sec_header]
        for idx, w in enumerate(winners, start=1):
            if not isinstance(w, dict):
                continue
            name = html.escape(str(w.get("full_name") or w.get("name") or "Winner").strip())
            amount = _parse_amount(w.get("win_amount"))
            total_winners += 1
            sec_lines.append(f"   {idx}. <b>{name}</b> — {amount:,} Ks")

        if len(sec_lines) > 1:
            blocks.append("\n".join(sec_lines))

    # Zero-winner case
    if total_winners == 0:
        header = _build_header(latest_game, latest_result)
        return [
            f"{header}\n\n"
            "ℹ️ ယနေ့ပွဲစဉ်အတွက် အနိုင်ရသူ မရှိသေးပါ။\n\n"
            "🌐 www.salone4d.com"
        ]

    footer = (
        "\n──────────────\n"
        "🍀 ကံထူးရှင်များအားလုံး ဂုဏ်ယူပါသည်!\n"
        "🌐 www.salone4d.com"
    )

    # Reserve room for header + "(99/99)" suffix
    sample_header = _build_header(latest_game, latest_result, part_idx=99, total_parts=99)
    max_body = MAX_TELEGRAM_LEN - len(sample_header) - 4

    # Split into line-safe chunks so even a single giant section splits cleanly
    raw_chunks = []
    current = ""

    def _push_chunk(text: str):
        t = text.strip()
        if t:
            raw_chunks.append(t)

    for block in blocks:
        candidate = f"{current}\n{block}" if current else block
        if len(candidate) <= max_body:
            current = candidate
            continue

        if current:
            _push_chunk(current)
            current = ""

        if len(block) <= max_body:
            current = block
            continue

        # Block itself exceeds max_body -> split by lines
        for line in block.splitlines():
            line_candidate = f"{current}\n{line}" if current else line
            if len(line_candidate) <= max_body:
                current = line_candidate
            else:
                _push_chunk(current)
                current = line

    # Attach footer to last chunk if it fits, else put footer in its own chunk
    if current:
        if len(current) + len(footer) + 1 <= max_body:
            current = f"{current}\n{footer}"
            _push_chunk(current)
        else:
            _push_chunk(current)
            _push_chunk(footer.strip())
    elif raw_chunks:
        if len(raw_chunks[-1]) + len(footer) + 1 <= max_body:
            raw_chunks[-1] = f"{raw_chunks[-1]}\n{footer}"
        else:
            _push_chunk(footer.strip())

    total_parts = len(raw_chunks)
    messages = []
    for i, body in enumerate(raw_chunks, start=1):
        hdr = _build_header(latest_game, latest_result, part_idx=i, total_parts=total_parts)
        messages.append(f"{hdr}\n{body}")
    return messages


def send_group_messages(messages: list, chat_id: str = None) -> bool:
    """Telegram Group သို့ message chunks များကို အစဉ်လိုက် ပို့ပေးသည်"""
    target = _get_group_id(chat_id)
    if not target:
        logger.error("❌ WINNER_GROUP_ID is not configured.")
        return False

    token = getattr(config, "BOT_TOKEN", None) or os.getenv("BOT_TOKEN", "")
    if not token:
        logger.error("❌ BOT_TOKEN is missing; cannot send winner messages to group.")
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    all_ok = True
    sent_count = 0
    _set_run_status(sent_chunks=0)

    for i, text in enumerate(messages):
        payload = {
            "chat_id": target,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        try:
            resp = _http_request("POST", url, json_body=payload)
            if resp.status_code == 429:
                retry_after = 3
                try:
                    retry_after = int(resp.json().get("parameters", {}).get("retry_after", 3))
                except Exception:
                    pass
                wait_s = min(max(retry_after, 1) + 1, 10)
                logger.warning(f"Telegram 429 rate limit on chunk {i + 1}; sleeping {wait_s}s and retrying once...")
                time.sleep(wait_s)
                resp = _http_request("POST", url, json_body=payload)

            data = resp.json() if resp.content else {}

            # Auto-handle Telegram Supergroup migration (migrate_to_chat_id)
            migrate_id = (data.get("parameters") or {}).get("migrate_to_chat_id") if isinstance(data, dict) else None
            if not data.get("ok") and migrate_id:
                target = str(migrate_id)
                payload["chat_id"] = target
                _set_run_status(migrated_chat_id=target)
                logger.info(f"Telegram migrated group to supergroup ID {target}; retrying chunk {i + 1}...")
                resp = _http_request("POST", url, json_body=payload)
                data = resp.json() if resp.content else {}

            if not data.get("ok"):
                logger.warning(f"Group sendMessage HTML failed ({data.get('description')}). Retrying plain text...")
                payload.pop("parse_mode", None)
                resp = _http_request("POST", url, json_body=payload)
                data = resp.json() if resp.content else {}

            if data.get("ok"):
                sent_count += 1
                _set_run_status(sent_chunks=sent_count)
                logger.info(f"✅ Sent site winners chunk {i + 1}/{len(messages)} to {target}")
            else:
                logger.error(f"❌ Failed to send site winners chunk {i + 1}/{len(messages)}: {data}")
                _set_run_status(last_error=f"tg_chunk_{i + 1}: {str(data)[:160]}")
                all_ok = False
        except Exception as e:
            logger.error(f"❌ Exception sending site winners chunk {i + 1}/{len(messages)}: {e}")
            _set_run_status(last_error=f"tg_chunk_{i + 1}_exc: {str(e)[:160]}")
            all_ok = False

        if i < len(messages) - 1:
            time.sleep(0.6)

    return all_ok


def get_last_posted_key() -> str:
    path = _last_posted_file()
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                val = f.read().strip()
                if val:
                    _POSTED_SITE_WINNER_KEYS.add(val)
                return val
        except Exception as e:
            logger.warning(f"Error reading {path}: {e}")
    return ""


def set_last_posted_key(key: str):
    if not key:
        return
    val = str(key).strip()
    _POSTED_SITE_WINNER_KEYS.add(val)
    path = _last_posted_file()
    try:
        os.makedirs(os.path.dirname(path) or "data", exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(val)
    except Exception as e:
        logger.warning(f"Error writing {path}: {e}")


def save_pending_draw(draw_no: str, ready_at_iso: str):
    path = _pending_file()
    try:
        os.makedirs(os.path.dirname(path) or "data", exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"draw_no": str(draw_no or "").strip(), "ready_at": ready_at_iso}, f, ensure_ascii=False)
    except Exception as e:
        logger.warning(f"Error saving {path}: {e}")


def load_pending_draw() -> dict:
    path = _pending_file()
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except Exception:
            return {}
    return {}


def clear_pending_draw():
    path = _pending_file()
    try:
        if os.path.exists(path):
            os.remove(path)
    except Exception as e:
        logger.warning(f"Error removing {path}: {e}")


def _build_dedupe_key(latest_game: dict, latest_result: dict = None) -> str:
    game_id = (latest_game or {}).get("id")
    draw_no = ""
    if isinstance(latest_result, dict) and latest_result.get("draw_number"):
        draw_no = str(latest_result.get("draw_number")).strip()
    elif isinstance(latest_game, dict) and latest_game.get("draw_number"):
        draw_no = str(latest_game.get("draw_number")).strip()

    if game_id and draw_no:
        return f"game_{game_id}_draw_{draw_no}"
    if game_id:
        return f"game_{game_id}"
    return draw_no


def _count_winners(sections: list) -> int:
    total = 0
    for sec in sections or []:
        if isinstance(sec, dict) and isinstance(sec.get("winners"), list):
            total += sum(1 for w in sec["winners"] if isinstance(w, dict))
    return total


def post_latest_site_winners(force: bool = False, chat_id: str = None, dry_run: bool = False) -> dict:
    """www.salone4d.com မှ နောက်ဆုံးအနိုင်ရသူစာရင်းကို ဆွဲယူပြီး Telegram Group သို့ ပို့သည်"""
    global _active_thread_id
    with _status_lock:
        _active_thread_id = threading.get_ident()
        LAST_RUN_STATUS.clear()
        LAST_RUN_STATUS.update({
            "state": "running",
            "http_client": "httpx",
            "step": "init",
            "dry_run": bool(dry_run),
            "started_at": _now_mmt_str(),
            "finished_at": None,
            "latest_result_status": None,
            "login_status": None,
            "games_status": None,
            "winners_status": None,
            "total_winners": 0,
            "chunks": 0,
            "sent_chunks": 0,
            "migrated_chat_id": None,
            "last_error": None,
            "result": None,
        })

    def _finish(res: dict, state: str = None) -> dict:
        global _active_thread_id
        final_state = state or ("done" if res.get("ok") else "error")
        with _status_lock:
            _active_thread_id = None
            LAST_RUN_STATUS.update(state=final_state, step="done", finished_at=_now_mmt_str(), result=res)
        return res

    try:
        if not force and not dry_run and _is_before_start_date():
            start_d = _start_date_str()
            logger.info(f"ℹ️ Before SITE_WINNER_START_DATE ({start_d}). Skipping site winners post.")
            clear_pending_draw()
            return _finish({"ok": True, "skipped": True, "reason": "before_start_date", "start_date": start_d})

        target_group = _get_group_id(chat_id)
        if not target_group and not dry_run:
            return _finish({"ok": False, "reason": "CHANNEL_ID is not configured"})

        phone, password, static_token = _get_credentials()
        if not ((phone and password) or static_token):
            return _finish({"ok": False, "reason": "SALONE4D_SITE_PHONE/PASSWORD (or SALONE4D_SITE_TOKEN) is not configured"})

        latest_result = fetch_site_latest_result()
        latest_game, sections = fetch_latest_game_and_winners()
        if latest_game is None or sections is None:
            return _finish({"ok": False, "reason": "failed_to_fetch_winners"})

        key = _build_dedupe_key(latest_game, latest_result)
        last_key = get_last_posted_key()
        if not force and not dry_run and key and (key == last_key or key in _POSTED_SITE_WINNER_KEYS):
            logger.info(f"ℹ️ Site winners for {key} already posted. Skipping duplicate.")
            clear_pending_draw()
            return _finish({"ok": True, "skipped": True, "reason": "already_posted", "key": key})

        _set_run_status(step="format")
        total_winners = _count_winners(sections)
        messages = format_winner_messages(latest_game, sections, latest_result)
        _set_run_status(total_winners=total_winners, chunks=len(messages))

        if dry_run:
            return _finish({
                "ok": True,
                "dry_run": True,
                "key": key,
                "total_winners": total_winners,
                "chunks": len(messages),
                "preview": messages[0][:300] if messages else "",
            })

        _set_run_status(step="send_telegram")
        sent = send_group_messages(messages, chat_id=target_group)
        if not sent:
            return _finish({
                "ok": False,
                "reason": "telegram_send_failed",
                "key": key,
                "total_winners": total_winners,
                "chunks": len(messages),
            })

        if key:
            set_last_posted_key(key)
        clear_pending_draw()
        return _finish({
            "ok": True,
            "posted": True,
            "key": key,
            "total_winners": total_winners,
            "chunks": len(messages),
        })
    finally:
        with _status_lock:
            _active_thread_id = None


def schedule_site_winner_post(result_data: dict, delay_seconds: int = None):
    """4D Result ထွက်ပြီး မိနစ် ၂၀ အကြာတွင် website winners ပို့ရန် timer နှင့် pending file မှတ်သားသည်"""
    if _is_before_start_date():
        logger.info(f"ℹ️ Before SITE_WINNER_START_DATE ({_start_date_str()}). Not scheduling site winners post.")
        return

    if delay_seconds is None:
        delay_seconds = _delay_mins() * 60

    draw_no = str((result_data or {}).get("draw_no_str", "")).strip()
    ready_at = datetime.now(MYANMAR_TZ) + timedelta(seconds=delay_seconds)
    save_pending_draw(draw_no, ready_at.isoformat())
    logger.info(f"⏳ Scheduled site winners group post for {draw_no or 'latest draw'} at {ready_at.strftime('%Y-%m-%d %H:%M:%S MMT')}")

    def _delayed_worker():
        time.sleep(delay_seconds)
        try:
            res = post_latest_site_winners(force=False)
            logger.info(f"Site winners delayed post result: {res}")
        except Exception as e:
            logger.error(f"Error in delayed site winners post: {e}")

    threading.Thread(target=_delayed_worker, daemon=True).start()


def check_and_post_site_winners_if_due(force: bool = False) -> dict:
    """
    Safety-net checker (Render Restart ဖြစ်သွားခဲ့လျှင်တောင် မပျက်ကွက်စေရန်):
    - Pending draw ရှိပြီး ready_at ကျော်သွားပါက ပို့မည်
    - Draw နေ့ (Wed/Sat/Sun) တွင် salone4d.com latest-result updated_at မှ မိနစ် ၂၀ ပြည့်ပြီးပါက ပို့မည်
    """
    if force:
        return post_latest_site_winners(force=True)

    now = datetime.now(MYANMAR_TZ)

    if _is_before_start_date(now):
        return {"ok": True, "skipped": True, "reason": "before_start_date", "start_date": _start_date_str()}

    # 1. Check persisted pending draw first
    pending = load_pending_draw()
    if pending:
        ready_dt = parse_iso_to_mmt(pending.get("ready_at", ""))
        if ready_dt and now >= ready_dt:
            logger.info(f"⏰ Pending site winners draw ({pending.get('draw_no')}) is due. Posting...")
            return post_latest_site_winners(force=False)

    # 2. Only check live API automatically on draw weekdays
    if now.weekday() not in DRAW_WEEKDAYS:
        return {"ok": True, "skipped": True, "reason": "not_draw_day"}

    latest_result = fetch_site_latest_result()
    if not latest_result:
        return {"ok": False, "reason": "failed_to_fetch_latest_result"}

    res_dt = parse_iso_to_mmt(latest_result.get("result_date", ""))
    upd_dt = parse_iso_to_mmt(latest_result.get("updated_at", ""))
    if not res_dt or not upd_dt:
        return {"ok": True, "skipped": True, "reason": "missing_timestamps"}

    if res_dt.date() != now.date():
        return {"ok": True, "skipped": True, "reason": "result_not_today"}

    delay = timedelta(minutes=_delay_mins())
    if now >= upd_dt + delay:
        logger.info(
            f"⏰ Site result Draw {latest_result.get('draw_number')} updated at "
            f"{upd_dt.strftime('%H:%M MMT')} (+{_delay_mins()}m reached). Checking/posting winners..."
        )
        return post_latest_site_winners(force=False)

    return {"ok": True, "skipped": True, "reason": "waiting_delay"}

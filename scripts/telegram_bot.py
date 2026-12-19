#!/usr/bin/env python3
# ============================================================
#  telegram_bot.py  ―  텔레그램으로 집 맥북의 자동화를 원격 실행하는 봇
#
#  하는 일
#   - 텔레그램 Bot API (long-polling) 로 명령을 받아 실행하고 결과를 답장합니다.
#   - 외부 라이브러리 없이 파이썬 표준 라이브러리만 사용합니다.
#
#  준비 (처음 한 번)
#   1) 같은 폴더에 bot_token.txt 파일을 만들고, @BotFather 가 준 봇 토큰을 한 줄로 넣습니다.
#   2) 휴대폰 텔레그램에서 그 봇에게 /start 를 보내면, 그 채팅의 chat_id 가
#      allowed_chat_id.txt 에 저장되고 이후에는 그 채팅만 명령을 실행합니다.
#      (다른 사람이 봇을 찾아 메시지를 보내도 무시합니다)
#
#  실행
#    python3 telegram_bot.py                                       # 앞에서 실행 (종료: Control+C)
#    nohup python3 telegram_bot.py > logs/telegram_bot.out 2>&1 &  # 백그라운드 실행
#    pkill -f telegram_bot.py                                      # 백그라운드 봇 끄기
#
#  명령어
#    /status     오늘 로그 마지막 15줄 · crontab · caffeinate 실행 여부
#    /click      naver_click.py 실행
#    /blog       naver_blog_draft.py 실행
#    /designhub  designhub_upload.py 실행
#    /adpost     adpost_check.py 실행 (네이버 애드포스트 수익·노출 조회)
#    /card       card_sms_check.py --cycle 실행 (법인카드 6142 승인·취소 문자 요약)
#    /help       명령어 목록
#
#  ※ bot_token.txt · allowed_chat_id.txt 는 절대 공유하거나 GitHub 에 올리지 마세요.
# ============================================================
from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid

HERE = pathlib.Path(__file__).resolve().parent
LOG_DIR = HERE / "logs"
BOT_LOG_PATH = LOG_DIR / "telegram_bot.log"
TOKEN_FILE = HERE / "bot_token.txt"
ALLOWED_FILE = HERE / "allowed_chat_id.txt"
LOCK_FILE = LOG_DIR / ".automation.lock"

VENV_PY = pathlib.Path.home() / ".home_auto_venv" / "bin" / "python3"

API_BASE = "https://api.telegram.org/bot{token}/{method}"

POLL_TIMEOUT = 30
HTTP_TIMEOUT = 45
MAX_MESSAGE = 4096
LOG_TAIL_CHARS = 3000
LOG_TAIL_LINES = 15
RUN_TIMEOUT = 900

SCRIPTS = {
    "click": {"script": "naver_click.py", "label": "/click"},
    "blog": {"script": "naver_blog_draft.py", "label": "/blog"},
    "designhub": {"script": "designhub_upload.py", "label": "/designhub"},
    "adpost": {"script": "adpost_check.py", "label": "/adpost", "photo": "adpost-latest.png"},
    "card": {
        "script": "card_sms_check.py",
        "label": "/card",
        "args": ["--cycle"],
        "timeout": 60,
        "lock": False,
        "hint_2": "시스템 설정 → 개인정보 보호 및 보안 → 전체 디스크 접근 권한 → 터미널(Terminal)을 켜 주세요.",
    },
}

HELP_TEXT = (
    "🤖 맥북 원격 자동화 봇 — 사용 가능한 명령어\n"
    "\n"
    "/status — 맥북 상태 (오늘 로그 마지막 15줄 · crontab · caffeinate)\n"
    "/click — 네이버페이 적립 링크 실행 (naver_click.py)\n"
    "/blog — 네이버 블로그 임시저장 (naver_blog_draft.py)\n"
    "/designhub — 디자인허브 '제출 예정' 업로드 (designhub_upload.py)\n"
    "/adpost — 네이버 애드포스트 수익·노출 조회 (adpost_check.py)\n"
    "/card — 법인카드(MY COMPANY 6142) 문자 승인·취소 요약 · 이번 주기 16일~15일 (card_sms_check.py)\n"
    "/help — 이 명령어 목록 보기\n"
    "\n"
    "· 실행 명령을 보내면 \"실행 중이에요...\" 답장 뒤 결과를 보내 드려요.\n"
    "· 등록된 chat_id 한 곳의 메시지만 실행해요."
)


# ------------------------------------------------------------
# 봇 로그 (logs/telegram_bot.log)
# ------------------------------------------------------------
def bot_log(message: str) -> None:
    stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"{stamp} {message}"
    print(line, flush=True)
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(BOT_LOG_PATH, "a", encoding="utf-8") as fp:
            fp.write(line + "\n")
    except OSError:
        pass


# ------------------------------------------------------------
# 텔레그램 Bot API
# ------------------------------------------------------------
class TelegramError(Exception):
    def __init__(self, code: int, description: str):
        super().__init__(f"{code}: {description}")
        self.code = code
        self.description = description


def _http_error_to_telegram(exc: urllib.error.HTTPError) -> TelegramError:
    body = ""
    try:
        body = exc.read().decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        pass
    code = exc.code
    description = body or str(exc)
    try:
        parsed = json.loads(body)
        description = str(parsed.get("description") or description)
        code = int(parsed.get("error_code") or code)
    except Exception:  # noqa: BLE001
        pass
    return TelegramError(code, description)


def _parse_telegram_response(raw: str):
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        raise TelegramError(0, "텔레그램 응답을 해석하지 못했어요") from None
    if not payload.get("ok"):
        raise TelegramError(
            int(payload.get("error_code") or 0),
            str(payload.get("description") or "unknown error"),
        )
    return payload.get("result")


def api_call(token: str, method: str, params: dict | None = None, timeout: float = HTTP_TIMEOUT):
    url = API_BASE.format(token=token, method=method)
    data = None
    headers = {}
    if params is not None:
        data = json.dumps(params, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    request = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raise _http_error_to_telegram(exc) from None
    return _parse_telegram_response(raw)


def safe_error(exc: Exception, token: str) -> str:
    """오류 문자열에 혹시 섞여 있을 봇 토큰을 지우고 돌려줍니다."""
    text = str(exc)
    if token:
        text = text.replace(token, "***")
    return f"{exc.__class__.__name__}: {text}"


def clamp_message(text: str, limit: int = MAX_MESSAGE) -> str:
    """텔레그램 메시지 길이 제한(4096자)을 넘지 않게 자릅니다."""
    text = text or ""
    if len(text) <= limit:
        return text
    note = "…(앞부분 생략)\n"
    return note + text[-(limit - len(note)):]


def tail_chars(text: str, limit: int = LOG_TAIL_CHARS) -> str:
    """긴 로그는 마지막 limit 자만 남깁니다."""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return "…(앞부분 생략)\n" + text[-limit:]


def send_message(token: str, chat_id: int, text: str, reply_to: int | None = None) -> bool:
    payload = {
        "chat_id": chat_id,
        "text": clamp_message(text),
        "disable_web_page_preview": True,
    }
    if reply_to:
        payload["reply_to_message_id"] = reply_to
    try:
        api_call(token, "sendMessage", payload, timeout=30)
        return True
    except TelegramError as exc:
        bot_log(f"sendMessage 실패: {exc.code} {exc.description}")
    except Exception as exc:  # noqa: BLE001
        bot_log(f"sendMessage 오류: {safe_error(exc, token)}")
    return False


def build_photo_multipart(
    boundary: str,
    chat_id: int,
    photo_path: pathlib.Path,
    caption: str = "",
    reply_to: int | None = None,
) -> bytes:
    """Telegram sendPhoto 용 multipart/form-data 본문을 만듭니다 (표준 라이브러리만)."""
    chunks: list[bytes] = []

    def add_field(name: str, value: str) -> None:
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n'
                "\r\n"
                f"{value}\r\n"
            ).encode("utf-8")
        )

    add_field("chat_id", str(chat_id))
    if reply_to:
        add_field("reply_to_message_id", str(reply_to))
    if caption:
        add_field("caption", clamp_message(caption, 1024))
    chunks.append(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="photo"; filename="{photo_path.name}"\r\n'
            "Content-Type: image/png\r\n"
            "\r\n"
        ).encode("utf-8")
    )
    chunks.append(pathlib.Path(photo_path).read_bytes())
    chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks)


def send_photo(
    token: str,
    chat_id: int,
    photo_path: pathlib.Path,
    caption: str = "",
    reply_to: int | None = None,
) -> bool:
    """Telegram sendPhoto API 로 이미지를 보냅니다."""
    boundary = "----HomeAutoBoundary" + uuid.uuid4().hex
    try:
        body = build_photo_multipart(boundary, chat_id, pathlib.Path(photo_path), caption=caption, reply_to=reply_to)
        request = urllib.request.Request(
            API_BASE.format(token=token, method="sendPhoto"),
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        with urllib.request.urlopen(request, timeout=60) as response:
            raw = response.read().decode("utf-8", "replace")
        _parse_telegram_response(raw)
        return True
    except TelegramError as exc:
        bot_log(f"sendPhoto 실패: {exc.code} {exc.description}")
    except Exception as exc:  # noqa: BLE001
        bot_log(f"sendPhoto 오류: {safe_error(exc, token)}")
    return False


# ------------------------------------------------------------
# 파일 읽기/쓰기 (토큰 · 허용 chat_id)
# ------------------------------------------------------------
def read_token() -> str:
    if not TOKEN_FILE.exists():
        return ""
    try:
        raw = TOKEN_FILE.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return ""
    for line in raw.splitlines():
        line = line.strip().strip('"').strip("'").strip()
        if line and not line.startswith("#"):
            return line
    return ""


def read_allowed_chat_id():
    """allowed_chat_id.txt 의 chat_id.
    파일이 없으면 None, 내용이 잘못됐으면 False 를 돌려줍니다."""
    if not ALLOWED_FILE.exists():
        return None
    try:
        raw = ALLOWED_FILE.read_text(encoding="utf-8-sig", errors="replace").strip()
    except OSError:
        return False
    first = raw.split()[0] if raw else ""
    try:
        return int(first)
    except ValueError:
        return False


def save_allowed_chat_id(chat_id: int) -> None:
    ALLOWED_FILE.write_text(f"{chat_id}\n", encoding="utf-8")


# ------------------------------------------------------------
# 실행 중 lock (다른 작업과 겹치지 않게)
# ------------------------------------------------------------
def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def read_lock() -> dict:
    try:
        data = json.loads(LOCK_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _lock_is_stale() -> bool:
    info = read_lock()
    pid = info.get("pid")
    if isinstance(pid, int) and pid > 0:
        if pid == os.getpid():
            # 같은 봇 프로세스가 잡고 있는 lock → 실행 중인 작업이 있는 것
            return False
        return not _pid_alive(pid)
    try:
        return (time.time() - LOCK_FILE.stat().st_mtime) > 600
    except OSError:
        return True


def acquire_lock(command_key: str) -> bool:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    for attempt in range(2):
        try:
            fd = os.open(str(LOCK_FILE), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            if attempt == 0 and _lock_is_stale():
                try:
                    LOCK_FILE.unlink()
                except OSError:
                    pass
                continue
            return False
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            json.dump(
                {
                    "pid": os.getpid(),
                    "command": command_key,
                    "started": dt.datetime.now().isoformat(timespec="seconds"),
                },
                fp,
                ensure_ascii=False,
            )
        return True
    return False


def release_lock() -> None:
    try:
        LOCK_FILE.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        bot_log(f"lock 해제 실패: {exc.__class__.__name__}")


def lock_summary() -> str:
    if not LOCK_FILE.exists():
        return ""
    info = read_lock()
    key = info.get("command")
    if isinstance(key, str) and key in SCRIPTS:
        return f"{SCRIPTS[key]['label']} 실행 중"
    return "다른 작업 실행 중"


# ------------------------------------------------------------
# /status 내용
# ------------------------------------------------------------
def today_log_path() -> pathlib.Path:
    return LOG_DIR / f"{dt.date.today().isoformat()}.log"


def today_log_tail_lines(count: int = LOG_TAIL_LINES) -> list[str]:
    path = today_log_path()
    if not path.exists():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    return lines[-count:]


def crontab_summary() -> str:
    try:
        proc = subprocess.run(
            ["crontab", "-l"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
    except FileNotFoundError:
        return "(crontab 명령을 찾을 수 없어요)"
    except subprocess.TimeoutExpired:
        return "(crontab 확인 시간 초과)"
    except Exception as exc:  # noqa: BLE001
        return f"(crontab 확인 실패: {exc.__class__.__name__})"
    text = (proc.stdout or "").strip()
    if proc.returncode != 0 or not text:
        err = (proc.stderr or "").strip()
        if err and "no crontab" not in err.lower():
            return f"(등록된 crontab 없음 — {err.splitlines()[0][:120]})"
        return "(등록된 crontab 없음)"
    return "\n".join(text.splitlines()[:20])


def caffeinate_summary() -> str:
    try:
        proc = subprocess.run(
            ["pgrep", "-x", "caffeinate"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
    except FileNotFoundError:
        return "(pgrep 명령을 찾을 수 없어요)"
    except Exception as exc:  # noqa: BLE001
        return f"(확인 실패: {exc.__class__.__name__})"
    pids = [p for p in (proc.stdout or "").split() if p.strip()]
    if proc.returncode == 0 and pids:
        shown = ", ".join(pids[:5]) + (" 외" if len(pids) > 5 else "")
        return f"실행 중 ✅ (PID {shown})"
    return "실행 중 아님 ❌"


def build_status_text() -> str:
    now = dt.datetime.now()
    today = now.date().isoformat()
    parts: list[str] = [
        "📊 맥북 상태",
        f"· 시각: {now.strftime('%Y-%m-%d %H:%M:%S')}",
        "",
        f"📄 오늘 로그 (logs/{today}.log 마지막 {LOG_TAIL_LINES}줄)",
    ]
    lines = today_log_tail_lines(LOG_TAIL_LINES)
    parts.append("\n".join(lines) if lines else "(오늘 로그가 아직 없어요)")
    parts.append("")
    parts.append("🕒 crontab -l")
    parts.append(crontab_summary())
    parts.append("")
    parts.append("☕ caffeinate (맥북 잠자기 방지)")
    parts.append(caffeinate_summary())
    parts.append("")
    parts.append("⏳ 텔레그램 봇 작업")
    busy = lock_summary()
    parts.append(f"실행 중: {busy}" if busy else "실행 중인 작업 없음")
    return clamp_message("\n".join(parts))


# ------------------------------------------------------------
# 스크립트 실행 (/click · /blog · /designhub)
# ------------------------------------------------------------
def pick_python() -> str:
    """~/.home_auto_venv/bin/python3 를 우선 쓰고, 없으면 지금 파이썬을 씁니다."""
    if VENV_PY.exists():
        return str(VENV_PY)
    return sys.executable


def script_timeout(key: str) -> int:
    """명령별 실행 제한 시간(초). 기본은 RUN_TIMEOUT."""
    return int(SCRIPTS.get(key, {}).get("timeout", RUN_TIMEOUT))


def result_headline(key: str, exit_code: int, elapsed: float) -> str:
    label = SCRIPTS[key]["label"]
    secs = f"{elapsed:.0f}초"
    timeout = script_timeout(key)
    if exit_code == 0:
        return f"✅ {label} 완료 ({secs})"
    if exit_code == 3:
        return (
            f"⚠️ {label} 로그인 세션 만료 (exit 3, {secs})\n"
            "→ 맥북에서 python3 login_once.py 를 다시 실행해 주세요."
        )
    if exit_code == 2:
        hint = SCRIPTS[key].get("hint_2") or "맥북에서 bash setup_mac.sh 를 실행해 주세요."
        return (
            f"⚠️ {label} 세팅 필요 (exit 2, {secs})\n"
            f"→ {hint}"
        )
    if exit_code == 130:
        return f"⏹️ {label} 중지됨 (exit 130, {secs})"
    if exit_code == -1:
        return f"⏰ {label} 시간 초과 ({timeout}초) — 강제로 멈췄어요."
    return f"❌ {label} 실패 (exit {exit_code}, {secs})"


def _file_mtime(path: pathlib.Path | None) -> float:
    if path is None:
        return 0.0
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def run_script_job(token: str, key: str, chat_id: int, reply_to: int | None) -> None:
    info = SCRIPTS[key]
    label = info["label"]
    script_path = HERE / info["script"]
    photo_name = info.get("photo")
    photo_path = (LOG_DIR / photo_name) if photo_name else None
    photo_before = _file_mtime(photo_path)
    timeout = script_timeout(key)
    uses_lock = bool(info.get("lock", True))
    extra_args = list(info.get("args") or [])
    started = time.time()
    try:
        if not script_path.exists():
            send_message(token, chat_id, f"⚠️ {label} — 스크립트 파일이 없어요: {script_path.name}", reply_to=reply_to)
            return
        python = pick_python()
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env.setdefault("PYTHONIOENCODING", "utf-8")
        bot_log(f"[{label}] 실행 시작 · python={python}")
        exit_code = -1
        output = ""
        try:
            proc = subprocess.run(
                [python, str(script_path), *extra_args],
                cwd=str(HERE),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                env=env,
            )
            exit_code = proc.returncode
            output = (proc.stdout or "").strip()
            stderr = (proc.stderr or "").strip()
            if stderr:
                output = f"{output}\n[stderr]\n{stderr}".strip()
        except subprocess.TimeoutExpired as exc:
            exit_code = -1
            partial = exc.stdout or ""
            if isinstance(partial, bytes):
                partial = partial.decode("utf-8", "replace")
            partial = partial.strip()
            output = (partial + f"\n⏰ {timeout}초 안에 끝나지 않아 멈췄어요.").strip()
        elapsed = time.time() - started
        bot_log(f"[{label}] 종료 · exit={exit_code} · {elapsed:.0f}초")
        headline = result_headline(key, exit_code, elapsed)
        body = output
        if not body:
            log_lines = today_log_tail_lines(LOG_TAIL_LINES)
            body = "\n".join(log_lines) if log_lines else "(출력 없음)"
        text = f"{headline}\n\n{tail_chars(body, LOG_TAIL_CHARS)}"
        send_message(token, chat_id, text, reply_to=reply_to)
        if photo_path is not None and _file_mtime(photo_path) > photo_before:
            send_photo(
                token,
                chat_id,
                photo_path,
                caption=f"{label} 화면 (logs/{photo_path.name})",
                reply_to=reply_to,
            )
    finally:
        if uses_lock:
            release_lock()


def start_job(token: str, key: str, chat_id: int, reply_to: int | None) -> None:
    label = SCRIPTS[key]["label"]
    uses_lock = bool(SCRIPTS[key].get("lock", True))
    if uses_lock and not acquire_lock(key):
        busy = lock_summary() or "다른 작업 실행 중"
        send_message(token, chat_id, f"⏳ 이미 {busy}이에요. 끝난 뒤에 다시 보내 주세요.", reply_to=reply_to)
        return
    send_message(token, chat_id, f"⏳ {label} 실행 중이에요...", reply_to=reply_to)
    thread = threading.Thread(
        target=run_script_job,
        args=(token, key, chat_id, reply_to),
        name=f"job-{key}",
        daemon=True,
    )
    thread.start()


# ------------------------------------------------------------
# 명령어 처리
# ------------------------------------------------------------
def parse_command(text: str) -> tuple[str, str]:
    text = (text or "").strip()
    if not text.startswith("/"):
        return "", text
    parts = text.split(None, 1)
    head = parts[0][1:]
    cmd = head.split("@", 1)[0].strip().lower()
    args = parts[1].strip() if len(parts) > 1 else ""
    return cmd, args


def handle_update(token: str, update: dict) -> None:
    message = update.get("message")
    if not isinstance(message, dict):
        return
    chat = message.get("chat")
    if not isinstance(chat, dict) or chat.get("id") is None:
        return
    chat_id = chat["id"]
    text = message.get("text")
    if not isinstance(text, str) or not text.strip():
        return
    msg_id = message.get("message_id")
    reply_to = msg_id if isinstance(msg_id, int) else None

    # 1) 보안 잠금: allowed_chat_id.txt 가 없으면 첫 메시지의 chat_id 를 저장하고,
    #    이후에는 그 chat_id 의 메시지만 실행합니다.
    new_bind = False
    allowed_id = read_allowed_chat_id()
    if allowed_id is None:
        try:
            save_allowed_chat_id(chat_id)
        except OSError as exc:
            bot_log(f"allowed_chat_id.txt 저장 실패: {exc.__class__.__name__}")
            return
        allowed_id = chat_id
        new_bind = True
        bot_log(f"보안 잠금: 첫 메시지 chat_id={chat_id} 를 allowed_chat_id.txt 에 저장했어요.")
    elif allowed_id is False:
        bot_log("allowed_chat_id.txt 내용이 숫자가 아니에요. 파일을 확인해 주세요.")
        return
    elif chat_id != allowed_id:
        who = chat.get("username") or chat.get("first_name") or chat.get("type") or "?"
        bot_log(f"무시: 허용되지 않은 chat_id={chat_id} ({who}) 의 메시지")
        return

    cmd, _args = parse_command(text)
    bot_log(f"명령 수신 chat_id={chat_id}: /{cmd or '(텍스트)'}")

    if cmd in ("start", "help"):
        reply = HELP_TEXT
        if new_bind:
            reply = (
                f"🔒 이 채팅(chat_id {chat_id})을 관리자로 등록했어요.\n"
                "이제 이 채팅의 명령만 실행합니다.\n\n" + HELP_TEXT
            )
        send_message(token, chat_id, reply, reply_to=reply_to)
        return

    if not cmd:
        reply = "명령어로 보내 주세요. 아래 목록을 참고하세요.\n\n" + HELP_TEXT
        if new_bind:
            reply = f"🔒 이 채팅(chat_id {chat_id})을 관리자로 등록했어요.\n\n" + reply
        send_message(token, chat_id, reply, reply_to=reply_to)
        return

    if cmd == "status":
        send_message(token, chat_id, build_status_text(), reply_to=reply_to)
        return

    if cmd in SCRIPTS:
        start_job(token, cmd, chat_id, reply_to)
        return

    send_message(token, chat_id, f"❓ 모르는 명령어예요: /{cmd}\n\n{HELP_TEXT}", reply_to=reply_to)


# ------------------------------------------------------------
# long-polling 메인 루프
# ------------------------------------------------------------
def run_bot(token: str) -> int:
    bot_log(f"텔레그램 봇 시작 · 폴더={HERE}")
    try:
        me = api_call(token, "getMe", timeout=20)
        username = me.get("username") if isinstance(me, dict) else None
        bot_log(f"봇 계정 확인: @{username}")
        print(f"✓ 봇 연결됨: @{username} — 휴대폰 텔레그램에서 명령을 보내 보세요. (종료: Control+C)", flush=True)
    except TelegramError as exc:
        if exc.code in (401, 404):
            print("[중단] 봇 토큰이 올바르지 않아요. @BotFather 가 준 토큰을 bot_token.txt 에 다시 넣어 주세요.", file=sys.stderr)
            return 1
        bot_log(f"getMe 확인 실패 (계속 진행): {exc.code} {exc.description}")
    except Exception as exc:  # noqa: BLE001
        bot_log(f"getMe 오류 (계속 진행): {safe_error(exc, token)}")

    offset: int | None = None
    while True:
        params: dict = {"timeout": POLL_TIMEOUT, "allowed_updates": ["message"]}
        if offset is not None:
            params["offset"] = offset
        try:
            updates = api_call(token, "getUpdates", params, timeout=HTTP_TIMEOUT)
        except TelegramError as exc:
            if exc.code in (401, 404):
                print("[중단] 봇 토큰이 올바르지 않아요. bot_token.txt 를 확인해 주세요.", file=sys.stderr)
                return 1
            if exc.code == 409:
                bot_log("getUpdates 충돌(409) — 같은 봇을 다른 곳에서 실행 중이거나 webhook 이 설정되어 있어요. 5초 뒤 다시 시도합니다.")
                time.sleep(5)
                continue
            bot_log(f"getUpdates 실패: {exc.code} {exc.description}")
            time.sleep(3)
            continue
        except Exception as exc:  # noqa: BLE001
            bot_log(f"getUpdates 오류: {safe_error(exc, token)}")
            time.sleep(3)
            continue

        if not isinstance(updates, list):
            time.sleep(1)
            continue

        for update in updates:
            if not isinstance(update, dict):
                continue
            update_id = update.get("update_id")
            if isinstance(update_id, int):
                offset = update_id + 1
            try:
                handle_update(token, update)
            except Exception as exc:  # noqa: BLE001
                bot_log(f"명령 처리 오류: {safe_error(exc, token)}")
        if updates:
            time.sleep(0.2)


def print_token_help() -> None:
    print("==============================================================", file=sys.stderr)
    print(" [중단] bot_token.txt 가 없거나 비어 있어요.", file=sys.stderr)
    print("  1) 텔레그램에서 @BotFather → /newbot 으로 받은 봇 토큰을 복사해", file=sys.stderr)
    print("  2) 아래 파일에 한 줄로 붙여 넣고 저장해 주세요:", file=sys.stderr)
    print(f"       {TOKEN_FILE}", file=sys.stderr)
    print("  3) 다시 실행:  python3 telegram_bot.py", file=sys.stderr)
    print("  ※ 토큰은 절대 다른 사람에게 보여 주거나 GitHub 에 올리지 마세요.", file=sys.stderr)
    print("==============================================================", file=sys.stderr)


def main() -> int:
    token = read_token()
    if not token:
        print_token_help()
        return 2
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    print("==============================================================")
    print(" 🖥️  맥북 텔레그램 봇 (long-polling)")
    print(f" · 폴더: {HERE}")
    print(f" · 토큰: bot_token.txt 에서 읽음 ({len(token)}자)")
    locked = "있음" if ALLOWED_FILE.exists() else "없음 — 첫 메시지를 보낸 채팅으로 등록"
    print(f" · 보안 잠금(allowed_chat_id.txt): {locked}")
    print(" · 종료: Control + C")
    print("==============================================================")
    try:
        return run_bot(token)
    except KeyboardInterrupt:
        print("\n봇을 종료했어요.")
        bot_log("사용자가 봇을 종료했어요 (KeyboardInterrupt).")
        return 0


if __name__ == "__main__":
    sys.exit(main())

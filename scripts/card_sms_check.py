#!/usr/bin/env python3
# ============================================================
#  card_sms_check.py  ―  맥북 메시지함에서 법인카드(MY COMPANY 6142) 승인·취소 문자 요약
#
#  하는 일
#   1) 맥북의 메시지 데이터베이스(~/Library/Messages/chat.db)를 읽기 전용(mode=ro)으로 엽니다.
#      · 아이폰 '문자 메시지 전달'로 맥북에 들어온 카드 문자도 여기에 저장됩니다.
#      · 읽은 내용은 이 화면(터미널 · 텔레그램 봇)에 요약만 하고 외부나 GitHub 로 보내지 않습니다.
#   2) 'MY COMPANY 6142' 가 들어 있는 받은 문자만 골라 승인·취소 금액을 합산합니다.
#   3) 기간(--days 최근 N일 · --cycle 이번 주기 16일~15일)의 합계·최신 잔여한도·내역을 출력합니다.
#
#  실행
#    python3 card_sms_check.py             # 최근 35일
#    python3 card_sms_check.py --cycle     # 이번 주기(매월 16일~다음 달 15일)
#    python3 card_sms_check.py --days 7    # 최근 7일
#
#  새 카드 문자를 Gmail로 자동 발송 (1분마다)
#    python3 card_sms_check.py --setup-mail     # Google 앱 비밀번호(16자리) 한 번만 저장 (~/.home_auto_gmail_app_pw.txt, 0600)
#    python3 card_sms_check.py --install-cron   # 1분마다 --mail 실행을 crontab에 등록
#    python3 card_sms_check.py --mail           # 새 카드 문자를 iloveshinji@gmail.com 으로 발송
#   · 이미 보낸 문자는 ~/.home_auto_card_last_rowid.txt 에 저장한 message.ROWID 로 걸러 한 번만 보냅니다.
#   · 처음 --mail 실행 때는 최근 2일 안의 카드 문자만 보내고(오래된 문자 폭탄 방지), 이후는 새 ROWID 만 봅니다.
#   · 받는 주소는 --to 또는 ~/.home_auto_gmail.json ({"to": "...", "user": "..."}) 로 바꿀 수 있어요.
#   · 보내는 계정은 본인 Gmail(iloveshinji@gmail.com)뿐이고, 문자가 다른 곳으로 나가지 않습니다.
#
#  처음 한 번 준비 (맥북)
#    시스템 설정 → 개인정보 보호 및 보안 → 전체 디스크 접근 권한 → 터미널(Terminal) 켜기
#    아이폰 설정 → 앱 → 메시지 → 문자 메시지 전달 → 이 맥북 켜기
#    Google 계정 2단계 인증 켜기 → https://myaccount.google.com/apppasswords 에서 앱 비밀번호(16자리) 만들기
#
#  문자 예시 (형식)
#    [Web발신]
#    MY COMPANY 6142 승인
#    홍*동님
#    12,000원 일시불
#    가맹점명
#    잔여한도3,000,000원
#
#  종료 코드: 0 정상 / 1 오류 / 2 세팅 필요(전체 디스크 접근 권한 · chat.db 없음) / 3 Gmail 앱 비밀번호 없음
# ============================================================
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import getpass
import json
import os
import pathlib
import re
import smtplib
import sqlite3
import ssl
import subprocess
import sys
from email.message import EmailMessage
from email.utils import formatdate

DB_PATH = pathlib.Path.home() / "Library/Messages/chat.db"
CARD_KEYWORD = "MY COMPANY 6142"
CYCLE_START_DAY = 16
DEFAULT_DAYS = 35

APPLE_EPOCH_OFFSET = 978307200  # 2001-01-01 UTC 까지의 초
NANOSECOND_THRESHOLD = 1e15  # 이보다 크면 나노초(현대 macOS chat.db)
KST = dt.timezone(dt.timedelta(hours=9))

AMOUNT_RE = re.compile(r"(?P<sign>-)?\s*(?P<num>\d{1,3}(?:,\d{3})+|\d+)\s*원")
LIMIT_RE = re.compile(r"잔여\s*한도\s*:?\s*(?P<num>\d{1,3}(?:,\d{3})+|\d+)\s*원")

# attributedBody typedstream 안에서 문자열(NSString) 앞에 오는 표식
_TYPEDSTREAM_STRING_MARKER = b"\x01\x94\x84\x01\x2b"
_PRINTABLE_RUN_RE = re.compile(r"[^\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ufffd]{2,}")


class MessagesAccessError(Exception):
    """chat.db 를 열 수 없을 때 (파일 없음 · 전체 디스크 접근 권한 부족 등)."""


# ------------------------------------------------------------
# 메시지 본문 추출 (text · attributedBody)
# ------------------------------------------------------------
def _read_typedstream_length(blob: bytes, pos: int) -> tuple[int, int]:
    """typedstream 문자열 길이를 읽어 (길이, 본문 시작 위치)를 돌려줍니다."""
    if pos >= len(blob):
        raise ValueError("no length byte")
    first = blob[pos]
    pos += 1
    if first < 0x80:
        return first, pos
    if first == 0x81:
        return int.from_bytes(blob[pos:pos + 2], "little"), pos + 2
    if first == 0x82:
        return int.from_bytes(blob[pos:pos + 4], "little"), pos + 4
    if first == 0x83:
        return int.from_bytes(blob[pos:pos + 8], "little"), pos + 8
    raise ValueError(f"unsupported length prefix: 0x{first:02x}")


def _extract_from_attributed_body(blob: bytes) -> str:
    """attributedBody(typedstream) 안의 NSString 본문을 꺼냅니다."""
    search_from = 0
    while True:
        idx = blob.find(b"NSString", search_from)
        if idx < 0:
            return ""
        search_from = idx + len(b"NSString")
        marker_pos = blob.find(_TYPEDSTREAM_STRING_MARKER, idx)
        if marker_pos < 0:
            continue
        try:
            length, body_start = _read_typedstream_length(
                blob, marker_pos + len(_TYPEDSTREAM_STRING_MARKER)
            )
        except ValueError:
            continue
        if length <= 0 or body_start + length > len(blob):
            continue
        decoded = blob[body_start:body_start + length].decode("utf-8", errors="replace").strip()
        if decoded:
            return decoded


def _longest_readable_run(blob: bytes) -> str:
    """typedstream 구조를 못 읽었을 때: 읽을 수 있는 UTF-8 조각 중 가장 긴 것."""
    decoded = blob.decode("utf-8", errors="ignore")
    runs = [run.strip() for run in _PRINTABLE_RUN_RE.findall(decoded)]
    runs = [run for run in runs if run]
    if not runs:
        return ""
    return max(runs, key=lambda run: (bool(re.search(r"[가-힣]", run)), len(run)))


def extract_message_text(text, attributed_body) -> str:
    """message.text 가 있으면 그대로, 없으면 attributedBody(typedstream)에서 본문을 꺼냅니다."""
    if isinstance(text, str) and text.strip():
        return text.strip()
    if not attributed_body:
        return ""
    try:
        blob = bytes(attributed_body)
    except (TypeError, ValueError):
        return ""
    extracted = _extract_from_attributed_body(blob)
    if extracted:
        return extracted
    return _longest_readable_run(blob)


# ------------------------------------------------------------
# 시간 변환 (Apple Cocoa 타임스탬프 → Asia/Seoul)
# ------------------------------------------------------------
def apple_ts_to_kst(value) -> dt.datetime | None:
    """Apple Cocoa 타임스탬프(나노초 또는 초)를 Asia/Seoul datetime 으로 바꿉니다."""
    if value is None:
        return None
    try:
        raw = float(value)
    except (TypeError, ValueError):
        return None
    if raw <= 0:
        return None
    seconds = raw / 1_000_000_000 if raw > NANOSECOND_THRESHOLD else raw
    try:
        return dt.datetime.fromtimestamp(seconds + APPLE_EPOCH_OFFSET, tz=KST)
    except (OverflowError, OSError, ValueError):
        return None


# ------------------------------------------------------------
# 현대카드 MY COMPANY 6142 승인/취소 문자 파싱
# ------------------------------------------------------------
def parse_hyundai_6142_sms(text: str, when: dt.datetime | None = None) -> dict | None:
    """현대카드 MY COMPANY 6142 승인/취소 문자를 파싱합니다. 해당 없으면 None.

    돌려주는 값: datetime · amount · is_cancel · merchant · remaining_limit
    """
    if not text:
        return None
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    keyword_lower = CARD_KEYWORD.lower()
    if keyword_lower not in normalized.lower():
        return None

    # 빈 줄과 '[Web발신]' 같은 대괄호 머리말은 건너뜁니다.
    lines = [line.strip() for line in normalized.split("\n") if line.strip()]
    lines = [line for line in lines if not re.fullmatch(r"\[[^\]]{1,20}\]", line)]
    if not lines:
        return None

    is_cancel = "취소" in normalized

    amount = None
    amount_idx = None
    amount_match = None
    amount_line_candidate = ""
    for i, line in enumerate(lines):
        candidate = LIMIT_RE.sub(" ", line)  # 잔여한도 금액은 승인 금액에서 제외
        match = AMOUNT_RE.search(candidate)
        if match:
            amount = int(match.group("num").replace(",", ""))
            if match.group("sign") == "-":
                is_cancel = True
            amount_idx = i
            amount_match = match
            amount_line_candidate = candidate
            break
    if amount is None or amount <= 0:
        return None

    remaining_limit = None
    limit_match = LIMIT_RE.search(normalized)
    if limit_match:
        remaining_limit = int(limit_match.group("num").replace(",", ""))

    merchant = ""
    if amount_idx is not None and amount_match is not None:
        # 금액 다음 줄이 가맹점인 형식: [Web발신] / MY COMPANY 6142 승인 / 홍*동님 / 12,000원 일시불 / 가맹점 / 잔여한도...
        for line in lines[amount_idx + 1:]:
            cleaned = LIMIT_RE.sub("", line).strip(" -·|/")
            if not cleaned or cleaned.endswith("님") or "한도" in cleaned:
                continue
            merchant = cleaned
            break
        if not merchant:
            # 한 줄에 가맹점이 이어 붙은 형식: '12,000원 일시불 가맹점명'
            tail = amount_line_candidate[amount_match.end():].strip(" -·|/")
            tail = re.sub(r"^(일시불|일시\s*불|할부(?:\s*\d+\s*개월)?)", "", tail).strip(" -·|/")
            tail = LIMIT_RE.sub("", tail).strip(" -·|/")
            if tail and "한도" not in tail:
                merchant = tail

    return {
        "datetime": when,
        "amount": amount,
        "is_cancel": is_cancel,
        "merchant": merchant,
        "remaining_limit": remaining_limit,
    }


# ------------------------------------------------------------
# 기간 계산 (매월 16일~다음 달 15일 주기)
# ------------------------------------------------------------
def current_cycle_bounds(day: dt.date) -> tuple[dt.date, dt.date]:
    """day 가 속한 주기(매월 16일~다음 달 15일)의 (시작일, 종료일)."""
    if day.day >= CYCLE_START_DAY:
        start = dt.date(day.year, day.month, CYCLE_START_DAY)
        if day.month == 12:
            end = dt.date(day.year + 1, 1, 15)
        else:
            end = dt.date(day.year, day.month + 1, 15)
    else:
        end = dt.date(day.year, day.month, 15)
        if day.month == 1:
            start = dt.date(day.year - 1, 12, CYCLE_START_DAY)
        else:
            start = dt.date(day.year, day.month - 1, CYCLE_START_DAY)
    return start, end


def resolve_window(cycle: bool, days: int, now: dt.datetime) -> tuple[dt.datetime, dt.datetime]:
    if cycle:
        start_day, end_day = current_cycle_bounds(now.date())
        start = dt.datetime.combine(start_day, dt.time.min, tzinfo=KST)
        end = dt.datetime.combine(end_day, dt.time.max, tzinfo=KST)
        return start, end
    days = max(1, int(days))
    return now - dt.timedelta(days=days), now


# ------------------------------------------------------------
# chat.db 읽기 (읽기 전용)
# ------------------------------------------------------------
def access_guide(db_path: pathlib.Path) -> str:
    return (
        "⚠️ 맥북 메시지 데이터베이스(chat.db)를 읽을 수 없어요.\n"
        f"   경로: {db_path}\n"
        "\n"
        "맥북에서 아래를 켜 주세요:\n"
        "   시스템 설정 → 개인정보 보호 및 보안 → 전체 디스크 접근 권한 → 터미널(Terminal) 켜기\n"
        "그다음 터미널을 껐다 다시 열고(텔레그램 봇도 재시작) 다시 실행해 주세요.\n"
        "아이폰 카드 문자가 맥북으로 오게 하려면:\n"
        "   아이폰 설정 → 앱 → 메시지 → 문자 메시지 전달 → 이 맥북 켜기"
    )


def open_messages_db(db_path: pathlib.Path) -> sqlite3.Connection:
    db_path = pathlib.Path(db_path).expanduser()
    if not db_path.exists():
        raise MessagesAccessError(f"chat.db 파일이 없어요: {db_path}")
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn = None
    try:
        conn = sqlite3.connect(uri, uri=True)
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
    except sqlite3.Error as exc:
        if conn is not None:
            conn.close()
        raise MessagesAccessError(str(exc)) from exc
    return conn


def load_transactions(
    db_path: pathlib.Path,
    window_start: dt.datetime,
    window_end: dt.datetime,
) -> list[dict]:
    """기간 안의 받은 문자 중 MY COMPANY 6142 승인·취소 내역을 시간순으로 돌려줍니다."""
    conn = open_messages_db(db_path)
    try:
        try:
            row = conn.execute("SELECT MAX(date) FROM message").fetchone()
            max_date = row[0] if row else None
        except sqlite3.Error as exc:
            raise MessagesAccessError(str(exc)) from exc

        scale = 1_000_000_000 if (max_date or 0) > NANOSECOND_THRESHOLD else 1
        threshold = int((window_start.timestamp() - APPLE_EPOCH_OFFSET) * scale) - 1
        try:
            rows = conn.execute(
                "SELECT date, text, attributedBody, is_from_me FROM message "
                "WHERE COALESCE(is_from_me, 0) = 0 AND date >= ? "
                "ORDER BY date ASC",
                (threshold,),
            ).fetchall()
        except sqlite3.Error as exc:
            raise MessagesAccessError(str(exc)) from exc
    finally:
        conn.close()

    keyword_lower = CARD_KEYWORD.lower()
    transactions: list[dict] = []
    for date_raw, raw_text, attributed_body, _is_from_me in rows:
        when = apple_ts_to_kst(date_raw)
        if when is None or when < window_start or when > window_end:
            continue
        text = extract_message_text(raw_text, attributed_body)
        if keyword_lower not in text.lower():
            continue
        tx = parse_hyundai_6142_sms(text, when)
        if tx is not None:
            transactions.append(tx)
    transactions.sort(key=lambda tx: tx["datetime"])
    return transactions


# ------------------------------------------------------------
# 요약 출력
# ------------------------------------------------------------
def _fmt_won(amount: int) -> str:
    return f"{amount:,}원"


def format_report(
    transactions: list[dict],
    window_start: dt.datetime,
    window_end: dt.datetime,
    cycle: bool,
    days: int,
) -> str:
    if cycle:
        period = (
            "이번 주기 (16일~15일) · "
            f"{window_start.month:02d}/{window_start.day:02d}~{window_end.month:02d}/{window_end.day:02d}"
        )
    else:
        period = (
            f"최근 {days}일 · "
            f"{window_start.month:02d}/{window_start.day:02d}~{window_end.month:02d}/{window_end.day:02d}"
        )

    approvals = [tx for tx in transactions if not tx["is_cancel"]]
    cancels = [tx for tx in transactions if tx["is_cancel"]]
    net = sum((-tx["amount"] if tx["is_cancel"] else tx["amount"]) for tx in transactions)
    latest_limit = None
    for tx in transactions:
        if tx.get("remaining_limit") is not None:
            latest_limit = tx["remaining_limit"]

    lines = [
        f"💳 법인카드 {CARD_KEYWORD}",
        f"기간: {period}",
        "",
    ]
    if not transactions:
        lines.append("· 이 기간에는 승인·취소 문자가 없어요 (순수 사용액 0원).")
        lines.append("  · 카드 문자를 받았는데도 비어 있다면 아이폰 '문자 메시지 전달'과 맥북 '전체 디스크 접근 권한'을 확인해 주세요.")
        return "\n".join(lines)

    lines.append(f"· 순수 사용액: {_fmt_won(net)} (승인 {len(approvals)}건 · 취소 {len(cancels)}건)")
    if latest_limit is not None:
        lines.append(f"· 최신 잔여한도: {_fmt_won(latest_limit)}")
    lines.append("")
    lines.append("📋 내역 (시간순)")
    for tx in transactions:
        when = tx.get("datetime")
        stamp = when.strftime("%m/%d %H:%M") if isinstance(when, dt.datetime) else "--/-- --:--"
        merchant = tx.get("merchant") or "(가맹점 없음)"
        if tx["is_cancel"]:
            amount_text = f"-{_fmt_won(tx['amount'])} (취소)"
        else:
            amount_text = _fmt_won(tx["amount"])
        lines.append(f"{stamp} · {merchant} · {amount_text}")
    return "\n".join(lines)


def build_report(
    db_path: pathlib.Path,
    cycle: bool = False,
    days: int = DEFAULT_DAYS,
    now: dt.datetime | None = None,
) -> str:
    now = now or dt.datetime.now(KST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=KST)
    else:
        now = now.astimezone(KST)
    window_start, window_end = resolve_window(cycle, days, now)
    transactions = load_transactions(db_path, window_start, window_end)
    return format_report(transactions, window_start, window_end, cycle=cycle, days=days)


# ------------------------------------------------------------
# 새 카드 문자 → Gmail 자동 발송 (1분마다 cron)
# ------------------------------------------------------------
GMAIL_USER = "iloveshinji@gmail.com"
GMAIL_CONFIG_FILE = pathlib.Path.home() / ".home_auto_gmail.json"
GMAIL_PW_FILE = pathlib.Path.home() / ".home_auto_gmail_app_pw.txt"
LAST_ROWID_FILE = pathlib.Path.home() / ".home_auto_card_last_rowid.txt"
MAIL_LOCK_FILE = pathlib.Path.home() / ".home_auto_card_mail.lock"
SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 465
SMTP_TIMEOUT = 30
APP_PASSWORD_URL = "https://myaccount.google.com/apppasswords"
MAIL_FIRST_RUN_DAYS = 2  # 처음 --mail 실행 때는 최근 2일 안에 받은 카드 문자만 보냅니다
MAIL_SUBJECT_APPROVAL = "[법인카드] 현대카드 승인"
MAIL_SUBJECT_CANCEL = "[법인카드] 현대카드 승인취소"
CRON_MARKER = "card_sms_check.py --mail"


def _now_kst(now: dt.datetime | None = None) -> dt.datetime:
    now = now or dt.datetime.now(KST)
    if now.tzinfo is None:
        return now.replace(tzinfo=KST)
    return now.astimezone(KST)


def load_mail_config(config_path: pathlib.Path | None = None) -> dict:
    """~/.home_auto_gmail.json (선택) — {"to": "...", "user": "..."}. 없거나 깨졌으면 {}."""
    if config_path is not None:
        path = pathlib.Path(config_path)
    else:
        path = pathlib.Path(GMAIL_CONFIG_FILE).expanduser()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    config: dict = {}
    for key in ("user", "from", "to"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            config[key] = value.strip()
    return config


def resolve_mail_addresses(to_arg: str | None = None, config: dict | None = None) -> tuple[str, str]:
    """(보내는 주소, 받는 주소). 우선순위: --to > ~/.home_auto_gmail.json > GMAIL_USER."""
    if config is None:
        config = load_mail_config()
    sender = config.get("user") or config.get("from") or GMAIL_USER
    recipient = (to_arg or "").strip() or config.get("to") or GMAIL_USER
    return sender, recipient


def normalize_app_password(raw: str) -> str:
    """붙여넣은 앱 비밀번호에서 공백·줄바꿈을 뺍니다."""
    return "".join((raw or "").split())


def save_app_password(password: str, path: pathlib.Path | None = None) -> pathlib.Path:
    """앱 비밀번호를 0600 권한(소유자만 읽기)으로 저장합니다."""
    if path is not None:
        target = pathlib.Path(path)
    else:
        target = pathlib.Path(GMAIL_PW_FILE).expanduser()
    fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, (normalize_app_password(password) + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    return target


def load_app_password(path: pathlib.Path | None = None) -> str | None:
    if path is not None:
        target = pathlib.Path(path)
    else:
        target = pathlib.Path(GMAIL_PW_FILE).expanduser()
    try:
        raw = target.read_text(encoding="utf-8")
    except OSError:
        return None
    password = normalize_app_password(raw)
    return password or None


def read_last_rowid(path: pathlib.Path | None = None) -> int | None:
    if path is not None:
        target = pathlib.Path(path)
    else:
        target = pathlib.Path(LAST_ROWID_FILE).expanduser()
    try:
        raw = target.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def write_last_rowid(rowid: int, path: pathlib.Path | None = None) -> None:
    if path is not None:
        target = pathlib.Path(path)
    else:
        target = pathlib.Path(LAST_ROWID_FILE).expanduser()
    tmp_path = target.with_name(target.name + ".tmp")
    tmp_path.write_text(f"{int(rowid)}\n", encoding="utf-8")
    os.replace(tmp_path, target)


def send_mail(subject: str, body: str, sender: str, recipient: str, password: str) -> None:
    """Gmail SMTP(SSL 465)로 메일 한 통을 보냅니다."""
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = sender
    message["To"] = recipient
    message["Date"] = formatdate(localtime=True)
    message.set_content(body)
    context = ssl.create_default_context()
    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, context=context, timeout=SMTP_TIMEOUT) as server:
        server.login(sender, password)
        server.send_message(message)


def test_smtp_login(user: str, password: str) -> tuple[str, str]:
    """Gmail 로그인 확인. ("ok" | "auth" | "error", 설명) — 비밀번호 오류와 연결 오류를 구분합니다."""
    try:
        context = ssl.create_default_context()
        with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, context=context, timeout=SMTP_TIMEOUT) as server:
            server.login(user, password)
        return "ok", "Gmail 로그인 성공!"
    except smtplib.SMTPAuthenticationError as exc:
        return "auth", f"앱 비밀번호가 맞지 않아요 ({exc.__class__.__name__})"
    except (smtplib.SMTPException, OSError) as exc:
        return "error", f"지금은 Gmail에 연결하지 못했어요 ({exc.__class__.__name__}: {exc})"


def prompt_and_save_app_password(password_path: pathlib.Path | None = None, ask_fn=None) -> str | None:
    """앱 비밀번호를 물어 확인한 뒤 0600 권한으로 저장합니다. 실패하면 None."""
    ask = ask_fn or getpass.getpass
    if password_path is not None:
        target = pathlib.Path(password_path)
    else:
        target = pathlib.Path(GMAIL_PW_FILE).expanduser()
    print("Google 앱 비밀번호(16자리)를 붙여넣어 주세요.")
    print(f"  발급 주소: {APP_PASSWORD_URL}")
    print("  (Google 계정 → 보안 → 2단계 인증을 켠 상태에서 '앱 비밀번호' 만들기)")
    for _ in range(3):
        try:
            raw = ask("앱 비밀번호 16자리 (입력해도 화면에 안 보여요): ")
        except (EOFError, KeyboardInterrupt):
            print("\n입력을 취소했어요.")
            return None
        password = normalize_app_password(raw)
        if not password:
            print("비어 있어요. 다시 입력해 주세요.")
            continue
        if len(password) != 16:
            print(f"16자리여야 하는데 {len(password)}자리예요. 공백을 빼고 다시 확인해 주세요.")
            continue
        save_app_password(password, target)
        return password
    return None


def setup_mail(
    password_path: pathlib.Path | None = None,
    config_path: pathlib.Path | None = None,
    ask_fn=None,
    confirm_fn=None,
    login_tester=None,
) -> int:
    """--setup-mail: 앱 비밀번호를 저장하고 (원하면) Gmail 로그인을 확인합니다."""
    if password_path is not None:
        target = pathlib.Path(password_path)
    else:
        target = pathlib.Path(GMAIL_PW_FILE).expanduser()
    sender, _recipient = resolve_mail_addresses(None, load_mail_config(config_path))
    password = prompt_and_save_app_password(target, ask_fn=ask_fn)
    if not password:
        print("앱 비밀번호를 저장하지 못했어요. --setup-mail 을 다시 실행해 주세요.")
        return 1
    print(f"저장 완료: {target} (권한 600 · 다른 사람은 읽을 수 없음)")

    confirm = confirm_fn or input
    should_test = True
    try:
        answer = confirm(f"지금 {sender} Gmail 로그인이 되는지 확인해 볼까요? [Enter=확인 / n=건너뛰기] ")
        should_test = (answer or "").strip().lower() not in ("n", "no", "아니오")
    except EOFError:
        should_test = True
    if should_test:
        tester = login_tester or test_smtp_login
        status, detail = tester(sender, password)
        if status == "ok":
            print(f"✅ {detail}")
        elif status == "auth":
            print(f"⚠️ {detail}")
            print("   Google 계정 → 보안 → 앱 비밀번호에서 새 앱 비밀번호를 만든 뒤 --setup-mail 을 다시 실행해 주세요.")
            return 1
        else:
            print(f"⚠️ {detail}")
            print("   비밀번호는 저장했어요. 네트워크가 될 때 --mail 이 다시 시도합니다.")
    print("")
    print("이제 1분마다 자동 확인을 등록하세요:")
    print("  python3 card_sms_check.py --install-cron")
    return 0


def load_pending_messages(
    db_path: pathlib.Path,
    after_rowid: int | None,
    since: dt.datetime | None = None,
) -> tuple[list[dict], int | None]:
    """after_rowid 보다 큰 ROWID 의 받은 문자(ROWID 오름차순)와 지금 최대 ROWID.

    after_rowid 가 None(처음 실행)이면 since 이후에 받은 문자만 돌려줍니다.
    """
    conn = open_messages_db(db_path)
    try:
        try:
            max_row = conn.execute("SELECT MAX(ROWID) FROM message").fetchone()
            max_rowid = max_row[0] if max_row else None
            if after_rowid is None:
                sql = (
                    "SELECT ROWID, date, text, attributedBody FROM message "
                    "WHERE COALESCE(is_from_me, 0) = 0"
                )
                params: list = []
                if since is not None:
                    max_date_row = conn.execute("SELECT MAX(date) FROM message").fetchone()
                    max_date = max_date_row[0] if max_date_row else None
                    scale = 1_000_000_000 if (max_date or 0) > NANOSECOND_THRESHOLD else 1
                    threshold = int((since.timestamp() - APPLE_EPOCH_OFFSET) * scale) - 1
                    sql += " AND date >= ?"
                    params.append(threshold)
                sql += " ORDER BY ROWID ASC"
                rows = conn.execute(sql, params).fetchall()
            else:
                rows = conn.execute(
                    "SELECT ROWID, date, text, attributedBody FROM message "
                    "WHERE COALESCE(is_from_me, 0) = 0 AND ROWID > ? ORDER BY ROWID ASC",
                    (after_rowid,),
                ).fetchall()
        except sqlite3.Error as exc:
            raise MessagesAccessError(str(exc)) from exc
    finally:
        conn.close()
    messages: list[dict] = []
    for rowid, date_raw, raw_text, attributed_body in rows:
        messages.append(
            {
                "rowid": int(rowid),
                "datetime": apple_ts_to_kst(date_raw),
                "text": extract_message_text(raw_text, attributed_body),
            }
        )
    return messages, (int(max_rowid) if max_rowid is not None else None)


def select_card_messages(messages: list[dict]) -> list[dict]:
    """받은 문자 중 MY COMPANY 6142 승인·취소 문자만 골라 파싱 결과(tx)를 붙입니다."""
    keyword_lower = CARD_KEYWORD.lower()
    selected: list[dict] = []
    for message in messages:
        text = message.get("text") or ""
        if keyword_lower not in text.lower():
            continue
        tx = parse_hyundai_6142_sms(text, message.get("datetime"))
        if tx is None:
            continue
        selected.append({**message, "tx": tx})
    return selected


def build_mail_subject(tx: dict | None) -> str:
    if tx and tx.get("is_cancel"):
        return MAIL_SUBJECT_CANCEL
    return MAIL_SUBJECT_APPROVAL


def build_mail_body(sms_text: str, when: dt.datetime | None, tx: dict | None = None) -> str:
    """메일 본문: 요약과 함께 문자 원문(sms_text)을 그대로 담습니다."""
    if isinstance(when, dt.datetime):
        aware = when.astimezone(KST) if when.tzinfo else when.replace(tzinfo=KST)
        stamp = aware.strftime("%Y-%m-%d %H:%M:%S (KST)")
    else:
        stamp = "(알 수 없음)"
    lines = [
        "현대카드 법인카드 MY COMPANY 6142 문자 알림",
        "",
        f"받은 시각: {stamp}",
    ]
    if tx:
        lines.append(f"구분: {'승인취소' if tx.get('is_cancel') else '승인'}")
        lines.append(f"금액: {tx['amount']:,}원")
        if tx.get("merchant"):
            lines.append(f"가맹점: {tx['merchant']}")
        if tx.get("remaining_limit") is not None:
            lines.append(f"잔여한도: {tx['remaining_limit']:,}원")
    lines.extend(["", "— 문자 원문 —", sms_text])
    return "\n".join(lines) + "\n"


def format_mail_summary_line(item: dict) -> str:
    tx = item["tx"]
    when = item.get("datetime")
    stamp = when.strftime("%Y-%m-%d %H:%M") if isinstance(when, dt.datetime) else "(시각 없음)"
    kind = "승인취소" if tx.get("is_cancel") else "승인"
    merchant = tx.get("merchant") or "(가맹점 없음)"
    return f"{stamp} {kind} · {merchant} · {tx['amount']:,}원"


def acquire_mail_lock(lock_path: pathlib.Path | None = None):
    """1분마다 실행이 겹쳐 같은 문자를 두 번 보내지 않도록 잠금 파일을 잡습니다. 못 잡으면 None."""
    if lock_path is not None:
        target = pathlib.Path(lock_path)
    else:
        target = pathlib.Path(MAIL_LOCK_FILE).expanduser()
    try:
        handle = open(target, "a+")
    except OSError:
        return None
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def forward_mail(
    db_path: pathlib.Path,
    to_arg: str | None = None,
    password: str | None = None,
    password_path: pathlib.Path | None = None,
    last_rowid_path: pathlib.Path | None = None,
    lock_path: pathlib.Path | None = None,
    config_path: pathlib.Path | None = None,
    now: dt.datetime | None = None,
    send_func=None,
) -> int:
    """새 카드 문자를 Gmail로 보냅니다. 종료 코드: 0 정상 / 1 발송 실패 / 2 chat.db / 3 앱 비밀번호 없음."""
    now = _now_kst(now)
    stamp = now.strftime("%Y-%m-%d %H:%M:%S")
    if password_path is not None:
        pwd_target = pathlib.Path(password_path)
    else:
        pwd_target = pathlib.Path(GMAIL_PW_FILE).expanduser()
    if last_rowid_path is not None:
        rowid_target = pathlib.Path(last_rowid_path)
    else:
        rowid_target = pathlib.Path(LAST_ROWID_FILE).expanduser()
    sender, recipient = resolve_mail_addresses(to_arg, load_mail_config(config_path))
    if password is None:
        password = load_app_password(pwd_target)
    if not password:
        print("⚠️ Gmail 앱 비밀번호가 아직 없어요. 한 번만 저장해 주세요:")
        print(f"   python3 {pathlib.Path(__file__).name} --setup-mail")
        print(f"   (저장할 파일: {pwd_target})")
        return 3

    lock_handle = acquire_mail_lock(lock_path)
    if lock_handle is None:
        print(f"{stamp} 이전 실행이 아직 끝나지 않아 이번 차례는 건너뜁니다.")
        return 0
    try:
        last_rowid = read_last_rowid(rowid_target)
        first_run = last_rowid is None
        since = (now - dt.timedelta(days=MAIL_FIRST_RUN_DAYS)) if first_run else None
        messages, max_rowid = load_pending_messages(db_path, last_rowid, since=since)
        candidates = select_card_messages(messages)
        send = send_func or send_mail
        last_done = last_rowid
        for item in candidates:
            subject = build_mail_subject(item["tx"])
            body = build_mail_body(item["text"], item["datetime"], item["tx"])
            try:
                send(subject, body, sender, recipient, password)
            except (smtplib.SMTPException, OSError) as exc:
                print(f"{stamp} ⚠️ 메일 발송 실패 (ROWID {item['rowid']}): {exc.__class__.__name__}: {exc}")
                print("   다음 1분 실행에서 다시 시도합니다.")
                return 1
            write_last_rowid(item["rowid"], rowid_target)
            last_done = item["rowid"]
            print(f"{stamp} 📧 전송: {format_mail_summary_line(item)} → {recipient}")
        # 모두 처리했으면 살펴본 범위 끝까지 위치를 옮겨 둡니다(카드 문자가 아닌 문자를 매번 다시 보지 않도록).
        if first_run:
            if max_rowid is not None and (last_done is None or max_rowid > last_done):
                write_last_rowid(max_rowid, rowid_target)
        elif messages:
            tail = max(m["rowid"] for m in messages)
            if last_done is None or tail > last_done:
                write_last_rowid(tail, rowid_target)
        return 0
    finally:
        try:
            lock_handle.close()
        except OSError:
            pass


def _quote_single(text: object) -> str:
    return "'" + str(text).replace("'", "'\"'\"'") + "'"


def build_mail_cron_line(script_dir: pathlib.Path | str, python_exe: str) -> str:
    return (
        f"* * * * * cd {_quote_single(script_dir)} && {_quote_single(python_exe)} "
        f"card_sms_check.py --mail >> logs/card_mail.log 2>&1"
    )


def merge_cron_lines(existing: str, new_line: str) -> str:
    """기존 crontab 에서 이 스크립트의 --mail 줄만 빼고 새 줄을 맨 뒤에 넣습니다(다른 줄은 그대로)."""
    kept: list[str] = []
    for line in (existing or "").splitlines():
        if not line.strip():
            continue
        if CRON_MARKER in line:
            continue
        kept.append(line)
    kept.append(new_line)
    return "\n".join(kept) + "\n"


def install_mail_cron(script_dir: pathlib.Path | str | None = None, python_exe: str | None = None) -> int:
    """1분마다 --mail 을 실행하는 crontab 줄을 등록합니다(여러 번 실행해도 한 줄만)."""
    if script_dir is not None:
        base_dir = pathlib.Path(script_dir)
    else:
        base_dir = pathlib.Path(__file__).resolve().parent
    python_exe = python_exe or sys.executable or "python3"
    new_line = build_mail_cron_line(base_dir, python_exe)
    try:
        (base_dir / "logs").mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"⚠️ logs 폴더를 만들지 못했어요: {exc}")
        return 1
    listed = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
    if listed.returncode == 0:
        current = listed.stdout or ""
    else:
        err = (listed.stderr or "").lower()
        if "no crontab" in err:
            current = ""
        else:
            print("⚠️ crontab 을 읽지 못했어요. (시스템 설정 → 개인정보 보호 및 보안 → 전체 디스크 접근 권한에서 터미널을 켜 주세요)")
            if listed.stderr:
                print(f"   ({listed.stderr.strip()})")
            return 1
    new_content = merge_cron_lines(current, new_line)
    written = subprocess.run(["crontab", "-"], input=new_content, text=True, capture_output=True)
    if written.returncode != 0:
        print("⚠️ crontab 등록에 실패했어요. '전체 디스크 접근 권한'을 확인해 주세요.")
        if written.stderr:
            print(f"   ({written.stderr.strip()})")
        return 1
    print("등록 완료 — 1분마다 새 법인카드 문자를 확인해 메일로 보냅니다(이미 보낸 건 다시 안 보냄).")
    print(f"  {new_line}")
    print("")
    print("지금 등록된 crontab:")
    print(new_content.rstrip())
    print("")
    print(f"· 실행 기록: tail -f {base_dir / 'logs' / 'card_mail.log'}")
    print("· 끄려면: crontab -e 에서 card_sms_check.py --mail 줄을 지우고 저장")
    return 0


# ------------------------------------------------------------
# 실행
# ------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="맥북 메시지함에서 현대카드 법인카드(MY COMPANY 6142) 승인·취소 문자를 요약하거나 Gmail로 보냅니다.",
    )
    parser.add_argument("--cycle", action="store_true", help="이번 주기(매월 16일~다음 달 15일)만 집계")
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS, help=f"최근 N일 (기본 {DEFAULT_DAYS})")
    parser.add_argument("--db", default=str(DB_PATH), help="chat.db 경로 (기본: ~/Library/Messages/chat.db)")
    parser.add_argument("--mail", action="store_true", help="새 카드 문자를 Gmail로 보내기 (1분마다 cron)")
    parser.add_argument("--to", default=None, help=f"받는 사람 메일 주소 (기본 {GMAIL_USER})")
    parser.add_argument("--setup-mail", action="store_true", help="Gmail 앱 비밀번호(16자리)를 저장")
    parser.add_argument("--install-cron", action="store_true", help="1분마다 --mail 실행을 crontab에 등록")
    args = parser.parse_args(argv)

    if args.setup_mail:
        code = setup_mail()
        if code != 0:
            return code
        if not args.install_cron:
            return 0

    if args.install_cron:
        return install_mail_cron()

    db_path = pathlib.Path(args.db).expanduser()
    if args.mail:
        try:
            return forward_mail(db_path, to_arg=args.to)
        except MessagesAccessError as exc:
            print(access_guide(db_path))
            print(f"\n(자세한 원인: {exc})")
            return 2
        except Exception as exc:  # noqa: BLE001
            print(f"⚠️ 카드 문자 메일 확인 중 오류가 났어요: {exc.__class__.__name__}: {exc}")
            return 1

    try:
        report = build_report(db_path, cycle=args.cycle, days=args.days)
    except MessagesAccessError as exc:
        print(access_guide(db_path))
        print(f"\n(자세한 원인: {exc})")
        return 2
    except Exception as exc:  # noqa: BLE001
        print(f"⚠️ 카드 문자 확인 중 오류가 났어요: {exc.__class__.__name__}: {exc}")
        return 1
    print(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())

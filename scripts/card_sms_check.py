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
#  처음 한 번 준비 (맥북)
#    시스템 설정 → 개인정보 보호 및 보안 → 전체 디스크 접근 권한 → 터미널(Terminal) 켜기
#    아이폰 설정 → 앱 → 메시지 → 문자 메시지 전달 → 이 맥북 켜기
#
#  문자 예시 (형식)
#    [Web발신]
#    MY COMPANY 6142 승인
#    홍*동님
#    12,000원 일시불
#    가맹점명
#    잔여한도3,000,000원
#
#  종료 코드: 0 정상 / 1 오류 / 2 세팅 필요(전체 디스크 접근 권한 · chat.db 없음)
# ============================================================
from __future__ import annotations

import argparse
import datetime as dt
import pathlib
import re
import sqlite3
import sys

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
# 실행
# ------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="맥북 메시지함에서 현대카드 법인카드(MY COMPANY 6142) 승인·취소 문자를 요약합니다.",
    )
    parser.add_argument("--cycle", action="store_true", help="이번 주기(매월 16일~다음 달 15일)만 집계")
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS, help=f"최근 N일 (기본 {DEFAULT_DAYS})")
    parser.add_argument("--db", default=str(DB_PATH), help="chat.db 경로 (기본: ~/Library/Messages/chat.db)")
    args = parser.parse_args(argv)

    db_path = pathlib.Path(args.db).expanduser()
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

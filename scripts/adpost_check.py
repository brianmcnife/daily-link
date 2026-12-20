#!/usr/bin/env python3
# ============================================================
#  adpost_check.py  ―  네이버 애드포스트 수익·노출·클릭 현황 조회
#
#  하는 일
#   1) 전용 로그인 세션(~/.home_auto_profile)으로 https://adpost.naver.com/ 에 접속합니다.
#   2) 로그인 화면(nid.naver.com 등)으로 빠지면 "[로그인 만료]" 를 출력하고 종료 코드 3으로 끝냅니다.
#   3) 홈 대시보드(/main)에서 현재 잔액·최근 지급액·전환 가능 금액·계정 상태를 읽습니다.
#   4) 수입 보고서(/report/revenue)의 '기간별 지표' 표에서 날짜별 노출수·클릭수·수입예정액을 읽습니다.
#   5) 화면을 logs/adpost-latest.png (홈), logs/adpost-report-latest.png (수입 보고서) 로 저장합니다.
#
#  실행
#    python3 adpost_check.py                 # 창을 띄워서 실행 (권장)
#    python3 adpost_check.py --headless      # 창 없이 실행 (자동 실행이 창을 못 열 때)
#    HOME_AUTO_CHANNEL=chrome python3 adpost_check.py   # 맥에 깔린 크롬 사용
#
#  종료 코드: 0 정상 / 1 오류 / 2 세팅 필요 / 3 로그인 세션 만료
# ============================================================
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import re
import sys
import time
import urllib.parse
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
VENV_PY = pathlib.Path.home() / ".home_auto_venv" / "bin" / "python3"
PROFILE_DIR = pathlib.Path.home() / ".home_auto_profile"
COOKIES_BACKUP = pathlib.Path.home() / ".home_auto_cookies.json"
COOKIE_BACKUP_DAYS = 30
_COOKIE_SAMESITE = {"strict": "Strict", "lax": "Lax", "none": "None"}
LOG_DIR = HERE / "logs"
SCREENSHOT_PATH = LOG_DIR / "adpost-latest.png"
REPORT_SCREENSHOT_PATH = LOG_DIR / "adpost-report-latest.png"

HOME_URL = "https://adpost.naver.com/"
MAIN_URL = "https://adpost.naver.com/main"
REPORT_URL = "https://adpost.naver.com/report/revenue"

LOGIN_URL_HINTS = ("nid.naver.com", "nidlogin")
LOGIN_TEXT_HINTS = ("애드포스트 시작하기",)
DASHBOARD_MARKERS = ("현재 잔액", "전환 가능 금액")

AMOUNT_LABELS = ("현재 잔액", "최근 지급액", "전환 가능 금액")
STATUS_LABELS = ("계정 상태", "계좌 번호", "등록미디어", "이용 제한")
ALL_LABELS = AMOUNT_LABELS + STATUS_LABELS

PERIOD_RE = re.compile(r"\d{4}\.\d{1,2}\.\d{1,2}\s*~\s*\d{4}\.\d{1,2}\.\d{1,2}")
DATE_ROW_RE = re.compile(r"^(\d{4})[.\-](\d{1,2})[.\-](\d{1,2})\.?\s*(?:\(([^)]+)\))?\s*(.*)$")
TOTAL_ROW_RE = re.compile(r"^합\s*계\s*(.*)$")
CTR_RE = re.compile(r"\d+(?:\.\d+)?\s*%")
INT_RE = re.compile(r"(?<![\dA-Za-z.,])(?:\d{1,3}(?:,\d{3})+|\d+)(?![\d.,%])")


def _reexec_with_venv() -> None:
    """playwright 는 setup_mac.sh 가 만든 전용 환경에만 있어요.

    macOS 의 venv python3 는 심볼릭 링크라 .resolve() 가 /usr/bin/python3 로 풀리는
    경우가 있어서, sys.prefix 와 실행 파일 경로(abs)로 직접 비교합니다.
    """
    try:
        import playwright  # noqa: F401
        return
    except Exception:
        pass
    venv_root = str(VENV_PY.parent.parent)
    same_venv = (sys.prefix == venv_root) or (os.path.abspath(sys.executable) == str(VENV_PY))
    if VENV_PY.exists() and not same_venv:
        os.execv(str(VENV_PY), [str(VENV_PY), os.path.abspath(__file__), *sys.argv[1:]])
    print("[중단] 먼저 setup_mac.sh 를 한 번 실행해 주세요:  bash setup_mac.sh", file=sys.stderr)
    sys.exit(2)


_reexec_with_venv()

from playwright.sync_api import sync_playwright  # noqa: E402


# ------------------------------------------------------------
# 로그 (화면 + logs/YYYY-MM-DD.log 동시 기록)
# ------------------------------------------------------------
def make_logger(log_path: pathlib.Path):
    log_path.parent.mkdir(parents=True, exist_ok=True)

    def log(message: str, echo: bool = True) -> None:
        stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"{stamp} {message}"
        if echo:
            print(line, flush=True)
        try:
            with open(log_path, "a", encoding="utf-8") as fp:
                fp.write(line + "\n")
        except OSError:
            pass

    return log


# ------------------------------------------------------------
# 페이지 본문 파싱 (순수 함수 — 화면 없이도 시험할 수 있어요)
# ------------------------------------------------------------
def clean_text(raw: str) -> str:
    return (raw or "").replace("\u00a0", " ").replace("\u200b", "")


def text_lines(raw: str) -> list[str]:
    lines: list[str] = []
    for line in clean_text(raw).splitlines():
        line = re.sub(r"[ \t]+", " ", line).strip()
        if line:
            lines.append(line)
    return lines


def _squash(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def find_period(raw: str) -> str:
    """본문에서 '2026.11.26 ~ 2026.12.02' 같은 조회 기간을 찾습니다."""
    match = PERIOD_RE.search(clean_text(raw))
    return re.sub(r"\s+", " ", match.group(0)).strip() if match else ""


def _label_at(line: str) -> str:
    flat = _squash(line)
    for known in ALL_LABELS:
        if flat == _squash(known):
            return known
    return ""


def _value_after(lines: list[str], label: str, value_re: re.Pattern, lookahead: int = 4) -> str:
    """라벨 바로 뒤(같은 줄 또는 다음 몇 줄 안)에서 값을 찾습니다."""
    target = _squash(label)
    other_labels = [_squash(other) for other in ALL_LABELS if other != label]
    for idx, line in enumerate(lines):
        flat = _squash(line)
        pos = flat.find(target)
        if pos < 0:
            continue
        tail = flat[pos + len(target):]
        match = value_re.search(tail)
        if match:
            return match.group(0).strip()
        # 라벨들이 한 줄씩 나란히 있고(표처럼 가로 배치) 값들이 그 아래 줄들에
        # 몰려 있는 경우: 라벨 묶음 안에서의 순서와 같은 순서로 값을 찾습니다.
        if flat == target and (
            (idx > 0 and _label_at(lines[idx - 1]))
            or (idx + 1 < len(lines) and _label_at(lines[idx + 1]))
        ):
            start = idx
            while start > 0 and _label_at(lines[start - 1]):
                start -= 1
            end = idx
            while end + 1 < len(lines) and _label_at(lines[end + 1]):
                end += 1
            slot = idx - start
            k = end + 1 + slot
            if k < len(lines):
                match = value_re.search(_squash(lines[k]))
                if match:
                    return match.group(0).strip()
            continue
        for j in range(idx + 1, min(len(lines), idx + 1 + lookahead)):
            nxt = _squash(lines[j])
            if not nxt:
                continue
            if any(other in nxt for other in other_labels):
                break
            match = value_re.search(nxt)
            if match:
                return match.group(0).strip()
    return ""


def parse_dashboard(raw: str) -> dict[str, str]:
    """홈 대시보드 본문에서 잔액·지급액·계정 상태를 읽습니다."""
    lines = text_lines(raw)
    amount_re = re.compile(r"[\d,]+\s*원")
    status_re = re.compile(r"(정상|점검|보류|중지|이상|오류|제한)")
    media_re = re.compile(r"\d+\s*개")
    limit_re = re.compile(r"\d+\s*회")
    result: dict[str, str] = {}
    for label in AMOUNT_LABELS:
        result[label] = _value_after(lines, label, amount_re)
    result["계정 상태"] = _value_after(lines, "계정 상태", status_re)
    result["계좌 번호"] = _value_after(lines, "계좌 번호", status_re)
    result["등록미디어"] = _value_after(lines, "등록미디어", media_re)
    result["이용 제한"] = _value_after(lines, "이용 제한", limit_re)
    result["기간"] = find_period(raw)
    return result


def _collect_values(parts: list[str]) -> dict:
    """표 한 줄 조각에서 노출수·클릭수·CTR·수입예정액을 순서대로 뽑습니다."""
    chunk = " ".join(part for part in parts if part)
    ctr_match = CTR_RE.search(chunk)
    ctr = _squash(ctr_match.group(0)) if ctr_match else ""
    if not ctr and "-" in chunk:
        ctr = "-"
    rest = CTR_RE.sub(" ", chunk)
    numbers = [int(num.replace(",", "")) for num in INT_RE.findall(rest)]
    return {
        "impressions": numbers[0] if len(numbers) > 0 else None,
        "clicks": numbers[1] if len(numbers) > 1 else None,
        "ctr": ctr,
        "revenue": numbers[2] if len(numbers) > 2 else None,
    }


def _numbers_count(parts: list[str]) -> int:
    chunk = CTR_RE.sub(" ", " ".join(part for part in parts if part))
    return len(INT_RE.findall(chunk))


def parse_report(raw: str) -> dict:
    """수입 보고서 '기간별 지표' 표에서 날짜별 값과 합계를 읽습니다."""
    lines = text_lines(raw)
    header_idx = -1
    for idx, line in enumerate(lines):
        if "노출수" in line and "클릭수" in line:
            header_idx = idx
            break
    if header_idx < 0:
        # 표 머리글이 한 줄에 한 칸씩 따로 떨어진 경우
        for idx, line in enumerate(lines):
            if "노출수" not in line:
                continue
            nearby = " ".join(lines[max(0, idx - 4): idx + 5])
            if "날짜" in nearby and "클릭수" in nearby:
                header_idx = idx
                break
    if header_idx < 0:
        return {"rows": [], "total": None, "period": find_period(raw)}

    blocks: list[dict] = []
    for line in lines[header_idx + 1:]:
        date_match = DATE_ROW_RE.match(line)
        if date_match and not TOTAL_ROW_RE.match(line):
            blocks.append(
                {
                    "kind": "day",
                    "date": (
                        f"{date_match.group(1)}.{int(date_match.group(2)):02d}."
                        f"{int(date_match.group(3)):02d}"
                    ),
                    "label": (date_match.group(4) or "").strip(),
                    "parts": [date_match.group(5) or ""],
                }
            )
            continue
        total_match = TOTAL_ROW_RE.match(line)
        if total_match:
            blocks.append({"kind": "total", "date": "", "label": "", "parts": [total_match.group(1) or ""]})
            continue
        if blocks and _numbers_count(blocks[-1]["parts"]) < 3:
            blocks[-1]["parts"].append(line)

    rows: list[dict] = []
    total = None
    for block in blocks:
        values = _collect_values(block["parts"])
        if block["kind"] == "total":
            total = values
            break
        if values["impressions"] is not None:
            rows.append({"date": block["date"], "label": block["label"], **values})
    return {"rows": rows, "total": total, "period": find_period(raw)}


# ------------------------------------------------------------
# 결과 문구 만들기
# ------------------------------------------------------------
def _format_amount(value: str) -> str:
    squashed = _squash(value)
    return squashed if squashed else "확인 못함"


def _format_values(row: dict) -> str:
    def num(key: str, suffix: str = "") -> str:
        value = row.get(key)
        return "확인 못함" if value is None else f"{value:,}{suffix}"

    return " · ".join(
        [
            f"노출 {num('impressions')}",
            f"클릭 {num('clicks')}",
            f"CTR {row.get('ctr') or '-'}",
            f"수입예정 {num('revenue', '원')}",
        ]
    )


def format_summary(dashboard: dict, report: dict, when: dt.datetime | None = None) -> str:
    when = when or dt.datetime.now()
    lines: list[str] = [f"📊 네이버 애드포스트 ({when.strftime('%Y-%m-%d %H:%M')} 기준)", ""]

    lines.append("[홈 대시보드]")
    lines.append(f"· 현재 잔액: {_format_amount(dashboard.get('현재 잔액', ''))}")
    lines.append(f"· 최근 지급액: {_format_amount(dashboard.get('최근 지급액', ''))}")
    lines.append(f"· 전환 가능 금액: {_format_amount(dashboard.get('전환 가능 금액', ''))}")
    account = " · ".join(
        f"{key}: {_squash(dashboard.get(key, '')) or '확인 못함'}"
        for key in ("계정 상태", "계좌 번호")
    )
    lines.append(f"· {account}")
    media = " · ".join(
        f"{key}: {_squash(dashboard.get(key, '')) or '확인 못함'}"
        for key in ("등록미디어", "이용 제한")
    )
    lines.append(f"· {media}")
    if dashboard.get("기간"):
        lines.append(f"· 수입 현황 기간: {dashboard['기간']}")
    lines.append("")

    header = "[수입 보고서 · 기간별 지표]"
    if report.get("period"):
        header += f" ({report['period']})"
    lines.append(header)

    rows = report.get("rows") or []
    total = report.get("total")
    if not rows and not total:
        lines.append("· (표를 추출하지 못했어요)")
    else:
        shown = rows
        omitted = 0
        if len(rows) > 12:
            omitted = len(rows) - 12
            shown = rows[-12:]
        if omitted:
            lines.append(f"· (앞의 {omitted}일 생략)")
        for row in shown:
            label = row.get("date", "")
            if row.get("label"):
                label += f" ({row['label']})"
            lines.append(f"· {label}: {_format_values(row)}")
        if total:
            lines.append(f"· 합계: {_format_values(total)}")
    return "\n".join(lines)


# ------------------------------------------------------------
# 브라우저 도우미
# ------------------------------------------------------------
STEALTH_ARGS = ["--disable-blink-features=AutomationControlled"]
CHROME_APP = pathlib.Path("/Applications/Google Chrome.app")


def _chrome_installed() -> bool:
    """맥에 구글 크롬이 깔려 있는지."""
    try:
        return sys.platform == "darwin" and CHROME_APP.exists()
    except OSError:
        return False


def _browser_kwargs(extra_args: list[str] | None = None) -> dict:
    """브라우저 실행 옵션.

    · HOME_AUTO_CHANNEL 이 있으면 그 채널을 씁니다.
    · 없으면 맥에 깔린 구글 크롬(channel="chrome"), 크롬이 없으면 번들 크로미움.
    · 자동화 티는 --enable-automation 제거 + blink 기능 끄기로 지웁니다.
    """
    kwargs: dict = {
        "ignore_default_args": ["--enable-automation"],
        "args": list(extra_args or []) + list(STEALTH_ARGS),
    }
    channel = os.environ.get("HOME_AUTO_CHANNEL", "").strip()
    if not channel and _chrome_installed():
        channel = "chrome"
    if channel:
        kwargs["channel"] = channel
    return kwargs


# ------------------------------------------------------------
# 쿠키 백업 · 자동 복원
# ------------------------------------------------------------
def _cookie_expires(cookie: dict) -> float:
    try:
        return float(cookie.get("expires", -1))
    except (TypeError, ValueError):
        return -1.0


def save_cookies_backup(context=None, cookies=None, path=None) -> int:
    """브라우저 쿠키를 ~/.home_auto_cookies.json 에 백업합니다.

    expires 가 없거나 None, 0 이하인 세션 쿠키는 지금부터 30일 뒤 만료로 고정해
    브라우저를 다시 열어도 남아 있게 합니다. 파일 권한은 0o600.
    """
    target = pathlib.Path(path) if path is not None else COOKIES_BACKUP
    if cookies is None:
        try:
            cookies = context.cookies()
        except Exception:  # noqa: BLE001
            cookies = []
    if not cookies:
        return 0
    now = int(time.time())
    saved: list[dict] = []
    for cookie in cookies:
        if not isinstance(cookie, dict):
            continue
        item = dict(cookie)
        expires = _cookie_expires(cookie)
        item["expires"] = now + COOKIE_BACKUP_DAYS * 86400 if expires <= 0 else int(expires)
        saved.append(item)
    if not saved:
        return 0
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + f".tmp.{os.getpid()}")
        try:
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fp:
                fp.write(json.dumps(saved, ensure_ascii=False))
            try:
                os.chmod(str(tmp), 0o600)
            except OSError:
                pass
            os.replace(tmp, target)
            try:
                os.chmod(str(target), 0o600)
            except OSError:
                pass
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
    except OSError:
        return 0
    return len(saved)


def restore_cookies_backup(context, path=None) -> int:
    """~/.home_auto_cookies.json 의 쿠키 중 지금 컨텍스트에 없는 것을 복원합니다.

    만료된 쿠키는 건너뛰고 Playwright add_cookies 형식으로만 넘깁니다.
    반환: 복원한 쿠키 개수
    """
    target = pathlib.Path(path) if path is not None else COOKIES_BACKUP
    try:
        if not target.exists():
            return 0
        raw = json.loads(target.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return 0
    if not isinstance(raw, list):
        return 0
    try:
        current = context.cookies()
    except Exception:  # noqa: BLE001
        current = []
    have = {
        (str(c.get("name") or ""), str(c.get("domain") or ""), str(c.get("path") or "/"))
        for c in (current or [])
        if isinstance(c, dict)
    }
    now = time.time()
    to_add: list[dict] = []
    for cookie in raw:
        if not isinstance(cookie, dict):
            continue
        name = str(cookie.get("name") or "")
        domain = str(cookie.get("domain") or "")
        value = cookie.get("value")
        if not name or not domain or value is None:
            continue
        cookie_path = str(cookie.get("path") or "/")
        if (name, domain, cookie_path) in have:
            continue
        expires = _cookie_expires(cookie)
        if expires > 0 and expires < now:
            continue
        item = {
            "name": name,
            "value": str(value),
            "domain": domain,
            "path": cookie_path,
        }
        if expires > 0:
            item["expires"] = expires
        if "httpOnly" in cookie:
            item["httpOnly"] = bool(cookie.get("httpOnly"))
        if "secure" in cookie:
            item["secure"] = bool(cookie.get("secure"))
        same_site = _COOKIE_SAMESITE.get(str(cookie.get("sameSite") or "").lower())
        if same_site:
            item["sameSite"] = same_site
        to_add.append(item)
    if not to_add:
        return 0
    try:
        context.add_cookies(to_add)
        return len(to_add)
    except Exception:  # noqa: BLE001
        added = 0
        for item in to_add:
            try:
                context.add_cookies([item])
                added += 1
            except Exception:  # noqa: BLE001
                continue
        return added


def launch_context(p, *, headless: bool, args: list[str] | None = None, **extra):
    """launch_persistent_context 실행. 크롬 채널이 안 열리면 번들 크로미움으로 한 번 더 시도합니다.
    실행 직후에는 쿠키 백업에서 빠진 쿠키를 자동 복원합니다."""
    options = {
        "user_data_dir": str(PROFILE_DIR),
        "headless": headless,
        "viewport": None,
        "locale": "ko-KR",
        "timezone_id": "Asia/Seoul",
        **_browser_kwargs(args),
    }
    options.update(extra)
    channel = options.pop("channel", "")
    if channel:
        try:
            context = p.chromium.launch_persistent_context(channel=channel, **options)
        except Exception as exc:  # noqa: BLE001
            print(
                f"[브라우저] '{channel}' 채널을 열지 못했어요({exc.__class__.__name__}) "
                "→ 번들 크로미움으로 다시 시도합니다.",
                file=sys.stderr,
            )
        else:
            restore_cookies_backup(context)
            return context
    context = p.chromium.launch_persistent_context(**options)
    restore_cookies_backup(context)
    return context


# ------------------------------------------------------------
# 일반 크롬(CDP) 연결 우선 · 없으면 전용 프로필로 실행
# ------------------------------------------------------------
CDP_URL_DEFAULT = "http://127.0.0.1:9222"
CDP_CHECK_TIMEOUT = 1.0


def _cdp_url() -> str:
    """HOME_AUTO_CDP_URL (기본 http://127.0.0.1:9222)."""
    return os.environ.get("HOME_AUTO_CDP_URL", "").strip() or CDP_URL_DEFAULT


def _cdp_label(cdp_url: str) -> str:
    """로그에 쓸 포트 번호 (예: 9222)."""
    try:
        port = urllib.parse.urlparse(cdp_url).port
    except Exception:  # noqa: BLE001
        port = None
    return str(port or 9222)


def cdp_reachable(cdp_url: str | None = None, timeout: float = CDP_CHECK_TIMEOUT) -> bool:
    """켜져 있는 일반 크롬의 CDP 포트(/json/version)가 응답하는지 빠르게 확인합니다."""
    url = (cdp_url or _cdp_url()).rstrip("/")
    try:
        with urllib.request.urlopen(f"{url}/json/version", timeout=timeout) as response:
            status = int(getattr(response, "status", 200) or 200)
            return 200 <= status < 300
    except Exception:  # noqa: BLE001
        return False


class CdpSession:
    """일반 크롬(CDP)에 붙었을 때 쓰는 컨텍스트 래퍼.

    · context.close() 를 불러도 사용자의 크롬 창·탭은 닫지 않습니다.
      스크립트가 연 페이지만 닫고 CDP 연결만 끊습니다(browser.close()).
    · context.pages 는 스크립트가 연 페이지(새 탭·팝업)만 돌려줍니다.
    """

    def __init__(self, browser, context):
        self._browser = browser
        self._context = context
        self._own_pages: list = []
        self._page_handlers: list = []
        self._init_scripts: list = []
        self._closed = False
        self.cdp_attached = True

    @property
    def pages(self):
        return list(self._own_pages)

    def _adopt(self, page):
        if page in self._own_pages:
            return page
        self._own_pages.append(page)
        try:
            page.on("popup", self._adopt)
        except Exception:  # noqa: BLE001
            pass
        for handler in list(self._page_handlers):
            try:
                handler(page)
            except Exception:  # noqa: BLE001
                pass
        return page

    def new_page(self, *args, **kwargs):
        page = self._context.new_page(*args, **kwargs)
        for script in list(self._init_scripts):
            try:
                page.add_init_script(script=script)
            except Exception:  # noqa: BLE001
                pass
        return self._adopt(page)

    def add_init_script(self, script=None, path=None):
        """이 세션에서 새로 여는 페이지에만 적용합니다 (사용자 탭에 영향 없음)."""
        if script is None and path is not None:
            try:
                script = pathlib.Path(path).read_text(encoding="utf-8")
            except OSError:
                return
        if script is not None:
            self._init_scripts.append(script)

    def on(self, event, handler):
        """'page' 이벤트는 스크립트가 연 페이지에만 전달합니다."""
        if event == "page":
            self._page_handlers.append(handler)
            return
        return self._context.on(event, handler)

    def close(self):
        """스크립트가 연 페이지만 닫고 CDP 연결만 끊습니다 (크롬 창은 그대로)."""
        if self._closed:
            return
        self._closed = True
        for page in list(self._own_pages):
            try:
                page.close()
            except Exception:  # noqa: BLE001
                pass
        self._own_pages.clear()
        try:
            self._browser.close()
        except Exception:  # noqa: BLE001
            pass

    def __getattr__(self, name):
        return getattr(self._context, name)


def open_context(p, *, headless: bool, args: list[str] | None = None, log=None, **extra):
    """일반 크롬(CDP)이 켜져 있으면 거기에 연결하고, 없으면 전용 프로필로 실행합니다."""
    cdp_url = _cdp_url()
    label = _cdp_label(cdp_url)
    if cdp_reachable(cdp_url):
        try:
            browser = p.chromium.connect_over_cdp(cdp_url)
            context = browser.contexts[0] if browser.contexts else browser.new_context()
            session = CdpSession(browser, context)
            restore_cookies_backup(session)
            message = f"[브라우저] 켜져 있는 일반 크롬({label})에 연결했어요."
            if log is not None:
                log(message)
            else:
                print(message, flush=True)
            return session
        except Exception as exc:  # noqa: BLE001
            message = (
                f"[브라우저] 일반 크롬({label})에 연결하지 못했어요({exc.__class__.__name__}) "
                "→ 전용 프로필로 실행합니다."
            )
            if log is not None:
                log(message)
            else:
                print(message, file=sys.stderr, flush=True)
    message = f"[브라우저] 일반 크롬({label})이 없어 전용 프로필로 실행합니다."
    if log is not None:
        log(message)
    else:
        print(message, flush=True)
    return launch_context(p, headless=headless, args=args, **extra)


def read_body_text(page) -> str:
    try:
        return page.locator("body").inner_text(timeout=5000)
    except Exception:  # noqa: BLE001
        return ""


def is_login_expired(page) -> bool:
    """로그인 화면(nid.naver.com)이나 비로그인 랜딩으로 빠졌는지 확인합니다."""
    url = (page.url or "").lower()
    if any(hint in url for hint in LOGIN_URL_HINTS):
        return True
    try:
        if page.locator("#id, #pw, input[name='id'], input[name='pw']").first.is_visible():
            return True
    except Exception:  # noqa: BLE001
        pass
    text = read_body_text(page)
    if not text:
        return False
    if "로그아웃" in text:
        return False
    if any(hint in text for hint in LOGIN_TEXT_HINTS):
        return True
    if "현재 잔액" not in text and "로그인" in text:
        return True
    return False


def wait_for_text(page, check, timeout_s: float, poll_ms: int = 600) -> bool:
    """본문 텍스트가 조건을 만족할 때까지 기다립니다. (check: str -> bool)"""
    end = time.time() + timeout_s
    while time.time() < end:
        if check(read_body_text(page)):
            return True
        try:
            page.wait_for_timeout(poll_ms)
        except Exception:  # noqa: BLE001
            time.sleep(poll_ms / 1000.0)
    return check(read_body_text(page))


def settle(page, ms: int = 900) -> None:
    """네트워크가 잠잠해질 때까지(최대 몇 초) 기다린 뒤 잠시 더 머뭅니다."""
    try:
        page.wait_for_load_state("networkidle", timeout=5000)
    except Exception:  # noqa: BLE001
        pass
    try:
        page.wait_for_timeout(ms)
    except Exception:  # noqa: BLE001
        time.sleep(ms / 1000.0)


def click_start_button(context, page, log):
    """'애드포스트 시작하기' 버튼이 보이면 누르고, 그 페이지(또는 새 탭)를 돌려줍니다."""
    try:
        locator = page.get_by_text(re.compile(r"애드포스트\s*시작하기"))
        for idx in range(min(locator.count(), 5)):
            element = locator.nth(idx)
            if element.is_visible():
                element.click(timeout=5000)
                try:
                    page.wait_for_timeout(1500)
                except Exception:  # noqa: BLE001
                    pass
                if len(context.pages) > 1:
                    newest = context.pages[-1]
                    newest.wait_for_load_state("domcontentloaded", timeout=15000)
                    return newest
                return page
    except Exception as exc:  # noqa: BLE001
        log(f"[이동] '애드포스트 시작하기' 클릭 실패 ({exc.__class__.__name__})")
    return None


def _login_expired_exit(log) -> int:
    log("[로그인 만료] 네이버 로그인이 풀렸어요.")
    log("  → 터미널에서 'python3 login_once.py' 를 실행해 네이버에 다시 로그인해 주세요.")
    log("  → 그다음 'python3 adpost_check.py' 를 다시 실행하면 됩니다.")
    return 3


def _save_screenshot(page, path: pathlib.Path, label: str, log) -> None:
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(path), full_page=True)
        log(f"[화면] {label} 스크린샷 저장: {path}")
    except Exception as exc:  # noqa: BLE001
        log(f"[화면] {label} 스크린샷 저장 실패 ({exc.__class__.__name__}): {exc}")


# ------------------------------------------------------------
# 실행
# ------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(description="네이버 애드포스트 수익·노출·클릭 현황을 조회합니다.")
    parser.add_argument("--headless", action="store_true", help="창 없이 실행 (자동 실행이 창을 못 열 때)")
    args = parser.parse_args()

    today = dt.date.today().isoformat()
    log = make_logger(LOG_DIR / f"{today}.log")
    log("=" * 56)
    log(f"네이버 애드포스트 조회 시작 (headless={args.headless})")

    if not PROFILE_DIR.exists():
        log(f"[중단] 로그인 프로필이 없어요({PROFILE_DIR}). 먼저 'python3 login_once.py' 를 실행해 주세요.")
        return 1

    dashboard_text = ""
    report_text = ""

    try:
        with sync_playwright() as p:
            context = open_context(
                p,
                headless=args.headless,
                args=["--start-maximized"] if not args.headless else [],
                log=log,
            )
            context.set_default_timeout(20_000)
            page = context.pages[0] if context.pages else context.new_page()

            # 1) 애드포스트 첫 화면 — 로그인 화면으로 빠지는지 먼저 확인
            try:
                page.goto(HOME_URL, wait_until="domcontentloaded", timeout=30_000)
            except Exception as exc:  # noqa: BLE001
                log(f"[오류] 애드포스트 접속 실패 ({exc.__class__.__name__}): {exc}")
                try:
                    context.close()
                except Exception:  # noqa: BLE001
                    pass
                return 1
            page.wait_for_timeout(2000)
            if is_login_expired(page):
                try:
                    context.close()
                except Exception:  # noqa: BLE001
                    pass
                return _login_expired_exit(log)
            log(f"[접속] {page.url[:100]}")

            # 2) 홈 대시보드
            if "/main" not in (page.url or ""):
                try:
                    page.goto(MAIN_URL, wait_until="domcontentloaded", timeout=30_000)
                except Exception as exc:  # noqa: BLE001
                    log(f"[오류] 홈 대시보드 이동 실패 ({exc.__class__.__name__}): {exc}")
                page.wait_for_timeout(1500)
            if is_login_expired(page):
                try:
                    context.close()
                except Exception:  # noqa: BLE001
                    pass
                return _login_expired_exit(log)

            arrived = wait_for_text(page, lambda t: any(m in t for m in DASHBOARD_MARKERS), 15.0)
            if not arrived:
                new_page = click_start_button(context, page, log)
                if new_page is not None:
                    page = new_page
                    log(f"[이동] '애드포스트 시작하기' → {page.url[:100]}")
                    arrived = wait_for_text(page, lambda t: any(m in t for m in DASHBOARD_MARKERS), 12.0)
            if arrived:
                settle(page)
            else:
                log("[경고] 홈 대시보드의 '현재 잔액' 문구를 찾지 못했어요. 본문을 그대로 읽어 보려고 합니다.")
                page.wait_for_timeout(1000)
            if is_login_expired(page):
                try:
                    context.close()
                except Exception:  # noqa: BLE001
                    pass
                return _login_expired_exit(log)
            dashboard_text = read_body_text(page)
            _save_screenshot(page, SCREENSHOT_PATH, "홈 대시보드", log)

            # 3) 수입 보고서 (기간별 지표)
            try:
                page.goto(REPORT_URL, wait_until="domcontentloaded", timeout=30_000)
                page.wait_for_timeout(2000)
            except Exception as exc:  # noqa: BLE001
                log(f"[오류] 수입 보고서 이동 실패 ({exc.__class__.__name__}): {exc}")
            if is_login_expired(page):
                try:
                    context.close()
                except Exception:  # noqa: BLE001
                    pass
                return _login_expired_exit(log)
            log(f"[접속] {page.url[:100]}")
            report_ready = wait_for_text(
                page, lambda t: ("노출수" in t and "클릭수" in t), 20.0
            )
            if report_ready:
                wait_for_text(page, lambda t: "합계" in t, 6.0)
                settle(page)
            else:
                log("[경고] 수입 보고서의 '기간별 지표' 표를 찾지 못했어요.")
                page.wait_for_timeout(1000)
            report_text = read_body_text(page)
            _save_screenshot(page, REPORT_SCREENSHOT_PATH, "수입 보고서", log)

            try:
                backed = save_cookies_backup(context)
                if backed:
                    log(f"[쿠키 백업] ~/.home_auto_cookies.json 에 {backed}개 저장됨")
            except Exception as exc:  # noqa: BLE001
                log(f"[쿠키 백업] 저장 실패 ({exc.__class__.__name__})")

            try:
                context.close()
            except Exception:  # noqa: BLE001
                pass
    except KeyboardInterrupt:
        log("[중단] 사용자가 중지했어요.")
        return 130
    except Exception as exc:  # noqa: BLE001
        log(f"[오류] 브라우저 실행 실패({exc.__class__.__name__}): {exc}")
        if not args.headless:
            log("       창을 못 여는 환경이면 --headless 를 붙여 다시 실행해 보세요.")
        return 1

    # 4) 본문에서 핵심 숫자 추출
    dashboard = parse_dashboard(dashboard_text)
    report = parse_report(report_text)
    got_dashboard = any(dashboard.get(key) for key in ALL_LABELS)
    got_report = bool(report.get("rows") or report.get("total"))

    summary = format_summary(dashboard, report)
    log("-" * 56)
    print("\n" + summary, flush=True)
    log(
        f"조회 완료 · 홈 대시보드={'확인' if got_dashboard else '못함'}"
        f" · 수입 보고서={'확인' if got_report else '못함'}"
    )
    log("=" * 56)
    if not (got_dashboard or got_report):
        log("[오류] 페이지에서 애드포스트 숫자(잔액·노출·클릭)를 찾지 못했어요. 화면이 바뀌었는지 확인해 주세요.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

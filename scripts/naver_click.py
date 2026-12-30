#!/usr/bin/env python3
# ============================================================
#  naver_click.py  ―  적립 링크를 순서대로 열고 3초씩 머무는 실행 스크립트
#
#  하는 일
#   - login_once.py 로 저장해 둔 로그인 세션(~/.home_auto_profile)을 그대로 씁니다.
#   - urls.txt 에 적힌 링크를 위에서부터 하나씩 열고 3초(+약간의 여유) 머문 뒤 닫습니다.
#   - 링크마다 성공/실패와 로그인 만료 여부를 출력하고, logs/날짜.log 에도 남깁니다.
#
#  실행
#    python3 naver_click.py                 # 창을 띄워서 실행 (권장)
#    python3 naver_click.py --headless      # 창 없이 실행 (자동 실행이 창을 못 열 때)
#    python3 naver_click.py --seconds 5     # 링크당 체류 시간 변경
#    python3 naver_click.py --urls 다른파일.txt
#    python3 naver_click.py --notify        # 끝나면 텔레그램으로 결과 요약 전송
#    python3 naver_click.py --mail          # 끝나면 결과·네이버페이 포인트 잔액을 Gmail로 발송
#    python3 naver_click.py --dry-run-mail  # 메일을 보내지 않고 제목·본문만 미리보기
#    python3 naver_click.py --install-cron  # 매일 08:15 자동 실행(--notify --mail 포함) 등록
#
#  네이버페이 포인트 잔액
#   - 클릭 실행 전·후에 일반 크롬(CDP 9222) 세션으로 네이버페이 포인트 페이지를 열어
#     보유 포인트 잔액을 읽습니다. 직전 기록은 ~/.home_auto_npay_balance.json 에 저장합니다.
#   - 잔액을 못 읽거나 로그인이 풀렸으면 0원으로 추정하지 않고
#     '조회 실패(세션 만료)' / '조회 실패(파싱 실패)' 로 표시합니다.
#   - --mail 메일은 카드 문자·애드포스트 메일과 같은 Gmail 설정을 그대로 씁니다:
#       ~/.home_auto_gmail_app_pw.txt · ~/.home_auto_gmail.json(선택)
#
#  urls_source.txt 에 목록 주소(예: GitHub Gist raw 주소)를 적어 두면
#  실행할 때마다 그 주소에서 최신 링크 목록을 받아 옵니다. (urls.txt 는 예비용)
#
#  종료 코드: 0 정상 / 1 오류 / 3 로그인 세션 만료
# ============================================================
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import random
import re
import shlex
import smtplib
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
VENV_PY = pathlib.Path.home() / ".home_auto_venv" / "bin" / "python3"
PROFILE_DIR = pathlib.Path.home() / ".home_auto_profile"
COOKIES_BACKUP = pathlib.Path.home() / ".home_auto_cookies.json"
COOKIE_BACKUP_DAYS = 30
_COOKIE_SAMESITE = {"strict": "Strict", "lax": "Lax", "none": "None"}

URL_RE = re.compile(r"https?://[^\s)\]\"'<>]+")
MARKDOWN_LINK_RE = re.compile(r"\]\((https?://[^)\s]+)\)")

# 자동화 티(자동화 배너·navigator.webdriver) 제거용
STEALTH_ARGS = ["--disable-blink-features=AutomationControlled"]
CHROME_APP = pathlib.Path("/Applications/Google Chrome.app")

# 로그인 화면으로 빠졌다는 신호.
#   nid.naver.com 계열 + 포인트/페이가 쓰는 로그인 브리지(point.pay.naver.com/bridge/login 등)
LOGIN_HINTS = (
    "nidlogin",
    "nid.naver.com",
    "login.naver.com",
    "bridge/login",
    "/login",
)
NAVER_SESSION_COOKIES = ("NID_AUT", "NID_SES")


def is_login_url(url: str) -> bool:
    """주소가 네이버 로그인 화면(또는 로그인 브리지)을 가리키는지."""
    low = (url or "").lower()
    return any(hint in low for hint in LOGIN_HINTS)


def is_naver_domain(domain: str) -> bool:
    """naver.com 또는 그 하위 도메인인지 (notnaver.com 같은 건 제외)."""
    low = str(domain or "").lstrip(".").lower()
    return low == "naver.com" or low.endswith(".naver.com")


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
# 링크 목록 읽기
# ------------------------------------------------------------
def fetch_text(url: str) -> str:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"},
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        return response.read().decode("utf-8", "replace")


def load_url_text(urls_path: pathlib.Path, source_path: pathlib.Path, log) -> tuple[str, str]:
    """urls_source.txt 가 있으면 원격 목록을 먼저 시도하고, 실패하면 urls.txt 로 갑니다."""
    if source_path.exists():
        raw = source_path.read_text(encoding="utf-8", errors="replace")
        active = "\n".join(
            line for line in raw.splitlines() if not line.strip().startswith("#")
        )
        candidates = [
            u
            for u in URL_RE.findall(active)
            if u.lower().endswith((".txt", ".md", ".json")) or "raw" in u.lower()
        ]
        for candidate in candidates:
            try:
                text = fetch_text(candidate)
                log(f"[목록] 원격 목록을 받았어요: {candidate}")
                return text, f"원격({candidate})"
            except Exception as exc:  # noqa: BLE001
                log(f"[목록] 원격 목록을 받지 못했어요 ({exc.__class__.__name__}) → urls.txt 로 진행")

    if not urls_path.exists():
        return "", ""
    return urls_path.read_text(encoding="utf-8", errors="replace"), str(urls_path)


def parse_urls(text: str) -> list[str]:
    urls: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = MARKDOWN_LINK_RE.search(line) or URL_RE.search(line)
        if not match:
            continue
        url = match.group(1) if match.re is MARKDOWN_LINK_RE else match.group(0)
        url = url.rstrip(".,;")
        if url not in urls:
            urls.append(url)
    return urls


# ------------------------------------------------------------
# 실행
# ------------------------------------------------------------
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


def _page_is_closed(page) -> bool:
    """페이지가 닫혔는지 안전하게 확인합니다.

    Playwright 의 page.is_closed() 는 메서드이고, 테스트용 mock 처럼 is_closed 가 없는
    객체는 열려 있는 것으로 취급합니다. 확인 중 오류가 나도 열린 것으로 봅니다.
    """
    try:
        checker = getattr(page, "is_closed", None)
        if checker is None:
            return False
        return bool(checker() if callable(checker) else checker)
    except Exception:  # noqa: BLE001
        return False


class CdpSession:
    """일반 크롬(CDP)에 붙었을 때 쓰는 컨텍스트 래퍼.

    · context.close() 를 불러도 사용자의 크롬 창·탭은 닫지 않습니다.
      스크립트가 연 페이지만 닫고 CDP 연결만 끊습니다(browser.close()).
    · context.pages 는 스크립트가 연 페이지(새 탭·팝업) 중 아직 닫히지 않은 것만 돌려줍니다.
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
        # 닫힌 페이지(예: 잔액 조회 전용 탭)를 돌려주면 다음 클릭이 TargetClosedError 로 실패합니다.
        return [page for page in self._own_pages if not _page_is_closed(page)]

    def _forget(self, page):
        try:
            self._own_pages.remove(page)
        except ValueError:
            pass

    def _adopt(self, page):
        if page in self._own_pages:
            return page
        self._own_pages.append(page)
        try:
            page.on("popup", self._adopt)
        except Exception:  # noqa: BLE001
            pass
        try:
            page.on("close", lambda _page=page: self._forget(_page))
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


def _get_open_page(context):
    """닫히지 않은 첫 페이지를 돌려주고, 없으면 새 탭을 엽니다.

    닫힌 탭을 그대로 다시 쓰면 page.goto 가 TargetClosedError 로 실패하므로
    context.pages 에서 열려 있는 탭만 골라 씁니다.
    """
    try:
        pages = list(context.pages or [])
    except Exception:  # noqa: BLE001
        pages = []
    for page in pages:
        if not _page_is_closed(page):
            return page
    return context.new_page()


def _is_target_closed_error(exc: BaseException) -> bool:
    """탭이 닫혀서 난 오류(TargetClosedError)인지 판별합니다."""
    name = exc.__class__.__name__
    if name == "TargetClosedError":
        return True
    text = str(exc or "").lower()
    return (
        "targetclosederror" in text
        or "target page, context or browser has been closed" in text
        or "target closed" in text
    )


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


# ------------------------------------------------------------
# 네이버페이 포인트 잔액 조회 · 기록 (매일 클릭 전/후)
# ------------------------------------------------------------
KST = dt.timezone(dt.timedelta(hours=9))
NPAY_BALANCE_URLS = (
    "https://point.pay.naver.com/pc/main",
    "https://new-m.pay.naver.com/pcpay",
    "https://order.pay.naver.com/home",
    "https://pay.naver.com/",
)
BALANCE_STATE_FILE = pathlib.Path.home() / ".home_auto_npay_balance.json"
BALANCE_LOOKUP_TIMEOUT_S = 40.0
BALANCE_GOTO_TIMEOUT_MS = 20_000
BALANCE_TEXT_WAIT_S = 6.0
BALANCE_POLL_MS = 500
BALANCE_AFTER_RETRY_DELAY_S = 2.0

BALANCE_OK = "ok"
BALANCE_LOGIN_EXPIRED = "login_expired"
BALANCE_PARSE_FAILED = "parse_failed"
BALANCE_ERROR = "error"

# 잔액 라벨(우선순위 순서). 공백·대소문자는 무시하고 비교합니다.
NPAY_BALANCE_LABELS = (
    "보유 포인트",
    "내 포인트",
    "포인트 잔액",
    "사용 가능 포인트",
    "사용가능 포인트",
    "네이버페이 포인트",
    "Npay 포인트",
    "잔여 포인트",
)
# '적립 예정 포인트' 같은 다른 포인트 안내를 잔액으로 잘못 읽지 않도록 거르는 말
NPAY_OTHER_POINT_HINTS = (
    "적립 예정",
    "소멸 예정",
    "사용 예정",
    "전환 가능",
    "포인트 받기",
    "이벤트",
)
NPAY_LOGIN_TEXT_HINTS = (
    "로그인 후 이용",
    "로그인이 필요",
    "로그인 후 확인",
    "네이버 로그인",
    "로그인하기",
)


def _now_kst(now: dt.datetime | None = None) -> dt.datetime:
    now = now or dt.datetime.now(KST)
    if now.tzinfo is None:
        return now.replace(tzinfo=KST)
    return now.astimezone(KST)


def _squash(text: str) -> str:
    return re.sub(r"\s+", "", (text or "").replace("\u00a0", " ")).lower()


def _to_won_number(raw: str) -> int | None:
    digits = re.sub(r"[,:\s]", "", raw or "")
    if not digits.isdigit():
        return None
    return int(digits)


def _amount_at(tail: str) -> int | None:
    """'12,345원' / '12,345P' / '12,345포인트' 처럼 라벨 바로 뒤에 오는 금액만 읽습니다."""
    match = re.match(r"^[:：]?([\d,]+)(?:원|p|포인트)", tail or "")
    if not match:
        return None
    return _to_won_number(match.group(1))


def parse_npay_balance(raw_text: str) -> int | None:
    """네이버페이 포인트 페이지 본문에서 보유 포인트 잔액(원)을 읽습니다.

    '보유 포인트 12,345원' / '내 포인트\n12,345원' 처럼 라벨 바로 뒤(같은 줄 또는
    가까운 아래 줄)에 금액이 있을 때만 읽습니다. '적립 예정 포인트' 같은 다른 금액을
    잔액으로 잘못 읽지 않으며, 못 찾으면 0원으로 추정하지 않고 None 을 돌려줍니다.
    """
    text = (raw_text or "").replace("\u00a0", " ")
    if not text.strip():
        return None
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    lines = [line for line in lines if line]
    squashed = [_squash(line) for line in lines]

    for label in NPAY_BALANCE_LABELS:
        target = _squash(label)
        for idx, flat in enumerate(squashed):
            pos = flat.find(target)
            if pos < 0:
                continue
            tail = flat[pos + len(target):]
            value = _amount_at(tail)
            if value is not None:
                return value
            if re.search(r"\d", tail):
                # 라벨 뒤에 숫자가 있지만 금액 형식이 아니면 이 줄은 건너뜁니다.
                continue
            # 라벨만 있는 줄 → 아래 1~3줄 안에서 금액 찾기
            for j in range(idx + 1, min(len(lines), idx + 4)):
                nxt = squashed[j]
                if any(_squash(hint) in nxt for hint in NPAY_OTHER_POINT_HINTS):
                    break
                value = _amount_at(nxt)
                if value is not None:
                    return value
                if re.fullmatch(r"[:：]?[\d,]+", nxt) and j + 1 < len(lines):
                    # 금액과 단위('원')가 다른 줄로 나뉜 경우
                    if squashed[j + 1].startswith(("원", "p", "포인트")):
                        value = _to_won_number(nxt)
                        if value is not None:
                            return value
                break
    return None


def _balance_result(status: str, balance: int | None = None, url: str = "", reason: str = "") -> dict:
    return {
        "status": status,
        "balance": balance,
        "url": url or "",
        "reason": reason or "",
        "checked_at": dt.datetime.now(KST).isoformat(timespec="seconds"),
    }


def _read_body_text(page) -> str:
    try:
        return page.locator("body").inner_text(timeout=5000)
    except Exception:  # noqa: BLE001
        return ""


BALANCE_DIAG_MAX_CHARS = 120


def _sanitize_diag_line(text: str, max_len: int = 80) -> str:
    """진단 로그용 한 줄 요약. URL·토큰·쿠키처럼 보이는 값은 지웁니다."""
    line = str(text or "")
    line = re.sub(r"https?://\S+", " ", line)
    line = re.sub(r"[?&](?:token|access_token|refresh_token|code|state|auth|session|ticket)[^&\s]*", "", line, flags=re.IGNORECASE)
    line = re.sub(r"(?:NID_AUT|NID_SES|NID_JKL|Cookie)\s*[=:]\s*\S+", " ", line, flags=re.IGNORECASE)
    line = re.sub(r"\S{30,}", "[생략]", line)
    line = re.sub(r"\s+", " ", line).strip()
    if len(line) > max_len:
        line = line[: max_len - 1] + "…"
    return line


def _balance_parse_failed_diagnostic(page, text: str) -> str:
    """[잔액] 파싱 실패 원인 확인용 짧은 진단(페이지 title + '포인트'/'원'이 든 상위 1~2줄).

    잔액을 0원으로 추정하지 않는 원칙은 그대로 두고, 로그로만 원인을 볼 수 있게 합니다.
    총 길이는 BALANCE_DIAG_MAX_CHARS(120자)를 넘지 않습니다.
    """
    title = ""
    try:
        title = _sanitize_diag_line(page.title() or "")
    except Exception:  # noqa: BLE001
        title = ""
    hints: list[str] = []
    for raw in (text or "").splitlines():
        line = _sanitize_diag_line(raw)
        if not line:
            continue
        if "포인트" in line or "원" in line:
            if line not in hints:
                hints.append(line)
        if len(hints) >= 2:
            break
    parts = []
    if title:
        parts.append(f'title="{title}"')
    if hints:
        parts.append('본문="' + " / ".join(hints) + '"')
    diag = " · ".join(parts)
    if len(diag) > BALANCE_DIAG_MAX_CHARS:
        diag = diag[: BALANCE_DIAG_MAX_CHARS - 1] + "…"
    return diag


def is_balance_login_expired(url: str, text: str) -> bool:
    """잔액 페이지가 로그인 화면(또는 로그인 안내)으로 빠졌는지."""
    if is_login_url(url):
        return True
    flat = _squash(text)
    if not flat or "로그아웃" in flat:
        return False
    if parse_npay_balance(text) is not None:
        return False
    return any(_squash(hint) in flat for hint in NPAY_LOGIN_TEXT_HINTS)


def lookup_npay_balance(context, log=None, urls=None, now: dt.datetime | None = None) -> dict:
    """네이버페이 포인트 페이지에서 보유 포인트 잔액을 읽습니다.

    · 지금 브라우저 컨텍스트(일반 크롬 CDP 포함)에 전용 탭을 하나 열어 후보 주소를
      차례로 방문하고, 끝나면 그 탭만 닫습니다.
    · 잔액을 못 읽었거나 로그인이 풀렸으면 0원으로 추정하지 않고 상태를 그대로 돌려줍니다.
    """
    emit = log or (lambda message: None)
    candidates = tuple(urls or NPAY_BALANCE_URLS)
    deadline = time.time() + BALANCE_LOOKUP_TIMEOUT_S

    def result(status, balance=None, url="", reason=""):
        res = _balance_result(status, balance, url, reason)
        if now is not None:
            res["checked_at"] = _now_kst(now).isoformat(timespec="seconds")
        return res

    page = None
    try:
        try:
            page = context.new_page()
        except Exception as exc:  # noqa: BLE001
            return result(BALANCE_ERROR, reason=f"새 탭을 열지 못함 ({exc.__class__.__name__})")

        last_status = BALANCE_ERROR
        last_url = ""
        last_reason = ""
        for url in candidates:
            remaining = deadline - time.time()
            if remaining <= 1.0:
                last_reason = last_reason or "조회 시간 초과"
                break
            goto_timeout = int(min(BALANCE_GOTO_TIMEOUT_MS, max(1000.0, remaining * 1000.0)))
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=goto_timeout)
            except Exception as exc:  # noqa: BLE001
                last_status = BALANCE_ERROR
                last_url = url
                last_reason = f"접속 실패 ({exc.__class__.__name__})"
                emit(f"[잔액] 접속 실패 {url} ({exc.__class__.__name__})")
                continue

            wait_until = time.time() + min(BALANCE_TEXT_WAIT_S, max(1.0, deadline - time.time()))
            login_expired = False
            balance = None
            while True:
                try:
                    current_url = page.url or url
                except Exception:  # noqa: BLE001
                    current_url = url
                text = _read_body_text(page)
                if is_login_url(current_url):
                    login_expired = True
                    break
                balance = parse_npay_balance(text)
                if balance is not None:
                    break
                if is_balance_login_expired(current_url, text):
                    login_expired = True
                    break
                if time.time() >= wait_until:
                    break
                try:
                    page.wait_for_timeout(BALANCE_POLL_MS)
                except Exception:  # noqa: BLE001
                    time.sleep(BALANCE_POLL_MS / 1000.0)

            try:
                final_url = page.url or url
            except Exception:  # noqa: BLE001
                final_url = url
            if login_expired:
                emit(f"[잔액] 로그인 세션 만료 — {final_url[:100]}")
                return result(BALANCE_LOGIN_EXPIRED, url=final_url, reason="로그인 화면으로 이동")
            if balance is not None:
                emit(f"[잔액] 네이버페이 포인트 {balance:,}원 — {final_url[:100]}")
                return result(BALANCE_OK, balance, final_url)
            last_status = BALANCE_PARSE_FAILED
            last_url = final_url
            last_reason = "본문에서 보유 포인트 금액을 찾지 못함"
            diag = _balance_parse_failed_diagnostic(page, text)
            suffix = f" | {diag}" if diag else ""
            emit(f"[잔액] 파싱 실패 — {final_url[:100]}{suffix}")
        return result(last_status, url=last_url, reason=last_reason or "후보 페이지에서 잔액을 읽지 못함")
    finally:
        if page is not None:
            try:
                page.close()
            except Exception:  # noqa: BLE001
                pass


def load_balance_state(path: pathlib.Path | str | None = None) -> dict:
    """직전 실행에서 저장한 네이버페이 포인트 잔액 기록."""
    target = pathlib.Path(path) if path is not None else BALANCE_STATE_FILE
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    balance = raw.get("balance")
    if isinstance(balance, bool):
        return {}
    if isinstance(balance, str):
        balance = _to_won_number(balance)
    if not isinstance(balance, int) or balance < 0:
        return {}
    state = {
        "balance": balance,
        "date": str(raw.get("date") or ""),
        "recorded_at": str(raw.get("recorded_at") or ""),
    }
    before = raw.get("before")
    if isinstance(before, int) and not isinstance(before, bool) and before >= 0:
        state["before"] = before
    return state


def save_balance_state(
    balance: int,
    *,
    date: str | None = None,
    recorded_at: str | None = None,
    before: int | None = None,
    path: pathlib.Path | str | None = None,
) -> bool:
    """이번 실행에서 확인한 잔액을 ~/.home_auto_npay_balance.json 에 저장합니다."""
    target = pathlib.Path(path) if path is not None else BALANCE_STATE_FILE
    now = _now_kst()
    payload = {
        "balance": int(balance),
        "date": date or now.date().isoformat(),
        "recorded_at": recorded_at or now.isoformat(timespec="seconds"),
    }
    if before is not None:
        payload["before"] = int(before)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + f".tmp.{os.getpid()}")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, target)
        return True
    except OSError:
        return False


def format_signed_won(delta: int | None) -> str:
    if delta is None:
        return "비교 불가"
    if delta > 0:
        return f"+{delta:,}원"
    if delta < 0:
        return f"-{abs(delta):,}원"
    return "0원"


def describe_balance_lookup(lookup: dict | None) -> str:
    if not lookup or not lookup.get("status"):
        return "미실행"
    status = lookup.get("status")
    if status == BALANCE_OK and isinstance(lookup.get("balance"), int):
        return f"{int(lookup['balance']):,}원"
    if status == BALANCE_LOGIN_EXPIRED:
        return "조회 실패(세션 만료)"
    if status == BALANCE_PARSE_FAILED:
        return "조회 실패(파싱 실패)"
    reason = lookup.get("reason") or ""
    return f"조회 실패({reason})" if reason else "조회 실패"


def _lookup_balance(lookup: dict | None) -> int | None:
    if not lookup or lookup.get("status") != BALANCE_OK:
        return None
    balance = lookup.get("balance")
    if isinstance(balance, int) and not isinstance(balance, bool):
        return balance
    return None


def _parse_iso(value) -> dt.datetime | None:
    if isinstance(value, dt.datetime):
        return value if value.tzinfo else value.replace(tzinfo=KST)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=KST)


# ------------------------------------------------------------
# 클릭 결과 + 네이버페이 포인트 잔액 → Gmail 자동 발송 (매일 08:15 cron)
#   · 카드 문자 메일(card_sms_check.py)·애드포스트 메일과 같은 설정을 그대로 씁니다:
#       ~/.home_auto_gmail_app_pw.txt (Google 앱 비밀번호 16자리, 0600)
#       ~/.home_auto_gmail.json (선택: {"to": "...", "user": "..."})
# ------------------------------------------------------------
MAIL_SUBJECT_PREFIX = "[네이버페이]"
MAIL_SUBJECT_RESULT = "클릭 적립 결과"


def build_mail_subject(result: dict, when: dt.datetime | None = None) -> str:
    """[네이버페이] YYYY-MM-DD 클릭 적립 결과 (잔액 X,XXX원 | 잔액 조회 실패 | 로그인 세션 만료)"""
    date_text = _now_kst(when).strftime("%Y-%m-%d")
    after_balance = _lookup_balance(result.get("after"))
    before = result.get("before") or {}
    after = result.get("after") or {}
    if after_balance is not None:
        tail = f"(잔액 {after_balance:,}원)"
    elif (
        after.get("status") == BALANCE_LOGIN_EXPIRED
        or before.get("status") == BALANCE_LOGIN_EXPIRED
        or int(result.get("login_expired") or 0) > 0
    ):
        tail = "(로그인 세션 만료)"
    else:
        tail = "(잔액 조회 실패)"
    return f"{MAIL_SUBJECT_PREFIX} {date_text} {MAIL_SUBJECT_RESULT} {tail}"


def build_mail_body(result: dict, when: dt.datetime | None = None) -> str:
    stamp = _now_kst(when).strftime("%Y-%m-%d %H:%M:%S")
    lines: list[str] = ["네이버페이 적립 링크 자동 클릭 결과입니다.", ""]

    lines.append("[실행 요약]")
    if result.get("aborted"):
        lines.append(f"· 실행 중단: {result['aborted']}")
    elif result.get("error"):
        lines.append(f"· 실행 오류: {result['error']}")
    started = _parse_iso(result.get("started_at"))
    finished = _parse_iso(result.get("finished_at"))
    elapsed = result.get("elapsed")
    if started is not None and finished is not None:
        start_text = started.astimezone(KST).strftime("%Y-%m-%d %H:%M:%S")
        end_text = finished.astimezone(KST).strftime("%H:%M:%S")
        tail = f" · {float(elapsed):.0f}초" if elapsed is not None else ""
        lines.append(f"· 실행 시각: {start_text} ~ {end_text} (KST){tail}")
    else:
        lines.append(f"· 실행 시각: {stamp} (KST)")
    lines.append(
        f"· 링크: 총 {int(result.get('total') or 0)}개 · 성공 {int(result.get('ok') or 0)}"
        f" · 실패 {int(result.get('failed') or 0)} · 로그인만료 {int(result.get('login_expired') or 0)}"
    )
    lines.append("")

    before = result.get("before") or {}
    after = result.get("after") or {}
    before_balance = _lookup_balance(before)
    after_balance = _lookup_balance(after)
    lines.append("[네이버페이 포인트 잔액]")
    lines.append(f"· 클릭 전: {describe_balance_lookup(before)}")
    lines.append(f"· 클릭 후: {describe_balance_lookup(after)}")
    if before_balance is not None and after_balance is not None:
        lines.append(f"· 이번 실행 전→후: {format_signed_won(after_balance - before_balance)}")
    else:
        lines.append("· 이번 실행 전→후: 비교 불가")

    current = after_balance if after_balance is not None else before_balance
    previous = result.get("previous") or {}
    raw_prev = previous.get("balance")
    prev_balance = raw_prev if isinstance(raw_prev, int) and not isinstance(raw_prev, bool) else None
    if current is None:
        lines.append("· 직전 기록 대비: 비교 불가")
    elif prev_balance is None:
        lines.append("· 직전 기록 대비: 첫 기록 (비교할 직전 기록 없음)")
    else:
        prev_dt = _parse_iso(previous.get("recorded_at"))
        if prev_dt is not None:
            prev_when = prev_dt.astimezone(KST).strftime("%Y-%m-%d %H:%M")
        else:
            prev_when = str(previous.get("date") or "")
        prev_note = f" · {prev_when}" if prev_when else ""
        ref_note = "" if after_balance is not None else " · 클릭 전 잔액 기준"
        lines.append(
            f"· 직전 기록 대비: {format_signed_won(current - prev_balance)}"
            f" (직전 기록 {prev_balance:,}원{prev_note}{ref_note})"
        )
    lines.append("")

    failed_items = result.get("failed_items") or []
    if failed_items:
        lines.append("[실패 항목]")
        for item in failed_items[:10]:
            lines.append(f"· {item}")
        if len(failed_items) > 10:
            lines.append(f"· (외 {len(failed_items) - 10}건)")
        lines.append("")

    login_expired = int(result.get("login_expired") or 0)
    lookup_expired = (
        before.get("status") == BALANCE_LOGIN_EXPIRED or after.get("status") == BALANCE_LOGIN_EXPIRED
    )
    if login_expired or lookup_expired:
        lines.append("※ 네이버 세션이 만료됐어요. 맥북 터미널에서  python3 login_once.py  를 실행해 다시 로그인해 주세요.")
        lines.append("")

    lines.append("—")
    lines.append(f"맥북 naver_click.py --mail 자동 발송 · {stamp} (KST)")
    return "\n".join(lines).rstrip() + "\n"


def format_telegram_balance_line(result: dict) -> str:
    before = result.get("before") or {}
    after = result.get("after") or {}
    if not before and not after:
        return ""
    before_balance = _lookup_balance(before)
    after_balance = _lookup_balance(after)
    if before_balance is None and after_balance is None:
        lookup = after if after else before
        return f"💰 네이버페이 잔액: {describe_balance_lookup(lookup)}"
    current = after_balance if after_balance is not None else before_balance
    line = f"💰 네이버페이 잔액: {current:,}원"
    parts: list[str] = []
    if before_balance is not None and after_balance is not None:
        parts.append(f"이번 실행 전→후 {format_signed_won(after_balance - before_balance)}")
    else:
        parts.append("클릭 전 기준")
    previous = result.get("previous") or {}
    raw_prev = previous.get("balance")
    prev_balance = raw_prev if isinstance(raw_prev, int) and not isinstance(raw_prev, bool) else None
    if prev_balance is not None:
        parts.append(f"직전 기록 대비 {format_signed_won(current - prev_balance)}")
    return line + " (" + " · ".join(parts) + ")"


def build_telegram_summary(result: dict, date_text: str | None = None) -> str:
    date_text = date_text or dt.date.today().isoformat()
    if result.get("error"):
        return f"❌ 자동 /click 오류 ({date_text})\n{result['error']}"
    if result.get("aborted"):
        return f"⚠️ 자동 /click 중단 ({date_text})\n{result['aborted']}"
    login_expired = int(result.get("login_expired") or 0)
    failed = int(result.get("failed") or 0)
    if login_expired:
        head = "⚠️ 자동 /click 완료 (로그인 만료)"
    elif failed:
        head = "✅ 자동 /click 완료 (일부 실패)"
    else:
        head = "✅ 자동 /click 완료"
    summary = (
        f"{head} ({date_text} {dt.datetime.now().strftime('%H:%M')})\n"
        f"성공 {int(result.get('ok') or 0)} · 실패 {failed} · 로그인만료 {login_expired}"
        f" · {float(result.get('elapsed') or 0):.0f}초"
    )
    balance_line = format_telegram_balance_line(result)
    if balance_line:
        summary += "\n" + balance_line
    failed_items = result.get("failed_items") or []
    if failed_items:
        summary += "\n\n실패 항목:\n" + "\n".join(failed_items[:5])
    if login_expired:
        summary += "\n\n※ 네이버 세션이 만료됐어요. start_chrome.sh 창에서 다시 로그인해 주세요."
    return summary


def _load_mail_module():
    """같은 폴더의 card_sms_check.py (메일 설정·SMTP 발송 공용 모듈)를 불러옵니다."""
    here = str(HERE)
    if here not in sys.path:
        sys.path.insert(0, here)
    import card_sms_check  # noqa: PLC0415
    return card_sms_check


def send_click_mail(
    result: dict,
    *,
    to_arg: str | None = None,
    password: str | None = None,
    password_path: pathlib.Path | str | None = None,
    config_path: pathlib.Path | str | None = None,
    now: dt.datetime | None = None,
    log=None,
    dry_run: bool = False,
    send_func=None,
) -> int:
    """클릭 결과·네이버페이 포인트 잔액을 Gmail로 보냅니다.

    종료 코드: 0 전송(또는 미리보기) / 1 발송 실패 / 2 Gmail 앱 비밀번호 없음
    """
    mail = _load_mail_module()
    emit = log or (lambda message: print(message, flush=True))
    now = _now_kst(now)
    sender, recipient = mail.resolve_mail_addresses(to_arg, mail.load_mail_config(config_path))
    subject = build_mail_subject(result, now)
    body = build_mail_body(result, now)

    if dry_run:
        emit(f"[메일 미리보기 · 발송 안 함] {subject} → {recipient}")
        emit(body.rstrip())
        return 0

    if password is None:
        password = mail.load_app_password(password_path)
    if not password:
        emit("⚠️ Gmail 앱 비밀번호가 아직 없어요. 카드 문자 메일과 같은 비밀번호를 한 번만 저장해 주세요:")
        emit("   python3 card_sms_check.py --setup-mail")
        emit(f"   (저장할 파일: {pathlib.Path(mail.GMAIL_PW_FILE).expanduser()})")
        return 2

    send = send_func or mail.send_mail
    try:
        send(subject, body, sender, recipient, password)
    except (smtplib.SMTPException, OSError) as exc:
        emit(f"⚠️ 네이버페이 결과 메일 발송 실패: {exc.__class__.__name__}: {exc}")
        return 1
    emit(f"📧 전송: {subject} → {recipient}")
    return 0


def send_telegram_notify(text: str, log=None) -> bool:
    """bot_token.txt + allowed_chat_id.txt 가 있으면 텔레그램으로 결과 요약을 보냅니다."""
    token_file = HERE / "bot_token.txt"
    chat_file = HERE / "allowed_chat_id.txt"
    if not token_file.exists() or not chat_file.exists():
        if log is not None:
            log("[텔레그램] bot_token.txt 또는 allowed_chat_id.txt 가 없어 알림을 건너뛰어요.")
        return False
    try:
        token = token_file.read_text(encoding="utf-8").strip()
        chat_id = chat_file.read_text(encoding="utf-8").strip()
    except OSError as exc:
        if log is not None:
            log(f"[텔레그램] 설정 파일을 읽지 못했어요 ({exc.__class__.__name__})")
        return False
    if not token or not chat_id:
        if log is not None:
            log("[텔레그램] 토큰 또는 chat_id 가 비어 있어 알림을 건너뛰어요.")
        return False
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = urllib.parse.urlencode({"chat_id": chat_id, "text": text[:3900]}).encode("utf-8")
    req = urllib.request.Request(url, data=payload, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            ok = 200 <= resp.status < 300
        if log is not None:
            log("[텔레그램] 결과 알림 전송 완료" if ok else f"[텔레그램] 전송 실패 (HTTP {resp.status})")
        return ok
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        if log is not None:
            log(f"[텔레그램] 전송 실패 ({exc.__class__.__name__})")
        return False


def build_click_cron_line(
    schedule: str,
    script_dir: pathlib.Path | str,
    python_exe: str,
    notify: bool = True,
    mail: bool = True,
) -> str:
    """매일 08:15 naver_click.py --notify --mail 실행 crontab 한 줄."""
    flags = ""
    if notify:
        flags += " --notify"
    if mail:
        flags += " --mail"
    base = pathlib.Path(script_dir)
    return (
        f"{schedule} cd {shlex.quote(str(base))} && "
        f"{shlex.quote(str(python_exe))} naver_click.py{flags} >> logs/cron.log 2>&1"
    )


def merge_cron_lines(existing: str, new_line: str) -> str:
    """기존 crontab 에서 naver_click.py 줄만 빼고 새 줄을 맨 뒤에 넣습니다(다른 줄은 그대로)."""
    kept: list[str] = []
    for line in (existing or "").splitlines():
        if not line.strip():
            continue
        if "naver_click.py" in line:
            continue
        kept.append(line)
    kept.append(new_line)
    return "\n".join(kept) + "\n"


def install_cron(schedule: str = "15 8 * * *", notify: bool = True, mail: bool = True) -> int:
    """기존 crontab 을 유지하면서 naver_click.py 매일 자동 실행(--notify --mail 포함)을 등록합니다."""
    fields = schedule.split()
    if len(fields) != 5:
        print(f"[중단] cron 시간 형식이 잘못됐어요: {schedule!r} (예: '15 8 * * *')", file=sys.stderr)
        return 1
    py_bin = str(VENV_PY) if VENV_PY.exists() else sys.executable
    log_dir = HERE / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    new_line = build_click_cron_line(schedule, HERE, py_bin, notify=notify, mail=mail)
    res = subprocess.run(["crontab", "-l"], capture_output=True, text=True, check=False)
    current = res.stdout if res.returncode == 0 else ""
    updated = merge_cron_lines(current, new_line)
    put = subprocess.run(["crontab", "-"], input=updated, capture_output=True, text=True, check=False)
    if put.returncode != 0:
        print(f"[중단] crontab 등록 실패: {put.stderr.strip()}", file=sys.stderr)
        return 1
    included = " ".join(flag for flag, on in (("--notify", notify), ("--mail", mail)) if on)
    suffix = f" ({included} 포함)" if included else ""
    print(f"✅ 매일 자동 실행 등록 완료{suffix}")
    print(f"  {new_line}")
    print("\n현재 crontab:")
    print(updated, end="")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="적립 링크를 순서대로 열어 3초씩 머뭅니다.")
    parser.add_argument("--urls", default=str(HERE / "urls.txt"), help="링크 목록 파일 (기본: urls.txt)")
    parser.add_argument("--source", default=str(HERE / "urls_source.txt"), help="원격 목록 주소 파일 (선택)")
    parser.add_argument("--seconds", type=float, default=3.0, help="링크당 체류 시간(초), 기본 3")
    parser.add_argument("--headless", action="store_true", help="창 없이 실행 (자동 실행이 창을 못 열 때)")
    parser.add_argument("--limit", type=int, default=0, help="앞에서 몇 개만 처리 (0=전부)")
    parser.add_argument("--notify", action="store_true", help="끝나면 텔레그램으로 결과 요약 전송")
    parser.add_argument("--mail", action="store_true", help="끝나면 결과·네이버페이 포인트 잔액을 Gmail로 발송")
    parser.add_argument("--to", default=None, help="받는 사람 메일 주소 (기본: ~/.home_auto_gmail.json 또는 iloveshinji@gmail.com)")
    parser.add_argument("--dry-run-mail", action="store_true", help="메일을 보내지 않고 제목·본문만 미리보기")
    parser.add_argument("--install-cron", action="store_true", help="매일 자동 실행(기본 08:15, --notify --mail 포함) crontab 등록")
    parser.add_argument("--schedule", default="15 8 * * *", help="--install-cron 용 시간 (기본: '15 8 * * *')")
    args = parser.parse_args(argv)

    if args.install_cron:
        return install_cron(args.schedule, notify=True, mail=True)

    today = dt.date.today().isoformat()
    log = make_logger(HERE / "logs" / f"{today}.log")
    started_at = dt.datetime.now(KST)
    result: dict = {
        "started_at": started_at.isoformat(timespec="seconds"),
        "finished_at": None,
        "elapsed": None,
        "total": 0,
        "ok": 0,
        "failed": 0,
        "login_expired": 0,
        "failed_items": [],
        "aborted": None,
        "error": None,
        "before": {},
        "after": {},
        "previous": load_balance_state(),
    }

    def finish(code: int) -> int:
        finished = dt.datetime.now(KST)
        result["finished_at"] = finished.isoformat(timespec="seconds")
        if result.get("elapsed") is None:
            result["elapsed"] = max(0.0, (finished - started_at).total_seconds())
        after_balance = _lookup_balance(result.get("after"))
        before_balance = _lookup_balance(result.get("before"))
        current = after_balance if after_balance is not None else before_balance
        if current is not None:
            saved = save_balance_state(
                current,
                date=finished.date().isoformat(),
                recorded_at=finished.isoformat(timespec="seconds"),
                before=before_balance,
            )
            if saved:
                log(f"[잔액] 기록 저장: {current:,}원 → {BALANCE_STATE_FILE}")
            else:
                log("[잔액] 기록 파일을 저장하지 못했어요.")
        if args.notify:
            send_telegram_notify(build_telegram_summary(result, today), log=log)
        if args.mail or args.dry_run_mail:
            try:
                mail_code = send_click_mail(result, to_arg=args.to, log=log, dry_run=args.dry_run_mail)
            except Exception as exc:  # noqa: BLE001
                log(f"[오류] 네이버페이 결과 메일 처리 실패({exc.__class__.__name__}): {exc}")
                mail_code = 1
            if mail_code != 0 and code == 0:
                code = 1
        return code

    log("=" * 56)
    log(f"적립 링크 실행 시작 (headless={args.headless}, 체류 {args.seconds:.0f}초)")

    text, origin = load_url_text(pathlib.Path(args.urls), pathlib.Path(args.source), log)
    if not text:
        result["aborted"] = f"링크 목록 파일이 없어요: {args.urls}"
        log(f"[중단] {result['aborted']}")
        return finish(1)
    urls = parse_urls(text)
    if args.limit and args.limit > 0:
        urls = urls[: args.limit]
    result["total"] = len(urls)
    if not urls:
        result["aborted"] = "실행할 링크가 없어요."
        log(f"[중단] {origin} 안에 실행할 링크가 없어요.")
        return finish(1)

    log(f"[목록] {origin} · 링크 {len(urls)}개")

    if not PROFILE_DIR.exists():
        result["aborted"] = "로그인 프로필이 없어요. login_once.py 를 먼저 실행해 주세요."
        log(f"[중단] 로그인 프로필이 없어요({PROFILE_DIR}). 먼저 'python3 login_once.py' 를 실행해 주세요.")
        return finish(1)

    ok = 0
    failed = 0
    failed_items: list[str] = []
    login_expired = 0
    started = time.time()

    try:
        with sync_playwright() as p:
            context = open_context(
                p,
                headless=args.headless,
                args=["--start-maximized"] if not args.headless else [],
                log=log,
            )
            context.set_default_timeout(20_000)

            # 로그인 쿠키가 보이는지만 미리 알려 줍니다 (없으면 첫 링크에서 '로그인 만료'로 잡힘).
            try:
                names = {
                    str(c.get("name") or "")
                    for c in context.cookies()
                    if is_naver_domain(c.get("domain"))
                }
                have = [n for n in NAVER_SESSION_COOKIES if n in names]
                if have:
                    log(f"[로그인] 네이버 세션 쿠키 확인: {'·'.join(have)}")
                else:
                    log("[경고] 네이버 세션 쿠키(NID_AUT·NID_SES)가 없어요. 'python3 login_once.py' 로 다시 로그인해 주세요.")
            except Exception:  # noqa: BLE001
                pass

            # 클릭 전 네이버페이 포인트 잔액 (실패해도 클릭은 계속 진행)
            log("[잔액] 클릭 전 네이버페이 포인트 잔액 확인")
            try:
                result["before"] = lookup_npay_balance(context, log=log)
            except Exception as exc:  # noqa: BLE001
                result["before"] = _balance_result(BALANCE_ERROR, reason=f"조회 오류 ({exc.__class__.__name__})")
                log(f"[잔액] 클릭 전 조회 오류 ({exc.__class__.__name__})")

            for idx, url in enumerate(urls, start=1):
                label = f"[{idx}/{len(urls)}]"
                page = _get_open_page(context)
                attempt = 0
                outcome = "failed"
                status = "?"
                landed_url = url
                while True:
                    try:
                        response = page.goto(url, wait_until="domcontentloaded", timeout=25_000)
                        status = response.status if response else "?"
                        landed_url = page.url or url
                        outcome = "login" if is_login_url(landed_url) else "ok"
                        break
                    except Exception as exc:  # noqa: BLE001
                        if attempt < 1 and _is_target_closed_error(exc):
                            # 탭이 닫힌 채 남아 있으면 그 탭을 버리고 새 탭에서 한 번 더 시도합니다.
                            log(f"{label} 닫힌 탭 재사용 감지(TargetClosedError) → 새 탭에서 다시 시도")
                            try:
                                page.close()
                            except Exception:  # noqa: BLE001
                                pass
                            try:
                                page = context.new_page()
                            except Exception as open_exc:  # noqa: BLE001
                                failed += 1
                                failed_items.append(f"[{idx}] {open_exc.__class__.__name__}: {url[:60]}")
                                log(f"{label} 실패({open_exc.__class__.__name__}) — 새 탭을 열지 못함")
                                outcome = "failed"
                                break
                            attempt += 1
                            continue
                        failed += 1
                        failed_items.append(f"[{idx}] {exc.__class__.__name__}: {url[:60]}")
                        log(f"{label} 실패({exc.__class__.__name__}) — {url}")
                        outcome = "failed"
                        break
                if outcome == "login":
                    login_expired += 1
                    log(f"{label} 로그인 만료 — {url}")
                    if login_expired >= 2:
                        log("[중단] 네이버 로그인이 풀렸어요. 'python3 login_once.py' 로 다시 로그인해 주세요.")
                        break
                elif outcome == "ok":
                    ok += 1
                    log(f"{label} OK({status}) {args.seconds:g}초 체류 — {landed_url[:90]}")
                time.sleep(args.seconds + random.uniform(0.2, 1.2))

                # 광고 링크가 새 창을 띄우면 정리 (원래 탭만 남김)
                for extra in context.pages[1:]:
                    try:
                        extra.close()
                    except Exception:  # noqa: BLE001
                        pass

            # 클릭 후 네이버페이 포인트 잔액 (실패해도 전체 실행은 정상 종료)
            log("[잔액] 클릭 후 네이버페이 포인트 잔액 확인")
            try:
                after = lookup_npay_balance(context, log=log)
                before_balance = _lookup_balance(result.get("before"))
                after_balance = _lookup_balance(after)
                if (
                    before_balance is not None
                    and after_balance is not None
                    and after_balance == before_balance
                ):
                    # 적립 반영이 조금 늦을 수 있어 잠시 뒤 한 번 더 읽습니다.
                    time.sleep(BALANCE_AFTER_RETRY_DELAY_S)
                    retry = lookup_npay_balance(context, log=log)
                    if _lookup_balance(retry) is not None:
                        after = retry
                result["after"] = after
            except Exception as exc:  # noqa: BLE001
                result["after"] = _balance_result(BALANCE_ERROR, reason=f"조회 오류 ({exc.__class__.__name__})")
                log(f"[잔액] 클릭 후 조회 오류 ({exc.__class__.__name__})")

            if login_expired == 0:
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
        result["error"] = f"브라우저 실행 실패: {exc.__class__.__name__}"
        return finish(1)

    elapsed = time.time() - started
    result["ok"] = ok
    result["failed"] = failed
    result["login_expired"] = login_expired
    result["failed_items"] = failed_items
    result["elapsed"] = elapsed
    log(f"완료: 성공 {ok} · 실패 {failed} · 로그인만료 {login_expired} · {elapsed:.0f}초")
    log("=" * 56)
    return finish(3 if login_expired else 0)


if __name__ == "__main__":
    sys.exit(main())

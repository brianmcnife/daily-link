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
#    python3 naver_click.py --install-cron  # 매일 08:15 자동 실행(--notify 포함) 등록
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


def install_cron(schedule: str = "15 8 * * *", notify: bool = True) -> int:
    """기존 crontab 을 유지하면서 naver_click.py 매일 자동 실행(--notify 포함)을 등록합니다."""
    fields = schedule.split()
    if len(fields) != 5:
        print(f"[중단] cron 시간 형식이 잘못됐어요: {schedule!r} (예: '15 8 * * *')", file=sys.stderr)
        return 1
    py_bin = str(VENV_PY) if VENV_PY.exists() else sys.executable
    log_dir = HERE / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    notify_arg = " --notify" if notify else ""
    new_line = (
        f"{schedule} cd {shlex.quote(str(HERE))} && "
        f"{shlex.quote(py_bin)} naver_click.py{notify_arg} >> logs/cron.log 2>&1"
    )
    res = subprocess.run(["crontab", "-l"], capture_output=True, text=True, check=False)
    current = res.stdout if res.returncode == 0 else ""
    kept = [line for line in current.splitlines() if line.strip() and "naver_click.py" not in line]
    kept.append(new_line)
    updated = "\n".join(kept) + "\n"
    put = subprocess.run(["crontab", "-"], input=updated, capture_output=True, text=True, check=False)
    if put.returncode != 0:
        print(f"[중단] crontab 등록 실패: {put.stderr.strip()}", file=sys.stderr)
        return 1
    print("✅ 매일 자동 실행 등록 완료 (--notify 포함)")
    print(f"  {new_line}")
    print("\n현재 crontab:")
    print(updated, end="")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="적립 링크를 순서대로 열어 3초씩 머뭅니다.")
    parser.add_argument("--urls", default=str(HERE / "urls.txt"), help="링크 목록 파일 (기본: urls.txt)")
    parser.add_argument("--source", default=str(HERE / "urls_source.txt"), help="원격 목록 주소 파일 (선택)")
    parser.add_argument("--seconds", type=float, default=3.0, help="링크당 체류 시간(초), 기본 3")
    parser.add_argument("--headless", action="store_true", help="창 없이 실행 (자동 실행이 창을 못 열 때)")
    parser.add_argument("--limit", type=int, default=0, help="앞에서 몇 개만 처리 (0=전부)")
    parser.add_argument("--notify", action="store_true", help="끝나면 텔레그램으로 결과 요약 전송")
    parser.add_argument("--install-cron", action="store_true", help="매일 자동 실행(기본 08:15, --notify 포함) crontab 등록")
    parser.add_argument("--schedule", default="15 8 * * *", help="--install-cron 용 시간 (기본: '15 8 * * *')")
    args = parser.parse_args()

    if args.install_cron:
        return install_cron(args.schedule, notify=True)

    today = dt.date.today().isoformat()
    log = make_logger(HERE / "logs" / f"{today}.log")

    def notify(msg: str) -> None:
        if args.notify:
            send_telegram_notify(msg, log=log)

    log("=" * 56)
    log(f"적립 링크 실행 시작 (headless={args.headless}, 체류 {args.seconds:.0f}초)")

    text, origin = load_url_text(pathlib.Path(args.urls), pathlib.Path(args.source), log)
    if not text:
        log(f"[중단] 링크 목록 파일이 없어요: {args.urls}")
        notify(f"⚠️ 자동 /click 중단 ({today})\n링크 목록 파일이 없어요: {args.urls}")
        return 1
    urls = parse_urls(text)
    if args.limit and args.limit > 0:
        urls = urls[: args.limit]
    if not urls:
        log(f"[중단] {origin} 안에 실행할 링크가 없어요.")
        notify(f"⚠️ 자동 /click 중단 ({today})\n실행할 링크가 없어요.")
        return 1

    log(f"[목록] {origin} · 링크 {len(urls)}개")

    if not PROFILE_DIR.exists():
        log(f"[중단] 로그인 프로필이 없어요({PROFILE_DIR}). 먼저 'python3 login_once.py' 를 실행해 주세요.")
        notify(f"⚠️ 자동 /click 중단 ({today})\n로그인 프로필이 없어요. login_once.py 를 먼저 실행해 주세요.")
        return 1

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

            for idx, url in enumerate(urls, start=1):
                label = f"[{idx}/{len(urls)}]"
                page = context.pages[0] if context.pages else context.new_page()
                try:
                    response = page.goto(url, wait_until="domcontentloaded", timeout=25_000)
                    status = response.status if response else "?"
                    if is_login_url(page.url):
                        login_expired += 1
                        log(f"{label} 로그인 만료 — {url}")
                        if login_expired >= 2:
                            log("[중단] 네이버 로그인이 풀렸어요. 'python3 login_once.py' 로 다시 로그인해 주세요.")
                            break
                    else:
                        ok += 1
                        log(f"{label} OK({status}) {args.seconds:g}초 체류 — {page.url[:90]}")
                except Exception as exc:  # noqa: BLE001
                    failed += 1
                    failed_items.append(f"[{idx}] {exc.__class__.__name__}: {url[:60]}")
                    log(f"{label} 실패({exc.__class__.__name__}) — {url}")
                time.sleep(args.seconds + random.uniform(0.2, 1.2))

                # 광고 링크가 새 창을 띄우면 정리 (원래 탭만 남김)
                for extra in context.pages[1:]:
                    try:
                        extra.close()
                    except Exception:  # noqa: BLE001
                        pass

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
        notify(f"❌ 자동 /click 오류 ({today})\n브라우저 실행 실패: {exc.__class__.__name__}")
        return 1

    elapsed = time.time() - started
    log(f"완료: 성공 {ok} · 실패 {failed} · 로그인만료 {login_expired} · {elapsed:.0f}초")
    log("=" * 56)
    if login_expired:
        head = "⚠️ 자동 /click 완료 (로그인 만료)"
    elif failed:
        head = "✅ 자동 /click 완료 (일부 실패)"
    else:
        head = "✅ 자동 /click 완료"
    summary = (
        f"{head} ({today} {dt.datetime.now().strftime('%H:%M')})\n"
        f"성공 {ok} · 실패 {failed} · 로그인만료 {login_expired} · {elapsed:.0f}초"
    )
    if failed_items:
        summary += "\n\n실패 항목:\n" + "\n".join(failed_items[:5])
    if login_expired:
        summary += "\n\n※ 네이버 세션이 만료됐어요. start_chrome.sh 창에서 다시 로그인해 주세요."
    notify(summary)
    if login_expired:
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())

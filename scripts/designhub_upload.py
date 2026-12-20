#!/usr/bin/env python3
# ============================================================
#  designhub_upload.py  ―  미리캔버스 디자인허브 '제출 예정' PNG 자동 업로드
#
#  하는 일
#   1) GitHub(daily-link)의 designhub/queue.json 을 받아 아직 올리지 않은 PNG 목록을 읽습니다.
#   2) PNG 파일들을 downloads_cache/ 에 내려받습니다.
#   3) 전용 로그인 세션(~/.home_auto_profile)으로 디자인허브에 접속해서
#      '제출 예정'에 이미 있는 파일명은 건너뛰고, 없는 파일만 '콘텐츠 업로드' 페이지에 올립니다.
#   4) 마지막에 '제출 예정' 화면을 다시 확인해 결과를 출력하고 '완료' 를 알립니다.
#
#  ※ 심사 제출(요소명·키워드·프리미엄 선택·'생성형 AI' 체크 등)은 하지 않습니다.
#     '제출 예정'에 올리기까지가 이 스크립트의 일이고, 메타데이터 입력·심사 제출은
#     피클 서버에서 이어받거나 제출 화면에서 직접 하시면 됩니다.
#
#  실행
#    python3 designhub_upload.py                 # 창을 띄워서 실행 (권장)
#    python3 designhub_upload.py --headless      # 창 없이 실행
#    python3 designhub_upload.py --dry-run       # 내려받기까지만 (브라우저 안 엶)
#    python3 designhub_upload.py --queue 다른경로.json
#    HOME_AUTO_CHANNEL=chrome python3 designhub_upload.py   # 맥에 깔린 크롬 사용
#
#  종료 코드: 0 정상 / 1 오류·일부 확인 필요 / 2 세팅 필요 / 3 로그인 세션 만료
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
CACHE_DIR = HERE / "downloads_cache"

RAW_BASE = "https://raw.githubusercontent.com/brianmcnife/daily-link/main/"
QUEUE_URL = RAW_BASE + "designhub/queue.json"
DESIGNHUB_HOME = "https://designhub.miricanvas.com/"
DESIGNHUB_UPLOAD_URL = "https://designhub.miricanvas.com/ko/element/upload"

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) HomeAuto/1.0"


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
# 원격 파일 읽기
# ------------------------------------------------------------
def fetch_bytes(url: str, timeout: int = 30) -> bytes:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": UA, "Cache-Control": "no-cache"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def download_to(url: str, dest: pathlib.Path) -> int:
    data = fetch_bytes(url)
    if not data:
        raise ValueError("빈 파일이에요")
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    part.write_bytes(data)
    os.replace(part, dest)
    return len(data)


def load_queue(source: str) -> tuple[dict, str]:
    """queue.json 을 읽어 (딕셔너리, 기준 주소) 를 돌려줍니다."""
    if source.startswith(("http://", "https://")):
        raw = fetch_bytes(source).decode("utf-8-sig", "replace")
        return json.loads(raw), source
    path = pathlib.Path(source).expanduser()
    return json.loads(path.read_text(encoding="utf-8-sig")), path.as_uri()


def normalize_queue(queue: dict, queue_url: str) -> list[dict]:
    """files 항목을 [{'name','url','title'}] 로 정리합니다. 문자열/딕셔너리 모두 허용."""
    raw_files = queue.get("files") or []
    if isinstance(raw_files, dict):
        raw_files = list(raw_files.values())
    base_dir = queue_url.rsplit("/", 1)[0] + "/"
    items: list[dict] = []
    seen: set[str] = set()

    for entry in raw_files:
        name = ""
        url = ""
        title = ""
        if isinstance(entry, str):
            value = entry.strip()
            if value.startswith(("http://", "https://")):
                url = value
                name = pathlib.PurePosixPath(url.split("?")[0]).name
            else:
                name = pathlib.PurePosixPath(value).name
                url = base_dir + urllib.parse.quote(name)
        elif isinstance(entry, dict):
            name = str(entry.get("name") or entry.get("filename") or entry.get("file") or "").strip()
            title = str(entry.get("title") or entry.get("element_name") or "").strip()
            url = str(entry.get("url") or "").strip()
            if not url and entry.get("path"):
                url = RAW_BASE + urllib.parse.quote(str(entry["path"]).lstrip("/"))
            if not name and url:
                name = pathlib.PurePosixPath(url.split("?")[0]).name
            if not url and name:
                url = base_dir + urllib.parse.quote(name)
        if not name or not url:
            continue
        name = pathlib.PurePosixPath(name).name
        if not name.lower().endswith(".png"):
            continue
        if name in seen:
            continue
        seen.add(name)
        items.append({"name": name, "url": url, "title": title})
    return items


# ------------------------------------------------------------
# 브라우저 옵션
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


def _visible_role(root, role: str, pattern: str):
    """보이는 role 요소 하나를 찾아 돌려줍니다 (없으면 None)."""
    try:
        loc = root.get_by_role(role, name=re.compile(pattern))
        count = min(loc.count(), 8)
    except Exception:
        return None
    for i in range(count):
        el = loc.nth(i)
        try:
            if el.is_visible():
                return el
        except Exception:
            continue
    return None


def _visible_text(root, pattern: str):
    try:
        loc = root.get_by_text(re.compile(pattern))
        count = min(loc.count(), 12)
    except Exception:
        return None
    for i in range(count):
        el = loc.nth(i)
        try:
            if el.is_visible():
                return el
        except Exception:
            continue
    return None


# ------------------------------------------------------------
# 로그인 확인
# ------------------------------------------------------------
def is_logged_out(page) -> bool:
    url = (page.url or "").lower()
    if "/login" in url or "nidlogin" in url or "nid.naver.com" in url:
        return True
    try:
        if page.locator('input[type="password"]').first.is_visible():
            return True
    except Exception:
        pass
    try:
        body_text = page.locator("body").inner_text(timeout=3000)
    except Exception:
        body_text = ""
    # 로그인된 화면 상단에는 계정(닉네임·이메일) 또는 '로그아웃' 이 보입니다.
    if ("brianmcnife" in body_text) or ("iloveshinji@gmail.com" in body_text) or ("로그아웃" in body_text):
        return False
    for role in ("button", "link"):
        try:
            loc = page.get_by_role(role, name=re.compile(r"^\s*로그인\s*$"))
            if loc.count() > 0 and loc.first.is_visible():
                return True
        except Exception:
            pass
    return False


# ------------------------------------------------------------
# '제출 예정' 목록 화면
# ------------------------------------------------------------
def open_submission_list(page, log, timeout_s: float = 12.0) -> bool:
    """왼쪽 메뉴의 '제출 예정'을 눌러 목록 화면을 엽니다. (메뉴가 그려질 때까지 잠시 기다림)"""
    end = time.time() + timeout_s
    while time.time() < end:
        for role in ("link", "button"):
            el = _visible_role(page, role, r"제출\s*예정")
            if el is not None:
                try:
                    el.click(timeout=5000)
                    page.wait_for_timeout(1800)
                    try:
                        page.wait_for_load_state("networkidle", timeout=6000)
                    except Exception:
                        pass
                    log(f"[제출 예정] 목록 화면 열기 완료 — {page.url}")
                    return True
                except Exception:
                    pass
        el = _visible_text(page, r"제출\s*예정")
        if el is not None:
            try:
                el.click(timeout=5000)
                page.wait_for_timeout(1800)
                try:
                    page.wait_for_load_state("networkidle", timeout=6000)
                except Exception:
                    pass
                log(f"[제출 예정] 목록 화면 열기 완료 — {page.url}")
                return True
            except Exception:
                pass
        page.wait_for_timeout(600)
    log("[제출 예정] 메뉴를 찾지 못했어요.")
    return False


def page_text(page) -> str:
    try:
        return page.locator("body").inner_text(timeout=5000)
    except Exception:
        return ""


def name_in_text(name: str, text: str) -> bool:
    if not text:
        return False
    if name in text:
        return True
    stem = re.sub(r"\.png$", "", name, flags=re.I)
    return bool(stem) and (stem in text)


# ------------------------------------------------------------
# 업로드 페이지
# ------------------------------------------------------------
def goto_upload_page(page, log) -> bool:
    """'콘텐츠 업로드' 버튼을 먼저 눌러 보고, 안 되면 업로드 주소로 직접 이동합니다."""
    for role in ("button", "link"):
        el = _visible_role(page, role, r"콘텐츠\s*업로드")
        if el is None:
            continue
        try:
            el.click(timeout=5000)
            page.wait_for_timeout(1500)
            if "upload" in (page.url or "").lower() or page.locator('input[type="file"]').count() > 0:
                log(f"[업로드] '콘텐츠 업로드' 클릭 → {page.url}")
                return True
        except Exception:
            pass
    try:
        page.goto(DESIGNHUB_UPLOAD_URL, wait_until="domcontentloaded", timeout=30_000)
        page.wait_for_timeout(2500)
        try:
            page.wait_for_load_state("networkidle", timeout=6000)
        except Exception:
            pass
        log(f"[업로드] 업로드 페이지로 이동 → {page.url}")
        return True
    except Exception as exc:  # noqa: BLE001
        log(f"[업로드] 페이지 이동 실패 ({exc.__class__.__name__}): {exc}")
        return False


def attach_via_input(page, path: pathlib.Path, log) -> bool:
    """숨겨진 <input type=file> 에 직접 파일을 지정합니다 (react-dropzone 대응)."""
    inputs = page.locator('input[type="file"]')
    try:
        total = inputs.count()
    except Exception:
        total = 0
    if total == 0:
        return False
    order: list[tuple[int, int]] = []
    for i in range(total):
        try:
            accept = (inputs.nth(i).get_attribute("accept") or "").lower()
        except Exception:
            accept = ""
        score = 0 if ("png" in accept or "image" in accept) else 1
        order.append((score, i))
    order.sort()
    for _, i in order:
        try:
            inputs.nth(i).set_input_files(str(path), timeout=8000)
            log(f"  [첨부] {path.name}: <input type=file> 로 바로 첨부")
            return True
        except Exception as exc:  # noqa: BLE001
            log(f"  [첨부] {path.name}: input[{i}] 첨부 실패 ({exc.__class__.__name__})")
    return False


def attach_via_chooser(page, path: pathlib.Path, log) -> bool:
    """'콘텐츠 업로드' / '업로드' 버튼을 눌러 파일 선택창(expect_file_chooser)으로 첨부합니다."""
    patterns = [
        (r"콘텐츠\s*업로드", ("button", "link")),
        (r"^\s*업로드\s*$", ("button", "link")),
        (r"파일\s*선택|파일을?\s*선택|찾아보기", ("button", "link")),
    ]
    for pattern, roles in patterns:
        for role in roles:
            el = _visible_role(page, role, pattern)
            if el is None:
                continue
            try:
                with page.expect_file_chooser(timeout=6000) as fc_info:
                    el.click(timeout=5000)
                chooser = fc_info.value
                chooser.set_files(str(path))
                log(f"  [첨부] {path.name}: '{pattern}' 클릭 → 파일 선택창으로 첨부")
                return True
            except Exception:  # noqa: BLE001
                continue
    return False


def wait_upload_finish(page, name: str, log, timeout: int = 60) -> str:
    """업로드가 끝나 화면에 파일명(또는 완료 안내)이 보일 때까지 기다립니다."""
    end = time.time() + timeout
    seen_at = 0.0
    clicked_upload = False
    while time.time() < end:
        text = page_text(page)
        busy = bool(re.search(r"전송\s*중|업로드\s*중|업로드\s*준비\s*중", text))
        failed = bool(re.search(r"업로드\s*실패|실패했습니다|지원하지\s*않|오류가\s*발생", text))
        if failed and name_in_text(name, text):
            log(f"  [결과] {name}: 화면에 실패 안내가 보여요")
            return "failed"
        if re.search(r"(업로드가?\s*완료|성공적으로\s*업로드|제출\s*예정에\s*(추가|등록)|등록\s*완료)", text):
            log(f"  [결과] {name}: 업로드 완료 안내 확인")
            return "done"
        if name_in_text(name, text):
            if not seen_at:
                seen_at = time.time()
            if not busy and (time.time() - seen_at) >= 1.5:
                log(f"  [결과] {name}: 화면에 파일명이 나타났어요")
                return "done"
        elif not clicked_upload and (time.time() + timeout - end) > 8:
            # 파일명이 8초 넘게 안 보이면 '업로드' 버튼이 있는지 한 번 확인해 누릅니다.
            el = _visible_role(page, "button", r"^\s*업로드\s*$")
            if el is not None:
                try:
                    if el.is_enabled():
                        el.click(timeout=5000)
                        clicked_upload = True
                        log(f"  [업로드] {name}: '업로드' 버튼 클릭")
                except Exception:
                    pass
        page.wait_for_timeout(1200)
    return "done" if seen_at else "unknown"


def upload_one(page, item: dict, log) -> str:
    """파일 1개를 업로드 페이지에서 '제출 예정'으로 올립니다. 결과: done/failed/unknown/attach_failed"""
    path: pathlib.Path = item["path"]
    name = item["name"]
    log(f"[업로드] {name} 시작")
    if not goto_upload_page(page, log):
        return "attach_failed"
    attached = attach_via_input(page, path, log)
    if not attached:
        attached = attach_via_chooser(page, path, log)
    if not attached:
        log(f"  [업로드] {name}: 파일을 첨부할 방법을 찾지 못했어요 (input[type=file] / 파일 선택 버튼 없음)")
        return "attach_failed"
    result = wait_upload_finish(page, name, log)
    if result == "done":
        # 남은 업로드 요청이 끝날 시간을 잠깐 더 줍니다.
        try:
            page.wait_for_load_state("networkidle", timeout=8000)
        except Exception:
            pass
    log(f"  [업로드] {name}: 결과={result}")
    return result


def verify_on_submission_page(page, names: list[str], log) -> dict[str, bool]:
    """'제출 예정' 목록을 다시 열어 파일명이 보이는지 확인합니다."""
    result = {name: False for name in names}
    try:
        page.goto(DESIGNHUB_HOME, wait_until="domcontentloaded", timeout=30_000)
        page.wait_for_timeout(2000)
    except Exception:
        pass
    if not open_submission_list(page, log):
        return result
    text = page_text(page)
    for name in names:
        result[name] = name_in_text(name, text)
    return result


# ------------------------------------------------------------
# 실행
# ------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(description="디자인허브 '제출 예정'에 PNG 를 자동 업로드합니다.")
    parser.add_argument("--queue", default=QUEUE_URL, help="queue.json 주소 또는 로컬 파일 경로")
    parser.add_argument("--headless", action="store_true", help="창 없이 실행")
    parser.add_argument("--dry-run", action="store_true", help="내려받기까지만 하고 브라우저는 열지 않음")
    args = parser.parse_args()

    today = dt.date.today().isoformat()
    log = make_logger(HERE / "logs" / f"{today}.log")
    log("=" * 56)
    log(f"디자인허브 업로드 시작 (headless={args.headless}, dry_run={args.dry_run})")
    log(f"[큐] {args.queue}")

    # 1) queue.json 받기
    try:
        queue, queue_url = load_queue(args.queue)
    except Exception as exc:  # noqa: BLE001
        log(f"[중단] queue.json 을 불러오지 못했어요 ({exc.__class__.__name__}): {exc}")
        return 1
    items = normalize_queue(queue, queue_url)
    if not items:
        log("[안내] queue.json 에 올릴 PNG 파일이 없어요. (files 가 비어 있음)")
        print("\n완료 — 올릴 파일이 없어요.")
        return 0
    log(f"[큐] 올릴 PNG {len(items)}개: " + ", ".join(it["name"] for it in items))

    # 2) downloads_cache/ 로 내려받기
    ready: list[dict] = []
    for it in items:
        dest = CACHE_DIR / it["name"]
        try:
            size = download_to(it["url"], dest)
            it["path"] = dest
            ready.append(it)
            log(f"[내려받기] {it['name']} ({size / 1024:.0f} KB)")
        except Exception as exc:  # noqa: BLE001
            log(f"[내려받기 실패] {it['name']} — {exc.__class__.__name__}: {exc}")
    if not ready:
        log("[중단] 내려받은 파일이 없어요.")
        return 1

    if args.dry_run:
        print("\n[미리보기] dry-run 이라 브라우저는 열지 않았어요.")
        for it in ready:
            print(f"  · {it['name']}  ({it['path']})")
        return 0

    if not PROFILE_DIR.exists():
        log(f"[중단] 로그인 프로필이 없어요({PROFILE_DIR}). 먼저 'python3 login_once.py' 를 실행해 주세요.")
        return 1

    uploaded: list[str] = []
    skipped: list[str] = []
    failed: list[str] = []
    attempted: list[str] = []

    try:
        with sync_playwright() as p:
            context = open_context(
                p,
                headless=args.headless,
                args=["--start-maximized"] if not args.headless else [],
                accept_downloads=True,
                log=log,
            )
            # 사이트가 showOpenFilePicker() 를 부르면 숨은 <input type=file> 대신 OS 파일 창이 떠서
            # 자동화가 막힐 수 있어, 파일 선택 API 를 비워 두어 기본 input 경로를 쓰게 합니다.
            try:
                context.add_init_script(
                    "try { window.showOpenFilePicker = undefined; window.showDirectoryPicker = undefined; } catch (e) {}"
                )
            except Exception:
                pass
            context.set_default_timeout(20_000)
            page = context.pages[0] if context.pages else context.new_page()

            # 3) 접속 · 로그인 확인
            try:
                page.goto(DESIGNHUB_HOME, wait_until="domcontentloaded", timeout=30_000)
                page.wait_for_timeout(3000)
                try:
                    page.wait_for_load_state("networkidle", timeout=6000)
                except Exception:
                    pass
            except Exception as exc:  # noqa: BLE001
                log(f"[오류] 디자인허브 접속 실패 ({exc.__class__.__name__}): {exc}")
                try:
                    context.close()
                except Exception:
                    pass
                return 1

            if is_logged_out(page):
                log("[로그인 만료] 디자인허브 로그인이 풀렸어요.")
                log("  → 터미널에서 'python3 login_once.py' 를 실행해 디자인허브에 다시 로그인해 주세요.")
                log("  → 그다음 'python3 designhub_upload.py' 를 다시 실행하면 됩니다.")
                try:
                    context.close()
                except Exception:
                    pass
                return 3

            log("[로그인] 디자인허브 로그인 상태 확인됨")

            # 4) '제출 예정'에 이미 있는 파일 확인
            existing_text = ""
            if open_submission_list(page, log):
                page.wait_for_timeout(1500)
                existing_text = page_text(page)
                log(f"[제출 예정] 현재 목록 화면 글자 {len(existing_text)}자 읽음")
            else:
                log("[제출 예정] 기존 목록을 읽지 못해 모든 파일을 업로드 시도합니다.")

            pending: list[dict] = []
            for it in ready:
                if name_in_text(it["name"], existing_text):
                    skipped.append(it["name"])
                    log(f"[건너뜀] {it['name']} — 이미 '제출 예정'에 있어요")
                else:
                    pending.append(it)

            # 5) 파일별 업로드
            results: dict[str, str] = {}
            for it in pending:
                attempted.append(it["name"])
                try:
                    results[it["name"]] = upload_one(page, it, log)
                except Exception as exc:  # noqa: BLE001
                    results[it["name"]] = "failed"
                    log(f"[오류] {it['name']} 업로드 중 예외 ({exc.__class__.__name__}): {exc}")

            # 6) '제출 예정' 목록에서 결과 확인 (+ 미확인 1개는 한 번 더 시도)
            verify_names = attempted + skipped
            present = verify_on_submission_page(page, verify_names, log) if verify_names else {}
            retry_needed = [it for it in pending if not present.get(it["name"])]
            if retry_needed:
                for it in retry_needed:
                    log(f"[재시도] {it['name']} — '제출 예정'에서 아직 확인되지 않아 한 번 더 시도")
                    try:
                        results[it["name"]] = upload_one(page, it, log)
                    except Exception as exc:  # noqa: BLE001
                        log(f"[오류] {it['name']} 재시도 중 예외 ({exc.__class__.__name__}): {exc}")
                present = verify_on_submission_page(page, verify_names, log)

            for it in pending:
                name = it["name"]
                if present.get(name):
                    uploaded.append(name)
                else:
                    failed.append(name)
            # 이미 있던 파일은 확인 결과와 무관하게 건너뜀 목록 유지 (확인되면 present=True)
            log("[확인] " + ", ".join(f"{n}={'있음' if present.get(n) else '없음'}" for n in verify_names))

            try:
                backed = save_cookies_backup(context)
                if backed:
                    log(f"[쿠키 백업] ~/.home_auto_cookies.json 에 {backed}개 저장됨")
            except Exception as exc:  # noqa: BLE001
                log(f"[쿠키 백업] 저장 실패 ({exc.__class__.__name__})")

            try:
                context.close()
            except Exception:
                pass
    except KeyboardInterrupt:
        log("[중단] 사용자가 중지했어요.")
        return 130
    except Exception as exc:  # noqa: BLE001
        log(f"[오류] 브라우저 실행 실패({exc.__class__.__name__}): {exc}")
        if not args.headless:
            log("       창을 못 여는 환경이면 --headless 를 붙여 다시 실행해 보세요.")
        return 1

    # 7) 결과 출력
    log("-" * 56)
    if uploaded:
        log(f"업로드 완료: {', '.join(uploaded)}")
    if skipped:
        log(f"이미 있어 건너뜀: {', '.join(skipped)}")
    if failed:
        log(f"확인 필요(제출 예정에서 안 보임): {', '.join(failed)}")
    log(f"[결과] 새로 업로드 {len(uploaded)}개 · 건너뜀 {len(skipped)}개 · 확인필요 {len(failed)}개")

    print("\n" + "=" * 62)
    if failed:
        print(" ⚠️ 완료(일부 확인 필요) — 디자인허브 '제출 예정' 업로드를 시도했어요.")
    elif uploaded:
        print(" ✅ 완료 — 디자인허브 '제출 예정'에 PNG 파일을 올렸어요.")
    elif skipped:
        print(" ✅ 완료 — 올릴 파일은 모두 이미 '제출 예정'에 있어요. (새로 올린 파일 없음)")
    else:
        print(" 완료 — 처리할 파일이 없었어요.")
    if uploaded:
        print(f"   · 새로 올린 파일: {', '.join(uploaded)}")
    if skipped:
        print(f"   · 이미 있던 파일(건너뜀): {', '.join(skipped)}")
    if failed:
        print(f"   · 확인이 필요한 파일: {', '.join(failed)}")
    print("   · 다음 단계: '제출 예정'에서 요소명·키워드·프리미엄(유료)·'생성형 AI로 만든 콘텐츠' 체크 후")
    print("     심사 제출을 이어가면 됩니다. (피클 서버에서 이어받거나 직접 확인해 주세요)")
    print("=" * 62)
    log("=" * 56)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

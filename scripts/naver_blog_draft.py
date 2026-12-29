#!/usr/bin/env python3
# ============================================================
#  naver_blog_draft.py  ―  네이버 블로그 '임시저장' 자동 작성 (절대 발행하지 않음)
#
#  하는 일
#   1) GitHub(daily-link)의 naver-blog/draft.json 을 받아 title·body·tags·images 를 읽습니다.
#   2) 이미지들을 downloads_cache/ 에 내려받습니다.
#   3) 전용 로그인 세션(~/.home_auto_profile)으로 네이버 블로그 글쓰기 화면에 접속해
#      제목·본문을 입력하고, 이미지·태그를 붙인 뒤, 상단 '저장'(임시저장) 버튼만 눌러 저장합니다.
#   4) '임시저장이 완료되었습니다' 안내를 확인하고 종료합니다.
#
#  ※ '발행' 버튼은 절대 누르지 않습니다. (버튼 이름에 '발행' 이 있으면 클릭하지 않도록 막아 둠)
#  ※ '작성 중인 글이 있습니다' 팝업이 뜨면 '취소'(새 글)를 선택합니다.
#
#  실행
#    python3 naver_blog_draft.py                 # 창을 띄워서 실행 (권장)
#    python3 naver_blog_draft.py --headless      # 창 없이 실행
#    python3 naver_blog_draft.py --no-images     # 이미지 없이 본문만 저장
#    python3 naver_blog_draft.py --draft 다른경로.json
#    HOME_AUTO_CHANNEL=chrome python3 naver_blog_draft.py   # 맥에 깔린 크롬 사용
#
#  종료 코드: 0 정상 / 1 오류·확인 필요 / 2 세팅 필요 / 3 로그인 세션 만료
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
LOG_DIR = HERE / "logs"

RAW_BASE = "https://raw.githubusercontent.com/brianmcnife/daily-link/main/"
DRAFT_URL = RAW_BASE + "naver-blog/draft.json"
WRITE_URL = "https://blog.naver.com/PostWriteForm.naver?blogId=brianmcnife"

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) HomeAuto/1.0"
SELECT_ALL = "Meta+a" if sys.platform == "darwin" else "Control+a"
NEVER_PRESS = ("발행", "publish", "공개", "예약", "삭제", "delete")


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
# 원격 파일 읽기 (GitHub Fastly CDN 캐시 우회)
# ------------------------------------------------------------
GH_REPO = "brianmcnife/daily-link"
GH_BRANCH = "main"
GH_API_COMMIT_URL = f"https://api.github.com/repos/{GH_REPO}/commits/{GH_BRANCH}"
NO_CACHE_HEADERS = {"Cache-Control": "no-cache", "Pragma": "no-cache"}


def add_cache_buster(url: str, ts: float | None = None) -> str:
    """http(s) 주소에 ?t=<unix_ts> (이미 ?가 있으면 &t=) 꼬리표를 붙입니다.

    raw.githubusercontent.com 앞단(Fastly CDN)은 같은 주소를 몇 분씩 캐시해서,
    방금 바꾼 draft.json 대신 직전 초안이 내려와 임시저장이 중복되는 일이 있었어요.
    매번 다른 t 값을 붙이면 엣지 캐시를 비켜 가 원본에서 바로 받습니다.
    """
    if not url.startswith(("http://", "https://")):
        return url
    parts = urllib.parse.urlsplit(url)
    params = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True) if k != "t"]
    params.append(("t", str(int(time.time() if ts is None else ts))))
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(params), parts.fragment)
    )


def pin_url_to_commit(url: str, sha: str | None) -> str:
    """raw.githubusercontent.com/.../daily-link/main/... 의 main 을 커밋 해시로 바꿉니다.

    커밋 해시가 박힌 주소는 내용이 바뀌지 않으므로 CDN 이 옛 초안을 돌려줄 수 없어요.
    """
    if not sha or not url.startswith(RAW_BASE):
        return url
    return f"https://raw.githubusercontent.com/{GH_REPO}/{sha}/" + url[len(RAW_BASE):]


def resolve_head_sha(timeout: int = 10) -> str:
    """GitHub API 로 main 브랜치의 현재 HEAD 커밋 해시(40자리)를 읽습니다. 실패하면 ''."""
    request = urllib.request.Request(
        add_cache_buster(GH_API_COMMIT_URL),
        headers={"User-Agent": UA, "Accept": "application/vnd.github.sha", **NO_CACHE_HEADERS},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            sha = response.read().decode("utf-8", "replace").strip().lower()
    except Exception:  # noqa: BLE001
        return ""
    return sha if re.fullmatch(r"[0-9a-f]{40}", sha) else ""


def fetch_bytes(url: str, timeout: int = 30, cache_bust: bool = True) -> bytes:
    target = add_cache_buster(url) if cache_bust else url
    request = urllib.request.Request(
        target,
        headers={"User-Agent": UA, **NO_CACHE_HEADERS},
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


def load_draft(source: str, sha: str | None = None) -> tuple[dict, str]:
    """draft.json 을 읽어 (딕셔너리, 기준 주소) 를 돌려줍니다.

    인터넷 주소면 CDN 캐시를 피해 받습니다: 커밋 해시(sha)가 있으면 주소의 main 을
    그 해시로 고정하고, 항상 t=<unix_ts> 꼬리표와 no-cache 헤더를 붙입니다.
    sha=None 이면 여기서 HEAD 해시를 직접 조회하고, '' 이면 조회하지 않습니다.
    """
    if source.startswith(("http://", "https://")):
        if sha is None and source.startswith(RAW_BASE):
            sha = resolve_head_sha()
        target = pin_url_to_commit(source, sha) if sha else source
        raw = fetch_bytes(target).decode("utf-8-sig", "replace")
        return json.loads(raw), target
    path = pathlib.Path(source).expanduser()
    return json.loads(path.read_text(encoding="utf-8-sig")), path.as_uri()


def normalize_images(raw_images, draft_url: str) -> list[dict]:
    """images 항목을 [{'name','url'}] 로 정리합니다. 문자열/딕셔너리 모두 허용."""
    if not raw_images:
        return []
    if isinstance(raw_images, str):
        raw_images = [raw_images]
    base_dir = draft_url.rsplit("/", 1)[0] + "/"
    items: list[dict] = []
    seen: set[str] = set()
    for entry in raw_images:
        name = ""
        url = ""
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
        if name in seen:
            continue
        seen.add(name)
        items.append({"name": name, "url": url})
    return items


# ------------------------------------------------------------
# 브라우저 옵션 · 공통 헬퍼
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


def naver_login_expired(page) -> bool:
    url = (page.url or "").lower()
    if "nid.naver.com" in url or "nidlogin" in url:
        return True
    try:
        if page.locator("#id, #pw, input[name='id'], input[name='pw']").first.is_visible():
            return True
    except Exception:
        pass
    return False


def find_editor_frame(context, timeout_s: float = 30.0):
    """SmartEditor ONE 이 들어 있는 프레임을 찾습니다 (iframe#mainFrame 유무 모두 대응)."""
    end = time.time() + timeout_s
    while time.time() < end:
        for pg in list(context.pages):
            try:
                frames = pg.frames
            except Exception:
                continue
            for fr in frames:
                try:
                    if fr.locator(".se-title-text").count() > 0:
                        return fr, pg
                    if fr.locator(".se-text-paragraph").count() > 0:
                        return fr, pg
                except Exception:
                    continue
                try:
                    if fr.locator('.se-title-text, .se-text-paragraph').count() > 0:
                        return fr, pg
                except Exception:
                    continue
        try:
            context.pages[0].wait_for_timeout(700)
        except Exception:
            time.sleep(0.7)
    return None, None


# ------------------------------------------------------------
# '작성 중인 글이 있습니다' 팝업 → '취소'(새 글)
# ------------------------------------------------------------
def dismiss_resume_popup(roots, page, log, tries: int = 5) -> bool:
    """'작성 중인 글' 팝업이 보이면 '취소'(새 글) 버튼을 누릅니다."""
    for _ in range(tries):
        for root in roots:
            try:
                loc = root.get_by_text(re.compile(r"작성\s*중인\s*글"))
                visible = False
                for i in range(min(loc.count(), 4)):
                    if loc.nth(i).is_visible():
                        visible = True
                        break
            except Exception:
                visible = False
            if not visible:
                continue
            log("[팝업] '작성 중인 글이 있습니다' 감지 → '취소'(새 글) 선택")
            for pattern in (r"^\s*취소\s*$", r"새\s*글", r"새로\s*작성", r"불러오지\s*않"):
                for role in ("button", "link"):
                    try:
                        btn = root.get_by_role(role, name=re.compile(pattern))
                        for i in range(min(btn.count(), 4)):
                            el = btn.nth(i)
                            if el.is_visible():
                                el.click(timeout=5000)
                                log(f"[팝업] '{pattern}' 클릭")
                                page.wait_for_timeout(1000)
                                return True
                    except Exception:
                        continue
            # 버튼을 못 찾으면 Esc 로 닫기
            try:
                page.keyboard.press("Escape")
                log("[팝업] Esc 로 닫기 시도")
                page.wait_for_timeout(700)
                return True
            except Exception:
                pass
        page.wait_for_timeout(700)
    return False


# ------------------------------------------------------------
# 제목 · 본문 입력
# ------------------------------------------------------------
def fill_title(frame, page, title: str, log) -> None:
    target = None
    for selector in (
        ".se-title-text",
        ".se-document-title [contenteditable='true']",
        "[data-placeholder='제목']",
    ):
        try:
            loc = frame.locator(selector)
            for i in range(min(loc.count(), 5)):
                el = loc.nth(i)
                if el.is_visible():
                    target = el
                    break
        except Exception:
            pass
        if target is not None:
            break
    if target is None:
        for getter in (
            lambda: frame.get_by_placeholder(re.compile("제목")),
            lambda: frame.get_by_text("제목", exact=True),
        ):
            try:
                loc = getter()
                for i in range(min(loc.count(), 5)):
                    el = loc.nth(i)
                    if el.is_visible():
                        target = el
                        break
            except Exception:
                pass
            if target is not None:
                break
    if target is None:
        raise RuntimeError("제목 입력란을 찾지 못했어요")

    target.click()
    page.wait_for_timeout(350)
    page.keyboard.press(SELECT_ALL)
    page.keyboard.press("Backspace")
    page.wait_for_timeout(150)
    page.keyboard.type(title, delay=8)
    page.wait_for_timeout(400)
    log(f"[제목] 입력 완료 ({len(title)}자)")


def _is_inside_title(el) -> bool:
    """요소가 스마트에디터 제목 영역(.se-documentTitle / .se-title-text 등) 안에 있는지 확인합니다."""
    try:
        return bool(
            el.evaluate(
                "node => !!node.closest('.se-documentTitle, .se-title-text, .se-document-title, [class*=\"documentTitle\"]')"
            )
        )
    except Exception:
        return False


def fill_body(frame, page, body: str, log) -> None:
    target = None
    # 1) 스마트에디터 ONE 본문 컴포넌트(.se-component.se-text) 안의 문단을 우선 찾습니다.
    for selector in (
        ".se-component.se-text .se-text-paragraph",
        ".se-section-text .se-text-paragraph",
        ".se-text-paragraph",
    ):
        try:
            loc = frame.locator(selector)
            for i in range(min(loc.count(), 15)):
                el = loc.nth(i)
                if el.is_visible() and not _is_inside_title(el):
                    target = el
                    break
        except Exception:
            pass
        if target is not None:
            break
    if target is None:
        try:
            loc = frame.locator('[contenteditable="true"]')
            for i in range(min(loc.count(), 15)):
                el = loc.nth(i)
                if el.is_visible() and not _is_inside_title(el):
                    cls = (el.get_attribute("class") or "")
                    if "title" not in cls.lower():
                        target = el
                        break
        except Exception:
            pass
    if target is None:
        raise RuntimeError("본문 입력란을 찾지 못했어요")

    target.click()
    page.wait_for_timeout(400)
    # 빈 새 글에 바로 입력하도록 제목이 날아가지 않게 전체 선택(Meta+a) 없이 커서만 둡니다.
    page.wait_for_timeout(150)

    lines = body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    while lines and not lines[-1].strip():
        lines.pop()
    total = sum(len(line) for line in lines)
    done = 0
    next_mark = 800
    for idx, line in enumerate(lines):
        if line:
            page.keyboard.type(line, delay=0)
            done += len(line)
            if done >= next_mark:
                log(f"  [본문] {done}/{total}자 입력 중...")
                next_mark += 800
        if idx < len(lines) - 1:
            page.keyboard.press("Enter")
    page.wait_for_timeout(500)
    log(f"[본문] 입력 완료 ({total}자, {len(lines)}줄)")


# ------------------------------------------------------------
# 태그 (입력란을 찾으면 추가, 못 찾으면 건너뜀)
# ------------------------------------------------------------
def find_tag_input(roots):
    for root in roots:
        for getter in (
            lambda r=root: r.get_by_placeholder(re.compile(r"태그")),
            lambda r=root: r.locator("input[placeholder*='태그']"),
            lambda r=root: r.locator("input.se-tag-input, .se-tag-area input, [class*='tag'] input[type='text']"),
        ):
            try:
                loc = getter()
                for i in range(min(loc.count(), 6)):
                    el = loc.nth(i)
                    if el.is_visible():
                        return el
            except Exception:
                continue
    return None


def add_tags(roots, page, tags: list[str], log) -> int:
    if not tags:
        return 0
    tag_input = find_tag_input(roots)
    if tag_input is None:
        log("[태그] 태그 입력란을 찾지 못해 건너뜁니다 (임시저장은 계속).")
        return 0
    added = 0
    for raw in tags:
        tag = str(raw).strip().lstrip("#").strip()
        if not tag:
            continue
        try:
            tag_input.click()
            page.wait_for_timeout(150)
            page.keyboard.type(tag, delay=5)
            page.keyboard.press("Enter")
            page.wait_for_timeout(280)
            added += 1
        except Exception as exc:  # noqa: BLE001
            log(f"[태그] '{tag}' 입력 실패 ({exc.__class__.__name__})")
    log(f"[태그] {added}/{len(tags)}개 입력")
    return added


# ------------------------------------------------------------
# 이미지 첨부 (실패해도 본문 저장은 계속)
# ------------------------------------------------------------
EDITOR_IMAGE_SELECTORS = (
    "img.se-image-resource",
    ".se-component.se-image img",
    ".se-component img",
    "article img",
)
LAYOUT_OPTION_RE = re.compile(r"^\s*개별\s*사진\s*$")
LAYOUT_LABEL_RE = re.compile(r"개별\s*사진")
# '업로드 실패' 안내 문구 후보. 본문 글(body 전체)에서는 찾지 않고,
# 아래 ERROR_UI_SELECTORS 의 팝업·토스트·알림·이미지 자리표시자(.se-state-error) 안에서만 확인합니다.
# (본문에 '지원하지 않아' 같은 표현이 있어도 실패로 오인하지 않기 위함)
UPLOAD_ERROR_RE = re.compile(
    r"업로드\s*(에\s*)?실패"
    r"|업로드하지\s*못했"
    r"|업로드할\s*수\s*없"
    r"|파일\s*전송\s*오류"
    r"|전송하지\s*못했"
    r"|전송\s*(에\s*)?실패"
    r"|용량\s*초과"
    r"|지원하지\s*않는\s*(파일|이미지|형식|확장자)"
    r"|알\s*수\s*없는\s*파일"
    r"|잘못된\s*(파일|형식)"
    r"|(이미지|사진|파일).{0,20}오류가\s*발생"
    r"|오류가\s*발생.{0,20}(업로드|전송|다시\s*시도)"
)
ERROR_UI_SELECTORS = (
    ".se-state-error-text",
    ".se-state-error",
    ".se-popup",
    ".se-modal",
    ".se-dialog",
    ".se-toast",
    ".se-snackbar",
    ".se-alert",
    "[role='alert']",
    "[role='alertdialog']",
    "[role='dialog']",
    "[aria-modal='true']",
)
UPLOAD_BUSY_RE = re.compile(r"전송\s*중|업로드\s*(준비\s*)?중|업로드하고\s*있|uploading", re.I)
IMAGE_UPLOAD_TIMEOUT = 90.0
IMAGE_UPLOAD_POLL_MS = 800
LAYOUT_MODAL_WAIT = 5.0


def count_editor_images(frame) -> int:
    counts = []
    for selector in EDITOR_IMAGE_SELECTORS:
        try:
            counts.append(frame.locator(selector).count())
        except Exception:
            pass
    return max(counts) if counts else 0


def upload_in_progress(frame) -> bool:
    """에디터 안 이미지 자리표시자(.se-state-error-text)가 '전송중...'을 보이는지.

    본문 글 전체(body)를 읽지 않아, 글에 '업로드 중' 같은 표현이 있어도 영향받지 않습니다.
    """
    for selector in (".se-state-error-text", ".se-state-error"):
        try:
            loc = frame.locator(selector)
            total = min(loc.count(), 20)
        except Exception:
            continue
        for i in range(total):
            el = loc.nth(i)
            try:
                if not el.is_visible():
                    continue
                text = el.inner_text(timeout=1000) or ""
            except Exception:
                continue
            if UPLOAD_BUSY_RE.search(text):
                return True
    return False


def find_upload_error(roots) -> str:
    """팝업·토스트·알림·이미지 자리표시자에 업로드 실패 안내가 보이면 그 문구를 반환합니다.

    에디터 프레임의 body 글 전체를 검사하면 본문에 '지원하지 않아' 같은 표현이 들어 있을 때
    업로드 실패로 잘못 판단하므로, 안내 UI 요소만 봅니다.
    """
    for root in roots:
        for selector in ERROR_UI_SELECTORS:
            try:
                loc = root.locator(selector)
                total = min(loc.count(), 8)
            except Exception:
                continue
            for i in range(total):
                el = loc.nth(i)
                try:
                    if not el.is_visible():
                        continue
                    text = el.inner_text(timeout=1500) or ""
                except Exception:
                    continue
                match = UPLOAD_ERROR_RE.search(text)
                if match:
                    return match.group(0).strip()
    return ""


def _layout_option_finders(root):
    """'사진 첨부 방식' 모달에서 '개별사진' 선택지를 찾는 후보들."""
    return (
        lambda: root.get_by_text(LAYOUT_OPTION_RE).first,
        lambda: root.locator(".se-image-type-label").filter(has_text=LAYOUT_LABEL_RE).first,
    )


def layout_modal_visible(roots) -> bool:
    for root in roots:
        for finder in _layout_option_finders(root):
            try:
                opt = finder()
                if opt.count() > 0 and opt.is_visible():
                    return True
            except Exception:
                continue
    return False


def click_photo_layout_option(roots) -> bool:
    """'사진 첨부 방식' 모달의 '개별사진'을 누릅니다. 보이는 선택지를 눌렀으면 True."""
    for root in roots:
        for finder in _layout_option_finders(root):
            try:
                opt = finder()
                if opt.count() > 0 and opt.is_visible():
                    opt.click(timeout=3000)
                    return True
            except Exception:
                continue
    return False


def wait_layout_modal_closed(roots, page, timeout_s: float = LAYOUT_MODAL_WAIT) -> bool:
    """'개별사진'을 누른 뒤 모달이 사라질 때까지 기다립니다."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if not layout_modal_visible(roots):
            return True
        page.wait_for_timeout(300)
    return not layout_modal_visible(roots)


def upload_images(roots, frame, page, image_paths: list[pathlib.Path], log) -> bool:
    if not image_paths:
        return True
    button = None
    for root in roots:
        for role in ("button", "link"):
            for pattern in (r"사진\s*추가", r"^\s*사진\s*$"):
                try:
                    loc = root.get_by_role(role, name=re.compile(pattern))
                    for i in range(min(loc.count(), 5)):
                        el = loc.nth(i)
                        if el.is_visible():
                            button = el
                            break
                except Exception:
                    pass
                if button is not None:
                    break
            if button is not None:
                break
        if button is not None:
            break
    if button is None:
        log("[이미지] '사진 추가' 버튼을 찾지 못해 본문만 저장합니다.")
        return False

    baseline = count_editor_images(frame)
    target = baseline + len(image_paths)

    # 1) 파일 선택창 열기. 보통은 '사진 추가' 클릭 직후 파일 선택창이 뜨고, 파일을 고른 뒤에
    #    '사진 첨부 방식'(개별사진/콜라주/슬라이드) 모달이 뜹니다. 화면에 따라 모달이 먼저 뜨고
    #    '개별사진'을 눌러야 파일 선택창이 열리기도 해서 그 경우도 함께 처리합니다.
    chooser = None
    chooser_error = None
    layout_done = False
    try:
        with page.expect_file_chooser(timeout=5000) as fc_info:
            button.click(timeout=5000)
        chooser = fc_info.value
    except Exception as exc:  # noqa: BLE001
        chooser_error = exc
        for root in roots:
            try:
                opt = root.get_by_text(LAYOUT_OPTION_RE).first
                if opt.count() > 0 and opt.is_visible():
                    with page.expect_file_chooser(timeout=8000) as fc_info:
                        opt.click(timeout=3000)
                    chooser = fc_info.value
                    layout_done = True
                    log("[이미지] '사진 첨부 방식' → '개별사진' 선택")
                    break
            except Exception:
                continue
    if chooser is None:
        name = chooser_error.__class__.__name__ if chooser_error is not None else "TimeoutError"
        log(f"[이미지] 파일 선택창 첨부 실패 ({name}) → 본문만 저장 후 안내합니다.")
        return False

    try:
        chooser.set_files([str(p) for p in image_paths])
        log(f"[이미지] 파일 선택창으로 {len(image_paths)}장 첨부 시작")
    except Exception as exc:  # noqa: BLE001
        log(f"[이미지] 파일 선택창 첨부 실패 ({exc.__class__.__name__}) → 본문만 저장 후 안내합니다.")
        return False

    # 2) '사진 첨부 방식' 모달이 뜨면 '개별사진' 선택 → 모달이 닫히고 에디터의
    #    이미지(.se-image-resource) 수가 늘어날 때까지 기다립니다.
    #    본문 글 텍스트(body 전체)는 진행/실패 판단에 쓰지 않습니다.
    end = time.time() + IMAGE_UPLOAD_TIMEOUT
    uploaded = False
    while time.time() < end:
        if not layout_done and len(image_paths) >= 2:
            if click_photo_layout_option(roots):
                layout_done = True
                log("[이미지] '사진 첨부 방식' → '개별사진' 선택")
                if not wait_layout_modal_closed(roots, page):
                    layout_done = False  # 모달이 안 닫혔으면 다음 루프에서 다시 시도
                continue
        error = find_upload_error(roots)
        if error:
            log(f"[이미지] 업로드 실패 안내가 보여요 ({error[:60]}) → 본문만 저장 후 안내합니다.")
            break
        busy = upload_in_progress(frame)
        if count_editor_images(frame) >= target and not busy:
            uploaded = True
            break
        page.wait_for_timeout(IMAGE_UPLOAD_POLL_MS)

    # 사진 라이브러리 팝업이 떠 있으면 Esc 로 닫기
    try:
        page.keyboard.press("Escape")
        page.wait_for_timeout(400)
    except Exception:
        pass
    if uploaded:
        log(f"[이미지] {len(image_paths)}장 첨부 확인")
    else:
        log("[이미지] 첨부 완료를 확인하지 못했습니다 → 본문은 계속 저장합니다.")
    return uploaded


# ------------------------------------------------------------
# 저장 (임시저장) — '발행' 금지
# ------------------------------------------------------------
SAVE_LABEL_RE = re.compile(r"^\s*(?:임시\s*저장|저장(?:\s*하기)?)(?:\s*\d+)?\s*$")
SAVE_FAST_SELECTORS = (
    "[data-click-area='tpb.save']",
    "button[class*='save_btn']",
    "button:has-text('저장')",
    "[role='button']:has-text('저장')",
    "a:has-text('저장')",
)
SAVE_FALLBACK_LIMIT = 120


def _normalize_label(label: str) -> str:
    return re.sub(r"\s+", " ", (label or "").strip())


def _label_is_safe(label: str) -> bool:
    low = (label or "").lower()
    return not any(bad in low for bad in NEVER_PRESS)


def _is_save_label(label: str) -> bool:
    """'저장', '저장 0', '저장 1', '저장하기', '임시저장', '임시 저장' 만 저장 버튼으로 인정합니다."""
    label = _normalize_label(label)
    if not label or not _label_is_safe(label):
        return False
    return bool(SAVE_LABEL_RE.match(label))


def _read_element_labels(el) -> list[str]:
    """요소의 화면 글자(inner_text)와 aria-label 을 정리해 돌려줍니다."""
    raw_labels: list[str] = []
    try:
        raw_labels.append(el.inner_text(timeout=1500) or "")
    except TypeError:
        try:
            raw_labels.append(el.inner_text() or "")
        except Exception:
            pass
    except Exception:
        pass
    try:
        raw_labels.append(el.get_attribute("aria-label") or "")
    except Exception:
        pass
    labels: list[str] = []
    for raw in raw_labels:
        normalized = _normalize_label(str(raw))
        if normalized and normalized not in labels:
            labels.append(normalized)
    return labels


def _save_label_of(el) -> str:
    """'저장' 계열 버튼이면 누를 라벨을 돌려주고, 아니면 빈 문자열.

    화면 글자·aria-label 중 하나라도 발행·공개·예약·삭제 같은 단어가 있으면
    절대 누르지 않습니다.
    """
    labels = _read_element_labels(el)
    if not labels:
        return ""
    if any(not _label_is_safe(label) for label in labels):
        return ""
    for label in labels:
        if _is_save_label(label):
            return label
    return ""


def _click_save_element(el, log) -> str:
    try:
        if not el.is_visible():
            return ""
    except Exception:
        return ""
    label = _save_label_of(el)
    if not label:
        return ""
    try:
        el.scroll_into_view_if_needed(timeout=1500)
    except Exception:
        pass
    try:
        el.click(timeout=5000)
    except Exception:
        return ""
    log(f"[저장] '{label}' 버튼 클릭 (발행 아님)")
    return label


def click_save(roots, page, log) -> str:
    """상단 '저장'(임시저장) 버튼만 누릅니다. '발행' 은 절대 누르지 않습니다.

    1) 저장 버튼용 지정 선택자를 먼저 찾습니다. (CDP 연결에서도 왕복이 적어 빠름)
    2) 못 찾으면 button 전체를 제한된 개수만 훑습니다. (안전망)
    3) 마지막으로 role=button 의 이름이 '저장' 계열인 요소를 찾습니다.
    """
    for root in roots:
        for selector in SAVE_FAST_SELECTORS:
            try:
                loc = root.locator(selector)
                total = min(loc.count(), 8)
            except Exception:
                continue
            for i in range(total):
                try:
                    el = loc.nth(i)
                except Exception:
                    continue
                label = _click_save_element(el, log)
                if label:
                    return label
    for root in roots:
        try:
            buttons = root.locator("button")
            total = min(buttons.count(), SAVE_FALLBACK_LIMIT)
        except Exception:
            continue
        for i in range(total):
            try:
                btn = buttons.nth(i)
            except Exception:
                continue
            label = _click_save_element(btn, log)
            if label:
                return label
    # role 기반 마지막 시도
    for root in roots:
        try:
            loc = root.get_by_role("button", name=SAVE_LABEL_RE)
            total = min(loc.count(), 8)
        except Exception:
            continue
        for i in range(total):
            try:
                el = loc.nth(i)
            except Exception:
                continue
            label = _click_save_element(el, log)
            if label:
                return label
    return ""


def maybe_choose_temp_save_menu(roots, log) -> bool:
    """'저장' 클릭 뒤 펼쳐지는 메뉴에 '임시저장' 항목이 있으면 그것을 누릅니다."""
    for root in roots:
        try:
            loc = root.get_by_text(re.compile(r"^\s*임시\s*저장\s*$"))
            for i in range(min(loc.count(), 5)):
                el = loc.nth(i)
                if el.is_visible():
                    label = re.sub(r"\s+", " ", (el.inner_text() or "").strip())
                    if not label or not _label_is_safe(label):
                        continue
                    el.click(timeout=5000)
                    log("[저장] 펼쳐진 메뉴의 '임시저장' 항목 클릭")
                    return True
        except Exception:
            continue
    return False


def wait_saved(roots, page, log, timeout: float = 25.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        for root in roots:
            try:
                text = root.locator("body").inner_text(timeout=3000)
            except Exception:
                continue
            if re.search(r"임시\s*저장이?\s*완료|저장이?\s*완료되었습니다|임시\s*저장\s*완료", text):
                log("[저장] '임시저장이 완료되었습니다' 안내 확인!")
                return True
        page.wait_for_timeout(800)
    return False


# ------------------------------------------------------------
# 실행
# ------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(description="네이버 블로그에 초안을 임시저장합니다 (발행 안 함).")
    parser.add_argument("--draft", default=DRAFT_URL, help="draft.json 주소 또는 로컬 파일 경로")
    parser.add_argument("--headless", action="store_true", help="창 없이 실행")
    parser.add_argument("--no-images", action="store_true", help="이미지 첨부 건너뛰기")
    args = parser.parse_args()

    today = dt.date.today().isoformat()
    log = make_logger(LOG_DIR / f"{today}.log")
    log("=" * 56)
    log(f"네이버 블로그 임시저장 시작 (headless={args.headless})")
    log(f"[초안] {args.draft}")

    # 1) draft.json 받기 — GitHub Fastly CDN 캐시를 비켜 갑니다.
    #    커밋 해시로 주소를 고정하고 + t=<unix_ts> 꼬리표 + no-cache 헤더.
    remote_draft = str(args.draft).startswith(RAW_BASE)
    sha = resolve_head_sha() if remote_draft else ""
    if sha:
        log(f"[초안] GitHub main 최신 커밋 {sha[:7]} 기준으로 받아요 (캐시 우회)")
    elif remote_draft:
        log("[초안] 커밋 해시 조회 실패 → t= 꼬리표만 붙여 캐시를 피해 받아요")
    try:
        draft, draft_url = load_draft(args.draft, sha=sha)
    except Exception as exc:  # noqa: BLE001
        log(f"[중단] draft.json 을 불러오지 못했어요 ({exc.__class__.__name__}): {exc}")
        return 1

    title = str(draft.get("title") or "").strip()
    body = str(draft.get("body") or "")
    raw_tags = draft.get("tags") or []
    if isinstance(raw_tags, str):
        raw_tags = raw_tags.replace("#", " ").split(",")
    tags = [str(t).strip() for t in raw_tags if str(t).strip()]
    images = normalize_images(draft.get("images"), draft_url)
    if not title or not body.strip():
        log("[중단] draft.json 에 title 또는 body 가 비어 있어요.")
        return 1
    log(f"[초안] 제목: {title[:80]}")
    updated_at = str(draft.get("updated_at") or "").strip()
    if updated_at:
        log(f"[초안] updated_at: {updated_at}")
    log(f"[초안] 본문 {len(body)}자 · 태그 {len(tags)}개 · 이미지 {len(images)}개")

    # 2) 이미지 내려받기
    image_paths: list[pathlib.Path] = []
    if images and not args.no_images:
        for im in images:
            dest = CACHE_DIR / im["name"]
            try:
                # 상대 주소 → 기준 주소는 이미 커밋 해시로 고정돼 있고, draft.json 에
                # 절대 주소로 적힌 이미지도 같은 커밋 해시로 고정해 옛 이미지를 막습니다.
                url = pin_url_to_commit(im["url"], sha)
                size = download_to(url, dest)
                image_paths.append(dest)
                log(f"[내려받기] {im['name']} ({size / 1024:.0f} KB)")
            except Exception as exc:  # noqa: BLE001
                log(f"[내려받기 실패] {im['name']} — {exc.__class__.__name__}: {exc}")
    elif args.no_images:
        log("[이미지] --no-images 옵션으로 이미지 첨부를 건너뜁니다.")

    if not PROFILE_DIR.exists():
        log(f"[중단] 로그인 프로필이 없어요({PROFILE_DIR}). 먼저 'python3 login_once.py' 를 실행해 주세요.")
        return 1

    saved = False
    images_ok = False
    tags_added = 0
    try:
        with sync_playwright() as p:
            context = open_context(
                p,
                headless=args.headless,
                args=["--start-maximized"] if not args.headless else [],
                accept_downloads=True,
                log=log,
            )
            context.set_default_timeout(20_000)
            page = context.pages[0] if context.pages else context.new_page()

            # 자바스크립트 알림창(confirm 등) 처리 — '작성 중' 팝업은 취소(새 글)
            def _on_dialog(dialog):
                msg = (dialog.message or "").strip()
                log(f"[알림창] {msg[:120]}")
                try:
                    if ("작성 중" in msg) or ("이어서" in msg) or ("임시저장" in msg and "불러" in msg):
                        dialog.dismiss()
                        log("[알림창] '취소'(새 글) 선택")
                    else:
                        dialog.accept()
                except Exception:
                    pass

            page.on("dialog", _on_dialog)
            try:
                context.on("page", lambda new_page: new_page.on("dialog", _on_dialog))
            except Exception:
                pass

            # 3) 글쓰기 화면 접속
            try:
                page.goto(WRITE_URL, wait_until="domcontentloaded", timeout=30_000)
            except Exception as exc:  # noqa: BLE001
                log(f"[오류] 네이버 블로그 접속 실패 ({exc.__class__.__name__}): {exc}")
                try:
                    context.close()
                except Exception:
                    pass
                return 1
            page.wait_for_timeout(3000)

            if naver_login_expired(page):
                log("[로그인 만료] 네이버 로그인이 풀렸어요.")
                log("  → 터미널에서 'python3 login_once.py' 를 실행해 네이버에 다시 로그인해 주세요.")
                log("  → 그다음 'python3 naver_blog_draft.py' 를 다시 실행하면 됩니다.")
                try:
                    context.close()
                except Exception:
                    pass
                return 3

            log(f"[접속] {page.url[:100]}")

            # 혹시 모를 '작성 중' 팝업을 먼저 한 번 확인 (페이지·프레임 전체)
            pre_roots = []
            for pg in context.pages:
                pre_roots.append(pg)
                try:
                    pre_roots.extend(pg.frames)
                except Exception:
                    pass
            dismiss_resume_popup(pre_roots, page, log, tries=2)

            # 4) 에디터 프레임 찾기 (iframe#mainFrame 유무 모두 대응)
            frame, editor_page = find_editor_frame(context, 30)
            if frame is None:
                for pg in context.pages:
                    if naver_login_expired(pg):
                        log("[로그인 만료] 네이버 로그인이 풀렸어요. 'python3 login_once.py' 로 다시 로그인해 주세요.")
                        try:
                            context.close()
                        except Exception:
                            pass
                        return 3
                log("[중단] 에디터 화면(.se-title-text / .se-text-paragraph)을 찾지 못했어요.")
                log("       블로그 화면이 바뀌었거나 페이지가 늦게 열렸을 수 있어요. 창이 떠 있으면 확인해 주세요.")
                try:
                    context.close()
                except Exception:
                    pass
                return 1

            page = editor_page
            roots = [frame, page]
            log(f"[에디터] 편집 프레임 발견 (url={page.url[:80]})")

            # 5) '작성 중인 글이 있습니다' 팝업 → 취소(새 글)
            dismiss_resume_popup(roots, page, log, tries=4)

            # 6) 제목 · 본문
            try:
                fill_title(frame, page, title, log)
            except Exception as exc:  # noqa: BLE001
                log(f"[오류] 제목 입력 실패 ({exc.__class__.__name__}): {exc}")
                try:
                    context.close()
                except Exception:
                    pass
                return 1
            try:
                fill_body(frame, page, body, log)
            except Exception as exc:  # noqa: BLE001
                log(f"[오류] 본문 입력 실패 ({exc.__class__.__name__}): {exc}")
                try:
                    context.close()
                except Exception:
                    pass
                return 1

            # 7) 태그 · 이미지 (실패해도 저장은 계속)
            try:
                tags_added = add_tags(roots, page, tags, log)
            except Exception as exc:  # noqa: BLE001
                log(f"[태그] 입력 중 예외 ({exc.__class__.__name__}) → 건너뜀")
            if image_paths:
                try:
                    images_ok = upload_images(roots, frame, page, image_paths, log)
                except Exception as exc:  # noqa: BLE001
                    images_ok = False
                    log(f"[이미지] 첨부 중 예외 ({exc.__class__.__name__}) → 본문만 저장")
            else:
                images_ok = True

            # 8) 저장(임시저장) — 발행 버튼 절대 금지
            label = click_save(roots, page, log)
            if not label:
                log("[오류] 상단 '저장' 버튼을 찾지 못했어요. (발행 버튼은 누르지 않았습니다)")
                try:
                    LOG_DIR.mkdir(parents=True, exist_ok=True)
                    shot_path = LOG_DIR / "blog-error-latest.png"
                    page.screenshot(path=str(shot_path))
                    log(f"[오류] 화면 캡처 저장: {shot_path}")
                except Exception as exc:  # noqa: BLE001
                    log(f"[오류] 화면 캡처 저장 실패 ({exc.__class__.__name__})")
                try:
                    context.close()
                except Exception:
                    pass
                return 1
            page.wait_for_timeout(1200)
            if not wait_saved(roots, page, log, timeout=3):
                # 일부 화면은 '저장' 클릭 후 메뉴에서 '임시저장' 항목을 골라야 합니다.
                if maybe_choose_temp_save_menu(roots, log):
                    page.wait_for_timeout(1000)
            saved = wait_saved(roots, page, log, timeout=20)

            if saved:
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

    # 9) 결과 출력
    log("-" * 56)
    print("\n" + "=" * 62)
    if saved:
        print(" ✅ 완료 — 네이버 블로그에 임시저장했어요. (발행하지 않았습니다)")
    else:
        print(" ⚠️ 확인 필요 — '저장' 버튼은 눌렀지만 '임시저장이 완료되었습니다' 안내를")
        print("    확인하지 못했어요. 네이버 블로그 → 글쓰기 → '임시저장된 글 보기'에서 확인해 주세요.")
    print(f"   · 제목: {title[:70]}")
    print(f"   · 본문: {len(body)}자 · 태그: {tags_added}/{len(tags)}개")
    if image_paths:
        if images_ok:
            print(f"   · 이미지: {len(image_paths)}장 첨부됨")
        else:
            print("   · 이미지: 첨부를 확인하지 못했어요 → 본문만 저장됨 (사진은 직접 추가해 주세요)")
    print("   · 확인: 네이버 블로그 → 글쓰기 → '임시저장된 글 보기'")
    print("   · 발행은 하지 않았습니다. 내용을 확인한 뒤 직접 발행해 주세요.")
    print("=" * 62)
    log("=" * 56)
    return 0 if saved else 1


if __name__ == "__main__":
    sys.exit(main())

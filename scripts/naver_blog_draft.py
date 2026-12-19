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

RAW_BASE = "https://raw.githubusercontent.com/brianmcnife/daily-link/main/"
DRAFT_URL = RAW_BASE + "naver-blog/draft.json"
WRITE_URL = "https://blog.naver.com/PostWriteForm.naver?blogId=brianmcnife"

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) HomeAuto/1.0"
SELECT_ALL = "Meta+a" if sys.platform == "darwin" else "Control+a"
NEVER_PRESS = ("발행", "publish")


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


def load_draft(source: str) -> tuple[dict, str]:
    """draft.json 을 읽어 (딕셔너리, 기준 주소) 를 돌려줍니다."""
    if source.startswith(("http://", "https://")):
        raw = fetch_bytes(source).decode("utf-8-sig", "replace")
        return json.loads(raw), source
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


def fill_body(frame, page, body: str, log) -> None:
    target = None
    try:
        loc = frame.locator(".se-text-paragraph")
        for i in range(min(loc.count(), 10)):
            el = loc.nth(i)
            if el.is_visible():
                target = el
                break
    except Exception:
        pass
    if target is None:
        try:
            loc = frame.locator('[contenteditable="true"]')
            for i in range(min(loc.count(), 10)):
                el = loc.nth(i)
                if el.is_visible():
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
    page.keyboard.press(SELECT_ALL)
    page.keyboard.press("Backspace")
    page.wait_for_timeout(200)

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
def count_editor_images(frame) -> int:
    counts = []
    for selector in ("article img", ".se-component img, .se-image-resource"):
        try:
            counts.append(frame.locator(selector).count())
        except Exception:
            pass
    return max(counts) if counts else 0


def frame_text(frame) -> str:
    try:
        return frame.locator("body").inner_text(timeout=3000)
    except Exception:
        return ""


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
    try:
        with page.expect_file_chooser(timeout=8000) as fc_info:
            button.click(timeout=5000)
        chooser = fc_info.value
        chooser.set_files([str(p) for p in image_paths])
        log(f"[이미지] 파일 선택창으로 {len(image_paths)}장 첨부 시작")
    except Exception as exc:  # noqa: BLE001
        log(f"[이미지] 파일 선택창 첨부 실패 ({exc.__class__.__name__}) → 본문만 저장 후 안내합니다.")
        return False

    end = time.time() + 90
    uploaded = False
    layout_clicked = False
    while time.time() < end:
        # 사진 2장 이상 첨부 시 뜨는 '사진 첨부 방식' 모달에서 '개별사진' 자동 선택
        if not layout_clicked and len(image_paths) >= 2:
            for root in roots:
                try:
                    opt = root.get_by_text(re.compile(r"^\s*개별\s*사진\s*$")).first
                    if opt.count() > 0 and opt.is_visible():
                        opt.click(timeout=3000)
                        layout_clicked = True
                        log("[이미지] '사진 첨부 방식' → '개별사진' 선택")
                        page.wait_for_timeout(800)
                        break
                except Exception:
                    pass
        text = frame_text(frame)
        busy = bool(re.search(r"전송\s*중|업로드\s*준비\s*중|업로드\s*중", text))
        failed = bool(re.search(r"업로드\s*실패|지원하지\s*않|오류가\s*발생", text))
        if failed:
            log("[이미지] 업로드 실패 안내가 보여요 → 본문만 저장 후 안내합니다.")
            break
        if count_editor_images(frame) >= baseline + len(image_paths) and not busy:
            uploaded = True
            break
        page.wait_for_timeout(1500)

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
def _label_is_safe(label: str) -> bool:
    low = label.lower()
    return not any(bad in low for bad in NEVER_PRESS)


def click_save(roots, page, log) -> str:
    """상단 '저장'(임시저장) 버튼만 누릅니다. '발행' 은 절대 누르지 않습니다."""
    for root in roots:
        try:
            buttons = root.locator("button")
            total = min(buttons.count(), 250)
        except Exception:
            continue
        for i in range(total):
            btn = buttons.nth(i)
            try:
                if not btn.is_visible():
                    continue
                raw = (btn.inner_text() or "").strip()
                if not raw:
                    raw = (btn.get_attribute("aria-label") or "").strip()
            except Exception:
                continue
            label = re.sub(r"\s+", " ", raw)
            if not label or not _label_is_safe(label):
                continue
            if label in ("저장", "임시저장", "저장하기", "임시 저장"):
                try:
                    btn.click(timeout=5000)
                    log(f"[저장] '{label}' 버튼 클릭 (발행 아님)")
                    return label
                except Exception:
                    continue
    # role 기반 마지막 시도
    for root in roots:
        try:
            loc = root.get_by_role("button", name=re.compile(r"^\s*저장\s*$"))
            for i in range(min(loc.count(), 4)):
                el = loc.nth(i)
                if not el.is_visible():
                    continue
                label = re.sub(r"\s+", " ", (el.inner_text() or "").strip())
                if label and _label_is_safe(label):
                    el.click(timeout=5000)
                    log(f"[저장] '{label}' 버튼 클릭 (발행 아님)")
                    return label
        except Exception:
            continue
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
    log = make_logger(HERE / "logs" / f"{today}.log")
    log("=" * 56)
    log(f"네이버 블로그 임시저장 시작 (headless={args.headless})")
    log(f"[초안] {args.draft}")

    # 1) draft.json 받기
    try:
        draft, draft_url = load_draft(args.draft)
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
    log(f"[초안] 본문 {len(body)}자 · 태그 {len(tags)}개 · 이미지 {len(images)}개")

    # 2) 이미지 내려받기
    image_paths: list[pathlib.Path] = []
    if images and not args.no_images:
        for im in images:
            dest = CACHE_DIR / im["name"]
            try:
                size = download_to(im["url"], dest)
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
            context = launch_context(
                p,
                headless=args.headless,
                args=["--start-maximized"] if not args.headless else [],
                accept_downloads=True,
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

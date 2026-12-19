#!/usr/bin/env python3
# ============================================================
#  login_once.py  ―  최초 1회만 실행하는 로그인 스크립트
#
#  하는 일
#   - 전용 프로필(~/.home_auto_profile)로 크롬 창을 엽니다.
#       · 맥에 구글 크롬이 깔려 있으면 진짜 구글 크롬(channel="chrome")으로 엽니다.
#       · 크롬이 없으면 playwright 번들 크로미움으로 엽니다.
#       · HOME_AUTO_CHANNEL=... 로 채널을 직접 정할 수도 있습니다.
#   - 네이버 / 티스토리 / 미리캔버스 디자인허브 로그인 화면을 탭으로 띄웁니다.
#   - 직접 로그인하신 뒤 터미널에서 Enter 를 누르면 로그인 상태(쿠키)를 그 프로필
#     폴더에 저장하고 창을 닫습니다. (창을 먼저 닫아도 그대로 저장됩니다)
#   - 네이버는 화면 주소뿐 아니라 실제 세션 쿠키(NID_AUT·NID_SES)로 확인해서,
#     탭이 이동 중이거나 창을 먼저 닫았어도 로그인이 저장됐는지 정확히 알려 줍니다.
#   - 로그인 직후 쿠키를 ~/.home_auto_cookies.json 에도 백업해 둡니다(세션 쿠키는 30일 만료로 고정).
#     다른 스크립트들은 launch_context 직후 이 백업에서 빠진 쿠키를 자동 복원합니다.
#   - 그 뒤로는 naver_click.py 가 이 세션을 그대로 씁니다 (재로그인 불필요).
#
#  실행
#    python3 login_once.py                # 세 사이트 모두
#    python3 login_once.py --naver-only   # 네이버만 (티스토리·디자인허브는 건너뜀)
# ============================================================
from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
import time

VENV_PY = pathlib.Path.home() / ".home_auto_venv" / "bin" / "python3"
PROFILE_DIR = pathlib.Path.home() / ".home_auto_profile"
COOKIES_BACKUP = pathlib.Path.home() / ".home_auto_cookies.json"
COOKIE_BACKUP_DAYS = 30
CHROME_APP = pathlib.Path("/Applications/Google Chrome.app")

# 자동화 티(주소창의 '자동화된 테스트 소프트웨어에서 제어하는 중' 배너,
# navigator.webdriver)를 없애 네이버가 로그인 세션을 봇으로 보고 끊지 않게 합니다.
STEALTH_ARGS = ["--disable-blink-features=AutomationControlled"]

# 로그인해 둘 사이트 (필요 없는 줄은 앞에 # 을 붙여 주석 처리해도 됩니다)
ALL_SITES: list[tuple[str, str]] = [
    ("네이버", "https://nid.naver.com/nidlogin.login"),
    ("티스토리", "https://www.tistory.com/auth/login"),
    ("미리캔버스 디자인허브", "https://designhub.miricanvas.com/ko/login"),
]

# 네이버 로그인 세션을 뜻하는 쿠키 (둘 다 있어야 정상 로그인 상태)
NAVER_SESSION_COOKIES = ("NID_AUT", "NID_SES")

# 로그인이 안 된 상태를 알아보는 힌트(주소에 이 글자가 남아 있으면 로그인 화면)
LOGIN_HINTS = ("nidlogin", "nid.naver.com", "/login", "signin", "sign-in", "sign_in", "/auth")


def _reexec_with_venv() -> None:
    """playwright 는 setup_mac.sh 가 만든 전용 환경에만 있어요.
    일반 python3 로 실행해도 그 환경으로 스스로 갈아타서 똑같이 동작합니다.

    macOS 의 venv python3 는 심볼릭 링크라 .resolve() 가 /usr/bin/python3 로 풀리는
    경우가 있어서, sys.prefix 와 실행 파일 경로(abs)로 직접 비교합니다."""
    try:
        import playwright  # noqa: F401
        return
    except Exception:
        pass
    venv_root = str(VENV_PY.parent.parent)
    same_venv = (sys.prefix == venv_root) or (os.path.abspath(sys.executable) == str(VENV_PY))
    if VENV_PY.exists() and not same_venv:
        os.execv(str(VENV_PY), [str(VENV_PY), os.path.abspath(__file__), *sys.argv[1:]])
    print(
        "[중단] 먼저 setup_mac.sh 를 한 번 실행해 주세요.\n"
        "        bash setup_mac.sh",
        file=sys.stderr,
    )
    sys.exit(2)


_reexec_with_venv()

from playwright.sync_api import sync_playwright  # noqa: E402


# ------------------------------------------------------------
# 브라우저 옵션 (진짜 크롬 우선 · 자동화 티 제거)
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


def launch_context(p, *, headless: bool, args: list[str] | None = None, **extra):
    """launch_persistent_context 실행.

    크롬 채널로 열지 못하면(설치 위치가 다르거나 실행이 막힌 경우) 번들 크로미움으로
    한 번 더 시도해서, 어느 쪽이든 창이 떠 있게 합니다.
    """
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
            return p.chromium.launch_persistent_context(channel=channel, **options)
        except Exception as exc:  # noqa: BLE001
            print(
                f"[브라우저] '{channel}' 채널을 열지 못했어요({exc.__class__.__name__}) "
                "→ 번들 크로미움으로 다시 시도합니다.",
                file=sys.stderr,
            )
    return p.chromium.launch_persistent_context(**options)


# ------------------------------------------------------------
# 로그인 상태 확인 (주소 + 쿠키)
# ------------------------------------------------------------
def _looks_logged_out(url: str) -> bool:
    low = (url or "").lower()
    return any(hint in low for hint in LOGIN_HINTS)


def _context_alive(context) -> bool:
    """브라우저 창이 아직 열려 있는지."""
    try:
        _ = context.pages
        return True
    except Exception:  # noqa: BLE001
        return False


def _cookie_rows(context) -> list[dict]:
    """지금 열려 있는 브라우저의 쿠키 (창이 닫혔으면 빈 목록)."""
    try:
        return context.cookies()
    except Exception:  # noqa: BLE001
        return []


# ------------------------------------------------------------
# 쿠키 백업 (세션 쿠키 포함 → 만료 30일로 고정해 저장)
# ------------------------------------------------------------
def _cookie_expires(cookie: dict) -> float:
    try:
        return float(cookie.get("expires", -1))
    except (TypeError, ValueError):
        return -1.0


def save_cookies_backup(context=None, cookies=None, path=None) -> int:
    """브라우저 쿠키를 ~/.home_auto_cookies.json 에 백업합니다.

    · expires 가 없거나 None, 0 이하인 세션 쿠키는 지금부터 30일 뒤 만료로 고정해
      브라우저를 다시 열어도 남아 있게 합니다.
    · 파일은 0o600 권한으로, 임시 파일에 쓴 뒤 한 번에 바꿔 씁니다.
    반환: 저장한 쿠키 개수
    """
    target = pathlib.Path(path) if path is not None else COOKIES_BACKUP
    if cookies is None:
        cookies = _cookie_rows(context)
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
    except OSError as exc:
        print(f"[쿠키 백업] 파일을 쓰지 못했어요 ({exc.__class__.__name__}): {exc}", file=sys.stderr)
        return 0
    return len(saved)


def _is_naver_domain(domain: str) -> bool:
    """naver.com 또는 그 하위 도메인인지 (notnaver.com 같은 건 제외)."""
    low = str(domain or "").lstrip(".").lower()
    return low == "naver.com" or low.endswith(".naver.com")


def naver_session_cookies(cookies) -> list[str]:
    """쿠키 목록에서 네이버 세션 쿠키(NID_AUT·NID_SES) 이름만 뽑습니다."""
    found: list[str] = []
    for cookie in cookies or []:
        name = str(cookie.get("name") or "")
        value = str(cookie.get("value") or "")
        if name in NAVER_SESSION_COOKIES and _is_naver_domain(cookie.get("domain")) and value:
            if name not in found:
                found.append(name)
    return found


def saved_profile_cookies(p) -> list[dict]:
    """창이 먼저 닫혀 라이브 쿠키를 못 읽을 때, 저장된 프로필을 잠깐 열어 쿠키를 확인합니다."""
    for _ in range(3):
        try:
            ctx = launch_context(p, headless=True)
        except Exception:  # noqa: BLE001
            time.sleep(1.5)
            continue
        try:
            return ctx.cookies()
        except Exception:  # noqa: BLE001
            return []
        finally:
            try:
                ctx.close()
            except Exception:  # noqa: BLE001
                pass
    return []


def _site_status(name: str, page, naver_cookies: list[str]) -> tuple[bool | None, str]:
    """(로그인 여부, 설명). 여부가 None 이면 확인하지 못한 것입니다."""
    url = ""
    title = ""
    try:
        url = page.url or ""
        title = page.title()
    except Exception:  # noqa: BLE001
        url, title = "", ""

    if name == "네이버":
        have = len(naver_cookies)
        if have >= len(NAVER_SESSION_COOKIES):
            return True, "로그인 저장됨 — 쿠키 NID_AUT·NID_SES 확인"
        if have:
            missing = [c for c in NAVER_SESSION_COOKIES if c not in naver_cookies]
            return False, (
                f"쿠키가 일부만 있어요 ({', '.join(naver_cookies)} 만 있음 · "
                f"{', '.join(missing)} 없음) — 로그인을 끝까지 마치고 다시 실행해 주세요"
            )
        if not url:
            return None, "창이 먼저 닫혀 네이버 쿠키를 확인하지 못했어요 — 한 번 더 실행해 주세요"
        return False, f"네이버 로그인 쿠키(NID_AUT·NID_SES)가 없어요 — 화면: {url[:70]}"

    # 티스토리·디자인허브는 화면 주소로 판단합니다.
    if not url:
        return None, "창이 먼저 닫혀 확인하지 못했어요 — 한 번 더 실행해 주세요"
    if _looks_logged_out(url):
        return False, f"아직 로그인 화면으로 보여요 → {url[:80]}"
    return True, f"로그인된 것으로 보여요 ({title[:40]})"


# ------------------------------------------------------------
# Enter 대기 (창이 닫히면 바로 멈춤)
# ------------------------------------------------------------
def wait_for_finish(context) -> str:
    """터미널 Enter 를 기다립니다. 브라우저 창이 먼저 닫히면 바로 돌아옵니다.

    반환: 'enter' | 'eof' | 'closed'
    """
    try:
        import select
    except Exception:  # noqa: BLE001
        select = None  # type: ignore[assignment]

    while True:
        if not _context_alive(context):
            return "closed"
        if select is None or sys.stdin is None:
            try:
                input()
                return "enter"
            except (EOFError, KeyboardInterrupt):
                return "eof"
        try:
            ready, _, _ = select.select([sys.stdin], [], [], 2.0)
        except (OSError, ValueError):
            return "eof"
        except KeyboardInterrupt:
            return "eof"
        if ready:
            try:
                line = sys.stdin.readline()
            except KeyboardInterrupt:
                return "eof"
            return "enter" if line else "eof"


# ------------------------------------------------------------
# 실행
# ------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="처음 한 번 로그인해서 세션을 저장합니다.")
    parser.add_argument(
        "--naver-only",
        action="store_true",
        help="네이버만 로그인합니다 (티스토리·미리캔버스 디자인허브는 건너뜀)",
    )
    args = parser.parse_args(argv)

    sites = [s for s in ALL_SITES if s[0] == "네이버"] if args.naver_only else list(ALL_SITES)
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)

    print("=" * 62)
    print(" 최초 1회 로그인")
    print("=" * 62)
    print(f" 크롬 창이 곧 열립니다. 아래 {len(sites)}개 사이트에 각각 로그인해 주세요.")
    print("  · '로그인 상태 유지'(자동 로그인)를 꼭 체크해 주세요. 그래야 세션이 오래갑니다.")
    print("  · 이미 로그인되어 있으면 그대로 두면 됩니다.")
    print("  · 비밀번호를 저장하겠냐고 물으면 [저장]을 눌러 주세요.")
    print("  · 2단계 인증(문자·앱)이 있으면 그때 화면에서 처리하시면 됩니다.")
    print("")

    with sync_playwright() as p:
        try:
            context = launch_context(
                p,
                headless=False,
                args=["--start-maximized"],
                accept_downloads=True,
            )
        except Exception as exc:  # noqa: BLE001
            print(f"[중단] 브라우저를 열지 못했어요 ({exc.__class__.__name__}): {exc}")
            print("       다른 자동화 스크립트가 같은 프로필을 쓰고 있으면 모두 닫고 다시 실행해 주세요.")
            return 1

        opened: list[tuple[str, object]] = []
        for idx, (name, url) in enumerate(sites):
            if idx == 0 and context.pages:
                page = context.pages[0]
            else:
                page = context.new_page()
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=30_000)
                print(f"  열었어요: {name}  ({url})")
            except Exception as exc:  # noqa: BLE001
                print(f"  페이지를 열지 못했어요: {name} ({exc.__class__.__name__})")
            try:
                page.bring_to_front()
            except Exception:  # noqa: BLE001
                pass
            opened.append((name, page))

        print("")
        print("-" * 62)
        print(" 로그인을 모두 마치셨으면, 이 터미널 창을 클릭하고 Enter 를 누르세요.")
        print(" (창을 먼저 닫아도 저장된 로그인 상태를 확인합니다.)")
        print("-" * 62)
        print(" 준비되면 Enter > ", end="", flush=True)
        outcome = wait_for_finish(context)
        print("")
        if outcome == "closed":
            print(" (브라우저 창이 닫혀서 기다리기를 멈췄어요. 저장된 로그인 상태를 확인합니다.)")
        elif outcome == "eof":
            print(" (Enter 입력 없이 종료 요청을 받아 저장을 진행합니다)")

        cookies = _cookie_rows(context)
        window_closed = outcome == "closed" or not _context_alive(context)
        backed_up = 0
        if not window_closed and cookies:
            try:
                backed_up = save_cookies_backup(context, cookies=cookies)
            except Exception as exc:  # noqa: BLE001
                print(f"[쿠키 백업] 저장 실패 ({exc.__class__.__name__}): {exc}")
        if window_closed and not cookies:
            try:
                cookies = saved_profile_cookies(p)
            except Exception:  # noqa: BLE001
                cookies = []
            if cookies:
                try:
                    backed_up = save_cookies_backup(cookies=cookies)
                except Exception as exc:  # noqa: BLE001
                    print(f"[쿠키 백업] 저장 실패 ({exc.__class__.__name__}): {exc}")
        if cookies and not backed_up:
            # 창이 닫혀 라이브 컨텍스트에서 못 읽었거나, 위 저장이 실패한 경우
            try:
                backed_up = save_cookies_backup(cookies=cookies)
            except Exception as exc:  # noqa: BLE001
                print(f"[쿠키 백업] 저장 실패 ({exc.__class__.__name__}): {exc}")
        naver_cookies = naver_session_cookies(cookies)

        print("")
        print(" 로그인 상태 점검:")
        logged_in = 0
        unknown = 0
        for name, page in opened:
            ok, detail = _site_status(name, page, naver_cookies)
            if ok is True:
                logged_in += 1
                print(f"  ✓  {name}: {detail}")
            elif ok is None:
                unknown += 1
                print(f"  ?  {name}: {detail}")
            else:
                print(f"  ⚠️  {name}: {detail}")

        if backed_up:
            has_aut = any(
                str(c.get("name") or "") == "NID_AUT"
                and _is_naver_domain(c.get("domain"))
                and str(c.get("value") or "")
                for c in cookies
                if isinstance(c, dict)
            )
            print(
                f"[쿠키 백업] ~/.home_auto_cookies.json 에 {backed_up}개 저장됨 "
                f"(네이버 NID_AUT {'포함' if has_aut else '미포함'})"
            )
        else:
            print("[쿠키 백업] 저장할 쿠키가 없어 건너뜀")

        try:
            context.close()
        except Exception:  # noqa: BLE001
            pass

    print("")
    print(f" 저장 위치: {PROFILE_DIR}")
    print(f" 로그인 확인된 사이트: {logged_in}/{len(sites)}" + (f" · 확인 못함 {unknown}" if unknown else ""))
    if logged_in < len(sites):
        print(" ! 로그인 화면이 남아 있는 사이트가 있으면 이 스크립트를 한 번 더 실행해 주세요.")
    print("")
    print(" 다음 단계:  python3 naver_click.py   (시험 실행)")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n중단했습니다. 창을 닫고 종료했어요.")
        sys.exit(130)

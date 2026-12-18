#!/usr/bin/env python3
# ============================================================
#  login_once.py  ―  최초 1회만 실행하는 로그인 스크립트
#
#  하는 일
#   - 전용 프로필(~/.home_auto_profile)로 크롬 창을 엽니다.
#   - 네이버 / 티스토리 / 미리캔버스 디자인허브 로그인 화면을 탭으로 띄웁니다.
#   - 직접 로그인하신 뒤 터미널에서 Enter 를 누르면
#     로그인 상태(쿠키)를 그 프로필 폴더에 저장하고 창을 닫습니다.
#   - 그 뒤로는 naver_click.py 가 이 세션을 그대로 씁니다 (재로그인 불필요).
#
#  실행:  python3 login_once.py
# ============================================================
from __future__ import annotations

import os
import pathlib
import sys

VENV_PY = pathlib.Path.home() / ".home_auto_venv" / "bin" / "python3"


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

PROFILE_DIR = pathlib.Path.home() / ".home_auto_profile"

# 로그인해 둘 사이트 (필요 없는 줄은 앞에 # 을 붙여 주석 처리해도 됩니다)
SITES: list[tuple[str, str]] = [
    ("네이버", "https://nid.naver.com/nidlogin.login"),
    ("티스토리", "https://www.tistory.com/auth/login"),
    ("미리캔버스 디자인허브", "https://designhub.miricanvas.com/ko/login"),
]

# 로그인이 안 된 상태를 알아보는 힌트(주소에 이 글자가 남아 있으면 로그인 화면)
LOGIN_HINTS = ("nidlogin", "nid.naver.com", "/login", "signin", "sign-in", "sign_in", "/auth")


def _browser_kwargs() -> dict:
    """HOME_AUTO_CHANNEL=chrome 을 지정하면 맥에 깔린 구글 크롬을 대신 씁니다."""
    channel = os.environ.get("HOME_AUTO_CHANNEL", "").strip()
    return {"channel": channel} if channel else {}


def _looks_logged_out(url: str) -> bool:
    low = (url or "").lower()
    return any(hint in low for hint in LOGIN_HINTS)


def main() -> int:
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)

    print("=" * 62)
    print(" 최초 1회 로그인")
    print("=" * 62)
    print(" 크롬 창이 곧 열립니다. 세 사이트에 각각 로그인해 주세요.")
    print("  · 이미 로그인되어 있으면 그대로 두면 됩니다.")
    print("  · 비밀번호를 저장하겠냐고 물으면 [저장]을 눌러 주세요.")
    print("  · 2단계 인증(문자·앱)이 있으면 그때 화면에서 처리하시면 됩니다.")
    print("")

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE_DIR),
            headless=False,
            viewport=None,
            args=["--start-maximized"],
            locale="ko-KR",
            timezone_id="Asia/Seoul",
            accept_downloads=True,
            **_browser_kwargs(),
        )

        opened: list[tuple[str, object]] = []
        for idx, (name, url) in enumerate(SITES):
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
        print(" (창을 닫지 말고 Enter 로 마무리해야 로그인 정보가 저장됩니다.)")
        print("-" * 62)
        try:
            input(" 준비되면 Enter > ")
        except (EOFError, KeyboardInterrupt):
            print("\n (Enter 입력 없이 종료 요청을 받아 저장을 진행합니다)")

        print("")
        print(" 로그인 상태 점검:")
        logged_in = 0
        for name, page in opened:
            url = ""
            title = ""
            try:
                url = page.url or ""
                title = page.title()
            except Exception:  # noqa: BLE001
                pass
            if _looks_logged_out(url):
                print(f"  ⚠️  {name}: 아직 로그인 화면으로 보여요 → {url[:80]}")
            else:
                logged_in += 1
                print(f"  ✓  {name}: 로그인된 것으로 보여요  ({title[:40]})")

        try:
            context.close()
        except Exception:  # noqa: BLE001
            pass

    print("")
    print(f" 저장 위치: {PROFILE_DIR}")
    print(f" 로그인 확인된 사이트: {logged_in}/{len(SITES)}")
    if logged_in < len(SITES):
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

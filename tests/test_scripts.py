#!/usr/bin/env python3
"""스크립트의 순수 함수·옵션 조립 부분을 화면(브라우저) 없이 시험합니다.

    python3 -m unittest discover -s tests -v

playwright 가 설치되지 않은 환경에서도 돌도록, import 전에 가짜 playwright 모듈을 넣습니다.
(스크립트들은 import 할 때 playwright 가 없으면 전용 venv 로 갈아타려 하므로)
"""
from __future__ import annotations

import datetime as dt
import importlib
import io
import json
import os
import pathlib
import sqlite3
import stat
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

SCRIPTS_DIR = pathlib.Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def _stub_playwright() -> None:
    if "playwright" in sys.modules:
        return
    package = types.ModuleType("playwright")
    sync_api = types.ModuleType("playwright.sync_api")
    sync_api.sync_playwright = lambda: None  # type: ignore[attr-defined]
    package.sync_api = sync_api  # type: ignore[attr-defined]
    sys.modules["playwright"] = package
    sys.modules["playwright.sync_api"] = sync_api


def load(name: str):
    _stub_playwright()
    return importlib.import_module(name)


login_once = load("login_once")
naver_click = load("naver_click")
adpost_check = load("adpost_check")
naver_blog_draft = load("naver_blog_draft")
designhub_upload = load("designhub_upload")
card_sms_check = load("card_sms_check")
telegram_bot = load("telegram_bot")

STEALTH_FLAG = "--disable-blink-features=AutomationControlled"


class FakeChromium:
    """launch_persistent_context 흉내. channel 이 fail_channels 에 있으면 예외."""

    def __init__(self, fail_channels=()):
        self.fail_channels = set(fail_channels)
        self.calls: list[dict] = []

    def launch_persistent_context(self, **kwargs):
        self.calls.append(kwargs)
        if kwargs.get("channel") in self.fail_channels:
            raise RuntimeError("channel launch failed")
        return {"context": True, "kwargs": kwargs}


class FakePlaywright:
    def __init__(self, fail_channels=()):
        self.chromium = FakeChromium(fail_channels)


class BrowserKwargsTest(unittest.TestCase):
    def test_chrome_used_when_installed_on_mac(self):
        for module in (login_once, naver_click, adpost_check, naver_blog_draft, designhub_upload):
            with self.subTest(module=module.__name__):
                with mock.patch.dict(os.environ, {"HOME_AUTO_CHANNEL": ""}), \
                        mock.patch.object(sys, "platform", "darwin"), \
                        mock.patch.object(module, "CHROME_APP", pathlib.Path("/Applications/Google Chrome.app")), \
                        mock.patch.object(pathlib.Path, "exists", return_value=True):
                    kwargs = module._browser_kwargs()
                    self.assertEqual(kwargs["channel"], "chrome")
                    self.assertEqual(kwargs["ignore_default_args"], ["--enable-automation"])
                    self.assertIn(STEALTH_FLAG, kwargs["args"])

    def test_env_channel_wins(self):
        for module in (login_once, naver_click, adpost_check, naver_blog_draft, designhub_upload):
            with self.subTest(module=module.__name__):
                with mock.patch.dict(os.environ, {"HOME_AUTO_CHANNEL": "msedge"}):
                    self.assertEqual(module._browser_kwargs()["channel"], "msedge")

    def test_bundled_chromium_when_no_chrome(self):
        for module in (login_once, naver_click, adpost_check, naver_blog_draft, designhub_upload):
            with self.subTest(module=module.__name__):
                with mock.patch.dict(os.environ, {"HOME_AUTO_CHANNEL": ""}), \
                        mock.patch.object(module, "CHROME_APP", pathlib.Path("/nope/Chrome.app")):
                    kwargs = module._browser_kwargs()
                    self.assertNotIn("channel", kwargs)
                    self.assertIn(STEALTH_FLAG, kwargs["args"])

    def test_not_mac_never_uses_chrome(self):
        for module in (login_once, naver_click, adpost_check, naver_blog_draft, designhub_upload):
            with self.subTest(module=module.__name__):
                with mock.patch.dict(os.environ, {"HOME_AUTO_CHANNEL": ""}), \
                        mock.patch.object(sys, "platform", "linux"), \
                        mock.patch.object(pathlib.Path, "exists", return_value=True):
                    self.assertNotIn("channel", module._browser_kwargs())

    def test_extra_args_kept_and_stealth_added(self):
        with mock.patch.dict(os.environ, {"HOME_AUTO_CHANNEL": "chrome"}):
            args = login_once._browser_kwargs(["--start-maximized"])["args"]
        self.assertEqual(args[0], "--start-maximized")
        self.assertIn(STEALTH_FLAG, args)
        self.assertEqual(len(args), 2)


class LaunchFallbackTest(unittest.TestCase):
    def test_fallback_to_bundled_when_channel_fails(self):
        for module in (login_once, naver_click, adpost_check, naver_blog_draft, designhub_upload):
            with self.subTest(module=module.__name__):
                fake = FakePlaywright(fail_channels={"chrome"})
                with mock.patch.dict(os.environ, {"HOME_AUTO_CHANNEL": "chrome"}):
                    result = module.launch_context(fake, headless=True, args=["--x"])
                self.assertTrue(result["context"])
                self.assertEqual(len(fake.chromium.calls), 2)
                self.assertEqual(fake.chromium.calls[0]["channel"], "chrome")
                self.assertNotIn("channel", fake.chromium.calls[1])
                used = fake.chromium.calls[1]
                self.assertIn("--x", used["args"])
                self.assertIn(STEALTH_FLAG, used["args"])
                self.assertEqual(used["ignore_default_args"], ["--enable-automation"])

    def test_no_channel_means_single_launch(self):
        fake = FakePlaywright()
        with mock.patch.dict(os.environ, {"HOME_AUTO_CHANNEL": ""}), \
                mock.patch.object(login_once, "CHROME_APP", pathlib.Path("/nope")):
            login_once.launch_context(fake, headless=False, args=["--start-maximized"])
        self.assertEqual(len(fake.chromium.calls), 1)
        self.assertNotIn("channel", fake.chromium.calls[0])


class NaverCookieTest(unittest.TestCase):
    def test_both_session_cookies(self):
        cookies = [
            {"name": "NID_AUT", "domain": ".naver.com", "value": "a"},
            {"name": "NID_SES", "domain": ".naver.com", "value": "b"},
            {"name": "NID_JST", "domain": ".naver.com", "value": "c"},
        ]
        self.assertEqual(sorted(login_once.naver_session_cookies(cookies)), ["NID_AUT", "NID_SES"])

    def test_ignores_other_domain_and_empty_value(self):
        cookies = [
            {"name": "NID_AUT", "domain": ".naver.com", "value": ""},
            {"name": "NID_SES", "domain": ".example.com", "value": "b"},
            {"name": "NID_AUT", "domain": ".notnaver.com", "value": "c"},
        ]
        self.assertEqual(login_once.naver_session_cookies(cookies), [])

    def test_single_cookie(self):
        cookies = [{"name": "NID_AUT", "domain": "naver.com", "value": "a"}]
        self.assertEqual(login_once.naver_session_cookies(cookies), ["NID_AUT"])

    def test_empty(self):
        self.assertEqual(login_once.naver_session_cookies([]), [])
        self.assertEqual(login_once.naver_session_cookies(None), [])

    def test_no_duplicates(self):
        cookies = [
            {"name": "NID_AUT", "domain": ".naver.com", "value": "a"},
            {"name": "NID_AUT", "domain": ".nid.naver.com", "value": "a"},
        ]
        self.assertEqual(login_once.naver_session_cookies(cookies), ["NID_AUT"])


class LoginOnceStatusTest(unittest.TestCase):
    def test_naver_ok_with_cookies(self):
        page = mock.Mock()
        page.url = "https://www.naver.com/"
        page.title.return_value = "네이버"
        ok, detail = login_once._site_status("네이버", page, ["NID_AUT", "NID_SES"])
        self.assertTrue(ok)
        self.assertIn("NID_AUT", detail)

    def test_naver_partial_cookies_is_not_ok(self):
        page = mock.Mock()
        page.url = "https://nid.naver.com/nidlogin.login"
        page.title.return_value = "네이버 : 로그인"
        ok, detail = login_once._site_status("네이버", page, ["NID_AUT"])
        self.assertFalse(ok)
        self.assertIn("NID_SES", detail)

    def test_naver_url_alone_is_not_enough(self):
        page = mock.Mock()
        page.url = "https://www.naver.com/"
        page.title.return_value = "네이버"
        ok, _ = login_once._site_status("네이버", page, [])
        self.assertFalse(ok)

    def test_closed_window_is_unknown(self):
        page = mock.Mock()
        type(page).url = mock.PropertyMock(side_effect=RuntimeError("Target closed"))
        ok, detail = login_once._site_status("네이버", page, [])
        self.assertIsNone(ok)
        self.assertIn("닫혀", detail)

    def test_other_site_logged_in_by_url(self):
        page = mock.Mock()
        page.url = "https://www.tistory.com/"
        page.title.return_value = "티스토리"
        ok, _ = login_once._site_status("티스토리", page, [])
        self.assertTrue(ok)

    def test_other_site_login_screen(self):
        page = mock.Mock()
        page.url = "https://www.tistory.com/auth/login"
        page.title.return_value = "로그인"
        ok, detail = login_once._site_status("티스토리", page, [])
        self.assertFalse(ok)
        self.assertIn("auth/login", detail)

    def test_looks_logged_out(self):
        self.assertTrue(login_once._looks_logged_out("https://nid.naver.com/nidlogin.login"))
        self.assertTrue(login_once._looks_logged_out("https://designhub.miricanvas.com/ko/login"))
        self.assertFalse(login_once._looks_logged_out("https://www.naver.com/"))


class NaverClickTest(unittest.TestCase):
    def test_bridge_login_detected(self):
        url = "https://point.pay.naver.com/bridge/login?redirectUrl=https%3A%2F%2Fpoint.pay.naver.com%2F"
        self.assertTrue(naver_click.is_login_url(url))

    def test_plain_login_path_detected(self):
        self.assertTrue(naver_click.is_login_url("https://nid.naver.com/nidlogin.login"))
        self.assertTrue(naver_click.is_login_url("https://example.com/login?next=/x"))

    def test_normal_campaign_url_ok(self):
        self.assertFalse(naver_click.is_login_url("https://campaign2.naver.com/2026/12/pay"))
        self.assertFalse(naver_click.is_login_url("https://point.pay.naver.com/point/charge"))
        self.assertFalse(naver_click.is_login_url(""))

    def test_parse_urls(self):
        text = "\n".join(
            [
                "# 주석",
                "https://a.example/1",
                "- [링크](https://b.example/2)",
                "https://a.example/1",
                "",
            ]
        )
        self.assertEqual(naver_click.parse_urls(text), ["https://a.example/1", "https://b.example/2"])


class AdpostParseTest(unittest.TestCase):
    def test_parse_dashboard(self):
        raw = "\n".join(
            [
                "현재 잔액",
                "12,340원",
                "최근 지급액",
                "30,000원",
                "전환 가능 금액",
                "0원",
                "계정 상태",
                "정상",
                "등록미디어",
                "1개",
            ]
        )
        parsed = adpost_check.parse_dashboard(raw)
        self.assertEqual(parsed["현재 잔액"], "12,340원")
        self.assertEqual(parsed["계정 상태"], "정상")

    def test_parse_report_rows(self):
        raw = "\n".join(
            [
                "날짜 노출수 클릭수 CTR 수입예정액",
                "2026.12.01.(화) 1,200 12 1.0% 120",
                "2026.12.02.(수) 900 9 1.0% 90",
                "합계 2,100 21 1.0% 210",
            ]
        )
        parsed = adpost_check.parse_report(raw)
        self.assertEqual(len(parsed["rows"]), 2)
        self.assertEqual(parsed["rows"][0]["impressions"], 1200)
        self.assertEqual(parsed["total"]["revenue"], 210)


class FakeCookieContext:
    """context.cookies() / context.add_cookies() 만 흉내내는 가짜 컨텍스트."""

    def __init__(self, cookies=None):
        self._cookies = list(cookies or [])
        self.added_batches: list[list[dict]] = []

    def cookies(self):
        return list(self._cookies)

    def add_cookies(self, cookies):
        batch = list(cookies)
        self.added_batches.append(batch)
        self._cookies.extend(batch)

    @property
    def added(self):
        return [c for batch in self.added_batches for c in batch]


class FakeChromiumWithContext:
    def __init__(self, context, fail_channel=False):
        self.context = context
        self.fail_channel = fail_channel
        self.calls: list[dict] = []

    def launch_persistent_context(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail_channel and kwargs.get("channel"):
            raise RuntimeError("channel launch failed")
        return self.context


class FakePlaywrightWithContext:
    def __init__(self, context, fail_channel=False):
        self.chromium = FakeChromiumWithContext(context, fail_channel)


ALLOWED_COOKIE_KEYS = {"name", "value", "domain", "path", "expires", "httpOnly", "secure", "sameSite"}


class CookieBackupTest(unittest.TestCase):
    def _path(self, tmpdir: str) -> pathlib.Path:
        return pathlib.Path(tmpdir) / ".home_auto_cookies.json"

    def test_save_sets_expires_for_session_cookies(self):
        cookies = [
            {"name": "NID_AUT", "value": "a", "domain": ".naver.com", "path": "/", "expires": -1,
             "httpOnly": True, "secure": True, "sameSite": "None"},
            {"name": "NID_SES", "value": "b", "domain": ".naver.com", "path": "/", "expires": 0},
            {"name": "NID_JST", "value": "c", "domain": ".naver.com", "path": "/"},  # expires 없음
            {"name": "persistent", "value": "d", "domain": ".naver.com", "path": "/", "expires": 1999999999},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = self._path(tmp)
            ctx = FakeCookieContext(cookies)
            with mock.patch.object(login_once, "COOKIES_BACKUP", path):
                before = int(time.time())
                count = login_once.save_cookies_backup(ctx)
                after = int(time.time())
            self.assertEqual(count, 4)
            self.assertTrue(path.exists())
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual([p.name for p in path.parent.iterdir()], [path.name])  # 임시 파일 안 남음
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(len(saved), 4)
            by_name = {c["name"]: c for c in saved}
            for name in ("NID_AUT", "NID_SES", "NID_JST"):
                self.assertGreaterEqual(by_name[name]["expires"], before + 30 * 86400)
                self.assertLessEqual(by_name[name]["expires"], after + 30 * 86400)
            self.assertEqual(by_name["persistent"]["expires"], 1999999999)
            self.assertEqual(by_name["NID_AUT"]["sameSite"], "None")
            self.assertTrue(by_name["NID_AUT"]["httpOnly"])
            self.assertTrue(by_name["NID_AUT"]["secure"])
            self.assertEqual(by_name["NID_AUT"]["value"], "a")

    def test_save_empty_cookies_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._path(tmp)
            with mock.patch.object(login_once, "COOKIES_BACKUP", path):
                self.assertEqual(login_once.save_cookies_backup(FakeCookieContext([])), 0)
                self.assertEqual(login_once.save_cookies_backup(None), 0)
            self.assertFalse(path.exists())

    def test_save_accepts_explicit_cookies_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._path(tmp)
            with mock.patch.object(login_once, "COOKIES_BACKUP", path):
                count = login_once.save_cookies_backup(
                    None, cookies=[{"name": "NID_AUT", "value": "a", "domain": ".naver.com", "path": "/"}]
                )
            self.assertEqual(count, 1)
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved[0]["name"], "NID_AUT")
            self.assertGreater(saved[0]["expires"], int(time.time()) + 29 * 86400)

    def test_all_scripts_have_backup_helpers(self):
        for module in (login_once, naver_click, naver_blog_draft, adpost_check, designhub_upload):
            with self.subTest(module=module.__name__):
                self.assertTrue(callable(getattr(module, "save_cookies_backup", None)))
        for module in (naver_click, naver_blog_draft, adpost_check, designhub_upload):
            with self.subTest(module=module.__name__):
                self.assertTrue(callable(getattr(module, "restore_cookies_backup", None)))

    def test_each_script_saves_session_cookie_with_30_day_expiry(self):
        for module in (login_once, naver_click, naver_blog_draft, adpost_check, designhub_upload):
            with self.subTest(module=module.__name__):
                with tempfile.TemporaryDirectory() as tmp:
                    path = self._path(tmp)
                    ctx = FakeCookieContext([
                        {"name": "NID_AUT", "value": "a", "domain": ".naver.com", "path": "/", "expires": -1},
                    ])
                    with mock.patch.object(module, "COOKIES_BACKUP", path):
                        count = module.save_cookies_backup(ctx)
                    self.assertEqual(count, 1)
                    saved = json.loads(path.read_text(encoding="utf-8"))
                    self.assertGreater(saved[0]["expires"], int(time.time()) + 29 * 86400)

    def test_restore_missing_nid_cookies_and_skip_expired(self):
        now = int(time.time())
        backup = [
            {"name": "NID_AUT", "value": "aut", "domain": ".naver.com", "path": "/",
             "expires": now + 3600, "httpOnly": True, "secure": True, "sameSite": "Lax"},
            {"name": "NID_SES", "value": "ses", "domain": ".naver.com", "path": "/",
             "expires": now + 3600, "sameSite": "none"},
            {"name": "EXPIRED", "value": "x", "domain": ".naver.com", "path": "/", "expires": now - 10},
            {"name": "BADSITE", "value": "y", "domain": ".naver.com", "path": "/",
             "expires": now + 3600, "sameSite": "weird"},
        ]
        for module in (naver_click, naver_blog_draft, adpost_check, designhub_upload):
            with self.subTest(module=module.__name__):
                with tempfile.TemporaryDirectory() as tmp:
                    path = self._path(tmp)
                    path.write_text(json.dumps(backup), encoding="utf-8")
                    ctx = FakeCookieContext([
                        {"name": "other", "value": "o", "domain": ".naver.com", "path": "/"},
                    ])
                    added = module.restore_cookies_backup(ctx, path=path)
                    self.assertEqual(added, 3)
                    names = sorted(c["name"] for c in ctx.added)
                    self.assertEqual(names, ["BADSITE", "NID_AUT", "NID_SES"])
                    by_name = {c["name"]: c for c in ctx.added}
                    self.assertEqual(by_name["NID_AUT"]["value"], "aut")
                    self.assertEqual(by_name["NID_AUT"]["sameSite"], "Lax")
                    self.assertTrue(by_name["NID_AUT"]["httpOnly"])
                    self.assertTrue(by_name["NID_AUT"]["secure"])
                    self.assertEqual(by_name["NID_SES"]["sameSite"], "None")
                    self.assertNotIn("sameSite", by_name["BADSITE"])
                    for item in ctx.added:
                        self.assertTrue(set(item) <= ALLOWED_COOKIE_KEYS, item)
                    # 같은 백업으로 한 번 더 복원하면 이미 있는 쿠키라 0개
                    self.assertEqual(module.restore_cookies_backup(ctx, path=path), 0)

    def test_restore_only_adds_missing_when_one_cookie_present(self):
        now = int(time.time())
        backup = [
            {"name": "NID_AUT", "value": "aut", "domain": ".naver.com", "path": "/", "expires": now + 3600},
            {"name": "NID_SES", "value": "ses", "domain": ".naver.com", "path": "/", "expires": now + 3600},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = self._path(tmp)
            path.write_text(json.dumps(backup), encoding="utf-8")
            ctx = FakeCookieContext([
                {"name": "NID_AUT", "value": "live", "domain": ".naver.com", "path": "/", "expires": now + 100},
            ])
            added = naver_click.restore_cookies_backup(ctx, path=path)
            self.assertEqual(added, 1)
            self.assertEqual([c["name"] for c in ctx.added], ["NID_SES"])

    def test_restore_missing_or_broken_file_is_noop(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._path(tmp)
            ctx = FakeCookieContext([])
            self.assertEqual(naver_click.restore_cookies_backup(ctx, path=path), 0)
            path.write_text("{not json", encoding="utf-8")
            self.assertEqual(naver_click.restore_cookies_backup(ctx, path=path), 0)
            path.write_text(json.dumps({"not": "a list"}), encoding="utf-8")
            self.assertEqual(naver_click.restore_cookies_backup(ctx, path=path), 0)
            self.assertEqual(ctx.added, [])

    def test_restore_skips_all_expired(self):
        now = int(time.time())
        with tempfile.TemporaryDirectory() as tmp:
            path = self._path(tmp)
            path.write_text(json.dumps([
                {"name": "NID_AUT", "value": "a", "domain": ".naver.com", "path": "/", "expires": now - 1},
            ]), encoding="utf-8")
            ctx = FakeCookieContext([])
            self.assertEqual(naver_click.restore_cookies_backup(ctx, path=path), 0)
            self.assertEqual(ctx.added, [])

    def test_restore_missing_expires_cookie_is_added(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._path(tmp)
            path.write_text(json.dumps([
                {"name": "NID_SES", "value": "b", "domain": ".naver.com", "path": "/"},
            ]), encoding="utf-8")
            ctx = FakeCookieContext([])
            self.assertEqual(naver_click.restore_cookies_backup(ctx, path=path), 1)
            self.assertNotIn("expires", ctx.added[0])

    def test_launch_context_restores_backup_after_launch(self):
        now = int(time.time())
        backup = [
            {"name": "NID_AUT", "value": "aut", "domain": ".naver.com", "path": "/", "expires": now + 3600},
            {"name": "NID_SES", "value": "ses", "domain": ".naver.com", "path": "/", "expires": now + 3600},
        ]
        for module in (naver_click, naver_blog_draft, adpost_check, designhub_upload):
            with self.subTest(module=module.__name__):
                with tempfile.TemporaryDirectory() as tmp:
                    path = self._path(tmp)
                    path.write_text(json.dumps(backup), encoding="utf-8")
                    ctx = FakeCookieContext([])
                    fake = FakePlaywrightWithContext(ctx)
                    with mock.patch.object(module, "COOKIES_BACKUP", path), \
                            mock.patch.dict(os.environ, {"HOME_AUTO_CHANNEL": ""}), \
                            mock.patch.object(module, "CHROME_APP", pathlib.Path("/nope/Chrome.app")):
                        out = module.launch_context(fake, headless=True)
                    self.assertIs(out, ctx)
                    self.assertEqual(sorted(c["name"] for c in ctx.added), ["NID_AUT", "NID_SES"])

    def test_launch_context_restores_after_channel_fallback(self):
        now = int(time.time())
        backup = [
            {"name": "NID_AUT", "value": "aut", "domain": ".naver.com", "path": "/", "expires": now + 3600},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = self._path(tmp)
            path.write_text(json.dumps(backup), encoding="utf-8")
            ctx = FakeCookieContext([])
            fake = FakePlaywrightWithContext(ctx, fail_channel=True)
            with mock.patch.object(naver_click, "COOKIES_BACKUP", path), \
                    mock.patch.dict(os.environ, {"HOME_AUTO_CHANNEL": "chrome"}):
                out = naver_click.launch_context(fake, headless=True)
            self.assertIs(out, ctx)
            self.assertEqual(len(fake.chromium.calls), 2)
            self.assertEqual([c["name"] for c in ctx.added], ["NID_AUT"])

    def test_launch_context_without_backup_does_not_add(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._path(tmp)
            ctx = FakeCookieContext([])
            fake = FakePlaywrightWithContext(ctx)
            with mock.patch.object(naver_click, "COOKIES_BACKUP", path), \
                    mock.patch.dict(os.environ, {"HOME_AUTO_CHANNEL": ""}), \
                    mock.patch.object(naver_click, "CHROME_APP", pathlib.Path("/nope/Chrome.app")):
                naver_click.launch_context(fake, headless=True)
            self.assertEqual(ctx.added, [])


# ------------------------------------------------------------
# card_sms_check.py — 법인카드(6142) 문자 파싱
# ※ 공개 저장소에 실제 사용 내역이 들어가지 않도록 모든 예시는 가짜(테스트용) 값입니다.
# ------------------------------------------------------------
KST = card_sms_check.KST
SAMPLE_APPROVAL = (
    "[Web발신]\nMY COMPANY 6142 승인\n홍*동님\n12,300원 일시불\n테스트카페\n잔여한도4,987,700원"
)
SAMPLE_APPROVAL_2 = (
    "[Web발신]\nMY COMPANY 6142 승인\n홍*동님\n25,000원 일시불\n테스트식당\n잔여한도4,962,700원"
)
SAMPLE_CANCEL = (
    "[Web발신]\nMY COMPANY 6142 승인취소\n홍*동님\n12,300원 일시불\n테스트카페\n잔여한도4,975,000원"
)
SAMPLE_CANCEL_MINUS = (
    "[Web발신]\nMY COMPANY 6142 취소\n홍*동님\n-12,300원 일시불\n테스트카페\n잔여한도5,000,000원"
)
SAMPLE_OLD_CYCLE = (
    "[Web발신]\nMY COMPANY 6142 승인\n홍*동님\n99,000원 일시불\n지난주기매장\n잔여한도4,999,999원"
)


def make_attributed_body(text: str) -> bytes:
    """macOS Ventura+ chat.db 의 attributedBody(typedstream) 모양의 바이트를 만듭니다."""
    payload = text.encode("utf-8")
    length = len(payload)
    if length < 0x80:
        length_bytes = bytes([length])
    elif length < 0x10000:
        length_bytes = b"\x81" + length.to_bytes(2, "little")
    else:
        length_bytes = b"\x82" + length.to_bytes(4, "little")
    return (
        b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01@"
        b"\x84\x84\x84\x12NSAttributedString\x00"
        b"\x84\x84\x08NSObject\x00\x85\x92"
        b"\x84\x84\x84\x08NSString\x01\x94\x84\x01\x2b"
        + length_bytes
        + payload
        + b"\x86\x84\x02iI\x01\x05\x92\x84\x84\x84\x0cNSDictionary\x00"
    )


def apple_ns(when: dt.datetime) -> int:
    return int((when.timestamp() - card_sms_check.APPLE_EPOCH_OFFSET) * 1_000_000_000)


class ExtractMessageTextTest(unittest.TestCase):
    def test_plain_text_returned(self):
        self.assertEqual(
            card_sms_check.extract_message_text("  " + SAMPLE_APPROVAL + "  ", None),
            SAMPLE_APPROVAL,
        )

    def test_plain_text_wins_over_attributed_body(self):
        self.assertEqual(
            card_sms_check.extract_message_text("텍스트 우선", make_attributed_body(SAMPLE_APPROVAL)),
            "텍스트 우선",
        )

    def test_attributed_body_with_short_length(self):
        blob = make_attributed_body(SAMPLE_APPROVAL)
        self.assertLess(len(SAMPLE_APPROVAL.encode("utf-8")), 0x80)
        self.assertEqual(card_sms_check.extract_message_text(None, blob), SAMPLE_APPROVAL)

    def test_attributed_body_with_two_byte_length(self):
        long_text = SAMPLE_APPROVAL + " / " + "추가안내문구" * 20
        self.assertGreaterEqual(len(long_text.encode("utf-8")), 0x80)
        self.assertLess(len(long_text.encode("utf-8")), 0x10000)
        blob = make_attributed_body(long_text)
        self.assertEqual(card_sms_check.extract_message_text(None, blob), long_text)

    def test_attributed_body_without_typedstream_marker_falls_back(self):
        # 구조 표식 없이 본문 조각만 들어 있는 경우에도 읽을 수 있는 가장 긴 한국어 조각을 꺼냅니다.
        blob = b"\x04\x0bstreamtyped\x84\x84NSObject\x00" + SAMPLE_APPROVAL.encode("utf-8") + b"\x00\x01"
        self.assertEqual(card_sms_check.extract_message_text(None, blob), SAMPLE_APPROVAL)

    def test_empty_inputs(self):
        self.assertEqual(card_sms_check.extract_message_text(None, None), "")
        self.assertEqual(card_sms_check.extract_message_text("   ", b""), "")
        self.assertEqual(card_sms_check.extract_message_text(None, b"\x00\x01\x02"), "")


class ParseHyundai6142Test(unittest.TestCase):
    def test_approval(self):
        when = dt.datetime(2026, 12, 18, 12, 55, tzinfo=KST)
        tx = card_sms_check.parse_hyundai_6142_sms(SAMPLE_APPROVAL, when)
        self.assertIsNotNone(tx)
        self.assertEqual(tx["datetime"], when)
        self.assertEqual(tx["amount"], 12300)
        self.assertFalse(tx["is_cancel"])
        self.assertEqual(tx["merchant"], "테스트카페")
        self.assertEqual(tx["remaining_limit"], 4987700)

    def test_cancel_with_approved_cancel_header(self):
        tx = card_sms_check.parse_hyundai_6142_sms(SAMPLE_CANCEL)
        self.assertIsNotNone(tx)
        self.assertEqual(tx["amount"], 12300)
        self.assertTrue(tx["is_cancel"])
        self.assertEqual(tx["merchant"], "테스트카페")
        self.assertEqual(tx["remaining_limit"], 4975000)

    def test_cancel_with_negative_amount(self):
        tx = card_sms_check.parse_hyundai_6142_sms(SAMPLE_CANCEL_MINUS)
        self.assertIsNotNone(tx)
        self.assertEqual(tx["amount"], 12300)
        self.assertTrue(tx["is_cancel"])
        self.assertEqual(tx["merchant"], "테스트카페")
        self.assertEqual(tx["remaining_limit"], 5000000)

    def test_keyword_is_case_insensitive(self):
        text = SAMPLE_APPROVAL.replace("MY COMPANY 6142", "my company 6142")
        tx = card_sms_check.parse_hyundai_6142_sms(text)
        self.assertIsNotNone(tx)
        self.assertEqual(tx["amount"], 12300)
        self.assertIsNone(tx["datetime"])

    def test_other_message_returns_none(self):
        self.assertIsNone(card_sms_check.parse_hyundai_6142_sms("[Web발신] 택배 도착 안내 010-0000-0000"))
        self.assertIsNone(card_sms_check.parse_hyundai_6142_sms("MY COMPANY 6142 안내문"))
        self.assertIsNone(card_sms_check.parse_hyundai_6142_sms(""))

    def test_merchant_on_same_line(self):
        text = "[Web발신]\nMY COMPANY 6142 승인\n홍*동님\n7,000원 일시불 테스트분식\n잔여한도4,900,000원"
        tx = card_sms_check.parse_hyundai_6142_sms(text)
        self.assertIsNotNone(tx)
        self.assertEqual(tx["amount"], 7000)
        self.assertEqual(tx["merchant"], "테스트분식")
        self.assertEqual(tx["remaining_limit"], 4900000)


class CardSmsTimeAndCycleTest(unittest.TestCase):
    def test_apple_timestamp_nanoseconds_and_seconds(self):
        when = dt.datetime(2026, 12, 18, 12, 55, tzinfo=KST)
        seconds = (when - dt.datetime(2001, 1, 1, tzinfo=dt.timezone.utc)).total_seconds()
        self.assertEqual(card_sms_check.apple_ts_to_kst(int(seconds * 1_000_000_000)), when)
        self.assertEqual(card_sms_check.apple_ts_to_kst(int(seconds)), when)
        self.assertIsNone(card_sms_check.apple_ts_to_kst(None))
        self.assertIsNone(card_sms_check.apple_ts_to_kst(0))

    def test_cycle_bounds(self):
        self.assertEqual(
            card_sms_check.current_cycle_bounds(dt.date(2026, 12, 19)),
            (dt.date(2026, 12, 16), dt.date(2027, 1, 15)),
        )
        self.assertEqual(
            card_sms_check.current_cycle_bounds(dt.date(2026, 12, 16)),
            (dt.date(2026, 12, 16), dt.date(2027, 1, 15)),
        )
        self.assertEqual(
            card_sms_check.current_cycle_bounds(dt.date(2026, 12, 15)),
            (dt.date(2026, 11, 16), dt.date(2026, 12, 15)),
        )
        self.assertEqual(
            card_sms_check.current_cycle_bounds(dt.date(2027, 1, 5)),
            (dt.date(2026, 12, 16), dt.date(2027, 1, 15)),
        )
        self.assertEqual(
            card_sms_check.current_cycle_bounds(dt.date(2027, 1, 16)),
            (dt.date(2027, 1, 16), dt.date(2027, 2, 15)),
        )


class CardSmsEndToEndTest(unittest.TestCase):
    NOW = dt.datetime(2026, 12, 19, 10, 0, tzinfo=KST)

    def _make_db(self, tmpdir: str) -> pathlib.Path:
        db_path = pathlib.Path(tmpdir) / "chat.db"
        conn = sqlite3.connect(db_path)
        conn.execute(
            "CREATE TABLE message (text TEXT, attributedBody BLOB, date INTEGER, is_from_me INTEGER)"
        )
        rows = [
            # 이번 주기(12/16~01/15) 승인 2건 + 취소 1건
            (SAMPLE_APPROVAL, None, apple_ns(dt.datetime(2026, 12, 16, 6, 2, tzinfo=KST)), 0),
            (None, make_attributed_body(SAMPLE_APPROVAL_2),
             apple_ns(dt.datetime(2026, 12, 18, 12, 55, tzinfo=KST)), 0),
            (SAMPLE_CANCEL, None, apple_ns(dt.datetime(2026, 12, 19, 8, 30, tzinfo=KST)), 0),
            # 지난 주기(12/15) -> --cycle 에서는 제외
            (SAMPLE_OLD_CYCLE, None, apple_ns(dt.datetime(2026, 12, 15, 21, 59, tzinfo=KST)), 0),
            # 내가 보낸 문자 -> 제외
            ("MY COMPANY 6142 승인 친구에게 보낸 문자", None,
             apple_ns(dt.datetime(2026, 12, 17, 10, 0, tzinfo=KST)), 1),
            # 상관없는 문자 -> 제외
            ("[Web발신] 택배 도착 안내", None, apple_ns(dt.datetime(2026, 12, 17, 11, 0, tzinfo=KST)), 0),
        ]
        conn.executemany(
            "INSERT INTO message (text, attributedBody, date, is_from_me) VALUES (?, ?, ?, ?)",
            rows,
        )
        conn.commit()
        conn.close()
        return db_path

    def test_cycle_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = self._make_db(tmp)
            report = card_sms_check.build_report(db_path, cycle=True, now=self.NOW)
        self.assertIn("이번 주기 (16일~15일)", report)
        self.assertIn("12/16~01/15", report)
        self.assertIn("순수 사용액: 25,000원 (승인 2건 · 취소 1건)", report)
        self.assertIn("최신 잔여한도: 4,975,000원", report)
        self.assertIn("12/16 06:02 · 테스트카페 · 12,300원", report)
        self.assertIn("12/18 12:55 · 테스트식당 · 25,000원", report)
        self.assertIn("12/19 08:30 · 테스트카페 · -12,300원 (취소)", report)
        # 지난 주기 · 내가 보낸 · 상관없는 문자는 빠져야 함
        self.assertNotIn("지난주기매장", report)
        self.assertNotIn("99,000원", report)
        self.assertNotIn("친구에게", report)
        self.assertNotIn("택배", report)
        # 시간순 정렬
        self.assertLess(report.index("12/16 06:02"), report.index("12/18 12:55"))
        self.assertLess(report.index("12/18 12:55"), report.index("12/19 08:30"))

    def test_days_report_filters_by_recent_days(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = self._make_db(tmp)
            report = card_sms_check.build_report(db_path, days=3, now=self.NOW)
        self.assertIn("최근 3일", report)
        self.assertIn("12/18 12:55 · 테스트식당 · 25,000원", report)
        self.assertIn("12/19 08:30 · 테스트카페 · -12,300원 (취소)", report)
        self.assertNotIn("12/16 06:02", report)
        self.assertIn("순수 사용액: 12,700원 (승인 1건 · 취소 1건)", report)

    def test_empty_window_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = self._make_db(tmp)
            report = card_sms_check.build_report(
                db_path, cycle=True, now=dt.datetime(2027, 2, 1, 9, 0, tzinfo=KST)
            )
        self.assertIn("이번 주기 (16일~15일)", report)
        self.assertIn("승인·취소 문자가 없어요", report)
        self.assertNotIn("📋 내역", report)

    def test_main_prints_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = self._make_db(tmp)
            out = io.StringIO()
            with mock.patch.object(card_sms_check, "build_report", return_value="REPORT-BODY") as build, \
                    mock.patch.object(sys, "stdout", out):
                code = card_sms_check.main(["--db", str(db_path), "--cycle"])
        self.assertEqual(code, 0)
        self.assertIn("REPORT-BODY", out.getvalue())
        build.assert_called_once_with(db_path, cycle=True, days=card_sms_check.DEFAULT_DAYS)

    def test_main_missing_db_exits_2_with_guide(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = pathlib.Path(tmp) / "chat.db"
            out = io.StringIO()
            with mock.patch.object(sys, "stdout", out):
                code = card_sms_check.main(["--db", str(missing), "--cycle"])
        self.assertEqual(code, 2)
        text = out.getvalue()
        self.assertIn("전체 디스크 접근 권한", text)
        self.assertIn("터미널(Terminal)", text)
        self.assertIn("시스템 설정", text)

    def test_main_operational_error_exits_2_with_guide(self):
        with tempfile.TemporaryDirectory() as tmp:
            broken = pathlib.Path(tmp) / "chat.db"
            broken.write_bytes(b"this is not a sqlite database")
            out = io.StringIO()
            with mock.patch.object(sys, "stdout", out):
                code = card_sms_check.main(["--db", str(broken), "--cycle"])
        self.assertEqual(code, 2)
        self.assertIn("전체 디스크 접근 권한", out.getvalue())

    def test_db_is_opened_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = self._make_db(tmp)
            conn = card_sms_check.open_messages_db(db_path)
            try:
                with self.assertRaises(sqlite3.OperationalError):
                    conn.execute("INSERT INTO message (text) VALUES ('x')")
            finally:
                conn.close()


class TelegramCardCommandTest(unittest.TestCase):
    def test_card_command_registered(self):
        entry = telegram_bot.SCRIPTS.get("card")
        self.assertIsNotNone(entry)
        self.assertEqual(entry["script"], "card_sms_check.py")
        self.assertEqual(entry["label"], "/card")
        self.assertEqual(entry.get("args"), ["--cycle"])
        self.assertEqual(entry.get("timeout"), 60)
        self.assertFalse(entry.get("lock", True))
        self.assertTrue((SCRIPTS_DIR / "card_sms_check.py").exists())

    def test_help_text_lists_card(self):
        self.assertIn("/card", telegram_bot.HELP_TEXT)
        self.assertIn("card_sms_check.py", telegram_bot.HELP_TEXT)

    def test_other_commands_keep_default_lock_and_timeout(self):
        self.assertTrue(telegram_bot.SCRIPTS["click"].get("lock", True))
        self.assertEqual(telegram_bot.script_timeout("click"), telegram_bot.RUN_TIMEOUT)
        self.assertEqual(telegram_bot.script_timeout("card"), 60)

    def test_handle_update_routes_card_to_start_job(self):
        update = {
            "message": {
                "message_id": 7,
                "chat": {"id": 42, "type": "private"},
                "text": "/card",
            }
        }
        with mock.patch.object(telegram_bot, "read_allowed_chat_id", return_value=42), \
                mock.patch.object(telegram_bot, "start_job") as start_job, \
                mock.patch.object(telegram_bot, "send_message"), \
                mock.patch.object(telegram_bot, "bot_log"):
            telegram_bot.handle_update("TOKEN", update)
        start_job.assert_called_once_with("TOKEN", "card", 42, 7)

    def test_start_job_card_skips_lock(self):
        with mock.patch.object(telegram_bot, "acquire_lock") as acquire_lock, \
                mock.patch.object(telegram_bot, "send_message") as send_message, \
                mock.patch.object(telegram_bot.threading, "Thread") as thread_cls, \
                mock.patch.object(telegram_bot, "bot_log"):
            telegram_bot.start_job("TOKEN", "card", 42, 7)
        acquire_lock.assert_not_called()
        thread_cls.return_value.start.assert_called_once()
        send_message.assert_called_once()

    def test_start_job_locked_command_still_uses_lock(self):
        with mock.patch.object(telegram_bot, "acquire_lock", return_value=False) as acquire_lock, \
                mock.patch.object(telegram_bot, "lock_summary", return_value="" ), \
                mock.patch.object(telegram_bot, "send_message") as send_message, \
                mock.patch.object(telegram_bot.threading, "Thread") as thread_cls, \
                mock.patch.object(telegram_bot, "bot_log"):
            telegram_bot.start_job("TOKEN", "click", 42, 7)
        acquire_lock.assert_called_once_with("click")
        thread_cls.assert_not_called()
        send_message.assert_called_once()

    def test_run_script_job_card_passes_cycle_and_no_lock(self):
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["timeout"] = kwargs.get("timeout")
            return types.SimpleNamespace(returncode=0, stdout="요약 결과", stderr="")

        with mock.patch.object(telegram_bot.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(telegram_bot, "send_message") as send_message, \
                mock.patch.object(telegram_bot, "release_lock") as release_lock, \
                mock.patch.object(telegram_bot, "pick_python", return_value="/usr/bin/python3"), \
                mock.patch.object(telegram_bot, "bot_log"):
            telegram_bot.run_script_job("TOKEN", "card", 42, 7)
        self.assertTrue(captured["cmd"][1].endswith("card_sms_check.py"))
        self.assertEqual(captured["cmd"][2:], ["--cycle"])
        self.assertEqual(captured["timeout"], 60)
        release_lock.assert_not_called()
        send_message.assert_called_once()
        self.assertIn("요약 결과", send_message.call_args.args[2])

    def test_run_script_job_locked_command_releases_lock(self):
        with mock.patch.object(
            telegram_bot.subprocess,
            "run",
            return_value=types.SimpleNamespace(returncode=0, stdout="ok", stderr=""),
        ), \
                mock.patch.object(telegram_bot, "send_message"), \
                mock.patch.object(telegram_bot, "release_lock") as release_lock, \
                mock.patch.object(telegram_bot, "pick_python", return_value="/usr/bin/python3"), \
                mock.patch.object(telegram_bot, "bot_log"):
            telegram_bot.run_script_job("TOKEN", "click", 42, 7)
        release_lock.assert_called_once()

    def test_exit_2_headline_uses_card_hint(self):
        headline = telegram_bot.result_headline("card", 2, 1.0)
        self.assertIn("전체 디스크 접근 권한", headline)
        self.assertNotIn("setup_mac.sh", headline)
        self.assertIn("setup_mac.sh", telegram_bot.result_headline("adpost", 2, 1.0))


if __name__ == "__main__":
    unittest.main(verbosity=2)

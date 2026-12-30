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
import re
import smtplib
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


# ------------------------------------------------------------
# card_sms_check.py — 새 카드 문자 Gmail 자동 발송
# ※ 실제 비밀번호·메일 주소가 아니고 공개 저장소에 올라가도 괜찮은 가짜 값만 사용합니다.
# ------------------------------------------------------------
class CardSmsMailTest(unittest.TestCase):
    NOW = dt.datetime(2026, 12, 19, 10, 0, tzinfo=KST)
    PW = "abcd efgh ijkl mnop"
    PW_NORMALIZED = "abcdefghijklmnop"

    def _make_db(self, tmpdir: str) -> pathlib.Path:
        db_path = pathlib.Path(tmpdir) / "chat.db"
        conn = sqlite3.connect(db_path)
        conn.execute(
            "CREATE TABLE message (text TEXT, attributedBody BLOB, date INTEGER, is_from_me INTEGER)"
        )
        rows = [
            # ROWID 1: 10일 전 승인 (첫 실행 2일 창 밖)
            (1, SAMPLE_OLD_CYCLE, None, apple_ns(self.NOW - dt.timedelta(days=10)), 0),
            # ROWID 2: 상관없는 문자
            (2, "[Web발신] 택배 도착 안내", None, apple_ns(self.NOW - dt.timedelta(hours=3)), 0),
            # ROWID 3: 12/18 12:55 승인 (어제)
            (3, SAMPLE_APPROVAL, None, apple_ns(dt.datetime(2026, 12, 18, 12, 55, tzinfo=KST)), 0),
            # ROWID 4: 12/18 18:00 승인취소
            (4, SAMPLE_CANCEL, None, apple_ns(dt.datetime(2026, 12, 18, 18, 0, tzinfo=KST)), 0),
            # ROWID 5: 내가 보낸 문자 -> 제외
            (5, SAMPLE_APPROVAL_2, None, apple_ns(self.NOW - dt.timedelta(hours=2)), 1),
            # ROWID 6: 12/19 09:30 attributedBody 승인
            (6, None, make_attributed_body(SAMPLE_APPROVAL_2), apple_ns(self.NOW - dt.timedelta(minutes=30)), 0),
        ]
        conn.executemany(
            "INSERT INTO message (ROWID, text, attributedBody, date, is_from_me) VALUES (?, ?, ?, ?, ?)",
            rows,
        )
        conn.commit()
        conn.close()
        return db_path

    def _paths(self, tmpdir: str) -> dict:
        base = pathlib.Path(tmpdir)
        return {
            "password_path": base / ".home_auto_gmail_app_pw.txt",
            "last_rowid_path": base / ".home_auto_card_last_rowid.txt",
            "lock_path": base / ".home_auto_card_mail.lock",
            "config_path": base / ".home_auto_gmail.json",
        }

    def _forward(self, db_path: pathlib.Path, paths: dict, **kwargs):
        kwargs.setdefault("password_path", paths["password_path"])
        kwargs.setdefault("last_rowid_path", paths["last_rowid_path"])
        kwargs.setdefault("lock_path", paths["lock_path"])
        kwargs.setdefault("config_path", paths["config_path"])
        kwargs.setdefault("now", self.NOW)
        return card_sms_check.forward_mail(db_path, **kwargs)

    def test_only_new_rowid_emailed_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self._make_db(tmp)
            p = self._paths(tmp)
            card_sms_check.save_app_password(self.PW, p["password_path"])
            p["last_rowid_path"].write_text("3\n", encoding="utf-8")
            sent = []
            with mock.patch.object(sys, "stdout", io.StringIO()):
                code = self._forward(db, p, send_func=lambda *args: sent.append(args))
                # 두 번째 실행: 새 문자가 없으므로 아무것도 안 보냄
                code2 = self._forward(db, p, send_func=lambda *args: sent.append(args))
            saved_rowid = card_sms_check.read_last_rowid(p["last_rowid_path"])
        self.assertEqual(code, 0)
        self.assertEqual(code2, 0)
        # ROWID 3 은 이미 보냈고, 4(취소)·6(승인)만 보냄. 5(내가 보낸)·1(과거)·2(상관없음) 제외
        self.assertEqual(len(sent), 2)
        self.assertEqual([s[0] for s in sent], [
            card_sms_check.MAIL_SUBJECT_CANCEL,
            card_sms_check.MAIL_SUBJECT_APPROVAL,
        ])
        self.assertIn(SAMPLE_CANCEL, sent[0][1])
        self.assertIn(SAMPLE_APPROVAL_2, sent[1][1])
        for subject, body, sender, recipient, password in sent:
            self.assertEqual(sender, "iloveshinji@gmail.com")
            self.assertEqual(recipient, "iloveshinji@gmail.com")
            self.assertEqual(password, self.PW_NORMALIZED)
            self.assertNotIn("지난주기매장", body)
        self.assertEqual(saved_rowid, 6)

    def test_first_run_sends_only_last_two_days_and_sets_baseline(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self._make_db(tmp)
            p = self._paths(tmp)
            card_sms_check.save_app_password(self.PW, p["password_path"])
            sent = []
            with mock.patch.object(sys, "stdout", io.StringIO()):
                code = self._forward(db, p, send_func=lambda *args: sent.append(args))
            self.assertEqual(code, 0)
            # 10일 전 ROWID 1(지난주기매장)은 안 보내고, 어제 승인·취소 + 오늘 승인 3통
            self.assertEqual(len(sent), 3)
            self.assertEqual([s[0] for s in sent], [
                card_sms_check.MAIL_SUBJECT_APPROVAL,
                card_sms_check.MAIL_SUBJECT_CANCEL,
                card_sms_check.MAIL_SUBJECT_APPROVAL,
            ])
            for args in sent:
                self.assertNotIn("지난주기매장", args[1])
                self.assertNotIn("99,000", args[1])
            self.assertEqual(card_sms_check.read_last_rowid(p["last_rowid_path"]), 6)
            again = []
            with mock.patch.object(sys, "stdout", io.StringIO()):
                code2 = self._forward(db, p, send_func=lambda *args: again.append(args))
            self.assertEqual(code2, 0)
            self.assertEqual(again, [])

    def test_failure_does_not_advance_rowid_and_retries_next_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self._make_db(tmp)
            p = self._paths(tmp)
            card_sms_check.save_app_password(self.PW, p["password_path"])
            p["last_rowid_path"].write_text("3\n", encoding="utf-8")
            sent = []
            calls = {"n": 0}

            def flaky(subject, body, sender, recipient, password):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise smtplib.SMTPServerDisconnected("boom")
                sent.append(subject)

            with mock.patch.object(sys, "stdout", io.StringIO()):
                code = self._forward(db, p, send_func=flaky)
            self.assertEqual(code, 1)
            self.assertEqual(sent, [card_sms_check.MAIL_SUBJECT_CANCEL])
            # 성공한 ROWID 4 까지만 저장 -> 실패한 ROWID 6 은 다음 실행에서 다시 시도
            self.assertEqual(card_sms_check.read_last_rowid(p["last_rowid_path"]), 4)
            sent2 = []
            with mock.patch.object(sys, "stdout", io.StringIO()):
                code2 = self._forward(db, p, send_func=lambda *args: sent2.append(args[0]))
            self.assertEqual(code2, 0)
            self.assertEqual(sent2, [card_sms_check.MAIL_SUBJECT_APPROVAL])
            self.assertEqual(card_sms_check.read_last_rowid(p["last_rowid_path"]), 6)

    def test_first_run_failure_keeps_rowid_unset(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self._make_db(tmp)
            p = self._paths(tmp)
            card_sms_check.save_app_password(self.PW, p["password_path"])

            def fail(*args):
                raise smtplib.SMTPException("down")

            with mock.patch.object(sys, "stdout", io.StringIO()):
                code = self._forward(db, p, send_func=fail)
            self.assertEqual(code, 1)
            # 한 통도 못 보냈으니 기준 위치를 저장하지 않아 다음 실행에서 다시 시도
            self.assertFalse(p["last_rowid_path"].exists())

    def test_missing_password_file_exits_3(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self._make_db(tmp)
            p = self._paths(tmp)
            out = io.StringIO()
            with mock.patch.object(card_sms_check, "GMAIL_PW_FILE", p["password_path"]), \
                    mock.patch.object(card_sms_check, "LAST_ROWID_FILE", p["last_rowid_path"]), \
                    mock.patch.object(card_sms_check, "MAIL_LOCK_FILE", p["lock_path"]), \
                    mock.patch.object(card_sms_check, "GMAIL_CONFIG_FILE", p["config_path"]), \
                    mock.patch.object(sys, "stdout", out):
                code = card_sms_check.main(["--mail", "--db", str(db)])
        self.assertEqual(code, 3)
        text = out.getvalue()
        self.assertIn("--setup-mail", text)
        self.assertIn("앱 비밀번호", text)
        self.assertIn("아직 없어요", text)
        self.assertFalse(p["last_rowid_path"].exists())

    def test_mail_uses_smtp_ssl_and_sends_expected_headers(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self._make_db(tmp)
            p = self._paths(tmp)
            card_sms_check.save_app_password(self.PW, p["password_path"])
            p["last_rowid_path"].write_text("2\n", encoding="utf-8")
            created = []

            class FakeSMTP:
                def __init__(self, host, port, context=None, timeout=None):
                    self.host = host
                    self.port = port
                    self.context = context
                    self.timeout = timeout
                    self.logins = []
                    self.sent = []
                    created.append(self)

                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False

                def login(self, user, password):
                    self.logins.append((user, password))

                def send_message(self, message):
                    self.sent.append(message)

            out = io.StringIO()
            with mock.patch.object(card_sms_check.smtplib, "SMTP_SSL", FakeSMTP), \
                    mock.patch.object(sys, "stdout", out):
                code = self._forward(db, p)
            saved_rowid = card_sms_check.read_last_rowid(p["last_rowid_path"])
        self.assertEqual(code, 0)
        self.assertEqual(len(created), 3)
        for server in created:
            self.assertEqual(server.host, "smtp.gmail.com")
            self.assertEqual(server.port, 465)
            self.assertEqual(server.logins, [("iloveshinji@gmail.com", self.PW_NORMALIZED)])
        messages = [m for server in created for m in server.sent]
        self.assertEqual([m["Subject"] for m in messages], [
            "[법인카드] 현대카드 승인",
            "[법인카드] 현대카드 승인취소",
            "[법인카드] 현대카드 승인",
        ])
        for message in messages:
            self.assertEqual(message["From"], "iloveshinji@gmail.com")
            self.assertEqual(message["To"], "iloveshinji@gmail.com")
            self.assertTrue(message["Date"])
        self.assertIn(SAMPLE_APPROVAL, messages[0].get_content())
        self.assertIn("2026-12-18 12:55:00 (KST)", messages[0].get_content())
        self.assertIn("구분: 승인\n", messages[0].get_content())
        self.assertIn(SAMPLE_CANCEL, messages[1].get_content())
        self.assertIn("구분: 승인취소", messages[1].get_content())
        self.assertIn(SAMPLE_APPROVAL_2, messages[2].get_content())
        self.assertIn("2026-12-19 09:30:00 (KST)", messages[2].get_content())
        self.assertIn("📧 전송:", out.getvalue())
        self.assertEqual(saved_rowid, 6)

    def test_to_argument_and_config_json_override_recipient(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self._make_db(tmp)
            p = self._paths(tmp)
            card_sms_check.save_app_password(self.PW, p["password_path"])
            p["config_path"].write_text(json.dumps({"to": "config@example.com"}), encoding="utf-8")
            sent = []
            with mock.patch.object(sys, "stdout", io.StringIO()):
                code = self._forward(db, p, to_arg="cli@example.com",
                                     send_func=lambda *args: sent.append(args))
            self.assertEqual(code, 0)
            self.assertTrue(sent)
            # --to 가 설정 파일보다 우선
            self.assertEqual(sent[0][3], "cli@example.com")

            p["last_rowid_path"].unlink()
            sent2 = []
            with mock.patch.object(sys, "stdout", io.StringIO()):
                code2 = self._forward(db, p, send_func=lambda *args: sent2.append(args))
            self.assertEqual(code2, 0)
            self.assertTrue(sent2)
            # --to 가 없으면 ~/.home_auto_gmail.json 의 to
            self.assertEqual(sent2[0][3], "config@example.com")

    def test_overlapping_run_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self._make_db(tmp)
            p = self._paths(tmp)
            card_sms_check.save_app_password(self.PW, p["password_path"])
            handle = card_sms_check.acquire_mail_lock(p["lock_path"])
            self.assertIsNotNone(handle)
            try:
                sent = []
                out = io.StringIO()
                with mock.patch.object(sys, "stdout", out):
                    code = self._forward(db, p, send_func=lambda *args: sent.append(args))
            finally:
                handle.close()
            self.assertEqual(code, 0)
            self.assertEqual(sent, [])
            self.assertIn("건너뜁니다", out.getvalue())


class CardSmsMailFormatTest(unittest.TestCase):
    WHEN = dt.datetime(2026, 12, 18, 12, 55, tzinfo=KST)

    def test_subject_approval_and_cancel(self):
        approval = card_sms_check.parse_hyundai_6142_sms(SAMPLE_APPROVAL, self.WHEN)
        cancel = card_sms_check.parse_hyundai_6142_sms(SAMPLE_CANCEL, self.WHEN)
        cancel_minus = card_sms_check.parse_hyundai_6142_sms(SAMPLE_CANCEL_MINUS, self.WHEN)
        self.assertEqual(card_sms_check.build_mail_subject(approval), "[법인카드] 현대카드 승인")
        self.assertEqual(card_sms_check.build_mail_subject(cancel), "[법인카드] 현대카드 승인취소")
        self.assertEqual(card_sms_check.build_mail_subject(cancel_minus), "[법인카드] 현대카드 승인취소")
        self.assertEqual(card_sms_check.build_mail_subject(None), "[법인카드] 현대카드 승인")

    def test_body_preserves_exact_sms_and_timestamp(self):
        tx = card_sms_check.parse_hyundai_6142_sms(SAMPLE_APPROVAL, self.WHEN)
        body = card_sms_check.build_mail_body(SAMPLE_APPROVAL, self.WHEN, tx)
        self.assertIn(SAMPLE_APPROVAL, body)
        self.assertIn("— 문자 원문 —\n" + SAMPLE_APPROVAL, body)
        self.assertIn("2026-12-18 12:55:00 (KST)", body)
        self.assertIn("구분: 승인", body)
        self.assertIn("금액: 12,300원", body)
        self.assertIn("가맹점: 테스트카페", body)
        self.assertIn("잔여한도: 4,987,700원", body)

        tx_cancel = card_sms_check.parse_hyundai_6142_sms(SAMPLE_CANCEL, self.WHEN)
        body_cancel = card_sms_check.build_mail_body(SAMPLE_CANCEL, self.WHEN, tx_cancel)
        self.assertIn("구분: 승인취소", body_cancel)
        self.assertIn(SAMPLE_CANCEL, body_cancel)

        body_no_time = card_sms_check.build_mail_body(SAMPLE_CANCEL, None, tx_cancel)
        self.assertIn("(알 수 없음)", body_no_time)
        self.assertIn(SAMPLE_CANCEL, body_no_time)

    def test_select_card_messages_skips_non_transactions_and_unrelated(self):
        messages = [
            {"rowid": 1, "datetime": None, "text": "[Web발신] 택배 도착 안내"},
            {"rowid": 2, "datetime": None, "text": "MY COMPANY 6142 안내문"},
            {"rowid": 3, "datetime": self.WHEN, "text": SAMPLE_APPROVAL},
        ]
        selected = card_sms_check.select_card_messages(messages)
        self.assertEqual([m["rowid"] for m in selected], [3])
        self.assertEqual(selected[0]["tx"]["amount"], 12300)
        self.assertEqual(selected[0]["tx"]["merchant"], "테스트카페")

    def test_summary_line(self):
        tx = card_sms_check.parse_hyundai_6142_sms(SAMPLE_APPROVAL, self.WHEN)
        line = card_sms_check.format_mail_summary_line({"datetime": self.WHEN, "tx": tx})
        self.assertIn("2026-12-18 12:55 승인", line)
        self.assertIn("테스트카페", line)
        self.assertIn("12,300원", line)


class CardSmsMailSetupTest(unittest.TestCase):
    def test_setup_mail_saves_0600_and_verifies_login(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            pw_path = base / ".home_auto_gmail_app_pw.txt"
            tester_calls = []
            out = io.StringIO()
            with mock.patch.object(sys, "stdout", out):
                code = card_sms_check.setup_mail(
                    password_path=pw_path,
                    config_path=base / "missing.json",
                    ask_fn=lambda prompt: "abcd efgh ijkl mnop",
                    confirm_fn=lambda prompt: "",
                    login_tester=lambda user, pw: (
                        tester_calls.append((user, pw)) or ("ok", "Gmail 로그인 성공!")
                    ),
                )
            exists = pw_path.exists()
            mode = stat.S_IMODE(pw_path.stat().st_mode) if exists else None
            saved_text = pw_path.read_text(encoding="utf-8").strip() if exists else ""
        self.assertEqual(code, 0)
        self.assertTrue(exists)
        self.assertEqual(mode, 0o600)
        self.assertEqual(saved_text, "abcdefghijklmnop")
        self.assertEqual(tester_calls, [("iloveshinji@gmail.com", "abcdefghijklmnop")])
        self.assertIn("저장 완료", out.getvalue())
        self.assertIn("Gmail 로그인 성공", out.getvalue())
        self.assertIn("--install-cron", out.getvalue())

    def test_setup_mail_reprompts_until_16_chars(self):
        answers = iter(["short", "", "abcd efgh ijkl mnop"])
        prompts = []

        def ask(prompt):
            prompts.append(prompt)
            return next(answers)

        with tempfile.TemporaryDirectory() as tmp:
            pw_path = pathlib.Path(tmp) / ".pw"
            out = io.StringIO()
            with mock.patch.object(sys, "stdout", out):
                code = card_sms_check.setup_mail(
                    password_path=pw_path,
                    config_path=pathlib.Path(tmp) / "missing.json",
                    ask_fn=ask,
                    confirm_fn=lambda prompt: "n",
                )
            saved_text = pw_path.read_text(encoding="utf-8").strip() if pw_path.exists() else ""
        self.assertEqual(code, 0)
        self.assertEqual(len(prompts), 3)
        self.assertEqual(saved_text, "abcdefghijklmnop")
        self.assertIn("16자리여야 하는데 5자리", out.getvalue())
        self.assertIn("비어 있어요", out.getvalue())

    def test_setup_mail_gives_up_after_three_bad_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            pw_path = pathlib.Path(tmp) / ".pw"
            out = io.StringIO()
            with mock.patch.object(sys, "stdout", out):
                code = card_sms_check.setup_mail(
                    password_path=pw_path,
                    config_path=pathlib.Path(tmp) / "missing.json",
                    ask_fn=lambda prompt: "too-short",
                    confirm_fn=lambda prompt: "n",
                )
        self.assertEqual(code, 1)
        self.assertFalse(pw_path.exists())

    def test_setup_mail_auth_failure_returns_1(self):
        with tempfile.TemporaryDirectory() as tmp:
            pw_path = pathlib.Path(tmp) / ".pw"
            out = io.StringIO()
            with mock.patch.object(sys, "stdout", out):
                code = card_sms_check.setup_mail(
                    password_path=pw_path,
                    config_path=pathlib.Path(tmp) / "missing.json",
                    ask_fn=lambda prompt: "abcdefghijklmnop",
                    confirm_fn=lambda prompt: "y",
                    login_tester=lambda user, pw: ("auth", "앱 비밀번호가 맞지 않아요"),
                )
            exists = pw_path.exists()
        self.assertEqual(code, 1)
        self.assertTrue(exists)
        self.assertIn("맞지 않아요", out.getvalue())

    def test_setup_mail_skips_login_test_when_declined(self):
        with tempfile.TemporaryDirectory() as tmp:
            pw_path = pathlib.Path(tmp) / ".pw"
            calls = []
            with mock.patch.object(sys, "stdout", io.StringIO()):
                code = card_sms_check.setup_mail(
                    password_path=pw_path,
                    config_path=pathlib.Path(tmp) / "missing.json",
                    ask_fn=lambda prompt: "abcdefghijklmnop",
                    confirm_fn=lambda prompt: "n",
                    login_tester=lambda user, pw: calls.append((user, pw)) or ("ok", "ok"),
                )
        self.assertEqual(code, 0)
        self.assertEqual(calls, [])

    def test_save_app_password_permissions_and_normalization(self):
        with tempfile.TemporaryDirectory() as tmp:
            pw_path = pathlib.Path(tmp) / ".home_auto_gmail_app_pw.txt"
            card_sms_check.save_app_password(" abcd efgh\n ijkl mnop ", pw_path)
            self.assertEqual(stat.S_IMODE(pw_path.stat().st_mode), 0o600)
            self.assertEqual(pw_path.read_text(encoding="utf-8"), "abcdefghijklmnop\n")
            self.assertEqual(card_sms_check.load_app_password(pw_path), "abcdefghijklmnop")
            self.assertIsNone(card_sms_check.load_app_password(pw_path.parent / "nope.txt"))
            pw_path.write_text("  \n", encoding="utf-8")
            self.assertIsNone(card_sms_check.load_app_password(pw_path))

    def test_config_and_to_precedence(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = pathlib.Path(tmp) / ".home_auto_gmail.json"
            cfg.write_text(json.dumps({"to": "other@example.com"}), encoding="utf-8")
            self.assertEqual(
                card_sms_check.resolve_mail_addresses(None, card_sms_check.load_mail_config(cfg)),
                ("iloveshinji@gmail.com", "other@example.com"),
            )
            self.assertEqual(
                card_sms_check.resolve_mail_addresses("third@example.com", card_sms_check.load_mail_config(cfg)),
                ("iloveshinji@gmail.com", "third@example.com"),
            )
            cfg.write_text(json.dumps({"user": "me@gmail.com", "from": "x@example.com"}), encoding="utf-8")
            self.assertEqual(
                card_sms_check.resolve_mail_addresses(None, card_sms_check.load_mail_config(cfg)),
                ("me@gmail.com", "iloveshinji@gmail.com"),
            )
            cfg.write_text("{broken", encoding="utf-8")
            self.assertEqual(card_sms_check.load_mail_config(cfg), {})
            self.assertEqual(
                card_sms_check.resolve_mail_addresses(None, {}),
                ("iloveshinji@gmail.com", "iloveshinji@gmail.com"),
            )

    def test_test_smtp_login_classifies_errors(self):
        class AuthFailSMTP:
            def __init__(self, *args, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def login(self, user, password):
                raise smtplib.SMTPAuthenticationError(535, b"bad")

        class NetFailSMTP:
            def __init__(self, *args, **kwargs):
                raise OSError("network down")

        with mock.patch.object(card_sms_check.smtplib, "SMTP_SSL", AuthFailSMTP):
            status, _ = card_sms_check.test_smtp_login("iloveshinji@gmail.com", "x" * 16)
        self.assertEqual(status, "auth")
        with mock.patch.object(card_sms_check.smtplib, "SMTP_SSL", NetFailSMTP):
            status, detail = card_sms_check.test_smtp_login("iloveshinji@gmail.com", "x" * 16)
        self.assertEqual(status, "error")
        self.assertIn("연결하지 못했어요", detail)


class CardSmsMailCronTest(unittest.TestCase):
    def test_build_cron_line(self):
        line = card_sms_check.build_mail_cron_line(
            pathlib.Path("/Users/brian/Downloads/macbook-automation"), "/usr/bin/python3"
        )
        self.assertEqual(
            line,
            "* * * * * cd '/Users/brian/Downloads/macbook-automation' && '/usr/bin/python3' "
            "card_sms_check.py --mail >> logs/card_mail.log 2>&1",
        )

    def test_merge_is_idempotent_and_keeps_naver_click(self):
        existing = "\n".join(
            [
                "15 8 * * * cd '/Users/brian/Downloads/macbook-automation' && /usr/bin/env python3 naver_click.py >> logs/cron.log 2>&1",
                "* * * * * cd '/old/path' && 'python3' card_sms_check.py --mail >> logs/card_mail.log 2>&1",
                "0 3 * * * /bin/echo other",
            ]
        )
        new_line = card_sms_check.build_mail_cron_line(
            "/Users/brian/Downloads/macbook-automation", "/opt/homebrew/bin/python3"
        )
        merged = card_sms_check.merge_cron_lines(existing, new_line)
        lines = merged.strip().splitlines()
        self.assertEqual(len(lines), 3)
        self.assertIn("naver_click.py", lines[0])
        self.assertEqual(lines[1], "0 3 * * * /bin/echo other")
        self.assertEqual(lines[2], new_line)
        self.assertNotIn("/old/path", merged)
        # 다시 합쳐도 같은 결과(한 줄만)
        self.assertEqual(card_sms_check.merge_cron_lines(merged, new_line), merged)
        # 기존 crontab 이 비어 있어도 한 줄
        self.assertEqual(card_sms_check.merge_cron_lines("", new_line), new_line + "\n")

    def test_install_mail_cron_roundtrip_and_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            existing = "15 8 * * * cd '/x' && python3 naver_click.py >> logs/cron.log 2>&1\n"
            state = {"crontab": existing}
            calls = []

            def fake_run(cmd, **kwargs):
                calls.append((cmd, kwargs))
                if cmd == ["crontab", "-l"]:
                    return types.SimpleNamespace(returncode=0, stdout=state["crontab"], stderr="")
                if cmd == ["crontab", "-"]:
                    state["crontab"] = kwargs["input"]
                    return types.SimpleNamespace(returncode=0, stdout="", stderr="")
                raise AssertionError(cmd)

            out = io.StringIO()
            with mock.patch.object(card_sms_check.subprocess, "run", side_effect=fake_run), \
                    mock.patch.object(sys, "stdout", out):
                code1 = card_sms_check.install_mail_cron(script_dir=base, python_exe="/usr/bin/python3")
                code2 = card_sms_check.install_mail_cron(script_dir=base, python_exe="/usr/bin/python3")
            logs_made = (base / "logs").is_dir()
        self.assertEqual(code1, 0)
        self.assertEqual(code2, 0)
        self.assertTrue(logs_made)
        lines = state["crontab"].strip().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("naver_click.py", lines[0])
        self.assertIn("* * * * * cd '", lines[1])
        self.assertIn(f"'{base}'", lines[1])
        self.assertIn("'/usr/bin/python3' card_sms_check.py --mail >> logs/card_mail.log 2>&1", lines[1])
        self.assertEqual(calls[0][0], ["crontab", "-l"])
        self.assertIn("등록 완료", out.getvalue())

    def test_install_mail_cron_when_no_crontab_yet(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            state = {"crontab": None}

            def fake_run(cmd, **kwargs):
                if cmd == ["crontab", "-l"]:
                    return types.SimpleNamespace(returncode=1, stdout="", stderr="crontab: no crontab for brian")
                if cmd == ["crontab", "-"]:
                    state["crontab"] = kwargs["input"]
                    return types.SimpleNamespace(returncode=0, stdout="", stderr="")
                raise AssertionError(cmd)

            with mock.patch.object(card_sms_check.subprocess, "run", side_effect=fake_run), \
                    mock.patch.object(sys, "stdout", io.StringIO()):
                code = card_sms_check.install_mail_cron(script_dir=base, python_exe="/usr/bin/python3")
        self.assertEqual(code, 0)
        lines = state["crontab"].strip().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn("card_sms_check.py --mail", lines[0])

    def test_install_mail_cron_reports_permission_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)

            def fake_run(cmd, **kwargs):
                return types.SimpleNamespace(returncode=1, stdout="", stderr="crontab: operation not permitted")

            out = io.StringIO()
            with mock.patch.object(card_sms_check.subprocess, "run", side_effect=fake_run), \
                    mock.patch.object(sys, "stdout", out):
                code = card_sms_check.install_mail_cron(script_dir=base, python_exe="/usr/bin/python3")
        self.assertEqual(code, 1)
        self.assertIn("전체 디스크 접근 권한", out.getvalue())


# ------------------------------------------------------------
# adpost_check.py — 애드포스트 수익 현황 자동 메일 발송 · 매일 09:20 cron
# ※ 실제 잔액·수입이 아닌 테스트용 가짜 값만 사용합니다.
# ------------------------------------------------------------
ADPOST_DASHBOARD_SAMPLE = "\n".join(
    [
        "현재 잔액",
        "3,043원",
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
ADPOST_REPORT_SAMPLE = "\n".join(
    [
        "2026.12.12. ~ 2026.12.18.",
        "날짜 노출수 클릭수 CTR 수입예정액",
        "2026.12.17.(목) 300 4 1.3% 1,100",
        "2026.12.18.(금) 318 5 1.6% 1,136",
        "합계 618 9 1.5% 2,236",
    ]
)


def adpost_sample_summary(when: dt.datetime) -> str:
    return adpost_check.format_summary(
        adpost_check.parse_dashboard(ADPOST_DASHBOARD_SAMPLE),
        adpost_check.parse_report(ADPOST_REPORT_SAMPLE),
        when=when,
    )


class AdpostMailTest(unittest.TestCase):
    NOW = dt.datetime(2026, 12, 20, 9, 20, tzinfo=KST)
    PW = "abcd efgh ijkl mnop"
    PW_NORMALIZED = "abcdefghijklmnop"

    def _paths(self, tmpdir: str) -> dict:
        base = pathlib.Path(tmpdir)
        return {
            "password_path": base / ".home_auto_gmail_app_pw.txt",
            "config_path": base / ".home_auto_gmail.json",
            "log_dir": base / "logs",
        }

    def _fake_smtp(self, created: list):
        class FakeSMTP:
            def __init__(self, host, port, context=None, timeout=None):
                self.host = host
                self.port = port
                self.context = context
                self.timeout = timeout
                self.logins = []
                self.sent = []
                created.append(self)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def login(self, user, password):
                self.logins.append((user, password))

            def send_message(self, message):
                self.sent.append(message)

        return FakeSMTP

    def test_mail_sends_revenue_email_with_shared_config_and_smtp(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self._paths(tmp)
            card_sms_check.save_app_password(self.PW, p["password_path"])
            created = []
            out = []
            summary = adpost_sample_summary(self.NOW)
            with mock.patch.object(card_sms_check.smtplib, "SMTP_SSL", self._fake_smtp(created)):
                code = adpost_check.run_mail_job(
                    password_path=p["password_path"],
                    config_path=p["config_path"],
                    now=self.NOW,
                    log=out.append,
                    scraper=lambda **kwargs: (0, summary),
                )
        self.assertEqual(code, 0)
        self.assertEqual(len(created), 1)
        server = created[0]
        self.assertEqual((server.host, server.port), ("smtp.gmail.com", 465))
        self.assertEqual(server.logins, [("iloveshinji@gmail.com", self.PW_NORMALIZED)])
        self.assertEqual(len(server.sent), 1)
        message = server.sent[0]
        self.assertEqual(message["Subject"], "[애드포스트] 2026-12-20 수익 현황")
        self.assertEqual(message["From"], "iloveshinji@gmail.com")
        self.assertEqual(message["To"], "iloveshinji@gmail.com")
        self.assertTrue(message["Date"])
        body = message.get_content()
        self.assertIn("현재 잔액: 3,043원", body)
        self.assertIn("최근 지급액: 30,000원", body)
        self.assertIn("전환 가능 금액: 0원", body)
        self.assertIn("2026.12.17 (목): 노출 300 · 클릭 4 · CTR 1.3% · 수입예정 1,100원", body)
        self.assertIn("2026.12.18 (금): 노출 318 · 클릭 5 · CTR 1.6% · 수입예정 1,136원", body)
        self.assertIn("합계: 노출 618 · 클릭 9 · CTR 1.5% · 수입예정 2,236원", body)
        # 조회 요약(format_summary)이 그대로 본문에 들어갑니다.
        self.assertIn(summary.strip(), body)
        self.assertTrue(
            any("📧 전송: [애드포스트] 2026-12-20 수익 현황 → iloveshinji@gmail.com" in line for line in out)
        )

    def test_main_mail_flag_scrapes_and_sends_with_default_shared_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self._paths(tmp)
            card_sms_check.save_app_password(self.PW, p["password_path"])
            created = []
            calls = {}
            summary = adpost_sample_summary(self.NOW)

            def fake_collect(headless=False, log=None, now=None):
                calls["headless"] = headless
                calls["now"] = now
                return 0, summary

            with mock.patch.object(card_sms_check, "GMAIL_PW_FILE", p["password_path"]), \
                    mock.patch.object(card_sms_check, "GMAIL_CONFIG_FILE", p["config_path"]), \
                    mock.patch.object(card_sms_check.smtplib, "SMTP_SSL", self._fake_smtp(created)), \
                    mock.patch.object(adpost_check, "LOG_DIR", p["log_dir"]), \
                    mock.patch.object(adpost_check, "collect_summary", side_effect=fake_collect), \
                    mock.patch.object(sys, "stdout", io.StringIO()):
                code = adpost_check.main(["--mail"])
            log_text = (p["log_dir"] / f"{dt.date.today().isoformat()}.log").read_text(encoding="utf-8")
        self.assertEqual(code, 0)
        self.assertFalse(calls["headless"])
        self.assertEqual(len(created), 1)
        self.assertEqual(len(created[0].sent), 1)
        today_kst = dt.datetime.now(adpost_check.KST).strftime("%Y-%m-%d")
        self.assertEqual(created[0].sent[0]["Subject"], f"[애드포스트] {today_kst} 수익 현황")
        self.assertIn("현재 잔액: 3,043원", created[0].sent[0].get_content())
        self.assertIn("네이버 애드포스트 조회 시작", log_text)
        self.assertIn("📧 전송: [애드포스트]", log_text)

    def test_config_and_cli_to_precedence(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self._paths(tmp)
            card_sms_check.save_app_password(self.PW, p["password_path"])
            p["config_path"].write_text(
                json.dumps({"to": "config@example.com", "user": "me@gmail.com"}), encoding="utf-8"
            )
            sent = []
            code = adpost_check.run_mail_job(
                password_path=p["password_path"],
                config_path=p["config_path"],
                now=self.NOW,
                log=lambda message: None,
                scraper=lambda **kwargs: (0, "SUMMARY"),
                send_func=lambda *args: sent.append(args),
            )
            self.assertEqual(code, 0)
            self.assertEqual(sent[0][2], "me@gmail.com")
            self.assertEqual(sent[0][3], "config@example.com")
            sent.clear()
            code = adpost_check.run_mail_job(
                to_arg="cli@example.com",
                password_path=p["password_path"],
                config_path=p["config_path"],
                now=self.NOW,
                log=lambda message: None,
                scraper=lambda **kwargs: (0, "SUMMARY"),
                send_func=lambda *args: sent.append(args),
            )
        self.assertEqual(code, 0)
        self.assertEqual(sent[0][2], "me@gmail.com")
        self.assertEqual(sent[0][3], "cli@example.com")

    def test_login_expired_sends_expired_subject_and_still_returns_3(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self._paths(tmp)
            card_sms_check.save_app_password(self.PW, p["password_path"])
            created = []
            out = []
            with mock.patch.object(card_sms_check.smtplib, "SMTP_SSL", self._fake_smtp(created)):
                code = adpost_check.run_mail_job(
                    password_path=p["password_path"],
                    config_path=p["config_path"],
                    now=self.NOW,
                    log=out.append,
                    scraper=lambda **kwargs: (3, ""),
                )
        self.assertEqual(code, 3)
        self.assertEqual(len(created), 1)
        message = created[0].sent[0]
        self.assertEqual(message["Subject"], "[애드포스트] 2026-12-20 로그인 세션 만료")
        body = message.get_content()
        self.assertIn("로그인 세션이 만료", body)
        self.assertIn("login_once.py", body)
        self.assertTrue(any("로그인 세션 만료 안내를 보냈어요" in line for line in out))

    def test_login_expired_send_failure_still_returns_3(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self._paths(tmp)
            card_sms_check.save_app_password(self.PW, p["password_path"])
            out = []

            def fail(*args):
                raise smtplib.SMTPException("down")

            code = adpost_check.run_mail_job(
                password_path=p["password_path"],
                config_path=p["config_path"],
                now=self.NOW,
                log=out.append,
                scraper=lambda **kwargs: (3, ""),
                send_func=fail,
            )
        self.assertEqual(code, 3)
        self.assertTrue(any("메일 발송 실패" in line for line in out))

    def test_missing_app_password_returns_2_without_scraping(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self._paths(tmp)
            scraper = mock.Mock()
            out = []
            code = adpost_check.run_mail_job(
                password_path=p["password_path"],
                config_path=p["config_path"],
                now=self.NOW,
                log=out.append,
                scraper=scraper,
            )
        self.assertEqual(code, 2)
        scraper.assert_not_called()
        text = "\n".join(out)
        self.assertIn("Gmail 앱 비밀번호", text)
        self.assertIn("card_sms_check.py --setup-mail", text)

    def test_scrape_failure_does_not_send_mail(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self._paths(tmp)
            card_sms_check.save_app_password(self.PW, p["password_path"])
            sent = []
            out = []
            code = adpost_check.run_mail_job(
                password_path=p["password_path"],
                config_path=p["config_path"],
                now=self.NOW,
                log=out.append,
                scraper=lambda **kwargs: (1, "요약 일부"),
                send_func=lambda *args: sent.append(args),
            )
        self.assertEqual(code, 1)
        self.assertEqual(sent, [])
        self.assertTrue(any("메일을 보내지 않았어요" in line for line in out))

    def test_send_failure_returns_1(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self._paths(tmp)
            card_sms_check.save_app_password(self.PW, p["password_path"])
            out = []

            def fail(*args):
                raise smtplib.SMTPServerDisconnected("boom")

            code = adpost_check.run_mail_job(
                password_path=p["password_path"],
                config_path=p["config_path"],
                now=self.NOW,
                log=out.append,
                scraper=lambda **kwargs: (0, "SUMMARY"),
                send_func=fail,
            )
        self.assertEqual(code, 1)
        self.assertTrue(any("메일 발송 실패" in line for line in out))


class AdpostMailFormatTest(unittest.TestCase):
    NOW = dt.datetime(2026, 12, 20, 9, 20, tzinfo=KST)

    def test_subject_uses_kst_date(self):
        utc = dt.timezone.utc
        # UTC 12/19 15:30 = KST 12/20 00:30
        when = dt.datetime(2026, 12, 19, 15, 30, tzinfo=utc)
        self.assertEqual(adpost_check.build_mail_subject(when), "[애드포스트] 2026-12-20 수익 현황")
        self.assertEqual(
            adpost_check.build_mail_subject(when, login_expired=True),
            "[애드포스트] 2026-12-20 로그인 세션 만료",
        )
        # 시간대 없는 값은 KST 로 해석합니다.
        self.assertEqual(
            adpost_check.build_mail_subject(dt.datetime(2026, 12, 20, 9, 20)),
            "[애드포스트] 2026-12-20 수익 현황",
        )

    def test_body_contains_exact_summary(self):
        summary = adpost_sample_summary(self.NOW)
        body = adpost_check.build_mail_body(summary, self.NOW)
        self.assertIn("네이버 애드포스트 자동 수집 결과입니다.", body)
        self.assertIn(summary.strip(), body)
        self.assertIn("2026-12-20 09:20:00 (KST)", body)
        self.assertTrue(body.endswith("\n"))

    def test_expired_body_has_relogin_guide(self):
        body = adpost_check.build_expired_mail_body(self.NOW)
        self.assertIn("로그인 세션이 만료", body)
        self.assertIn("python3 login_once.py", body)
        self.assertIn("2026-12-20 09:20:00 (KST)", body)


class AdpostMailCronTest(unittest.TestCase):
    def test_build_cron_line(self):
        line = adpost_check.build_mail_cron_line(
            pathlib.Path("/Users/brian/Downloads/macbook-automation"), "/usr/bin/python3"
        )
        self.assertEqual(
            line,
            "20 9 * * * cd '/Users/brian/Downloads/macbook-automation' && '/usr/bin/python3' "
            "'/Users/brian/Downloads/macbook-automation/adpost_check.py' --mail >> "
            "'/Users/brian/Downloads/macbook-automation/logs/adpost_mail.log' 2>&1",
        )

    def test_merge_is_idempotent_and_keeps_naver_click_and_card_cron(self):
        existing = "\n".join(
            [
                "15 8 * * * cd '/Users/brian/Downloads/macbook-automation' && /usr/bin/env python3 naver_click.py >> logs/cron.log 2>&1",
                "* * * * * cd '/Users/brian/Downloads/macbook-automation' && '/usr/bin/python3' card_sms_check.py --mail >> logs/card_mail.log 2>&1",
                "20 9 * * * cd '/old/path' && 'python3' '/old/path/adpost_check.py' --mail >> '/old/path/logs/adpost_mail.log' 2>&1",
                "0 3 * * * /bin/echo other",
            ]
        )
        new_line = adpost_check.build_mail_cron_line(
            "/Users/brian/Downloads/macbook-automation", "/opt/homebrew/bin/python3"
        )
        merged = adpost_check.merge_cron_lines(existing, new_line)
        lines = merged.strip().splitlines()
        self.assertEqual(len(lines), 4)
        self.assertIn("naver_click.py", lines[0])
        self.assertIn("card_sms_check.py --mail", lines[1])
        self.assertEqual(lines[2], "0 3 * * * /bin/echo other")
        self.assertEqual(lines[3], new_line)
        self.assertTrue(lines[3].startswith("20 9 * * *"))
        self.assertNotIn("/old/path", merged)
        # 다시 합쳐도 같은 결과(한 줄만)
        self.assertEqual(adpost_check.merge_cron_lines(merged, new_line), merged)
        # 기존 crontab 이 비어 있어도 한 줄
        self.assertEqual(adpost_check.merge_cron_lines("", new_line), new_line + "\n")

    def test_install_mail_cron_roundtrip_and_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            existing = "\n".join(
                [
                    "15 8 * * * cd '/x' && python3 naver_click.py >> logs/cron.log 2>&1",
                    "* * * * * cd '/x' && python3 card_sms_check.py --mail >> logs/card_mail.log 2>&1",
                ]
            ) + "\n"
            state = {"crontab": existing}
            calls = []

            def fake_run(cmd, **kwargs):
                calls.append((cmd, kwargs))
                if cmd == ["crontab", "-l"]:
                    return types.SimpleNamespace(returncode=0, stdout=state["crontab"], stderr="")
                if cmd == ["crontab", "-"]:
                    state["crontab"] = kwargs["input"]
                    return types.SimpleNamespace(returncode=0, stdout="", stderr="")
                raise AssertionError(cmd)

            out = io.StringIO()
            with mock.patch.object(adpost_check.subprocess, "run", side_effect=fake_run), \
                    mock.patch.object(sys, "stdout", out):
                code1 = adpost_check.install_mail_cron(script_dir=base, python_exe="/usr/bin/python3")
                code2 = adpost_check.install_mail_cron(script_dir=base, python_exe="/usr/bin/python3")
            logs_made = (base / "logs").is_dir()
        self.assertEqual(code1, 0)
        self.assertEqual(code2, 0)
        self.assertTrue(logs_made)
        lines = state["crontab"].strip().splitlines()
        self.assertEqual(len(lines), 3)
        self.assertIn("naver_click.py", lines[0])
        self.assertIn("card_sms_check.py --mail", lines[1])
        self.assertTrue(lines[2].startswith("20 9 * * * cd '"))
        self.assertIn(f"'{base}'", lines[2])
        self.assertIn(
            f"'/usr/bin/python3' '{base / 'adpost_check.py'}' --mail >> "
            f"'{base / 'logs' / 'adpost_mail.log'}' 2>&1",
            lines[2],
        )
        self.assertEqual(calls[0][0], ["crontab", "-l"])
        self.assertIn("등록 완료", out.getvalue())

    def test_install_mail_cron_when_no_crontab_yet(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            state = {"crontab": None}

            def fake_run(cmd, **kwargs):
                if cmd == ["crontab", "-l"]:
                    return types.SimpleNamespace(returncode=1, stdout="", stderr="crontab: no crontab for brian")
                if cmd == ["crontab", "-"]:
                    state["crontab"] = kwargs["input"]
                    return types.SimpleNamespace(returncode=0, stdout="", stderr="")
                raise AssertionError(cmd)

            with mock.patch.object(adpost_check.subprocess, "run", side_effect=fake_run), \
                    mock.patch.object(sys, "stdout", io.StringIO()):
                code = adpost_check.install_mail_cron(script_dir=base, python_exe="/usr/bin/python3")
        self.assertEqual(code, 0)
        lines = state["crontab"].strip().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn("20 9 * * *", lines[0])
        self.assertIn("adpost_check.py' --mail", lines[0])

    def test_install_mail_cron_reports_permission_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)

            def fake_run(cmd, **kwargs):
                return types.SimpleNamespace(returncode=1, stdout="", stderr="crontab: operation not permitted")

            out = io.StringIO()
            with mock.patch.object(adpost_check.subprocess, "run", side_effect=fake_run), \
                    mock.patch.object(sys, "stdout", out):
                code = adpost_check.install_mail_cron(script_dir=base, python_exe="/usr/bin/python3")
        self.assertEqual(code, 1)
        self.assertIn("전체 디스크 접근 권한", out.getvalue())

    def test_main_install_cron_flag_does_not_scrape(self):
        with mock.patch.object(adpost_check, "install_mail_cron", return_value=0) as install, \
                mock.patch.object(adpost_check, "collect_summary") as collect, \
                mock.patch.object(adpost_check, "run_mail_job") as mail_job:
            code = adpost_check.main(["--install-cron"])
        self.assertEqual(code, 0)
        install.assert_called_once_with()
        collect.assert_not_called()
        mail_job.assert_not_called()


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


# ------------------------------------------------------------
# 네이버 블로그 upload_images (오탐 방지 · 개별사진 모달 · 이미지 수 증가 대기)
# ------------------------------------------------------------
class _FakeEl:
    def __init__(self, text="", visible=True, on_click=None, aria_label=None):
        self.text = text
        self.visible = visible
        self.on_click = on_click
        self.aria_label = aria_label
        self.clicks = 0
        self.scrolled = 0

    def is_visible(self):
        return self.visible

    def inner_text(self, timeout=None):
        return self.text

    def get_attribute(self, name):
        if name == "aria-label":
            return self.aria_label
        return None

    def scroll_into_view_if_needed(self, timeout=None):
        self.scrolled += 1

    def click(self, timeout=None):
        self.clicks += 1
        if self.on_click is not None:
            self.on_click(self)


class _FakeLoc:
    """Playwright Locator 흠내."""

    def __init__(self, els=()):
        self._els = list(els)

    @property
    def first(self):
        return _FakeLoc(self._els[:1])

    def filter(self, has_text=None):
        if has_text is None:
            return self
        rx = has_text if hasattr(has_text, "search") else re.compile(has_text)
        return _FakeLoc([el for el in self._els if rx.search(el.text)])

    def count(self):
        return len(self._els)

    def nth(self, i):
        return _FakeLoc([self._els[i]])

    def is_visible(self):
        return bool(self._els) and self._els[0].is_visible()

    def inner_text(self, timeout=None):
        if not self._els:
            return ""
        return self._els[0].inner_text(timeout=timeout)

    def get_attribute(self, name):
        if not self._els:
            return None
        return self._els[0].get_attribute(name)

    def scroll_into_view_if_needed(self, timeout=None):
        if not self._els:
            return None
        return self._els[0].scroll_into_view_if_needed(timeout=timeout)

    def click(self, timeout=None):
        if not self._els:
            raise RuntimeError("click on empty locator")
        self._els[0].click(timeout=timeout)


def _resolve(value):
    return value() if callable(value) else value


class _FakeRoot:
    """page 또는 frame 자리. selectors/texts/roles 는 callable 로도 줄 수 있다."""

    def __init__(self, selectors=None, texts=None, roles=None):
        self.selectors = selectors or {}
        self.texts = texts or []
        self.roles = roles or {}
        self.queried = []

    def locator(self, selector):
        self.queried.append(("selector", selector))
        return _FakeLoc(_resolve(self.selectors.get(selector, [])))

    def get_by_text(self, pattern):
        self.queried.append(("text", pattern))
        rx = pattern if hasattr(pattern, "search") else re.compile(pattern)
        return _FakeLoc([el for el in _resolve(self.texts) if rx.search(el.text)])

    def get_by_role(self, role, name=None):
        rx = name if hasattr(name, "search") else re.compile(name or "")
        els = _resolve(self.roles.get(role, []))
        return _FakeLoc([el for el in els if rx.search(el.text)])


class _FakeChooser:
    def __init__(self, on_set_files=None):
        self.files = None
        self.on_set_files = on_set_files

    def set_files(self, files):
        self.files = list(files)
        if self.on_set_files is not None:
            self.on_set_files()


class _FakeExpectFileChooser:
    def __init__(self, world, timeout=None):
        self.world = world
        self.timeout = timeout
        self.value = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is not None:
            return False
        if not self.world.chooser_pending:
            raise TimeoutError("file chooser did not open")
        self.world.chooser_pending = False
        chooser = _FakeChooser(self.world.on_files_set)
        self.world.chooser = chooser
        self.value = chooser
        return False


class _FakeKeyboard:
    def __init__(self, world):
        self.world = world
        self.keys = []

    def press(self, key):
        self.keys.append(key)
        self.world.events.append(f"key:{key}")


class _FakePage(_FakeRoot):
    def __init__(self, world, **kwargs):
        super().__init__(**kwargs)
        self.world = world
        self.keyboard = _FakeKeyboard(world)
        self.waits = []

    def expect_file_chooser(self, timeout=None):
        return _FakeExpectFileChooser(self.world, timeout=timeout)

    def wait_for_timeout(self, ms):
        self.waits.append(ms)
        self.world.advance(ms)


class _UploadWorld:
    """upload_images 가 보는 페이지/프레임 상태와 시간을 흠내 내는 작은 세계."""

    def __init__(self, body_text="", start_images=0, mode="after_chooser",
                 polls_until_images=4, busy_polls=0, error_text="", total_images=2):
        self.clock = 1000.0
        self.body_text = body_text
        self.images = start_images
        self.target_images = start_images + total_images
        self.mode = mode  # 'after_chooser' | 'before_chooser'
        self.polls_until_images = polls_until_images
        self.busy_left = busy_polls
        self.error_visible = False
        self.error_text = error_text
        self.chooser_pending = False
        self.chooser = None
        self.on_files_set = None
        self.upload_started = False
        self.layout_done = False
        self.layout_clicks = 0
        self.layout_clicks_after_chooser = 0
        self.poll_ticks = 0
        self.events = []
        self.modal_el = None
        self.frame = None
        self.page = None

    def advance(self, ms):
        self.clock += ms / 1000.0
        if not self.upload_started:
            return
        if ms == naver_blog_draft.IMAGE_UPLOAD_POLL_MS:
            self.poll_ticks += 1
            if self.busy_left > 0:
                self.busy_left -= 1
            if self.poll_ticks >= self.polls_until_images:
                self.images = self.target_images


class NaverBlogUploadImagesTest(unittest.TestCase):
    def _env(self, world):
        def on_button_click(_el):
            world.events.append("button_click")
            if world.mode == "after_chooser":
                world.chooser_pending = True
            else:
                world.modal_el.visible = True

        button_el = _FakeEl("사진 추가", on_click=on_button_click)

        def on_individual_click(_el):
            world.layout_clicks += 1
            world.events.append("individual_click")
            if world.upload_started:
                world.layout_clicks_after_chooser += 1
            world.modal_el.visible = False
            world.layout_done = True
            if world.mode == "before_chooser":
                world.chooser_pending = True

        world.modal_el = _FakeEl("개별 사진", visible=False, on_click=on_individual_click)

        def on_files_set():
            world.events.append("files_set")
            world.upload_started = True
            if world.mode == "after_chooser":
                world.modal_el.visible = True  # 파일 선택 뒤 '사진 첨부 방식' 모달
            if world.error_text:
                world.error_visible = True

        world.on_files_set = on_files_set

        def imgs():
            return [_FakeEl()] * world.images

        def state_error_els():
            if world.busy_left > 0:
                return [_FakeEl("전송중...")]
            return []

        frame = _FakeRoot(
            selectors={
                "body": lambda: [_FakeEl(world.body_text)],
                "img.se-image-resource": imgs,
                ".se-component.se-image img": imgs,
                ".se-component img": imgs,
                "article img": imgs,
                ".se-state-error-text": state_error_els,
                ".se-state-error": state_error_els,
            },
            texts=lambda: [world.modal_el],
            roles={"button": [button_el], "link": []},
        )
        page = _FakePage(
            world,
            selectors={
                "body": lambda: [_FakeEl(world.body_text)],
                ".se-popup": lambda: (
                    [_FakeEl(world.error_text)] if world.error_visible and world.error_text else []
                ),
            },
        )
        world.frame = frame
        world.page = page

    def _run_upload(self, world, paths=("a.png", "b.png")):
        logs = []
        with mock.patch.object(naver_blog_draft.time, "time", new=lambda: world.clock):
            ok = naver_blog_draft.upload_images(
                [world.frame, world.page],
                world.frame,
                world.page,
                [pathlib.Path(p) for p in paths],
                logs.append,
            )
        return ok, logs

    def test_article_body_with_failure_words_does_not_trigger_upload_failure(self):
        body = (
            "Homebrew가 인텔 맥을 지원하지 않아 막혔던 부분도 내장 파이썬으로 해결했어요. "
            "업로드 실패 안내가 뜨면 오류가 발생한 것이지요. 지원하지 않는 파일 형식도 안 됩니다."
        )
        world = _UploadWorld(body_text=body, mode="after_chooser", polls_until_images=4,
                             busy_polls=1, total_images=2)
        self._env(world)
        ok, logs = self._run_upload(world)
        self.assertTrue(ok)
        self.assertIn("[이미지] 2장 첨부 확인", logs)
        self.assertFalse(any("업로드 실패 안내" in m for m in logs))
        self.assertFalse(any("첨부 완료를 확인하지 못했습니다" in m for m in logs))
        # 본문 글(body)을 진행/실패 판단에 읽지 않았는지
        self.assertNotIn(("selector", "body"), world.frame.queried)
        self.assertNotIn(("selector", "body"), world.page.queried)
        # 한 번의 대기로 끝나지 않고 이미지 수가 늘어날 때까지 여러 번 폴링했는지
        poll_waits = [ms for ms in world.page.waits if ms == naver_blog_draft.IMAGE_UPLOAD_POLL_MS]
        self.assertGreaterEqual(len(poll_waits), 4)
        self.assertGreaterEqual(world.clock - 1000.0, 3.2)

    def test_layout_modal_after_file_chooser_is_clicked_and_waits_for_image_count(self):
        world = _UploadWorld(mode="after_chooser", polls_until_images=5, busy_polls=2,
                             total_images=2)
        self._env(world)
        ok, logs = self._run_upload(world)
        self.assertTrue(ok)
        self.assertEqual(world.layout_clicks, 1)
        self.assertEqual(world.layout_clicks_after_chooser, 1)
        ev = world.events
        self.assertLess(ev.index("files_set"), ev.index("individual_click"))
        self.assertIn("[이미지] '사진 첨부 방식' → '개별사진' 선택", logs)
        self.assertIn("[이미지] 2장 첨부 확인", logs)
        # 개별사진 클릭 뒤로도 이미지 수가 늘 때까지 5번(0.8초 × 5 = 4초 이상) 폴링했는지
        self.assertGreaterEqual(world.poll_ticks, 5)
        self.assertEqual(world.images, 2)

    def test_layout_modal_before_file_chooser_is_handled(self):
        world = _UploadWorld(mode="before_chooser", polls_until_images=3, total_images=2)
        self._env(world)
        ok, logs = self._run_upload(world)
        self.assertTrue(ok)
        self.assertEqual(world.layout_clicks, 1)
        ev = world.events
        self.assertLess(ev.index("button_click"), ev.index("individual_click"))
        self.assertLess(ev.index("individual_click"), ev.index("files_set"))
        self.assertIn("[이미지] 2장 첨부 확인", logs)

    def test_real_upload_error_popup_is_detected(self):
        world = _UploadWorld(
            mode="after_chooser", polls_until_images=999, total_images=2,
            error_text="파일 전송 오류\n총 1개의 파일을 전송하지 못했습니다.",
        )
        self._env(world)
        ok, logs = self._run_upload(world)
        self.assertFalse(ok)
        self.assertTrue(any("업로드 실패 안내가 보여요 (파일 전송 오류" in m for m in logs))
        self.assertTrue(any("첨부 완료를 확인하지 못했습니다" in m for m in logs))
        # 타임아웃까지 기다리지 않고 바로 멈췄는지
        self.assertLess(world.clock - 1000.0, 5.0)

    def test_upload_timeout_returns_false_without_hanging(self):
        world = _UploadWorld(mode="after_chooser", polls_until_images=999, total_images=2)
        self._env(world)
        ok, logs = self._run_upload(world)
        self.assertFalse(ok)
        self.assertTrue(any("첨부 완료를 확인하지 못했습니다" in m for m in logs))
        self.assertGreaterEqual(world.clock - 1000.0, naver_blog_draft.IMAGE_UPLOAD_TIMEOUT)

    def test_find_upload_error_ignores_article_text_but_detects_popups(self):
        article = "Homebrew가 인텔 맥을 지원하지 않아 막혔어요. 업로드 실패, 오류가 발생..."
        frame = _FakeRoot(selectors={"body": lambda: [_FakeEl(article)]})
        page = _FakeRoot(selectors={"body": lambda: [_FakeEl(article)]})
        self.assertEqual(naver_blog_draft.find_upload_error([frame, page]), "")

        # 숨겨진 팝업은 무시
        hidden = _FakeRoot(selectors={
            ".se-popup": lambda: [_FakeEl("이미지 업로드에 실패했습니다", visible=False)]
        })
        self.assertEqual(naver_blog_draft.find_upload_error([hidden]), "")

        # 보이는 팝업의 업로드 오류 문구는 잡아냄
        popup = _FakeRoot(selectors={
            ".se-popup": lambda: [_FakeEl("이미지 업로드에 실패했습니다. 다시 시도해 주세요.")]
        })
        self.assertIn("업로드에 실패", naver_blog_draft.find_upload_error([popup]))

        # 이미지 자리표시자(.se-state-error-text)의 업로드 실패 문구도 잡아냄
        state_err = _FakeRoot(selectors={
            ".se-state-error-text": lambda: [_FakeEl("업로드 실패")]
        })
        self.assertIn("업로드 실패", naver_blog_draft.find_upload_error([state_err]))

        # '전송중...' 은 실패가 아님
        busy = _FakeRoot(selectors={
            ".se-state-error-text": lambda: [_FakeEl("전송중...")]
        })
        self.assertEqual(naver_blog_draft.find_upload_error([busy]), "")

    def test_upload_error_regex_does_not_match_article_sentence(self):
        sentence = "Homebrew가 인텔 맥을 지원하지 않아 막혔던 부분도 내장 파이썬과 가상환경만으로 충분히"
        self.assertIsNone(naver_blog_draft.UPLOAD_ERROR_RE.search(sentence))
        self.assertIsNotNone(naver_blog_draft.UPLOAD_ERROR_RE.search("파일 전송 오류"))
        self.assertIsNotNone(naver_blog_draft.UPLOAD_ERROR_RE.search("이미지 업로드에 실패했습니다"))
        self.assertIsNotNone(naver_blog_draft.UPLOAD_ERROR_RE.search("용량 초과"))

    def test_count_editor_images_uses_se_image_resource_and_upload_in_progress(self):
        frame = _FakeRoot(selectors={
            "img.se-image-resource": lambda: [_FakeEl(), _FakeEl()],
            ".se-component img": lambda: [_FakeEl(), _FakeEl(), _FakeEl()],
            ".se-state-error-text": lambda: [_FakeEl("전송중...")],
        })
        self.assertEqual(naver_blog_draft.count_editor_images(frame), 3)
        self.assertTrue(naver_blog_draft.upload_in_progress(frame))
        frame.selectors[".se-state-error-text"] = lambda: [_FakeEl("전송중...", visible=False)]
        self.assertFalse(naver_blog_draft.upload_in_progress(frame))


# ------------------------------------------------------------
# 네이버 블로그 click_save('저장' 버튼 인식 · '저장 1' 배지 · '발행' 금지)
# ------------------------------------------------------------
class NaverBlogClickSaveTest(unittest.TestCase):
    def _run(self, roots):
        logs = []
        label = naver_blog_draft.click_save(roots, mock.Mock(), logs.append)
        return label, logs

    def test_save_labels_and_count_badge_are_clicked(self):
        for raw in ("저장", "저장 1", "저장\n0", "임시저장", "임시 저장", "저장하기", "저장 12"):
            with self.subTest(raw=raw):
                el = _FakeEl(raw)
                root = _FakeRoot(selectors={"button[class*='save_btn']": [el]})
                label, logs = self._run([root])
                self.assertEqual(el.clicks, 1)
                self.assertTrue(label)
                self.assertEqual(label, re.sub(r"\s+", " ", raw.strip()))
                self.assertIn("(발행 아님)", logs[-1])

    def test_never_clicks_publish_or_destructive_labels(self):
        for raw in ("발행", "저장 후 발행", "발행하기", "예약발행", "공개", "삭제", "publish", "Delete"):
            with self.subTest(raw=raw):
                el = _FakeEl(raw)
                root = _FakeRoot(
                    selectors={
                        "button:has-text('저장')": [el],
                        "a:has-text('저장')": [el],
                        "button": [el],
                    },
                    roles={"button": [el]},
                )
                label, logs = self._run([root])
                self.assertEqual(label, "")
                self.assertEqual(el.clicks, 0)
                self.assertEqual(logs, [])

    def test_aria_label_is_used_when_text_is_empty_or_icon_only(self):
        el = _FakeEl("", aria_label="저장")
        root = _FakeRoot(selectors={"a:has-text('저장')": [el]})
        label, _ = self._run([root])
        self.assertEqual(el.clicks, 1)
        self.assertEqual(label, "저장")

    def test_aria_label_cannot_rescue_publish_button(self):
        el = _FakeEl("발행", aria_label="저장")
        root = _FakeRoot(selectors={"button": [el]}, roles={"button": [el]})
        label, _ = self._run([root])
        self.assertEqual(label, "")
        self.assertEqual(el.clicks, 0)

    def test_hidden_save_button_is_skipped(self):
        el = _FakeEl("저장 1", visible=False)
        root = _FakeRoot(selectors={"button[class*='save_btn']": [el], "button": [el]})
        label, _ = self._run([root])
        self.assertEqual(label, "")
        self.assertEqual(el.clicks, 0)

    def test_fast_selector_avoids_scanning_all_buttons(self):
        others = [_FakeEl(f"다른 버튼 {i}") for i in range(60)]
        save = _FakeEl("저장 1")
        root = _FakeRoot(selectors={
            "button": others + [save],
            "a:has-text('저장')": [save],
        })
        label, _ = self._run([root])
        self.assertEqual(label, "저장 1")
        self.assertEqual(save.clicks, 1)
        self.assertTrue(all(el.clicks == 0 for el in others))
        self.assertNotIn(("selector", "button"), root.queried)

    def test_fallback_button_scan_still_finds_save(self):
        save = _FakeEl("저장 1")
        root = _FakeRoot(selectors={"button": [_FakeEl("목록"), save]})
        label, _ = self._run([root])
        self.assertEqual(label, "저장 1")
        self.assertEqual(save.clicks, 1)

    def test_role_fallback_finds_save(self):
        save = _FakeEl("저장")
        root = _FakeRoot(roles={"button": [save]})
        label, _ = self._run([root])
        self.assertEqual(label, "저장")
        self.assertEqual(save.clicks, 1)

    def test_label_helpers(self):
        for good in ("저장", "저장 0", "저장 1", "저장\n1", "임시저장", "임시 저장", "저장하기"):
            self.assertTrue(naver_blog_draft._is_save_label(good), good)
        for bad in ("발행", "저장 후 발행", "임시저장 후 발행", "예약발행", "공개", "저장 및 공개", "삭제", "delete", "publish"):
            self.assertFalse(naver_blog_draft._is_save_label(bad), bad)
        for word in ("발행", "publish", "공개", "예약", "삭제", "delete"):
            self.assertIn(word, naver_blog_draft.NEVER_PRESS)


# ------------------------------------------------------------
# 일반 크롬(CDP) 연결 우선 · 없으면 전용 프로필로 실행
# ------------------------------------------------------------
class FakeCdpPage:
    def __init__(self, name="page"):
        self.name = name
        self.closed = False
        self.listeners = {}
        self.init_scripts = []

    def on(self, event, handler):
        self.listeners.setdefault(event, []).append(handler)

    def add_init_script(self, script=None, path=None):
        self.init_scripts.append(script)

    def close(self):
        self.closed = True


class FakeCdpContext:
    """CDP 로 붙은 일반 크롬의 컨텍스트 흉내 (사용자 탭이 이미 있는 상태)."""

    def __init__(self, pages=None):
        self._pages = list(pages or [])
        self.closed = False
        self.new_pages = []
        self.default_timeout = None
        self.cookies_added = []
        self.events = []
        self.init_scripts = []

    @property
    def pages(self):
        return list(self._pages)

    def new_page(self, *args, **kwargs):
        page = FakeCdpPage(f"script-page-{len(self.new_pages) + 1}")
        self.new_pages.append(page)
        self._pages.append(page)
        return page

    def close(self):
        self.closed = True

    def set_default_timeout(self, ms):
        self.default_timeout = ms

    def on(self, event, handler):
        self.events.append((event, handler))

    def cookies(self):
        return []

    def add_cookies(self, cookies):
        self.cookies_added.extend(cookies)

    def add_init_script(self, script=None, path=None):
        self.init_scripts.append(script)


class FakeCdpBrowser:
    def __init__(self, contexts=None):
        self.contexts = list(contexts or [])
        self.closed = False
        self.new_context_calls = 0

    def new_context(self):
        self.new_context_calls += 1
        ctx = FakeCdpContext()
        self.contexts.append(ctx)
        return ctx

    def close(self):
        self.closed = True


class FakeCdpChromium:
    def __init__(self, browser, fail_connect=False):
        self.browser = browser
        self.fail_connect = fail_connect
        self.connect_calls = []
        self.launch_calls = []

    def connect_over_cdp(self, url, **kwargs):
        self.connect_calls.append(url)
        if self.fail_connect:
            raise RuntimeError("connect failed")
        return self.browser

    def launch_persistent_context(self, **kwargs):
        self.launch_calls.append(kwargs)
        return FakeCookieContext([])


class FakeCdpPlaywright:
    def __init__(self, browser, fail_connect=False):
        self.chromium = FakeCdpChromium(browser, fail_connect=fail_connect)


class CdpConnectTest(unittest.TestCase):
    MODULES = (naver_click, naver_blog_draft, adpost_check, designhub_upload)
    CDP_URL = "http://127.0.0.1:9222"
    NO_BACKUP = pathlib.Path("/nonexistent-home-auto-cookies.json")

    def test_cdp_reachable_connects_and_reuses_first_context(self):
        for module in self.MODULES:
            with self.subTest(module=module.__name__):
                user_page = FakeCdpPage("user-tab")
                user_ctx = FakeCdpContext([user_page])
                browser = FakeCdpBrowser([user_ctx])
                fake = FakeCdpPlaywright(browser)
                messages = []
                with mock.patch.dict(os.environ, {"HOME_AUTO_CDP_URL": ""}), \
                        mock.patch.object(module, "cdp_reachable", return_value=True), \
                        mock.patch.object(module, "COOKIES_BACKUP", self.NO_BACKUP):
                    session = module.open_context(fake, headless=False, log=messages.append)
                self.assertEqual(fake.chromium.connect_calls, [self.CDP_URL])
                self.assertEqual(fake.chromium.launch_calls, [])
                self.assertEqual(messages, ["[브라우저] 켜져 있는 일반 크롬(9222)에 연결했어요."])
                self.assertIsInstance(session, module.CdpSession)
                self.assertTrue(getattr(session, "cdp_attached", False))
                self.assertIs(session._context, user_ctx)
                # 사용자의 기존 탭은 스크립트 페이지로 잡히지 않는다
                self.assertEqual(session.pages, [])
                page = session.new_page()
                self.assertEqual(session.pages, [page])
                session.set_default_timeout(20_000)
                self.assertEqual(user_ctx.default_timeout, 20_000)
                session.close()
                # context.close() 는 절대 부르지 않는다 → 사용자 창·탭 유지
                self.assertFalse(user_ctx.closed)
                self.assertFalse(user_page.closed)
                # 스크립트가 연 페이지만 닫고 CDP 연결만 끊는다
                self.assertTrue(page.closed)
                self.assertTrue(browser.closed)

    def test_cdp_page_event_and_cleanup_only_touch_script_pages(self):
        user_page = FakeCdpPage("user-tab")
        user_ctx = FakeCdpContext([user_page])
        browser = FakeCdpBrowser([user_ctx])
        fake = FakeCdpPlaywright(browser)
        with mock.patch.object(naver_blog_draft, "cdp_reachable", return_value=True), \
                mock.patch.object(naver_blog_draft, "COOKIES_BACKUP", self.NO_BACKUP):
            session = naver_blog_draft.open_context(fake, headless=False, log=lambda m: None)
        seen = []
        session.on("page", lambda pg: seen.append(pg))
        page = session.new_page()
        self.assertEqual(seen, [page])
        popup = FakeCdpPage("popup")
        for handler in page.listeners.get("popup", []):
            handler(popup)
        self.assertEqual(session.pages, [page, popup])
        self.assertEqual(seen, [page, popup])
        self.assertNotIn(user_page, seen)
        # 'page' 외의 이벤트는 실제 컨텍스트로 그대로 전달한다
        session.on("close", lambda: None)
        self.assertEqual(user_ctx.events[-1][0], "close")
        session.close()
        self.assertTrue(page.closed)
        self.assertTrue(popup.closed)
        self.assertFalse(user_page.closed)
        self.assertFalse(user_ctx.closed)

    def test_cdp_without_context_creates_new_context(self):
        browser = FakeCdpBrowser([])
        fake = FakeCdpPlaywright(browser)
        with mock.patch.object(naver_click, "cdp_reachable", return_value=True), \
                mock.patch.object(naver_click, "COOKIES_BACKUP", self.NO_BACKUP):
            session = naver_click.open_context(fake, headless=False, log=lambda m: None)
        self.assertEqual(browser.new_context_calls, 1)
        self.assertIs(session._context, browser.contexts[0])

    def test_cdp_restores_missing_cookies_from_backup(self):
        now = int(time.time())
        backup = [
            {"name": "NID_AUT", "value": "aut", "domain": ".naver.com", "path": "/",
             "expires": now + 3600},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / ".home_auto_cookies.json"
            path.write_text(json.dumps(backup), encoding="utf-8")
            user_ctx = FakeCdpContext([FakeCdpPage("user-tab")])
            browser = FakeCdpBrowser([user_ctx])
            fake = FakeCdpPlaywright(browser)
            with mock.patch.object(naver_click, "COOKIES_BACKUP", path), \
                    mock.patch.object(naver_click, "cdp_reachable", return_value=True):
                naver_click.open_context(fake, headless=False, log=lambda m: None)
            self.assertEqual([c["name"] for c in user_ctx.cookies_added], ["NID_AUT"])

    def test_cdp_init_script_applies_only_to_script_pages(self):
        user_page = FakeCdpPage("user-tab")
        user_ctx = FakeCdpContext([user_page])
        browser = FakeCdpBrowser([user_ctx])
        fake = FakeCdpPlaywright(browser)
        with mock.patch.object(designhub_upload, "cdp_reachable", return_value=True), \
                mock.patch.object(designhub_upload, "COOKIES_BACKUP", self.NO_BACKUP):
            session = designhub_upload.open_context(fake, headless=False, log=lambda m: None)
            session.add_init_script("window.showOpenFilePicker = undefined;")
            page = session.new_page()
        self.assertEqual(user_ctx.init_scripts, [])
        self.assertEqual(page.init_scripts, ["window.showOpenFilePicker = undefined;"])

    def test_cdp_unreachable_falls_back_to_launch_persistent_context(self):
        for module in self.MODULES:
            with self.subTest(module=module.__name__):
                ctx = FakeCookieContext([])
                fake = FakePlaywrightWithContext(ctx)
                messages = []
                with mock.patch.object(module, "cdp_reachable", return_value=False), \
                        mock.patch.object(module, "COOKIES_BACKUP", self.NO_BACKUP), \
                        mock.patch.dict(os.environ, {"HOME_AUTO_CHANNEL": ""}), \
                        mock.patch.object(module, "CHROME_APP", pathlib.Path("/nope/Chrome.app")):
                    out = module.open_context(fake, headless=True, log=messages.append)
                self.assertIs(out, ctx)
                self.assertEqual(len(fake.chromium.calls), 1)
                self.assertEqual(messages, ["[브라우저] 일반 크롬(9222)이 없어 전용 프로필로 실행합니다."])

    def test_cdp_connect_failure_falls_back_to_launch(self):
        browser = FakeCdpBrowser([FakeCdpContext()])
        fake = FakeCdpPlaywright(browser, fail_connect=True)
        messages = []
        with mock.patch.object(naver_click, "cdp_reachable", return_value=True), \
                mock.patch.object(naver_click, "COOKIES_BACKUP", self.NO_BACKUP), \
                mock.patch.dict(os.environ, {"HOME_AUTO_CHANNEL": ""}), \
                mock.patch.object(naver_click, "CHROME_APP", pathlib.Path("/nope/Chrome.app")):
            out = naver_click.open_context(fake, headless=True, log=messages.append)
        self.assertIsInstance(out, FakeCookieContext)
        self.assertEqual(len(fake.chromium.launch_calls), 1)
        self.assertTrue(any("연결하지 못했어요" in m for m in messages))

    def test_home_auto_cdp_url_env_is_used(self):
        browser = FakeCdpBrowser([FakeCdpContext()])
        fake = FakeCdpPlaywright(browser)
        messages = []
        with mock.patch.dict(os.environ, {"HOME_AUTO_CDP_URL": "http://127.0.0.1:9333"}), \
                mock.patch.object(naver_click, "cdp_reachable", return_value=True), \
                mock.patch.object(naver_click, "COOKIES_BACKUP", self.NO_BACKUP):
            naver_click.open_context(fake, headless=False, log=messages.append)
        self.assertEqual(fake.chromium.connect_calls, ["http://127.0.0.1:9333"])
        self.assertEqual(messages, ["[브라우저] 켜져 있는 일반 크롬(9333)에 연결했어요."])

    def test_cdp_reachable_checks_json_version_url(self):
        seen = {}

        class FakeResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_urlopen(url, timeout=None):
            seen["url"] = url
            seen["timeout"] = timeout
            return FakeResponse()

        with mock.patch.object(naver_click.urllib.request, "urlopen", side_effect=fake_urlopen):
            self.assertTrue(naver_click.cdp_reachable("http://127.0.0.1:9222"))
        self.assertEqual(seen["url"], "http://127.0.0.1:9222/json/version")
        self.assertLessEqual(seen["timeout"], 1.0)

    def test_cdp_reachable_false_when_urlopen_fails(self):
        for module in self.MODULES:
            with self.subTest(module=module.__name__):
                with mock.patch.object(module.urllib.request, "urlopen", side_effect=OSError("refused")):
                    self.assertFalse(module.cdp_reachable("http://127.0.0.1:9222"))

    def test_start_chrome_script_present(self):
        path = SCRIPTS_DIR / "start_chrome.sh"
        self.assertTrue(path.exists())
        text = path.read_text(encoding="utf-8")
        self.assertIn("http://127.0.0.1:9222/json/version", text)
        self.assertIn("--remote-debugging-port=9222", text)
        self.assertIn(".home_auto_chrome_cdp", text)
        self.assertIn("nohup", text)


# ------------------------------------------------------------
# naver_click.py — 네이버페이 포인트 잔액 조회·기록·메일
# ------------------------------------------------------------
def naver_click_sample_result(**overrides) -> dict:
    result = {
        "started_at": "2026-12-29T08:15:00+09:00",
        "finished_at": "2026-12-29T08:16:23+09:00",
        "elapsed": 83.0,
        "total": 17,
        "ok": 16,
        "failed": 1,
        "login_expired": 0,
        "failed_items": ["[3] TimeoutError: https://campaign2.naver.com/..."],
        "aborted": None,
        "error": None,
        "before": {
            "status": "ok",
            "balance": 12300,
            "url": "https://point.pay.naver.com/pc/main",
            "reason": "",
            "checked_at": "2026-12-29T08:15:03+09:00",
        },
        "after": {
            "status": "ok",
            "balance": 12500,
            "url": "https://point.pay.naver.com/pc/main",
            "reason": "",
            "checked_at": "2026-12-29T08:16:18+09:00",
        },
        "previous": {
            "balance": 12000,
            "date": "2026-12-28",
            "recorded_at": "2026-12-28T08:16:05+09:00",
        },
    }
    result.update(overrides)
    return result


class NaverPayBalanceParseTest(unittest.TestCase):
    def test_same_line_labels(self):
        self.assertEqual(naver_click.parse_npay_balance("보유 포인트 12,345원"), 12345)
        self.assertEqual(naver_click.parse_npay_balance("내 포인트: 0원"), 0)
        self.assertEqual(naver_click.parse_npay_balance("보유포인트 1,000,500원"), 1000500)
        self.assertEqual(naver_click.parse_npay_balance("Npay 포인트 7,700P"), 7700)
        self.assertEqual(naver_click.parse_npay_balance("포인트 잔액 3,300원"), 3300)

    def test_label_and_amount_on_next_line(self):
        raw = "\n".join(["홍길동님의 네이버페이", "보유 포인트", "12,345원", "포인트 내역"])
        self.assertEqual(naver_click.parse_npay_balance(raw), 12345)

    def test_amount_and_won_unit_split_lines(self):
        raw = "\n".join(["내 포인트", "9,876", "원"])
        self.assertEqual(naver_click.parse_npay_balance(raw), 9876)

    def test_ignores_other_point_amounts(self):
        raw = "\n".join(
            [
                "적립 예정 포인트 1,000원",
                "소멸 예정 포인트 500원",
                "최대 10,000원 적립 이벤트",
            ]
        )
        self.assertIsNone(naver_click.parse_npay_balance(raw))

    def test_does_not_take_other_amount_after_balance_label(self):
        raw = "\n".join(["보유 포인트", "적립 예정 포인트 1,000원", "12,345원"])
        self.assertIsNone(naver_click.parse_npay_balance(raw))

    def test_blank_or_unrelated_text_returns_none(self):
        for text in ("", "   ", "로그인 후 이용할 수 있어요", "포인트 200만원까지 보유 가능"):
            self.assertIsNone(naver_click.parse_npay_balance(text))


class _FakeBalanceResponse:
    status = 200


class _FakeBalancePage:
    def __init__(self, routes):
        self.routes = routes
        self.url = "about:blank"
        self._text = ""
        self.closed = False
        self.goto_calls = []

    def goto(self, url, wait_until=None, timeout=None):
        self.goto_calls.append((url, timeout))
        outcome = self.routes.get(url)
        if isinstance(outcome, Exception):
            raise outcome
        if isinstance(outcome, dict):
            self.url = outcome.get("url", url)
            self._text = outcome.get("text", "")
            return _FakeBalanceResponse()
        raise AssertionError(f"unexpected url: {url}")

    def locator(self, selector):
        if selector != "body":
            raise AssertionError(selector)
        page = self

        class _Loc:
            def inner_text(self, timeout=None):
                return page._text

        return _Loc()

    def wait_for_timeout(self, ms):
        pass

    def close(self):
        self.closed = True


class _FakeBalanceContext:
    def __init__(self, routes):
        self.routes = routes
        self.pages_created = []

    def new_page(self):
        page = _FakeBalancePage(self.routes)
        self.pages_created.append(page)
        return page


class NaverPayBalanceLookupTest(unittest.TestCase):
    URL1 = naver_click.NPAY_BALANCE_URLS[0]
    URL2 = naver_click.NPAY_BALANCE_URLS[1]

    def test_reads_balance_and_closes_own_tab(self):
        routes = {self.URL1: {"text": "내 포인트\n12,345원\n포인트 내역"}}
        ctx = _FakeBalanceContext(routes)
        with mock.patch.object(naver_click, "BALANCE_TEXT_WAIT_S", 0.0):
            result = naver_click.lookup_npay_balance(ctx, urls=(self.URL1, self.URL2))
        self.assertEqual(result["status"], naver_click.BALANCE_OK)
        self.assertEqual(result["balance"], 12345)
        self.assertEqual(result["url"], self.URL1)
        self.assertTrue(ctx.pages_created[0].closed)
        self.assertEqual([call[0] for call in ctx.pages_created[0].goto_calls], [self.URL1])

    def test_login_redirect_is_reported_as_session_expired(self):
        routes = {
            self.URL1: {
                "url": "https://nid.naver.com/nidlogin.login?url=http%3A%2F%2Fpoint.pay.naver.com%2Fpc%2Fmain",
                "text": "네이버 로그인",
            }
        }
        ctx = _FakeBalanceContext(routes)
        with mock.patch.object(naver_click, "BALANCE_TEXT_WAIT_S", 0.0):
            result = naver_click.lookup_npay_balance(ctx, urls=(self.URL1, self.URL2))
        self.assertEqual(result["status"], naver_click.BALANCE_LOGIN_EXPIRED)
        self.assertIsNone(result["balance"])
        self.assertEqual(naver_click.describe_balance_lookup(result), "조회 실패(세션 만료)")
        # 로그인 만료는 다음 후보 주소로 넘어가지 않고 바로 알립니다.
        self.assertEqual(len(ctx.pages_created[0].goto_calls), 1)
        self.assertTrue(ctx.pages_created[0].closed)

    def test_bridge_login_redirect_is_session_expired(self):
        routes = {
            self.URL1: {
                "url": "https://point.pay.naver.com/bridge/login?redirectUrl=x",
                "text": "로그인",
            }
        }
        ctx = _FakeBalanceContext(routes)
        result = naver_click.lookup_npay_balance(ctx, urls=(self.URL1,))
        self.assertEqual(result["status"], naver_click.BALANCE_LOGIN_EXPIRED)

    def test_falls_back_to_next_url_when_parse_fails(self):
        routes = {
            self.URL1: {"text": "네이버페이 포인트 홈"},
            self.URL2: {"text": "내 포인트\n8,800원"},
        }
        ctx = _FakeBalanceContext(routes)
        with mock.patch.object(naver_click, "BALANCE_TEXT_WAIT_S", 0.0):
            result = naver_click.lookup_npay_balance(ctx, urls=(self.URL1, self.URL2))
        self.assertEqual(result["status"], naver_click.BALANCE_OK)
        self.assertEqual(result["balance"], 8800)

    def test_all_candidates_unparseable_is_parse_failed_without_balance(self):
        routes = {url: {"text": "그냥 다른 화면"} for url in (self.URL1, self.URL2)}
        ctx = _FakeBalanceContext(routes)
        with mock.patch.object(naver_click, "BALANCE_TEXT_WAIT_S", 0.0):
            result = naver_click.lookup_npay_balance(ctx, urls=(self.URL1, self.URL2))
        self.assertEqual(result["status"], naver_click.BALANCE_PARSE_FAILED)
        self.assertIsNone(result["balance"])
        self.assertEqual(naver_click.describe_balance_lookup(result), "조회 실패(파싱 실패)")

    def test_navigation_errors_are_error_status(self):
        routes = {url: TimeoutError("slow") for url in (self.URL1, self.URL2)}
        ctx = _FakeBalanceContext(routes)
        with mock.patch.object(naver_click, "BALANCE_TEXT_WAIT_S", 0.0):
            result = naver_click.lookup_npay_balance(ctx, urls=(self.URL1, self.URL2))
        self.assertEqual(result["status"], naver_click.BALANCE_ERROR)
        self.assertIsNone(result["balance"])
        self.assertIn("접속 실패", naver_click.describe_balance_lookup(result))

    def test_login_text_without_balance_label_is_session_expired(self):
        routes = {self.URL1: {"text": "로그인 후 이용해 주세요"}}
        ctx = _FakeBalanceContext(routes)
        with mock.patch.object(naver_click, "BALANCE_TEXT_WAIT_S", 0.0):
            result = naver_click.lookup_npay_balance(ctx, urls=(self.URL1,))
        self.assertEqual(result["status"], naver_click.BALANCE_LOGIN_EXPIRED)


# ------------------------------------------------------------
# naver_click.py — 닫힌 탭 재사용(TargetClosedError) 회귀 방지
# ------------------------------------------------------------
class TargetClosedError(Exception):
    """Playwright 의 TargetClosedError 흉내 (클래스 이름을 그대로 씁니다)."""


class _CloseAwarePage:
    """is_closed() 와 'close' 이벤트를 지원하는 테스트용 페이지."""

    def __init__(self, name="page", routes=None):
        self.name = name
        self.closed = False
        self.listeners = {}
        self.init_scripts = []
        self.url = "about:blank"
        self.goto_calls = []
        self.body_text = ""
        self.page_title = ""
        self.routes = routes or {}
        self.fail_goto_once_with = None

    def on(self, event, handler):
        self.listeners.setdefault(event, []).append(handler)

    def is_closed(self):
        return self.closed

    def close(self):
        if self.closed:
            return
        self.closed = True
        for handler in list(self.listeners.get("close", [])):
            handler()

    def add_init_script(self, script=None, path=None):
        self.init_scripts.append(script)

    def goto(self, url, wait_until=None, timeout=None):
        if self.fail_goto_once_with is not None:
            exc = self.fail_goto_once_with
            self.fail_goto_once_with = None
            raise exc
        if self.closed:
            raise TargetClosedError("Target page, context or browser has been closed")
        self.goto_calls.append(url)
        outcome = self.routes.get(url)
        if isinstance(outcome, dict):
            self.url = outcome.get("url", url)
            self.body_text = outcome.get("text", "")
        else:
            self.url = url
            self.body_text = ""
        return _FakeBalanceResponse()

    def locator(self, selector):
        page = self

        class _Loc:
            def inner_text(self, timeout=None):
                return page.body_text

        return _Loc()

    def wait_for_timeout(self, ms):
        pass

    def title(self):
        return self.page_title


class _CloseAwareContext(FakeCdpContext):
    """_CloseAwarePage 를 만들어 주는 CDP 컨텍스트 흉내."""

    def __init__(self, pages=None, routes=None, fail_second_page_once=None):
        super().__init__(pages)
        self.routes = routes or {}
        self.fail_second_page_once = fail_second_page_once
        self.created = []

    def new_page(self, *args, **kwargs):
        page = _CloseAwarePage(f"script-page-{len(self.created) + 1}", routes=self.routes)
        if len(self.created) == 1 and self.fail_second_page_once is not None:
            page.fail_goto_once_with = self.fail_second_page_once
        self.created.append(page)
        self.new_pages.append(page)
        self._pages.append(page)
        return page


class _FakeSyncPlaywright:
    def __init__(self, p):
        self._p = p

    def __enter__(self):
        return self._p

    def __exit__(self, *exc):
        return False


class CdpClosedPageTest(unittest.TestCase):
    def test_closed_page_is_removed_from_pages_and_forgotten(self):
        ctx = _CloseAwareContext([FakeCdpPage("user-tab")])
        browser = FakeCdpBrowser([ctx])
        session = naver_click.CdpSession(browser, ctx)
        page = session.new_page()
        self.assertEqual(session.pages, [page])
        page.close()
        self.assertTrue(page.is_closed())
        self.assertEqual(session.pages, [])
        self.assertNotIn(page, session._own_pages)
        # 다음 탭 요청은 닫힌 탭이 아니라 새 탭을 받는다
        nxt = naver_click._get_open_page(session)
        self.assertIsNot(nxt, page)
        self.assertFalse(nxt.is_closed())
        self.assertEqual(session.pages, [nxt])

    def test_mock_page_without_is_closed_is_treated_as_open(self):
        ctx = FakeCdpContext([FakeCdpPage("user-tab")])
        browser = FakeCdpBrowser([ctx])
        session = naver_click.CdpSession(browser, ctx)
        page = session.new_page()  # FakeCdpPage 는 is_closed() 가 없다
        self.assertEqual(session.pages, [page])

    def test_get_open_page_skips_closed_and_opens_when_all_closed(self):
        closed = _CloseAwarePage("closed")
        closed.close()
        opened = _CloseAwarePage("open")

        class _Ctx:
            def __init__(self, pages):
                self.pages = list(pages)
                self.new_calls = 0

            def new_page(self):
                self.new_calls += 1
                return _CloseAwarePage("fresh")

        ctx = _Ctx([closed, opened])
        self.assertIs(naver_click._get_open_page(ctx), opened)
        self.assertEqual(ctx.new_calls, 0)

        ctx2 = _Ctx([closed])
        fresh = naver_click._get_open_page(ctx2)
        self.assertEqual(ctx2.new_calls, 1)
        self.assertEqual(fresh.name, "fresh")


class NaverClickMainFlowTest(unittest.TestCase):
    BALANCE_URL = naver_click.NPAY_BALANCE_URLS[0]

    def _run_main(self, ctx, tmpdir):
        urls = [f"https://campaign2.naver.com/click?n={i}" for i in range(1, 19)]
        urls_file = tmpdir / "urls.txt"
        urls_file.write_text("\n".join(urls) + "\n", encoding="utf-8")
        profile = tmpdir / "profile"
        profile.mkdir()
        browser = FakeCdpBrowser([ctx])
        fake = FakeCdpPlaywright(browser)
        logs = []
        with mock.patch.object(naver_click, "PROFILE_DIR", profile), \
                mock.patch.object(naver_click, "BALANCE_STATE_FILE", tmpdir / "state.json"), \
                mock.patch.object(naver_click, "COOKIES_BACKUP", tmpdir / "no_cookies.json"), \
                mock.patch.object(naver_click, "cdp_reachable", return_value=True), \
                mock.patch.object(naver_click, "sync_playwright", lambda: _FakeSyncPlaywright(fake)), \
                mock.patch.object(
                    naver_click, "make_logger", return_value=lambda m, echo=True: logs.append(m)
                ), \
                mock.patch.object(naver_click.time, "sleep"), \
                mock.patch.object(naver_click.random, "uniform", return_value=0.0):
            code = naver_click.main(
                [
                    "--urls",
                    str(urls_file),
                    "--source",
                    str(tmpdir / "no_source.txt"),
                    "--seconds",
                    "0",
                ]
            )
        return code, logs, urls, browser

    def test_lookup_balance_closed_tab_then_18_clicks_all_succeed(self):
        routes = {self.BALANCE_URL: {"text": "내 포인트\n12,340원"}}
        ctx = _CloseAwareContext([FakeCdpPage("user-tab")], routes)
        with tempfile.TemporaryDirectory() as tmp:
            code, logs, urls, browser = self._run_main(ctx, pathlib.Path(tmp))
        self.assertEqual(code, 0)
        # 잔액 조회용으로 연 첫 탭은 잔액 URL만 열고 닫혔고, 클릭은 두 번째 탭에서 18개를 모두 처리
        self.assertEqual(ctx.created[0].goto_calls, [self.BALANCE_URL])
        self.assertEqual(ctx.created[1].goto_calls, urls)
        self.assertTrue(any("완료: 성공 18 · 실패 0 · 로그인만료 0" in line for line in logs), logs)
        self.assertFalse(any("TargetClosedError" in line for line in logs))
        self.assertTrue(any("[잔액] 네이버페이 포인트 12,340원" in line for line in logs))

    def test_target_closed_error_mid_loop_retries_once_on_new_tab(self):
        routes = {self.BALANCE_URL: {"text": "보유 포인트 12,340원"}}
        ctx = _CloseAwareContext(
            [FakeCdpPage("user-tab")],
            routes,
            fail_second_page_once=TargetClosedError(
                "Target page, context or browser has been closed"
            ),
        )
        with tempfile.TemporaryDirectory() as tmp:
            code, logs, urls, browser = self._run_main(ctx, pathlib.Path(tmp))
        self.assertEqual(code, 0)
        self.assertTrue(any("TargetClosedError) → 새 탭에서 다시 시도" in line for line in logs))
        self.assertTrue(any("완료: 성공 18 · 실패 0 · 로그인만료 0" in line for line in logs), logs)
        # 문제가 있던 탭은 버려지고(goto 성공 기록 없음), 새로 연 세 번째 탭이 18개를 모두 처리
        self.assertEqual(ctx.created[1].goto_calls, [])
        self.assertEqual(ctx.created[2].goto_calls, urls)


class NaverPayBalanceDiagnosticTest(unittest.TestCase):
    URL1 = naver_click.NPAY_BALANCE_URLS[0]

    def test_parse_failed_log_has_short_sanitized_diagnostic(self):
        text = "\n".join(
            [
                "네이버페이 메인",
                "https://point.pay.naver.com/landing?token=SECRET123",
                "이벤트 최대 10,000원 적립",
                "포인트를 확인해 보세요",
                "안내 문구",
            ]
        )

        class _TitledPage(_FakeBalancePage):
            def title(self):
                return "네이버페이"

        class _TitledContext(_FakeBalanceContext):
            def new_page(self):
                page = _TitledPage(self.routes)
                self.pages_created.append(page)
                return page

        ctx = _TitledContext({self.URL1: {"text": text}})
        logs = []
        with mock.patch.object(naver_click, "BALANCE_TEXT_WAIT_S", 0.0):
            result = naver_click.lookup_npay_balance(ctx, log=logs.append, urls=(self.URL1,))
        self.assertEqual(result["status"], naver_click.BALANCE_PARSE_FAILED)
        self.assertIsNone(result["balance"])
        line = logs[0]
        self.assertIn("[잔액] 파싱 실패 — ", line)
        self.assertIn('title="네이버페이"', line)
        self.assertIn("이벤트 최대 10,000원 적립", line)
        self.assertIn("포인트를 확인해 보세요", line)
        self.assertNotIn("안내 문구", line)
        # URL 쿼리 토큰·긴 토큰 문자열은 로그에 남기지 않는다
        self.assertNotIn("SECRET123", line)
        self.assertNotIn("token=", line)
        self.assertNotIn("landing", line)
        diag = line.split(" | ", 1)[1]
        self.assertLessEqual(len(diag), naver_click.BALANCE_DIAG_MAX_CHARS)

    def test_diagnostic_is_capped_at_120_chars(self):
        long_line = "포인트 " + ("가나 다라 마바 사아 " * 12) + "원"
        text = long_line + "\n" + long_line

        class _LongTitlePage(_FakeBalancePage):
            def title(self):
                return "제목 " * 60

        class _LongTitleContext(_FakeBalanceContext):
            def new_page(self):
                page = _LongTitlePage(self.routes)
                self.pages_created.append(page)
                return page

        ctx = _LongTitleContext({self.URL1: {"text": text}})
        logs = []
        with mock.patch.object(naver_click, "BALANCE_TEXT_WAIT_S", 0.0):
            result = naver_click.lookup_npay_balance(ctx, log=logs.append, urls=(self.URL1,))
        self.assertEqual(result["status"], naver_click.BALANCE_PARSE_FAILED)
        diag = logs[0].split(" | ", 1)[1]
        self.assertLessEqual(len(diag), naver_click.BALANCE_DIAG_MAX_CHARS)
        self.assertTrue(diag.endswith("…"))

    def test_parse_failed_without_title_method_still_logs(self):
        ctx = _FakeBalanceContext({self.URL1: {"text": "그냥 다른 화면"}})
        logs = []
        with mock.patch.object(naver_click, "BALANCE_TEXT_WAIT_S", 0.0):
            result = naver_click.lookup_npay_balance(ctx, log=logs.append, urls=(self.URL1,))
        self.assertEqual(result["status"], naver_click.BALANCE_PARSE_FAILED)
        self.assertIn("[잔액] 파싱 실패 — ", logs[0])


class NaverPayBalanceStateTest(unittest.TestCase):
    def test_save_and_load_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / ".home_auto_npay_balance.json"
            self.assertTrue(
                naver_click.save_balance_state(
                    12345,
                    date="2026-12-29",
                    recorded_at="2026-12-29T08:16:00+09:00",
                    before=12000,
                    path=path,
                )
            )
            state = naver_click.load_balance_state(path)
        self.assertEqual(state["balance"], 12345)
        self.assertEqual(state["date"], "2026-12-29")
        self.assertEqual(state["recorded_at"], "2026-12-29T08:16:00+09:00")
        self.assertEqual(state["before"], 12000)

    def test_load_missing_or_broken_returns_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            self.assertEqual(naver_click.load_balance_state(base / "missing.json"), {})
            broken = base / "broken.json"
            broken.write_text("{not json", encoding="utf-8")
            self.assertEqual(naver_click.load_balance_state(broken), {})
            bad = base / "bad.json"
            bad.write_text(json.dumps({"balance": "abc"}), encoding="utf-8")
            self.assertEqual(naver_click.load_balance_state(bad), {})
            str_balance = base / "str.json"
            str_balance.write_text(
                json.dumps({"balance": "12,345", "date": "2026-12-28"}), encoding="utf-8"
            )
            self.assertEqual(naver_click.load_balance_state(str_balance)["balance"], 12345)

    def test_format_signed_won(self):
        self.assertEqual(naver_click.format_signed_won(200), "+200원")
        self.assertEqual(naver_click.format_signed_won(-150), "-150원")
        self.assertEqual(naver_click.format_signed_won(0), "0원")
        self.assertEqual(naver_click.format_signed_won(None), "비교 불가")

    def test_describe_balance_lookup(self):
        self.assertEqual(naver_click.describe_balance_lookup({}), "미실행")
        self.assertEqual(
            naver_click.describe_balance_lookup({"status": "ok", "balance": 12345}), "12,345원"
        )
        self.assertEqual(
            naver_click.describe_balance_lookup({"status": "login_expired"}),
            "조회 실패(세션 만료)",
        )
        self.assertEqual(
            naver_click.describe_balance_lookup({"status": "parse_failed"}),
            "조회 실패(파싱 실패)",
        )


class NaverClickMailFormatTest(unittest.TestCase):
    NOW = dt.datetime(2026, 12, 29, 8, 16, 23, tzinfo=KST)

    def test_subject_with_balance(self):
        result = naver_click_sample_result()
        self.assertEqual(
            naver_click.build_mail_subject(result, self.NOW),
            "[네이버페이] 2026-12-29 클릭 적립 결과 (잔액 12,500원)",
        )

    def test_subject_uses_kst_date(self):
        result = naver_click_sample_result()
        utc_when = dt.datetime(2026, 12, 28, 15, 30, tzinfo=dt.timezone.utc)  # KST 12/29 00:30
        self.assertEqual(
            naver_click.build_mail_subject(result, utc_when),
            "[네이버페이] 2026-12-29 클릭 적립 결과 (잔액 12,500원)",
        )

    def test_subject_parse_failed_and_expired(self):
        failed = naver_click_sample_result(
            before={"status": "parse_failed"},
            after={"status": "parse_failed"},
        )
        self.assertEqual(
            naver_click.build_mail_subject(failed, self.NOW),
            "[네이버페이] 2026-12-29 클릭 적립 결과 (잔액 조회 실패)",
        )
        expired = naver_click_sample_result(
            before={"status": "ok", "balance": 12300},
            after={"status": "login_expired", "balance": None},
        )
        self.assertEqual(
            naver_click.build_mail_subject(expired, self.NOW),
            "[네이버페이] 2026-12-29 클릭 적립 결과 (로그인 세션 만료)",
        )
        click_expired = naver_click_sample_result(
            before={"status": "parse_failed"},
            after={"status": "parse_failed"},
            login_expired=2,
        )
        self.assertEqual(
            naver_click.build_mail_subject(click_expired, self.NOW),
            "[네이버페이] 2026-12-29 클릭 적립 결과 (로그인 세션 만료)",
        )

    def test_body_contains_counts_balances_deltas_and_failures(self):
        result = naver_click_sample_result()
        body = naver_click.build_mail_body(result, self.NOW)
        self.assertIn("네이버페이 적립 링크 자동 클릭 결과입니다.", body)
        self.assertIn("· 실행 시각: 2026-12-29 08:15:00 ~ 08:16:23 (KST) · 83초", body)
        self.assertIn("· 링크: 총 17개 · 성공 16 · 실패 1 · 로그인만료 0", body)
        self.assertIn("· 클릭 전: 12,300원", body)
        self.assertIn("· 클릭 후: 12,500원", body)
        self.assertIn("· 이번 실행 전→후: +200원", body)
        self.assertIn("· 직전 기록 대비: +500원 (직전 기록 12,000원 · 2026-12-28 08:16)", body)
        self.assertIn("[실패 항목]", body)
        self.assertIn("· [3] TimeoutError: https://campaign2.naver.com/...", body)
        self.assertIn("맥북 naver_click.py --mail 자동 발송 · 2026-12-29 08:16:23 (KST)", body)
        self.assertTrue(body.endswith("\n"))

    def test_body_negative_delta_and_first_record(self):
        first = naver_click_sample_result(previous={})
        body = naver_click.build_mail_body(first, self.NOW)
        self.assertIn("· 직전 기록 대비: 첫 기록 (비교할 직전 기록 없음)", body)
        down = naver_click_sample_result(
            before={"status": "ok", "balance": 12600},
            after={"status": "ok", "balance": 12500},
            previous={"balance": 12600, "date": "2026-12-28"},
        )
        body2 = naver_click.build_mail_body(down, self.NOW)
        self.assertIn("· 이번 실행 전→후: -100원", body2)
        self.assertIn("· 직전 기록 대비: -100원 (직전 기록 12,600원 · 2026-12-28)", body2)

    def test_body_after_lookup_failed_uses_before_balance_for_delta(self):
        result = naver_click_sample_result(after={"status": "parse_failed", "balance": None})
        body = naver_click.build_mail_body(result, self.NOW)
        self.assertIn("· 클릭 후: 조회 실패(파싱 실패)", body)
        self.assertIn("· 이번 실행 전→후: 비교 불가", body)
        self.assertIn(
            "· 직전 기록 대비: +300원 (직전 기록 12,000원 · 2026-12-28 08:16 · 클릭 전 잔액 기준)",
            body,
        )

    def test_body_login_expired_has_relogin_guide_and_abort_reason(self):
        expired = naver_click_sample_result(
            before={"status": "login_expired"},
            after={"status": "login_expired"},
            login_expired=2,
            ok=0,
            failed=0,
            failed_items=[],
        )
        body = naver_click.build_mail_body(expired, self.NOW)
        self.assertIn("· 클릭 전: 조회 실패(세션 만료)", body)
        self.assertIn("· 클릭 후: 조회 실패(세션 만료)", body)
        self.assertIn("· 직전 기록 대비: 비교 불가", body)
        self.assertIn("python3 login_once.py", body)
        aborted = naver_click_sample_result(
            aborted="실행할 링크가 없어요.",
            before={},
            after={},
            total=0,
            ok=0,
            failed=0,
            failed_items=[],
        )
        body2 = naver_click.build_mail_body(aborted, self.NOW)
        self.assertIn("· 실행 중단: 실행할 링크가 없어요.", body2)
        self.assertIn("· 클릭 전: 미실행", body2)
        self.assertIn("· 클릭 후: 미실행", body2)

    def test_telegram_summary_has_balance_line_and_keeps_old_fields(self):
        result = naver_click_sample_result()
        summary = naver_click.build_telegram_summary(result, "2026-12-29")
        self.assertIn("✅ 자동 /click 완료 (일부 실패) (2026-12-29 ", summary)
        self.assertIn("성공 16 · 실패 1 · 로그인만료 0 · 83초", summary)
        self.assertIn(
            "💰 네이버페이 잔액: 12,500원 (이번 실행 전→후 +200원 · 직전 기록 대비 +500원)", summary
        )
        self.assertIn("실패 항목:", summary)
        expired = naver_click_sample_result(
            before={"status": "login_expired"},
            after={"status": "login_expired"},
            login_expired=2,
            ok=0,
            failed=0,
            failed_items=[],
        )
        summary2 = naver_click.build_telegram_summary(expired, "2026-12-29")
        self.assertIn("⚠️ 자동 /click 완료 (로그인 만료)", summary2)
        self.assertIn("💰 네이버페이 잔액: 조회 실패(세션 만료)", summary2)
        self.assertIn("start_chrome.sh 창에서 다시 로그인해 주세요.", summary2)
        abort = naver_click_sample_result(aborted="링크 목록 파일이 없어요: x", before={}, after={})
        summary3 = naver_click.build_telegram_summary(abort, "2026-12-29")
        self.assertEqual(summary3, "⚠️ 자동 /click 중단 (2026-12-29)\n링크 목록 파일이 없어요: x")


class NaverClickMailTest(unittest.TestCase):
    NOW = dt.datetime(2026, 12, 29, 8, 16, 23, tzinfo=KST)
    PW = "abcd efgh ijkl mnop"
    PW_NORMALIZED = "abcdefghijklmnop"

    def _paths(self, tmpdir: str) -> dict:
        base = pathlib.Path(tmpdir)
        return {
            "password_path": base / ".home_auto_gmail_app_pw.txt",
            "config_path": base / ".home_auto_gmail.json",
        }

    def _fake_smtp(self, created: list):
        class FakeSMTP:
            def __init__(self, host, port, context=None, timeout=None):
                self.host = host
                self.port = port
                self.logins = []
                self.sent = []
                created.append(self)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def login(self, user, password):
                self.logins.append((user, password))

            def send_message(self, message):
                self.sent.append(message)

        return FakeSMTP

    def test_sends_mail_with_shared_config_and_smtp(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self._paths(tmp)
            card_sms_check.save_app_password(self.PW, p["password_path"])
            created = []
            out = []
            result = naver_click_sample_result()
            with mock.patch.object(card_sms_check.smtplib, "SMTP_SSL", self._fake_smtp(created)):
                code = naver_click.send_click_mail(
                    result,
                    password_path=p["password_path"],
                    config_path=p["config_path"],
                    now=self.NOW,
                    log=out.append,
                )
        self.assertEqual(code, 0)
        self.assertEqual(len(created), 1)
        server = created[0]
        self.assertEqual((server.host, server.port), ("smtp.gmail.com", 465))
        self.assertEqual(server.logins, [("iloveshinji@gmail.com", self.PW_NORMALIZED)])
        self.assertEqual(len(server.sent), 1)
        message = server.sent[0]
        self.assertEqual(message["Subject"], "[네이버페이] 2026-12-29 클릭 적립 결과 (잔액 12,500원)")
        self.assertEqual(message["From"], "iloveshinji@gmail.com")
        self.assertEqual(message["To"], "iloveshinji@gmail.com")
        self.assertTrue(message["Date"])
        body = message.get_content()
        self.assertIn("· 클릭 후: 12,500원", body)
        self.assertIn("· 직전 기록 대비: +500원", body)
        self.assertTrue(
            any(
                "📧 전송: [네이버페이] 2026-12-29 클릭 적립 결과 (잔액 12,500원) → iloveshinji@gmail.com" in line
                for line in out
            )
        )

    def test_missing_app_password_returns_2_without_sending(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self._paths(tmp)
            out = []
            created = []
            with mock.patch.object(card_sms_check.smtplib, "SMTP_SSL", self._fake_smtp(created)):
                code = naver_click.send_click_mail(
                    naver_click_sample_result(),
                    password_path=p["password_path"],
                    config_path=p["config_path"],
                    now=self.NOW,
                    log=out.append,
                )
        self.assertEqual(code, 2)
        self.assertEqual(created, [])
        text = "\n".join(out)
        self.assertIn("Gmail 앱 비밀번호", text)
        self.assertIn("card_sms_check.py --setup-mail", text)

    def test_dry_run_previews_without_password_or_smtp(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self._paths(tmp)
            out = []
            created = []
            with mock.patch.object(card_sms_check.smtplib, "SMTP_SSL", self._fake_smtp(created)):
                code = naver_click.send_click_mail(
                    naver_click_sample_result(),
                    password_path=p["password_path"],
                    config_path=p["config_path"],
                    now=self.NOW,
                    log=out.append,
                    dry_run=True,
                )
        self.assertEqual(code, 0)
        self.assertEqual(created, [])
        text = "\n".join(out)
        self.assertIn(
            "[메일 미리보기 · 발송 안 함] [네이버페이] 2026-12-29 클릭 적립 결과 (잔액 12,500원) → iloveshinji@gmail.com",
            text,
        )
        self.assertIn("· 클릭 후: 12,500원", text)

    def test_to_and_config_precedence(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self._paths(tmp)
            card_sms_check.save_app_password(self.PW, p["password_path"])
            p["config_path"].write_text(
                json.dumps({"to": "config@example.com", "user": "me@gmail.com"}), encoding="utf-8"
            )
            sent = []
            code = naver_click.send_click_mail(
                naver_click_sample_result(),
                password_path=p["password_path"],
                config_path=p["config_path"],
                now=self.NOW,
                log=lambda message: None,
                send_func=lambda *args: sent.append(args),
            )
            self.assertEqual(code, 0)
            self.assertEqual(sent[0][2], "me@gmail.com")
            self.assertEqual(sent[0][3], "config@example.com")
            sent.clear()
            code = naver_click.send_click_mail(
                naver_click_sample_result(),
                to_arg="cli@example.com",
                password_path=p["password_path"],
                config_path=p["config_path"],
                now=self.NOW,
                log=lambda message: None,
                send_func=lambda *args: sent.append(args),
            )
        self.assertEqual(code, 0)
        self.assertEqual(sent[0][3], "cli@example.com")

    def test_send_failure_returns_1(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self._paths(tmp)
            out = []

            def fail(*args):
                raise smtplib.SMTPServerDisconnected("boom")

            code = naver_click.send_click_mail(
                naver_click_sample_result(),
                password="x" * 16,
                config_path=p["config_path"],
                now=self.NOW,
                log=out.append,
                send_func=fail,
            )
        self.assertEqual(code, 1)
        self.assertTrue(any("메일 발송 실패" in line for line in out))


class NaverClickCronTest(unittest.TestCase):
    OLD_NAVER_LINE = (
        "15 8 * * * cd /Users/brian/Downloads/macbook-automation && "
        "/Users/brian/.home_auto_venv/bin/python3 naver_click.py --notify >> logs/cron.log 2>&1"
    )
    CARD_LINE = (
        "* * * * * cd '/Users/brian/Downloads/macbook-automation' && '/usr/bin/python3' "
        "card_sms_check.py --mail >> logs/card_mail.log 2>&1"
    )
    ADPOST_LINE = (
        "20 9 * * * cd '/Users/brian/Downloads/macbook-automation' && '/usr/bin/python3' "
        "adpost_check.py --mail >> logs/adpost_mail.log 2>&1"
    )

    def test_build_cron_line_has_notify_and_mail(self):
        line = naver_click.build_click_cron_line(
            "15 8 * * *",
            pathlib.Path("/Users/brian/Downloads/macbook-automation"),
            "/Users/brian/.home_auto_venv/bin/python3",
        )
        self.assertEqual(
            line,
            "15 8 * * * cd /Users/brian/Downloads/macbook-automation && "
            "/Users/brian/.home_auto_venv/bin/python3 naver_click.py --notify --mail "
            ">> logs/cron.log 2>&1",
        )
        legacy = naver_click.build_click_cron_line(
            "15 8 * * *", pathlib.Path("/x"), "/usr/bin/python3", notify=True, mail=False
        )
        self.assertIn("naver_click.py --notify >>", legacy)
        self.assertNotIn("--mail", legacy)

    def test_merge_updates_only_naver_click_line_and_is_idempotent(self):
        existing = "\n".join(
            [self.CARD_LINE, self.OLD_NAVER_LINE, self.ADPOST_LINE, "0 3 * * * /bin/echo other"]
        )
        new_line = naver_click.build_click_cron_line(
            "15 8 * * *",
            "/Users/brian/Downloads/macbook-automation",
            "/Users/brian/.home_auto_venv/bin/python3",
        )
        merged = naver_click.merge_cron_lines(existing, new_line)
        lines = merged.strip().splitlines()
        self.assertEqual(len(lines), 4)
        self.assertEqual(lines[0], self.CARD_LINE)
        self.assertEqual(lines[1], self.ADPOST_LINE)
        self.assertEqual(lines[2], "0 3 * * * /bin/echo other")
        self.assertEqual(lines[3], new_line)
        self.assertIn("naver_click.py --notify --mail >> logs/cron.log 2>&1", lines[3])
        self.assertNotIn("naver_click.py --notify >>", merged)
        self.assertEqual(naver_click.merge_cron_lines(merged, new_line), merged)
        self.assertEqual(naver_click.merge_cron_lines("", new_line), new_line + "\n")

    def test_install_cron_roundtrip_keeps_other_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            existing = "\n".join([self.CARD_LINE, self.OLD_NAVER_LINE, self.ADPOST_LINE]) + "\n"
            state = {"crontab": existing}
            calls = []

            def fake_run(cmd, **kwargs):
                calls.append((cmd, kwargs))
                if cmd == ["crontab", "-l"]:
                    return types.SimpleNamespace(returncode=0, stdout=state["crontab"], stderr="")
                if cmd == ["crontab", "-"]:
                    state["crontab"] = kwargs["input"]
                    return types.SimpleNamespace(returncode=0, stdout="", stderr="")
                raise AssertionError(cmd)

            out = io.StringIO()
            with mock.patch.object(naver_click.subprocess, "run", side_effect=fake_run), \
                    mock.patch.object(naver_click, "HERE", pathlib.Path(tmp)), \
                    mock.patch.object(sys, "stdout", out):
                code = naver_click.install_cron()
            lines = state["crontab"].strip().splitlines()
        self.assertEqual(code, 0)
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[0], self.CARD_LINE)
        self.assertEqual(lines[1], self.ADPOST_LINE)
        self.assertTrue(lines[2].startswith("15 8 * * * cd "))
        self.assertIn("naver_click.py --notify --mail >> logs/cron.log 2>&1", lines[2])
        self.assertNotIn("naver_click.py --notify >>", state["crontab"])
        self.assertIn("--notify --mail 포함", out.getvalue())

    def test_main_install_cron_flag_does_not_run_click(self):
        with mock.patch.object(naver_click, "install_cron", return_value=0) as install, \
                mock.patch.object(naver_click, "load_url_text") as loader:
            code = naver_click.main(["--install-cron"])
        self.assertEqual(code, 0)
        install.assert_called_once_with("15 8 * * *", notify=True, mail=True)
        loader.assert_not_called()

    def test_main_dry_run_mail_on_missing_urls_previews_without_browser(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            out = io.StringIO()
            with mock.patch.object(naver_click, "HERE", base), \
                    mock.patch.object(naver_click, "BALANCE_STATE_FILE", base / ".home_auto_npay_balance.json"), \
                    mock.patch.object(card_sms_check, "GMAIL_CONFIG_FILE", base / "gmail.json"), \
                    mock.patch.object(naver_click, "sync_playwright") as pw, \
                    mock.patch.object(sys, "stdout", out):
                code = naver_click.main(
                    [
                        "--dry-run-mail",
                        "--urls",
                        str(base / "nope.txt"),
                        "--source",
                        str(base / "nope_src.txt"),
                    ]
                )
        self.assertEqual(code, 1)
        text = out.getvalue()
        self.assertIn("[메일 미리보기 · 발송 안 함] [네이버페이]", text)
        self.assertIn("· 실행 중단: 링크 목록 파일이 없어요", text)
        self.assertIn("(잔액 조회 실패)", text)
        pw.assert_not_called()



# ------------------------------------------------------------
# naver_blog_draft.py — GitHub Fastly CDN 캐시 방지
# ------------------------------------------------------------
class _FakeHttpResponse:
    def __init__(self, payload: bytes):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self) -> bytes:
        return self._payload


class NaverBlogDraftCacheBustTest(unittest.TestCase):
    SHA = "c55d90f6b5b0dd50f87c0b1d87cf36c83181d6bd"
    DRAFT = {
        "updated_at": "2026-12-29",
        "title": "엽닭 임시저장",
        "body": "본문",
        "tags": ["엽닭"],
        "images": [{"name": "01-main.jpg"}],
    }

    def test_add_cache_buster_uses_t_query_param(self):
        url = "https://raw.githubusercontent.com/brianmcnife/daily-link/main/naver-blog/draft.json"
        self.assertEqual(
            naver_blog_draft.add_cache_buster(url, ts=1700000000),
            url + "?t=1700000000",
        )
        # 이미 ?가 있으면 &t= 로 이어 붙입니다.
        self.assertEqual(
            naver_blog_draft.add_cache_buster(url + "?ref=x", ts=1700000000),
            url + "?ref=x&t=1700000000",
        )
        # 기존 t 값은 하나만 남깁니다.
        self.assertEqual(
            naver_blog_draft.add_cache_buster(url + "?t=1", ts=1700000000),
            url + "?t=1700000000",
        )
        # 로컬 경로는 건드리지 않습니다.
        self.assertEqual(naver_blog_draft.add_cache_buster("/tmp/draft.json", ts=1), "/tmp/draft.json")

    def test_add_cache_buster_defaults_to_now(self):
        now = 1767000000.9
        with mock.patch.object(naver_blog_draft.time, "time", return_value=now):
            got = naver_blog_draft.add_cache_buster("https://example.com/a.json")
        self.assertEqual(got, "https://example.com/a.json?t=1767000000")

    def test_pin_url_to_commit_rewrites_only_repo_main_urls(self):
        main_url = naver_blog_draft.RAW_BASE + "naver-blog/draft.json"
        self.assertEqual(
            naver_blog_draft.pin_url_to_commit(main_url, self.SHA),
            f"https://raw.githubusercontent.com/brianmcnife/daily-link/{self.SHA}/naver-blog/draft.json",
        )
        other = "https://example.com/main/naver-blog/draft.json"
        self.assertEqual(naver_blog_draft.pin_url_to_commit(other, self.SHA), other)
        self.assertEqual(naver_blog_draft.pin_url_to_commit(main_url, ""), main_url)

    def test_resolve_head_sha_reads_api_and_sends_no_cache_headers(self):
        seen = {}

        def fake_urlopen(request, timeout=None):
            seen["url"] = request.full_url
            seen["headers"] = request.headers
            return _FakeHttpResponse((self.SHA + "\n").encode())

        with mock.patch.object(naver_blog_draft.urllib.request, "urlopen", side_effect=fake_urlopen):
            sha = naver_blog_draft.resolve_head_sha()
        self.assertEqual(sha, self.SHA)
        self.assertTrue(seen["url"].startswith(naver_blog_draft.GH_API_COMMIT_URL + "?t="))
        self.assertEqual(seen["headers"].get("Cache-control"), "no-cache")
        self.assertEqual(seen["headers"].get("Pragma"), "no-cache")

    def test_resolve_head_sha_returns_empty_on_error_or_bad_answer(self):
        with mock.patch.object(naver_blog_draft.urllib.request, "urlopen", side_effect=OSError("offline")):
            self.assertEqual(naver_blog_draft.resolve_head_sha(), "")
        with mock.patch.object(
            naver_blog_draft.urllib.request,
            "urlopen",
            return_value=_FakeHttpResponse(b"not-a-sha"),
        ):
            self.assertEqual(naver_blog_draft.resolve_head_sha(), "")

    def test_load_draft_remote_pins_commit_sha_and_busts_cache(self):
        seen = []
        payload = json.dumps(self.DRAFT).encode("utf-8")

        def fake_urlopen(request, timeout=None):
            seen.append(request)
            return _FakeHttpResponse(payload)

        with mock.patch.object(naver_blog_draft.urllib.request, "urlopen", side_effect=fake_urlopen), \
                mock.patch.object(naver_blog_draft, "resolve_head_sha", return_value=self.SHA):
            draft, base = naver_blog_draft.load_draft(naver_blog_draft.DRAFT_URL)
        self.assertEqual(draft["title"], self.DRAFT["title"])
        self.assertEqual(
            base,
            f"https://raw.githubusercontent.com/brianmcnife/daily-link/{self.SHA}/naver-blog/draft.json",
        )
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].full_url, base + "?t=" + seen[0].full_url.rsplit("?t=", 1)[1])
        self.assertRegex(seen[0].full_url, r"\?t=\d{10}$")
        self.assertEqual(seen[0].headers.get("Cache-control"), "no-cache")
        self.assertEqual(seen[0].headers.get("Pragma"), "no-cache")

    def test_load_draft_remote_falls_back_to_timestamp_when_api_fails(self):
        seen = []
        payload = json.dumps(self.DRAFT).encode("utf-8")

        def fake_urlopen(request, timeout=None):
            seen.append(request)
            return _FakeHttpResponse(payload)

        with mock.patch.object(naver_blog_draft.urllib.request, "urlopen", side_effect=fake_urlopen), \
                mock.patch.object(naver_blog_draft, "resolve_head_sha", return_value=""):
            _, base = naver_blog_draft.load_draft(naver_blog_draft.DRAFT_URL)
        self.assertEqual(base, naver_blog_draft.DRAFT_URL)
        self.assertRegex(seen[0].full_url, r"^" + re.escape(naver_blog_draft.DRAFT_URL) + r"\?t=\d{10}$")

    def test_load_draft_with_empty_sha_skips_api_lookup(self):
        payload = json.dumps(self.DRAFT).encode("utf-8")
        with mock.patch.object(
            naver_blog_draft.urllib.request, "urlopen", return_value=_FakeHttpResponse(payload)
        ), mock.patch.object(naver_blog_draft, "resolve_head_sha") as api:
            naver_blog_draft.load_draft(naver_blog_draft.DRAFT_URL, sha="")
        api.assert_not_called()

    def test_relative_image_url_inherits_rewritten_commit_sha(self):
        payload = json.dumps(self.DRAFT).encode("utf-8")
        with mock.patch.object(
            naver_blog_draft.urllib.request, "urlopen", return_value=_FakeHttpResponse(payload)
        ):
            _, base = naver_blog_draft.load_draft(naver_blog_draft.DRAFT_URL, sha=self.SHA)
        images = naver_blog_draft.normalize_images(["01-main.jpg"], base)
        self.assertEqual(
            images[0]["url"],
            f"https://raw.githubusercontent.com/brianmcnife/daily-link/{self.SHA}/naver-blog/01-main.jpg",
        )

    def test_download_to_busts_image_url_cache(self):
        seen = []

        def fake_urlopen(request, timeout=None):
            seen.append(request)
            return _FakeHttpResponse(b"\xff\xd8jpeg")

        with tempfile.TemporaryDirectory() as tmp:
            dest = pathlib.Path(tmp) / "img" / "01-main.jpg"
            with mock.patch.object(naver_blog_draft.urllib.request, "urlopen", side_effect=fake_urlopen):
                size = naver_blog_draft.download_to(
                    "https://raw.githubusercontent.com/brianmcnife/daily-link/main/naver-blog/01-main.jpg",
                    dest,
                )
            self.assertEqual(size, 6)
            self.assertEqual(dest.read_bytes(), b"\xff\xd8jpeg")
        self.assertRegex(seen[0].full_url, r"01-main\.jpg\?t=\d{10}$")
        self.assertEqual(seen[0].headers.get("Cache-control"), "no-cache")
        self.assertEqual(seen[0].headers.get("Pragma"), "no-cache")


if __name__ == "__main__":
    unittest.main(verbosity=2)

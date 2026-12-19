#!/usr/bin/env python3
"""스크립트의 순수 함수·옵션 조립 부분을 화면(브라우저) 없이 시험합니다.

    python3 -m unittest discover -s tests -v

playwright 가 설치되지 않은 환경에서도 돌도록, import 전에 가짜 playwright 모듈을 넣습니다.
(스크립트들은 import 할 때 playwright 가 없으면 전용 venv 로 갈아타려 하므로)
"""
from __future__ import annotations

import importlib
import json
import os
import pathlib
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


if __name__ == "__main__":
    unittest.main(verbosity=2)

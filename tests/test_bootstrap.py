"""Synthetic startup and refresh tests. Never open a browser or contact a service."""
import asyncio
import pickle
import unittest
from contextlib import ExitStack, asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from reddrix import reddrix as sdk
from reddrix.exceptions import BootstrapError, FatalAntiBotBlockError


class BootstrapTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        patches = ExitStack()
        self.addCleanup(patches.close)
        self.manager = MagicMock()
        self.factory = patches.enter_context(patch.object(sdk, "AsyncCamoufox", return_value=self.manager))
        self.context = self.manager.__aenter__.return_value.new_context.return_value
        self.context.cookies.return_value = []
        self.page = self.context.new_page.return_value
        self.page.main_frame = object()
        self.page.goto.return_value = SimpleNamespace(status=200, headers={})
        self.page.expect_response = MagicMock(side_effect=self.expect_response)
        self.page.evaluate.side_effect = self.navigate
        self.page.locator = MagicMock(side_effect=self.locator)
        self.body, self.button = AsyncMock(), AsyncMock()
        self.body.inner_text.return_value = "Ready"
        self.button.is_visible.return_value = True
        self.response = self.document(200)
        self.client = patches.enter_context(patch.object(sdk, "Client"))
        self.scraper = sdk.Reddrix()

    def document(self, status, *, navigation=True):
        return SimpleNamespace(
            url=sdk.COOKIE_URL, status=status, headers={}, frame=self.page.main_frame,
            request=SimpleNamespace(is_navigation_request=lambda: navigation),
        )

    @asynccontextmanager
    async def expect_response(self, predicate, timeout):
        self.pending = asyncio.get_running_loop().create_future()
        yield SimpleNamespace(value=self.pending)
        self.assertTrue(predicate(self.pending.result()))

    async def navigate(self, expression, url):
        self.assertEqual(url, sdk.COOKIE_URL)
        self.pending.set_result(self.response)

    def locator(self, selector):
        self.page.wait_for_url.assert_awaited_with(
            self.response.url, wait_until="domcontentloaded", timeout=15000,
        )
        return {"body": self.body, "#login-button": self.button}[selector]

    async def assert_startup_error(self, stage, reason, *, status=None, retry_after=None, attempts=1):
        with self.assertRaises(BootstrapError) as caught:
            await self.scraper.start()
        error = caught.exception
        self.assertEqual((error.stage, error.reason), (stage, reason))
        self.assertEqual((error.status_code, error.retry_after), (status, retry_after))
        self.assertEqual(self.factory.call_count, attempts)
        return error

    async def test_only_main_document_responses_count(self):
        async with sdk.Reddrix(stealth=True):
            predicate = self.page.expect_response.call_args.args[0]
            self.assertFalse(predicate(self.document(302)))
            self.assertFalse(predicate(self.document(403, navigation=False)))
            child = self.document(403)
            child.frame = object()
            self.assertFalse(predicate(child))
            missing_frame = MagicMock(status=403, request=child.request)
            type(missing_frame).frame = PropertyMock(side_effect=sdk.Error("Frame unavailable"))
            self.assertFalse(predicate(missing_frame))

    def test_error_survives_a_pickle_round_trip(self):
        error = BootstrapError("reddit_navigation", "http_error", status_code=429, retry_after="120")
        restored = pickle.loads(pickle.dumps(error))
        self.assertIsInstance(restored, FatalAntiBotBlockError)
        self.assertEqual((restored.stage, restored.reason), ("reddit_navigation", "http_error"))
        self.assertEqual((restored.status_code, restored.retry_after), (429, "120"))
        self.assertEqual(str(restored), "Session bootstrap failed during reddit_navigation: http_error (HTTP 429)")

    async def test_http_denial_stops_before_dom_or_retries(self):
        self.response.status = 403
        error = await self.assert_startup_error("reddit_navigation", "http_error", status=403)
        self.assertIsInstance(error, FatalAntiBotBlockError)
        self.manager.__aexit__.assert_awaited_once()
        self.page.wait_for_url.assert_not_awaited()
        self.page.locator.assert_not_called()
        self.page.wait_for_selector.assert_not_awaited()

    async def test_rate_limit_without_retry_after_stops(self):
        self.response.status = 429
        await self.assert_startup_error("reddit_navigation", "http_error", status=429)

    async def test_unrelated_http_denial_is_not_reddit_evidence(self):
        self.response.url = "https://example.invalid/other"
        self.response.status = 403
        await self.assert_startup_error("reddit_navigation", "unexpected_destination")

    async def test_unavailable_then_ready_with_delayed_login(self):
        self.button.is_visible.return_value = False
        responses = iter([self.document(503), self.document(200)])

        async def navigate(expression, url):
            self.pending.set_result(next(responses))

        self.page.evaluate.side_effect = navigate
        async with self.scraper:
            self.assertTrue(self.scraper.started)
        self.assertEqual(self.factory.call_count, 2)
        self.assertEqual(self.manager.__aexit__.await_count, 2)
        self.page.wait_for_selector.assert_awaited_once_with("#login-button", timeout=15000)

    async def test_unavailable_with_retry_after_stops(self):
        self.response.status = 503
        self.response.headers["retry-after"] = "120"
        await self.assert_startup_error("reddit_navigation", "http_error", status=503, retry_after="120")

    async def test_unavailable_exhausts_budget_and_reports_http_status(self):
        self.response.status = 503
        await self.assert_startup_error("reddit_navigation", "http_error", status=503, attempts=sdk.MAX_COOKIE_RETRIES)
        self.assertEqual(self.manager.__aexit__.await_count, sdk.MAX_COOKIE_RETRIES)

    async def test_missing_initial_document_prevents_click(self):
        self.page.goto.return_value = None
        await self.assert_startup_error("initial_navigation", "missing_document")
        self.page.evaluate.assert_not_awaited()

    async def test_initial_page_rate_limit_prevents_click(self):
        self.page.goto.return_value = SimpleNamespace(status=429, headers={"retry-after": "60"})
        await self.assert_startup_error("initial_navigation", "http_error", status=429, retry_after="60")
        self.page.evaluate.assert_not_awaited()

    async def test_rate_limit_during_refresh(self):
        await self.scraper.start()
        self.response.status = 429
        self.response.headers["retry-after"] = "120"
        with self.assertRaises(BootstrapError) as caught:
            await self.scraper.refresh_cookies()
        self.assertEqual(caught.exception.status_code, 429)
        self.assertEqual(caught.exception.retry_after, "120")
        self.assertFalse(self.scraper.cookie_renewal_in_progress)
        self.assertFalse(self.scraper.started)
        self.assertEqual(self.factory.call_count, 2)
        self.client.return_value.close.assert_called_once()
        self.assertEqual(self.manager.__aexit__.await_count, 2)

    async def test_explicit_block_message_without_login(self):
        self.body.inner_text.return_value = "Blocked by network security"
        self.button.is_visible.return_value = False
        await self.assert_startup_error("reddit_document", "network_security_message", status=200)
        self.page.wait_for_selector.assert_not_awaited()

    async def test_visible_login_on_normal_page_mentioning_a_challenge(self):
        self.body.inner_text.return_value = "Discussion of Prove Your Humanity prompts"
        async with self.scraper:
            self.assertTrue(self.scraper.started)
            await self.scraper.refresh_cookies()
        self.body.inner_text.assert_not_awaited()
        self.assertEqual(self.button.is_visible.await_count, 2)
        self.page.wait_for_selector.assert_not_awaited()
        self.assertEqual(self.manager.__aexit__.await_count, 2)

    async def test_timeout_retains_cause_without_copying_details_to_message(self):
        cause = PlaywrightTimeoutError("private text in the driver error")
        self.button.is_visible.return_value = False
        self.page.wait_for_selector.side_effect = cause
        error = await self.assert_startup_error("login_selector", "attempts_exhausted", attempts=sdk.MAX_COOKIE_RETRIES)
        self.assertIs(error.__cause__, cause)
        self.assertNotIn("private text", str(error))
        self.assertEqual(self.manager.__aexit__.await_count, sdk.MAX_COOKIE_RETRIES)

    async def test_launch_error_has_no_http_status(self):
        cause = ValueError("configuration")
        self.manager.__aenter__.side_effect = cause
        error = await self.assert_startup_error("browser", "attempts_exhausted", attempts=sdk.MAX_COOKIE_RETRIES)
        self.assertIs(error.__cause__, cause)
        self.manager.__aexit__.assert_not_awaited()
        self.page.goto.assert_not_awaited()

    async def test_cancelled_refresh_is_not_retried(self):
        await self.scraper.start()
        self.page.goto.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await self.scraper.refresh_cookies()
        self.assertFalse(self.scraper.cookie_renewal_in_progress)
        self.assertFalse(self.scraper.started)
        self.assertEqual(self.manager.__aexit__.await_count, 2)

    async def test_unexpected_refresh_error_invalidates_session_and_propagates(self):
        await self.scraper.start()
        failure = OSError("session failure")
        self.page.goto.side_effect = failure
        with self.assertRaises(OSError) as caught:
            await self.scraper.refresh_cookies()
        self.assertIs(caught.exception, failure)
        self.assertFalse(self.scraper.started)
        self.assertFalse(self.scraper.cookie_renewal_in_progress)
        self.assertEqual(self.manager.__aexit__.await_count, 2)
        self.client.return_value.close.assert_called_once()
        with self.assertRaises(sdk.NotInitializedError):
            await self.scraper.get("https://example.invalid/")
        with self.assertRaises(sdk.NotInitializedError):
            await self.scraper.post("https://example.invalid/")

    async def test_refresh_drops_stale_session_data(self):
        scraper = sdk.Reddrix(stealth=True)
        self.context.cookies.side_effect = [[{"name": "csrf_token", "value": "old"}], []]
        async with scraper:
            self.assertEqual(scraper._Reddrix__csrf_token, "old")
            await scraper.refresh_cookies()
            self.assertTrue(scraper.started)
            self.assertIsNone(scraper._Reddrix__csrf_token)
            self.assertEqual(scraper._Reddrix__cookies, [])
        self.assertIsNone(scraper._Reddrix__page)
        self.assertEqual(self.manager.__aexit__.await_count, 2)

    async def test_iterator_and_context_exit_close_the_browser_once(self):
        async with sdk.Reddrix(stealth=True) as scraper:
            self.assertEqual([item async for item in scraper.get_items()], [])
        self.manager.__aexit__.assert_awaited_once()

    async def test_transient_browser_failure_can_recover(self):
        self.page.goto.side_effect = [PlaywrightTimeoutError("timeout"), self.document(200)]
        async with self.scraper:
            self.assertTrue(self.scraper.started)
        self.assertEqual(self.factory.call_count, 2)

    async def test_queued_requests_fail_after_denied_refresh(self):
        await self.scraper.start()
        refreshing, release = asyncio.Event(), asyncio.Event()

        async def wait_for_refresh(url, **kwargs):
            refreshing.set()
            await release.wait()
            return self.document(403)

        self.page.goto.side_effect = wait_for_refresh
        refresh = asyncio.create_task(self.scraper.refresh_cookies())
        await asyncio.wait_for(refreshing.wait(), timeout=1)
        get = asyncio.create_task(self.scraper.get("https://example.invalid/"))
        post = asyncio.create_task(self.scraper.post("https://example.invalid/", json_data={"test": True}))
        await asyncio.sleep(0)
        self.assertFalse(get.done() or post.done())
        release.set()
        with self.assertRaises(BootstrapError):
            await refresh
        for request in (get, post):
            with self.assertRaises(sdk.NotInitializedError):
                await asyncio.wait_for(request, timeout=1)
        self.assertEqual(self.factory.call_count, 2)

    async def test_browser_mode_closes_on_denied_refresh(self):
        scraper = sdk.Reddrix(stealth=True)
        async with scraper:
            self.response.status = 403
            with self.assertRaises(BootstrapError):
                await scraper.refresh_cookies()
            self.assertFalse(scraper.started)
        self.assertEqual(self.manager.__aexit__.await_count, 2)
        self.client.assert_not_called()

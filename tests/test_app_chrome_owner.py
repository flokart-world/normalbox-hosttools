import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from normalbox import app_chrome_owner, browser
from normalbox.errors import CommandError
from normalbox.workspace import Workspace
from tests.grant_fixtures import make_grant

_TIMEOUT_IN_SEC = 5
_NO_WAIT_IN_SEC = 0
_POLL_INTERVAL_IN_SEC = 0.01
_HOOK_WAIT_TIMEOUT_IN_SEC = 30


class _FakeChrome:
    def __init__(self, *, shows_page=True, exits_on_close=True, exit_error=None, close_error=None):
        self.shows_page = shows_page
        self.close_started = threading.Event()
        self.close_allowed = threading.Event()
        self.close_allowed.set()
        self.page_checked = threading.Event()
        self.exited = threading.Event()
        self.exits_on_close = exits_on_close
        self.exit_error = exit_error
        self.close_error = close_error
        self.closes = []
        self.on_change = None

    def has_page(self):
        self.page_checked.set()
        return self.shows_page

    def has_exited(self):
        return self.exited.is_set()

    def exit(self):
        self.exited.set()
        if self.on_change:
            self.on_change()

    def wait(self):
        self.exited.wait(_TIMEOUT_IN_SEC)
        if self.exit_error:
            raise self.exit_error

    def close(self, *, timeout_in_seconds):
        self.closes.append(timeout_in_seconds)
        self.close_started.set()
        self.close_allowed.wait(_TIMEOUT_IN_SEC)
        if self.close_error:
            raise self.close_error
        if self.exits_on_close:
            self.exit()
        return self.exits_on_close


class ChromeRegistryTest(unittest.TestCase):
    def setUp(self):
        ws = Workspace(make_grant(name="my-ws", path=Path(tempfile.gettempdir()).resolve()))
        self.registry = app_chrome_owner._ChromeRegistry(ws=ws, warn=mock.Mock())
        self.chrome = _FakeChrome()
        self.addCleanup(self.chrome.exited.set)
        self.addCleanup(self.chrome.close_allowed.set)
        self.registry.hold(self.chrome)

    def test_close_each_closes_no_chrome_after_close_all(self):
        self.chrome.exits_on_close = False
        self.registry.close_all()
        self.registry.close_each([self.chrome])
        self.assertEqual(self.chrome.closes, [10])

    def test_close_each_leaves_a_chrome_that_another_call_closes(self):
        self.chrome.close_allowed.clear()
        closing_thread = threading.Thread(
            target=self.registry.close_each, args=([self.chrome],), daemon=True
        )
        closing_thread.start()
        self.assertTrue(self.chrome.close_started.wait(_TIMEOUT_IN_SEC))
        self.registry.close_each([self.chrome])
        self.chrome.close_allowed.set()
        closing_thread.join(_TIMEOUT_IN_SEC)
        self.assertEqual(self.chrome.closes, [10])

    def test_close_each_leaves_a_chrome_that_the_registry_does_not_hold(self):
        other_chrome = _FakeChrome()
        self.registry.close_each([other_chrome])
        self.assertEqual(other_chrome.closes, [])


class PagelessChromeCloserTest(unittest.TestCase):
    def close_each(self, chromes):
        self.events.append("the close starts")
        self.close_started.set()
        self.close_allowed.wait(_TIMEOUT_IN_SEC)
        self.closed_chromes.extend(chromes)
        self.events.append("the close ends")
        self.close_ended.set()

    def setUp(self):
        self.events = []
        self.closed_chromes = []
        self.close_allowed = threading.Event()
        self.close_allowed.set()
        self.addCleanup(self.close_allowed.set)
        self.close_started = threading.Event()
        self.close_ended = threading.Event()
        self.registry = mock.Mock(spec=app_chrome_owner._ChromeRegistry)
        self.registry.close_each.side_effect = self.close_each
        self.closer = app_chrome_owner._PagelessChromeCloser(self.registry)

    def test_closes_the_chromes_that_run_without_a_page(self):
        exited_chrome = _FakeChrome(shows_page=False)
        exited_chrome.exited.set()
        chrome_without_page = _FakeChrome(shows_page=False)
        self.registry.held_chromes.return_value = [
            _FakeChrome(),
            exited_chrome,
            chrome_without_page,
        ]
        self.closer.request_close()
        self.assertTrue(self.close_ended.wait(_TIMEOUT_IN_SEC))
        self.assertEqual(self.closed_chromes, [chrome_without_page])

    def test_serves_a_request_of_a_suspension_after_the_last_suspension_ends(self):
        self.registry.held_chromes.return_value = []
        with self.closer.suspend():
            with self.closer.suspend():
                self.closer.request_close()
                self.events.append("the inner suspension ends")
            self.events.append("the outer suspension ends")
        self.assertTrue(self.close_ended.wait(_TIMEOUT_IN_SEC))
        self.assertEqual(
            self.events,
            [
                "the inner suspension ends",
                "the outer suspension ends",
                "the close starts",
                "the close ends",
            ],
        )

    def request_close_without_a_thread(self):
        """Requests a close, and returns the function that the thread of the close would run."""
        with mock.patch.object(app_chrome_owner, "_start_daemon_thread") as start_thread:
            self.closer.request_close()
        (run_close,) = start_thread.call_args.args
        return run_close

    def test_a_suspension_starts_after_a_running_close_ends(self):
        self.registry.held_chromes.return_value = []
        run_close = self.request_close_without_a_thread()

        def end_the_close_during_the_wait(wait_has_ended):
            self.assertFalse(wait_has_ended())
            run_close()
            return wait_has_ended()

        # The test replaces the wait of this closer only, so that it can
        # check without a time limit that the suspension waits.
        with (
            mock.patch.object(
                self.closer._close_state_condition,
                "wait_for",
                side_effect=end_the_close_during_the_wait,
            ),
            self.closer.suspend(),
        ):
            self.events.append("the suspension starts")
        self.assertEqual(
            self.events, ["the close starts", "the close ends", "the suspension starts"]
        )

    def test_starts_no_close_during_a_suspension(self):
        self.registry.held_chromes.return_value = []
        with mock.patch.object(app_chrome_owner, "_start_daemon_thread") as start_thread:
            with self.closer.suspend():
                self.closer.request_close()
                start_thread.assert_not_called()
            start_thread.assert_called_once()

    def test_a_close_whose_thread_cannot_start_leaves_the_request_for_the_next_change(self):
        self.registry.held_chromes.return_value = []
        with (
            mock.patch.object(
                app_chrome_owner, "_start_daemon_thread", side_effect=RuntimeError("no thread")
            ),
            self.assertRaisesRegex(RuntimeError, "no thread"),
        ):
            self.closer.request_close()
        # The suspension would wait without an end if the closer had recorded
        # a running close.
        with self.closer.suspend():
            self.assertFalse(self.close_started.is_set())
        self.assertTrue(self.close_ended.wait(_TIMEOUT_IN_SEC))

    def test_a_suspension_starts_during_a_suspension_of_another_thread(self):
        other_suspension_started = threading.Event()
        other_suspension_may_end = threading.Event()
        self.addCleanup(other_suspension_may_end.set)

        def suspend():
            with self.closer.suspend():
                other_suspension_started.set()
                other_suspension_may_end.wait(_TIMEOUT_IN_SEC)

        threading.Thread(target=suspend, daemon=True).start()
        self.assertTrue(other_suspension_started.wait(_TIMEOUT_IN_SEC))
        suspended_too = threading.Event()

        def suspend_too():
            with self.closer.suspend():
                suspended_too.set()

        threading.Thread(target=suspend_too, daemon=True).start()
        self.assertTrue(suspended_too.wait(_TIMEOUT_IN_SEC))

    def test_serves_a_request_of_a_running_close_after_that_close(self):
        self.registry.held_chromes.return_value = []
        self.close_allowed.clear()
        self.closer.request_close()
        self.closer.request_close()
        self.closer.request_close()
        self.close_allowed.set()
        with self.closer.suspend():
            pass
        self.assertTrue(self.close_ended.wait(_TIMEOUT_IN_SEC))
        with self.closer.suspend():
            self.assertEqual(self.registry.close_each.call_count, 2)


def _make_exited_chrome():
    """Returns a Chrome that has exited, as a Chrome that gave its request to a running Chrome."""
    chrome = _FakeChrome(shows_page=False)
    chrome.exited.set()
    return chrome


class AppChromeOwnerTest(unittest.TestCase):
    def prepare(self, chrome):
        chrome.on_change = self.on_chrome_state_change
        self.addCleanup(chrome.exited.set)
        self.addCleanup(chrome.close_allowed.set)
        return chrome

    def start_without_window(self, *, on_state_change):
        self.on_chrome_state_change = on_state_change
        self.events.append("start windowless")
        if self.windowless_chromes:
            return self.prepare(self.windowless_chromes.pop(0))
        return _make_exited_chrome()

    def start_with_app_window(self, *, on_state_change):
        self.events.append("start window")
        return self.prepare(
            self.windowed_chromes.pop(0) if self.windowed_chromes else _FakeChrome()
        )

    def wait_for_all_hooks(self, *, timeout_in_seconds):
        self.events.append("wait for the hooks")
        return True

    def setUp(self):
        ws = Workspace(make_grant(name="my-ws", path=Path(tempfile.gettempdir()).resolve()))
        self.warnings = []
        self.events = []
        self.windowless_chromes = []
        self.windowed_chromes = []
        self.starter = mock.Mock(spec=browser.ChromeWithLinkHookStarter)
        self.starter.launcher = mock.Mock(ws=ws)
        self.starter.warn = self.warnings.append
        self.starter.all_hooks_work = mock.Mock()
        self.starter.all_hooks_work.wait.side_effect = self.wait_for_all_hooks
        self.starter.start_without_window.side_effect = self.start_without_window
        self.starter.start_with_app_window.side_effect = self.start_with_app_window
        self.app_chrome_owner = app_chrome_owner.AppChromeOwner(self.starter)

    def wait_until(self, condition_holds, failure_text):
        deadline = threading.Event()
        timer = threading.Timer(_TIMEOUT_IN_SEC, deadline.set)
        timer.start()
        self.addCleanup(timer.cancel)
        while not condition_holds():
            self.assertFalse(deadline.wait(_POLL_INTERVAL_IN_SEC), failure_text)

    def wait_until_no_chrome_runs(self):
        self.wait_until(lambda: not self.app_chrome_owner.any_running(), "a Chrome kept running")

    def open_window_with(self, chrome):
        """Opens a window that `chrome` shows."""
        self.windowed_chromes.append(chrome)
        self.app_chrome_owner.open_window()

    def start_to_close_a_chrome_without_a_page(self, chrome):
        """Makes the closer close `chrome`, and returns while the close waits."""
        self.open_window_with(chrome)
        chrome.close_allowed.clear()
        chrome.shows_page = False
        self.on_chrome_state_change()
        self.assertTrue(chrome.close_started.wait(_TIMEOUT_IN_SEC))

    def test_starts_the_chrome_with_the_window_after_the_wait_for_all_hooks(self):
        self.app_chrome_owner.open_window()
        self.assertEqual(self.events, ["start windowless", "wait for the hooks", "start window"])
        self.starter.all_hooks_work.wait.assert_called_once_with(
            timeout_in_seconds=_HOOK_WAIT_TIMEOUT_IN_SEC
        )
        self.assertTrue(self.app_chrome_owner.any_running())

    def test_starts_no_window_when_a_hook_does_not_work_in_time(self):
        chrome = _FakeChrome(shows_page=False)
        self.windowless_chromes.append(chrome)
        self.starter.all_hooks_work.wait.side_effect = None
        self.starter.all_hooks_work.wait.return_value = False
        with self.assertRaisesRegex(
            CommandError,
            "^normalbox opened no window of my-ws after a wait of"
            f" {_HOOK_WAIT_TIMEOUT_IN_SEC} seconds."
            " A Chrome of the workspace runs without a working link hook.",
        ):
            self.app_chrome_owner.open_window()
        self.starter.start_with_app_window.assert_not_called()
        self.wait_until_no_chrome_runs()
        self.assertEqual(chrome.closes, [10])

    def test_starts_no_window_when_the_chromes_are_closed_during_the_wait_for_the_hooks(self):
        chrome = _FakeChrome(shows_page=False)
        self.windowless_chromes.append(chrome)

        def close_all_during_the_wait(*, timeout_in_seconds):
            self.assertTrue(self.app_chrome_owner.close_all())
            return True

        self.starter.all_hooks_work.wait.side_effect = close_all_during_the_wait
        with self.assertRaises(app_chrome_owner.AppChromeGone):
            self.app_chrome_owner.open_window()
        self.starter.start_with_app_window.assert_not_called()
        self.assertEqual(chrome.closes, [10])

    def test_refuses_to_open_after_close_all(self):
        self.assertTrue(self.app_chrome_owner.close_all())
        with self.assertRaises(app_chrome_owner.AppChromeGone):
            self.app_chrome_owner.open_window()
        self.starter.start_without_window.assert_not_called()

    def test_closes_a_chrome_that_started_during_close_all_and_starts_no_window(self):
        chrome = _FakeChrome()

        def start_without_window(*, on_state_change):
            # A stop arrives while Chrome starts.
            self.assertTrue(self.app_chrome_owner.close_all())
            return chrome

        self.starter.start_without_window.side_effect = start_without_window
        with self.assertRaises(app_chrome_owner.AppChromeGone):
            self.app_chrome_owner.open_window()
        self.starter.start_with_app_window.assert_not_called()
        self.assertEqual(chrome.closes, [10])
        self.assertFalse(self.app_chrome_owner.any_running())
        self.assertEqual(self.warnings, [])

    def test_closes_a_chrome_without_a_page_after_a_window_that_cannot_open(self):
        chrome = _FakeChrome(shows_page=False)
        self.windowless_chromes.append(chrome)
        self.starter.start_with_app_window.side_effect = CommandError("cannot start chrome")
        with self.assertRaisesRegex(CommandError, "^cannot start chrome$"):
            self.app_chrome_owner.open_window()
        self.wait_until_no_chrome_runs()
        self.assertEqual(chrome.closes, [10])

    def test_an_open_that_fails_closes_only_the_chromes_without_a_page(self):
        chrome_without_page = _FakeChrome(shows_page=False)
        chrome_with_page = _FakeChrome()
        self.windowless_chromes.append(chrome_without_page)
        self.windowed_chromes.append(chrome_with_page)
        self.enterContext(
            mock.patch.object(app_chrome_owner, "_WINDOW_WAIT_TIMEOUT_IN_SECONDS", _NO_WAIT_IN_SEC)
        )
        with self.assertRaisesRegex(
            CommandError, f"^Chrome showed no window of my-ws in {_NO_WAIT_IN_SEC} seconds$"
        ):
            self.app_chrome_owner.open_window()
        self.assertTrue(chrome_without_page.exited.wait(_TIMEOUT_IN_SEC))
        self.assertEqual((chrome_without_page.closes, chrome_with_page.closes), ([10], []))

    def test_an_open_waits_for_its_chrome_without_a_page_while_another_one_has_a_page(self):
        self.open_window_with(_FakeChrome())
        chrome = _FakeChrome(shows_page=False)
        self.windowed_chromes.append(chrome)

        def exit_after_the_first_check():
            chrome.page_checked.wait(_TIMEOUT_IN_SEC)
            chrome.exit()

        threading.Thread(target=exit_after_the_first_check, daemon=True).start()
        self.app_chrome_owner.open_window()
        self.assertTrue(chrome.has_exited())
        self.assertEqual(chrome.closes, [])

    def test_an_open_waits_for_a_page_after_its_chromes_exit(self):
        chrome_of_an_earlier_open = _FakeChrome()
        self.open_window_with(chrome_of_an_earlier_open)
        chrome = _FakeChrome(shows_page=False)

        def close_the_last_window_and_start(*, on_state_change):
            # The closer is suspended during the start, so it does not close
            # the earlier Chrome.
            chrome_of_an_earlier_open.shows_page = False
            return self.prepare(chrome)

        self.starter.start_with_app_window.side_effect = close_the_last_window_and_start

        def exit_and_show_the_window_in_the_earlier_chrome():
            chrome.page_checked.wait(_TIMEOUT_IN_SEC)
            chrome.exit()
            chrome_of_an_earlier_open.shows_page = True
            self.on_chrome_state_change()

        threading.Thread(target=exit_and_show_the_window_in_the_earlier_chrome, daemon=True).start()
        self.app_chrome_owner.open_window()
        self.assertEqual((chrome.closes, chrome_of_an_earlier_open.closes), ([], []))

    def test_an_open_waits_for_a_page_that_appears_after_the_chromes_start(self):
        chrome = _FakeChrome(shows_page=False)
        self.windowed_chromes.append(chrome)

        def show_a_page_after_the_first_check():
            chrome.page_checked.wait(_TIMEOUT_IN_SEC)
            chrome.shows_page = True
            # The call waits until the open waits for the page, because both
            # use the same lock.
            self.on_chrome_state_change()

        threading.Thread(target=show_a_page_after_the_first_check, daemon=True).start()
        self.app_chrome_owner.open_window()
        self.assertEqual(chrome.closes, [])

    def test_open_fails_when_each_chrome_exits_without_a_window(self):
        chrome = _FakeChrome(shows_page=False)
        self.windowed_chromes.append(chrome)

        def exit_after_the_first_check():
            chrome.page_checked.wait(_TIMEOUT_IN_SEC)
            chrome.exit()

        threading.Thread(target=exit_after_the_first_check, daemon=True).start()
        with self.assertRaisesRegex(
            CommandError, "^each Chrome of my-ws exited before it showed a window$"
        ):
            self.app_chrome_owner.open_window()
        self.assertEqual(chrome.closes, [])

    def test_open_fails_when_close_all_runs_during_the_wait_for_the_window(self):
        chrome = _FakeChrome(shows_page=False)

        def close_all_after_the_first_check():
            chrome.page_checked.wait(_TIMEOUT_IN_SEC)
            self.app_chrome_owner.close_all()

        closing_thread = threading.Thread(target=close_all_after_the_first_check, daemon=True)

        def start_with_app_window(*, on_state_change):
            closing_thread.start()
            return self.prepare(chrome)

        self.starter.start_with_app_window.side_effect = start_with_app_window
        with self.assertRaises(app_chrome_owner.AppChromeGone):
            self.app_chrome_owner.open_window()
        closing_thread.join(_TIMEOUT_IN_SEC)
        self.assertEqual(chrome.closes, [10])

    def test_suspends_the_closer_until_a_chrome_takes_the_window(self):
        events = []
        closer = mock.Mock(spec=app_chrome_owner._PagelessChromeCloser)
        closer.suspend.return_value.__enter__ = lambda *_: events.append("suspended")
        closer.suspend.return_value.__exit__ = lambda *_: events.append("not suspended")
        closer.request_close.side_effect = lambda: events.append("request")
        with mock.patch.object(app_chrome_owner, "_PagelessChromeCloser", return_value=closer):
            owner_with_mock_closer = app_chrome_owner.AppChromeOwner(self.starter)
        chrome = _FakeChrome(shows_page=False)
        self.windowless_chromes.append(chrome)

        def start_with_app_window(*, on_state_change):
            events.append("the starts end")
            chrome.shows_page = True
            on_state_change()
            return _make_exited_chrome()

        self.starter.start_with_app_window.side_effect = start_with_app_window
        owner_with_mock_closer.open_window()
        self.assertEqual(
            events, ["suspended", "the starts end", "request", "not suspended", "request"]
        )

    def test_closes_a_chrome_after_its_last_page_closes(self):
        chrome = _FakeChrome()
        self.open_window_with(chrome)
        chrome.shows_page = False
        self.on_chrome_state_change()
        self.wait_until_no_chrome_runs()
        self.assertEqual(chrome.closes, [10])

    def test_removes_a_chrome_that_exits_and_warns_about_a_failure(self):
        chrome = _FakeChrome(exit_error=CommandError("chrome exited with status 21"))
        self.open_window_with(chrome)
        chrome.exited.set()
        self.wait_until_no_chrome_runs()
        self.assertEqual(self.warnings, ["chrome exited with status 21"])

    def test_close_all_closes_each_chrome_and_reports_a_failure(self):
        chromes = [
            _FakeChrome(close_error=ValueError("closed pipe")),
            _FakeChrome(exits_on_close=False),
            _FakeChrome(),
        ]
        for chrome in chromes:
            self.open_window_with(chrome)
        self.assertFalse(self.app_chrome_owner.close_all())
        self.assertEqual([chrome.closes for chrome in chromes], [[10], [10], [10]])
        self.assertEqual(len(self.warnings), 2)
        self.assertIn(
            "cannot close Chrome of my-ws: ValueError('closed pipe'), so normalbox ended its"
            " process",
            self.warnings,
        )
        self.assertIn(
            "Chrome of my-ws did not exit in 10 seconds, so normalbox ended its process",
            self.warnings,
        )

    def test_close_all_waits_for_the_close_of_a_chrome_without_a_page(self):
        chrome = _FakeChrome()
        self.start_to_close_a_chrome_without_a_page(chrome)
        results = []
        closing_thread = threading.Thread(
            target=lambda: results.append(self.app_chrome_owner.close_all())
        )
        closing_thread.start()
        self.wait_until(self.app_chrome_owner._registry.is_closed, "close_all did not start")
        self.assertEqual(results, [])
        chrome.close_allowed.set()
        closing_thread.join(_TIMEOUT_IN_SEC)
        self.assertEqual((results, chrome.closes), ([True], [10]))

    def test_close_all_reports_a_chrome_without_a_page_that_did_not_exit_in_time(self):
        chrome = _FakeChrome(exits_on_close=False)
        self.start_to_close_a_chrome_without_a_page(chrome)
        chrome.close_allowed.set()
        self.assertFalse(self.app_chrome_owner.close_all())
        self.assertTrue(self.app_chrome_owner.any_running())
        self.assertEqual(
            (chrome.closes, self.warnings),
            ([10], ["Chrome of my-ws did not exit in 10 seconds, so normalbox ended its process"]),
        )


if __name__ == "__main__":
    unittest.main()

import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest import mock

from normalbox import link_hook, user_scopes
from tests import TESTS_ROOT
from tests.scopes import SYSTEMD_TIMEOUT_IN_SECONDS, ScopeTestCase, needs_systemd

APP_URL = "http://localhost:47100/"
APP_PAGE = "app-page"
NEW_PAGE = "new-page"
_TIMEOUT_IN_SEC = 5
READ_SIZE = 65536
REQUEST_ID = "request-1"
DOCUMENT_PATTERNS = {"patterns": [{"urlPattern": "*", "resourceType": "Document"}]}
ABORT = {"requestId": REQUEST_ID, "errorReason": "Aborted"}
CONTINUE = {"requestId": REQUEST_ID}
ACCEPTED = {"result": {}}
REJECTED = {"error": {"code": -32000, "message": "no"}}
# The reply of Chrome 158 to Target.getTargetInfo for a frame inside a page.
NOT_A_TARGET = {"error": {"code": -32602, "message": "No target with given id found"}}


# urlsplit rejects the host of the first URL, and the result of urlsplit
# rejects the port of the second URL.
UNPARSED_URLS = ("http://[x/", "http://example.com:99999/")


class _FakeChrome:
    def _close(self) -> None:
        if self._to_hook is not None:
            os.close(self._to_hook)
        os.close(self._from_hook)
        self._thread.join(_TIMEOUT_IN_SEC)

    def _run_hook(self) -> None:
        self._hook.run()

    def _open_url(self, url: str) -> None:
        self.opened.append(url)

    def _report_state(self) -> None:
        works = self._hook.works()
        if works == self._reported_works:
            self.has_page_reports.append(self._hook.has_page())
        else:
            self._reported_works = works
            self.works_reports.append(works)
            if not works and self.error_of_the_stop_report:
                raise self.error_of_the_stop_report

    def __init__(self, test: unittest.TestCase) -> None:
        to_hook_read, self._to_hook = os.pipe()
        self._from_hook, from_hook_write = os.pipe()
        self._reader = os.fdopen(to_hook_read, "rb")
        self._writer = os.fdopen(from_hook_write, "wb")
        self.opened: list[str] = []
        self.warnings: list[str] = []
        self.terminate_chrome = mock.Mock()
        self._reported_works = False
        self.error_of_the_stop_report: Exception | None = None
        self.works_reports: list[bool] = []
        self.has_page_reports: list[bool] = []
        self._hook = link_hook.LinkHook(
            from_chrome=self._reader,
            to_chrome=self._writer,
            app_url=APP_URL,
            open_url_in_default_browser=self._open_url,
            terminate_chrome=self.terminate_chrome,
            on_state_change=self._report_state,
            warn=self.warnings.append,
        )
        self.send_command = self._hook.send
        self._thread = threading.Thread(target=self._run_hook, daemon=True)
        self._pending = b""
        self._test = test
        test.addCleanup(self._close)

    def start(self) -> None:
        self._thread.start()

    def write(self, data: bytes) -> None:
        os.write(self._to_hook, data)

    def send(self, message: dict) -> None:
        self.write(json.dumps(message).encode() + b"\0")

    def receive(self) -> dict:
        while b"\0" not in self._pending:
            chunk = os.read(self._from_hook, READ_SIZE)
            if not chunk:
                self._test.fail("the hook closed the pipe")
            self._pending += chunk
        raw, self._pending = self._pending.split(b"\0", 1)
        return json.loads(raw)

    def expect(self, method: str, *, params=None) -> dict:
        message = self.receive()
        self._test.assertEqual(
            (message["method"], message["params"]), (method, {} if params is None else params)
        )
        return message

    def reply(self, reply: dict, *, method: str, params) -> None:
        self.send({"id": self.expect(method, params=params)["id"], **reply})

    def identify_frame(self, frame: str, *, reply: dict) -> None:
        self.reply(reply, method="Target.getTargetInfo", params={"targetId": frame})

    def close_pipe(self) -> None:
        os.close(self._to_hook)
        self._to_hook = None
        self._thread.join(_TIMEOUT_IN_SEC)
        self._test.assertFalse(self._thread.is_alive())

    def expect_closed(self) -> None:
        while b"\0" not in self._pending:
            chunk = os.read(self._from_hook, READ_SIZE)
            if not chunk:
                return
            self._pending += chunk
        self._test.fail(f"the hook sent {self._pending!r} more")

    def finish_hook(self) -> None:
        self.reply(ACCEPTED, method="Target.setDiscoverTargets", params={"discover": True})
        self.reply(ACCEPTED, method="Fetch.enable", params=DOCUMENT_PATTERNS)

    def announce(
        self,
        target_id,
        *,
        url,
        event="Target.targetCreated",
        target_type="page",
        attached=False,
    ):
        target_info = {"targetId": target_id, "type": target_type, "url": url, "attached": attached}
        self.send({"method": event, "params": {"targetInfo": target_info}})

    def destroy(self, target_id: str) -> None:
        self.send({"method": "Target.targetDestroyed", "params": {"targetId": target_id}})

    def send_paused_request(self, url: str, *, frame: str = NEW_PAGE) -> None:
        self.send(
            {
                "method": "Fetch.requestPaused",
                "params": {"requestId": REQUEST_ID, "frameId": frame, "request": {"url": url}},
            }
        )


class _FakeChromeWithUrlOpener(_FakeChrome):
    """A fake Chrome whose hook opens URLs with start_url_opener."""

    def __init__(self, *, test: unittest.TestCase, before_open: Callable[[str], None]) -> None:
        super().__init__(test)
        self._url_opener = link_hook.start_url_opener(
            before_open=before_open, warn=self.warnings.append
        )

    def _open_url(self, url: str) -> None:
        self._url_opener(url)


class LinkHookTest(unittest.TestCase):
    def setUp(self):
        self.chrome = _FakeChrome(self)
        self.chrome.start()
        self.chrome.finish_hook()
        self.chrome.announce(APP_PAGE, url=APP_URL)

    def test_opens_a_new_page_of_another_origin_in_the_default_browser(self):
        self.chrome.announce(NEW_PAGE, url="")
        self.chrome.send_paused_request("https://claude.ai/oauth?code=1")
        self.chrome.expect("Fetch.failRequest", params=ABORT)
        self.chrome.expect("Target.closeTarget", params={"targetId": NEW_PAGE})
        self.chrome.close_pipe()
        self.assertEqual(self.chrome.opened, ["https://claude.ai/oauth?code=1"])
        self.assertEqual(self.chrome.warnings, [])

    def test_reports_each_change_of_the_page_count_after_has_page_has_its_new_result(self):
        self.chrome.announce(NEW_PAGE, url="")
        self.chrome.destroy(NEW_PAGE)
        self.chrome.destroy(APP_PAGE)
        self.chrome.announce(NEW_PAGE, url="")
        self.chrome.close_pipe()
        self.assertEqual(self.chrome.has_page_reports, [True, True, True, False, True])

    def test_a_target_that_becomes_a_page_after_its_creation_is_a_page(self):
        # Chrome 159.0.8154.58 on Linux reported a window of DevTools in this way.
        self.chrome.announce("devtools-window", url="", target_type="other")
        self.chrome.announce(
            "devtools-window",
            url="devtools://devtools/bundled/devtools_app.html",
            event="Target.targetInfoChanged",
        )
        self.chrome.destroy(APP_PAGE)
        self.chrome.close_pipe()
        self.assertEqual(self.chrome.has_page_reports, [True, True, True])

    def test_a_target_that_is_not_a_page_is_no_page(self):
        self.chrome.announce("worker", url="", target_type="service_worker")
        self.chrome.destroy(APP_PAGE)
        self.chrome.close_pipe()
        self.assertEqual(self.chrome.has_page_reports, [True, False])

    def test_another_thread_can_send_on_the_connection_of_the_hook(self):
        replies = []
        sending_thread = threading.Thread(
            target=self.chrome.send_command,
            args=("Browser.close",),
            kwargs={"then": replies.append},
        )
        sending_thread.start()
        sending_thread.join(_TIMEOUT_IN_SEC)
        self.chrome.reply(REJECTED, method="Browser.close", params=None)
        self.chrome.close_pipe()
        self.assertEqual(replies, [{"id": mock.ANY, **REJECTED}])

    def test_a_send_after_the_pipe_ends_fails(self):
        self.chrome.close_pipe()
        with self.assertRaises(BrokenPipeError):
            self.chrome.send_command("Browser.close", then=mock.Mock())

    def test_opens_the_url_of_a_page_of_the_app_that_tries_to_leave_the_app(self):
        self.chrome.send_paused_request("https://example.com/", frame=APP_PAGE)
        self.chrome.expect("Fetch.failRequest", params=ABORT)
        self.chrome.expect("Target.closeTarget", params={"targetId": APP_PAGE})
        self.chrome.close_pipe()
        self.assertEqual(self.chrome.opened, ["https://example.com/"])
        self.assertEqual(self.chrome.warnings, [])

    def test_loads_a_blob_url_of_the_app(self):
        self.chrome.send_paused_request(f"blob:{APP_URL}7f1c", frame=APP_PAGE)
        self.chrome.expect("Fetch.continueRequest", params=CONTINUE)
        self.chrome.close_pipe()
        self.assertEqual(self.chrome.warnings, [])

    def test_closes_a_page_that_tries_to_load_a_blob_url_of_another_origin(self):
        blob_urls = ("blob:http://localhost:47101/7f1c", "blob:null/7f1c")
        for number, requested_url in enumerate(blob_urls):
            with self.subTest(requested_url):
                page = f"new-page-{number}"
                self.chrome.announce(page, url="")
                self.chrome.send_paused_request(requested_url, frame=page)
                self.chrome.expect("Fetch.failRequest", params=ABORT)
                self.chrome.expect("Target.closeTarget", params={"targetId": page})
        self.chrome.close_pipe()
        self.assertEqual(self.chrome.opened, [])
        self.assertEqual(
            self.chrome.warnings,
            [
                f"{unopened_url!r} was not opened, because only http and https links are opened"
                for unopened_url in blob_urls
            ],
        )

    def test_loads_a_document_of_the_app_in_any_frame(self):
        cases = {
            "http://localhost:47100/?folder=/w": APP_PAGE,
            "http://LOCALHOST:47100/x": NEW_PAGE,
        }
        for url, frame in cases.items():
            with self.subTest(url):
                self.chrome.send_paused_request(url, frame=frame)
                self.chrome.expect("Fetch.continueRequest", params=CONTINUE)
        self.chrome.close_pipe()
        self.assertEqual(self.chrome.opened, [])

    def test_loads_a_document_of_a_frame_that_is_not_a_page(self):
        iframe_target = {"result": {"targetInfo": {"type": "iframe"}}}
        for reply in (NOT_A_TARGET, iframe_target):
            with self.subTest(reply):
                self.chrome.send_paused_request("https://example.com/", frame="webview-frame")
                self.chrome.identify_frame("webview-frame", reply=reply)
                self.chrome.expect("Fetch.continueRequest", params=CONTINUE)
        self.chrome.close_pipe()
        self.assertEqual(self.chrome.opened, [])

    def test_stops_a_document_of_a_frame_that_chrome_cannot_identify(self):
        self.chrome.send_paused_request("https://example.com/", frame="unknown-frame")
        self.chrome.identify_frame("unknown-frame", reply=REJECTED)
        self.chrome.expect("Fetch.failRequest", params=ABORT)
        self.chrome.close_pipe()
        self.assertEqual(self.chrome.opened, [])
        self.assertEqual(
            self.chrome.warnings,
            [
                "'https://example.com/' was not loaded, because Chrome rejected the command that"
                " tells whether its frame is a page: 'no'"
            ],
        )

    def test_does_not_take_a_target_other_than_a_page_as_a_page(self):
        # The id of the target of an iframe in another process is also the id
        # of its frame.
        self.chrome.announce("webview-frame", url="", target_type="iframe")
        self.chrome.send_paused_request("https://example.com/", frame="webview-frame")
        self.chrome.identify_frame(
            "webview-frame", reply={"result": {"targetInfo": {"type": "iframe"}}}
        )
        self.chrome.expect("Fetch.continueRequest", params=CONTINUE)
        self.chrome.close_pipe()
        self.assertEqual(self.chrome.opened, [])

    def test_closes_a_page_that_chrome_announces_after_its_request(self):
        self.chrome.send_paused_request("https://example.com/")
        self.chrome.identify_frame(NEW_PAGE, reply={"result": {"targetInfo": {"type": "page"}}})
        self.chrome.expect("Fetch.failRequest", params=ABORT)
        self.chrome.expect("Target.closeTarget", params={"targetId": NEW_PAGE})
        self.chrome.close_pipe()
        self.assertEqual(self.chrome.opened, ["https://example.com/"])

    def test_opens_a_new_page_that_a_url_of_the_app_redirects_to_another_site(self):
        self.chrome.announce(NEW_PAGE, url="")
        self.chrome.send_paused_request(APP_URL)
        self.chrome.expect("Fetch.continueRequest", params=CONTINUE)
        self.chrome.send_paused_request("https://example.com/")
        self.chrome.expect("Fetch.failRequest", params=ABORT)
        self.chrome.expect("Target.closeTarget", params={"targetId": NEW_PAGE})
        self.chrome.close_pipe()
        self.assertEqual(self.chrome.opened, ["https://example.com/"])
        self.assertEqual(self.chrome.warnings, [])

    def test_opens_only_the_first_url_of_a_new_page(self):
        self.chrome.announce(NEW_PAGE, url="")
        self.chrome.send_paused_request("https://example.com/1")
        self.chrome.expect("Fetch.failRequest", params=ABORT)
        self.chrome.expect("Target.closeTarget", params={"targetId": NEW_PAGE})
        # Chrome can send another request of the page before the page ends.
        self.chrome.send_paused_request("https://example.com/2")
        self.chrome.expect("Fetch.failRequest", params=ABORT)
        self.chrome.send_paused_request(APP_URL)
        self.chrome.expect("Fetch.failRequest", params=ABORT)
        self.chrome.close_pipe()
        self.assertEqual(self.chrome.opened, ["https://example.com/1"])
        self.assertEqual(self.chrome.warnings, [])

    def test_closes_a_page_that_shows_another_site_without_a_request(self):
        cases = {"a page of the app": (APP_PAGE, APP_URL), "a new page": (NEW_PAGE, "about:blank")}
        for label, (page, first_url) in cases.items():
            with self.subTest(label):
                self.chrome.announce(page, url=first_url)
                self.chrome.announce(
                    page, url="https://example.com/shown", event="Target.targetInfoChanged"
                )
                self.chrome.expect("Target.closeTarget", params={"targetId": page})
                # The hook stops a later request of the page, and does not open
                # its URL.
                self.chrome.send_paused_request("https://example.com/next", frame=page)
                self.chrome.expect("Fetch.failRequest", params=ABORT)
                # A second report for the page sends no second command.
                self.chrome.announce(
                    page, url="https://example.com/shown", event="Target.targetInfoChanged"
                )
        self.chrome.close_pipe()
        self.assertEqual(self.chrome.opened, [])
        self.assertEqual(
            self.chrome.warnings,
            [
                "the page of 'https://example.com/shown' was closed, because the page showed the"
                " site without a request that the link hook can stop"
            ]
            * 2,
        )

    def test_closes_a_new_page_that_shows_the_url_of_its_creation_without_a_request(self):
        url = "https://example.com/"
        self.chrome.announce(NEW_PAGE, url=url)
        self.chrome.announce(NEW_PAGE, url=url, event="Target.targetInfoChanged")
        self.chrome.expect("Target.closeTarget", params={"targetId": NEW_PAGE})
        self.chrome.close_pipe()
        self.assertEqual(self.chrome.opened, [])
        self.assertEqual(
            self.chrome.warnings,
            [
                "the page of 'https://example.com/' was closed, because the page showed the site"
                " without a request that the link hook can stop"
            ],
        )

    def test_opens_the_url_of_a_new_page_that_a_devtools_client_attaches_to_before_the_request(
        self,
    ):
        url = "https://example.com/"
        self.chrome.announce(NEW_PAGE, url=url)
        self.chrome.announce(NEW_PAGE, url=url, event="Target.targetInfoChanged", attached=True)
        self.chrome.send_paused_request(url)
        self.chrome.expect("Fetch.failRequest", params=ABORT)
        self.chrome.expect("Target.closeTarget", params={"targetId": NEW_PAGE})
        self.chrome.close_pipe()
        self.assertEqual(self.chrome.opened, [url])
        self.assertEqual(self.chrome.warnings, [])

    def test_keeps_a_page_of_the_app_that_loads_its_url_again(self):
        self.chrome.announce(APP_PAGE, url=APP_URL, event="Target.targetInfoChanged")
        # The next command of the hook is for this request, so the hook
        # closed no page.
        self.chrome.send_paused_request(APP_URL, frame=APP_PAGE)
        self.chrome.expect("Fetch.continueRequest", params=CONTINUE)
        self.chrome.close_pipe()
        self.assertEqual(self.chrome.warnings, [])

    def test_keeps_a_page_when_a_devtools_client_attaches_during_a_paused_request(self):
        # Chrome then reports the URL of the paused request for the page.
        changed_event_name = "Target.targetInfoChanged"
        self.chrome.announce(
            APP_PAGE, url="https://example.com/", event=changed_event_name, attached=True
        )
        self.chrome.announce(
            APP_PAGE, url="https://example.com/", event=changed_event_name, attached=False
        )
        # The next command of the hook is for this request, so the hook
        # did not close the page for the events.
        self.chrome.send_paused_request("https://example.com/", frame=APP_PAGE)
        self.chrome.expect("Fetch.failRequest", params=ABORT)
        self.chrome.expect("Target.closeTarget", params={"targetId": APP_PAGE})
        self.chrome.close_pipe()
        self.assertEqual(self.chrome.warnings, [])

    def test_closes_a_page_that_shows_another_site_after_a_devtools_client_attached(self):
        changed_event_name = "Target.targetInfoChanged"
        self.chrome.announce(APP_PAGE, url=APP_URL, event=changed_event_name, attached=True)
        self.chrome.announce(
            APP_PAGE, url="https://example.com/", event=changed_event_name, attached=True
        )
        self.chrome.expect("Target.closeTarget", params={"targetId": APP_PAGE})
        self.chrome.close_pipe()
        self.assertEqual(
            self.chrome.warnings,
            [
                "the page of 'https://example.com/' was closed, because the page showed the site"
                " without a request that the link hook can stop"
            ],
        )

    def test_keeps_a_page_whose_new_url_is_not_another_site(self):
        for url in (APP_URL + "other", f"blob:{APP_URL}7f1c", "chrome://settings/", "about:blank"):
            with self.subTest(url):
                self.chrome.announce(APP_PAGE, url=url, event="Target.targetInfoChanged")
        # The next command of the hook is for this request, so the hook
        # closed no page.
        self.chrome.send_paused_request(APP_URL, frame=APP_PAGE)
        self.chrome.expect("Fetch.continueRequest", params=CONTINUE)
        self.chrome.close_pipe()
        self.assertEqual(self.chrome.warnings, [])

    def test_treats_another_port_or_scheme_as_another_origin(self):
        urls = ["http://localhost:47101/", "https://localhost:47100/", "http://127.0.0.1:47100/"]
        for url in urls:
            with self.subTest(url):
                self.chrome.announce(NEW_PAGE, url="")
                self.chrome.send_paused_request(url)
                self.chrome.expect("Fetch.failRequest", params=ABORT)
                self.chrome.expect("Target.closeTarget", params={"targetId": NEW_PAGE})
                self.chrome.destroy(NEW_PAGE)
        self.chrome.close_pipe()
        self.assertEqual(self.chrome.opened, urls)

    def test_follows_the_end_of_a_page(self):
        self.chrome.announce(NEW_PAGE, url="")
        # After the end of the page, its id is no longer a page.
        self.chrome.destroy(NEW_PAGE)
        self.chrome.send_paused_request("https://example.com/")
        self.chrome.identify_frame(NEW_PAGE, reply=NOT_A_TARGET)
        self.chrome.expect("Fetch.continueRequest", params=CONTINUE)

    def test_drops_a_url_with_a_scheme_other_than_http(self):
        self.chrome.announce(NEW_PAGE, url="")
        self.chrome.send_paused_request("ms-settings:privacy")
        self.chrome.expect("Fetch.failRequest", params=ABORT)
        self.chrome.expect("Target.closeTarget", params={"targetId": NEW_PAGE})
        self.chrome.close_pipe()
        self.assertEqual(self.chrome.opened, [])
        self.assertEqual(
            self.chrome.warnings,
            ["'ms-settings:privacy' was not opened, because only http and https links are opened"],
        )

    def test_closes_a_new_page_of_a_url_that_cannot_be_parsed_and_does_not_open_the_url(self):
        for number, url in enumerate(UNPARSED_URLS):
            with self.subTest(url):
                page = f"new-page-{number}"
                self.chrome.announce(page, url="")
                self.chrome.send_paused_request(url, frame=page)
                self.chrome.expect("Fetch.failRequest", params=ABORT)
                self.chrome.expect("Target.closeTarget", params={"targetId": page})
        self.chrome.close_pipe()
        self.assertEqual(self.chrome.opened, [])
        self.assertEqual(
            self.chrome.warnings,
            [
                f"{url!r} was not opened, because normalbox cannot read its scheme, its host and"
                " its port"
                for url in UNPARSED_URLS
            ],
        )
        self.chrome.terminate_chrome.assert_not_called()

    def test_closes_a_page_that_shows_a_url_that_cannot_be_parsed(self):
        for number, url in enumerate(UNPARSED_URLS):
            with self.subTest(url):
                page = f"new-page-{number}"
                self.chrome.announce(page, url="about:blank")
                self.chrome.announce(page, url=url, event="Target.targetInfoChanged")
                self.chrome.expect("Target.closeTarget", params={"targetId": page})
        self.chrome.close_pipe()
        self.assertEqual(self.chrome.opened, [])
        self.assertEqual(
            self.chrome.warnings,
            [
                f"the page of {url!r} was closed, because normalbox cannot read the scheme, the"
                " host and the port of the URL"
                for url in UNPARSED_URLS
            ],
        )
        self.chrome.terminate_chrome.assert_not_called()

    def test_reads_messages_that_are_split_or_joined(self):
        created_message = {
            "method": "Target.targetCreated",
            "params": {
                "targetInfo": {"targetId": NEW_PAGE, "type": "page", "url": "", "attached": False}
            },
        }
        raw = json.dumps(created_message).encode() + b"\0"
        self.chrome.write(raw[:10])
        self.chrome.write(raw[10:] + raw.replace(NEW_PAGE.encode(), b"other-page"))
        for frame in (NEW_PAGE, "other-page"):
            self.chrome.send_paused_request("https://example.com/", frame=frame)
            self.chrome.expect("Fetch.failRequest", params=ABORT)
            self.chrome.expect("Target.closeTarget", params={"targetId": frame})

    def test_ends_without_a_warning_when_chrome_closes_the_pipe(self):
        self.chrome.close_pipe()
        self.assertEqual(self.chrome.warnings, [])
        self.assertNotIn(False, self.chrome.works_reports)


class WorksTest(unittest.TestCase):
    def setUp(self):
        self.chrome = _FakeChrome(self)
        self.chrome.start()

    def accept_and_wait(self, command):
        self.chrome.send({"id": command["id"], **ACCEPTED})
        # The hook handles the messages in order, so it has handled the
        # reply above when it handles the reply of this command.
        handled = threading.Event()
        self.chrome.send_command("Browser.getVersion", then=lambda reply: handled.set())
        self.chrome.reply(ACCEPTED, method="Browser.getVersion", params=None)
        self.assertTrue(handled.wait(_TIMEOUT_IN_SEC))

    def test_starts_to_work_once_after_chrome_accepts_both_commands(self):
        discovery = self.chrome.expect("Target.setDiscoverTargets", params={"discover": True})
        interception = self.chrome.expect("Fetch.enable", params=DOCUMENT_PATTERNS)
        self.accept_and_wait(discovery)
        self.assertEqual(self.chrome.works_reports, [])
        self.accept_and_wait(interception)
        self.assertEqual(self.chrome.works_reports, [True])

    def test_does_not_start_to_work_after_the_hook_stopped(self):
        discovery = self.chrome.expect("Target.setDiscoverTargets", params={"discover": True})
        interception = self.chrome.expect("Fetch.enable", params=DOCUMENT_PATTERNS)
        self.chrome.send({"id": discovery["id"], **ACCEPTED})
        self.chrome.write(b"{\0")
        self.chrome.expect_closed()
        # The stopped hook still reads this reply.
        self.chrome.send({"id": interception["id"], **ACCEPTED})
        self.chrome.close_pipe()
        self.assertEqual(self.chrome.works_reports, [])

    def test_does_not_work_while_chrome_does_not_answer(self):
        self.chrome.expect("Target.setDiscoverTargets", params={"discover": True})
        self.chrome.expect("Fetch.enable", params=DOCUMENT_PATTERNS)
        self.chrome.close_pipe()
        self.assertEqual(self.chrome.works_reports, [])


class RejectedCommandTest(unittest.TestCase):
    def setUp(self):
        self.chrome = _FakeChrome(self)
        self.chrome.start()
        self.chrome.finish_hook()
        self.chrome.announce(NEW_PAGE, url="")

    def test_reports_a_rejected_load(self):
        self.chrome.send_paused_request(APP_URL)
        self.chrome.reply(REJECTED, method="Fetch.continueRequest", params=CONTINUE)
        self.chrome.close_pipe()
        self.assertEqual(
            self.chrome.warnings,
            ["Chrome rejected the command that loads 'http://localhost:47100/': 'no'"],
        )

    def test_reports_a_rejected_stop_and_close(self):
        self.chrome.send_paused_request("https://e/")
        self.chrome.reply(REJECTED, method="Fetch.failRequest", params=ABORT)
        self.chrome.reply(REJECTED, method="Target.closeTarget", params={"targetId": NEW_PAGE})
        self.chrome.close_pipe()
        self.assertEqual(
            self.chrome.warnings,
            [
                "Chrome rejected the command that stops the load of 'https://e/': 'no'",
                "Chrome rejected the command that closes the page of 'https://e/': 'no'",
            ],
        )


class LinkHookProblemTest(unittest.TestCase):
    def make_hook(self, *, reader, writer):
        self.warnings = []
        self.terminate_chrome = mock.Mock()
        return link_hook.LinkHook(
            from_chrome=reader,
            to_chrome=writer,
            app_url=APP_URL,
            open_url_in_default_browser=mock.Mock(),
            terminate_chrome=self.terminate_chrome,
            on_state_change=mock.Mock(),
            warn=self.warnings.append,
        )

    def test_refuses_the_url_of_an_app_that_cannot_be_parsed(self):
        for url in UNPARSED_URLS:
            with (
                self.subTest(url),
                self.assertRaisesRegex(ValueError, "^cannot parse the URL .* of the app$"),
            ):
                link_hook.LinkHook(
                    from_chrome=mock.Mock(),
                    to_chrome=mock.Mock(),
                    app_url=url,
                    open_url_in_default_browser=mock.Mock(),
                    terminate_chrome=mock.Mock(),
                    on_state_change=mock.Mock(),
                    warn=mock.Mock(),
                )

    def test_closes_chrome_when_chrome_rejects_a_command_that_the_hook_needs(self):
        cases = {
            "Chrome rejected the discovery of pages: no": (REJECTED, ACCEPTED),
            "Chrome rejected the interception of documents: no": (ACCEPTED, REJECTED),
        }
        for message, (discovery_reply, interception_reply) in cases.items():
            with self.subTest(message):
                chrome = _FakeChrome(self)
                chrome.start()
                chrome.reply(
                    discovery_reply, method="Target.setDiscoverTargets", params={"discover": True}
                )
                chrome.reply(interception_reply, method="Fetch.enable", params=DOCUMENT_PATTERNS)
                # The hook closes the input of Chrome, and sends no command
                # that ends the interception.
                chrome.expect_closed()
                chrome.close_pipe()
                self.assertEqual(
                    chrome.warnings,
                    [
                        "normalbox closes Chrome, because the link hook died:"
                        f" RuntimeError({message!r})"
                    ],
                )
                chrome.terminate_chrome.assert_called_once_with()
                self.assertEqual(chrome.works_reports, [])

    def test_closes_chrome_when_the_report_of_the_stop_fails(self):
        chrome = _FakeChrome(self)
        chrome.error_of_the_stop_report = RuntimeError("no report")
        chrome.start()
        chrome.finish_hook()
        chrome.write(b"{\0")
        chrome.expect_closed()
        chrome.close_pipe()
        self.assertEqual(
            chrome.warnings[0],
            "cannot report that the link hook stopped: RuntimeError('no report')",
        )
        chrome.terminate_chrome.assert_called_once_with()

    def test_closes_chrome_when_the_hook_fails(self):
        cases = {
            "not JSON": b"{\0",
            "unknown form": b'{"method": "Fetch.requestPaused", "params": {}}\0',
        }
        for label, data in cases.items():
            with self.subTest(label):
                chrome = _FakeChrome(self)
                chrome.start()
                chrome.finish_hook()
                chrome.write(data)
                chrome.expect_closed()
                chrome.close_pipe()
                self.assertEqual(len(chrome.warnings), 1)
                self.assertRegex(
                    chrome.warnings[0], "^normalbox closes Chrome, because the link hook died: "
                )
                chrome.terminate_chrome.assert_called_once_with()
                self.assertEqual(chrome.works_reports, [True, False])

    def test_refuses_a_command_after_it_closes_the_input_of_chrome(self):
        chrome = _FakeChrome(self)
        chrome.start()
        chrome.finish_hook()
        chrome.write(b"{\0")
        chrome.expect_closed()
        with self.assertRaises(BrokenPipeError):
            chrome.send_command("Browser.close", then=mock.Mock())

    def test_reads_the_pipe_to_its_end_after_it_closes_the_input_of_chrome(self):
        chrome = _FakeChrome(self)
        chrome.start()
        chrome.finish_hook()
        chrome.write(b"{\0")
        chrome.expect_closed()
        # Chrome can write until it exits. The drain drops the messages that
        # are not JSON objects.
        chrome.write(b"{\0" + b"1\0")
        chrome.announce(NEW_PAGE, url="https://example.com/")
        chrome.close_pipe()
        self.assertEqual(len(chrome.warnings), 1)
        chrome.terminate_chrome.assert_called_once_with()

    def test_reports_a_failure_of_the_drain_after_it_closes_the_input_of_chrome(self):
        # The first message is not JSON. The reply has no handler, so the
        # drain fails.
        reader = mock.Mock(**{"read1.side_effect": [b"{\0", b'{"id": 99}\0', b""]})
        hook = self.make_hook(reader=reader, writer=mock.Mock())
        hook.run()
        self.assertEqual(len(self.warnings), 2)
        self.assertRegex(
            self.warnings[0],
            "^normalbox closes Chrome, because the link hook died: JSONDecodeError",
        )
        self.assertEqual(
            self.warnings[1], "the link hook stopped reading the pipe of Chrome: KeyError(99)"
        )
        self.terminate_chrome.assert_called_once_with()

    def test_closes_the_input_of_chrome_after_a_read_error(self):
        reader = mock.Mock(**{"read1.side_effect": OSError("read failed")})
        writer = mock.Mock()
        hook = self.make_hook(reader=reader, writer=writer)
        hook.run()
        # The drain after the failure cannot read the pipe either.
        self.assertEqual(
            self.warnings,
            [
                "normalbox closes Chrome, because the link hook died: OSError('read failed')",
                "the link hook stopped reading the pipe of Chrome: OSError('read failed')",
            ],
        )
        writer.close.assert_called_once_with()
        self.terminate_chrome.assert_called_once_with()

    def test_asks_to_terminate_chrome_when_the_input_of_chrome_cannot_close(self):
        reader = mock.Mock(**{"read1.side_effect": [b"{\0", b""]})
        # A closed file accepts a second close.
        writer = mock.Mock(**{"close.side_effect": [OSError("flush failed"), None]})
        hook = self.make_hook(reader=reader, writer=writer)
        hook.run()
        self.assertEqual(len(self.warnings), 1)
        self.terminate_chrome.assert_called_once_with()

    def test_reads_the_pipe_to_its_end_when_the_request_to_terminate_chrome_fails(self):
        reader = mock.Mock(**{"read1.side_effect": [b"{\0", b""]})
        hook = self.make_hook(reader=reader, writer=mock.Mock())
        self.terminate_chrome.side_effect = RuntimeError("no thread")
        hook.run()
        self.assertEqual(len(self.warnings), 2)
        self.assertEqual(
            self.warnings[1], "cannot make sure that Chrome exits: RuntimeError('no thread')"
        )
        # The drain reads the end of the pipe, and closes the pipe.
        reader.close.assert_called_once_with()

    def test_reads_the_pipe_to_its_end_after_chrome_closes_its_input(self):
        reader = mock.Mock(**{"read1.return_value": b""})
        writer = mock.Mock(**{"flush.side_effect": BrokenPipeError()})
        hook = self.make_hook(reader=reader, writer=writer)
        hook.run()
        self.assertEqual(self.warnings, [])
        reader.read1.assert_called()
        reader.close.assert_called_once_with()
        writer.close.assert_called_once_with()
        self.terminate_chrome.assert_not_called()

    def test_closes_chrome_when_the_drain_fails_after_chrome_closes_its_input(self):
        cases = {
            # The reply has no handler.
            "KeyError(99)": [b'{"id": 99}\0', b""],
            "OSError('read failed')": OSError("read failed"),
        }
        for error, reads in cases.items():
            with self.subTest(error):
                reader = mock.Mock(**{"read1.side_effect": reads})
                writer = mock.Mock(**{"flush.side_effect": BrokenPipeError()})
                hook = self.make_hook(reader=reader, writer=writer)
                hook.run()
                self.assertEqual(
                    self.warnings,
                    [f"normalbox closes Chrome, because the link hook died: {error}"],
                )
                self.terminate_chrome.assert_called_once_with()

    def test_ends_without_a_warning_when_chrome_has_exited(self):
        chrome = _FakeChrome(self)
        # Chrome reads nothing, so the first command of the hook fails.
        os.close(chrome._from_hook)
        chrome._from_hook = os.open(os.devnull, os.O_RDONLY)
        chrome.start()
        chrome.close_pipe()
        self.assertEqual(chrome.warnings, [])


class StartUrlOpenerTest(unittest.TestCase):
    def test_opens_a_page_of_another_origin_with_xdg_open_after_before_open(self):
        events = []
        opened = threading.Event()

        def record_open(url, *, warn):
            events.append(("open", url))
            opened.set()

        chrome = _FakeChromeWithUrlOpener(
            test=self, before_open=lambda url: events.append(("before", url))
        )
        with mock.patch.object(
            link_hook, "open_in_default_browser", side_effect=record_open
        ) as open_in_default_browser:
            chrome.start()
            chrome.finish_hook()
            chrome.announce(NEW_PAGE, url="")
            chrome.send_paused_request("https://example.com/")
            self.assertTrue(opened.wait(_TIMEOUT_IN_SEC))
        open_in_default_browser.assert_called_once_with(
            "https://example.com/", warn=chrome.warnings.append
        )
        self.assertEqual(
            events, [("before", "https://example.com/"), ("open", "https://example.com/")]
        )

    def test_the_hook_answers_chrome_while_before_open_runs(self):
        before_open_started = threading.Event()
        release_before_open = threading.Event()

        def before_open(url):
            before_open_started.set()
            release_before_open.wait(_TIMEOUT_IN_SEC)

        opened = threading.Event()
        chrome = _FakeChromeWithUrlOpener(test=self, before_open=before_open)
        with mock.patch.object(
            link_hook, "open_in_default_browser", side_effect=lambda url, *, warn: opened.set()
        ):
            chrome.start()
            chrome.finish_hook()
            chrome.announce(APP_PAGE, url=APP_URL)
            chrome.announce(NEW_PAGE, url="")
            chrome.send_paused_request("https://example.com/")
            self.assertTrue(before_open_started.wait(_TIMEOUT_IN_SEC))
            chrome.expect("Fetch.failRequest", params=ABORT)
            chrome.expect("Target.closeTarget", params={"targetId": NEW_PAGE})
            chrome.announce(
                APP_PAGE, url="https://example.com/shown", event="Target.targetInfoChanged"
            )
            chrome.expect("Target.closeTarget", params={"targetId": APP_PAGE})
            # The thread of before_open must end its work before the patch ends.
            release_before_open.set()
            self.assertTrue(opened.wait(_TIMEOUT_IN_SEC))

    def test_opens_the_next_url_after_before_open_fails(self):
        opened = threading.Event()
        opened_urls = []

        def before_open(url):
            if url.endswith("/1"):
                raise RuntimeError("no relay")

        def record_open(url, *, warn):
            opened_urls.append(url)
            opened.set()

        chrome = _FakeChromeWithUrlOpener(test=self, before_open=before_open)
        with mock.patch.object(link_hook, "open_in_default_browser", side_effect=record_open):
            chrome.start()
            chrome.finish_hook()
            for page, url in (
                ("page-1", "https://example.com/1"),
                ("page-2", "https://example.com/2"),
            ):
                chrome.announce(page, url="")
                chrome.send_paused_request(url, frame=page)
            self.assertTrue(opened.wait(_TIMEOUT_IN_SEC))
        self.assertEqual(opened_urls, ["https://example.com/2"])
        self.assertEqual(
            chrome.warnings, ["'https://example.com/1' was not opened: RuntimeError('no relay')"]
        )


def _install_fake_opener(*, test: unittest.TestCase, script: str) -> Path:
    work_dir = Path(test.enterContext(tempfile.TemporaryDirectory()))
    opener = work_dir / "xdg-open"
    opener.write_text(script)
    opener.chmod(0o700)
    return work_dir


def _prepend_to_path(directory: Path) -> str:
    return f"{directory}{os.pathsep}{os.environ['PATH']}"


class OpenInDefaultBrowserTest(unittest.TestCase):
    def setUp(self):
        self.warnings = []

    def test_starts_xdg_open_in_its_own_session_and_scope(self):
        with (
            mock.patch.object(link_hook.subprocess, "Popen") as popen,
            mock.patch.object(link_hook.threading, "Thread") as thread,
        ):
            link_hook.open_in_default_browser("https://example.com/", warn=self.warnings.append)
        popen.assert_called_once_with(
            [
                "systemd-run",
                "--user",
                "--scope",
                "--collect",
                "--quiet",
                "--",
                "sh",
                "-c",
                link_hook._OPENER_SCRIPT,
                "sh",
                "https://example.com/",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            start_new_session=True,
        )
        thread.return_value.start.assert_called_once_with()
        self.assertEqual(self.warnings, [])

    def test_the_opener_script_does_not_pass_on_the_stderr_of_xdg_open(self):
        opener_dir = _install_fake_opener(test=self, script='#!/bin/sh\necho "noise for $1" >&2\n')
        search_path = _prepend_to_path(opener_dir)
        result = subprocess.run(
            ["sh", "-c", link_hook._OPENER_SCRIPT, "sh", "https://e/"],
            capture_output=True,
            text=True,
            env={**os.environ, "PATH": search_path},
            check=True,
        )
        self.assertEqual(result.stderr, "")

    def test_the_opener_script_reports_a_missing_xdg_open(self):
        empty_dir = self.enterContext(tempfile.TemporaryDirectory())
        process = subprocess.Popen(
            ["/bin/sh", "-c", link_hook._OPENER_SCRIPT, "sh", "https://e/"],
            stderr=subprocess.PIPE,
            text=True,
            env={**os.environ, "PATH": empty_dir},
        )
        link_hook._wait_for_opener(process=process, url="https://e/", warn=self.warnings.append)
        self.assertEqual(
            self.warnings, ["cannot start xdg-open for 'https://e/': 'xdg-open is not found'"]
        )

    def test_reports_a_systemd_run_that_cannot_start(self):
        with mock.patch.object(
            link_hook.subprocess, "Popen", side_effect=FileNotFoundError("no systemd-run")
        ):
            link_hook.open_in_default_browser("https://example.com/", warn=self.warnings.append)
        self.assertEqual(
            self.warnings, ["cannot start xdg-open for 'https://example.com/': no systemd-run"]
        )

    def test_warns_with_the_start_message_or_else_with_the_status(self):
        for script, expected in (
            ("exit 0", []),
            ("exit 4", ["xdg-open exited with status 4 for 'https://e/'"]),
            (
                "echo 'Failed to connect to bus' >&2; exit 1",
                ["cannot start xdg-open for 'https://e/': 'Failed to connect to bus'"],
            ),
        ):
            with self.subTest(script=script):
                warnings = []
                process = subprocess.Popen(["sh", "-c", script], stderr=subprocess.PIPE, text=True)
                link_hook._wait_for_opener(process=process, url="https://e/", warn=warnings.append)
                self.assertEqual(warnings, expected)


_FAKE_OPENER = (TESTS_ROOT / "link_hook" / "fake-opener.sh").read_text()


@needs_systemd
class OpenInDefaultBrowserSystemdTest(ScopeTestCase):
    def test_a_browser_that_xdg_open_starts_leaves_the_scope_of_the_workspace(self):
        work_dir = _install_fake_opener(test=self, script=_FAKE_OPENER)
        pid_path = work_dir / "browser.pid"
        env = {
            "PATH": _prepend_to_path(work_dir),
            "NORMALBOX_TEST_BROWSER_PID": str(pid_path),
        }
        self.enterContext(mock.patch.dict(os.environ, env))

        def open_link():
            # The child ends without a flush of its buffers, so a warning goes
            # out at once.
            link_hook.open_in_default_browser(
                "https://example.com/",
                warn=lambda message: print(message, file=sys.stderr, flush=True),
            )
            deadline = time.monotonic() + SYSTEMD_TIMEOUT_IN_SECONDS
            while not pid_path.exists() and time.monotonic() < deadline:
                time.sleep(0.01)

        child = self.enter_child(then=open_link)
        self.assertEqual(child.result, "entered")
        browser_pid = int(pid_path.read_text())
        self.addCleanup(os.kill, browser_pid, signal.SIGKILL)
        browser_cgroup = Path(f"/proc/{browser_pid}/cgroup").read_text()
        self.assertNotIn(f"/{self.name}", browser_cgroup)
        child.end()
        # The scope is gone only when no process of it remains.
        user_scopes.wait_until_scope_is_gone(
            name=self.name, timeout_in_seconds=SYSTEMD_TIMEOUT_IN_SECONDS
        )


if __name__ == "__main__":
    unittest.main()

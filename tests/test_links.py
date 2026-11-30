import json
import os
import subprocess
import threading
import unittest
from unittest import mock

from normalbox import links

EDITOR_URL = "http://localhost:47100/"
POPUP_SESSION = "popup-session"
POPUP_TARGET = "popup-target"
_TIMEOUT_IN_SEC = 5
READ_SIZE = 65536
REQUEST_ID = "request-1"
EDITOR_TARGET = "editor-target"


class _FakeChrome:
    """Talks to a LinkHook in a thread through 2 pipes, instead of Chrome.

    The hook adds the URLs that it opens to self.opened.
    """

    def __init__(self, test: unittest.TestCase) -> None:
        to_hook_read, self._to_hook = os.pipe()
        self._from_hook, from_hook_write = os.pipe()
        self._reader = os.fdopen(to_hook_read, "rb")
        self._writer = os.fdopen(from_hook_write, "wb")
        self.opened: list[str] = []
        self.warnings: list[str] = []
        self._thread = threading.Thread(target=self._run_hook, daemon=True)
        self._pending = b""
        self._test = test
        test.addCleanup(self._close)

    def _run_hook(self) -> None:
        links.LinkHook(
            self._reader,
            self._writer,
            editor_url=EDITOR_URL,
            open_url=self.opened.append,
            warn=self.warnings.append,
        ).run()

    def start(self) -> None:
        self._thread.start()

    def write(self, data: bytes) -> None:
        os.write(self._to_hook, data)

    def send(self, message: dict) -> None:
        self.write(json.dumps(message).encode() + b"\0")

    def receive(self) -> dict:
        """Returns the next message of the hook."""
        while b"\0" not in self._pending:
            chunk = os.read(self._from_hook, READ_SIZE)
            if not chunk:
                self._test.fail("the hook closed the pipe")
            self._pending += chunk
        raw, self._pending = self._pending.split(b"\0", 1)
        return json.loads(raw)

    def expect(self, method: str, params=None, *, session=None) -> dict:
        """Receives the next message, and checks its method, params and session."""
        message = self.receive()
        self._test.assertEqual(
            (message["method"], message["params"], message.get("sessionId")),
            (method, {} if params is None else params, session),
        )
        return message

    def close_pipe(self) -> None:
        """Closes the pipe to the hook, and waits until the hook returns."""
        os.close(self._to_hook)
        self._to_hook = None
        self._thread.join(_TIMEOUT_IN_SEC)
        self._test.assertFalse(self._thread.is_alive())

    def expect_closed(self) -> None:
        """Checks that the hook closes its pipe to Chrome."""
        while b"\0" not in self._pending:
            chunk = os.read(self._from_hook, READ_SIZE)
            if not chunk:
                return
            self._pending += chunk
        self._test.fail(f"the hook sent {self._pending!r} more")

    def finish_auto_attach(self) -> None:
        message = self.expect(
            "Target.setAutoAttach",
            {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True},
        )
        self.send({"id": message["id"], "result": {}})

    def attach(self, session, *, target_type="page", opener=None, waiting=True) -> None:
        target = {"targetId": f"{session}-target", "type": target_type, "url": ""}
        if session == POPUP_SESSION:
            target["targetId"] = POPUP_TARGET
        if opener is not None:
            target["openerId"] = opener
        self.send(
            {
                "method": "Target.attachedToTarget",
                "params": {
                    "sessionId": session,
                    "targetInfo": target,
                    "waitingForDebugger": waiting,
                },
            }
        )

    def attach_popup(self) -> None:
        """Attaches a popup, and resumes it after the hook intercepts its documents."""
        self.attach(POPUP_SESSION, opener=EDITOR_TARGET)
        message = self.expect(
            "Fetch.enable",
            {"patterns": [{"urlPattern": "*", "resourceType": "Document"}]},
            session=POPUP_SESSION,
        )
        self.send({"id": message["id"], "result": {}})
        self.expect("Runtime.runIfWaitingForDebugger", session=POPUP_SESSION)

    def send_paused_request(self, url: str) -> None:
        self.send(
            {
                "method": "Fetch.requestPaused",
                "sessionId": POPUP_SESSION,
                "params": {"requestId": REQUEST_ID, "request": {"url": url}},
            }
        )

    def _close(self) -> None:
        if self._to_hook is not None:
            os.close(self._to_hook)
        os.close(self._from_hook)
        self._thread.join(_TIMEOUT_IN_SEC)


class _WiredFakeChrome(_FakeChrome):
    """A _FakeChrome whose hook start_link_hook starts with open_in_default_browser."""

    def _run_hook(self) -> None:
        # start_link_hook starts a thread of its own, so this thread ends
        # immediately, and the hook keeps running.
        links.start_link_hook(
            self._reader, self._writer, editor_url=EDITOR_URL, warn=self.warnings.append
        )


class LinkHookTest(unittest.TestCase):
    def setUp(self):
        self.chrome = _FakeChrome(self)
        self.chrome.start()
        self.chrome.finish_auto_attach()

    def test_opens_a_popup_to_another_origin_in_the_default_browser(self):
        self.chrome.attach_popup()
        self.chrome.send_paused_request("https://claude.ai/oauth?code=1")
        self.chrome.expect(
            "Fetch.failRequest",
            {"requestId": REQUEST_ID, "errorReason": "BlockedByClient"},
            session=POPUP_SESSION,
        )
        self.chrome.expect("Target.closeTarget", {"targetId": POPUP_TARGET})
        self.chrome.close_pipe()
        self.assertEqual(self.chrome.opened, ["https://claude.ai/oauth?code=1"])
        self.assertEqual(self.chrome.warnings, [])

    def test_resumes_a_popup_only_after_the_interception_of_its_documents(self):
        self.chrome.attach(POPUP_SESSION, opener=EDITOR_TARGET)
        enable = self.chrome.expect(
            "Fetch.enable",
            {"patterns": [{"urlPattern": "*", "resourceType": "Document"}]},
            session=POPUP_SESSION,
        )
        # Another target is resumed immediately, and the popup still waits.
        self.chrome.attach("worker", target_type="service_worker")
        self.chrome.expect("Runtime.runIfWaitingForDebugger", session="worker")
        self.chrome.send({"id": enable["id"], "result": {}})
        self.chrome.expect("Runtime.runIfWaitingForDebugger", session=POPUP_SESSION)

    def test_resumes_a_popup_that_cannot_be_hooked(self):
        self.chrome.attach(POPUP_SESSION, opener=EDITOR_TARGET)
        enable = self.chrome.receive()
        self.chrome.send({"id": enable["id"], "error": {"code": -32000, "message": "gone"}})
        self.chrome.expect("Runtime.runIfWaitingForDebugger", session=POPUP_SESSION)
        self.assertEqual(
            self.chrome.warnings,
            [
                "a popup may open in the profile of the workspace, because"
                " Chrome rejected the hook: gone"
            ],
        )

    def test_keeps_a_popup_on_the_origin_of_the_editor(self):
        cases = ("http://localhost:47100/?folder=/w", "http://LOCALHOST:47100/x")
        for url in cases:
            with self.subTest(url):
                self.chrome.attach_popup()
                self.chrome.send_paused_request(url)
                self.chrome.expect(
                    "Fetch.continueRequest", {"requestId": REQUEST_ID}, session=POPUP_SESSION
                )
                self.chrome.expect("Fetch.disable", session=POPUP_SESSION)
        self.chrome.close_pipe()
        self.assertEqual(self.chrome.opened, [])

    def test_treats_another_port_or_scheme_as_another_origin(self):
        for url in (
            "http://localhost:47101/",
            "https://localhost:47100/",
            "http://127.0.0.1:47100/",
        ):
            with self.subTest(url):
                self.chrome.attach_popup()
                self.chrome.send_paused_request(url)
                self.chrome.expect(
                    "Fetch.failRequest",
                    {"requestId": REQUEST_ID, "errorReason": "BlockedByClient"},
                    session=POPUP_SESSION,
                )
                self.chrome.expect("Target.closeTarget", {"targetId": POPUP_TARGET})
        self.chrome.close_pipe()
        self.assertEqual(
            self.chrome.opened,
            ["http://localhost:47101/", "https://localhost:47100/", "http://127.0.0.1:47100/"],
        )

    def test_drops_a_popup_with_a_scheme_other_than_http(self):
        self.chrome.attach_popup()
        self.chrome.send_paused_request("ms-settings:privacy")
        self.chrome.expect(
            "Fetch.failRequest",
            {"requestId": REQUEST_ID, "errorReason": "BlockedByClient"},
            session=POPUP_SESSION,
        )
        self.chrome.expect("Target.closeTarget", {"targetId": POPUP_TARGET})
        self.chrome.close_pipe()
        self.assertEqual(self.chrome.opened, [])
        self.assertEqual(
            self.chrome.warnings,
            ["ms-settings:privacy was not opened, because only http and https links are opened"],
        )

    def test_resumes_the_other_targets_that_wait(self):
        self.chrome.attach("page", target_type="page", waiting=True)
        self.chrome.expect("Runtime.runIfWaitingForDebugger", session="page")
        # A target that does not wait receives no command, and the next message
        # of the hook is for the worker.
        self.chrome.attach("running", target_type="page", waiting=False)
        self.chrome.attach("worker", target_type="service_worker", waiting=True)
        self.chrome.expect("Runtime.runIfWaitingForDebugger", session="worker")

    def test_hook_ends_for_a_paused_request_of_a_popup_that_detached(self):
        # The hook ends, because the popup is no longer in the table of popups
        # of the hook.
        self.chrome.attach_popup()
        self.chrome.send(
            {"method": "Target.detachedFromTarget", "params": {"sessionId": POPUP_SESSION}}
        )
        self.chrome.send_paused_request("https://example.com/")
        self.chrome.expect(
            "Fetch.failRequest",
            {"requestId": REQUEST_ID, "errorReason": "BlockedByClient"},
            session=POPUP_SESSION,
        )
        self.chrome.expect(
            "Target.setAutoAttach",
            {"autoAttach": False, "waitForDebuggerOnStart": False, "flatten": True},
        )
        self.chrome.close_pipe()
        self.assertRegex(self.chrome.warnings[0], "^the link hook ended: KeyError")

    def test_reads_messages_that_are_split_or_joined(self):
        attach = {
            "method": "Target.attachedToTarget",
            "params": {
                "sessionId": "a",
                "targetInfo": {"targetId": "t", "type": "worker", "url": ""},
                "waitingForDebugger": True,
            },
        }
        raw = json.dumps(attach).encode() + b"\0"
        self.chrome.write(raw[:10])
        self.chrome.write(raw[10:] + raw.replace(b'"a"', b'"b"'))
        self.chrome.expect("Runtime.runIfWaitingForDebugger", session="a")
        self.chrome.expect("Runtime.runIfWaitingForDebugger", session="b")

    def test_ends_without_a_warning_when_chrome_closes_the_pipe(self):
        self.chrome.close_pipe()
        self.assertEqual(self.chrome.warnings, [])


class RejectedCommandTest(unittest.TestCase):
    def start_chrome_with_a_popup(self) -> _FakeChrome:
        """Starts a hook with a fake Chrome of its own, and attaches a popup."""
        chrome = _FakeChrome(self)
        chrome.start()
        chrome.finish_auto_attach()
        chrome.attach_popup()
        return chrome

    def test_reports_a_rejected_command_unless_its_target_has_closed(self):
        cases = {
            -32000: ["Chrome rejected the command that fails the request of https://e/: no"],
            -32001: [],
        }
        for code, expected in cases.items():
            with self.subTest(code=code):
                chrome = self.start_chrome_with_a_popup()
                chrome.send_paused_request("https://e/")
                fail = chrome.receive()
                chrome.send({"id": fail["id"], "error": {"code": code, "message": "no"}})
                chrome.close_pipe()
                self.assertEqual(chrome.warnings, expected)

    def test_reports_each_rejected_command_of_a_popup(self):
        rejection = {"code": -32000, "message": "no"}
        with self.subTest("a popup on the editor"):
            chrome = self.start_chrome_with_a_popup()
            chrome.send_paused_request(EDITOR_URL)
            for _command in ("Fetch.continueRequest", "Fetch.disable"):
                chrome.send({"id": chrome.receive()["id"], "error": rejection})
            chrome.close_pipe()
            self.assertEqual(
                chrome.warnings,
                [
                    "Chrome rejected the command that lets a popup on the editor load: no",
                    "Chrome rejected the command that turns off the interception of the documents"
                    " of a popup on the editor: no",
                ],
            )
        with self.subTest("a popup of another origin"):
            chrome = self.start_chrome_with_a_popup()
            chrome.send_paused_request("https://e/")
            chrome.send({"id": chrome.receive()["id"], "result": {}})
            chrome.send({"id": chrome.receive()["id"], "error": rejection})
            chrome.close_pipe()
            self.assertEqual(
                chrome.warnings,
                ["Chrome rejected the command that closes the popup of https://e/: no"],
            )


class LinkHookProblemTest(unittest.TestCase):
    def test_reports_that_chrome_rejected_the_auto_attach(self):
        chrome = _FakeChrome(self)
        chrome.start()
        message = chrome.receive()
        chrome.send({"id": message["id"], "error": {"code": -32000, "message": "no"}})
        chrome.close_pipe()
        self.assertEqual(
            chrome.warnings,
            [
                "the links of the editor open in the profile of the workspace, because"
                " Chrome rejected the hook: no"
            ],
        )

    def test_turns_off_the_pausing_when_the_hook_fails(self):
        cases = {
            "not JSON": b"{\0",
            "unknown form": b'{"method": "Target.attachedToTarget", "params": {}}\0',
        }
        for label, data in cases.items():
            with self.subTest(label):
                chrome = _FakeChrome(self)
                chrome.start()
                chrome.finish_auto_attach()
                chrome.write(data)
                # Chrome then pauses no new target, and the hook keeps the
                # pipe open until Chrome closes it.
                chrome.expect(
                    "Target.setAutoAttach",
                    {"autoAttach": False, "waitForDebuggerOnStart": False, "flatten": True},
                )
                chrome.close_pipe()
                chrome.expect_closed()
                self.assertEqual(len(chrome.warnings), 1)
                self.assertRegex(chrome.warnings[0], "^the link hook ended: ")

    def test_reports_that_the_links_open_in_the_profile_after_the_hook_ends(self):
        chrome = _FakeChrome(self)
        chrome.start()
        chrome.finish_auto_attach()
        chrome.write(b"{\0")
        stop = chrome.expect(
            "Target.setAutoAttach",
            {"autoAttach": False, "waitForDebuggerOnStart": False, "flatten": True},
        )
        chrome.send({"id": stop["id"], "result": {}})
        chrome.close_pipe()
        chrome.expect_closed()
        self.assertEqual(
            chrome.warnings[1:],
            ["the links of the editor now open in the profile of the workspace"],
        )

    def test_reports_a_rejected_end_of_the_pausing_while_it_drains(self):
        chrome = _FakeChrome(self)
        chrome.start()
        chrome.finish_auto_attach()
        chrome.write(b"{\0")
        turn_off = chrome.expect(
            "Target.setAutoAttach",
            {"autoAttach": False, "waitForDebuggerOnStart": False, "flatten": True},
        )
        # The drain drops messages that are not JSON objects, and still
        # handles the reply.
        chrome.write(b"{\0" + b"1\0")
        chrome.send({"id": turn_off["id"], "error": {"code": -32000, "message": "no"}})
        chrome.close_pipe()
        chrome.expect_closed()
        self.assertEqual(
            chrome.warnings[1:],
            [
                "new popups may stay blank, because Chrome rejected the command that turns off"
                " the pausing of new targets: no"
            ],
        )

    def test_keeps_the_pipe_open_after_a_read_error(self):
        reader = mock.Mock(**{"read1.side_effect": OSError("read failed")})
        writer = mock.Mock()
        warnings = []
        hook = links.LinkHook(
            reader, writer, editor_url=EDITOR_URL, open_url=mock.Mock(), warn=warnings.append
        )
        hook.run()
        # The drain after the failure cannot read the pipe either.
        self.assertEqual(len(warnings), 2)
        self.assertIn("the link hook ended: OSError('read failed')", warnings[0])
        self.assertEqual(
            warnings[1],
            "new popups may stay blank, because the link hook cannot use the pipe of Chrome:"
            " read failed",
        )
        reader.close.assert_not_called()
        writer.close.assert_not_called()

    def test_closes_the_pipe_with_no_second_warning_when_chrome_exits_at_the_end(self):
        # The first message is not JSON, and Chrome has exited when the hook
        # sends the command that turns off the pausing.
        reader = mock.Mock(**{"read1.side_effect": [b"{\0", b""]})
        writer = mock.Mock(**{"flush.side_effect": [None, BrokenPipeError()]})
        warnings = []
        hook = links.LinkHook(
            reader, writer, editor_url=EDITOR_URL, open_url=mock.Mock(), warn=warnings.append
        )
        hook.run()
        self.assertEqual(len(warnings), 1)
        self.assertRegex(warnings[0], "^the link hook ended: JSONDecodeError")
        reader.close.assert_called_once_with()
        writer.close.assert_called_once_with()

    def test_ends_without_a_warning_when_chrome_has_exited(self):
        chrome = _FakeChrome(self)
        # Chrome reads nothing, so the first command of the hook fails.
        os.close(chrome._from_hook)
        chrome._from_hook = os.open(os.devnull, os.O_RDONLY)
        chrome.start()
        chrome.close_pipe()
        self.assertEqual(chrome.warnings, [])


class StartLinkHookTest(unittest.TestCase):
    def test_opens_a_popup_with_xdg_open(self):
        opened = threading.Event()
        chrome = _WiredFakeChrome(self)
        with mock.patch.object(
            links, "open_in_default_browser", side_effect=lambda *args, **kwargs: opened.set()
        ) as open_in_default_browser:
            chrome.start()
            chrome.finish_auto_attach()
            chrome.attach_popup()
            chrome.send_paused_request("https://example.com/")
            self.assertTrue(opened.wait(_TIMEOUT_IN_SEC))
        open_in_default_browser.assert_called_once_with(
            "https://example.com/", warn=chrome.warnings.append
        )


class OpenInDefaultBrowserTest(unittest.TestCase):
    def setUp(self):
        self.warnings = []

    def test_starts_xdg_open_in_its_own_session(self):
        with (
            mock.patch.object(links.subprocess, "Popen") as popen,
            mock.patch.object(links.threading, "Thread") as thread,
        ):
            links.open_in_default_browser("https://example.com/", warn=self.warnings.append)
        popen.assert_called_once_with(
            ["xdg-open", "https://example.com/"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        thread.return_value.start.assert_called_once_with()
        self.assertEqual(self.warnings, [])

    def test_reports_an_xdg_open_that_cannot_start(self):
        with mock.patch.object(
            links.subprocess, "Popen", side_effect=FileNotFoundError("no xdg-open")
        ):
            links.open_in_default_browser("https://example.com/", warn=self.warnings.append)
        self.assertEqual(
            self.warnings, ["cannot start xdg-open for https://example.com/: no xdg-open"]
        )

    def test_reports_an_xdg_open_that_fails(self):
        for status, expected in ((0, []), (4, ["xdg-open exited with status 4 for https://e/"])):
            with self.subTest(status=status):
                warnings = []
                links._wait_for_opener(
                    mock.Mock(**{"wait.return_value": status}), "https://e/", warnings.append
                )
                self.assertEqual(warnings, expected)


if __name__ == "__main__":
    unittest.main()

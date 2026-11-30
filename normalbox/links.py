"""Opens the links of the editor in the default browser of the person.

A link that the editor opens in a new window would open in the profile of
the workspace. That profile does not suit a site, for these reasons:
- The box can change the code of the editor. When the person signs in to a
  site in the profile, such as for the authentication of Claude Code, the
  page of the editor could send requests that carry the cookies of the
  session, and act on the site as the person.
- The profile has none of the sign-ins, the saved passwords and the
  extensions of the person, such as a password manager.
- The profile asks sites for English pages, because normalbox sets the
  languages of the profile so that the editor is in English.

So the hook drives Chrome through the DevTools protocol. When a popup leaves
the editor, the hook gives the URL of the popup to xdg-open.
"""

import subprocess
import threading
from collections.abc import Callable
from io import BufferedReader, BufferedWriter
from typing import NamedTuple
from urllib.parse import urlsplit

from .devtools_pipe import Connection, Message, ReplyHandler

_OPENED_SCHEMES = frozenset({"http", "https"})

# The code of the error for a command whose target has closed. Chrome 158
# answered with it ("Session with given id not found.") when a popup closed
# before a command reached it, and nothing stays paused then.
_SESSION_GONE_CODE = -32001


class _Origin(NamedTuple):
    """The origin of a URL."""

    scheme: str
    host: str | None
    port: int | None


def _parse_origin(url: str) -> _Origin:
    """Returns the origin of `url`.

    Raises ValueError when the port of `url` is not a number.
    """
    parts = urlsplit(url)
    return _Origin(scheme=parts.scheme, host=parts.hostname, port=parts.port)


class LinkHook:
    """Handles the popups of Chrome.

    A popup is a page that another page opened, such as the new window of a
    link.
    """

    def __init__(
        self,
        from_chrome: BufferedReader,
        to_chrome: BufferedWriter,
        *,
        editor_url: str,
        open_url: Callable[[str], None],
        warn: Callable[[str], None],
    ) -> None:
        self._connection = Connection(from_chrome, to_chrome)
        self._editor_origin = _parse_origin(editor_url)
        self._open_url = open_url
        self._warn = warn
        # Maps the session id of each popup to the target id of the popup.
        self._popups: dict[str, str] = {}

    def _build_rejection_handler(self, description: str) -> ReplyHandler:
        """Returns a reply handler that warns when Chrome rejects a command."""

        def report(reply: Message) -> None:
            error = reply.get("error")
            if error is not None and error.get("code") != _SESSION_GONE_CODE:
                self._warn(f"Chrome rejected {description}: {error.get('message')}")

        return report

    def _on_auto_attach_set(self, reply: Message) -> None:
        if "error" in reply:
            self._warn(
                "the links of the editor open in the profile of the workspace, because"
                f" Chrome rejected the hook: {reply['error'].get('message')}"
            )

    def _resume(self, session: str) -> None:
        self._connection.send(
            "Runtime.runIfWaitingForDebugger",
            session=session,
            then=self._build_rejection_handler("the command that resumes a target"),
        )

    def _on_fetch_enabled(self, session: str, reply: Message) -> None:
        if "error" in reply:
            self._warn(
                "a popup may open in the profile of the workspace, because"
                f" Chrome rejected the hook: {reply['error'].get('message')}"
            )
        self._resume(session)

    def _on_attached(self, params: Message) -> None:
        session = params["sessionId"]
        target_info = params["targetInfo"]
        if target_info["type"] == "page" and target_info.get("openerId"):
            self._popups[session] = target_info["targetId"]
            # The popup must stay paused until the hook intercepts its
            # documents. Otherwise Chrome can send the first request before
            # the interception starts.
            self._connection.send(
                "Fetch.enable",
                {"patterns": [{"urlPattern": "*", "resourceType": "Document"}]},
                session=session,
                then=lambda reply: self._on_fetch_enabled(session, reply),
            )
        elif params["waitingForDebugger"]:
            self._resume(session)

    def _on_request_paused(self, session: str, params: Message) -> None:
        url = params["request"]["url"]
        request_id = params["requestId"]
        if _parse_origin(url) == self._editor_origin:
            # A popup on the editor stays in the profile, because it needs
            # the token cookie. Its later documents are not intercepted.
            self._connection.send(
                "Fetch.continueRequest",
                {"requestId": request_id},
                session=session,
                then=self._build_rejection_handler(
                    "the command that lets a popup on the editor load"
                ),
            )
            self._connection.send(
                "Fetch.disable",
                session=session,
                then=self._build_rejection_handler(
                    "the command that turns off the interception of the documents of a popup"
                    " on the editor"
                ),
            )
            return
        # With Chrome 158 on Linux, the URL of the failed request did not
        # reach the server from the profile of the workspace.
        self._connection.send(
            "Fetch.failRequest",
            {"requestId": request_id, "errorReason": "BlockedByClient"},
            session=session,
            then=self._build_rejection_handler(f"the command that fails the request of {url}"),
        )
        # The entry of a popup is removed only when Chrome detaches the popup.
        # With Chrome 158 on Linux, no paused request of a popup came after
        # Chrome detached the popup that the hook had closed.
        target_id = self._popups[session]
        self._connection.send(
            "Target.closeTarget",
            {"targetId": target_id},
            then=self._build_rejection_handler(f"the command that closes the popup of {url}"),
        )
        # On WSL, xdg-open of the host can give the URL to Windows, and Windows
        # starts the program that is registered for the scheme of a URL, such
        # as ms-settings ("Registering an Application to a URI Scheme" in the
        # documentation of Windows).
        if urlsplit(url).scheme in _OPENED_SCHEMES:
            # Nothing checks that the person chose the URL. Chrome opens a popup
            # only just after an action of the person, such as any click or key
            # press ("user activation" in the HTML standard). So the editor can
            # open a URL of its choice after each action of the person. With
            # Chrome 158 on Linux, a window.open without an action opened no page.
            self._open_url(url)
        else:
            self._warn(f"{url} was not opened, because only http and https links are opened")

    def _on_event(self, message: Message) -> None:
        method = message["method"]
        if method == "Target.attachedToTarget":
            self._on_attached(message["params"])
        elif method == "Target.detachedFromTarget":
            self._popups.pop(message["params"]["sessionId"], None)
        elif method == "Fetch.requestPaused":
            self._on_request_paused(message["sessionId"], message["params"])

    def _on_auto_attach_stopped(self, reply: Message) -> None:
        if "error" in reply:
            self._warn(
                "new popups may stay blank, because Chrome rejected the command that turns off"
                f" the pausing of new targets: {reply['error'].get('message')}"
            )
        else:
            # With Chrome 158 on Linux, the end of the auto-attach also
            # released a popup that the hook had paused, and the popup opened
            # in the profile.
            self._warn("the links of the editor now open in the profile of the workspace")

    def _stop_auto_attach_and_drain(self) -> None:
        """Asks Chrome to stop pausing new targets, and reads the pipe until Chrome closes it."""
        try:
            self._connection.send(
                "Target.setAutoAttach",
                # Chrome 158 rejected the change of the auto-attach of the
                # browser without flatten.
                {"autoAttach": False, "waitForDebuggerOnStart": False, "flatten": True},
                then=self._on_auto_attach_stopped,
            )
            # A write of Chrome waits when the buffer of the pipe is full, so
            # the hook reads the pipe until Chrome closes it.
            self._connection.drain_until_end()
        # Chrome closes the pipe when it exits, and then nothing is paused.
        except BrokenPipeError:
            pass
        # Chrome may still run, so the pipe stays open.
        except OSError as pipe_error:
            self._warn(
                "new popups may stay blank, because the link hook cannot use the pipe of"
                f" Chrome: {pipe_error}"
            )

    def run(self) -> None:
        """Hooks Chrome until the pipe ends."""
        try:
            self._connection.send(
                "Target.setAutoAttach",
                {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True},
                then=self._on_auto_attach_set,
            )
            self._connection.dispatch_until_end(self._on_event)
        # Chrome closes the pipe when it exits, and then the hook has nothing
        # to do.
        except BrokenPipeError:
            pass
        # The thread of the hook is the only place that can report a failure
        # of the hook.
        except Exception as hook_error:
            self._warn(f"the link hook ended: {hook_error!r}")
            # Chrome keeps each new target paused until the hook resumes it,
            # so any failure must stop the auto-attach.
            self._stop_auto_attach_and_drain()


def _wait_for_opener(process: subprocess.Popen, url: str, warn: Callable[[str], None]) -> None:
    status = process.wait()
    if status != 0:
        warn(f"xdg-open exited with status {status} for {url}")


def open_in_default_browser(url: str, *, warn: Callable[[str], None]) -> None:
    """Opens `url` with xdg-open, and does not wait for the browser."""
    try:
        process = subprocess.Popen(
            ["xdg-open", url],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            # xdg-open starts in a new session, apart from the terminal of
            # normalbox, and the browser that it starts stays in that session.
            # So Ctrl+C in the terminal of normalbox does not stop the browser.
            start_new_session=True,
        )
    except OSError as start_error:
        warn(f"cannot start xdg-open for {url}: {start_error}")
        return
    # xdg-open can keep running as long as the browser that it started, so
    # a thread waits for it.
    threading.Thread(target=_wait_for_opener, args=(process, url, warn), daemon=True).start()


def start_link_hook(
    from_chrome: BufferedReader,
    to_chrome: BufferedWriter,
    *,
    editor_url: str,
    warn: Callable[[str], None],
) -> None:
    """Starts a thread that runs a LinkHook with xdg-open."""
    hook = LinkHook(
        from_chrome,
        to_chrome,
        editor_url=editor_url,
        open_url=lambda url: open_in_default_browser(url, warn=warn),
        warn=warn,
    )
    # The thread is a daemon, so that normalbox can exit while the thread
    # waits for a pipe that another process keeps open.
    threading.Thread(target=hook.run, daemon=True).start()

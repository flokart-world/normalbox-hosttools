"""Opens the links of the app in the default browser of the user.

A link that the app opens in a new window would open in the profile of
the workspace. That profile does not suit a site, for these reasons:
- The box can change the code of the app. When the user signs in to a
  site in the profile, such as for the authentication of Claude Code, the
  page of the app could send requests that carry the cookies of the
  session, and act on the site as the user.
- The profile has none of the sign-ins, the saved passwords and the
  extensions of the user, such as a password manager.
- The profile asks sites for English pages, because normalbox sets the
  languages of the profile so that the app is in English.

So the hook drives Chrome through the DevTools protocol, keeps the pages of
Chrome on the app, and opens the sites of new pages with xdg-open.
"""

import queue
import subprocess
import threading
from collections.abc import Callable
from io import BufferedReader, BufferedWriter
from typing import NamedTuple
from urllib.parse import urlsplit

from .devtools_pipe import CommandSender, Connection, Message, ReplyHandler
from .terminal_text import quote_untrusted_text

_OPENED_SCHEMES = frozenset({"http", "https"})
# Without a new scope, a browser that xdg-open starts would stay in
# the scope of the workspace. The browser would keep that scope after the
# supervisor ends, and a stop of that scope would stop the browser. A scope keeps the
# environment of the caller (systemd-run(1)), so xdg-open finds the
# display.
_SCOPE_COMMAND = ("systemd-run", "--user", "--scope", "--collect", "--quiet", "--")
# The standard error of systemd-run carries only the messages that come
# before xdg-open starts, and it closes when xdg-open starts. dash 0.5.12,
# the sh of Debian 13, printed its message for a missing command to the
# redirected standard error of the exec. So the script reports that
# case itself, with 127, the status of a shell for a command that it does
# not find.
_OPENER_SCRIPT = (
    'command -v xdg-open > /dev/null || { echo "xdg-open is not found" >&2; exit 127; }\n'
    'exec xdg-open "$1" 2> /dev/null\n'
)
# The code of the error of Target.getTargetInfo for an id that is not a target
# (Response::InvalidParams in the Chromium source).
_NOT_A_TARGET_CODE = -32602


class _Origin(NamedTuple):
    scheme: str
    host: str | None
    port: int | None


def _parse_origin(url: str) -> _Origin:
    parts = urlsplit(url)
    return _Origin(scheme=parts.scheme, host=parts.hostname, port=parts.port)


class _PausedRequest(NamedTuple):
    request_id: str
    url: str
    frame_id: str


class _PageState(NamedTuple):
    url: str
    attached: bool


class LinkHook:
    """Keeps the pages of Chrome on the app.

    A page is a tab or a window of Chrome. The hook pauses each request of a
    document, and a page does not load a document of another origin. The
    hook closes a new page that tries to load one, and gives the URL to
    `open_url`. When a page that shows the app tries to load one, the hook
    only warns.

    Chrome can show a document without a request that the hook can pause,
    such as a response that Chrome loaded in advance. So the hook also
    closes a page when Chrome reports that the page shows another site.

    `send` sends another command on the pipe of the hook, and any thread can
    call it. The hook calls the `then` of the command in its own thread.
    """

    def __init__(
        self,
        *,
        from_chrome: BufferedReader,
        to_chrome: BufferedWriter,
        app_url: str,
        open_url: Callable[[str], None],
        warn: Callable[[str], None],
    ) -> None:
        self._connection = Connection(from_chrome=from_chrome, to_chrome=to_chrome)
        self.send: CommandSender = self._connection.send
        self._app_origin = _parse_origin(app_url)
        self._open_url = open_url
        self._warn = warn
        # The hook records the URL of each page from the events of the
        # targets. With Chrome 158 on Linux, Target.getTargetInfo gave the URL
        # of the paused request, and not the URL that the page showed.
        #
        # The URL that Chrome reports for a page can be the URL of a request
        # that the page has not loaded. This holds for an event too. With
        # Chrome 159 on Linux, Target.targetCreated gave the URL of
        # Target.createTarget before Chrome paused the request of that URL.
        # RenderFrameDevToolsAgentHost::GetURL in
        # content/browser/devtools/render_frame_devtools_agent_host.cc of
        # Chromium 158.0.8127.107 gives the URL for both.
        #
        # The target id of a page is also the frame id of its main frame.
        self._page_states: dict[str, _PageState] = {}
        # After the hook asks Chrome to close a page, Chrome can still pause
        # a request of the page, and can still report a new URL for the page.
        self._closing_pages: set[str] = set()

    def _build_rejection_handler(self, description: str) -> ReplyHandler:
        def report(reply: Message) -> None:
            if "error" in reply:
                self._warn(f"Chrome rejected {description}: {reply['error'].get('message')}")

        return report

    def _on_discovery_set(self, reply: Message) -> None:
        # Without the discovery, the hook would close the page of the app
        # as a new page, so the failure ends the hook.
        if "error" in reply:
            raise RuntimeError(
                f"Chrome rejected the discovery of pages: {reply['error'].get('message')}"
            )

    def _on_interception_started(self, reply: Message) -> None:
        if "error" in reply:
            self._warn(
                "the links of the app open in the profile of the workspace, because"
                f" Chrome rejected the interception of documents: {reply['error'].get('message')}"
            )

    def _is_on_app(self, url: str) -> bool:
        return _parse_origin(url) == self._app_origin

    def _continue(self, request: _PausedRequest) -> None:
        self._connection.send(
            "Fetch.continueRequest",
            params={"requestId": request.request_id},
            then=self._build_rejection_handler(
                f"the command that loads {quote_untrusted_text(request.url)}"
            ),
        )

    def _abort(self, request: _PausedRequest) -> None:
        # The hook uses the error reason Aborted, because with Chrome 158 on
        # Linux, a page that showed the app still showed it after the
        # request failed with Aborted. BlockedByClient replaced the app with
        # an error page. The server of the aborted URL received no request.
        self._connection.send(
            "Fetch.failRequest",
            params={"requestId": request.request_id, "errorReason": "Aborted"},
            then=self._build_rejection_handler(
                f"the command that stops the load of {quote_untrusted_text(request.url)}"
            ),
        )

    def _close_page(self, page_id: str, *, url: str) -> None:
        self._closing_pages.add(page_id)
        self._connection.send(
            "Target.closeTarget",
            params={"targetId": page_id},
            then=self._build_rejection_handler(
                f"the command that closes the page of {quote_untrusted_text(url)}"
            ),
        )

    def _open_outside_profile(self, url: str) -> None:
        # On WSL, xdg-open of the host can give the URL to Windows, and Windows
        # starts the program that is registered for the scheme of a URL, such
        # as ms-settings ("Registering an Application to a URI Scheme" in the
        # documentation of Windows). With Chrome 158 on Linux, the hook received
        # only requests of http and https, but the scheme decides which program
        # starts, so the hook checks the scheme itself.
        if urlsplit(url).scheme in _OPENED_SCHEMES:
            # Nothing checks that the user chose the URL. Chrome opens a new
            # page only right after an action of the user, so the app can
            # open a URL of its choice after each action of the user.
            self._open_url(url)
        else:
            self._warn(
                f"{quote_untrusted_text(url)} was not opened, because only http and https"
                " links are opened"
            )

    def _move_new_page_out(self, request: _PausedRequest) -> None:
        self._abort(request)
        self._close_page(request.frame_id, url=request.url)
        self._open_outside_profile(request.url)

    def _on_frame_identified(self, *, request: _PausedRequest, target_info_reply: Message) -> None:
        if "error" not in target_info_reply:
            # A page that the hook does not know yet has not shown the app.
            if target_info_reply["result"]["targetInfo"]["type"] == "page":
                self._move_new_page_out(request)
            else:
                self._continue(request)
        # Chrome rejects the command for a frame inside a page, such as a
        # frame that the app embeds, because such a frame is not a target.
        elif target_info_reply["error"]["code"] == _NOT_A_TARGET_CODE:
            self._continue(request)
        else:
            self._warn(
                f"{quote_untrusted_text(request.url)} was not loaded, because Chrome rejected"
                " the command that tells"
                f" whether its frame is a page: {target_info_reply['error'].get('message')}"
            )
            self._abort(request)

    def _on_request_paused(self, params: Message) -> None:
        request = _PausedRequest(
            request_id=params["requestId"], url=params["request"]["url"], frame_id=params["frameId"]
        )
        if request.frame_id in self._closing_pages:
            # The URL of an earlier request of the page was opened, or the
            # page showed another site. The page loads this URL without an
            # action of the user, so the hook stops the request and does not
            # give the URL to open_url.
            self._abort(request)
        elif self._is_on_app(request.url):
            self._continue(request)
        elif request.frame_id in self._page_states:
            # A page that shows the app can load another site without an
            # action of the user, such as by setting location.href. With
            # Chrome 158 on Linux, a script did that 10 times in 3 seconds, so
            # the hook does not open such a URL.
            if self._is_on_app(self._page_states[request.frame_id].url):
                self._abort(request)
                self._warn(
                    f"{quote_untrusted_text(request.url)} was not opened, because the page of"
                    " the app tried to load it"
                )
            else:
                self._move_new_page_out(request)
        else:
            # The events of the pages and the paused requests may arrive in any
            # order, so Chrome tells whether the frame is a page.
            self._connection.send(
                "Target.getTargetInfo",
                params={"targetId": request.frame_id},
                then=lambda reply: self._on_frame_identified(
                    request=request, target_info_reply=reply
                ),
            )

    def _shows_another_site(self, url: str) -> bool:
        # Chrome also reports URLs that are not URLs of sites, such as
        # chrome://newtab/ and about:blank.
        return urlsplit(url).scheme in _OPENED_SCHEMES and not self._is_on_app(url)

    def _on_page_changed(self, *, page_id: str, new_page_state: _PageState) -> None:
        if page_id in self._closing_pages:
            return
        old_page_state = self._page_states.get(page_id)
        # Chrome 158.0.8127.107 sends the event in the following cases
        # (content/browser/devtools):
        # - A navigation of the page commits
        #   (RenderFrameDevToolsAgentHost::DidFinishNavigation in
        #   render_frame_devtools_agent_host.cc).
        # - The first DevTools client attaches to the page, or the last one
        #   detaches from it (DevToolsAgentHostImpl::AttachClient and
        #   DevToolsAgentHostImpl::DetachClient in
        #   devtools_agent_host_impl.cc).
        if old_page_state is not None and new_page_state.attached != old_page_state.attached:
            # The field `attached` changes only in the second case. No
            # navigation commits in that case, so the hook keeps the URL
            # that it knows.
            self._page_states[page_id] = old_page_state._replace(attached=new_page_state.attached)
        elif (
            old_page_state is not None
            and new_page_state.url != old_page_state.url
            and self._shows_another_site(new_page_state.url)
        ):
            # A request that the hook stops does not lead here. With Chrome
            # 159 on Linux, Chrome sent no event after the hook stopped a
            # request of a page. This held for a navigation that a script of
            # the page started, and for one that Page.navigate started with
            # the transition type `typed`.
            self._close_page(page_id, url=new_page_state.url)
            self._warn(
                f"the page of {quote_untrusted_text(new_page_state.url)} was closed, because the"
                " page showed the site"
                " without a request that the link hook can stop"
            )
        else:
            self._page_states[page_id] = new_page_state

    def _on_event(self, message: Message) -> None:
        method = message["method"]
        params = message["params"]
        if method in ("Target.targetCreated", "Target.targetInfoChanged"):
            target_info = params["targetInfo"]
            if target_info["type"] != "page":
                return
            page_id = target_info["targetId"]
            page_state = _PageState(url=target_info["url"], attached=target_info["attached"])
            if method == "Target.targetCreated":
                self._page_states[page_id] = page_state
            else:
                self._on_page_changed(page_id=page_id, new_page_state=page_state)
        elif method == "Target.targetDestroyed":
            self._page_states.pop(params["targetId"], None)
            self._closing_pages.discard(params["targetId"])
        elif method == "Fetch.requestPaused":
            self._on_request_paused(params)

    def _on_interception_stopped(self, reply: Message) -> None:
        if "error" in reply:
            self._warn(
                "pages may stop loading, because Chrome rejected the command that ends the"
                f" interception of documents: {reply['error'].get('message')}"
            )
        else:
            # With Chrome 158 on Linux, the end of the interception also let a
            # paused request load in the profile.
            self._warn("the links of the app now open in the profile of the workspace")

    def _warn_of_pipe_error(self, pipe_error: OSError) -> None:
        self._warn(
            "pages may stop loading, because the link hook cannot use the pipe of Chrome:"
            f" {pipe_error}"
        )

    def _drain(self) -> None:
        """Reads the pipe until Chrome closes it.

        A write of Chrome waits while the pipe is full, so the hook keeps
        reading.
        """
        try:
            self._connection.drain_until_end()
        except OSError as pipe_error:
            self._warn_of_pipe_error(pipe_error)
        except Exception as drain_error:
            self._warn(f"the link hook ended: {drain_error!r}")

    def _stop_interception_and_drain(self) -> None:
        try:
            self._connection.send("Fetch.disable", then=self._on_interception_stopped)
        # Chrome has closed the end that it reads, as it does when it exits,
        # and then nothing is paused. The drain below still reads the other end.
        except BrokenPipeError:
            pass
        # The pipe stays open, because Chrome may still run, and Chrome 158 on
        # Linux exited when the input of its pipe ended (Connection._close).
        except OSError as pipe_error:
            self._warn_of_pipe_error(pipe_error)
            return
        self._drain()

    def run(self) -> None:
        try:
            self._connection.send(
                "Target.setDiscoverTargets", params={"discover": True}, then=self._on_discovery_set
            )
            self._connection.send(
                "Fetch.enable",
                params={"patterns": [{"urlPattern": "*", "resourceType": "Document"}]},
                then=self._on_interception_started,
            )
            self._connection.dispatch_until_end(self._on_event)
        # Chrome has closed the end that it reads, but it can write to the hook
        # until it exits, so the hook reads that end to its close.
        except BrokenPipeError:
            self._drain()
        # The thread of the hook is the only place that can report a failure
        # of the hook.
        except Exception as hook_error:
            self._warn(f"the link hook ended: {hook_error!r}")
            # Chrome keeps each request of a document paused until the hook
            # answers it, so any failure must end the interception.
            self._stop_interception_and_drain()


def _wait_for_opener(*, process: subprocess.Popen, url: str, warn: Callable[[str], None]) -> None:
    _, start_output = process.communicate()
    start_messages = start_output.strip()
    status = process.returncode
    if status == 0:
        return
    # Without a message, the status is that of xdg-open, because systemd-run
    # replaces itself with the shell, and the shell replaces itself with
    # xdg-open (exec).
    if start_messages:
        warn(
            f"cannot start xdg-open for {quote_untrusted_text(url)}:"
            f" {quote_untrusted_text(start_messages)}"
        )
    else:
        warn(f"xdg-open exited with status {status} for {quote_untrusted_text(url)}")


def open_in_default_browser(url: str, *, warn: Callable[[str], None]) -> None:
    try:
        process = subprocess.Popen(
            [*_SCOPE_COMMAND, "sh", "-c", _OPENER_SCRIPT, "sh", url],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            # Ctrl+C in the terminal of normalbox must not stop the browser
            # that xdg-open starts.
            start_new_session=True,
        )
    except OSError as start_error:
        warn(f"cannot start xdg-open for {quote_untrusted_text(url)}: {start_error}")
        return
    # xdg-open can keep running as long as the browser that it started, so
    # a thread waits for it.
    threading.Thread(
        target=_wait_for_opener,
        kwargs={"process": process, "url": url, "warn": warn},
        daemon=True,
    ).start()


def start_link_hook(
    *,
    from_chrome: BufferedReader,
    to_chrome: BufferedWriter,
    app_url: str,
    before_open: Callable[[str], None],
    warn: Callable[[str], None],
) -> CommandSender:
    """Starts a thread that runs a LinkHook with xdg-open, and returns LinkHook.send of the hook.

    `before_open` receives each URL before xdg-open starts for the URL. It
    runs in a second thread that this function starts, in the order in
    which the hook opens the URLs. The hook does not wait for it.
    """
    urls: queue.SimpleQueue[str] = queue.SimpleQueue()

    def open_urls() -> None:
        while True:
            url = urls.get()
            try:
                before_open(url)
            except Exception as before_open_error:
                warn(f"{quote_untrusted_text(url)} was not opened: {before_open_error!r}")
                continue
            open_in_default_browser(url, warn=warn)

    hook = LinkHook(
        from_chrome=from_chrome, to_chrome=to_chrome, app_url=app_url, open_url=urls.put, warn=warn
    )
    # The threads are daemons, so that normalbox can exit while a thread
    # waits. The thread of the hook can wait for a pipe that another process
    # keeps open.
    threading.Thread(target=open_urls, daemon=True).start()
    threading.Thread(target=hook.run, daemon=True).start()
    return hook.send

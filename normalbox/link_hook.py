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
Chrome on the app, and opens the sites that the pages try to load with
xdg-open.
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


def _parse_origin(url: str) -> _Origin | None:
    """Returns the origin of `url`, or None when urlsplit or its result rejects `url`."""
    try:
        parts = urlsplit(url)
        return _Origin(scheme=parts.scheme, host=parts.hostname, port=parts.port)
    except ValueError:
        return None


class _PausedRequest(NamedTuple):
    request_id: str
    url: str
    frame_id: str


class LinkHook:
    """Keeps the pages of Chrome on the app.

    A page is a tab or a window of Chrome. The hook pauses each request of a
    document, and a page does not load a document of another origin. The
    hook closes a page that tries to load one, and gives its URL to
    `open_url_in_default_browser` when the URL is an http or https URL.

    Chrome can show a document without a request that the hook can pause,
    such as a response that Chrome loaded in advance. So the hook also
    closes a page when Chrome reports that the page shows another site.

    The hook closes Chrome when it cannot continue, because the links of
    the app would open in the profile of the workspace without the hook.
    The hook still reads the pipe until Chrome closes it.

    The hook starts to work at most once, when Chrome has accepted the
    commands that report the pages and pause the requests of documents. When
    it cannot continue, it stops working, closes the end of the pipe that
    Chrome reads, and calls `terminate_chrome`. `terminate_chrome` must make
    sure that Chrome exits. Chrome usually exits by itself at that time.

    The hook calls `on_state_change` each time the result of works changes,
    and each time the number of the pages changes. The new state is in
    place at the call.

    The hook calls each callable in its own thread, which reads the pipe of
    Chrome, and it reads nothing during the call. So a callable must not
    wait for Chrome, and must return in a short time.

    Any thread can call works and has_page.

    `send` sends another command on the pipe of the hook, and any thread can
    call it. The hook calls the `then` of the command in its own thread.

    Raises ValueError when `app_url` cannot be parsed into a scheme, a host
    and a port.
    """

    def __init__(
        self,
        *,
        from_chrome: BufferedReader,
        to_chrome: BufferedWriter,
        app_url: str,
        open_url_in_default_browser: Callable[[str], None],
        terminate_chrome: Callable[[], None],
        on_state_change: Callable[[], None],
        warn: Callable[[str], None],
    ) -> None:
        app_origin = _parse_origin(app_url)
        if app_origin is None:
            raise ValueError(f"cannot parse the URL {app_url!r} of the app")
        self._connection = Connection(from_chrome=from_chrome, to_chrome=to_chrome)
        self.send: CommandSender = self._connection.send
        self._app_origin = app_origin
        self._open_url_in_default_browser = open_url_in_default_browser
        self._terminate_chrome = terminate_chrome
        self._on_state_change = on_state_change
        self._warn = warn
        self._reports_pages = False
        self._pauses_documents = False
        self._stopped = False
        self._works = False
        # The keys are the ids of the pages that Chrome has reported. The
        # target id of a page is also the frame id of its main frame.
        self._attached_by_page_id: dict[str, bool] = {}
        # After the hook asks Chrome to close a page, Chrome can still pause
        # a request of the page, and can still report a new URL for the page.
        self._closing_pages: set[str] = set()

    def _build_rejection_handler(self, description: str) -> ReplyHandler:
        def report(reply: Message) -> None:
            if "error" in reply:
                self._warn(f"Chrome rejected {description}: {reply['error'].get('message')!r}")

        return report

    def works(self) -> bool:
        """Returns whether the hook keeps the pages of Chrome on the app."""
        return self._works

    def _start_to_work_after_both_commands(self) -> None:
        # A stopped hook still reads the replies of Chrome.
        if self._reports_pages and self._pauses_documents and not self._stopped:
            self._works = True
            self._on_state_change()

    def _on_discovery_set(self, reply: Message) -> None:
        # Without the discovery, the hook cannot close a page that shows
        # another site without a request that the hook can pause, so the
        # hook dies on the failure.
        if "error" in reply:
            raise RuntimeError(
                f"Chrome rejected the discovery of pages: {reply['error'].get('message')}"
            )
        self._reports_pages = True
        self._start_to_work_after_both_commands()

    def _on_interception_started(self, reply: Message) -> None:
        # Without the interception, the hook can stop no request, so the
        # hook dies on the failure.
        if "error" in reply:
            raise RuntimeError(
                f"Chrome rejected the interception of documents: {reply['error'].get('message')}"
            )
        self._pauses_documents = True
        self._start_to_work_after_both_commands()

    def _is_on_app(self, url: str) -> bool:
        # The origin of a blob URL is the origin of the http or https URL
        # that follows "blob:" ("Origin" in the URL standard).
        #
        # The origin of the app is not None, so the result is False for a URL
        # that the hook cannot parse.
        return _parse_origin(url.removeprefix("blob:")) == self._app_origin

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
        origin = _parse_origin(url)
        if origin is None:
            self._warn(
                f"{quote_untrusted_text(url)} was not opened, because normalbox cannot read"
                " its scheme, its host and its port"
            )
        elif origin.scheme in _OPENED_SCHEMES:
            # Nothing checks that the user chose the URL. The hook closes
            # the page of the URL, so a page opens 1 URL. A page opens only
            # when normalbox starts a window and right after an action of
            # the user, so the app can open 1 URL of its choice for each
            # window that normalbox starts and for each action of the user.
            self._open_url_in_default_browser(url)
        else:
            self._warn(
                f"{quote_untrusted_text(url)} was not opened, because only http and https"
                " links are opened"
            )

    def _move_page_out(self, request: _PausedRequest) -> None:
        self._abort(request)
        self._close_page(request.frame_id, url=request.url)
        self._open_outside_profile(request.url)

    def _on_frame_identified(self, *, request: _PausedRequest, target_info_reply: Message) -> None:
        if "error" not in target_info_reply:
            if target_info_reply["result"]["targetInfo"]["type"] == "page":
                self._move_page_out(request)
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
                f" whether its frame is a page: {target_info_reply['error'].get('message')!r}"
            )
            self._abort(request)

    def _is_known_page(self, frame_id: str) -> bool:
        return frame_id in self._attached_by_page_id

    def _on_request_paused(self, params: Message) -> None:
        request = _PausedRequest(
            request_id=params["requestId"], url=params["request"]["url"], frame_id=params["frameId"]
        )
        if request.frame_id in self._closing_pages:
            # The URL of an earlier request of the page was opened, or the
            # page showed another site. The page loads this URL without an
            # action of the user, so the hook stops the request and does not
            # give the URL to open_url_in_default_browser.
            self._abort(request)
        elif self._is_on_app(request.url):
            # The URL can be a blob URL of the app. Chromium 158.0.8127.107
            # does not pause a request of a blob URL
            # (NavigationURLLoaderImpl::Start in
            # content/browser/loader/navigation_url_loader_impl.cc), but
            # the hook does not rely on that.
            self._continue(request)
        elif self._is_known_page(request.frame_id):
            self._move_page_out(request)
        else:
            # The hook assumes that Chrome can pause a request of a page
            # before it reports the page, so Chrome tells whether the frame
            # is a page.
            #
            # TODO: Check whether that order can occur. If it cannot, load
            # the document of a frame that the hook does not know, and do
            # not ask Chrome. In the source of Chromium 158.0.8127.107, the
            # order does not occur for a window that a page opens
            # (WebContentsImpl::ShowCreatedWindow and
            # WebContentsImpl::CreateNewWindow in
            # content/browser/web_contents/web_contents_impl.cc), and for a
            # new tab (Navigate in
            # chrome/browser/ui/navigator/browser_navigator.cc). The other
            # ways that create a page, such as a DevTools window, are not
            # checked.
            self._connection.send(
                "Target.getTargetInfo",
                params={"targetId": request.frame_id},
                then=lambda reply: self._on_frame_identified(
                    request=request, target_info_reply=reply
                ),
            )

    def _is_another_site(self, origin: _Origin) -> bool:
        # Chrome also reports URLs that are not URLs of sites, such as
        # chrome://newtab/ and about:blank.
        return origin.scheme in _OPENED_SCHEMES and origin != self._app_origin

    def _on_page_committed(self, *, page_id: str, url: str) -> None:
        # A request that the hook stops does not lead here. With Chrome
        # 159 on Linux, Chrome sent no event after the hook stopped a
        # request of a page. This held for a navigation that a script of
        # the page started, and for one that Page.navigate started with
        # the transition type `typed`.
        origin = _parse_origin(url)
        if origin is None:
            # The hook cannot tell whether the page shows a site, and a page
            # that shows a site must not stay.
            self._close_page(page_id, url=url)
            self._warn(
                f"the page of {quote_untrusted_text(url)} was closed, because"
                " normalbox cannot read the scheme, the host and the port of the URL"
            )
        elif self._is_another_site(origin):
            self._close_page(page_id, url=url)
            self._warn(
                f"the page of {quote_untrusted_text(url)} was closed, because the"
                " page showed the site"
                " without a request that the link hook can stop"
            )

    def _on_page_changed(self, *, page_id: str, url: str, attached: bool) -> None:
        if page_id in self._closing_pages:
            return
        old_attached = self._attached_by_page_id.get(page_id)
        # Chrome 158.0.8127.107 sends the event in the following cases
        # (content/browser/devtools):
        # - A navigation of the page commits
        #   (RenderFrameDevToolsAgentHost::DidFinishNavigation in
        #   render_frame_devtools_agent_host.cc).
        # - The first DevTools client attaches to the page, or the last one
        #   detaches from it (DevToolsAgentHostImpl::AttachClient and
        #   DevToolsAgentHostImpl::DetachClient in
        #   devtools_agent_host_impl.cc).
        if attached == old_attached:
            self._on_page_committed(page_id=page_id, url=url)
        else:
            # Either the hook does not know the page, so that `old_attached`
            # is None, or a DevTools client attached or detached. The hook
            # cannot tell which case sent the event for a page that it does
            # not know, and no navigation commits when a client attaches or
            # detaches.
            self._attached_by_page_id[page_id] = attached

    def has_page(self) -> bool:
        """Returns whether Chrome has a page that the hook knows."""
        # Another thread can call the method without a lock, because the
        # method reads the dict in 1 operation, and only the thread of the
        # hook changes the dict.
        return bool(self._attached_by_page_id)

    def _on_target_event(self, *, method: str, params: Message) -> None:
        if method in ("Target.targetCreated", "Target.targetInfoChanged"):
            target_info = params["targetInfo"]
            if target_info["type"] != "page":
                return
            page_id = target_info["targetId"]
            attached = target_info["attached"]
            if method == "Target.targetCreated":
                # The hook does not read the URL of this event, because the
                # URL can be the URL of a request that the page has not
                # loaded. With Chrome 159 on Linux, the event gave the URL
                # of Target.createTarget before Chrome paused the request
                # of that URL. It also gave the URL of a link for the new
                # page of a Ctrl+click, of a middle click and of a
                # Shift+click. RenderFrameDevToolsAgentHost::GetURL in
                # content/browser/devtools/render_frame_devtools_agent_host.cc
                # of Chromium 158.0.8127.107 gives the URL for both.
                self._attached_by_page_id[page_id] = attached
            else:
                self._on_page_changed(page_id=page_id, url=target_info["url"], attached=attached)
        elif method == "Target.targetDestroyed":
            self._attached_by_page_id.pop(params["targetId"], None)
            self._closing_pages.discard(params["targetId"])

    def _on_event(self, message: Message) -> None:
        method = message["method"]
        params = message["params"]
        if method == "Fetch.requestPaused":
            self._on_request_paused(params)
        else:
            old_page_count = len(self._attached_by_page_id)
            self._on_target_event(method=method, params=params)
            if len(self._attached_by_page_id) != old_page_count:
                self._on_state_change()

    def _on_death(self, cause: Exception) -> None:
        self._stopped = True
        if self._works:
            self._works = False
            # The hook must close Chrome also when the report fails.
            try:
                self._on_state_change()
            except Exception as report_error:
                self._warn(f"cannot report that the link hook stopped: {report_error!r}")
        self._warn(f"normalbox closes Chrome, because the link hook died: {cause!r}")
        self._connection.finish_sending()
        # The hook must still read the pipe after this failure.
        try:
            self._terminate_chrome()
        except Exception as termination_error:
            self._warn(f"cannot make sure that Chrome exits: {termination_error!r}")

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
            try:
                self._connection.drain_until_end()
            except Exception as drain_error:
                self._on_death(drain_error)
        except Exception as hook_error:
            self._on_death(hook_error)
            # A write of Chrome waits while the pipe is full, so the hook
            # keeps reading.
            try:
                self._connection.drain_until_end()
            # The thread of the hook is the only place that can report a
            # failure of the hook.
            except Exception as drain_error:
                self._warn(f"the link hook stopped reading the pipe of Chrome: {drain_error!r}")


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


def start_url_opener(
    *, before_open: Callable[[str], None], warn: Callable[[str], None]
) -> Callable[[str], None]:
    """Starts a thread that opens URLs with xdg-open, and returns the callable that takes a URL.

    The returned callable returns without a wait. The thread opens the URLs
    in the order in which the callable took them. `before_open` receives
    each URL in that thread, before xdg-open starts for the URL.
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

    threading.Thread(target=open_urls, daemon=True).start()
    return urls.put

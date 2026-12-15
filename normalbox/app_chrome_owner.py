import contextlib
import threading
from collections.abc import Callable, Iterator

from .browser import MISSING_LINK_HOOK_EXPLANATION, ChromeWithLinkHook, ChromeWithLinkHookStarter
from .errors import CommandError
from .workspace import Workspace

_CHROME_CLOSE_TIMEOUT_IN_SECONDS = 10
_HOOK_WAIT_TIMEOUT_IN_SECONDS = 30
_WINDOW_WAIT_TIMEOUT_IN_SECONDS = 30


class AppChromeGone(Exception):
    pass


def _start_daemon_thread(target: Callable[[], None]) -> None:
    threading.Thread(target=target, daemon=True).start()


# A thread that takes more than 1 lock of the 3 types below takes them in the
# following order: `_close_state_condition` of _PagelessChromeCloser,
# `_chrome_state_changed` of AppChromeOwner, and then `_chromes_condition` of
# _ChromeRegistry.


class _ChromeRegistry:
    """Holds each Chrome that normalbox started until it exits, and closes the Chrome processes.

    At most 1 thread closes each Chrome. Any thread can call each method.
    """

    def __init__(self, *, ws: Workspace, warn: Callable[[str], None]) -> None:
        self._ws = ws
        self._warn = warn
        self._chromes_condition = threading.Condition()
        self._chromes: set[ChromeWithLinkHook] = set()
        self._chromes_being_closed: set[ChromeWithLinkHook] = set()
        self._running_close_each_count = 0
        self._each_closed_chrome_exited_in_time = True
        self._closed = False

    def any_running(self) -> bool:
        with self._chromes_condition:
            return bool(self._chromes)

    def held_chromes(self) -> list[ChromeWithLinkHook]:
        with self._chromes_condition:
            return list(self._chromes)

    def is_closed(self) -> bool:
        """Returns whether close_all has run."""
        with self._chromes_condition:
            return self._closed

    def _wait_for(self, chrome: ChromeWithLinkHook) -> None:
        try:
            chrome.wait()
        except CommandError as exit_error:
            self._warn(str(exit_error))
        finally:
            with self._chromes_condition:
                self._chromes.discard(chrome)
                self._chromes_being_closed.discard(chrome)

    def _close_or_warn(self, chrome: ChromeWithLinkHook) -> bool:
        """Closes `chrome`, and returns whether it exited in time.

        A failure becomes a warning.
        """
        try:
            if chrome.close(timeout_in_seconds=_CHROME_CLOSE_TIMEOUT_IN_SECONDS):
                return True
        except Exception as close_error:
            self._warn(
                f"cannot close Chrome of {self._ws.name}: {close_error!r}, so normalbox"
                " ended its process"
            )
            return False
        self._warn(
            f"Chrome of {self._ws.name} did not exit in {_CHROME_CLOSE_TIMEOUT_IN_SECONDS}"
            " seconds, so normalbox ended its process"
        )
        return False

    def hold(self, chrome: ChromeWithLinkHook) -> None:
        """Holds `chrome` until it exits.

        After close_all has run, the method closes `chrome`, waits for its
        exit and raises AppChromeGone.
        """
        with self._chromes_condition:
            closed_during_start = self._closed
            if not closed_during_start:
                self._chromes.add(chrome)
        if closed_during_start:
            # close_all has run without this Chrome. The wait releases what
            # the start of the Chrome holds.
            self._close_or_warn(chrome)
            self._wait_for(chrome)
            raise AppChromeGone
        _start_daemon_thread(lambda: self._wait_for(chrome))

    def close_each(self, chromes: list[ChromeWithLinkHook]) -> None:
        """Closes each Chrome of `chromes` that the registry holds, unless close_all has run."""
        with self._chromes_condition:
            if self._closed:
                return
            chromes_to_close = [
                chrome
                for chrome in chromes
                if chrome in self._chromes and chrome not in self._chromes_being_closed
            ]
            self._chromes_being_closed.update(chromes_to_close)
            self._running_close_each_count += 1
        each_chrome_exited_in_time = False
        try:
            results = [self._close_or_warn(chrome) for chrome in chromes_to_close]
            each_chrome_exited_in_time = all(results)
        finally:
            # close_all reads the result when the count becomes 0, so both
            # change together.
            with self._chromes_condition:
                if not each_chrome_exited_in_time:
                    self._each_closed_chrome_exited_in_time = False
                self._running_close_each_count -= 1
                self._chromes_condition.notify_all()

    def close_all(self) -> bool:
        """Closes each Chrome, and makes hold fail from then on.

        Returns whether each Chrome exited in time, including each Chrome
        that close_each closed.
        """
        with self._chromes_condition:
            self._closed = True
            # A Chrome that a running close_each closes can still run, and the
            # caller continues its stop only after each Chrome has been
            # closed.
            self._chromes_condition.wait_for(lambda: self._running_close_each_count == 0)
            chromes = list(self._chromes - self._chromes_being_closed)
            each_closed_chrome_exited_in_time = self._each_closed_chrome_exited_in_time
        results = [self._close_or_warn(chrome) for chrome in chromes]
        return all(results) and each_closed_chrome_exited_in_time


def _runs_with_page(chrome: ChromeWithLinkHook) -> bool:
    return chrome.has_page() and not chrome.has_exited()


def _runs_without_page(chrome: ChromeWithLinkHook) -> bool:
    return not (chrome.has_page() or chrome.has_exited())


class _PagelessChromeCloser:
    """Closes each Chrome of `registry` that runs without a page, on request.

    During a suspension, the closer keeps a request. It serves the request
    after the last suspension ends.
    """

    def __init__(self, registry: _ChromeRegistry) -> None:
        self._registry = registry
        self._close_state_condition = threading.Condition()
        self._suspension_count = 0
        self._close_is_requested = False
        self._is_closing = False

    def _close(self) -> None:
        try:
            self._registry.close_each(
                [chrome for chrome in self._registry.held_chromes() if _runs_without_page(chrome)]
            )
        finally:
            with self._change_close_state():
                self._is_closing = False

    @contextlib.contextmanager
    def _change_close_state(self) -> Iterator[None]:
        """Holds `_close_state_condition` for the with block, which changes the state.

        After the block, the method wakes each thread that waits for the
        state, and starts the requested close when the state allows it.
        """
        with self._close_state_condition:
            yield
            self._close_state_condition.notify_all()
            if self._close_is_requested and self._suspension_count == 0 and not self._is_closing:
                # The state changes only after the thread has started, so
                # that a thread that cannot start leaves the request for the
                # next change. The thread cannot end its close before the
                # state changes, because it needs the lock for that.
                _start_daemon_thread(self._close)
                self._close_is_requested = False
                self._is_closing = True

    @contextlib.contextmanager
    def suspend(self) -> Iterator[None]:
        """Suspends the closer for the with block.

        The block starts after a running close ends. Any number of threads
        can be in such a block at a time.
        """
        with self._change_close_state():
            self._close_state_condition.wait_for(lambda: not self._is_closing)
            self._suspension_count += 1
        try:
            yield
        finally:
            with self._change_close_state():
                self._suspension_count -= 1

    def request_close(self) -> None:
        """Asks the closer to close the Chrome processes in another thread.

        The method returns without a wait. The closer closes each Chrome
        that runs without a page when that thread runs.
        """
        with self._change_close_state():
            self._close_is_requested = True


class AppChromeOwner:
    """Starts and closes the Chrome processes that show the app of 1 workspace.

    The owner starts Chrome processes to open a window, and holds each
    Chrome until the Chrome exits. It closes a Chrome that runs without a
    page, unless a window opens at that time. Any thread can call each
    method.
    """

    def __init__(self, starter: ChromeWithLinkHookStarter) -> None:
        self._starter = starter
        self._ws = starter.launcher.ws
        self._registry = _ChromeRegistry(ws=self._ws, warn=starter.warn)
        self._closer = _PagelessChromeCloser(self._registry)
        self._chrome_state_changed = threading.Condition()

    def any_running(self) -> bool:
        return self._registry.any_running()

    def close_all(self) -> bool:
        """Closes each Chrome, and makes open_window fail from then on.

        Returns whether each Chrome exited in time, including each Chrome
        that was closed because it ran without a page. A failure with 1
        Chrome becomes a warning, and the others are still closed.
        """
        return self._registry.close_all()

    def _on_chrome_state_change(self) -> None:
        # Another thread holds `_chrome_state_changed` only while it checks
        # whether its wait has ended, so the method does not wait for long.
        with self._chrome_state_changed:
            self._chrome_state_changed.notify_all()
        self._closer.request_close()

    def _wait_until_a_chrome_takes_the_window(
        self, started_chromes: list[ChromeWithLinkHook]
    ) -> None:
        """Waits until each started Chrome has exited or has a page, and 1 Chrome has a page.

        Raises AppChromeGone when close_all has run. Raises CommandError
        when the wait reaches its time limit, and when each Chrome has
        exited.
        """

        def has_a_window() -> bool:
            # A started Chrome that runs without a page can still give its
            # request to another Chrome. After each started Chrome has
            # exited, the Chrome that took the request can still have no
            # page, when its last window closed before the request.
            return not any(_runs_without_page(chrome) for chrome in started_chromes) and any(
                _runs_with_page(chrome) for chrome in self._registry.held_chromes()
            )

        def no_window_can_come() -> bool:
            return self._registry.is_closed() or all(
                chrome.has_exited() for chrome in self._registry.held_chromes()
            )

        with self._chrome_state_changed:
            wait_ended_in_time = self._chrome_state_changed.wait_for(
                lambda: has_a_window() or no_window_can_come(),
                timeout=_WINDOW_WAIT_TIMEOUT_IN_SECONDS,
            )
            if self._registry.is_closed():
                raise AppChromeGone
            if not wait_ended_in_time:
                raise CommandError(
                    f"Chrome showed no window of {self._ws.name} in"
                    f" {_WINDOW_WAIT_TIMEOUT_IN_SECONDS} seconds"
                )
            if not has_a_window():
                raise CommandError(
                    f"each Chrome of {self._ws.name} exited before it showed a window"
                )

    def _start_the_chromes_of_a_window(self) -> list[ChromeWithLinkHook]:
        """Starts the 2 Chrome processes that open a window, and returns them.

        The registry holds each Chrome before the method continues.

        Raises AppChromeGone when close_all has run. The registry
        has then closed a Chrome that started during that call. Raises
        CommandError when the hook of a Chrome does not work at the time
        limit of the wait that follows the first start. The method then
        starts no second Chrome.
        """
        # The hook must pause the requests of the first document of the
        # window, because that document can redirect to another site. A
        # Chrome cannot pause them for a window that it opens at its own
        # start. So the window must open in a Chrome that already runs with a
        # working hook, and the first start provides such a Chrome when no
        # Chrome of the profile runs.
        #
        # The design relies on the following behaviors of Chrome. The source
        # of Chromium 158.0.8127.107 shows each one at the places below it.
        #
        # 1. Chrome decides whether DevTools pauses the requests of a
        #    navigation when it creates the loader of the navigation. A
        #    redirect uses the same loader.
        #
        #        NavigationURLLoaderImpl::NavigationURLLoaderImpl
        #            content/browser/loader/navigation_url_loader_impl.cc
        #        FetchHandler::MaybeCreateProxyForInterception
        #            content/browser/devtools/protocol/fetch_handler.cc
        #
        # 2. A Chrome opens the windows of its start before its main loop
        #    runs, and it handles each command of the pipe as a task of that
        #    loop.
        #
        #        ChromeBrowserMainParts::PreMainMessageLoopRunImpl
        #            chrome/browser/chrome_browser_main.cc
        #        PipeReaderBase::HandleMessage
        #            content/browser/devtools/devtools_pipe_handler.cc
        #
        # 3. A Chrome that starts with `--no-startup-window` and a DevTools
        #    pipe runs until DevTools closes it or its pipe ends, also while
        #    it has no window.
        #
        #        ChromeDevToolsManagerDelegate::ChromeDevToolsManagerDelegate
        #            chrome/browser/devtools/chrome_devtools_manager_delegate.cc
        #
        # 4. A running Chrome opens no window for a request that has
        #    `--no-startup-window`.
        #
        #        StartupBrowserCreator::ProcessCmdLineImpl
        #            chrome/browser/ui/startup/startup_browser_creator.cc
        #
        # Because of 1 and 2, the navigation of a window that a Chrome opens
        # at its start can begin before Chrome accepts `Fetch.enable`, and
        # Chrome then cannot pause any request of that navigation. Because of
        # 3, the first Chrome keeps running without a window, and the second
        # Chrome gives the window to it. Because of 4, the first start changes
        # nothing when a Chrome of the profile runs.
        windowless_chrome = self._starter.start_without_window(
            on_state_change=self._on_chrome_state_change
        )
        self._registry.hold(windowless_chrome)
        # The Chrome that opens the window must have a working hook before
        # the request of the window exists.
        if not self._starter.all_hooks_work.wait(timeout_in_seconds=_HOOK_WAIT_TIMEOUT_IN_SECONDS):
            raise CommandError(
                f"normalbox opened no window of {self._ws.name} after a wait of"
                f" {_HOOK_WAIT_TIMEOUT_IN_SECONDS} seconds."
                f" {MISSING_LINK_HOOK_EXPLANATION}"
            )
        if self._registry.is_closed():
            # A stop arrived during the wait. A Chrome that started now would
            # find no running Chrome with a working hook.
            raise AppChromeGone
        windowed_chrome = self._starter.start_with_app_window(
            on_state_change=self._on_chrome_state_change
        )
        self._registry.hold(windowed_chrome)
        return [windowless_chrome, windowed_chrome]

    def open_window(self) -> None:
        """Opens a window of the app, and returns after a Chrome has taken the window.

        A Chrome has taken the window when it shows a page, or when it has
        received the request for the window. When a Chrome had a page before
        the call, the method can return before the new window appears, and
        it does not detect a new window that never appears.

        Raises AppChromeGone when close_all has run. Raises CommandError
        when the window cannot open for another reason.
        """
        try:
            # A Chrome that starts for the window has no page until the
            # window appears, and the window needs that Chrome. So the closer
            # must stay suspended until a Chrome has taken the window.
            with self._closer.suspend():
                if self._registry.is_closed():
                    raise AppChromeGone
                self._wait_until_a_chrome_takes_the_window(self._start_the_chromes_of_a_window())
        finally:
            # A window that did not open can leave a Chrome without a page.
            self._closer.request_close()

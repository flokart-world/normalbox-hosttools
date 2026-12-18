# The link hook

The link hook keeps the pages of the profile of the workspace on the app.
It gives the URL of some pages to `xdg-open`, and so to the default
browser of the user. This file lists the ways in which a page can reach
another site, and how each one is handled. When browsers get a new
feature, the feature must be checked against this list and added to the
list with the result of the check. The file also describes the relay of
the callback of a sign-in. A URL that the hook gives to `xdg-open` can
start such a relay.

## Why the hook exists

Without the hook, a link that the app opens in a new window would open in
the profile of the workspace. That profile is not suitable for opening
the sites of such links, for the following reasons:

- A program in the box can change the code of the app. When the user
  signs in to a site in the profile, such as for the authentication of
  Claude Code, a page of the app could send requests that carry the
  cookies of the session, and act on the site as the user.
- The profile has none of the sign-ins, the saved passwords and the
  extensions of the user, such as a password manager.
- The profile asks sites for English pages, because normalbox sets the
  languages of the profile so that the app is in English.

## What the hook relies on

A page can navigate to another site without an action of the user, for
example by setting `location.href` many times. So the hook must see each
request of a document before Chrome loads it. The hook drives Chrome
through the DevTools Protocol, which pauses such a request until the hook
answers (`Fetch.enable` with the resource type `Document`).

The hook does not detect each way by itself. It relies on 2 rules of
Chrome:

1. **A page loads a site only with a request of a document.** The hook
   pauses each request of a document in the whole browser. It loads a
   document of the app, and stops the other documents of a page. So a
   new way to load a page is stopped when Chrome makes such a request for
   it. For a way that shows a site without such a request, the hook closes
   the page after Chrome reports the URL of the site for the page.
   ["Responses that a page might show later"](#responses-that-a-page-might-show-later)
   describes this case.
2. **A new page opens only right after an action of the user.** The hook
   closes a page that requests a document of another site, and gives an
   http or https URL of the request to `xdg-open`. It does not check that
   the user chose the URL. A page opens 1 URL, because the hook closes
   the page. A page is either the window that `open` starts or a new
   page, and the popup blocker of Chrome limits the new pages to 1 page
   for each click or key press of the user ("user activation" in the HTML
   standard). So the app opens 1 URL for each window that `open` starts,
   and 1 URL for each action of the user. A way that opens a new page
   without an action breaks this limit.

Rule 1 holds for each navigation that uses the loader of the network,
because Chrome gives that loader to DevTools
(`NavigationURLLoaderImpl::CreateNetworkLoaderFactory()` in
`content/browser/loader/navigation_url_loader_impl.cc`).
The rows below name this as "the loader of the network".

The HTML standard defines the limit of rule 2 for a browser that has a
popup blocker
(["The rules for choosing a navigable"](https://html.spec.whatwg.org/multipage/document-sequences.html#the-rules-for-choosing-a-navigable)).
Such a browser opens no new page for a window that has no transient
activation, and it consumes the activation when it opens a new page.
Chrome blocks a popup without an action unless the profile has the
setting that allows the popups of the page (`ShouldBlockPopup()` in
`components/blocked_content/popup_blocker.cc`). Therefore rule 2 does
not hold for a page whose popups the user allows in the settings of the
profile.

The hook closes a page with the command `Target.closeTarget`, and it
relies on Chrome to close the page. Of the ways in which Chrome opens a
page, the authors have examined only the ones that this file lists.
Chrome can have another way that opens a page without an action of the
user. The limit of rule 2 does not hold for a page that opens in such a
way. Chrome can also have a page that it does not close for this
command. After the hook sends this command for a page, the hook stops
each request of the page for a document, and gives no URL of the page
to `xdg-open`. The hook also no longer reads the URLs that Chrome
reports for the page. So a page that Chrome does not close can show
another site by a navigation for which the hook receives no request.
["Responses that a page might show later"](#responses-that-a-page-might-show-later)
describes such navigations.

The hook also relies on `xdg-open` of the host, which must meet
[the requirements of `xdg-open`](xdg-open.md).

## While the hook does not work

The hook stops a window from showing a page of another site only in a
Chrome in which the hook works. The hook does not work in a Chrome in
the following cases:

- Chrome has not accepted the command that reports the pages and the
  command that pauses the requests of documents.
- Chrome does not answer the commands. When the policy
  `RemoteDebuggingAllowed` of Chrome is false, Chrome does not start
  the DevTools pipe (`RemoteDebuggingServer::GetInstance()` in
  `chrome/browser/devtools/remote_debugging_server.cc` of Chromium
  158.0.8127.107).
- The hook stopped, as
  ["When the hook cannot continue"](#when-the-hook-cannot-continue)
  describes, and Chrome has not exited.

[`open`](commands.md#open) opens no window while the hook does not work.
An `open` that fails closes each Chrome of the profile for which the hook
has reported no page. A Chrome in which the hook has never worked is such
a Chrome.

The app gateway relays no byte of a connection of the profile
while the hook does not work in a running Chrome of a window, as
["The wait for the link hook"](app-gateway.md#the-wait-for-the-link-hook)
states.

## The first document of a window

normalbox opens each window in a Chrome in which the hook already
works. So the hook pauses the requests of the first document of a window
that [`open`](commands.md#open) starts, also when that document
redirects to another site.

There is 1 exception. When that Chrome exits before it receives the
request for the window, a new Chrome opens the window at its own start,
and Chrome can leave the requests of the first document of that window
without a pause. The comments of `AppChromeOwner` in
`normalbox/app_chrome_owner.py` name the places in the source of Chromium
that show this. The hook still closes the window when it shows another
site, as
["Responses that a page might show later"](#responses-that-a-page-might-show-later)
describes.

## When the hook cannot continue

Without the hook, the links of the app would open in the profile of the
workspace. So normalbox closes Chrome and warns in the following cases:

- Chrome rejects the command that reports the pages, or the command that
  pauses the requests of documents.
- The hook cannot read the DevTools pipe of Chrome.
- Chrome sends a message that the hook cannot handle.

normalbox closes the input of the DevTools pipe, and does not end the
pause of the requests. Chrome 159 on Linux exited when that input ended.
On WSL, the bridge asks Chrome of Windows to close when its input ends,
and terminates Chrome 10 seconds later when Chrome still runs. When the
process that normalbox started still runs after 15 seconds, normalbox
terminates the process and warns again. The workspace keeps running, and
[`open`](commands.md#open) opens a new window.

The hook keeps running after a URL that it cannot parse. The hook handles
such a URL as a URL of another site, and does not give it to `xdg-open`.
An example is a URL whose port is greater than 65535.

## The basis of each row

The column "Basis" of each table names what supports the row. It has the
following forms:

- A file of Chromium. The path is a path in the source of Chromium
  158.0.8127.107.
- A section of the HTML standard.
- "The hook". The row describes the code of the hook, and the unit tests
  of the hook check it.

## Ways that load a site without a request of a document

These ways are outside rule 1.

| Way | Handling | Basis |
|---|---|---|
| A link of a scheme other than http and https, such as mailto | Chrome gives a link of mailto to the handler of the scheme on the host. For another scheme, Chrome first asks the user, unless the user has allowed the scheme for the page. A page can do this once without an action, and then once for each input. The first one is accepted. | `ExternalProtocolHandler::GetBlockState()` and `ExternalProtocolHandler::LaunchUrl()` in `chrome/browser/external_protocol/external_protocol_handler.cc`, and `ExternalProtocolObserver::DidGetUserInteraction()` in `chrome/browser/external_protocol/external_protocol_observer.cc` |
| `<link rel=prefetch>`, `fetch()` and other requests that are not documents | The request reaches the site from the profile when the site has a public address. The app gateway reaches no other address. See ["The destinations that the gateway connects to"](app-gateway.md#the-destinations-that-the-gateway-connects-to). | The type `RequestPattern` in `third_party/blink/public/devtools_protocol/domains/Fetch.pdl`. Chrome pauses only the requests of the resource type that the hook names. |
| Speculation rules (prefetch) | The hook does not pause the request. The hook closes a page that shows the response. See ["Responses that a page might show later"](#responses-that-a-page-might-show-later). | `CreatePrefetchURLLoaderFactory()` in `content/browser/preloading/prefetch/prefetch_url_loader_factory_utils.cc`, which gives the loader of the prefetch no DevTools, and the hook |
| Speculation rules (prerender) | Chrome renders no page in advance, because normalbox starts Chrome with `--disable-features=Prerender2`. Chrome can make a prefetch for such a rule (the feature `Prerender2FallbackPrefetchSpecRules`), and the row above applies to that prefetch. | `PrerenderHostRegistry::CreateAndStartHost()` in `content/browser/preloading/prerender/prerender_host_registry.cc`, and `PrerendererImpl` in `content/browser/preloading/prerenderer_impl.cc` for the prefetch |
| A signed exchange of another site that a URL of the app returns | The hook pauses the request of the URL of the app, and continues it. Chrome then makes no request for the response inside the signed exchange, so the navigation can commit to the URL of the other site. The hook closes a page that shows the response. See ["Responses that a page might show later"](#responses-that-a-page-might-show-later). When Chrome does not accept the signed exchange, Chrome loads the URL of the other site through the loader of the network, and the hook pauses that request. | `SignedExchangeRequestHandler::MaybeCreateLoader()` in `content/browser/web_package/signed_exchange_request_handler.cc`, and the hook |
| A navigation to a site that has a Service Worker in the profile | Chrome asks the Service Worker for the response first. When the Service Worker gives the response, the navigation does not use the loader of the network. Chrome can also send the request of the navigation to the site through a loader that Chrome does not give to DevTools, for example for a navigation preload. The hook closes a page that shows either response. See ["Responses that a page might show later"](#responses-that-a-page-might-show-later). | `ServiceWorkerMainResourceLoaderInterceptor::CreateForNavigation()` in `content/browser/service_worker/service_worker_main_resource_loader_interceptor.cc`, `ServiceWorkerClient::CreateNetworkURLLoaderFactory()` in `content/browser/service_worker/service_worker_client.cc` for the other loader, and the hook |

## Ways that open a new page

These ways rely on rule 2. The hook closes the new page, and gives the URL
to `xdg-open`.

| Way | Handling | Basis |
|---|---|---|
| `window.open` or a link to `_blank` after an action | 1 page for each action. | "The rules for choosing a navigable" in the HTML standard |
| `window.open` without an action, including after a delay of 10 seconds | The popup blocker opens no page. | "The rules for choosing a navigable" in the HTML standard. The activation of Chrome ends 5 seconds after the action (`kActivationLifespan` in `third_party/blink/public/common/frame/user_activation_state.h`). |
| A form to `_blank` without an action | The popup blocker opens no page. | "The rules for choosing a navigable" in the HTML standard |
| An opener that navigates its popup of `about:blank` many times without an action | 1 URL opens, because the hook closes the popup at its first request. | The hook |
| A new page that a URL of the app redirects to another site | The redirected request is paused too, and 1 URL opens. | The event `requestPaused` in `third_party/blink/public/devtools_protocol/domains/Fetch.pdl`, and the hook |
| An http or https URL in a new tab or in a browser window. An example is a URL that the user types in the address bar of a new tab. Another example is a URL that the user types in the address bar of a browser window. The window of the app has the menu item "Open browser window", which opens such a window. | The hook closes the tab, and gives the URL to `xdg-open`. | The loader of the network, and the hook. The message `IDS_APP_MENU_NEW_WEB_PAGE` in `chrome/app/generated_resources.grd` holds the text "Open browser window" of the menu item. |
| A new page whose event `Target.targetCreated` arrives after the paused request of the page | The hook asks Chrome with `Target.getTargetInfo` whether the frame of the request is a page. | The hook |
| A link dropped on a page that cancels neither of the events `dragover` and `drop`, or cancels only one of them | Chrome opens the URL in a new page, and does not navigate the page. The hook closes the new page, and gives the URL to `xdg-open`. | `DragController::PerformDrop()` in `third_party/blink/renderer/core/page/drag_controller.cc`, and the hook |

The page of a new tab can have a URL of the scheme `chrome`. An example is
`chrome://newtab/`, which Chrome opens for a new tab of a browser window
(`GetNewTabURL()` in `chrome/browser/ui/browser_tabstrip.cc`). Chrome loads
a URL of such a scheme without the loader of the network
(`NavigationURLLoaderImpl::Start()` in
`content/browser/loader/navigation_url_loader_impl.cc`), so the hook
receives no request, and the tab stays.

A page that cancels both `dragover` and `drop` receives the dropped link.
Chrome opens no page for such a page. `DragController::PerformDrop()`
sends `drop` to a page that canceled `dragover`, and returns when the page
cancels `drop`. The HTML standard defines that the page receives the
drop when the page cancels both events. It does not define whether the
browser opens the link in the other cases ("Processing model" in
https://html.spec.whatwg.org/multipage/dnd.html). So whether a drop opens
a link depends on the page. A program in the box can change the code of
the app so that its page cancels both events
(["Why the hook exists"](#why-the-hook-exists)). The page then gets the
data of the drop through the `DataTransfer` of the event, such as the URL
of the link. But a program in the box can already put any URL in the code
of the app. So the drop gives the page no new way to load a site.

A URL that the hook gives to `xdg-open` can also start a relay of a
callback, before `xdg-open` opens the URL.
["Callbacks of sign-ins"](#callbacks-of-sign-ins) describes when a relay
starts and when it closes. Rule 2 limits these URLs too, so the app can
start a relay once for each window that `open` starts, and once for each
action of the user. While a relay runs, the programs and the pages on the
host can connect to the port of the relay, and reach the program in the
container that listens on the port.

## Ways that navigate a page of the app

Some of these ways, such as setting `location.href`, need no action of the
user. The hook handles a page of the app as it handles a new page. It
closes the page at the first request of the page for a document of
another site, and gives the URL to `xdg-open`. So a page of the app opens
1 URL by these ways, and rule 2 limits the pages. The window that `open`
starts also closes in this way. normalbox does not open the window
again. The user runs `open` to get a window of the app again
([commands.md](commands.md#open)).

| Way | Basis |
|---|---|
| `location.href` set by a script without an action, once or many times | The hook |
| `window.open` to the name of a window that shows the app | "The rules for choosing a navigable" in the HTML standard, which choose the window that has the name, and the hook |
| A URL of the app that redirects to another site | The event `requestPaused` in `third_party/blink/public/devtools_protocol/domains/Fetch.pdl`, and the hook |
| A URL typed in the address bar of a tab that shows the app | The loader of the network, and the hook |

## Frames inside a page

A frame inside a page, such as a webview of VS Code, loads a document of
any site. Such a frame is not a page, so its URL is not given to
`xdg-open`. The preview of Markdown and the page of an extension are
such frames in VS Code.

The basis is the hook, which loads a document when Chrome does not report
the frame of the request as a page. Chrome reports a frame in a
process other than the process of its page as a target of the type `iframe` (`kTypeFrame` in
`content/browser/devtools/devtools_agent_host_impl.cc`). Chrome reports
no target for a frame in the process of its page.

## Documents that Chrome loads in advance

Chrome loads some documents in advance.

| Way | Handling | Basis |
|---|---|---|
| `<link rel=prerender>` in a page | The frame of the request is a target of the type `other`, which is not a page. So the hook loads the document. | `ChromeDevToolsManagerDelegate::GetTargetType()` in `chrome/browser/devtools/chrome_devtools_manager_delegate.cc`, and the hook |
| The suggestions of the search engine, such as `https://www.google.com/search?q=...`, while the user types in the address bar | The request has no frame, so the hook loads the document. The hook closes a page that shows the response. See ["Responses that a page might show later"](#responses-that-a-page-might-show-later). | `SearchPrefetchRequest` in `chrome/browser/preloading/prefetch/search_prefetch/search_prefetch_request.cc`, and the hook |

## Responses that a page might show later

A navigation does not always use the loader of the network. Chrome asks
some of its parts for a response first
(`NavigationURLLoaderImpl::CreateInterceptors()` in
`content/browser/loader/navigation_url_loader_impl.cc` adds these parts).
One of them is `PrefetchURLLoaderInterceptor`, which gives the response
that Chrome keeps from a prefetch of speculation rules. Another one is
`SignedExchangeRequestHandler`, which gives the response inside a signed
exchange. Chrome accepts a signed exchange from a URL that is potentially
trustworthy (`SignedExchangeLoader` in
`content/browser/web_package/signed_exchange_loader.cc`), and the URL of
the app is such a URL. When a part gives the response, the hook receives
no request for the URL of the response, so the page can show another site.

Therefore the hook also reads the URL that Chrome reports for each page
(`Target.targetInfoChanged`). Chrome reports the URL when a navigation of
the page has committed (`RenderFrameDevToolsAgentHost::DidFinishNavigation()`
in `content/browser/devtools/render_frame_devtools_agent_host.cc`), and
that code does not depend on the part that gave the response. When a
navigation of a page commits to an http or https URL of another site,
the hook closes the page and warns. The hook does not give the URL to `xdg-open`,
and the hook stops each later request of the page. The page shows the site until
Chrome closes the page.

The hook also closes the page when the URL is the URL that Chrome
reported at the creation of the page, because Chrome can report the URL
of a new page before the page loads the URL.

## Callbacks of sign-ins

A program in the container, such as Claude Code, can sign in with OAuth.
The program listens on a port in the container, and gives the sign-in
page a URL such as `http://localhost:<port>/callback`. After the user
signs in on the page in the default browser, the page sends the browser
to that URL. The browser runs on the host, so it cannot reach the port in
the container.

normalbox relays the port when the app opens a link that meets all of
the following conditions:

- The origin of the link is in a `callback_sites` entry that `trust.yaml`
  grants to the workspace.
- The value of a parameter in the query component of the link is the URL
  of a callback. Such a URL has the scheme `http` or `https`, the host
  `localhost` or `127.0.0.1`, and a port from 20000 to 29999. The value is
  decoded as `application/x-www-form-urlencoded` before the check, so
  `redirect_uri=http%3A%2F%2Flocalhost%3A24680%2Fcallback` gives the port
  24680. The whole value must be the URL, and the name of the parameter
  does not matter.
- All the URLs of callbacks in the query component have the same port.
- A program in the container listens on the port.

The relay listens on `127.0.0.1` of the host on the same port, because
the sign-in page sends the browser to that port. For each connection, the
relay starts a new container from the `normalbox-sidecar` image. The new
container joins the network of the workspace container, and connects to the
port. ["The image"](sidecar.md#the-image) describes the image.

The relay closes when no program in the container listens on the port,
when a later link asks for the same port, or when the workspace stops.
normalbox warns when the relay cannot start, such as when another program
on the host uses the port.

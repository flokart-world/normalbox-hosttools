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
   it. A way that loads a site without such a request is outside the hook.
2. **A new page opens only right after an action of the user.** The hook
   gives the http or https URL of a new page to `xdg-open`, and does not
   check that the user chose the URL. The popup blocker of Chrome limits
   these URLs to 1 URL for each click or key press of the user ("user
   activation" in the HTML standard). A way that opens a new page without
   an action breaks this limit.

## Ways that load a site without a request of a document

These ways are outside rule 1.

| Way | Handling | Checked with |
|---|---|---|
| A link of a scheme other than http and https, such as mailto | Chrome gives it to the handler of the scheme on the host. A page can do this once without an action, and then once for each input. The first one is accepted. | Chrome 158 on Linux, and the first one on Windows |
| `<link rel=prefetch>`, `fetch()` and other requests that are not documents | The request reaches the site from the profile when the site has a public address. The app gateway refuses the other addresses. See [app-gateway.md](app-gateway.md) and "Responses that a page might show later". | Chrome 158 on Linux |
| Speculation rules (prerender and prefetch) | Chrome made no request. | Chrome 158 on Linux |

## Ways that open a new page

These ways rely on rule 2. The hook closes the new page, and gives the URL
to `xdg-open`.

| Way | Handling | Checked with |
|---|---|---|
| `window.open` or a link to `_blank` after an action | 1 page for each action. | Chrome 158 on Linux with a script, and on Windows with a Ctrl+click on a link of VS Code |
| `window.open` without an action, including after a delay of 10 seconds | The popup blocker opens no page. | Chrome 158 on Linux and on Windows |
| A form to `_blank` without an action | The popup blocker opens no page. | Chrome 158 on Linux |
| An opener that navigates its popup of `about:blank` many times without an action | 1 URL opens, because the hook closes the popup at its first request. | Chrome 158 on Linux |
| A new page that a URL of the app redirects to another site | The redirected request is paused too, and 1 URL opens. | Chrome 158 on Linux |
| A new tab, such as one that the user opens with Ctrl+T in a browser window of the profile | The hook closes the tab, and gives the URL to `xdg-open`. | Chrome 158 on Linux with `Target.createTarget`, and on Windows with Ctrl+T |
| A URL typed in the address bar of a browser window that the user opens with "Open in browser window" in the menu of the title bar of the window of the app | The hook closes the window, and gives the URL to `xdg-open` without a warning. The window of the app stays. | Chrome 158 on Windows |
| A new page whose event `Target.targetCreated` arrives after the paused request of the page | The hook asks Chrome with `Target.getTargetInfo` whether the frame of the request is a page. | The unit tests only |
| A link dropped on a page that cancels neither of the events `dragover` and `drop`, or cancels only one of them | Chrome opens the URL in a new page, and does not navigate the page. The hook closes the new page, and gives the URL to `xdg-open`. | Chrome 158 on Linux with `Input.dispatchDragEvent` and the hook, for each of the 3 cases in app mode, and for a page that cancels neither event in a tab |

A page that cancels both `dragover` and `drop` receives the dropped link.
With Chrome 158 on Linux and `Input.dispatchDragEvent`, Chrome opened no
page for such a page. The HTML standard defines that the page receives the
drop when the page cancels both events. It does not define whether the
browser opens the link in the other cases ("Processing model" in
https://html.spec.whatwg.org/multipage/dnd.html). So whether a drop opens
a link depends on the page. A program in the box can change the code of
the app so that its page cancels both events ("Why the hook exists"). The
page then gets the data of the drop through the `DataTransfer` of the
event, such as the URL of the link. But a program in the box can already
put any URL in the code of the app. So the drop gives the page no new way
to load a site.

A URL of a new page can also start a relay of a callback, before
`xdg-open` opens the URL. "Callbacks of sign-ins" describes when a relay
starts and when it closes. Rule 2 limits these URLs too, so the app can start a relay only
immediately after an action of the user. While a relay runs, the programs
and the pages on the host can connect to the port of the relay, and reach
the program in the container that listens on the port.

## Ways that navigate a page of the app

Some of these ways, such as setting `location.href`, need no action of the
user. So the hook stops each of these ways and warns. It does not give
the URL to `xdg-open`.

| Way | Checked with |
|---|---|
| `location.href` set by a script without an action | Chrome 158 on Linux |
| `window.open` to the name of a window that shows the app | Chrome 158 on Linux |
| A URL of the app that redirects to another site | Chrome 158 on Linux |
| A URL typed in the address bar of a tab that shows the app | Chrome 158 on Linux |

## Frames inside a page

A frame inside a page, such as a webview of VS Code, loads a document of
any site. Such a frame is not a page, so its URL is not given to
`xdg-open`. The following frames loaded:

| Frame | Checked with |
|---|---|
| An iframe of another origin in a test page in app mode | Chrome 158 on Linux |
| The preview of Markdown in VS Code | Chrome 158 on Windows |
| The page of an extension in VS Code | Chrome 158 on Windows |

## Documents that Chrome loads in advance

Chrome loads some documents in advance. The table lists the cases that were
checked. The frame of each request was not a page, so the hook loaded the
document. See "Responses that a page might show later".

| Way | The frame of the request | Checked with |
|---|---|---|
| `<link rel=prerender>` in a page | A target of the type `other` | Chrome 158 on Linux |
| The suggestions of the search engine, such as `https://www.google.com/search?q=...`, while the user types in the address bar | Not a target | Chrome 158 on Linux |

With Chrome 158 on Linux, the user entered a search in the address bar of
a tab that shows the app. Chrome had not loaded that search in advance.
The search made a new request, which the hook stopped as the section "Ways
that navigate a page of the app" describes.

## Responses that a page might show later

Some requests are not made for a page. A prefetch is one example, and a
document that Chrome loads in advance is another. Such a request reaches
the site from the profile. Whether a page can later show the response
without a new request is not checked. If a page can do so, the hook does
not stop the page, because the hook sees only requests. Then the user
could sign in to the site in the profile.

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
port. [sidecar.md](sidecar.md) describes the image.

The relay closes when no program in the container listens on the port,
when a later link asks for the same port, or when the workspace stops.
normalbox warns when the relay cannot start, such as when another program
on the host uses the port.

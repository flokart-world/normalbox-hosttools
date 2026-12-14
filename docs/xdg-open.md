# The requirements of `xdg-open`

[The link hook](link-hook.md) gives the URL of some pages to `xdg-open`
of the host. `xdg-open` gives the URL to the program that the host
registers for the default browser. That program is the browser, or a
program that starts the browser.

The hook gives only a URL of the scheme http or https. It does not check
the rest of the URL, so a program in the box can choose the rest. The
safety of the host therefore depends on how `xdg-open` and the program
that it starts handle the URL.

## The requirements

`xdg-open` and the program that it starts must meet the following 2
requirements:

1. They give the URL to the default browser without a change. They
   treat each character of the URL as data, and not as a part of an
   expression or of a command.
2. Only the browser sends a request to the URL.

A host that does not meet requirement 1 lets a program in the box run
code on the host. The program in the box needs only 1 click of the user
in the app.

A host that does not meet requirement 2 sends a request from the host
to an address that a program in the box chooses. The app gateway and the
egress limits do not apply to this request, so it can reach a service
that listens on the loopback address of the host or in the local
network.

## How to check requirement 1

1. Run the following command on the host:

   ```
   xdg-open 'https://normalbox.invalid/$(1+1)?a=1&b=2'
   ```

   No server has a name that ends with `.invalid` (RFC 6761), so the
   browser sends the URL to no site, and shows an error page.

2. Read the address bar of the browser that opens. A browser can hide
   `https://` in the address bar, so compare the part that follows
   `https://`.

   | The address bar shows | Result |
   |---|---|
   | `normalbox.invalid/$(1+1)?a=1&b=2` | The host meets requirement 1 for these characters. |
   | A URL in which `$(1+1)` became another text, such as `2` | A program evaluates a part of the URL as an expression. |
   | A URL without `&b=2` | A program interprets `&` as a separator of commands. |

3. When the URL changed, or when no page opened, change the program
   that `xdg-open` starts, and run the check again.

## How to check requirement 2

The check above does not find a program that sends a request, because
the address bar does not show such a request. Read the documentation or
the source of the program that `xdg-open` starts.

## A host in WSL

### Remove wslu

`wslview` of the package wslu opens a URL in the default browser of
Windows. It does not meet the requirements. The following table states
what the source of 2 versions of `wslview` does with a URL:

| Version | Behavior | Requirement that it does not meet |
|---|---|---|
| 3.2.3 and 4.1.3 | With the default setting, `wslview` puts the URL in a string in double quotation marks in a command of PowerShell. PowerShell evaluates `$( )` in such a string. | 1 |
| 4.1.3 | With the engine `cmd`, `wslview` gives the URL to `cmd.exe`, which interprets `&` and `%`. | 1 |
| 4.1.3 | `wslview` runs `curl --head` with the URL before it opens the URL. | 2 |

Another default browser does not make an installed wslu safe. The
package of Ubuntu (wslu 3.2.3-0ubuntu3) registers `wslview` as
`x-www-browser` and as `www-browser`. `xdg-open` of xdg-utils 1.2.1
starts these programs when it finds no program for the default browser,
for example in a terminal that has neither `DISPLAY` nor
`WAYLAND_DISPLAY`. So the host must be without the package. The
following command removes it:

```
sudo apt remove wslu
```

A host uses `wslview` when 1 of the following commands prints a line
that names `wslview`:

```
xdg-settings get default-web-browser
update-alternatives --display x-www-browser
update-alternatives --display www-browser
```

### An example of a setting

The following setting gives a URL to Windows with `rundll32.exe`, which
starts no shell. Windows opens the URL in its default browser.

The setting starts `rundll32.exe` with `env --chdir`. `env` changes its
working directory to the directory of `rundll32.exe`, and then starts
`rundll32.exe`. Without `env --chdir`, the working directory of
`rundll32.exe` can be a directory that a program in the box can write,
for the following 3 reasons:

- WSL translates the working directory of the program that starts a
  Windows program to a path of Windows, and creates the Windows process
  with that path as its working directory. A directory of Linux becomes
  the path `\\wsl.localhost\<distribution>\<directory>`. A directory in
  a mount of a Windows drive becomes the path on that drive
  (`CreateNtProcessMessage` in `src/linux/init/binfmt.cpp`,
  `UtilWinPathTranslate` in `src/linux/init/util.cpp` and `CreateProcess`
  in `src/windows/common/interop.cpp` of WSL 3.1.0).
- `xdg-open` can run in a directory of the workspace.
- A program in the box can write the files of the workspace.

Windows looks for a DLL in the working directory of a program, when it
does not find the DLL in the directory of the program or in the
directories of Windows ("Dynamic-link library search order" in the
documentation of Windows). With `env --chdir`, the working directory is
the directory of `rundll32.exe`, which is on a drive of Windows.

1. Run the following commands. They write the file
   `~/.local/share/applications/winurl.desktop`. `which` finds the path
   of `rundll32.exe` in `PATH`. WSL adds the directories of the `PATH` of
   Windows to `PATH` by default. `env` of GNU coreutils 8.28 and later
   has the option `--chdir`.

   ```sh
   rundll32=$(which rundll32.exe)
   mkdir -p ~/.local/share/applications
   cat > ~/.local/share/applications/winurl.desktop << EOF
   [Desktop Entry]
   Name=WinURL
   Comment=Open websites in Windows
   Icon=windows
   Exec=env --chdir=$(dirname "$rundll32") $rundll32 url.dll,FileProtocolHandler %U
   Terminal=false
   Type=Application
   Categories=Utility;
   MimeType=x-scheme-handler/unknown;x-scheme-handler/about;text/html;x-scheme-handler/http;x-scheme-handler/https
   EOF
   ```

   When `which rundll32.exe` prints nothing, write the path of
   `rundll32.exe` in place of `$(which rundll32.exe)`.
   `xdg-open` of xdg-utils 1.2.1 splits the value of `Exec` at each
   space, so the path must contain no space.

2. Make it the default browser:

   ```
   xdg-settings set default-web-browser winurl.desktop
   ```

3. Run [the check of requirement 1](#how-to-check-requirement-1).

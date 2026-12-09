# The supervisor

The supervisor is the process on the host that runs a workspace.
[commands.md](commands.md) describes the commands that control it. This
file describes how the supervisor runs, and how normalbox cleans up after
a run.

## Start

`start` forks the supervisor, and the supervisor does the steps of the
start. Until the steps end, `start` passes each signal that stops a
start to the supervisor as `SIGTERM`. Then the supervisor stops the start
and cleans up. "Exit statuses" in [commands.md](commands.md) lists these
signals. When the steps end, `start` returns, and the supervisor keeps
running until the workspace stops. "Warnings" in
[commands.md](commands.md) describes where the output of the supervisor
goes.

## Check of the box

The supervisor checks every 30 seconds whether the box runs. When the box
has stopped, the supervisor warns once. The workspace does not stop then,
and `restart` starts the box again. When the check itself fails, the
supervisor warns once for each kind of failure. "Warnings" in
[commands.md](commands.md) describes where the warnings go.

## Cleanup

"stop" in [commands.md](commands.md) describes what a cleanup removes. The
cleanup of the supervisor uses the `trust.yaml` that the run read at its
start. The cleanup of what a run that failed left reads `trust.yaml`
again. So a change of `trust.yaml` while the workspace runs reaches only
the second cleanup. The document of a feature states the settings that the
cleanup of the feature uses.

When a cleanup fails or does not run, what the run left stays until the
next `start` or `stop` of the workspace removes it.

## The scope `normalbox-<name>.scope`

The supervisor and the processes that it starts, such as Chrome, run in
the scope `normalbox-<name>.scope` of the systemd user manager.
`systemctl --user status normalbox-<name>.scope` lists them. The link
hook starts `xdg-open` in a scope of its own, so a browser that `xdg-open`
starts is not in the scope of the workspace.

When the last session of the user ends, systemd stops the user manager,
unless lingering is enabled with `loginctl enable-linger`. The user
manager then sends `SIGTERM` to every process in the scope. The
supervisor cleans up, but Chrome and the Docker commands get the signal
at the same time, so the cleanup can fail. The containers are not in the
scope `normalbox-<name>.scope`, because the Docker daemon runs them. So
when the Docker daemon keeps running after the stop of the user manager,
the containers that remain after such a failure and the programs in the
box keep running until the next `start` or `stop` of the workspace
removes them. A session must stay open while the workspace runs, or
lingering must be enabled, so that the stop of the user manager does not
end the supervisor.

The files of the run, such as the lock and the socket of the supervisor,
are in `$XDG_RUNTIME_DIR`. The manual page of `pam_systemd` states that
systemd removes that directory when the last session of the user ends.
The manual pages do not state that the removal waits until the user
manager has stopped, but logind of systemd v257 removes the directory
after that stop.

The scope ends when its last process exits. A process of an earlier run
can remain in it, for example after the supervisor was killed. When no
supervisor runs, `start` and `stop` stop such a scope with
`systemctl --user stop normalbox-<name>.scope`. Before the stop, they wait
up to 30 seconds, because the user manager removes the scope of a run
shortly after the run ends.

## Stops of the host

When the host or the WSL distribution stops without `stop`, the
supervisor tries to clean up, but the cleanup can fail. When the host
ends the processes of normalbox before the cleanup ends, for example with
a forced stop, nothing cleans up. "Cleanup" describes what happens then.

## Risk of a window of the app that stays open

On Linux, the supervisor starts Chrome with a DevTools pipe. Chrome
158.0.8127.107 closed its windows and exited when the supervisor was
killed. "Accepted risks" in [design.md](design.md) describes the source
of Chromium that this relies on. A later release of Chrome can change
this behavior, and then a window of the app can stay open after the
supervisor ends.

On WSL, the supervisor starts Chrome of Windows through a bridge. The
bridge is a process in Windows that starts Chrome with a DevTools pipe,
and connects the pipe to its standard input and output. The supervisor
uses the pipe through them. Windows ends that Chrome when the bridge
ends. When the standard input of the bridge ends, the bridge asks Chrome
to close, and ends Chrome when it does not exit within 10 seconds.

The bridge starts through the interop server of a `wsl.exe` that the
supervisor starts, so that the window of the app stays open after the
user closes the terminal in which the user ran `normalbox start`. The
source of WSL at the tag 3.0.5 shows the following about the end of the
bridge or its standard input:
- A thread of the interop server relays the input from an hvsocket to a
  pipe, and only that thread holds the write end of the pipe
  (`src/windows/common/interop.cpp`). The interop server that starts the
  bridge is the `wsl.exe`, or a `wslhost.exe` that the `wsl.exe` starts
  (`src/windows/common/svccomm.cpp`). When a read from the hvsocket
  returns the end or fails, the thread ends and closes the pipe
  (`src/windows/common/relay.cpp`). When the process of the thread ends,
  the pipe closes too.
- The WSL service creates a job object for the virtual machine, and ends
  the processes in the job when it destroys the virtual machine
  (`src/windows/service/exe/WslCoreVm.cpp`). The job holds the processes
  that the service starts, such as a `wslhost.exe` that the service
  starts for a distribution
  (`src/windows/service/exe/WslCoreInstance.cpp`). A `wslhost.exe` that a
  `wsl.exe` starts is not assigned to the job
  (`src/windows/common/svccomm.cpp`). So the source does not show that the
  job ends the bridge.

In a check with WSL 3.0.5.0, the windows of the app closed at
`wsl --shutdown`. The source of WSL does not show what a pending read from
an hvsocket returns when the virtual machine stops. So it is not known
whether the windows of the app always close at `wsl --shutdown`, and
normalbox closes them only as a best effort.

When a window of the app stays open after the supervisor ends, the user
must close the window as soon as the user finds it, because no link hook
handles its links.

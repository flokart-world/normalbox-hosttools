"""The exit statuses of the `normalbox` command."""

SUCCESS = 0
FAILURE = 1
# The status that `systemctl status` gives for a unit that does not run.
NOT_RUNNING = 3
# 128 + SIGINT, the status that a shell gives to a command that SIGINT stops.
INTERRUPTED = 130

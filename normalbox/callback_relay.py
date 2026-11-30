"""Ports on which a program in the box waits for a callback from the browser."""

# TODO: Relay a callback from the browser on the host to the box.

# The host must receive the callback on the same port as the box, because the
# program in the box gave that port to the page in the browser. An OAuth server
# also requires the same redirect URI when the program exchanges the code. The
# range is below the ephemeral ports of Linux (from 32768) and Windows (from
# 49152), so the port is rarely in use on the host.
CALLBACK_PORT_FIRST = 20000
CALLBACK_PORT_LAST = 29999

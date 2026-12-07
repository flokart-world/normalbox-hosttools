#!/bin/sh
# The "browser" outlives the opener, as a browser that xdg-open starts can
# outlive xdg-open.
sleep 300 < /dev/null > /dev/null 2>&1 &
echo $! > "$NORMALBOX_TEST_BROWSER_PID"

"""The last argument is the switch of the pipe, which the start of the piped Chrome appends."""

import os
import sys

data = os.read(3, 100)
os.write(4, sys.argv[-1].encode() + b" " + data)

#!/bin/sh
# Unlike the real setpriv with --pdeathsig TERM, the fake sends no TERM to the
# program that it runs when the parent of setpriv exits.
[ "$1" = --pdeathsig ] && [ "$2" = TERM ] || { echo "setpriv got: $*" >&2; exit 2; }
shift 2
exec "$@"

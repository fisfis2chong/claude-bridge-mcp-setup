#!/bin/bash
# killswitch.sh on|off|status — "on" disables ALL server-side tools instantly (tools/list stops advertising them, calls pass to the phone and fail there). Phone tools keep working.
F="$(dirname "$0")/KILL"
case "$1" in on) touch "$F"; echo "server tools DISABLED";; off) rm -f "$F"; echo "server tools ENABLED";; *) [ -e "$F" ] && echo disabled || echo enabled;; esac

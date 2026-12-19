#!/bin/bash
# Run by launchd (com.bel.translator.python-watch) when Homebrew's python@3.14
# folder changes. Restarts the translator only if the app is running on a
# different Python build than the one the Homebrew link now points to, so a
# folder event that is not an upgrade leaves the app alone.
set -u

LABEL="com.bel.translator"
DOMAIN="gui/$(id -u)"
PY_LINK="/opt/homebrew/opt/python@3.14"

# Interpreter binary of the app's main (reloader) process, e.g.
# /opt/homebrew/Cellar/python@3.14/3.14.11/Frameworks/.../Python.
running_bin() {
    local pid
    pid=$(launchctl print "$DOMAIN/$LABEL" 2>/dev/null | awk '/^[[:space:]]*pid = /{print $3}')
    [ -n "$pid" ] && ps -o command= -p "$pid" | awk 'NR == 1 {print $1}'
}

run_bin=$(running_bin)
if [ -z "$run_bin" ]; then
    echo "$(date '+%F %T') translator not running; nothing to restart"
    exit 0
fi
case "$run_bin" in
    */python@3.14/*) ;;
    *) echo "$(date '+%F %T') translator runs on $run_bin, not Homebrew python@3.14; nothing to restart"
       exit 0 ;;
esac

running_version=$(printf '%s\n' "$run_bin" | sed -nE 's#^.*/python@3.14/([^/]+)/.*#\1#p')
disk_version=$(basename "$(readlink "$PY_LINK" 2>/dev/null)")

if [ "$running_version" = "$disk_version" ]; then
    echo "$(date '+%F %T') translator already on $disk_version; nothing to restart"
    exit 0
fi

echo "$(date '+%F %T') translator runs on $running_version but Homebrew now has ${disk_version:-none}; restarting"
launchctl kickstart -k "$DOMAIN/$LABEL"

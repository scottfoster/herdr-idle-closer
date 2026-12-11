#!/bin/sh
# Launcher: herdr runs plugin commands without a login shell, so find a Python 3.11+
# (needed for tomllib) in the usual places before handing off.
PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:$PATH"
for py in python3 python3.15 python3.14 python3.13 python3.12 python3.11; do
  if command -v "$py" >/dev/null 2>&1 &&
     "$py" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
    exec "$py" "$(dirname "$0")/idle_closer.py" "$@"
  fi
done
echo "herdr-idle-closer: needs Python 3.11 or newer on PATH" >&2
exit 1

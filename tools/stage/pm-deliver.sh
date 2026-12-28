#!/bin/sh
# pm-deliver.sh ARGS...: runs pm_deliver.py, which is beside this file.
exec python3 "$(dirname -- "$0")/pm_deliver.py" "$@"

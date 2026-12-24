# To be sourced: stagein SRC S U D  - stage the folder SRC as the folder D of the lane U, and keep the
# checked copy as S, which must not exist yet. The receipt for `stage.py type` is S.receipt.
#
# The body is in parentheses, so it is a subshell: the caller's variables, folder and shell options stay as
# they are, and its status is the program's. bash knows where this file is; in another shell, set
# KIT_STAGE_DIR to this folder first. Source it by an absolute path if the script changes folder later.
# shellcheck shell=sh
stagein() (
  exec python3 "${KIT_STAGE_DIR:-${BASH_SOURCE%/*}}/stage.py" into --user="$3" --dest="$4" \
    --receipt="$2.receipt" --keep-stage="$2" -- "$1"
)

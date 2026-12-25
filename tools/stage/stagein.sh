# To be sourced: stagein SRC S U D  - stage the folder SRC as the folder D of the lane U, and keep the
# checked copy as S, which must not exist yet. The receipt for `stage.py type` is S.receipt. S is taken
# without its trailing slashes; an S that names no new folder (empty, ., .., /) is refused.
#
# The body is in parentheses, so it is a subshell: the caller's variables, folder and shell options stay as
# they are, and its status is the program's. bash knows where this file is; in another shell, set
# KIT_STAGE_DIR to this folder first. Source it by an absolute path if the script changes folder later.
# shellcheck shell=sh
stagein() (
  s=$2
  while :; do case $s in */) s=${s%/} ;; *) break ;; esac; done
  case $s in
    '' | . | .. | */. | */..) printf "stagein: S must name a new folder, not '%s'\n" "$2" >&2; exit 2 ;;
  esac
  exec python3 "${KIT_STAGE_DIR:-${BASH_SOURCE%/*}}/stage.py" into --user="$3" --dest="$4" \
    --receipt="$s.receipt" --keep-stage="$s" -- "$1"
)

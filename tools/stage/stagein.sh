# To be sourced: stagein SRC S U D  - stage the folder SRC as the folder D of the lane U, and keep the
# checked copy as S, which must not exist yet. The receipt for `stage.py type` is S.receipt, so the folder
# that S lies in must be there. S is taken without its trailing slashes; an S that names no new folder (empty,
# ., .., /) is refused.
#
# The body is in parentheses, so it is a subshell: the caller's variables, folder and shell options stay as
# they are, and its status is the program's. Any count of arguments but 4 is refused (exit 2). bash knows
# where this file is; in another shell, set KIT_STAGE_DIR to this folder first, or nothing runs. Source it
# by an absolute path if the script changes folder later.
# shellcheck shell=sh
stagein() (
  if [ "$#" -ne 4 ]; then
    printf 'stagein: give exactly 4 arguments (SRC S U D), got %d; nothing was staged\n' "$#" >&2
    exit 2
  fi
  s=$2
  while :; do case $s in */) s=${s%/} ;; *) break ;; esac; done
  case $s in
    '' | . | .. | */. | */..) printf "stagein: S must name a new folder, not '%s'\n" "$2" >&2; exit 2 ;;
  esac
  dir=${KIT_STAGE_DIR-}
  if [ -z "$dir" ] && [ -n "${BASH_SOURCE-}" ]; then
    case $BASH_SOURCE in */*) dir=${BASH_SOURCE%/*} ;; *) dir=. ;; esac
  fi
  if [ -z "$dir" ]; then
    printf 'stagein: this shell does not say where stagein.sh is: set KIT_STAGE_DIR to its folder first; nothing was staged\n' >&2
    exit 2
  fi
  if [ ! -f "$dir/stage.py" ]; then
    printf 'stagein: there is no %s/stage.py: set KIT_STAGE_DIR to the folder of stagein.sh; nothing was staged\n' "$dir" >&2
    exit 2
  fi
  exec python3 "$dir/stage.py" into --user="$3" --dest="$4" --receipt="$s.receipt" --keep-stage="$s" -- "$1"
)

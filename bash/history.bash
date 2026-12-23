# shellcheck shell=bash
# Keep the original line numbers for ph, phe, and phgrep.
PERSISTENT_HISTORY_FILE="$HOME/.local/state/dot-files/.persistent_history"
HISTTIMEFORMAT="%F %T "

_prepare_persistent_history() (
  umask 077
  local directory="${PERSISTENT_HISTORY_FILE%/*}" legacy="$DOT_FILES_ROOT/.persistent_history"
  mkdir -p "$directory" && chmod 700 "$directory" || return 1
  [[ ! -L $PERSISTENT_HISTORY_FILE ]] || return 1

  if [[ -f $legacy && ! -L $legacy ]]; then
    # Link first so open shells can keep appending to the same inode.
    if [[ ! -e $PERSISTENT_HISTORY_FILE ]]; then
      ln "$legacy" "$PERSISTENT_HISTORY_FILE" || return 1
    fi
    if [[ $legacy -ef $PERSISTENT_HISTORY_FILE ]]; then
      ln -sf "$PERSISTENT_HISTORY_FILE" "$legacy" || return 1
    else
      printf 'Separate history at %s left untouched.\n' "$legacy" >&2
    fi
  fi
  : >> "$PERSISTENT_HISTORY_FILE" && chmod 600 "$PERSISTENT_HISTORY_FILE"
)

if ! _prepare_persistent_history; then
  printf 'Could not initialize private command history at %s\n' "$PERSISTENT_HISTORY_FILE" >&2
  return 1
fi

_ph_get_command() {
  if [[ $# != 1 || ! $1 =~ ^[1-9][0-9]*$ ]]; then
    printf 'Expected a positive history line number.\n' >&2
    return 1
  fi
  # Strip just the first three fields. The command may itself contain pipes.
  awk -v n="$1" 'NR == n {sub(/^[^|]*[|][^|]*[|][^|]*[|] ?/, ""); print; exit}' "$PERSISTENT_HISTORY_FILE"
}

phe() {
  _ph_get_command "$@"
}

ph() {
  local command
  command=$(_ph_get_command "$@") || return 1
  printf '%s\n' "$command"
  eval "$command"
}

# Older shells may still have this alias when reloading the configuration.
unalias phgrep 2>/dev/null || true
phgrep() {
  grep --color -n -a "$@" < "$PERSISTENT_HISTORY_FILE"
}

log_bash_persistent_history() {
  local date_part command_part
  [[ $(history 1) =~ ^[[:space:]]*[0-9]+[[:space:]]+([^[:space:]]+[[:space:]][^[:space:]]+)[[:space:]]+(.*)$ ]] || return 0
  date_part=${BASH_REMATCH[1]}
  command_part=${BASH_REMATCH[2]//$'\n'/ }
  [[ $command_part != "phgrep "* ]] || return 0
  if [[ $command_part =~ ^ph[[:space:]]+([0-9]+)$ ]]; then
    command_part=$(_ph_get_command "${BASH_REMATCH[1]}") || return 0
  fi
  [[ -n $command_part && $command_part != "${PERSISTENT_HISTORY_LAST-}" ]] || return 0
  printf '%s | %s | %s | %s\n' "$date_part" "$HOSTNAME" "$PWD" "$command_part" >> "$PERSISTENT_HISTORY_FILE"
  PERSISTENT_HISTORY_LAST=$command_part
}

__fzf_persistent_history__() (
  local selection
  umask 077
  FZF_HISTORY_EDIT=$(mktemp -d "${TMPDIR:-/tmp}/ph-edit.XXXXXXXX") || return 1
  export FZF_HISTORY_EDIT
  trap 'rm -f "$FZF_HISTORY_EDIT/command" "$FZF_HISTORY_EDIT/saved"; rmdir "$FZF_HISTORY_EDIT"' EXIT
  # fzf expands the edit path in its child shell.
  # shellcheck disable=SC2016
  selection=$(tac "$PERSISTENT_HISTORY_FILE" |
    fzf --tiebreak=index -d '\|' -n '4..' \
      --bind 'ctrl-v:execute(printf "%s\n" {} | cut -d"|" -f4- | sed "s/^ //" > "$FZF_HISTORY_EDIT/command" && nvim -n -i NONE "$FZF_HISTORY_EDIT/command" && touch "$FZF_HISTORY_EDIT/saved")+accept') || return 0
  if [[ -f $FZF_HISTORY_EDIT/saved ]]; then
    cat "$FZF_HISTORY_EDIT/command"
  elif [[ ! -e $FZF_HISTORY_EDIT/command ]]; then
    printf '%s\n' "$selection" | cut -d'|' -f4- | sed 's/^ //'
  fi
)

PROMPT_COMMAND=log_bash_persistent_history
if [[ $- == *i* ]]; then
  # Based on fzf's Bash vi-mode bindings.
  bind '"\C-x\C-a": vi-movement-mode'
  bind '"\C-x\C-e": shell-expand-line'
  bind '"\C-x\C-r": redraw-current-line'
  bind '"\C-x^": history-expand-line'
  # The last $ is part of the Readline vi command.
  # shellcheck disable=SC2016
  bind '"\C-p": "\C-x\C-addi`__fzf_persistent_history__`\C-x\C-e\C-x\C-r\C-x^\C-x\C-a$a\C-m"'
fi

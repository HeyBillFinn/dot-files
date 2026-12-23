#!/usr/bin/env bash
set -euo pipefail

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
targets=("$HOME/.config/nvim" "$HOME/.inputrc" "$HOME/.tmux.conf")
sources=("$root/nvim" "$root/.inputrc" "$root/.tmux_min.conf")

# Check all three first. Never follow a directory symlink when creating a link.
for i in "${!targets[@]}"; do
  target=${targets[i]}
  if [[ -L $target && $target -ef ${sources[i]} ]]; then
    continue
  fi
  if [[ -e $target || -L $target ]]; then
    printf 'Refusing to replace %s. Move it aside and rerun init.sh.\n' "$target" >&2
    exit 1
  fi
done

mkdir -p "$HOME/.config"
for i in "${!targets[@]}"; do
  target=${targets[i]}
  if [[ ! -L $target ]]; then
    ln -s "${sources[i]}" "$target"
    printf 'Linked %s to %s\n' "$target" "${sources[i]}"
  fi
done

# Neovim

Run [the installer](../init.sh) from the checkout and start `nvim`.
[init.lua](init.lua) loads lazy.nvim, the editor settings, and the mappings.
The first startup needs Git and network access. Run `:Lazy` to inspect plugins.
Use `:Lazy restore` to install the revisions recorded in [lazy-lock.json](lazy-lock.json).

## Keys

Space is the leader. Many mappings use a literal comma. In normal mode
**;** enters command mode and **:** repeats the last character search.

| Keys | Action |
| --- | --- |
| Space | Clear the search highlight |
| Space then `ff`, `fg`, `fb`, `fh` | Telescope files, live grep, buffers, or help |
| Space then `q` | Open diagnostics in the location list |
| `,n`, `,f` | Toggle or focus NERDTree |
| `,b`, `,w`, `,c` | CtrlP buffers, current directory, or clear cache |
| `,h`, `,j`, `,k`, `,l` | Move to a neighboring window or split at the edge |
| `,q`, `,=`, `,o` | Close, equalize, or keep only the current window |
| `,P`, `,t`, `,m` | Copy the full path, Python test name, or Python method name |
| `,a`, `,[` | Wrap arguments or toggle highlighting past column 80 |
| `Ctrl+j`, `Ctrl+k`, `]p`, `]r` | Next Git hunk, previous hunk, preview, or undo |
| `F5`, `F8`, `F9` | Run ALE fixers, previous issue, or next issue |
| `,r`, `,F` | Remove unused Python imports or run clang-format |
| `-`, `_` | Insert a blank line above or below |
| `v`, `V` | Select by line or character |
| `Y` | Yank to the system clipboard |
| `Ctrl+n` twice | Toggle line numbers |
| `Esc` twice in a terminal | Return to normal mode |

See [core mappings](lua/config/keymaps.lua), [custom functions](lua/config/functions.lua),
and [plugin settings](lua/plugins/) for the complete configuration.

## Optional tools

- Telescope live grep uses `rg`. With `make` available, lazy.nvim builds the native fzf extension.
- [ALE](lua/plugins/ale.lua) uses tools from your environment, including
  Black, isort, flake8, autoflake, ESLint, RuboCop through Bundler, and clang-format.
- `:Sqlformat` requires `sqlformat`.
- Markdown completion uses `~/.config/dot-files/stripe-android-usernames.txt`
  when present. See [local data](../README.md#local-data).

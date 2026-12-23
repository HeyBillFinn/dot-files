# dot-files

My macOS setup for Bash, tmux, and Neovim, plus the command-line tools I use
for development. The editor and shell work independently of the Stripe tools.

## Agent Manager

[Agent Manager](bin/agent_manager/README.md) is my inbox for local Codex chats
and tracked Orbit sessions. Press **Enter** to open a session, **v** to view
a linked PR, and **\*** to pin a session. A session can have several PRs.

On a Stripe Mac with GitHub Enterprise and internal authentication configured,
run `bin/agent-manager doctor` to check the required binaries. Then run
`bin/agent-manager` to open the inbox. The first launch installs a background
scanner. The [guide](bin/agent_manager/README.md) covers prerequisites,
shortcuts, local state, worktree cleanup, and how to stop the scanner.

## Set up a Mac

Review the [shell configuration](.bashrc) before sourcing it. It includes
personal aliases, changes the prompt and keybindings, and logs commands.

```sh
brew install bash coreutils fzf git gh gnu-sed neovim ripgrep tmux
git clone https://github.com/HeyBillFinn/dot-files.git ~/dot-files
cd ~/dot-files
./init.sh
```

The [installer](init.sh) links `nvim/` to `~/.config/nvim`, `.inputrc` to
`~/.inputrc`, and `.tmux_min.conf` to `~/.tmux.conf`. It leaves matching links
alone and stops if another file or link occupies a destination. Move conflicting
files somewhere safe before running it again.

To use Bash, add this line to your own `~/.bashrc`, adjusting the path if needed.

```bash
[[ -f ~/dot-files/.bashrc ]] && source ~/dot-files/.bashrc
```

If you use a Bash login shell, make sure `~/.bash_profile` sources `~/.bashrc`.
Open a new terminal. The shell adds [bin/](bin/) to your PATH and sets Neovim
as the editor. Open `nvim` to install plugins. The tmux prefix is the backtick
key. Use prefix then **d** to detach, or prefix then **h/j/k/l** to switch panes.

## What's here

| Location | Purpose |
| --- | --- |
| [.bashrc](.bashrc), [bash/](bash/) | Bash shortcuts, Git and PR prompt, persistent command search |
| [.inputrc](.inputrc), [.tmux_min.conf](.tmux_min.conf) | Readline vi mode and tmux settings |
| [nvim/](nvim/README.md) | Neovim plugins and keybindings |
| [.vimrc](.vimrc), [.vimrc_min](.vimrc_min), [.zshrc_min](.zshrc_min) | Alternative configurations installed manually |
| [bin/](bin/) | Standalone commands, Agent Manager, and their tests |

### Commands

| Command | What it does |
| --- | --- |
| `await-result <command> …` | Run a command and announce success or failure on macOS. |
| `git_prune_merged_branches.py` | **Deletes local and remote branches without confirmation**, including inactive branches. [Read the selection rules](bin/git_prune_merged_branches.py) before use. |
| `gh-attach` | Attach images to GitHub issues and PRs. Vendored from [atani/gh-attach](https://github.com/atani/gh-attach) under its [MIT license](bin/gh-attach.LICENSE). |
| `android-emulator.sh` | Set up and start an Android emulator using the Android SDK and scrcpy. |

The following tools depend on Stripe services. Use Python 3.10 or newer and
the appropriate local credentials for each service.

| Command | What it does |
| --- | --- |
| `agent-manager` | Manage local Codex and remote Orbit sessions. |
| `orbit-assign-workspaces --dry-run` | Preview Jira-based workspace assignments with the authenticated `pay` CLI. Omit `--dry-run` to review and confirm. |
| `gh-triage` | List open PRs for a configured set of GitHub Enterprise authors. |
| `jira-triage`, `jira-assigned-comments <username>` | Triage issues and read recent comments with the local Jira setup. |
| `copy-slack-message`, `slack-to-jira` | Read a Slack thread through the local proxy and format it for Markdown or Jira. |
| `pay_ci_passed.py`, `pr_merged_passed.py` | Check build and PR status. |

## Local data

Keep team lists in `~/.config/dot-files/`. Create the directory with
`mkdir -p -m 700 ~/.config/dot-files` and keep its files private.

| File | Format and use |
| --- | --- |
| `gh-triage-authors.txt` | One GitHub username per line, in filter order. Required by `gh-triage`. |
| `jira-assignee.txt` | Optional default username for `jira-assigned-comments`. An explicit argument takes precedence. |
| `stripe-android-usernames.txt` | Optional Markdown completion dictionary. Generate it with `bin/list_all_terminal_usernames.py` and save its output here. |

[Bash history](bash/history.bash) records the time, hostname, working directory,
and command in `~/.local/state/dot-files/.persistent_history`. The file is
owner-only. On first use, an existing checkout log on the same filesystem
moves there and an ignored symlink keeps older terminals working. If both
locations contain independent logs, both files are preserved.

Use **Ctrl+P** to search with fzf, `phgrep <pattern>` to find line numbers,
`phe <number>` to print a command, and `ph <number>` to run it. Commands can
contain sensitive arguments. Treat this file and its backups as private.
Bash also maintains its own history.

## Local checks

```sh
python3 -m unittest discover -s tests
(cd bin && python3 -m unittest discover -s . && python3 -m unittest discover -s agent_manager/tests)
shellcheck init.sh bash/history.bash bin/android-emulator.sh
shellcheck -x -S error .bashrc
```

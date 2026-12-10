# Agent Manager

Keep native Codex sessions warm in tmux. The inbox opens on **Sessions**, which
shows open PR and standalone conversations. The other tabs are **All PRs**,
**My PRs**, **PRs to review**, and **Closed Sessions**.

Run `~/dot-files/bin/agent-manager` locally, or add `~/dot-files/bin` to your
`PATH` to use the commands below.

Press **n**, describe your task, and press **Enter**. You return to Sessions
while Codex picks a title and workspace and starts working on your prompt
in the background. Press **Enter** on the new row to join the chat whenever
you want. Codex can pick a local clone under `~/stripe` or use Scratch.

- **Scratch** gives you a private writable directory for research, drafting, or
  other work that doesn't need a repository.
- **Edit repo** links a dedicated worktree and branch at the chosen local
  repository's current commit. Uncommitted files in the original checkout stay
  there. You can use the same clone for any number of sessions. Keep that clone
  while its worktrees are in use.

Press **Enter** to open the selected chat. Use **Tab**, **Left**, and **Right**
to switch views. Press **/** and type to filter by PR number, repo, author, or
title. Separate terms with spaces to match all of them. **Enter** keeps the
filter; **Esc** clears it once you're back in the table. **d** shows details.

Sessions show 🟢 Ready, 🔄 Working, and 🙋 Waiting, with waiting prompts
at the top of each tab. Starting, Saved, Closed, and Error have their own
icons. Press **!** to enable a terminal bell when a detached session starts
waiting for input. The bell is off by default.

New Codex launches use Auto-review. Press **a** on a session to switch it
between Auto-review and Ask me. The choice is saved for its next launch.
Press **c** to move a session to **Closed Sessions** immediately. Its pane
keeps running. Press **u** on that tab within 24 hours to put the same session
back in **Sessions**. When the window ends, the scanner stops the pane and
deletes the Codex conversation and managed files. Save any scratch drafts you
need before then. Git worktrees with uncommitted changes or commits that
aren't saved on another ref stay in **Closed Sessions** with a cleanup error;
press **d** for details. PR scans do not recreate a collected session.
Sessions closed under the previous behavior have no cleanup deadline. Restore
and close one again to schedule its cleanup.

The chat column shows when a session was created until it has an interactive
Codex turn, then shows the age of that activity. For PRs, the creation time is
when Codex started the chat for the automatic brief. Only interactive turns
affect the chat sort for PRs. In All PRs, **s** cycles through chat activity,
assigned/updated, and author. **r** requests a PR scan and refreshes the list.

From inside tmux, use your prefix then **L** to switch back to the inbox.
From outside tmux, use the prefix then **d** to detach. Exit Codex to close
a pane; reopening it resumes the same conversation. Files and worktrees remain.

```sh
agent-manager
agent-manager new 'Draft release notes'
agent-manager new 'Fix the failing Android login test'
agent-manager new --repo ~/stripe/mint 'Fix the flaky receipt test'
agent-manager new --scratch 'Translate this note into French'
agent-manager sessions
agent-manager open <session-id-or-pr>
agent-manager rename <session-id> 'New title'
```

Opening `agent-manager` installs and starts the PR scanner if needed. Both
queues scan on startup. The LaunchAgent then polls authored PRs every 30
seconds and assigned reviews every 15 minutes, and warms new PR chats with a
brief from saved PR context. It leads with **Why merge?**: the problem the PR
solves and the expected benefit, with any inferences or gaps called out.
If you use a separate `--state` directory, enable its
scanner explicitly with `agent-manager --state <path> install`.

- **Authored PRs:** Each has an editable worktree starting at its published
  commit. Agent Manager fetches it into its own Git cache; a separate local
  clone is optional. Later scans refresh evidence without resetting local files.
- **Assigned reviews:** The chat uses a private directory, with no checkout.
  Use GitHub for the current PR head and GitHub or Sourcegraph to read source.
  Press **e** or run `agent-manager edit <PR>` to create an editable worktree
  at the current PR head. If the chat is already running, exit Codex and reopen
  it to resume the same conversation with access to the worktree.

If Agent Manager uses an existing `~/stripe/mint` clone to save space, its
Mint cache can depend on that clone's Git objects.

**v** opens a PR from the inbox. Inside a PR pane, use the tmux prefix then
**g**, or run `agent-manager pr` from a shell in that pane. Uppercase **G**
also works. Agent Manager adds these shortcuts when starting or opening a PR
pane if the keys are free.

Agent Manager uses `~/Library/Application Support/agent-manager/` for its own
state, workspaces, and service logs. `agent-manager uninstall` stops and
removes its LaunchAgent until you open the default inbox again.
For PRs you haven't closed with **c**, the scanner still stops detached panes
24 hours after the PR leaves both queues and keeps their chat and worktree.
Python 3.10+, Codex, and tmux are required; repo sessions need
Git, and PR discovery also needs authenticated `gh` and `sc-curl`.

Run the tests from the local checkout:

```sh
cd ~/dot-files/bin
python3 -m unittest discover -s agent_manager/tests -v
```

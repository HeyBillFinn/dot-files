# Agent Manager

Run `~/dot-files/bin/agent-manager` locally. It opens **Sessions**, an inbox
for Codex chats, assigned reviews, and open PRs you authored, including
drafts. Press **Tab**, **←/→**, or **h/l** for **Quick**, **Reviews**, **My PRs**,
**Archived**, and **Worktrees**. **Quick** shows your active Quick chats, including any linked
to PRs.

The top right shows available space on the volume that holds Agent Manager's
state and managed worktrees. It refreshes every five seconds.

| Key | What happens |
| --- | --- |
| **n** | Attach to a warm local Codex pane with a private scratch directory. Type your first prompt in Codex. |
| **a** | Edit an Android prompt in Vim. Save and quit to queue a local Codex session with a branch and worktree from your Android clone. |
| **m** | Edit a Mint prompt in Vim. Save and quit to queue a private Orbit Minion on a remote Mint devbox. Press **Enter** or **o** on the Minion to open it in Orbit. |
| **gg**, **G** | Jump to the first or last row of the current list. |
| **gs**, **gq**, **gr**, **gm**, **ga**, **gw** | Jump to Sessions, Quick, Reviews, My PRs, Archived, or Worktrees. Press **g** then **Esc** to cancel the jump. |
| **Enter** | Attach to the selected Codex pane in tmux, or open a Minion in Orbit. On an authored PR with **No session**, prepare a writable Codex chat and open it when ready if you stay on that row. |
| **o** | Open a review in local Codex or a Minion in Orbit. |
| **e** | Open or prepare a writable chat for an authored PR, even when a review chat already exists. |
| **Space** | Expand or collapse a PR's linked chats. Use the child rows to open or archive a specific chat. |
| **t** | Open the selected session's title in your terminal editor. In Vim or Neovim, use `:wq` to save or `:cq` to cancel. Expand a PR with **Space** to rename a specific linked chat. |
| **/** | Start a fresh filter by PR number, repo, author, or title. Use **↑/↓** to select a result while typing. **Enter** applies the filter and opens the selected row outside Worktrees. **/** clears the term; **Esc** cancels editing or clears an applied filter. |
| **s** | Paste a GitHub Enterprise PR link and press Enter to assign it to yourself. PRs from other authors appear in Reviews after CIBot syncs. |
| **v**, **d** | Open the PR in your browser, or show its description, discussion, and checks in the inbox. |
| **r**, **i** | Rescan both PR queues, or see backend status. |
| **x** or **c** | Archive a chat. |
| **u** | Restore a chat from Archived, or clear a queued or blocked worktree removal. |
| **C** | In Archived or Worktrees, preview cleanup and estimated disk space. Press **C** again in the preview to collect the eligible worktrees. |
| **D** | In Worktrees or the force removal confirmation, inspect staged, unstaged, untracked, and ignored files. |
| **F** | In Worktrees, confirm adding the selected linked checkout to the removal queue, regardless of PR status. |
| **S** | In Worktrees, refresh the cached disk sizes in the background. |
| **!**, **?** | Toggle the waiting bell (off by default), or show all keys. |
| **q** | Quit from the inbox. |

Quick keeps five blank Codex panes ready. Press **n** to attach to one
immediately, or start and attach to a fresh pane if none are ready. The
pool checks pane readiness in the background so **n** doesn't wait for
the refill. The session appears in the list and gets its title from
Codex after your first message. **a**, **m**, and **t** open the full terminal
editor (`$VISUAL`, then `$EDITOR`, then Vim). In Vim or Neovim, use `:wq`
to save and return to the list, or `:cq` to cancel. Saving a prompt with
**a** or **m** queues it; an empty prompt cancels.
Those sessions take their title from the first line. Agent Manager
keeps one blank Codex pane on a private Android branch and worktree. Saving
an Android prompt uses that pane when ready and up to date, or prepares a
fresh worktree. The scanner checks the base branch every minute and
rebuilds the spare when it moves. If the previous spare can't be safely
cleaned up, it stays in **Archived** while a replacement warms up.
Press **i** for the last warmup error.
Orbit generates the branch for Mint. Enter on
a session row opens Codex's own UI, where you send
follow-ups and respond to approvals. If the pane has exited, Agent
Manager resumes the saved conversation in a new pane. New interactive
sessions use `auto_review` with the normal workspace sandbox. Waiting
sessions sort first.
The Chat column uses creation time until there is chat activity. Rescanning
or reopening a chat doesn't update its chat time.

The PR column uses 📝 for draft, 👀 for awaiting review, 🔁 for changes
requested, and ⏳ for checks that haven't been confirmed passing. ✅ means
CIBot confirms code owner approval and checks pass on the published commit.
🚆 means CIBot approved the PR and its current commit has an active Merge
Queue submission. Press **?** for the legend or **d** for the exact status
and check details.

The default launch installs the background scanner if needed. It polls
GitHub for authored PRs every 30 seconds and CIBot for assigned reviews
every minute. Both assigned reviews and newly discovered PRs you authored
warm automatically, including drafts. The opening brief leads with **Why
merge?**. Both Mint and Android reviews run in local tmux, using GitHub
and Sourcegraph without a checkout. If the PR head changes, the inbox
marks the original brief as stale.

During authored PR scans, Agent Manager checks unlinked Quick chats for
evidence that Codex created a PR. If GitHub confirms you opened it during
the chat and it has no existing session, Agent Manager links the original
Quick chat before showing the PR in **My PRs** or warming another chat.
This keeps the pane and any worktree as they are. Use **v** in the inbox
or **prefix+g** in tmux to open the linked PR.

For an authored Android PR, the inbox links any matching open Android chat
on the PR's source branch or with that branch as its upstream. Otherwise
it warms a writable Codex pane on a private branch and local worktree at
the published PR head. This leaves existing checkouts alone, even if the
PR branch is checked out there. Codex knows the PR's source branch if you
ask it to push. A linked Orbit Minion is listed under the same PR and
**Enter** prefers the writable chat on the collapsed row. PRs already
known to the inbox with **No session** can still be opened with **Enter**.
Other authored PRs can use their verified local clones under `~/stripe`.
Their worktrees and those for Android tasks live under
`~/Library/Application Support/agent-manager/workspaces/<session-id>/`.
Older PR worktrees live in `~/Library/Application Support/agent-manager/worktrees/`.
Keep a clone while you use its worktrees; they share Git objects.

For an authored **Mint** PR, Agent Manager reuses or provisions a devbox
with Mint on the PR branch in its primary checkout. It prepares an
interactive Codex pane there without a second worktree. Use **Ctrl+b** then
**d** to detach from remote tmux. The PR link is also in the remote status
bar. Locally, you can launch the inbox from a plain terminal and return from
Codex with **prefix+d**. If you start the inbox inside the same tmux server,
use **prefix+L** to switch back. The tmux config in these dotfiles uses
**backtick** as the prefix; tmux defaults to **Ctrl+b**.
For a local PR pane, use **prefix+g** if the binding is available, or run
`agent-manager pr` from that pane.

Archiving is immediate. If a successful CIBot scan no longer lists a PR
assigned to you, its review session moves to Archived. A new assignment
restores an automatically archived review; **u** can also restore it
manually. The scanner checks PRs with saved chats when they drop out of both
queues. Confirmation of a merge moves any remaining linked chats to Archived
without scheduling cleanup; press **u** to put a chat back in Sessions.
After 24 hours, the scanner stops chats scheduled for cleanup and removes
empty scratch directories and safe local worktrees.
It leaves dirty checkout files and commits that aren't saved elsewhere in
place. In Archived, **C** shows the local archive timestamp and age,
estimated space, and any reason cleanup is blocked. A second **C** runs
cleanup for the worktrees marked ready. The estimate measures the space
allocated to checkout files and excludes shared Git storage. You can also
check **d** for a session's cleanup error. New inbox chats keep
their history and can be restored after cleanup. Mint devboxes are kept,
and archiving a Minion in Agent Manager doesn't cancel the job. For new
Minions started with **m**, the row tracks the same session shown in Orbit.
The link is available as soon as Orbit accepts the request. Depending on
your Orbit rollout, opening it in the browser may be required to start
Codex. If the launch response is lost, the scanner looks for that exact
session in Orbit without submitting a duplicate. Older Minions retain
their devbox link. Orbit session reads retry deadline errors up to three
times. Sessions started elsewhere in Orbit aren't imported.

**Worktrees** lists Git's registered Android checkouts, including worktrees
outside Agent Manager. It shows the path, PR number and title, merge status,
and the PR's last update. Without PR data, the date marked **dir** is the
worktree directory's filesystem modification time. Use **v** to open the
PR, **d** for details (including the directory creation time when available),
and **r** to scan again. Press **S** to measure disk usage (`du -skx`) one
checkout at a time in the background. The Size column shows the cached
result, or **—** until measured. **d** shows when the size was measured.
Measurements continue if you leave the tab or quit the inbox. Sizes refresh
on demand; opening the tab and rescanning PRs don't trigger measurements.
Shared Git objects are excluded from linked checkout sizes.

Every five minutes, the scanner checks GitHub and
removes clean, unused checkouts for PRs merged at least 24 hours ago when
their commits are confirmed published. It keeps the local branches.
To queue a linked checkout for removal, select it in Worktrees and press **F**
twice. If you used **/** to find it, press **Enter** first to apply the filter.
Press **D** from the table or the confirmation to check for local changes,
including ignored files and directories. **Esc** returns to the confirmation.
Force removal deletes the whole directory and its Git worktree registration.
It keeps the branch, or saves a detached commit on a recovery branch. The
primary checkout and worktrees that are locked or in use are protected.
If an idle Agent Manager Codex pane is using the checkout, the confirmed
request asks Codex to exit normally while the pane is detached. This can
clear an unsent draft. If Codex is busy, attached, or doesn't release the
directory, the request stays **Blocked**. Automatic pruning leaves running
agents alone.

Requests are saved in SQLite. The scanner removes one worktree at a time,
even after you quit the inbox. The Worktree Directory column shows **Queued**,
**Removing**, or **Blocked**. The row disappears once removal succeeds.
Repository lock contention is retried automatically. Press **d** for a
blocker's details, then **F** to confirm a retry or **u** to clear the request.
If a process blocked removal, **d** shows the processes still using the
checkout, their PIDs, and the tmux pane when it can identify one.
**u** also cancels a queued request that hasn't started.

Agent Manager keeps state and service logs in
`~/Library/Application Support/agent-manager/`. The background scanner
writes to `service.log` there. Foreground inbox errors appear in the
inbox; it doesn't keep a separate temporary log. It needs Python 3.10+,
Codex CLI, tmux, Git, `gh`, and `sc-curl`. New Mint Minions use `grpcurl`
with Stripe's local proxy; authored Mint PRs use `pay` and SSH access to
devboxes. Alternate state directories require an explicit
`agent-manager --state <path> serve`. `agent-manager uninstall` removes
the default LaunchAgent until you open the default inbox again.

Run the tests from the local checkout:

```sh
cd ~/dot-files/bin
python3 -m unittest discover -s agent_manager/tests -v
```

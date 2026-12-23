# Agent Manager

Run `~/dot-files/bin/agent-manager` locally. **Sessions** shows one row per
local Codex chat or tracked Orbit session. A session can have any number of
linked PRs, including none. Two sessions linked to the same PR keep their
own rows, titles, pins, and archive state.

Press **Tab**, **←/→**, or **h/l** for **Quick**, **Reviews**, **My PRs**,
**Archived**, and **Worktrees**. **Reviews** and **My PRs** show sessions
with at least one matching open PR. A session appears once even if several
of its PRs match. Search with **/** across all its linked PRs.

The top right shows available space on the volume that holds Agent Manager's
state and managed worktrees. It refreshes every five seconds.

| Key | What happens |
| --- | --- |
| **n** | Attach to a warm local Codex pane with a private scratch directory. Type your first prompt in Codex. |
| **a** | Edit an Android prompt in Vim. Save and quit to queue a local Codex session with a branch and worktree from your Android clone. |
| **m** | Edit a Mint prompt in Vim. Save and quit to queue a private Orbit Minion on a remote Mint devbox. Press **o** on the Minion to open it in Orbit. |
| **gg**, **G** | Jump to the first or last row of the current list. |
| **gs**, **gq**, **gr**, **gm**, **ga**, **gw** | Jump to Sessions, Quick, Reviews, My PRs, Archived, or Worktrees. Press **g** then **Esc** to cancel the jump. |
| **Enter**, **o** | Open the session directly in local tmux or Orbit, regardless of its PR count. |
| **e** | Open or prepare a writable chat for an authored non-Mint PR. |
| **v**, **Space** | Open the linked PR in your browser. If there are several, choose with **↑/↓** or **j/k**, then press **Enter**. **Esc** cancels. |
| `*` | Pin or unpin the selected session. |
| **t** | Rename the selected session in your terminal editor. In Vim or Neovim, use `:wq` to save or `:cq` to cancel. |
| **p** | Add an open PR by pasting a GitHub Enterprise URL or `owner/repo#number`. |
| **-** | Select a PR to unlink from this session. **Enter** confirms and **Esc** cancels. |
| **P** | Cycle through the linked PRs to change the primary. |
| **/** | Start a fresh filter by PR number, repo, author, or title. Use **↑/↓** to select a result while typing. **Enter** applies the filter and opens the selected row outside Worktrees. **/** clears the term; **Esc** cancels editing or clears an applied filter. |
| **s** | Paste a GitHub Enterprise PR link and press Enter to assign it to yourself. PRs from other authors appear in Reviews after CIBot syncs. |
| **d** | Show session details, the linked PRs, and the primary PR’s description, discussion, and checks. |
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
Orbit generates the branch for Mint. Press **o** to open the session
and send
follow-ups and respond to approvals. If the pane has exited, Agent
Manager resumes the saved conversation in a new pane. New interactive
sessions use `auto_review` with the normal workspace sandbox.

Pinned sessions show a `*` and stay at the top across restarts, most
recently pinned first. Waiting sessions come first among unpinned rows.

The Chat column uses creation time until there is chat activity. Rescanning
or reopening a chat doesn't update its chat time.

The PR column shows the primary PR. A **+2** means two more PRs are linked.
The status badges use 📝 for draft, 👀 for awaiting review, 🔁 for changes
requested, and ⏳ for checks that haven't been confirmed passing. ✅ means
CIBot confirms code owner approval and checks pass on the published commit.
🚆 means CIBot approved the PR and its current commit has an active Merge
Queue submission. Press **?** for the legend or **d** for the exact status
and check details.

The default launch installs the background scanner if needed. It polls
GitHub for authored PRs every 30 seconds and CIBot for assigned reviews
every minute. Assigned reviews and new authored PRs outside Mint warm
automatically, including drafts. The opening brief leads with **Why
merge?**. Both Mint and Android reviews run in local tmux, using GitHub
and Sourcegraph without a checkout. If the PR head changes, the inbox
marks the original brief as stale.

During authored PR scans, Agent Manager checks Quick chats for
evidence that Codex created a PR. If GitHub confirms you opened it during
the chat and it has no existing session, Agent Manager links the original
Quick chat before showing the PR in **My PRs** or warming another chat.
This keeps the pane and any worktree as they are.

Press **p** to add a link without replacing existing ones. Android and
Mint Minion sessions accept PRs from their respective repositories. The
first link becomes primary. Use **P** to rotate the primary, or **-** to
remove a link. Removing the primary promotes the next link. Removing the
last one keeps the chat. Agent Manager remembers manual removals during
scans, including links reported by Orbit.

The primary controls the PR badge, **d**, and **prefix+g** in local tmux.
Viewing another PR leaves the primary unchanged. Changing links preserves
the session, thread, checkout, and branch. A running Codex pane can still
have its original instructions until it resumes.

To continue a merged change, select the old session in **Archived** and
press **p** to add a follow-up PR. The new PR becomes primary and the
previous PR stays linked. Use **u** to restore an older closed chat.

For an authored Android PR, the inbox links any matching open Android chat
on the PR's source branch or with that branch as its upstream. Otherwise
it warms a writable Codex pane on a private branch and local worktree at
the published PR head. This leaves existing checkouts alone, even if the
PR branch is checked out there. Codex knows the PR's source branch if you
ask it to push.
Other authored PRs can use their verified local clones under `~/stripe`.
Their worktrees and those for Android tasks live under
`~/Library/Application Support/agent-manager/workspaces/<session-id>/`.
Older PR worktrees live in `~/Library/Application Support/agent-manager/worktrees/`.
Keep a clone while you use its worktrees; they share Git objects.

For **Mint**, Agent Manager reads PR links from tracked Orbit sessions.
One Orbit session can cover a stack of PRs. Press **o** to open that
session without changing the devbox checkout. The scanner no longer
creates or polls automatic Mint editing sessions. Their records remain
available through `agent-manager show <session-id>`.

Locally, you can launch the inbox from a plain terminal and return from
Codex with **prefix+d**. If you start the inbox inside the same tmux server,
use **prefix+L** to switch back. The tmux config in these dotfiles uses
**backtick** as the prefix; tmux defaults to **Ctrl+b**.
For a local PR pane, use **prefix+g** if the binding is available, or run
`agent-manager pr` from that pane.

Archiving moves the chat immediately while the change is saved in the
background. If a successful CIBot scan no longer lists a PR
assigned to you, its review session moves to Archived. A new assignment
restores an automatically archived review; **u** can also restore it
manually. The scanner checks PRs with saved chats when they drop out of both
queues. Once all linked PRs are confirmed merged, the session moves to
Archived without scheduling cleanup. Press **u** to restore it.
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
with Stripe's local proxy. Alternate state directories require an explicit
`agent-manager --state <path> serve`. `agent-manager uninstall` removes
the default LaunchAgent until you open the default inbox again.

Run the tests from the local checkout:

```sh
cd ~/dot-files/bin
python3 -m unittest discover -s agent_manager/tests -v
```

# PR Reviewer

One warm Codex conversation for each PR you author or CIBot assigns to you.
The Mac LaunchAgent discovers authored PRs every 30 seconds and assignments
every 15 minutes. It prepares up to two chats at once.

Requires Python 3.10+, Stripe Codex, tmux, git, gh, sc-curl, and local Stripe
and GitHub Enterprise authentication.

Run `~/dot-files/bin/pr-reviewer` locally, or add `~/dot-files/bin` to your
`PATH` to use the commands below.

```sh
pr-reviewer doctor
pr-reviewer install
pr-reviewer
```

Press **Enter** (or **o**) on a PR in the inbox to open its Codex session, or
run `pr-reviewer open 'owner/repo#123'` (a full PR URL also works).
From inside tmux this switches your client to the PR's session; switch back
with your tmux prefix then **L**. From outside tmux, your prefix then **d**
detaches and returns to the inbox or shell. The chat stays running either way.
Use **Tab**, **Left**, or **Right** to cycle through My PRs, Assigned reviews,
and All PRs. In All PRs, **s** cycles the sort shown below the tabs: most recent
chat update (default), assignment time or GitHub update time (newest first),
and author (A–Z). The author, chat age, and PR columns align across the view.
Long titles end in `...`, and assignment age and PR dates appear when there is room.
Press **d** for the formatted description, discussion, checks, and
exact local times. The preview renders common Markdown and supports paging
with **Space** and jumping with **Home** / **End**. **v** opens the PR in
GitHub. **r** requests a scan for the current view and returns to the top of
the sorted list. The inbox rereads local Codex activity whenever it redraws.

Codex can edit the PR's dedicated worktree when you ask, for both authored and
assigned PRs. The first time you open an assigned chat, the inbox checks out
its cached PR source. If an older assigned chat is still running in read-only
mode, exit Codex and reopen the PR to resume it with edit access.

PR evidence stays current without replacing local files or commits. If the
published head moves, the details view shows the worktree path and its current
commit. To update a clean worktree with no divergent commits, run
`git merge --ff-only refs/pr-reviewer/pulls/<number>` there after the new head
has been cached. The reviewer does not publish edits.

The inbox opens a native Codex session. Codex reads source directly with Git
using `source.git_dir` and `source.ref` from its context file. If a running
chat still uses an old helper command, exit Codex and reopen the PR from the
inbox to resume the same conversation with the current instructions.

From a shell, `pr-reviewer source 'owner/repo#123' read path/to/file` checks
GitHub for the latest PR head. It also supports `list [path]`, `search <literal>`,
and `--cached` to read the last synced head offline.

Codex prepares one short initial brief. Later scans only update local evidence.
If tmux stops, the next launch resumes the recorded Codex conversation. The
reviewer stops keeping a pane warm 24 hours after its PR leaves both queues,
provided nobody is attached. It keeps the conversation and any worktree.

`pr-reviewer status` shows scan and chat counts. `pr-reviewer show <PR>` prints
details and the session ID. `pr-reviewer uninstall` stops the LaunchAgent.
With it stopped, `pr-reviewer scan all --foreground` refreshes context without
starting Codex. State and logs are in `~/Library/Application Support/pr-reviewer/`.

Run the tests from the local checkout:

```sh
cd ~/dot-files/bin
python3 -m unittest discover -s pr_reviewer/tests -v
```

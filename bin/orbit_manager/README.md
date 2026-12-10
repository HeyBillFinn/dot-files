# Orbit Manager

Run `orbit-manager` from a local Mac terminal. It opens on **Sessions** and
starts its own background PR scanner if needed. It uses separate state in
`~/Library/Application Support/orbit-manager`.

- Assigned PRs get a private Orbit Explore chat. The first reply explains why
  the PR is worth merging and summarizes changes, discussion, and checks.
  Enter opens the chat in the inbox, with Markdown, follow-ups, and answers to
  Explore questions. Use Ctrl+O inside the chat for Orbit's web view and
  decisions that need the browser.
- Authored PRs get Codex on a remote devbox. Enter attaches over SSH; Ctrl+B
  followed by d returns to the inbox. If the devbox is asleep, Enter queues a
  wake and resume. Enter again once it is ready.
- Press n, type the task, and press Enter. The inbox immediately takes you
  back to the session list. A short classification turn picks a title and
  sends a research or writing task to Explore, or starts Codex if the task
  calls for editing and names an identifiable repository.
- In Workspaces, Enter expands the workspace and N starts another session
  in it. On an Explore PR chat, e queues a separate Codex editing session
  linked to that review.

The local tools are `sc-grpcurl`, `sc-curl`, `gh`, `pay`, `ssh`, and
`codex`. The scanner discovers authored PRs through GitHub and review
assignments through CIBot. On startup it scans both queues; then it rescans
authored PRs every 30 seconds and assignments every 15 minutes. r requests
both scans and a chat status refresh.

Use Tab or Left/Right to switch between Sessions, All PRs, My PRs, PRs to
review, Workspaces, and Archived. / filters by PR number, repository, author,
or title. s cycles All PRs through chat time, assignment/update time, and
author. Waiting sessions rise to the top; b toggles a bell for newly waiting
sessions. d displays cached PR details and discussion; v opens GitHub, and o
opens Orbit.

c archives the selected session or workspace; u in Archived restores it.
Archived native panes are kept for 24 hours, then stopped on the devbox.
The Codex thread, devbox, and checkout are retained so the conversation can
be resumed. The scanner never deletes a devbox or worktree.

Native sessions use a primary checkout on an Orbit Manager devbox. New
workspaces get their own box when they first need a checkout. Sessions created
in the same workspace can share that checkout, so they can also see each
other's edits. Independent Mint branches get independent devboxes. The
manager verifies the checkout before launch and only fast-forwards an
untouched new checkout to the current PR head. Local repository clones and
local tmux are optional.

## Checking Stripe proxy access

Run `orbit-manager doctor` in your normal terminal for a read-only Orbit
Workspaces check. Underneath, it uses `sc-grpcurl` to call
`com.stripe.devrunner.proto.DevAgent/Workspaces` on
`dev-agent-api.corp.stripe.com:443` through Stripe's certproxy. The same
wrapper carries the Explore event stream. Request JSON goes on stdin. No
local compiled bridge is needed.

Space Commander blocks `sc-grpcurl` in agent shells, so launch Orbit Manager
from Terminal or iTerm outside Codex. If the check fails, the inbox can show
its local index, but the scanner will not start. Press ! in the inbox or run
`orbit-manager status` to see the latest startup and scan errors.
`orbit-manager uninstall` stops the LaunchAgent and keeps its state.

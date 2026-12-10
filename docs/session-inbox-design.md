# Session inbox design

One local inbox for sessions and PRs. Assigned review chats start
automatically. Authored PRs appear as soon as they're found, with a chat
prepared on demand. Quick questions, Mint Minions, and Android edits each
get a direct launch key. The key chooses where the task runs; the prompt
can be entirely free form.

| Action | Where it runs | What happens on Enter |
| --- | --- | --- |
| Assigned review (automatic) | Local Codex, with GitHub and Sourcegraph | From the list, open the prepared chat. No repository checkout. |
| Authored PR | Codex with write access to the PR branch's checkout | Open the linked chat. If the row has no session, prepare an editing chat with a PR brief. |
| `n` Quick question | Local Codex, in an empty scratch directory | Send the prompt to a blank thread and return to the list. |
| `m` Mint Minion | Remote Mint devbox | Submit the task in the background and show the provision status. |
| `a` Android change | Local Codex, in a fresh worktree | Create the branch and worktree, then start the task. Return to the list immediately. |

## Inbox

Open on **Sessions**, which includes open authored PRs even when they have
no session. **Reviews** filters to the current assignment queue; **My PRs**
filters to open authored PRs, including drafts. **Archived** keeps closed
conversations. These tabs show the same records.

Each PR gets one row per tab, keyed by repository and PR number. A linked
chat supplies the row's status and chat time. A work session that opens a
PR can link to its row on the next scan, after verifying the PR's identity
against GitHub. If several sessions link to one PR, show the most relevant
one and a count; Space expands the group. Enter opens the existing chat,
preferring a writable session for an authored PR when one exists.

Put sessions waiting for the user first, then sort active chats by last
chat activity, using session creation time until there's a turn. PRs with
no chat show **No session** and a dash in Chat; sort those by PR update time.
Truncate titles when needed. On Reviews, show the PR author and when the
review was assigned.

Example layout. The PRs are real; session state, chat ages, and the Quick and
Minion tasks are illustrative.

```text
[Sessions]    Reviews 20    My PRs    Archived                 Quick: 5/5 ready
STATE       TYPE       PR              CHAT   TITLE
🙋 Waiting   Android    android#27890   2m     [TMA] Verify sandbox checkout, history...
🔄 Working   Minion     —               now    Test invoice reconciliation
🟢 Ready     Review     android#27431   8m     [PCV2-311] Cache declined transactions...
🟢 Ready     Quick      —               11m    Explain “idempotent”
— No session  My PR     mint#3014662    —      terminal: remove obsolete skip CVC docs feature flag

Enter open    n Quick    m Mint    a Android    / filter    ? keys
```

CIBot reported 20 assignments on December 10, 2026 at about 18:38 UTC.
These were the most recently assigned three. Ages below are rounded; the
review badges show how the TUI would look after its warm-up.

```text
Sessions    [Reviews 20]    My PRs    Archived      Assigned newest first · Poll 12:38 PM
STATE     AUTHOR    ASSIGNED  PR               TITLE
🟢 Ready   @example-user-2   ~1h       android#27431   [PCV2-311] Cache declined transactions...
⏳ Warming @example-user-5   ~2h       mint#3014441    Send CollectDataCapability in Activate Reader Op
🟢 Ready   @reviewer     ~21h      android#27894    Route Terminal mobile app config fetch logs...

Enter chat    v GitHub    d PR details    r rescan    / filter
```

Sources: CIBot's review queue and GitHub PR metadata for
[android#27431](https://git.corp.stripe.com/stripe-internal/android/pull/27431),
[mint#3014441](https://git.corp.stripe.com/stripe-internal/mint/pull/3014441),
[android#27894](https://git.corp.stripe.com/stripe-internal/android/pull/27894),
[android#27890](https://git.corp.stripe.com/stripe-internal/android/pull/27890),
and [mint#3014662](https://git.corp.stripe.com/stripe-internal/mint/pull/3014662).

## From the keyboard

- **Review:** Select a PR and press Enter. The first reply is already there:
  **Why merge?**, followed by the change, test signals, and open questions.
  For [android#26757](https://git.corp.stripe.com/stripe-internal/android/pull/26757),
  for example, the rationale is to cover sending a receipt from transaction
  history after a successful Tap to Pay charge. The author says the fake SDK
  supplies the charge to the history API because it never hit the real API.
  A natural follow-up is “Would a simulated Tap to Pay reader cover the same
  path?” Esc returns to the list. `v` opens the PR; `d` shows its details.
- **My PR:** Select a **No session** row and press Enter. The row changes to
  **Preparing** while Codex gets a checkout of the published PR branch and
  writes its opening brief. Open it automatically when ready if you're
  still on that row; otherwise leave it ready in the list. The brief covers
  why the PR exists, what it changes, and the latest review and CI context.
  You can immediately follow
  up with “Fix the failing test” or “Address the first review comment.”
  The warm-up itself does not edit, push, or post. If a PR already has a
  review chat and you want a separate writable one, press `e`.
- **Quick:** Press `n`, type “Explain ‘this operation is idempotent’ in plain
  English”, and press Enter. A working row appears immediately. Reopen it
  for the answer or more questions. Idle slots only appear as a counter.
- **Mint:** Press `m`. The composer says “Mint Minion · remote · new branch”.
  Paste a task such as “Add a regression test for invoice reconciliation
  when a payment arrives twice.” Enter submits it once. The row shows
  submission and provisioning; `o` opens the Minion in the browser.
- **Android:** Press `a`, then type “Add a test for entering location search
  with an empty query.” Enter starts preparing a worktree. When the row is
  ready, Enter opens the local editing session. This starts a new change;
  use the PR row to continue an existing one.

Left/Right or Tab switches tabs. `/` filters by PR, repo, author, or title.
`r` rescans both PR queues. `c` archives a chat and `u` restores it. Archiving
a chat keeps an open authored PR in the list with no active session. A status
key shows which backend is unavailable without blocking the rest of the inbox.

## What stays warm

- **Review sessions:** Poll CIBot on startup and periodically. Deduplicate by
  PR identity and warm a small number at a time, newest assignments first.
  Seed the first turn with the PR link and a compact brief. Codex uses GitHub
  or Sourcegraph directly for the latest published head. Keep the same chat
  when the PR advances; mark an old brief as stale. No worktree, and the
  warm-up does not push, post, or submit a formal review.
- **Authored PRs:** Poll GitHub for open PRs by the user. Discovery only
  adds or updates the row. On Enter, resolve the latest published head and
  create a writable Codex session using the normal sandbox and
  `auto_review` approval policy. Use an existing managed Android worktree
  for the branch or prepare a local one. If Git already has that branch
  checked out elsewhere, surface that path and preserve local changes.
  For Mint, reuse a remote devbox with the correct primary checkout or
  provision one for that PR branch; keep this chat interactive. The `m`
  command remains the path for giving a Minion a new task. For other repos,
  use a configured writable checkout or show what needs to be set up.
- **Quick sessions:** Keep up to five initialized, blank Codex threads behind
  the counter. Reserve one for each submitted prompt, create a replacement
  in the background, and never return an already used thread to the pool.
  The [official OpenAI App Server documentation](https://developers.openai.com/codex/app-server)
  separates `thread/start` from `turn/start`: preparing an empty thread
  doesn't require sending a greeting. Measure how much the pool changes
  start latency on the installed Stripe Codex wrapper before adding five
  idle tmux processes. Stream Codex events for chat and input status.
- **Mint Minions:** Use the supported `pay remote new` Minion task path
  with a prompt file and explicit repository. Create jobs only when the
  user submits the Mint composer. A submission that times out stays
  unconfirmed until the job can be looked up, so retries don't create
  another devbox. Keep Mint's remote dependency separate from local chats.
- **Android:** Use the existing `~/stripe/android` clone; its remote default
  is `origin/master`. Each new change gets its own branch and worktree, with
  its own files and shared Git objects. Keep the main checkout on its
  current branch. After archive, reclaim clean worktrees the manager owns
  when safe; keep dirty trees or branches with unmerged work visible in
  Archived. Archiving a Minion row doesn't cancel the remote task.

Local tmux is optional. Reviews and quick chats can live in the inbox's own
transcript view. For Android, reuse the existing native Codex/tmux path if
that makes terminals and local build tools easier to operate.

## First version

Reuse Agent Manager's polling, list, and Android worktree code. First prove
the core paths end to end on the local Codex build: open an assigned PR with
a prepared review, send a prompt to a blank scratch thread while remaining
in the list, and turn an authored Android PR row into a writable chat in
place. Then wire up Mint's interactive PR sessions and Minion launch. Test
that Mint being unavailable never prevents reviewing a PR or asking a quick
question.

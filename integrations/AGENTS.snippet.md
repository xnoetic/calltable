# calltable discipline for AI coding agents

Copy this block into `AGENTS.md` / `CLAUDE.md` (or the equivalent) in a
repository that uses calltable. It is the short version of
`spec/calltable-protocol.md`.

```markdown
## Verification tasks: use calltable, never poll

The verification queue is a restaurant. You take a ticket, you wait, you get
called. Do not stand at the counter asking "is it ready?" in a loop.

1. Submit with a receipt and detach. Every queued job must carry the issue
   and/or PR URL it works on (`--issue` / `--pr`); when neither applies,
   describe the task in natural language with `--description` (which replaces
   the old `--label`). Optionally add `--note` for extra context:
   `ct run --detach --project <p> --host <group-or-host> --issue <url> --pr <url> [--note "<note>"] -- <cmd...>`
   (or when there is no issue/PR:
   `ct run --detach --project <p> --host <group-or-host> --description "<what this job is for>" -- <cmd...>`).
   The receipt prints the job id, queue position, and (when enough history
   exists) the estimated wait and run time. Record the job id.
2. Then block once, in the background:
   `ct wait <job-id> --until done --timeout 2h`
   Its exit code is the job's exit code (0 ok, otherwise the task's code;
   130 = cancelled, 124 = job timeout, 75 = local wait expired). When the
   background command finishes it wakes the agent, so you can go do other
   work instead of sleeping.
3. If you only need to know the job started (e.g. to tail logs yourself):
   `ct wait <job-id> --until started`.
4. Never write `while true; do ct show ...; sleep ...; done`. `ct wait` uses a
   server-side long poll; a shell polling loop burns tokens, hammers the hub,
   and violates the queue's etiquette.
5. Do not run the same verification twice in parallel. If a submission may be
   retried (network error, agent restart), pass a stable
   `--idempotency-key <repo>-<branch>-<sha>-<purpose>` so the retry reuses the
   same ticket instead of taking a second place in line. If you resubmit
   because the code changed, pass `--supersede-key <repo>-<branch>-<purpose>`
   on every submission: your older ticket is cancelled while it is still
   queued. The key must be yours alone, or you cancel someone else's job.
6. If the ticket should not survive an abandoned agent session, add
   `--hold-while-alive`: the hub cancels the ticket when no heartbeat arrives
   while it is queued (running jobs are unaffected). `ct wait` heartbeats
   automatically.
7. Prefer leaving a phone number for long runs:
   `ct run --detach --notify <webhook-url> ...` sends signed
   `job.started` / `job.finished` events, so you can stop waiting entirely.
8. Your branch must already contain the latest `origin/main`. If `ct run`
   answers `verification rejected: ... does not contain origin/main`, nothing
   was queued: merge it (`git fetch origin && git merge origin/main`, resolve
   conflicts, rerun the related tests locally) and resubmit, or explain why
   this run deliberately targets a commit without `main` and use
   `--no-base-ref`.
9. Before reporting a failure, read the verdict, not just the exit code:
   `ct show <job-id>` (status, exit code, duration, `error`, artifacts,
   webhook delivery status). Quote the failed command and the last log lines.
10. If the job is meant to change files (snapshots, generated code), submit it
    with `--capture-diff`, then read `ct apply <job-id> --stat` before running
    `ct apply <job-id>`. If it refuses because the working tree has moved on, use
    `--branch <name>` and merge; do not copy files by hand.
```

Related docs:

* `spec/calltable-protocol.md` — state machine, HTTP API, events, webhooks,
  idempotency, ETA algorithm.
* `integrations/verify_webhook.py` — minimal signed receiver.
* `integrations/forward_to_im.py` — relay to Slack / Feishu.

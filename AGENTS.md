# AGENTS.md

## Start every task with fleet main

On an owner's fleet machine, start **every new task** (including docs-only work) by checking fleet's remote `origin/main`: `gh api repos/xnoetic/fleet/git/ref/heads/main --jq .object.sha`. Read the [changelog](https://github.com/xnoetic/fleet/blob/main/CHANGELOG.md) and applicable rules at that SHA; a cached checkout is not a freshness check. Use the [fleet calltable guide](https://github.com/xnoetic/fleet/blob/main/CALLTABLE.md) for submission, waiting and evidence, and [verification routing](https://github.com/xnoetic/fleet/blob/main/VERIFICATION.md) for host selection. This repository defines what must pass. External contributors without fleet access follow the project instructions; if an owner machine is temporarily offline, report that rather than bypassing the rules.

Notes for AI coding agents and contributors working in this repository.

## Verification does not depend on GitHub CI

Since 2026-11-25 this repository does not use GitHub Actions for verification, nor for building, releasing or deploying (publishing GitHub Pages is the only exception). `.github/workflows/` may only hold a workflow that publishes GitHub Pages; do not add any other workflow.

- The full suite (`python bin/ci-local`, which runs through calltable `ct` on the verification hosts) is required before a change is merged into `main`, not before pushing a branch or opening a pull request.
- Pushing a branch or opening a pull request needs no calltable run; running the tests related to the change locally is enough, and is optional.
- Run the full suite on the exact commit that lands on `main`; if the merge rewrites commits (squash or rebase), verify the result before pushing `main`.
- Commit, push and merge notes state the commands actually run and where; never write "CI passed" and do not wait for CI results.

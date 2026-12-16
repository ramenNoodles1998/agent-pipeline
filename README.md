# Kiro agent pipeline

Kiro agents turn a one-paragraph task into a reviewed change. A small script, not a
model, decides when the work is done. You can run it locally with `agent-run` or from GitHub
Actions. `dependabot-review` reuses the same ranking and gate to review Dependabot PRs on your
machine, and `dependabot-auto` installs a GitHub Actions loop that reviews, fixes, and merges them.

It was built for the Boise State Web Team: team-mode checks and PR conventions key on the
`Boise-State-Development` GitHub org. Elsewhere, `agent-run` treats every repo as your own.

## How a run works

```
task → researcher → coder → reviewer ┐
                      ▲     security ├→ gate.py → PASS     → PR (merged automatically if CI is green)
                      │     ux-qa    ┘          → FIX      → back to the coder with only the blockers
                      └─────────────────────────┘          → ESCALATE → PR waits for you
```

| Stage | What it does |
|---|---|
| researcher | Reads `AGENTS.md` (the repo's memory) and the code the task touches, checks docs, and writes a plan with acceptance criteria. It adds anything durable it learned to `AGENTS.md`. |
| coder | Implements the plan. In later rounds it fixes only the blocking findings. Build and tests must pass before it commits. |
| reviewer | Reviews architecture, functionality, security, semantics, and maintainability. |
| security | Runs gitleaks, semgrep, and dependency audits, then judges the results. |
| ux-qa | Runs the app and checks each acceptance criterion with Playwright, accessibility with axe, and UX. It skips itself when the change has no screen. |
| orchestrator | Runs the stages and calls the gate. It never writes code. |

Every finding gets a rank:

- **P0:** broken, insecure, or loses data.
- **P1:** must fix before production.
- **P2:** should fix later.
- **P3:** nit.

`scripts/gate.py` applies these rules, so a run cannot loop forever:

- Only P0 and P1 send work back, and each needs evidence: a failing command, a scanner hit, or a quoted line.
- From round 2, reviewers may only flag lines the latest round changed.
- The run escalates to you if:
  - the same blocker survives 3 rounds,
  - the blocker count stops falling, or
  - the round limit (default 3) is reached.

Everything a run produces goes in `.agent-pipeline/`: the plan, findings, gate decisions, and
`SUMMARY-<run>.md`. In your own repos it is committed on the run branch; in team repos it stays
out of git (see below).

## Team repos vs your own repos

`agent-run` picks the mode itself:

| | Team repo (e.g. Boise-State-Development) | Your own repo |
|---|---|---|
| Pipeline files in the repo | No. Agents come from `~/.kiro/agents`, the gate from this toolkit | Yes, `agent-run install` once and commit |
| Run records (`.agent-pipeline/`) | Kept out of git (`.git/info/exclude`); copies in `~/.agent-runs/<run>/` | Committed on the branch |
| Branch | `<issue#>-<slug>` from `origin/develop` (or the default branch) | `<issue#>-<slug>`, or `agent/<slug>-<time>`, from your current commit |
| `--merge` | Refused: team PRs need a human review | Allowed |

PRs follow the Web Team conventions in `delivery-playbook` (`open-pr` skill):

- **Title:** outcome first.
- **First line:** `Closes #N`, which moves the board card.
- **Body:** the repo's `.github/pull_request_template.md`: What changed, Acceptance criteria, How it was tested, Deploy notes.
- **Draft vs ready:** a run opens a PR as a draft unless the gate said PASS. Draft PRs don't move the card.
- **No personal data:** email addresses found in the diff or PR body force a draft. The coder is told never to write names, emails or IDs, to sign off commits (`git commit -s`) when CONTRIBUTING asks for it, and to reference the issue as `#N`.
- **Out of scope:** problems outside the task are listed under "Follow-up issues" in the run summary, not fixed in the PR.

## Run it locally: `agent-run`

Needs `git`, `kiro-cli` (logged in), `python3`, `jq`, and `curl`; `gh` (logged in) for `--pr`.
The security and ux-qa stages use gitleaks, semgrep, and Playwright when the machine has them.

Install once:

```bash
git clone https://github.com/ramenNoodles1998/agent-pipeline ~/work/agent-pipeline
ln -s ~/work/agent-pipeline/bin/agent-run ~/.local/bin/
mkdir -p ~/.kiro/agents && ln -s ~/work/agent-pipeline/.kiro/agents/pipeline-*.json ~/.kiro/agents/
```

Then, in any repo:

```bash
cd ~/work/some-repo
agent-run install                       # your own repos only, once: copies agents, gate.py, schema; then commit them
agent-run "On the Add page, add a Reset today button that zeroes today after a confirmation."
agent-run -f task.md                    # longer tasks from a file
agent-run --pr "..."                    # also push and open a PR (a draft unless the gate said PASS)
agent-run --pr --reviewer alice "..."   # ...and request a reviewer
agent-run --pr --merge "..."            # also merge it when the gate says PASS and CI is green
agent-run --rounds 2 --base main "..."  # fewer rounds, a different base branch
agent-run --repo ~/work/other "..."     # run in another repo
agent-run --refine-only "..."           # show the improved task, run nothing
agent-run --yes "..."                   # accept the improved task without asking
agent-run --no-refine "..."             # use the task exactly as written
agent-run status                        # is a run going? tail of the latest log
```

- **Task refinement:** before anything runs, a read-only agent (`pipeline-refiner`) rewrites the task into a specific one: the issue it closes, an outcome-first title, what changes and where, acceptance criteria, out of scope, and assumptions. You accept, edit, keep your original, or quit.

- **Branch:** every run starts a new branch (`<issue#>-<slug>`, or `agent/<slug>-<time>` without an issue). If that name is taken locally or on `origin`, the run timestamp is appended. Agents are told to stay on it, and agent-run stops before pushing if the run ended on another branch. Your working tree must be clean.
- **Logs:** written to `~/.agent-runs/<repo>-<run>.log`. Use `tail -f` to watch a run.
- **Pushing:** nothing is pushed unless you pass `--pr`.
- **Throttling:** if Kiro throttles the run, it waits 2, 4, then 6 minutes and resumes from the files the run saved.
- **Node:** before the agents start, agent-run checks the Node on PATH against the repo's `.nvmrc`/`.node-version`, the `engines.node` of tracked `package.json` files, and installed CLIs that enforce their range (Angular CLI). If it falls short, a fitting release (same major when possible, checksum-verified) is installed once into `~/.cache/agent-run/node` and put on PATH for the run, and the agents are told not to install their own. `AGENT_RUN_NODE=system` skips the check.
- **Engine:** agents run on Kiro's V3 engine, which enforces their permission rules. `AGENT_RUN_ENGINE=v2` switches back.
- **Account:** it uses whatever account `kiro-cli whoami` shows. Make sure that account is the one that should pay for this repo.

Tips:

- Write tasks that name the page, the action, and the expected result. Reviewers check against your words.
- Run one task at a time per repo. `agent-run` refuses to start if a run is already going.
- Use one path per task, either local or GitHub, never both, or you pay for the work twice.

## Run it from GitHub Actions

Copy `agent-pipeline.yml` and `ci.yml` from `templates/agent-pipeline/.github/workflows/` into the
`.github/workflows/` of a repo that has the pipeline installed (`agent-run install`). Then open Actions, choose agent-pipeline, choose Run workflow,
and type a task. The workflow:

- runs on GitHub-hosted `ubuntu-latest` and logs in to Kiro with the repo secret `KIRO_API_KEY`;
- runs the orchestrator on a new `agent/run-<N>` branch and opens a draft PR;
- on PASS, calls `ci.yml` on that branch, and if CI is green, merges the PR and dispatches
  `deploy.yml` (the repo must have one, or remove that line).

It assumes a Node project (`npm ci`); adjust the setup steps for other stacks. Only people with
write access can start it (`workflow_dispatch`). Keep it that way: the agents run with every tool
trusted, so never trigger it from `pull_request_target`, issue comments, or anything an outsider
controls, and never run it on a self-hosted runner in a public repo.

## Daily Dependabot review: `dependabot-review`

A lighter review for the open Dependabot PRs across Boise-State-Development. It uses the same
P0-P3 ranking and `gate.py`, but runs one read-only agent per PR, one pass, with no coder and no
fix loop.

```
gh search (author app/dependabot) → facts: bumps + semver jump, CI checks → pipeline-dep-reviewer → gate.py
                                                                                     ├ no P0/P1 → "No criticals", nits listed
                                                                                     └ P0/P1    → "Needs a human"
```

- **Facts first, no model:** the bumped packages and their jump (major, minor, patch, downgrade)
  come from the PR body. A failing CI check is a P0 and a downgrade is a P1, both added by the
  script itself. When CI failed, the last 200 lines of each failed Actions job's log go to the
  agent in `ci-logs.txt`, so its finding can say which change broke the build.
- **The agent (`pipeline-dep-reviewer`)** reads the manifest and lockfile diff, the upstream
  release notes, and how the repo uses each package. It checks advisories with
  `npm audit --package-lock-only` or the OSV API and compares engine requirements with the repo's
  Node or .NET version. It never installs, builds, or runs the project or the new package, because
  CI already did, and its deny list blocks npm/npx/yarn/pnpm/pip/uv/dotnet builds, AWS, and every
  PR write. It writes only `findings.json`, `notes.md`, and files under `.dependabot-review/scratch/`.
- **Verdict:** no P0/P1 (after the gate downgrades blockers that have no evidence) means
  **No criticals**. P2/P3 are listed as nits and never block.
- **Escalations:** four P0 rules mark a PR as more than ordinary breakage: `malicious-package`,
  `compromised-package`, `prompt-injection` (instructions planted in the PR body or release
  notes), and `security-unfixable`. The comment then opens with "Escalation" and the PR heads the
  digest. Like any P0, one without evidence is downgraded and does not count.
- **Repos with their own loop are skipped.** A repo that has `.github/workflows/dependabot-auto.yml`
  on its default branch (see below) handles its own Dependabot PRs, so `dependabot-review` leaves
  them alone and the two never comment on the same PR.
- **Lenses:** functionality (breaking changes the repo hits, engine ranges), security
  (advisories, lockfile surprises, install scripts), maintainability, and code quality of the
  change itself (lockfile matches the manifest, pinning style matches the repo, no duplicate
  copies, no unrelated files).
- **No loops, no repeat spend.** The same ideas as `agent-run`'s gate, for a single pass:
  - One agent pass per PR commit. `~/.agent-runs/dependabot/state.json` records the head SHA, so
    a PR is reviewed again only after Dependabot pushes.
  - When Dependabot only rebases (same added/removed lines, new base), the earlier findings are
    reused with fresh CI and no model run. The digest marks these "carried over". `--force` reviews anyway.
  - A review that fails is retried at most 3 times per commit, then skipped until the commit
    changes (or `--force`). PRs whose CI is still running wait for the next run.
  - The PR comment is edited only when the review text changes, so rebases don't re-notify.
  - P2/P3 never block; P0/P1 without evidence are downgraded to P2 by `gate.py`.
- **Output:** reports and a `DIGEST-*.md` go to `~/.agent-runs/dependabot/<date>/`, and the
  digest is also printed. With `--post`, each PR gets one comment that later runs edit in place.
  The comment strips @mentions and emails from model text. The tool never closes a PR.
- **Auto-merge, opt-in per repo:** `--auto-merge-repo NAME` (repeatable) squash-merges a PR in that
  repo only when all of these hold:
  - the verdict is No criticals
  - every bump is a patch or minor (majors, downgrades, and unreadable bumps wait for you)
  - the bump count matches the PR title
  - CI passed with at least one check
  - the PR is not a draft and has no conflicts

  It runs `gh pr merge --squash --auto --match-head-commit <reviewed SHA>`. Branch protection
  still applies, so a required review keeps the PR waiting for a person, and a commit pushed after
  the review cannot be merged. The digest's Merge column says what happened and why.

- **Approve, opt-in per repo:** `--approve-repo NAME` (repeatable) submits an APPROVE review
  under your `gh` login, on the same conditions as auto-merge. The review is pinned to the
  reviewed commit (`commit_id`), and its text says it is an automated approval. It skips PRs you
  already approved at that commit. With `--approve-repo` and `--auto-merge-repo` on the same repo,
  it approves first and then merges, which satisfies a one-approval, code-owner rule when your
  account is a code owner. If you add the flag after a PR was reviewed, the next run acts on the
  stored review without a model run. Your approval is your name on the merge: use it only where
  the team agrees.

```bash
dependabot-review --list                 # open Dependabot PRs and their last verdict; runs nothing
dependabot-review                        # review new PRs; reports only
dependabot-review --post                 # also post or update the PR comment
dependabot-review --post --auto-merge-repo servicedown   # also merge safe PRs in servicedown
dependabot-review --repo servicedown --post --approve-repo servicedown --auto-merge-repo servicedown  # approve, then merge
dependabot-review --repo servicedown --max-prs 3 --model claude-sonnet-5.5
dependabot-review crew-install --post [--approve-repo R] [--auto-merge-repo R]  # schedule it in Kiro Crew, weekdays 07:00 America/Boise
```

Install: `ln -s ~/work/agent-pipeline/bin/dependabot-review ~/.local/bin/` and
`ln -s ~/work/agent-pipeline/.kiro/agents/pipeline-dep-reviewer.json ~/.kiro/agents/`.

The reviewer's deny list is shared with the GitHub Actions reviewer: `scripts/build_agents.py`
reads it from `templates/dependabot-auto/.kiro/agents/dependabot-reviewer.json` and adds the Python
package managers. Every agent file carries its rules twice, as `toolsSettings` for Kiro's V2 engine
and as `permissions` for V3, so Kiro's automatic upgrade leaves the files alone. With
`--trust-all-tools`, which these tools pass, only V3 enforces the deny rules: a test on 2026-12-10
(kiro-cli 3.8.2) showed V2 running commands its rules deny. So `agent-run`, `dependabot-review`, and
the `dependabot-auto` workflows run the agents on V3. `AGENT_RUN_ENGINE=v2` and
`DEPENDABOT_REVIEW_ENGINE=v2` switch the local tools back if V3 misbehaves. V3 prints a warning that
the `toolsSettings` denies are "named by no deny rule"; it compares the text of the rules, not what
they block, and `tests/test_build_agents.py` checks that both formats deny the same commands.

**Scheduling with Kiro Crew.** `crew-install` registers a zero-token `--command` cron job with
`--managed-by agent-pipeline:dependabot-review`, so running it again replaces the job. Crew caps a
command job at 3600 s, so the job passes `--budget-minutes 50`, and PRs that do not fit wait for
the next day. Crew runs command jobs in its sandbox. If `kiro-cli` or `gh` cannot reach their
logins there, use a user cron or systemd timer instead, for example
`0 7 * * 1-5  ~/.local/bin/dependabot-review --post >> ~/.agent-runs/dependabot/cron.log 2>&1`.

## Dependabot automation in GitHub Actions: `dependabot-auto`

`dependabot-auto` installs a GitHub Actions loop into one repo. It reviews each Dependabot PR,
fixes the code when the new version breaks it, then approves and merges. A person is asked only
for a package that looks malicious or compromised, instructions planted in the PR, or a security
update that cannot be made to pass. A script makes every decision; two Kiro agents produce the
evidence (a read-only reviewer, and a fixer that runs the PR's dependencies with no token that can
write to the repo).

```bash
dependabot-auto install --repo ~/work/some-repo   # copy the files in and fill in the repo's parts
dependabot-auto check --repo ~/work/some-repo     # what is missing or out of date
```

- **What it installs:** two workflows, the gate script (`scripts/dependabot-auto.mjs`) and its
  tests, an action that checks artifact digests between jobs, the two agents, and
  `docs/dependabot-automation.md`, which explains the loop, its limits, and its security model.
- **Fitted to the repo:** the loop wakes when the repo's `pull_request` workflows finish, so
  install lists their names. The fix job sets up Node from the repo's version file, and .NET and
  the GitHub Packages NuGet feed only when the repo uses them.
- **Safe to re-run:** it never replaces a file that differs unless you pass `--force` (the old
  copy goes to `.git/dependabot-auto-backup/`), and it never commits or pushes.
- **Still needed per repo:** a GitHub App installed on the repo, the `DEPENDABOT_APP_ID`
  variable, the `DEPENDABOT_APP_PRIVATE_KEY` and `KIRO_API_KEY` secrets, a catch-all owner in
  CODEOWNERS (who an escalation mentions), and the files merged to the default branch.
  `dependabot-auto check` lists what is missing.

Install: `ln -s ~/work/agent-pipeline/bin/dependabot-auto ~/.local/bin/`. The template lives in
`templates/dependabot-auto/`; test the gate there with
`node --test templates/dependabot-auto/scripts/tests/*.test.mjs`.

## Files

| Path | What |
|---|---|
| `bin/agent-run` | Local runner (symlinked into `~/.local/bin`) |
| `bin/dependabot-review`, `scripts/dependabot_review.py` | Dependabot PR review, and its tests in `tests/test_dependabot_review.py` |
| `bin/dependabot-auto`, `templates/dependabot-auto/` | Installs and checks the GitHub Actions Dependabot loop (workflows, gate script and tests, two agents, docs) in a repo |
| `scripts/build_agents.py` | Source for the agent prompts. Edit it, then run it to regenerate `.kiro/agents/` |
| `.kiro/agents/` | Generated agent configs (symlinked into `~/.kiro/agents`) |
| `scripts/gate.py`, `tests/test_gate.py` | The decision rules and their tests |
| `scripts/pick_node.py`, `tests/test_pick_node.py` | Picks a Node release the target repo accepts |
| `schemas/finding.schema.json` | The format every review stage writes |
| `templates/agent-pipeline/.github/workflows/` | The GitHub Actions version of the pipeline and its CI, to copy into a project |
| `.github/workflows/test.yml` | This toolkit's own CI: Python tests, gate tests, shellcheck, actionlint |
| `DESIGN.md` | Why it is built this way, and open questions |

# Kiro agent pipeline

Six Kiro agents turn a one-paragraph task into a reviewed change. A small script, not a
model, decides when the work is done. You can run it from GitHub Actions or locally with
`agent-run`.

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

Everything a run produces is committed under `.agent-pipeline/`: the plan, findings, gate
decisions, and `SUMMARY-<run>.md`.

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

```bash
cd ~/work/some-repo
agent-run install                       # once per repo: copies agents, gate.py, schema; then commit them
agent-run "On the Add page, add a Reset today button that zeroes today after a confirmation."
agent-run -f task.md                    # longer tasks from a file
agent-run --pr "..."                    # also push and open a PR (a draft unless the gate said PASS)
agent-run --pr --merge "..."            # also merge it when the gate says PASS and CI is green
agent-run --rounds 2 --base main "..."  # fewer rounds, a different base branch
agent-run status                        # is a run going? tail of the latest log
```

- **Branch:** each run works on a new branch, `agent/<task-slug>-<timestamp>`, cut from the base. Your working tree must be clean.
- **Logs:** written to `~/.agent-runs/<repo>-<run>.log`. Use `tail -f` to watch a run.
- **Pushing:** nothing is pushed unless you pass `--pr`.
- **Throttling:** if Kiro throttles the run, it waits 2, 4, then 6 minutes and resumes from the files the run saved.
- **Node:** before the agents start, agent-run checks the Node on PATH against the repo's `.nvmrc`/`.node-version`, the `engines.node` of tracked `package.json` files, and installed CLIs that enforce their range (Angular CLI). If it falls short, a fitting release (same major when possible, checksum-verified) is installed once into `~/.cache/agent-run/node` and put on PATH for the run, and the agents are told not to install their own. `AGENT_RUN_NODE=system` skips the check.
- **Account:** it uses whatever account `kiro-cli whoami` shows. Make sure that account is the one that should pay for this repo.

Tips:

- Write tasks that name the page, the action, and the expected result. Reviewers check against your words.
- Run one task at a time per repo. `agent-run` refuses to start if a run is already going.
- Use one path per task, either local or GitHub, never both, or you pay for the work twice.

## Run it from GitHub Actions

`.github/workflows/agent-pipeline.yml` in a repo does the same thing: open Actions, choose
agent-pipeline, then Run workflow and type a task. It runs on the self-hosted runner `roman-wsl`
as the `kiro-runner` user, which has its own Kiro login (Builder ID). See `.github/RUNNER.md` in
macro-tracker. The free Builder ID tier throttles long runs.

## Files

| Path | What |
|---|---|
| `bin/agent-run` | Local runner (symlinked into `~/.local/bin`) |
| `scripts/build_agents.py` | Source for the agent prompts. Edit it, then run it to regenerate `.kiro/agents/` |
| `scripts/gate.py`, `tests/test_gate.py` | The decision rules and their tests |
| `schemas/finding.schema.json` | The format every review stage writes |
| `DESIGN.md` | Why it is built this way, and open questions |

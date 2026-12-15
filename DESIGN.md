# Kiro agent delivery pipeline: design (draft for discussion)

## The flow

```
task ──► researcher ──► coder ──► ┌ reviewer  ┐
              ▲            ▲      ├ security  ├──► gate.py ──► PASS ──► draft PR ──► CI ──► you approve ──► prod
              │            │      └ ux-qa     ┘        │
              │            └──────── FIX (P0/P1 only) ◄┤
              └── only if a blocker has rule needs-redesign
                                                       └──► ESCALATE ──► draft PR labelled agent:escalate, you decide
```

| Stage | Agent | Can write | Job |
|---|---|---|---|
| Research | `pipeline-researcher` | `AGENTS.md`, `.agent-pipeline/` | Learns the repo from `AGENTS.md`, researches the topic from primary docs, writes `research.md` with acceptance criteria and a test plan. Appends durable lessons to `AGENTS.md` ("Learned"), so the repo memory improves every run. |
| Code | `pipeline-coder` | repo, except workflows, `.kiro/`, findings, gate files, secrets | Implements the plan (round 1) or fixes only the blocking findings (round 2+). Must pass build, types, lint, tests before finishing. Can dispute a finding in writing. |
| Review | `pipeline-reviewer` | its findings file | Five lenses as categories: architecture, functionality, security, semantic, maintainability. |
| Security | `pipeline-security` | its findings file | Runs gitleaks, semgrep, dependency audit, IaC linters first, then triages. |
| UX/UI + QA | `pipeline-ux-qa` | its findings file, `e2e/`, `.agent-pipeline/qa/` | Turns acceptance criteria into Playwright checks, runs them, checks a11y with axe, critiques UX. Self-skips when there is no user-facing surface. |
| Orchestrator | `pipeline-orchestrator` | `.agent-pipeline/` | Runs the stages with the Kiro `subagent` tool and calls `gate.py`. Never reviews or codes. |

Review, security, and UX/QA run **in parallel** on the same commit and feed one gate. That
replaces "UX goes back to code review": all three see the same code, and any fix goes through all
three again next round.

## The ranking system

| Rank | Meaning | Effect |
|---|---|---|
| P0 blocker | Exploitable hole, data loss, feature broken, build/tests red | Loops back to coder |
| P1 must fix before prod | Real defect in a covered edge case, missing test for new logic, WCAG A/AA failure, architecture that forces a rewrite | Loops back to coder |
| P2 should fix | Real but safe to ship | Follow-up issue |
| P3 nit | Taste | Follow-up issue, never loops |

## Why it cannot loop forever

The decision is made by `scripts/gate.py`, a plain script with unit tests, not by a model. Rules:

1. **Only P0/P1 loop.** Nits and P2s go to one follow-up issue.
2. **No evidence, no block.** A P0/P1 without a failing command, scanner hit, repro, or quoted
   line is downgraded to P2.
3. **Scope lock.** From round 2, non-blocking findings on lines the round did not touch are
   ignored. Reviewers cannot keep finding new nits in old code.
4. **Same blocker 3 rounds running → escalate.** The coder can't fix it or disagrees; a human decides.
5. **Blocking count must go down.** Flat or rising across 3 rounds → escalate.
6. **Hard budget.** Default 3 rounds.

Escalation is a normal outcome, not a failure: it produces a draft PR that says exactly what is
stuck and why.

## Changes from what you described, and why

- **Fixes go back to the coder, not to the beginning.** Re-running research every round costs a
  full research pass per nit and invites the plan itself to drift. A blocker tagged
  `needs-redesign` does go back to research.
- **Fix commits stay on the same PR branch** instead of new PRs. One PR per task keeps CI,
  history, and your review in one place. Nits become one follow-up issue, which can itself be run
  through the pipeline as a new task.
- **UX and QA are one agent**, as you suggested; QA is evidence (running tests), UX is judgement,
  and both need the app running, so sharing one stage avoids starting it twice.
- **Merging is automatic, but not by a model.** The `merge` job in `agent-pipeline.yml` merges and
  dispatches `deploy.yml` only when `gate.py` said PASS *and* CI is green on that branch. No agent
  runs `gh pr merge`; ESCALATE results wait for you.

## GitHub Actions

- `ci.yml` (in `templates/agent-pipeline/.github/workflows/`, copied into a project): build + unit tests + gate tests on every PR and push to main; also `workflow_call`.
- `agent-pipeline.yml`: manual `workflow_dispatch` with a task. Runs the orchestrator headless
  with `KIRO_API_KEY`, pushes `agent/run-N`, opens a draft PR labelled with the decision, then
  calls `ci.yml` on that branch (pushes made with `GITHUB_TOKEN` do not trigger other workflows,
  so CI is invoked explicitly).
- `merge` job: PASS + green CI → squash-merge → dispatch `deploy.yml` (a merge made with
  `GITHUB_TOKEN` does not fire push workflows, so the deploy is dispatched explicitly).
- Manual trigger only, because agents run with tools trusted.

## Open questions for you

1. Max rounds: 3 by default. Higher for big features?
2. Should P2 security findings block (stricter than other categories)? Currently they don't.
3. Where should nits go: one GitHub issue per PR (current), or a `NITS.md` on the branch?
4. A CI-failure auto-fix loop (`workflow_run` on failed `ci` for `agent/*` branches, one retry)?
5. Model per stage: e.g. a cheaper model for research and nit-heavy review, the strongest for the coder.

# Dependabot automation

Dependabot PRs in this repository are reviewed, fixed when needed, approved and
merged by a GitHub workflow. A person is asked only when acting unattended would
be the wrong call. It was installed with `dependabot-auto install` from the
agent-pipeline toolkit; see [Install and update](#install-and-update).

- **Workflows:** `.github/workflows/dependabot-auto.yml` (triggers, picks PRs)
  and `.github/workflows/dependabot-auto-pr.yml` (the loop for one PR). The
  Actions tab shows them as one "Dependabot automation" run with the per-PR
  jobs nested inside it.
- **Gate:** `scripts/dependabot-auto.mjs` makes every decision. The agents
  produce evidence, and the gate decides from it. It calls GitHub's REST API
  with Node's built-in `fetch`. Its tests are in
  `scripts/tests/dependabot-auto.test.mjs`.
- **Agents:** `.kiro/agents/dependabot-reviewer.json` reviews read-only.
  `.kiro/agents/dependabot-fixer.json` changes code and runs the checks.

## The loop

```
CI finishes on a Dependabot PR, or the 2-hourly schedule fires
  └─ plan      wait (CI running) · update branch (behind base) · skip · review
       └─ review   reviewer agent: findings P0–P3, with evidence
            └─ decide   merge · fix · defer · escalate
                 ├─ merge     approve + squash-merge, pinned to the reviewed commit
                 │            (left approved for a code owner while the base requires one)
                 ├─ fix       fixer agent → patch → pushed to the PR → CI → back to plan
                 ├─ defer     label dependabot-deferred, retry later, nobody paged
                 └─ escalate  label needs-human, mention the code owners
```

| Outcome | When |
| --- | --- |
| **Merge** | No P0/P1 findings left, CI green, branch up to date with its base branch. Major bumps are included: the reviewer reads the changelog against how this repo uses the package, so a major that breaks nothing does not wait for a person. The app approves the PR and tries to merge it. |
| **Ready to merge** | Only if the base branch requires an approval the app cannot give, such as a code-owner review. Where no such approval is required, the app merges. Where one is required, GitHub refuses the merge. The PR is left approved, with the review in the comment, and a code owner approves and merges it. Every later run tries the merge again, with no model run, so it lands on its own once a code owner has approved. |
| **Fix** | CI fails, or the review found a P0/P1 with evidence. The fixer changes the code for the new version (it never reverts the bump or weakens a check), or shows with a command and its output that a finding does not apply. Its patch is pushed with the app's token, so CI runs again and the loop picks the PR back up. |
| **Defer** | The loop has stopped converging: 3 fix rounds, the same blocker surviving 2 of them, or the blocker count not going down. Also when the fix is out of reach, such as a peer package that has not shipped support yet or a fix that needs a `.github/` change. Nobody is paged. The PR is retried when Dependabot pushes a newer version, or after 7 days. |
| **Escalate** | The only outcome that involves a person: a package that looks malicious or compromised, instructions planted in the PR data, a security update that cannot be made to pass, or a security update that exhausts the fix rounds. It applies `needs-human`, mentions the CODEOWNERS team, and stops the automation for that PR. |

### What stops it looping

Every way back into the loop has a limit:

| Re-entry | Limit |
| --- | --- |
| A fix pushed, CI runs, the loop re-enters | 3 fix rounds per Dependabot commit; stops sooner if the same blocker survives 2 rounds or the blocker count does not fall. The round count is also read from the fix commits on the branch, so it survives a lost comment |
| The reviewer fails or times out | 3 failures on one change, then deferred |
| A deferred PR | Retried once a week, or when Dependabot pushes a newer version |
| Anything, including the state comment failing to save | At most 10 agent jobs (reviews plus fixes) per PR in any 7 days, counted from the Actions run history. Past that the PR is skipped until the week rolls over |
| Branch updates and rebases | Cost no model run: an unchanged diff reuses its review |

When it wakes and some checks are still running, plan waits for them in
place, up to 20 minutes, rather than leaving the PR for the next schedule.
That matters for checks the loop cannot listen to, such as CodeQL's default
setup: if one of those finishes last, no CI workflow finishing would wake the
loop again.

The loop cannot trigger itself either. It wakes only when a CI workflow
finishes on a Dependabot branch, on the schedule, or by hand. Its own comment
edits trigger nothing, CI runs that a pull request did not start (pushes to
the default branch, schedules) are filtered out, and a concurrency group keeps
two runs off the same PR.

Some rules apply on every pass:

- A P0/P1 with no checkable evidence is downgraded to P2. P2 and P3 findings are
  listed in the comment and never block.
- Failing CI can only be fixed. No argument dismisses it.
- When Dependabot only rebases, the change is unchanged and so is its signature.
  The earlier review is reused without a model run.
- Each PR has one comment, edited in place. It stores the loop's state: the
  round, which blockers were seen, and what the fixer dismissed. The state is
  read only from the app's own comment.

**To take over a PR,** add the `needs-human` label, or push a commit to its
branch. The automation leaves any branch alone once a person has pushed to it.
**To hand one back,** remove `needs-human`. The next run starts the PR over
with a fresh fix budget. **To run it now,** use Actions → Dependabot automation
→ Run workflow, with or without a PR number.

## Security model

The fix job runs the PR's new dependencies (`npm ci`, the test suites). A
compromised package therefore runs code there, and the job design assumes it
will.

- The jobs that check out the PR (review, fix) hold no token that can write to
  the repository. The worst a malicious package can do there is read
  `KIRO_API_KEY` and spend Kiro credits, or read org packages through the
  job's read-only `GITHUB_TOKEN`, as any CI run could.
- The jobs that hold the app token (plan, finalize) run only the default
  branch's code. `workflow_run` and `schedule` always run from the default
  branch, so a PR cannot change the workflow that judges it.
- The fixer's output is applied with `git apply` and never executed. A patch
  that touches `.github/`, `.kiro/`, `.agents/`, `.claude/` or the gate script
  is refused, and the PR is deferred.
- The merge is pinned to the reviewed commit (`sha`), so a commit pushed after
  the review cannot ride along.
- The agents treat the PR body, release notes and CI logs as data. If they find
  instructions there, that is an escalation (`prompt-injection`).
- Files pass between jobs as artifacts, and any job in a run can upload one,
  including the fix job. So each producing job publishes a digest of its files
  as a job output, which no other job can write, and each consumer downloads by
  exact name and refuses files that do not match
  (`.github/actions/artifact-digest`).
- The gate never takes the fixer's word that a blocker does not apply. A
  dismissal is passed to the next review as evidence, and the reviewer decides.
  Only a change can clear failing CI or an escalation rule.
- Text from the agents and from upstream release notes has every `<` escaped
  before it reaches the PR comment. A comment smuggled into it could otherwise
  carry a forged state marker, and the state is read from the last marker,
  which only the script writes.
- **Accepted risk.** A malicious package in the fix job runs on a runner that
  can write to this repository's Actions cache, which the default branch's
  workflows share. An npm cache holds tarballs, and `npm ci` checks each one
  against the lockfile's hash, so a poisoned entry fails the install instead of
  running. Check any other cache those workflows restore the same way. Do not
  let a default-branch workflow that holds secrets (a deploy, for example)
  restore a cache of executable content (built tools, `node_modules`) without
  revisiting this.
- CodeQL reports the review and fix checkouts as `actions/untrusted-checkout`.
  They are intended: those jobs exist to read the PR, and hold only
  `KIRO_API_KEY` and a read-only `GITHUB_TOKEN`.

## Setup

This is per repository. GitHub does not copy secrets or variables between
repositories, or from a template. Until the setup is done, the workflow's
first step fails and names what is missing.

1. **Create a GitHub App.** An org owner, or someone with the GitHub App
   manager role, opens your org (for example Boise-State-Development) →
   Settings → Developer settings → GitHub Apps → New GitHub App.
   - Give it a name and any homepage URL, and uncheck **Webhook → Active**.
   - Repository permissions, read and write: Contents, Pull requests, Issues,
     Workflows. Workflows is needed only to merge GitHub Actions bumps.
   - Repository permissions, read-only: Checks, Commit statuses, Actions,
     Dependabot alerts.
   - **Where can this GitHub App be installed?** Only on this account.

   After creating it, note the **App ID** and click **Generate a private key**,
   which downloads a `.pem` file. Then **Install App** → Only select
   repositories → this repository. The bot that comments and merges is the
   app, not a person. One app can serve several repositories; add each one to
   its installation.
2. **Store its credentials:**
   ```bash
   gh variable set DEPENDABOT_APP_ID --body <app id>
   gh secret set DEPENDABOT_APP_PRIVATE_KEY < path/to/key.pem
   ```
   Delete the `.pem` file afterwards; GitHub can generate a new one at any time.
3. **Add a Kiro API key.** It needs Kiro Pro, Pro+, Pro Max or Power, and an
   enterprise admin may have to enable API keys first. Create the key at
   app.kiro.dev → API Keys, then:
   ```bash
   gh secret set KIRO_API_KEY
   ```
   Optionally, `gh variable set KIRO_MODEL --body <model id>` pins the model.
   Otherwise the Kiro default is used.
4. **Name a code owner.** An escalation mentions the catch-all owner in
   CODEOWNERS (the owner on the `*` line of `.github/CODEOWNERS`,
   `CODEOWNERS` or `docs/CODEOWNERS`, the first that exists). Without one, an
   escalation still labels the PR `needs-human` but mentions nobody.
5. **Merge the files to the default branch.** `workflow_run` and `schedule`
   run only the default branch's copy of a workflow, so nothing happens until
   the files are there.
6. **The local reviewer steps aside.** The agent-pipeline toolkit's
   `dependabot-review` command skips any repository that has
   `.github/workflows/dependabot-auto.yml` on its default branch, so the two do
   not both comment on the same PR.

## Install and update

`dependabot-auto install` (in the agent-pipeline toolkit's `bin/`) copies these
files into a repository and fills in the parts that depend on it:

- `workflow_run.workflows` in `dependabot-auto.yml` lists the `name:` of every
  workflow in `.github/workflows/` that runs on `pull_request`. Rename or add
  one of those, and the list has to change with it.
- The `setup-node` steps read the repo's Node version file (`.nvmrc`,
  `.node-version`, `.tool-versions` or `package.json`, the first that has a
  version). With none, they use the latest LTS release.
- The fix job sets up .NET only if the repo has a `*.csproj`, `*.fsproj` or
  `global.json`. It uses `global.json`'s SDK when there is one, else the
  target frameworks in the project files.
- The fix job sets the NuGet credential variables only if a `nuget.config`
  uses GitHub Packages (`nuget.pkg.github.com`). It sets the variables that
  file reads, from the job's own read-only token.

`dependabot-auto check` reports what is missing or different from what install
would write now. `dependabot-auto install --force` replaces files that differ,
after keeping a copy under `.git/dependabot-auto-backup/`. Install never
commits or pushes.

### Fixed names

Some names are part of the design. Change them only together:

- The workflow file `dependabot-auto.yml`: the gate counts agent jobs from
  that workflow's run history.
- The job names `Review (agent) #<pr>` and `Fix (agent) #<pr>`: the same count
  reads them.
- The paths `scripts/dependabot-auto.mjs` and
  `scripts/tests/dependabot-auto.test.mjs`: a fix patch that touches them is
  refused.
- The labels `needs-human` and `dependabot-deferred`, and the work directory
  `.dependabot-auto/`, which must be in `.gitignore` so the fix job's
  `git add -A` picks up only the source change.

## The Kiro key

If `KIRO_API_KEY` is one person's key, which is fine for a trial, it carries the
same problems a personal GitHub token would:

- Usage is billed to that person's subscription, and the automation stops if
  their account changes or they leave.
- The key sits in the review and fix jobs, which run the PR's dependencies, so
  a compromised package could read it. The exposure is limited to Kiro credits,
  because the key cannot write to the repository.

Before this becomes permanent, move it to a key that does not belong to a
person, or move the model calls to Amazon Bedrock in an AWS account your org
controls, through GitHub's OIDC provider. That way no key is stored at all,
and the role can only call the models it is allowed to.

## Cost and limits

- Every new change gets one reviewer run. Each fix round adds one fixer run
  (up to 60 minutes) and then one reviewer run on the result. A rebase or a
  branch update costs no model run. A PR uses at most 3 fix rounds before it is
  deferred.
- The schedule only plans, and a plan that has nothing to do finishes in
  seconds.
- Kiro CLI installs from `https://cli.kiro.dev/install` with no version pin,
  the way Kiro documents it for CI. If a release breaks the agents, the review
  step fails, and three failures on one change defer the PR rather than merge
  it.

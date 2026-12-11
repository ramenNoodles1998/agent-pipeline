/**
 * dependabot-auto.mjs — the gate that decides what the Dependabot loop does.
 *
 * Everything that talks to GitHub is out of scope, apart from the mapping of
 * REST responses into the shapes the gate reads; these pin down the pure
 * decisions, because they are what stands between a Dependabot PR and main:
 * when it merges, when it loops, when it stops, and when a person is paged.
 */
import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  DEPENDABOT,
  LABEL_HUMAN,
  MAX_AGENT_RUNS_PER_WEEK,
  MAX_ROUNDS,
  changeSignature,
  checkBucket,
  ciSummary,
  clean,
  commitAuthors,
  countAgentRuns,
  decide,
  decodeState,
  encodeState,
  findOwnComment,
  fingerprint,
  forbiddenPaths,
  freshState,
  parseBumps,
  plan,
  prShape,
  rank,
  readFix,
  render,
  updateType,
  validateFindings,
} from '../dependabot-auto.mjs';

// The gate sits one directory up, in scripts/, both in a repo it is installed
// in and in the agent-pipeline template it is installed from.
const scriptsDir = dirname(dirname(fileURLToPath(import.meta.url)));

/** Run the gate's CLI and capture its outcome. */
function runInRepo(name, args = []) {
  const result = spawnSync(process.execPath, [join(scriptsDir, name), ...args], {
    cwd: dirname(scriptsDir),
    encoding: 'utf8',
  });
  return { code: result.status, stdout: result.stdout ?? '', stderr: result.stderr ?? '' };
}

const BOT = 'example-deps[bot]';
const NOW = Date.parse('2027-01-10T12:00:00Z');

function facts(overrides = {}) {
  return {
    repo: 'example-org/example-repo',
    number: 56,
    title: 'Bump the frontend group in /frontend with 2 updates',
    state: 'OPEN',
    isDraft: false,
    author: DEPENDABOT,
    headRef: 'dependabot/npm_and_yarn/frontend/x',
    headSha: 'a'.repeat(40),
    baseRef: 'main',
    mergeable: 'MERGEABLE',
    labels: [],
    behindBy: 0,
    ci: ciSummary([{ name: 'Lint, test, build', bucket: 'pass' }]),
    bumps: [{ name: 'vitest', from: '4.1.0', to: '4.2.0', type: 'minor' }],
    security: false,
    commits: { lastDependabotSha: 'd1', botCommits: 0, humanCommits: 0 },
    changeSig: 'sig-1',
    agentRuns: 0,
    ...overrides,
  };
}

const finding = (overrides = {}) => ({
  category: 'functionality',
  severity: 'P1',
  file: 'frontend/package.json',
  rule: 'breaking-api-removed',
  title: 'X was removed',
  evidence: 'CHANGELOG: "removed X"; frontend/src/a.ts:3 uses X',
  on_changed_lines: true,
  ...overrides,
});

describe('updateType', () => {
  for (const [from, to, type] of [
    ['1.2.3', '1.2.4', 'patch'],
    ['1.2.3', '1.3.0', 'minor'],
    ['1.2.3', '2.0.0', 'major'],
    ['0.3.1', '0.4.0', 'major'],
    ['2.0.0', '1.9.0', 'downgrade'],
    ['v6', 'v7', 'major'],
    ['latest', 'next', 'other'],
  ]) {
    it(`${from} -> ${to} is ${type}`, () => assert.equal(updateType(from, to), type));
  }
});

describe('parseBumps', () => {
  it('reads a group table and ignores release notes below it', () => {
    const body = [
      'Bumps the frontend group with 2 updates:',
      '',
      '| Package | From | To |',
      '| --- | --- | --- |',
      '| [vitest](https://x) | `4.1.0` | `4.2.0` |',
      '| [jsdom](https://y) | `30.1.3` | `31.0.1` |',
      '',
      '<details>',
      'Bumps [other](x) from 1.0.0 to 9.0.0.',
    ].join('\n');
    assert.deepEqual(
      parseBumps('', body).map((b) => [b.name, b.type]),
      [
        ['vitest', 'minor'],
        ['jsdom', 'major'],
      ],
    );
  });

  it('falls back to the title for a single bump', () => {
    assert.deepEqual(parseBumps('Bump minimatch from 11.0.8 to 11.0.10 in /frontend', ''), [
      { name: 'minimatch', from: '11.0.8', to: '11.0.10', type: 'patch' },
    ]);
  });
});

describe('ciSummary', () => {
  it('fails over pending, pending over pass, none when empty', () => {
    assert.equal(ciSummary([{ bucket: 'pass' }, { bucket: 'pending' }, { bucket: 'fail', name: 'x' }]).state, 'fail');
    assert.equal(ciSummary([{ bucket: 'pass' }, { bucket: 'pending' }]).state, 'pending');
    assert.equal(ciSummary([{ bucket: 'pass' }, { bucket: 'skipping' }]).state, 'pass');
    assert.equal(ciSummary([]).state, 'none');
  });
});

describe('changeSignature', () => {
  it('ignores context and hunk positions, so a rebase keeps the review', () => {
    const a = 'diff --git a/p b/p\nindex 1..2\n@@ -1,3 +1,3 @@\n ctx\n-old\n+new\n';
    const b = 'diff --git a/p b/p\nindex 7..8\n@@ -40,3 +40,3 @@\n other\n-old\n+new\n';
    assert.equal(changeSignature(a), changeSignature(b));
    assert.notEqual(changeSignature(a), changeSignature(a.replace('+new', '+newer')));
    assert.equal(changeSignature(''), null);
  });
});

describe('forbiddenPaths', () => {
  it('refuses a patch touching workflows, agents or the gate itself', () => {
    const patch = [
      'diff --git a/frontend/src/a.ts b/frontend/src/a.ts',
      'diff --git a/.github/workflows/ci.yml b/.github/workflows/ci.yml',
      'diff --git a/.kiro/agents/dependabot-fixer.json b/.kiro/agents/dependabot-fixer.json',
      'diff --git a/scripts/dependabot-auto.mjs b/scripts/dependabot-auto.mjs',
      'diff --git a/scripts/sync-version.mjs b/scripts/sync-version.mjs',
    ].join('\n');
    assert.deepEqual(forbiddenPaths(patch), [
      '.github/workflows/ci.yml',
      '.kiro/agents/dependabot-fixer.json',
      'scripts/dependabot-auto.mjs',
    ]);
  });

  it('catches a rename into a forbidden path', () => {
    assert.deepEqual(forbiddenPaths('diff --git a/x.yml b/.github/workflows/x.yml'), ['.github/workflows/x.yml']);
  });
});

describe('commitAuthors', () => {
  it('separates Dependabot, the bot and people, ignoring merge commits', () => {
    const commits = [
      { sha: 'd1', author: { login: DEPENDABOT }, parents: [{}] },
      { sha: 'b1', author: { login: BOT }, parents: [{}] },
      { sha: 'm1', author: { login: 'someone' }, parents: [{}, {}] },
    ];
    assert.deepEqual(commitAuthors(commits, BOT), { lastDependabotSha: 'd1', botCommits: 1, botMerges: 0, humanCommits: 0 });
    const withPerson = [...commits, { sha: 'h', author: { login: 'someone' }, parents: [{}] }];
    assert.equal(commitAuthors(withPerson, BOT).humanCommits, 1);
  });

  it('counts only the fix commits on top of Dependabot’s latest push', () => {
    const commits = [
      { sha: 'd1', author: { login: DEPENDABOT }, parents: [{}] },
      { sha: 'b1', author: { login: BOT }, parents: [{}] },
      { sha: 'd2', author: { login: DEPENDABOT }, parents: [{}] },
      { sha: 'b2', author: { login: BOT }, parents: [{}] },
      { sha: 'b3', author: { login: BOT }, parents: [{}] },
    ];
    assert.deepEqual(commitAuthors(commits, BOT), { lastDependabotSha: 'd2', botCommits: 2, botMerges: 0, humanCommits: 0 });
  });

  it('counts the bot’s branch-update merges, which stop Dependabot rebasing', () => {
    const commits = [
      { sha: 'd1', author: { login: DEPENDABOT }, parents: [{}] },
      { sha: 'm1', author: { login: BOT }, parents: [{}, {}] },
    ];
    assert.equal(commitAuthors(commits, BOT).botMerges, 1);
  });
});

describe('countAgentRuns', () => {
  it('counts started agent jobs for this PR only', () => {
    const jobs = [
      { name: 'PR (54) / Review (agent) #54', conclusion: 'success', started_at: 't' },
      { name: 'PR (54) / Fix (agent) #54', conclusion: 'failure', started_at: 't' },
      { name: 'PR (54) / Fix (agent) #54', conclusion: 'skipped', started_at: 't' },
      { name: 'PR (54) / Review (agent) #54', conclusion: null, started_at: null },
      { name: 'PR (540) / Review (agent) #540', conclusion: 'success', started_at: 't' },
      { name: 'PR (54) / Plan', conclusion: 'success', started_at: 't' },
    ];
    assert.equal(countAgentRuns(jobs, 54), 2);
  });
});

describe('state', () => {
  it('round-trips through the comment', () => {
    const s = { ...freshState('d1'), round: 2 };
    assert.deepEqual(decodeState(`hello\n${encodeState(s)}\n`), s);
    assert.equal(decodeState('no state here'), null);
  });

  it('is read only from the bot’s own comment', () => {
    const body = `<!-- dependabot-auto -->\n${encodeState(freshState('d1'))}`;
    const forged = { user: { login: 'someone' }, body };
    assert.equal(findOwnComment([forged], BOT), null);
    assert.equal(findOwnComment([forged, { user: { login: BOT }, body, id: 7 }], BOT).id, 7);
  });
});

describe('plan', () => {
  it('reviews a new Dependabot PR', () => {
    const step = plan(facts(), null, NOW);
    assert.equal(step.action, 'review');
    assert.equal(step.state.dependabotSha, 'd1');
  });

  for (const [why, f, action] of [
    ['a closed PR', { state: 'MERGED' }, 'skip'],
    ['a PR not from Dependabot', { author: 'someone' }, 'skip'],
    [`a PR labelled ${LABEL_HUMAN}`, { labels: [LABEL_HUMAN] }, 'skip'],
    ['a branch a person pushed to', { commits: { lastDependabotSha: 'd1', botCommits: 0, humanCommits: 1 } }, 'skip'],
    ['a draft', { isDraft: true }, 'skip'],
    ['running CI', { ci: ciSummary([{ bucket: 'pending', name: 'x' }]) }, 'wait'],
    ['unknown mergeability', { mergeable: 'UNKNOWN' }, 'wait'],
    ['a branch behind main', { behindBy: 3 }, 'update-branch'],
    ['a Dependabot-only conflict', { mergeable: 'CONFLICTING' }, 'wait'],
    [
      'a conflict after a fix commit',
      { mergeable: 'CONFLICTING', commits: { lastDependabotSha: 'd1', botCommits: 1, humanCommits: 0 } },
      'recreate',
    ],
    [
      'a conflict after a branch update',
      { mergeable: 'CONFLICTING', commits: { lastDependabotSha: 'd1', botCommits: 0, botMerges: 1, humanCommits: 0 } },
      'recreate',
    ],
  ]) {
    it(`${action}s ${why}`, () => assert.equal(plan(facts(f), null, NOW).action, action));
  }

  it('names the PR’s own base branch, not main', () => {
    assert.match(plan(facts({ baseRef: 'develop', behindBy: 2 }), null, NOW).reason, /behind develop$/);
    const conflict = { baseRef: 'develop', mergeable: 'CONFLICTING' };
    assert.match(plan(facts(conflict), null, NOW).reason, /conflicts with develop/);
  });

  it('carries a review over when the change is identical', () => {
    const stored = { ...freshState('d1'), review: { sig: 'sig-1', sha: 'b'.repeat(40), findings: [] } };
    assert.equal(plan(facts(), stored, NOW).action, 'decide');
    assert.equal(plan(facts({ changeSig: 'sig-2' }), stored, NOW).action, 'review');
  });

  it('starts the loop again when Dependabot pushes a newer version', () => {
    const stored = { ...freshState('d0'), round: 3, outcome: 'defer', outcomeAt: new Date(NOW).toISOString() };
    const step = plan(facts(), stored, NOW);
    assert.equal(step.action, 'review');
    assert.equal(step.state.round, 0);
  });

  it('leaves a deferred PR alone for a week, then retries it with a fresh budget', () => {
    const outcomeAt = new Date(NOW - 86_400_000).toISOString();
    const stored = { ...freshState('d1'), round: 3, outcome: 'defer', reason: 'x', outcomeAt };
    assert.equal(plan(facts(), stored, NOW).action, 'skip');
    const later = plan(facts(), stored, NOW + 7 * 86_400_000);
    assert.equal(later.action, 'review');
    assert.equal(later.state.round, 0);
  });

  it('resumes an escalated PR once a person removes the label', () => {
    const stored = { ...freshState('d1'), round: 2, outcome: 'escalate', outcomeAt: new Date(NOW).toISOString() };
    assert.equal(plan(facts({ labels: [LABEL_HUMAN] }), stored, NOW).action, 'skip');
    const step = plan(facts(), stored, NOW);
    assert.equal(step.action, 'review');
    assert.equal(step.state.round, 0);
  });

  it('stops spending once the weekly agent budget is used, whatever the comment says', () => {
    const step = plan(facts({ agentRuns: MAX_AGENT_RUNS_PER_WEEK }), null, NOW);
    assert.equal(step.action, 'skip');
    assert.match(step.reason, /agent budget spent/);
  });

  it('takes the round from pushed fix commits when the comment lost count', () => {
    const f = facts({ commits: { lastDependabotSha: 'd1', botCommits: MAX_ROUNDS, humanCommits: 0 } });
    const step = plan(f, null, NOW);
    assert.equal(step.state.round, MAX_ROUNDS);
    assert.equal(decide(f, step.state, [finding()]).outcome, 'defer');
  });

  it('defers a change the reviewer keeps failing on', () => {
    assert.equal(plan(facts(), { ...freshState('d1'), reviewErrors: 3 }, NOW).action, 'defer');
  });
});

describe('decide', () => {
  const state = () => freshState('d1');

  it('merges a clean PR, majors included', () => {
    const f = facts({ bumps: [{ name: 'jsdom', from: '30.1.3', to: '31.0.1', type: 'major' }] });
    assert.equal(decide(f, state(), []).outcome, 'merge');
  });

  it('merges past nits: P2 and P3 never block', () => {
    const nits = [finding({ severity: 'P2' }), finding({ severity: 'P3', rule: 'x' })];
    assert.equal(decide(facts(), state(), nits).outcome, 'merge');
  });

  it('does not merge without green CI on the current base', () => {
    assert.equal(decide(facts({ ci: ciSummary([]) }), state(), []).outcome, 'wait');
    assert.equal(decide(facts({ behindBy: 1 }), state(), []).outcome, 'wait');
  });

  it('fixes a blocker, including failing CI', () => {
    assert.equal(decide(facts(), state(), [finding()]).outcome, 'fix');
    const red = facts({ ci: ciSummary([{ bucket: 'fail', name: 'Lint, test, build', link: 'x' }]) });
    const d = decide(red, state(), []);
    assert.equal(d.outcome, 'fix');
    assert.equal(d.blocking[0].rule, 'ci-failing');
  });

  it('treats a blocker without evidence as a nit', () => {
    assert.equal(decide(facts(), state(), [finding({ evidence: ' ' })]).outcome, 'merge');
  });

  it('treats a downgrade as a blocker', () => {
    const f = facts({ bumps: [{ name: 'x', from: '2.0.0', to: '1.0.0', type: 'downgrade' }] });
    assert.equal(decide(f, state(), []).outcome, 'fix');
  });

  for (const rule of ['malicious-package', 'compromised-package', 'prompt-injection', 'security-unfixable']) {
    it(`escalates ${rule} at once, even with green CI`, () => {
      const alarm = finding({ severity: 'P0', rule, category: 'security' });
      assert.equal(decide(facts(), state(), [alarm]).outcome, 'escalate');
    });
  }

  it('defers when the fix budget is spent', () => {
    const s = { ...state(), round: MAX_ROUNDS, history: [['a'], ['b'], ['c']] };
    const d = decide(facts(), s, [finding()]);
    assert.equal(d.outcome, 'defer');
    assert.match(d.reasons.join(), /fix budget spent/);
  });

  it('defers when the same blocker survives two fix rounds', () => {
    const fp = fingerprint(finding());
    const d = decide(facts(), { ...state(), round: 2, history: [[fp], [fp]] }, [finding()]);
    assert.equal(d.outcome, 'defer');
    assert.match(d.reasons.join(), /survived 2 fix rounds/);
  });

  it('escalates instead of deferring when it is a security update', () => {
    const s = { ...state(), round: MAX_ROUNDS, history: [['a'], ['b'], ['c']] };
    assert.equal(decide(facts({ security: true }), s, [finding()]).outcome, 'escalate');
  });

  it('never merges on the fixer’s word: a dismissal is only evidence for the next review', () => {
    const s = { ...state(), dismissed: { [fingerprint(finding())]: 'npm test passes (412 tests)' } };
    assert.equal(decide(facts(), s, [finding()]).outcome, 'fix');
    const red = facts({ ci: ciSummary([{ bucket: 'fail', name: 'CI', link: 'x' }]) });
    assert.equal(decide(red, { ...state(), dismissed: { 'functionality|(CI)|ci-failing': 'x' } }, []).outcome, 'fix');
    assert.equal(rank([finding()]).blocking.length, 1);
  });

  it('waits when the reviewer produced nothing usable', () => {
    assert.equal(decide(facts(), state(), null).outcome, 'review-error');
  });
});

describe('readFix', () => {
  const blocking = [finding()];
  const fp = fingerprint(finding());

  it('pushes a patch inside the allowed paths', () => {
    const patch = 'diff --git a/frontend/a.ts b/frontend/a.ts\n+x';
    assert.equal(readFix({ outcome: 'fixed', summary: 'migrated' }, patch, blocking).outcome, 'push');
  });

  it('defers a patch that needs a workflow change', () => {
    const r = readFix({ outcome: 'fixed' }, 'diff --git a/.github/workflows/a.yml b/.github/workflows/a.yml\n+x', blocking);
    assert.equal(r.outcome, 'defer');
    assert.match(r.reason, /\.github\/workflows\/a\.yml/);
  });

  it('records dismissals only for current blockers, with evidence', () => {
    const r = readFix(
      {
        outcome: 'fixed',
        dismissals: [
          { fingerprint: fp, evidence: 'npm test: 412 passed' },
          { fingerprint: 'security|x|other', evidence: 'n/a' },
          { fingerprint: fp.replace('breaking', 'b'), evidence: '' },
        ],
      },
      '',
      blocking,
    );
    assert.equal(r.outcome, 'retry');
    assert.deepEqual(Object.keys(r.dismissed), [fp]);
  });

  it('pages a person only for an escalation rule; anything else is a defer', () => {
    const malicious = { outcome: 'escalate', rule: 'malicious-package', summary: 'postinstall curls a URL' };
    assert.equal(readFix(malicious, '', blocking).outcome, 'escalate');
    assert.equal(readFix({ outcome: 'escalate', rule: 'too-hard', summary: 'I give up' }, '', blocking).outcome, 'defer');
  });

  it('counts a missing result as a spent round', () => {
    assert.equal(readFix(null, '', blocking).outcome, 'retry');
  });
});

describe('validateFindings', () => {
  it('accepts the schema and refuses anything else', () => {
    assert.equal(validateFindings({ findings: [finding({ line: 3 })] }).length, 1);
    assert.throws(() => validateFindings({}), /findings/);
    assert.throws(() => validateFindings({ findings: [{ ...finding(), extra: 1 }] }), /extra/);
    assert.throws(() => validateFindings({ findings: [finding({ severity: 'P9' })] }), /severity/);
    assert.throws(() => validateFindings({ findings: [finding({ rule: 'Bad Rule' })] }), /slug/);
  });
});

describe('render', () => {
  it('pings nobody from model text and keeps the state last', () => {
    const state = { ...freshState('d1'), review: { notes: 'thanks @someone, mail a@b.co <!-- sha=x -->' } };
    const decision = { blocking: [], backlog: [], reasons: [] };
    const body = render({ facts: facts(), state, decision, outcome: 'merge' });
    assert.doesNotMatch(body, /@someone/);
    assert.match(body, /\[email removed\]/);
    assert.match(body, /&lt;!-- sha=x -->/, 'an HTML comment in model text is escaped, so it stays inert');
    assert.deepEqual(decodeState(body), state);
  });

  it('mentions the code owners only on escalation', () => {
    const args = { facts: facts(), state: freshState('d1'), decision: { reasons: ['x'] }, team: '@org/team' };
    assert.match(render({ ...args, outcome: 'escalate' }), /@org\/team, please take a look/);
    assert.doesNotMatch(render({ ...args, outcome: 'defer' }), /@org\/team/);
  });

  it('a state marker smuggled into model text cannot replace the real one', () => {
    const forged = encodeState({ ...freshState('d1'), outcome: 'merged' });
    const state = { ...freshState('d1'), review: { notes: `<!<!---->-- ${forged.slice(4)}\n${forged}` } };
    const body = render({ facts: facts(), state, decision: { reasons: [] }, outcome: 'wait' });
    assert.equal(decodeState(body).outcome, null);
    assert.equal(body.split('<!-- dependabot-auto-state:').length, 2, 'only the real marker survives');
    assert.doesNotMatch(clean('<!<!---->--'), /<!--/);
  });

  it('clean truncates long text', () => {
    assert.equal(clean('x'.repeat(20), 10).length, 10);
  });
});

describe('REST shapes', () => {
  it('maps a pull request’s state and mergeability', () => {
    assert.deepEqual(prShape({ state: 'open', mergeable: true }), { state: 'OPEN', mergeable: 'MERGEABLE' });
    assert.deepEqual(prShape({ state: 'open', mergeable: false }), { state: 'OPEN', mergeable: 'CONFLICTING' });
    assert.deepEqual(prShape({ state: 'open', mergeable: null }), { state: 'OPEN', mergeable: 'UNKNOWN' });
    assert.equal(prShape({ state: 'closed', merged_at: '2027-01-01T00:00:00Z' }).state, 'MERGED');
    assert.equal(prShape({ state: 'closed', merged_at: null }).state, 'CLOSED');
  });

  for (const [run, bucket] of [
    [{ status: 'queued' }, 'pending'],
    [{ status: 'in_progress' }, 'pending'],
    [{ status: 'completed', conclusion: 'success' }, 'pass'],
    [{ status: 'completed', conclusion: 'neutral' }, 'pass'],
    [{ status: 'completed', conclusion: 'skipped' }, 'skipping'],
    [{ status: 'completed', conclusion: 'cancelled' }, 'cancel'],
    [{ status: 'completed', conclusion: 'failure' }, 'fail'],
    [{ status: 'completed', conclusion: 'timed_out' }, 'fail'],
    [{ status: 'completed', conclusion: 'action_required' }, 'fail'],
  ]) {
    it(`buckets a check run ${run.status}/${run.conclusion ?? '-'} as ${bucket}`, () => {
      assert.equal(checkBucket({ name: 'x', html_url: 'u', ...run }).bucket, bucket);
    });
  }

  it('buckets commit statuses too, keeping the job link for the logs', () => {
    assert.deepEqual(checkBucket({ context: 'ci/x', state: 'error', target_url: 't' }), {
      name: 'ci/x',
      bucket: 'fail',
      link: 't',
    });
    assert.equal(checkBucket({ context: 'ci/x', state: 'pending' }).bucket, 'pending');
    const failed = { name: 'Lint', status: 'completed', conclusion: 'failure', html_url: 'https://github.com/o/r/actions/runs/1/job/2' };
    assert.match(checkBucket(failed).link, /\/job\/2$/);
  });
});

describe('CLI', () => {
  it('prints usage for --help', () => {
    const result = runInRepo('dependabot-auto.mjs', ['--help']);
    assert.equal(result.code, 0);
    assert.match(result.stdout, /Usage:/);
    assert.match(result.stdout, /Options:/);
  });

  it('rejects an unknown command, pointing at usage', () => {
    const result = runInRepo('dependabot-auto.mjs', ['merge-everything']);
    assert.equal(result.code, 1);
    assert.match(result.stderr, /Unknown command/);
    assert.match(result.stderr, /--help/);
  });

  it('requires --bot for plan, so state is never read from an unknown author', () => {
    const result = runInRepo('dependabot-auto.mjs', ['plan', '--repo', 'o/r', '--pr', '1', '--dir', '/tmp/x']);
    assert.equal(result.code, 1);
    assert.match(result.stderr, /--bot/);
  });
});

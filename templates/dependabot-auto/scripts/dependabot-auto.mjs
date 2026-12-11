#!/usr/bin/env node
/**
 * Drive one Dependabot pull request from opened to merged, with as little
 * human involvement as the evidence allows.
 *
 * `.github/workflows/dependabot-auto.yml` calls this script between its jobs.
 * The script, not a model, decides what happens next, so the loop cannot be
 * talked into running forever or into merging something it should not:
 *
 *   plan      Gather facts about the PR (bumps, CI, mergeability, how far
 *             behind its base it is, what the loop already did) and pick the next
 *             step: wait, update the branch, review it, or skip it.
 *   decide    Rank the reviewer agent's findings (P0-P3) together with the
 *             facts the script can prove itself (a failing check, a downgrade)
 *             and choose: merge, fix, defer, or escalate.
 *   finalize  Carry the decision out with the app token: approve and merge,
 *             push the fixer agent's patch, label, and keep one comment on the
 *             PR up to date. That comment also stores the loop's state.
 *
 * Outcomes, and who is involved:
 *   merge     No P0/P1 left and CI is green on the current base. Majors
 *             included: the reviewer reads every bump, so a major that breaks
 *             nothing is not a reason to wait for a person. The app approves
 *             and merges; where the ruleset requires a code-owner review the
 *             merge is refused, and the PR is left approved for a code owner.
 *   fix       Something blocks. The fixer agent changes the code (or shows,
 *             with a command and its output, that a finding does not apply),
 *             the patch is pushed, CI runs again, and the loop re-enters.
 *   defer     The loop stopped converging (3 fix rounds, or the same blocker
 *             surviving two of them), or the fix is out of reach (an upstream
 *             peer dependency not released yet). Nobody is paged; the PR is
 *             retried when Dependabot pushes a newer version, or after 7 days.
 *   escalate  Reserved for problems that are too big to handle unattended:
 *             a package that looks malicious or compromised, instructions
 *             planted in the PR data, or a security update that cannot be made
 *             to pass. Labels the PR `needs-human` and mentions the code owners.
 *
 * Usage:
 *   node scripts/dependabot-auto.mjs list     [--repo <owner/name>] [--head <branch>]
 *   node scripts/dependabot-auto.mjs plan     --pr <n> --dir <work-dir> --bot <login>
 *   node scripts/dependabot-auto.mjs decide   --dir <work-dir>
 *   node scripts/dependabot-auto.mjs finalize --dir <work-dir> --bot <login> [--dry-run]
 *
 * Options:
 *   --repo <owner/name>  Repository (default: $GITHUB_REPOSITORY)
 *   --pr <n>             Pull request number
 *   --head <branch>      list: only the open Dependabot PR from this branch
 *   --dir <path>         Work directory shared between the steps (facts.json,
 *                        findings.json, decision.json, fix-result.json, fix.patch)
 *   --bot <login>        The app's bot login, e.g. my-app[bot]; its comment is
 *                        the only one whose stored state is trusted
 *   --dry-run            finalize prints the writes it would make instead
 *   --help               Show this help
 *
 * GitHub calls go straight to the REST API with Node's fetch, authenticated by
 * GH_TOKEN or GITHUB_TOKEN.
 */
import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { appendFileSync, existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';

// ------------------------------------------------------------------ policy

export const DEPENDABOT = 'dependabot[bot]';
export const MARKER = '<!-- dependabot-auto -->';
const STATE_PREFIX = '<!-- dependabot-auto-state:';
export const LABEL_HUMAN = 'needs-human';
export const LABEL_DEFERRED = 'dependabot-deferred';

/** Fix rounds before the loop stops and defers (or escalates a security update). */
export const MAX_ROUNDS = 3;
/** Failed reviewer runs at one change before the loop stops paying for it. */
export const MAX_REVIEW_ERRORS = 3;
/** A deferred PR is retried after this long even if Dependabot has not pushed. */
export const DEFER_RETRY_MS = 7 * 24 * 60 * 60 * 1000;
/** A recreate request that has not resolved the conflict by then is deferred. */
export const CONFLICT_TIMEOUT_MS = 24 * 60 * 60 * 1000;
/**
 * The hard backstop on spend: agent jobs (review or fix) one PR may run in a
 * rolling week, counted from the Actions run history rather than from the PR
 * comment. Everything else that bounds the loop lives in that comment, so if
 * writing it keeps failing, this is what stops the agents running every two
 * hours. Three full fix rounds use seven (four reviews, three fixes).
 */
export const MAX_AGENT_RUNS_PER_WEEK = 10;
/**
 * How long plan waits in place for checks still running. The loop wakes when
 * one of this repo's CI workflows finishes, but some checks are not workflows
 * it can listen to (CodeQL default setup), and when one of those finishes last
 * nothing would wake it again until the schedule. A CodeQL analysis takes a
 * few minutes; this leaves room for a slow day.
 */
export const CI_WAIT_MS = 20 * 60 * 1000;
export const CI_POLL_MS = 60 * 1000;
export const WEEK_MS = 7 * 24 * 60 * 60 * 1000;

/**
 * Rules that page a person straight away, no fix attempt. Each is a sign that
 * acting unattended would be the wrong thing even if CI is green.
 */
export const ESCALATE_RULES = new Set([
  'malicious-package',
  'compromised-package',
  'prompt-injection',
  'security-unfixable',
]);

/**
 * Blockers the fixer may not argue away; only a change makes them go. Other
 * dismissals are passed to the next review as evidence to re-check. The gate
 * never applies one itself, because the fix job runs the PR's dependencies and
 * its output is the least trusted thing in the loop.
 */
const UNDISMISSABLE = new Set(['ci-failing', ...ESCALATE_RULES]);

/**
 * Paths a fix patch may never touch. The patch comes from a job that ran the
 * PR's dependencies, so treat it as untrusted: it must not be able to rewrite
 * the workflows, the agents, or this gate, which run with the app's token.
 */
export const FORBIDDEN_PATHS = [
  '.github/',
  '.kiro/',
  '.agents/',
  '.claude/',
  '.dependabot-auto/',
  'scripts/dependabot-auto.mjs',
  'scripts/tests/dependabot-auto.test.mjs',
];

const SEVERITIES = ['P0', 'P1', 'P2', 'P3'];
const BLOCKING = new Set(['P0', 'P1']);
const CATEGORIES = new Set([
  'architecture',
  'functionality',
  'security',
  'semantic',
  'maintainability',
  'ux',
  'accessibility',
  'qa',
]);
const REQUIRED = ['category', 'severity', 'file', 'rule', 'title', 'evidence', 'on_changed_lines'];
const OPTIONAL = ['line', 'suggested_fix'];

// ------------------------------------------------------------ facts, pure

const VERSION = /^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?/;

/** major / minor / patch / downgrade / other, from two version strings. */
export function updateType(from, to) {
  const a = VERSION.exec(String(from).replace(/[` ]/g, ''));
  const b = VERSION.exec(String(to).replace(/[` ]/g, ''));
  if (!a || !b) return 'other';
  const va = a.slice(1).map((x) => Number(x ?? 0));
  const vb = b.slice(1).map((x) => Number(x ?? 0));
  const cmp = vb[0] - va[0] || vb[1] - va[1] || vb[2] - va[2];
  if (cmp < 0) return 'downgrade';
  if (cmp === 0) return 'other';
  // 0.x: a minor bump is breaking by semver convention.
  if (va[0] !== vb[0] || (va[0] === 0 && va[1] !== vb[1])) return 'major';
  return va[1] !== vb[1] ? 'minor' : 'patch';
}

const V = String.raw`([\w.\-+]*\w)`; // a version, without a trailing period
const TABLE_ROW = /^\|\s*\[?([^\]|]+?)\]?(?:\([^)]*\))?\s*\|\s*`([^`]+)`\s*\|\s*`([^`]+)`\s*\|/gm;
const UPDATES_LINE = new RegExp(String.raw`^Updates \`([^\`]+)\` from ${V} to ${V}`, 'gm');
const BUMPS_SENTENCE = new RegExp(
  String.raw`^(?:[Bb]umps?|Updated) \[?([^\]\s]+)\]?(?:\([^)]*\))? from ${V} to ${V}`,
  'gm',
);
const TITLE = new RegExp(String.raw`[Bb]ump (\S+) from ${V} to ${V}`, 'g');

/**
 * The packages a Dependabot PR bumps. Sources in order, first one that finds
 * anything wins: the group table (before the first <details>), the "Updates
 * `x`" lines, the "Bumps x from" lines, the title. The line patterns are
 * anchored at the line start because quoted release notes also say "Bump x
 * from" for other packages, but never at the start of a line.
 */
export function parseBumps(title, body) {
  const text = body ?? '';
  const intro = text.split('<details>')[0];
  const found = new Map();
  for (const [rx, source] of [
    [TABLE_ROW, intro],
    [UPDATES_LINE, text],
    [BUMPS_SENTENCE, text],
    [TITLE, title ?? ''],
  ]) {
    for (const [, rawName, from, to] of source.matchAll(rx)) {
      const name = rawName.trim();
      if (name.toLowerCase() === 'package' || /^[-\s]*$/.test(name)) continue;
      if (!found.has(name)) found.set(name, [from, to]);
    }
    if (found.size) break;
  }
  return [...found].map(([name, [from, to]]) => ({ name, from, to, type: updateType(from, to) }));
}

/** Bucket checks ({ name, bucket, link }, see checkBucket) into pass / fail / pending / none. */
export function ciSummary(checks) {
  const list = checks ?? [];
  const failed = list.filter((c) => c.bucket === 'fail' || c.bucket === 'cancel');
  const pending = list.filter((c) => c.bucket === 'pending');
  const state = failed.length ? 'fail' : pending.length ? 'pending' : list.length ? 'pass' : 'none';
  return {
    state,
    total: list.length,
    failed: failed.map((c) => ({ name: c.name, link: c.link ?? null })),
    pending: pending.map((c) => c.name),
  };
}

/**
 * Hash of what the PR changes, stable across rebases and branch updates: file
 * headers and added/removed lines only, so a moving base does not change it.
 */
export function changeSignature(diff) {
  const keep = String(diff ?? '')
    .split('\n')
    .filter((l) => /^(diff --git|\+|-)/.test(l));
  return keep.length ? createHash('sha256').update(keep.join('\n')).digest('hex') : null;
}

/** Paths a unified diff touches (both sides of a rename). */
export function patchPaths(patch) {
  const paths = new Set();
  for (const [, a, b] of String(patch ?? '').matchAll(/^diff --git a\/(\S+) b\/(\S+)$/gm)) {
    paths.add(a);
    paths.add(b);
  }
  return [...paths];
}

export function forbiddenPaths(patch) {
  return patchPaths(patch).filter((p) => FORBIDDEN_PATHS.some((f) => (f.endsWith('/') ? p.startsWith(f) : p === f)));
}

/**
 * Who has committed to the branch. A person's merge commit is ignored: anyone
 * pressing "Update branch" makes one, and that is not somebody working on the
 * change. The bot's own merge commits are counted separately, because once the
 * branch has any commit that is not Dependabot's, Dependabot stops rebasing it.
 */
export function commitAuthors(commits, botLogin) {
  let lastDependabotSha = null;
  let botCommits = 0; // fix commits on top of Dependabot's latest: one per pushed fix round
  let botMerges = 0; // "update branch" merges on top of Dependabot's latest
  let humanCommits = 0;
  for (const c of commits ?? []) {
    if ((c.parents ?? []).length > 1) {
      if (botLogin && c.author?.login === botLogin) botMerges++;
      continue;
    }
    const login = c.author?.login ?? null;
    if (login === DEPENDABOT) {
      lastDependabotSha = c.sha;
      botCommits = 0;
      botMerges = 0;
    } else if (botLogin && login === botLogin) botCommits++;
    else humanCommits++;
  }
  return { lastDependabotSha, botCommits, botMerges, humanCommits };
}

/**
 * Agent jobs that ran for one PR, from Actions job records. The job names in
 * dependabot-auto-pr.yml end in `#<pr>` for exactly this. A skipped job never
 * started; one still queued has not spent anything yet.
 */
export function countAgentRuns(jobs, pr) {
  const name = new RegExp(String.raw`(Review|Fix) \(agent\) #${pr}$`);
  return (jobs ?? []).filter((j) => name.test(j.name ?? '') && j.conclusion !== 'skipped' && j.started_at).length;
}

/** REST's open/closed + merged_at, and mergeable true/false/null, in the words plan() uses. */
export function prShape(pr) {
  return {
    state: pr.merged_at ? 'MERGED' : String(pr.state).toUpperCase(),
    mergeable: pr.mergeable === true ? 'MERGEABLE' : pr.mergeable === false ? 'CONFLICTING' : 'UNKNOWN',
  };
}

/** One check run or commit status as { name, bucket, link }, the buckets GitHub's own UI uses. */
export function checkBucket(item) {
  if ('context' in item) {
    const bucket = { success: 'pass', pending: 'pending', failure: 'fail', error: 'fail' }[item.state] ?? 'pending';
    return { name: item.context, bucket, link: item.target_url ?? null };
  }
  let bucket = 'pending';
  if (item.status === 'completed') {
    bucket = { success: 'pass', neutral: 'pass', skipped: 'skipping', cancelled: 'cancel' }[item.conclusion] ?? 'fail';
  }
  return { name: item.name, bucket, link: item.html_url ?? item.details_url ?? null };
}

// ----------------------------------------------------------- state, pure

export function freshState(dependabotSha) {
  return {
    v: 1,
    dependabotSha,
    round: 0,
    history: [],
    dismissed: {},
    review: null,
    reviewErrors: 0,
    outcome: null,
    outcomeAt: null,
    reason: null,
    recreateRequestedAt: null,
  };
}

export function encodeState(state) {
  return `${STATE_PREFIX}${Buffer.from(JSON.stringify(state)).toString('base64')} -->`;
}

/** The last marker: render() writes the real one last, after any quoted text. */
export function decodeState(body) {
  const at = String(body ?? '').lastIndexOf(STATE_PREFIX);
  if (at < 0) return null;
  const end = body.indexOf(' -->', at);
  try {
    const s = JSON.parse(Buffer.from(body.slice(at + STATE_PREFIX.length, end), 'base64').toString('utf8'));
    return s && s.v === 1 ? s : null;
  } catch {
    return null;
  }
}

/** The bot's own comment, and only the bot's: anyone with write access can edit their own. */
export function findOwnComment(comments, botLogin) {
  const mine = (comments ?? []).filter((c) => c.user?.login === botLogin && String(c.body ?? '').includes(MARKER));
  return mine.at(-1) ?? null;
}

// ------------------------------------------------------------- plan, pure

/**
 * Next step for a PR, from facts alone. Returns { action, reason, state }.
 * Actions: skip, wait, update-branch, recreate, defer, review, decide (= the
 * review carries over: the change is identical to one already reviewed).
 */
export function plan(facts, stored, now = Date.now()) {
  let state = stored ? structuredClone(stored) : null;
  const out = (action, reason) => ({ action, reason, state });

  if (facts.state !== 'OPEN') return out('skip', `PR is ${String(facts.state).toLowerCase()}`);
  if (facts.author !== DEPENDABOT) return out('skip', 'not a Dependabot PR');
  if (facts.labels.includes(LABEL_HUMAN)) return out('skip', `labelled ${LABEL_HUMAN}; a person has it`);
  if (facts.commits.humanCommits > 0) return out('skip', 'a person has pushed to this branch; leaving it to them');

  // A new Dependabot push (a newer version, or a rebase) starts the loop again.
  if (!state || state.dependabotSha !== facts.commits.lastDependabotSha) {
    const review = state?.review ?? null;
    state = freshState(facts.commits.lastDependabotSha);
    state.review = review; // used only if the change signature still matches
  }

  if (state.outcome === 'merged') return out('skip', 'already merged by this workflow');

  // Backstops that hold even when the comment (and so the state) was never
  // written. Pushed fix commits are a round count kept in git itself.
  state.round = Math.max(state.round, facts.commits.botCommits);
  if (facts.agentRuns >= MAX_AGENT_RUNS_PER_WEEK) {
    return out('skip', `agent budget spent: ${facts.agentRuns} agent jobs in the last 7 days (cap ${MAX_AGENT_RUNS_PER_WEEK})`);
  }
  if (state.outcome === 'escalate') {
    // The label is gone (checked above), so a person has looked and handed it back.
    Object.assign(state, freshState(state.dependabotSha), { review: state.review, dismissed: state.dismissed });
  }
  if (state.outcome === 'defer') {
    if (now - Date.parse(state.outcomeAt) < DEFER_RETRY_MS) return out('skip', `deferred: ${state.reason}`);
    Object.assign(state, freshState(state.dependabotSha), { review: state.review });
  }
  if (facts.isDraft) return out('skip', 'draft');
  if (facts.ci.state === 'pending') return out('wait', `CI still running (${facts.ci.pending.slice(0, 3).join(', ')})`);

  if (facts.mergeable === 'CONFLICTING') {
    if (facts.commits.botCommits === 0 && !facts.commits.botMerges) {
      // Dependabot rebases its own conflicting PRs while nobody else has committed.
      return out('wait', `conflicts with ${facts.baseRef}; Dependabot rebases its own PRs`);
    }
    // Our commits (a fix, or a branch update) stop Dependabot rebasing it, and
    // a recreate is what makes it start over from the base branch.
    if (!state.recreateRequestedAt) {
      return out('recreate', `conflicts with ${facts.baseRef} after this workflow committed to it`);
    }
    if (now - Date.parse(state.recreateRequestedAt) > CONFLICT_TIMEOUT_MS) {
      return out('defer', 'still conflicting a day after asking Dependabot to recreate it');
    }
    return out('wait', 'waiting for Dependabot to recreate the PR');
  }
  if (facts.mergeable !== 'MERGEABLE') return out('wait', `GitHub has not computed mergeability (${facts.mergeable})`);
  if (facts.behindBy == null) return out('wait', 'could not tell whether the branch is up to date');
  if (facts.behindBy > 0) return out('update-branch', `${facts.behindBy} commit(s) behind ${facts.baseRef}`);

  if (state.review && facts.changeSig && state.review.sig === facts.changeSig) {
    return out('decide', `change identical to the review at ${String(state.review.sha).slice(0, 7)}`);
  }
  if (state.reviewErrors >= MAX_REVIEW_ERRORS) return out('defer', 'the reviewer failed three times on this change');
  return out('review', 'new change to review');
}

// ----------------------------------------------------------- decide, pure

export function fingerprint(f) {
  return `${f.category}|${f.file}|${f.rule}`;
}

/** The agent's findings.json, or throws when it breaks the schema. */
export function validateFindings(doc) {
  if (!doc || typeof doc !== 'object' || !Array.isArray(doc.findings)) {
    throw new Error("findings.json must be an object with a 'findings' array");
  }
  return doc.findings.map((f, i) => {
    if (!f || typeof f !== 'object') throw new Error(`finding ${i} is not an object`);
    const missing = REQUIRED.filter((k) => !(k in f));
    const extra = Object.keys(f).filter((k) => !REQUIRED.includes(k) && !OPTIONAL.includes(k));
    if (missing.length || extra.length) throw new Error(`finding ${i}: missing [${missing}] extra [${extra}]`);
    if (!SEVERITIES.includes(f.severity) || !CATEGORIES.has(f.category)) {
      throw new Error(`finding ${i}: bad severity or category`);
    }
    if (!/^[a-z0-9-]+$/.test(String(f.rule)) || typeof f.on_changed_lines !== 'boolean') {
      throw new Error(`finding ${i}: bad rule slug or on_changed_lines`);
    }
    return f;
  });
}

export function ciFindings(ci) {
  return ci.failed.map((c) => ({
    category: 'functionality',
    severity: 'P0',
    file: '(CI)',
    rule: 'ci-failing',
    title: `CI check failed: ${c.name}`,
    evidence: `the check '${c.name}' failed on the PR head: ${c.link ?? 'no link'}`,
    on_changed_lines: true,
  }));
}

export function bumpFindings(bumps) {
  return bumps
    .filter((b) => b.type === 'downgrade')
    .map((b) => ({
      category: 'functionality',
      severity: 'P1',
      file: '(manifest)',
      rule: 'version-downgrade',
      title: `${b.name} goes down from ${b.from} to ${b.to}`,
      evidence: `PR body lists ${b.name} ${b.from} -> ${b.to}`,
      on_changed_lines: true,
    }));
}

/** Apply the ranking rule: a blocker needs evidence. */
export function rank(findings) {
  const blocking = [];
  const backlog = [];
  for (const raw of findings) {
    const f = { ...raw };
    if (BLOCKING.has(f.severity) && !String(f.evidence ?? '').trim()) {
      f.severity = 'P2';
      f.note = 'downgraded: a blocker needs evidence';
    }
    (BLOCKING.has(f.severity) ? blocking : backlog).push(f);
  }
  const order = (f) => [SEVERITIES.indexOf(f.severity), f.file, f.line ?? 0];
  const cmp = (a, b) => {
    const [x, y] = [order(a), order(b)];
    return x[0] - y[0] || String(x[1]).localeCompare(String(y[1])) || x[2] - y[2];
  };
  return { blocking: blocking.sort(cmp), backlog: backlog.sort(cmp) };
}

/** Why the fix loop should stop, from the blockers left after each earlier round. */
export function convergence(history, blocking, round) {
  const reasons = [];
  const now = blocking.map(fingerprint);
  for (const fp of new Set(now)) {
    const seen = history.filter((h) => h.includes(fp)).length;
    if (seen >= 2) reasons.push(`${fp} survived ${seen} fix rounds`);
  }
  const counts = [...history.map((h) => h.length), now.length];
  if (counts.length >= 3) {
    const [a, b, c] = counts.slice(-3);
    if (c >= b && b >= a && c > 0) reasons.push(`blockers not going down: ${a}, ${b}, ${c}`);
  }
  if (round >= MAX_ROUNDS) reasons.push(`fix budget spent (${round}/${MAX_ROUNDS} rounds)`);
  return reasons;
}

/**
 * The verdict for a reviewed PR. `agent` is the reviewer's findings, or null
 * when the review did not produce a usable file.
 */
export function decide(facts, state, agent) {
  if (agent === null) {
    return { outcome: 'review-error', blocking: [], backlog: [], reasons: ['the reviewer produced no usable findings'] };
  }
  const { blocking, backlog } = rank([...ciFindings(facts.ci), ...bumpFindings(facts.bumps), ...agent]);
  const result = (outcome, reasons = []) => ({ outcome, blocking, backlog, reasons });

  const alarming = blocking.filter((f) => ESCALATE_RULES.has(f.rule));
  if (alarming.length) return result('escalate', alarming.map((f) => `${f.rule}: ${f.title}`));

  if (!blocking.length) {
    if (facts.ci.state !== 'pass') return result('wait', [`CI is ${facts.ci.state}`]);
    if (facts.mergeable !== 'MERGEABLE' || facts.behindBy !== 0) return result('wait', ['not mergeable on the current base']);
    return result('merge');
  }

  const stop = convergence(state.history ?? [], blocking, state.round ?? 0);
  if (stop.length) return result(facts.security ? 'escalate' : 'defer', stop);
  return result('fix');
}

/**
 * What the fixer's answer means for the loop. Returns { outcome, reason,
 * dismissed } where outcome is push, retry (count the round, wait for the next
 * trigger), defer, or escalate.
 */
export function readFix(fix, patch, blocking) {
  if (!fix || typeof fix !== 'object') return { outcome: 'retry', reason: 'the fix job produced no result' };
  const summary = String(fix.summary ?? '').trim();
  if (fix.outcome === 'escalate') {
    return ESCALATE_RULES.has(fix.rule)
      ? { outcome: 'escalate', reason: `${fix.rule}: ${summary}` }
      : // A fixer that wants a person but names no rule from the list is out of
        // its depth, not in danger: wait for a newer version instead of paging.
        { outcome: 'defer', reason: summary || 'the fixer could not resolve it' };
  }
  if (fix.outcome === 'defer') return { outcome: 'defer', reason: summary || 'the fixer judged it blocked upstream' };

  const blockingFps = new Set(blocking.map(fingerprint));
  const dismissed = {};
  for (const d of Array.isArray(fix.dismissals) ? fix.dismissals : []) {
    const rule = String(d?.fingerprint ?? '').split('|')[2];
    if (blockingFps.has(d?.fingerprint) && String(d?.evidence ?? '').trim() && !UNDISMISSABLE.has(rule)) {
      dismissed[d.fingerprint] = String(d.evidence).slice(0, 300);
    }
  }
  if (String(patch ?? '').trim()) {
    const bad = forbiddenPaths(patch);
    if (bad.length) {
      return { outcome: 'defer', reason: `the fix needs files this workflow may not change: ${bad.join(', ')}`, dismissed };
    }
    return { outcome: 'push', reason: summary, dismissed };
  }
  return { outcome: 'retry', reason: summary || 'no change was produced', dismissed };
}

// ------------------------------------------------------------ rendering

const EMAIL = /[\w.%+-]+@[\w.-]+\.[a-z]{2,}/gi;

/**
 * Model and upstream text bound for a comment: no pings, no emails, no HTML.
 * Every `<` is escaped rather than comments stripped, because stripping can be
 * undone by nesting (`<!<!---->--` leaves `<!--`), and a comment smuggled in
 * here could carry a forged state marker.
 */
export function clean(text, limit = 1500) {
  let t = String(text ?? '')
    .replace(/</g, '&lt;')
    .replace(EMAIL, '[email removed]')
    .replace(/(?<![\w`])@(?=[\w-])/g, '@\u200b')
    .replace(/\r/g, '');
  if (t.length > limit) t = `${t.slice(0, limit - 1)}…`;
  return t;
}

const HEADLINES = {
  merge: '✅ **Merged.** No P0/P1 findings and CI passed on the current base.',
  'merge-blocked':
    '✅ **Ready to merge.** Nothing blocks it and the automation approved it; the branch ruleset still needs a code owner to approve and merge.',
  fix: '🔧 **Fixing.** A blocker was found; a fix was pushed and CI is running again.',
  retry: '🔁 **Fixing.** A fix round produced no change; it will try again.',
  defer: '⏸️ **Deferred.** Not merged for now; nobody needs to act. It is retried when Dependabot pushes a newer version, or in 7 days.',
  escalate: '🚨 **Needs a human.** This one is too risky to handle unattended.',
  wait: '⏳ **Waiting.**',
  'review-error': '⏳ **Waiting.** The review did not finish; it will run again.',
};

export function render({ facts, state, decision, outcome, note, team }) {
  const lines = [MARKER, '### Dependabot automation', '', HEADLINES[outcome] ?? `**${outcome}**`, ''];
  if (outcome === 'escalate' && team) lines.push(`${team}, please take a look.`, '');
  if (note) lines.push(clean(note, 800), '');
  if (decision?.reasons?.length) lines.push(...decision.reasons.map((r) => `- ${clean(r, 300)}`), '');

  if (facts.bumps.length) {
    lines.push('| Package | From | To | Jump |', '|---|---|---|---|');
    for (const b of facts.bumps.slice(0, 30)) {
      lines.push(`| \`${clean(b.name, 80)}\` | ${clean(b.from, 40)} | ${clean(b.to, 40)} | ${b.type} |`);
    }
    if (facts.bumps.length > 30) lines.push(`| … ${facts.bumps.length - 30} more | | | |`);
    lines.push('');
  }
  const ci = facts.ci;
  lines.push(
    {
      pass: `CI: ${ci.total} checks passed.`,
      none: 'CI: no checks reported.',
      pending: `CI: still running (${ci.pending.slice(0, 5).join(', ')}).`,
      fail: `CI: ${ci.failed.length} failed.`,
    }[ci.state],
    '',
  );

  const block = (title, items) => {
    if (!items?.length) return;
    lines.push(`**${title}**`, '');
    for (const f of items) {
      const where = f.line ? `${f.file}:${f.line}` : f.file;
      lines.push(`- **${f.severity}** ${f.category} · \`${clean(where, 120)}\` · ${clean(f.title, 300)}`);
      if (BLOCKING.has(f.severity)) lines.push(`  - Evidence: ${clean(f.evidence, 600)}`);
      if (f.note) lines.push(`  - ${clean(f.note, 300)}`);
      if (f.suggested_fix) lines.push(`  - Fix: ${clean(f.suggested_fix, 400)}`);
    }
    lines.push('');
  };
  block('Blocking (P0/P1)', decision?.blocking);
  block('Nits and follow-ups (P2/P3, do not block)', decision?.backlog);
  if (state.review?.notes?.trim()) lines.push('**Reviewer notes**', '', clean(state.review.notes.trim(), 2000), '');

  lines.push(
    `<sub>Automated by dependabot-auto at ${facts.headSha.slice(0, 7)} · fix round ${state.round}/${MAX_ROUNDS}. ` +
      `Add the \`${LABEL_HUMAN}\` label to take over.</sub>`,
    encodeState(state),
  );
  return `${lines.join('\n')}\n`;
}

// ------------------------------------------------------------ GitHub API

/**
 * GitHub's REST API over the built-in fetch. Token from GH_TOKEN (the app
 * token in the workflow) or GITHUB_TOKEN. Returns { value, next }: parsed JSON,
 * or text when `accept` asks for something else (a diff, a log), and the next
 * page's URL. Throws with GitHub's own message unless `allowFail`, which
 * returns null instead.
 */
export async function github(method, path, { body, accept = 'application/vnd.github+json', allowFail = false } = {}) {
  const base = process.env.GITHUB_API_URL ?? 'https://api.github.com';
  const token = process.env.GH_TOKEN ?? process.env.GITHUB_TOKEN;
  const url = path.startsWith('https://') ? path : `${base}/${path.replace(/^\//, '')}`;
  const response = await fetch(url, {
    method,
    headers: {
      accept,
      'x-github-api-version': '2022-11-28',
      'user-agent': 'dependabot-auto',
      ...(token ? { authorization: `Bearer ${token}` } : {}),
      ...(body ? { 'content-type': 'application/json' } : {}),
    },
    body: body ? JSON.stringify(body) : undefined,
  });
  const text = await response.text();
  if (!response.ok) {
    if (allowFail) return null;
    let message = text.slice(0, 300);
    try {
      message = JSON.parse(text).message ?? message;
    } catch {
      // not JSON — keep the text
    }
    throw new Error(`${method} ${path} answered ${response.status}: ${message}`);
  }
  const json = accept.includes('json');
  const value = json && text ? JSON.parse(text) : json ? null : text;
  return { value, next: /<([^>]+)>;\s*rel="next"/.exec(response.headers.get('link') ?? '')?.[1] ?? null };
}

const get = async (path, opts) => (await github('GET', path, opts))?.value ?? null;
const call = async (method, path, body, opts = {}) => (await github(method, path, { ...opts, body }))?.value ?? null;

/** Every item of a paginated list, following the Link header. `key` unwraps {total_count, <key>: [...]}. */
async function pages(path, key) {
  const items = [];
  for (let next = path; next; ) {
    const page = await github('GET', next);
    items.push(...(key ? page.value[key] : page.value));
    next = page.next;
  }
  return items;
}

function git(args, cwd) {
  return execFileSync('git', args, { cwd, encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'] }).trim();
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function output(key, value) {
  if (process.env.GITHUB_OUTPUT) appendFileSync(process.env.GITHUB_OUTPUT, `${key}=${value}\n`);
  console.log(`${key}=${value}`);
}

const readJson = (path) => (existsSync(path) ? JSON.parse(readFileSync(path, 'utf8')) : null);
const writeJson = (path, value) => writeFileSync(path, `${JSON.stringify(value, null, 2)}\n`);

// ------------------------------------------------------------- gathering

async function checksFor(repo, sha) {
  const runs = await pages(`repos/${repo}/commits/${sha}/check-runs?per_page=100`, 'check_runs');
  const statuses = (await get(`repos/${repo}/commits/${sha}/status`, { allowFail: true }))?.statuses ?? [];
  return [...runs, ...statuses].map(checkBucket);
}

/** Agent jobs this PR ran in the last week, across every run of the automation. */
async function agentRunsThisWeek(repo, number) {
  const since = new Date(Date.now() - WEEK_MS).toISOString().slice(0, 10);
  const runs = await pages(
    `repos/${repo}/actions/workflows/dependabot-auto.yml/runs?created=%3E%3D${since}&per_page=100`,
    'workflow_runs',
  );
  let count = 0;
  // A run whose select job found no Dependabot PR concludes `skipped`; it has no agent jobs.
  for (const run of runs.filter((r) => r.conclusion !== 'skipped')) {
    count += countAgentRuns(await pages(`repos/${repo}/actions/runs/${run.id}/jobs?filter=all&per_page=100`, 'jobs'), number);
  }
  return count;
}

async function gatherFacts(repo, number, botLogin) {
  let pr = await get(`repos/${repo}/pulls/${number}`);
  // GitHub computes `mergeable` lazily and answers null right after the base moves.
  for (let i = 0; i < 4 && pr.mergeable === null && pr.state === 'open'; i++) {
    await sleep(5000);
    pr = await get(`repos/${repo}/pulls/${number}`);
  }
  const headSha = pr.head.sha;
  const compare = await get(`repos/${repo}/compare/${pr.base.ref}...${headSha}`, { allowFail: true });
  const bumps = parseBumps(pr.title, pr.body);

  let security = false;
  try {
    const alerts = await pages(`repos/${repo}/dependabot/alerts?state=open&per_page=100`);
    const vulnerable = new Set(alerts.map((a) => a.dependency?.package?.name));
    security = bumps.some((b) => vulnerable.has(b.name));
  } catch {
    // No alerts permission: treat as a routine update, which only changes who is paged at the end.
  }

  const diff = await get(`repos/${repo}/pulls/${number}`, { accept: 'application/vnd.github.diff', allowFail: true });
  return {
    repo,
    number,
    url: pr.html_url,
    title: pr.title,
    body: pr.body ?? '',
    ...prShape(pr),
    isDraft: Boolean(pr.draft),
    author: pr.user?.login,
    headRef: pr.head.ref,
    headSha,
    baseRef: pr.base.ref,
    labels: (pr.labels ?? []).map((l) => l.name),
    behindBy: Number.isInteger(compare?.behind_by) ? compare.behind_by : null,
    ci: ciSummary(await checksFor(repo, headSha)),
    bumps,
    security,
    commits: commitAuthors(await pages(`repos/${repo}/pulls/${number}/commits?per_page=100`), botLogin),
    changeSig: changeSignature(diff ?? ''),
    agentRuns: await agentRunsThisWeek(repo, number),
  };
}

/** The tail of each failed job's log, for the reviewer and the fixer. */
async function failedLogs(repo, ci) {
  const parts = [];
  for (const c of ci.failed) {
    const job = /\/job\/(\d+)/.exec(c.link ?? '')?.[1];
    if (!job) continue;
    // Answers with a redirect to a signed URL; fetch follows it.
    const log = (await get(`repos/${repo}/actions/jobs/${job}/logs`, { accept: 'text/plain', allowFail: true })) ?? '';
    parts.push(`===== ${c.name} (${c.link})\n${log.split('\n').slice(-200).join('\n')}`);
  }
  return parts.join('\n\n').slice(-120_000);
}

async function storedComment(repo, number, botLogin) {
  const comment = findOwnComment(await pages(`repos/${repo}/issues/${number}/comments?per_page=100`), botLogin);
  return { comment, state: comment ? decodeState(comment.body) : null };
}

// -------------------------------------------------------------- commands

async function cmdList(opts) {
  const query = opts.head ? `&head=${encodeURIComponent(`${opts.repo.split('/')[0]}:${opts.head}`)}` : '';
  const prs = await pages(`repos/${opts.repo}/pulls?state=open&per_page=100${query}`);
  const numbers = prs
    .filter((p) => p.user?.login === DEPENDABOT && !p.labels.some((l) => l.name === LABEL_HUMAN))
    .map((p) => p.number);
  output('prs', JSON.stringify(numbers));
}

async function cmdPlan(opts) {
  const deadline = Date.now() + CI_WAIT_MS;
  let facts = await gatherFacts(opts.repo, opts.pr, opts.bot);
  let { comment, state: stored } = await storedComment(opts.repo, opts.pr, opts.bot);
  let step = plan(facts, stored);
  while (step.action === 'wait' && facts.ci.state === 'pending' && Date.now() + CI_POLL_MS < deadline) {
    console.log(`#${opts.pr}: ${step.reason}; checking again in ${CI_POLL_MS / 1000}s`);
    await sleep(CI_POLL_MS);
    facts = await gatherFacts(opts.repo, opts.pr, opts.bot);
    ({ comment, state: stored } = await storedComment(opts.repo, opts.pr, opts.bot));
    step = plan(facts, stored);
  }
  facts.commentId = comment?.id ?? null;
  facts.commentBody = comment?.body ?? null;
  writeJson(join(opts.dir, 'facts.json'), facts);
  writeJson(join(opts.dir, 'plan.json'), step);

  if (step.action === 'review' || step.action === 'decide') {
    // The agents' inputs: data only, never instructions (their prompts say so).
    const { body, commentBody, ...rest } = facts;
    writeJson(join(opts.dir, 'pr.json'), { ...rest, round: step.state.round, dismissed: step.state.dismissed });
    writeFileSync(join(opts.dir, 'pr-body.md'), body);
    writeFileSync(join(opts.dir, 'ci-logs.txt'), await failedLogs(opts.repo, facts.ci));
  }
  output('action', step.action);
  output('head_sha', facts.headSha);
  output('head_ref', facts.headRef);
  console.log(`#${opts.pr}: ${step.action} — ${step.reason}`);
}

async function cmdDecide(opts) {
  const facts = readJson(join(opts.dir, 'facts.json'));
  const step = readJson(join(opts.dir, 'plan.json'));
  const state = step.state;

  let agent = null;
  if (step.action === 'decide') {
    agent = state.review.findings;
  } else {
    try {
      agent = validateFindings(readJson(join(opts.dir, 'findings.json')));
      const notesPath = join(opts.dir, 'notes.md');
      state.review = {
        sig: facts.changeSig,
        sha: facts.headSha,
        findings: agent,
        notes: existsSync(notesPath) ? readFileSync(notesPath, 'utf8').slice(0, 4000) : '',
      };
      state.reviewErrors = 0;
    } catch (error) {
      console.log(`reviewer output unusable: ${error.message}`);
      state.reviewErrors = (state.reviewErrors ?? 0) + 1;
    }
  }
  const decision = decide(facts, state, agent);
  writeJson(join(opts.dir, 'decision.json'), { ...decision, state });
  if (decision.outcome === 'fix') {
    writeJson(join(opts.dir, 'blocking.json'), decision.blocking.map((f) => ({ fingerprint: fingerprint(f), ...f })));
  }
  output('outcome', decision.outcome);
  console.log(`#${facts.number}: ${decision.outcome}${decision.reasons.length ? ` — ${decision.reasons.join('; ')}` : ''}`);
}

/** Writes to GitHub, or prints them under --dry-run. */
function writer(opts, facts) {
  const { repo, number } = facts;
  const run = async (what, fn) => {
    if (opts.dryRun) {
      console.log(`[dry-run] ${what}`);
      return null;
    }
    console.log(what);
    return fn();
  };
  const LABELS = {
    [LABEL_HUMAN]: { color: 'b60205', description: 'Automation stopped; a person decides' },
    [LABEL_DEFERRED]: { color: 'c5def5', description: 'Dependabot automation is waiting for a newer version' },
  };
  return {
    async comment(body) {
      if (facts.commentBody === body) return console.log('comment unchanged');
      if (facts.commentId) {
        return run(`edit comment ${facts.commentId}`, () =>
          call('PATCH', `repos/${repo}/issues/comments/${facts.commentId}`, { body }));
      }
      return run('create comment', () => call('POST', `repos/${repo}/issues/${number}/comments`, { body }));
    },
    say: (body) => run(`comment: ${body}`, () => call('POST', `repos/${repo}/issues/${number}/comments`, { body })),
    async label(name, on) {
      if (on === facts.labels.includes(name)) return;
      if (on) {
        // 422 when it already exists, which is fine.
        await run(`ensure label ${name}`, () =>
          call('POST', `repos/${repo}/labels`, { name, ...LABELS[name] }, { allowFail: true }));
        return run(`add label ${name}`, () => call('POST', `repos/${repo}/issues/${number}/labels`, { labels: [name] }));
      }
      return run(`remove label ${name}`, () =>
        call('DELETE', `repos/${repo}/issues/${number}/labels/${encodeURIComponent(name)}`, undefined, { allowFail: true }));
    },
    updateBranch: () =>
      run(`update branch from ${facts.baseRef}`, () =>
        call('PUT', `repos/${repo}/pulls/${number}/update-branch`, { expected_head_sha: facts.headSha })),
    async approve() {
      if (opts.dryRun) return console.log(`[dry-run] approve ${facts.headSha.slice(0, 7)}`);
      const mine = (await pages(`repos/${repo}/pulls/${number}/reviews?per_page=100`)).filter(
        (r) => r.user?.login === opts.bot,
      );
      if (mine.some((r) => r.state === 'APPROVED' && r.commit_id === facts.headSha)) return console.log('already approved');
      return run(`approve ${facts.headSha.slice(0, 7)}`, () =>
        call('POST', `repos/${repo}/pulls/${number}/reviews`, {
          commit_id: facts.headSha,
          event: 'APPROVE',
          body: `Automated approval by dependabot-auto: no P0/P1 findings at ${facts.headSha.slice(0, 7)} and CI passed on the current base.`,
        }));
    },
    /** Squash-merge pinned to the reviewed commit. Returns null on success, else GitHub's reason. */
    async merge() {
      try {
        await run(`merge ${facts.headSha.slice(0, 7)}`, () =>
          call('PUT', `repos/${repo}/pulls/${number}/merge`, {
            merge_method: 'squash',
            sha: facts.headSha,
            commit_title: `${facts.title} (#${number})`,
          }));
        return null;
      } catch (error) {
        return error.message;
      }
    },
    /** The bot's numeric user id, for a commit email GitHub attributes to it. */
    async botUserId() {
      if (opts.dryRun) return null;
      return (await get(`users/${encodeURIComponent(opts.bot)}`, { allowFail: true }))?.id ?? null;
    },
  };
}

/** Apply the fixer's patch on top of the reviewed head and push it to the PR branch. */
function pushFix(opts, facts, patchPath, summary, botUserId) {
  if (opts.dryRun) {
    console.log(`[dry-run] push fix to ${facts.headRef}`);
    return facts.headSha;
  }
  const repoDir = process.cwd();
  git(['fetch', '--no-tags', 'origin', `+refs/heads/${facts.headRef}:refs/remotes/origin/${facts.headRef}`], repoDir);
  const tip = git(['rev-parse', `refs/remotes/origin/${facts.headRef}`], repoDir);
  if (tip !== facts.headSha) throw new Error(`the branch moved to ${tip.slice(0, 7)} since the review; not pushing`);
  const wt = mkdtempSync(join(tmpdir(), 'dependabot-fix-'));
  try {
    git(['worktree', 'add', '--detach', wt, facts.headSha], repoDir);
    git(['apply', '--index', '--whitespace=nowarn', patchPath], wt);
    const login = opts.bot;
    const email = `${botUserId ? `${botUserId}+` : ''}${login}@users.noreply.github.com`;
    git(['-c', `user.name=${login}`, '-c', `user.email=${email}`, 'commit', '-q',
      '-m', `fix: adapt to ${facts.title}`, '-m', clean(summary || 'Automated fix by dependabot-auto.', 2000)], wt);
    git(['push', 'origin', `HEAD:refs/heads/${facts.headRef}`], wt);
    return git(['rev-parse', 'HEAD'], wt);
  } finally {
    try {
      git(['worktree', 'remove', '--force', wt], repoDir);
    } catch {
      rmSync(wt, { recursive: true, force: true });
    }
  }
}

async function cmdFinalize(opts) {
  const facts = readJson(join(opts.dir, 'facts.json'));
  const step = readJson(join(opts.dir, 'plan.json'));
  const made = readJson(join(opts.dir, 'decision.json'));
  const state = made?.state ?? step.state;
  const decision = made
    ? { blocking: made.blocking, backlog: made.backlog, reasons: made.reasons }
    : { reasons: [step.reason] };
  const w = writer(opts, facts);
  const team = process.env.CODEOWNERS_TEAM ? `@${process.env.CODEOWNERS_TEAM}` : null;
  const stamp = new Date().toISOString();
  let outcome = made?.outcome ?? step.action;
  let note = null;

  const finish = (o, reason) => {
    state.outcome = o === 'merge' ? 'merged' : o;
    state.outcomeAt = stamp;
    state.reason = reason ?? null;
  };

  // Steps planned without a review.
  if (!made) {
    if (step.action === 'skip') return console.log(`skip: ${step.reason}`);
    if (step.action === 'wait') {
      // Nothing changed worth a comment edit (and a notification); the next trigger retries.
      return console.log(`wait: ${step.reason}`);
    }
    if (step.action === 'update-branch') {
      await w.updateBranch();
      return console.log('branch updated; CI will run again and re-enter the loop');
    }
    if (step.action === 'recreate') {
      state.recreateRequestedAt = stamp;
      await w.say('@dependabot recreate');
      outcome = 'wait';
      note = `This branch conflicts with ${facts.baseRef} after this workflow committed to it, so Dependabot was asked to recreate it.`;
    }
    if (step.action === 'defer') outcome = 'defer';
  }

  if (outcome === 'fix') {
    const fix = readJson(join(opts.dir, 'fix-result.json'));
    const patchPath = join(opts.dir, 'fix.patch');
    const patch = existsSync(patchPath) ? readFileSync(patchPath, 'utf8') : '';
    const read = readFix(fix, patch, made.blocking);
    state.round += 1;
    state.history.push(made.blocking.map(fingerprint));
    Object.assign(state.dismissed, read.dismissed ?? {});
    note = read.reason ? `Fixer: ${read.reason}` : null;

    if (read.outcome === 'push') {
      try {
        pushFix(opts, facts, patchPath, read.reason, await w.botUserId());
        state.review = null; // the pushed change gets a fresh review
      } catch (error) {
        outcome = 'retry';
        note = `The fix could not be pushed: ${error.message}`;
      }
    } else if (read.outcome === 'retry' && Object.keys(read.dismissed ?? {}).length) {
      // The fixer says some blockers do not apply. The reviewer re-checks that
      // evidence on the next run (pr.json carries it); the gate does not take
      // the fixer's word, so the stored review is dropped rather than amended.
      state.review = null;
      outcome = 'retry';
      note = `Fixer: ${read.reason || 'some blockers do not apply'}. The next review re-checks its evidence.`;
    } else {
      outcome = read.outcome;
      if (outcome === 'defer' || outcome === 'escalate') decision.reasons = [read.reason];
    }
  }

  if (outcome === 'merge') {
    await w.approve();
    const refused = await w.merge();
    if (refused) {
      outcome = 'merge-blocked';
      // Expected while the base branch requires a code-owner review: an app cannot be a
      // code owner. The next run merges it if a code owner has approved by then.
      note = `GitHub refused the merge: ${refused}`;
    } else {
      finish('merge');
    }
  }
  if (outcome === 'review-error' && state.reviewErrors >= MAX_REVIEW_ERRORS) {
    outcome = 'defer';
    decision.reasons = ['the reviewer failed three times on this change'];
  }
  if (outcome === 'defer') finish('defer', decision.reasons?.[0] ?? note);
  if (outcome === 'escalate') finish('escalate', decision.reasons?.[0] ?? note);

  await w.label(LABEL_DEFERRED, outcome === 'defer');
  if (outcome === 'escalate') await w.label(LABEL_HUMAN, true);
  await w.comment(render({ facts, state, decision, outcome, note, team }));
  output('outcome', outcome);
}

// ------------------------------------------------------------- arguments

function fail(message) {
  console.error(`\n✗ ${message}`);
  process.exit(1);
}

export function parseArgs(argv) {
  const [command, ...rest] = argv;
  if (command === '--help' || command === '-h') return { help: true };
  if (!['list', 'plan', 'decide', 'finalize'].includes(command)) {
    fail(`Unknown command "${command ?? ''}". Run with --help to see the usage.`);
  }
  const opts = { command, repo: process.env.GITHUB_REPOSITORY, dryRun: false };
  for (let i = 0; i < rest.length; i++) {
    switch (rest[i]) {
      case '--repo':
        opts.repo = rest[++i];
        break;
      case '--pr':
        opts.pr = Number(rest[++i]);
        if (!Number.isInteger(opts.pr) || opts.pr <= 0) fail('--pr needs a pull request number.');
        break;
      case '--head':
        opts.head = rest[++i];
        break;
      case '--dir':
        opts.dir = rest[++i];
        break;
      case '--bot':
        opts.bot = rest[++i];
        break;
      case '--dry-run':
        opts.dryRun = true;
        break;
      case '--help':
      case '-h':
        return { help: true };
      default:
        fail(`Unknown option "${rest[i]}". Run with --help to see the usage.`);
    }
  }
  if (!opts.repo || !/^[\w.-]+\/[\w.-]+$/.test(opts.repo)) fail('--repo (or GITHUB_REPOSITORY) must be owner/name.');
  if (command === 'plan' && !opts.pr) fail('plan needs --pr.');
  if (command !== 'list' && !opts.dir) fail(`${command} needs --dir.`);
  if ((command === 'plan' || command === 'finalize') && !opts.bot) fail(`${command} needs --bot (the app's bot login).`);
  return opts;
}

async function main() {
  const opts = parseArgs(process.argv.slice(2));
  if (opts.help) {
    console.log(readFileSync(fileURLToPath(import.meta.url), 'utf8').split('*/')[0]);
    return;
  }
  await { list: cmdList, plan: cmdPlan, decide: cmdDecide, finalize: cmdFinalize }[opts.command](opts);
}

if (process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1]) {
  main().catch((error) => {
    console.error(`\n✗ ${error.message}`);
    process.exit(1);
  });
}

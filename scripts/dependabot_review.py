#!/usr/bin/env python3
"""dependabot-review: a light, daily review of open Dependabot PRs across a GitHub org.

For each open Dependabot PR whose head commit has not been reviewed yet:
  1. Collect facts without a model: the bumped packages and their semver jump, CI results,
     files changed.
  2. Run one read-only Kiro agent (pipeline-dep-reviewer) on a detached checkout of the PR head.
     It never installs or runs the project; CI already did that.
  3. Let gate.py rank the findings. No P0/P1 means "no criticals"; P2/P3 are listed as nits.
  4. Write a report under ~/.agent-runs/dependabot/<date>/ and, with --post, keep one comment on
     the PR up to date. It approves or merges only in repos you name with --approve-repo or
     --auto-merge-repo, and it never closes anything.
Repos that run their own Dependabot automation (.github/workflows/dependabot-auto.yml on the default
branch, installed with bin/dependabot-auto) are skipped.

Usage:
  dependabot-review                      review new PRs, write reports, post nothing
  dependabot-review --post               also post or update the review comment on each PR
  dependabot-review --list               only list the open Dependabot PRs and what would run
  dependabot-review --repo servicedown   only this repo (repeatable)
  dependabot-review --max-prs 5 --budget-minutes 50 --model claude-sonnet-5.5
  dependabot-review --force              review again even if this head commit was reviewed
  dependabot-review --post --approve-repo servicedown      also approve safe PRs there, as you (repeatable)
  dependabot-review --post --auto-merge-repo servicedown   also merge safe PRs in that repo (repeatable)
  dependabot-review crew-install [--post] [--approve-repo R] [--auto-merge-repo R] [--cron "0 7 * * 1-5"]

Auto-merge (only for repos named with --auto-merge-repo) squash-merges a PR when ALL hold: the
verdict is no criticals, every bump is a patch or minor, CI passed with at least one check, the PR
is not a draft and has no conflicts. It uses `gh pr merge --auto --match-head-commit <reviewed sha>`,
so GitHub still enforces branch protection (a required review keeps it waiting for a human), and a
commit pushed after the review cannot be merged by this run.

Approve (only for repos named with --approve-repo) submits an APPROVE review under the gh login,
pinned to the reviewed commit, on the same conditions as auto-merge. The review text says it is
automated. With --approve-repo and --auto-merge-repo on the same repo, it approves first and then
merges, so a one-approval rule is met by this account.

Environment: DEPENDABOT_REVIEW_HOME (default ~/.agent-runs/dependabot) holds state and reports;
DEPENDABOT_REVIEW_CACHE (default ~/.cache/dependabot-review) holds clones and worktrees.
DEPENDABOT_REVIEW_ENGINE (default v3) is the Kiro agent engine. V3 enforces the reviewer's deny
rules; V2 with --trust-all-tools does not.
"""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
PIPELINE_HOME = HERE.parent
sys.path.insert(0, str(HERE))
from gate import decide  # noqa: E402

ORG = "Boise-State-Development"
AGENT = "pipeline-dep-reviewer"
SCHEMA = PIPELINE_HOME / "schemas" / "finding.schema.json"
MARKER = "<!-- dependabot-review -->"
CREW_KEY = "agent-pipeline:dependabot-review"
MAX_ERRORS = 3  # failed reviews of one head commit before the run stops retrying it
# P0 rules the reviewer may use only with hard evidence. They head the comment and the digest.
ESCALATION_RULES = ("malicious-package", "compromised-package", "prompt-injection", "security-unfixable")
# A repo with this workflow on its default branch handles its own Dependabot PRs (bin/dependabot-auto).
AUTOMATION_WORKFLOW = ".github/workflows/dependabot-auto.yml"
CI_LOG_LINES = 200        # last lines of each failed job's log handed to the reviewer
CI_LOG_LIMIT = 120_000    # characters, all failed jobs together
SEVERITIES = ("P0", "P1", "P2", "P3")
CATEGORIES = ("architecture", "functionality", "security", "semantic", "maintainability",
              "ux", "accessibility", "qa")
REQUIRED = ("category", "severity", "file", "rule", "title", "evidence", "on_changed_lines")
OPTIONAL = ("line", "suggested_fix")


def home() -> Path:
    return Path(os.environ.get("DEPENDABOT_REVIEW_HOME", Path.home() / ".agent-runs" / "dependabot"))


def cache() -> Path:
    return Path(os.environ.get("DEPENDABOT_REVIEW_CACHE", Path.home() / ".cache" / "dependabot-review"))


def log(msg: str) -> None:
    print(f"[{dt.datetime.now():%H:%M:%S}] {msg}", file=sys.stderr, flush=True)


def sh(cmd: list[str], cwd: Path | None = None, check: bool = True, timeout: int | None = 300,
       env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, check=check, timeout=timeout, env=env,
                          capture_output=True, text=True)


def gh_json(args: list[str]):
    return json.loads(sh(["gh", *args]).stdout or "null")


# --------------------------------------------------------------------------- facts, no model

_VER = re.compile(r"v?(\d+)(?:\.(\d+))?(?:\.(\d+))?")


def update_type(old: str, new: str) -> str:
    """major / minor / patch / downgrade / other, from two version strings."""
    a, b = _VER.match(old.strip("` ")), _VER.match(new.strip("` "))
    if not a or not b:
        return "other"
    va = tuple(int(x or 0) for x in a.groups())
    vb = tuple(int(x or 0) for x in b.groups())
    if vb < va:
        return "downgrade"
    if vb == va:
        return "other"
    # 0.x: a minor bump is breaking by semver convention.
    if va[0] != vb[0] or (va[0] == 0 and va[1] != vb[1]):
        return "major"
    return "minor" if va[1] != vb[1] else "patch"


_TABLE_ROW = re.compile(r"^\|\s*\[?([^\]|]+?)\]?(?:\([^)]*\))?\s*\|\s*`([^`]+)`\s*\|\s*`([^`]+)`\s*\|", re.M)
_V = r"([\w.\-+]*\w)"  # a version, without a trailing period
_BUMPS_SENTENCE = re.compile(r"^(?:[Bb]umps?|Updated) \[?([^\]\s]+)\]?(?:\([^)]*\))? from " + _V + " to " + _V, re.M)
_UPDATES_LINE = re.compile(r"^Updates `([^`]+)` from " + _V + " to " + _V, re.M)
_TITLE = re.compile(r"[Bb]ump (\S+) from " + _V + " to " + _V)


def parse_bumps(title: str, body: str) -> list[dict]:
    """Packages a Dependabot PR bumps.

    Sources in order, first one that finds anything wins: the group table (before the first
    <details>), the "Updates `x`" lines, the "Bumps/Updated x from" lines, the title. The line
    patterns are anchored at the line start: quoted release notes and commit lists also say
    "Bump x from" for other packages, but as list items or quotes, never at the start of a line.
    """
    body = body or ""
    intro = body.split("<details>", 1)[0]
    found: dict[str, tuple[str, str]] = {}
    for rx, text in ((_TABLE_ROW, intro), (_UPDATES_LINE, body), (_BUMPS_SENTENCE, body), (_TITLE, title or "")):
        for name, old, new in rx.findall(text):
            name = name.strip()
            if name.lower() in ("package", "---") or set(name) <= {"-", " "}:
                continue
            found.setdefault(name, (old, new))
        if found:
            break
    return [{"name": n, "from": o, "to": t, "type": update_type(o, t)} for n, (o, t) in found.items()]


def ci_summary(checks: list[dict] | None) -> dict:
    """Bucket `gh pr checks --json name,state,bucket,link` into pass / fail / pending / none."""
    checks = checks or []
    failed = [c for c in checks if c.get("bucket") in ("fail", "cancel")]
    pending = [c for c in checks if c.get("bucket") == "pending"]
    state = "fail" if failed else "pending" if pending else "pass" if checks else "none"
    return {"state": state, "total": len(checks),
            "failed": [{"name": c.get("name"), "link": c.get("link")} for c in failed],
            "pending": [c.get("name") for c in pending]}


def ci_findings(ci: dict) -> list[dict]:
    """A failing check is a P0 the script can prove without a model."""
    return [{"category": "functionality", "severity": "P0", "file": "(CI)",
             "rule": "ci-failing", "title": f"CI check failed: {c['name']}",
             "evidence": f"gh pr checks reports '{c['name']}' as failed: {c.get('link') or 'no link'}",
             "on_changed_lines": True} for c in ci["failed"]]


def bump_findings(bumps: list[dict]) -> list[dict]:
    return [{"category": "functionality", "severity": "P1", "file": "(manifest)",
             "rule": "version-downgrade", "title": f"{b['name']} goes down from {b['from']} to {b['to']}",
             "evidence": f"PR body lists {b['name']} {b['from']} -> {b['to']}", "on_changed_lines": True}
            for b in bumps if b["type"] == "downgrade"]


def job_id(link: str | None) -> str | None:
    """The Actions job ID in a check's link (.../actions/runs/<run>/job/<job>), if it has one."""
    m = re.search(r"/job/(\d+)", link or "")
    return m.group(1) if m else None


_TERMINAL_CODES = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|[\x00-\x08\x0b-\x1f\x7f]")


def fetch_job_log(repo: str, job: str) -> str:
    # gh refuses to print text with terminal codes unless told to; they are stripped here instead.
    r = sh(["gh", "api", "--allow-escape-sequences", f"repos/{repo}/actions/jobs/{job}/logs"],
           check=False, timeout=120)
    return _TERMINAL_CODES.sub("", r.stdout) if r.returncode == 0 else ""


def failed_logs(repo: str, ci: dict, fetch=fetch_job_log) -> str:
    """The tail of each failed Actions job's log, for the reviewer to explain the failure.
    Checks that are not Actions jobs (no job ID in the link) are left out."""
    parts = []
    for c in ci["failed"]:
        job = job_id(c.get("link"))
        if not job:
            continue
        tail = "\n".join((fetch(repo, job) or "").splitlines()[-CI_LOG_LINES:])
        parts.append(f"===== {c['name']} ({c.get('link')})\n{tail}")
    return "\n\n".join(parts)[-CI_LOG_LIMIT:]


# --------------------------------------------------------------------------- findings + verdict

def validate_findings(doc) -> list[dict]:
    """Return the findings list, or raise ValueError when the agent's file breaks the schema."""
    if not isinstance(doc, dict) or not isinstance(doc.get("findings"), list):
        raise ValueError("findings.json must be an object with a 'findings' array")
    out = []
    for i, f in enumerate(doc["findings"]):
        if not isinstance(f, dict):
            raise ValueError(f"finding {i} is not an object")
        missing = [k for k in REQUIRED if k not in f]
        extra = [k for k in f if k not in REQUIRED + OPTIONAL]
        if missing or extra:
            raise ValueError(f"finding {i}: missing {missing} extra {extra}")
        if f["severity"] not in SEVERITIES or f["category"] not in CATEGORIES:
            raise ValueError(f"finding {i}: bad severity or category")
        if not re.fullmatch(r"[a-z0-9-]+", str(f["rule"])) or not isinstance(f["on_changed_lines"], bool):
            raise ValueError(f"finding {i}: bad rule slug or on_changed_lines")
        out.append(f)
    return out


def verdict(findings: list[dict]) -> dict:
    """One round, no fix loop: gate.py's PASS means no criticals; anything else needs a human."""
    g = decide(1, 1, [], findings)
    g["verdict"] = "NO_CRITICALS" if g["decision"] == "PASS" else "NEEDS_HUMAN"
    # Counted only after the gate: an escalation without evidence was downgraded and is not one.
    g["escalations"] = sorted({f["rule"] for f in g["blocking"]
                               if f["severity"] == "P0" and f["rule"] in ESCALATION_RULES})
    return g


# --------------------------------------------------------------------------- rendering

_EMAIL = re.compile(r"[\w.%+-]+@[\w.-]+\.[a-z]{2,}", re.I)


def clean(text: str, limit: int = 1500) -> str:
    """Model and upstream text going into a GitHub comment: no pings, no emails, no fake markers."""
    text = re.sub(r"<!--.*?-->", "", str(text), flags=re.S)
    text = _EMAIL.sub("[email removed]", text)
    text = re.sub(r"(?<![\w`])@(?=[\w-])", "@\u200b", text)  # stop @mentions from notifying
    text = text.replace("\r", "")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def render(pr: dict, bumps: list[dict], ci: dict, gate: dict, notes: str, head_sha: str,
           carried_from: str | None = None) -> str:
    v = gate["verdict"]
    head = ("✅ **No criticals.** Nothing P0/P1 found."
            if v == "NO_CRITICALS" else "⚠️ **Needs a human.** P0/P1 findings below.")
    if gate.get("escalations"):
        head = (f"🛑 **Escalation: {', '.join(gate['escalations'])}.** Do not merge this PR until a "
                "person has checked the evidence below.")
    lines = [MARKER, f"<!-- sha={head_sha} -->", "### Dependency review", "", head, ""]
    if bumps:
        lines += ["| Package | From | To | Jump |", "|---|---|---|---|"]
        lines += [f"| `{clean(b['name'], 80)}` | {clean(b['from'], 40)} | {clean(b['to'], 40)} | {b['type']} |"
                  for b in bumps[:30]]
        if len(bumps) > 30:
            lines.append(f"| … {len(bumps) - 30} more | | | |")
        lines.append("")
    ci_line = {"pass": f"CI: {ci['total']} checks passed.", "none": "CI: no checks reported.",
               "pending": f"CI: still running ({', '.join(ci['pending'][:5])}).",
               "fail": f"CI: {len(ci['failed'])} failed."}[ci["state"]]
    lines += [ci_line, ""]

    def block(title: str, items: list[dict]) -> None:
        if not items:
            return
        lines.extend([f"**{title}**", ""])
        for f in items:
            where = f"{f['file']}:{f['line']}" if f.get("line") else f["file"]
            lines.append(f"- **{f['severity']}** {f['category']} · `{clean(where, 120)}` · "
                         f"{clean(f['title'], 300)}")
            if f["severity"] in ("P0", "P1"):
                lines.append(f"  - Evidence: {clean(f['evidence'], 600)}")
            if f.get("suggested_fix"):
                lines.append(f"  - Fix: {clean(f['suggested_fix'], 400)}")
        lines.append("")

    block("Blocking (P0/P1)", gate["blocking"])
    block("Nits and follow-ups (P2/P3, do not block)", gate["backlog"])
    if notes.strip():
        lines += ["**Reviewer notes**", "", clean(notes.strip(), 2000), ""]
    if carried_from and carried_from != head_sha:
        lines += [f"Dependabot rebased this PR. The change is identical to the one reviewed at "
                  f"{carried_from[:7]}, so that review still applies; CI is from {head_sha[:7]}.", ""]
    lines.append(f"<sub>Automated, read-only review at {head_sha[:7]} by the agent pipeline "
                 "(dependabot-review).</sub>")
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- state

def load_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def needs_review(state: dict, key: str, sha: str, force: bool = False) -> bool:
    return force or state.get(key, {}).get("sha") != sha


def gave_up(state: dict, key: str, sha: str, force: bool = False) -> bool:
    """True when this head commit already failed MAX_ERRORS times: stop paying for it until it changes."""
    e = state.get(key, {}).get("errors") or {}
    return not force and e.get("sha") == sha and e.get("count", 0) >= MAX_ERRORS


def record_error(state: dict, key: str, sha: str | None, error: str) -> int:
    """Count failed reviews per head commit. A new commit starts the count again."""
    entry = state.setdefault(key, {})
    e = entry.get("errors") or {}
    count = e.get("count", 0) + 1 if e.get("sha") == sha else 1
    entry["errors"] = {"sha": sha, "count": count, "last": error[:300]}
    return count


def change_signature(diff: str) -> str | None:
    """Hash of what the PR changes, stable across Dependabot rebases.

    Keeps the file headers and the added/removed lines; drops index lines, hunk headers and
    context, which move when the base branch moves. None when there is no diff to hash.
    """
    keep = [ln for ln in diff.splitlines()
            if ln.startswith(("diff --git", "+", "-")) and not ln.startswith("index ")]
    return hashlib.sha256("\n".join(keep).encode()).hexdigest() if keep else None


def carry_over(prev: dict, sig: str | None, force: bool = False) -> dict | None:
    """The earlier agent review, when the PR's change is identical to the one it reviewed."""
    if force or not sig or prev.get("change_sig") != sig or "agent_findings" not in prev:
        return None
    return prev


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True))
    tmp.replace(path)


# --------------------------------------------------------------------------- git + agent

def checkout(repo: str, number: int, head_sha: str, base_ref: str) -> Path:
    """Detached worktree of the PR head in a cached partial clone. Returns the worktree path."""
    slug = repo.replace("/", "__")
    clone = cache() / "repos" / slug
    if not (clone / ".git").exists():
        clone.parent.mkdir(parents=True, exist_ok=True)
        sh(["gh", "repo", "clone", repo, str(clone), "--", "--filter=blob:none", "--no-checkout", "-q"],
           timeout=900)
    sh(["git", "fetch", "-q", "--filter=blob:none", "origin",
        f"+refs/pull/{number}/head:refs/dependabot-review/pr-{number}",
        f"+refs/heads/{base_ref}:refs/remotes/origin/{base_ref}"], cwd=clone, timeout=900)
    sh(["git", "worktree", "prune"], cwd=clone)
    wt = cache() / "worktrees" / f"{slug}-{number}"
    if wt.exists():
        sh(["git", "worktree", "remove", "--force", str(wt)], cwd=clone, check=False)
        shutil.rmtree(wt, ignore_errors=True)
    wt.parent.mkdir(parents=True, exist_ok=True)
    sh(["git", "worktree", "add", "-q", "--detach", str(wt), head_sha], cwd=clone, timeout=900)
    exclude = Path(sh(["git", "rev-parse", "--git-path", "info/exclude"], cwd=wt).stdout.strip())
    exclude = exclude if exclude.is_absolute() else wt / exclude
    exclude.parent.mkdir(parents=True, exist_ok=True)
    if ".dependabot-review/" not in (exclude.read_text() if exclude.exists() else ""):
        with exclude.open("a") as fh:
            fh.write("\n.dependabot-review/\n")
    return wt


def drop_worktree(wt: Path) -> None:
    common = sh(["git", "rev-parse", "--git-common-dir"], cwd=wt, check=False).stdout.strip()
    if common:
        clone = (wt / common).resolve().parent
        sh(["git", "worktree", "remove", "--force", str(wt)], cwd=clone, check=False)
    shutil.rmtree(wt, ignore_errors=True)


def engine() -> str:
    e = os.environ.get("DEPENDABOT_REVIEW_ENGINE", "v3")
    if e not in ("v2", "v3"):
        raise SystemExit(f"DEPENDABOT_REVIEW_ENGINE must be v2 or v3, got {e!r}")
    return e


def run_agent(wt: Path, model: str | None, timeout: int, transcript: Path) -> int:
    prompt = (f"Review the Dependabot PR checked out here. Inputs are in .dependabot-review/ "
              f"(pr.json, pr-body.md, ci-logs.txt). Findings follow the schema at {SCHEMA}. Write "
              ".dependabot-review/findings.json and .dependabot-review/notes.md, then finish.")
    cmd = ["kiro-cli", "chat", "--no-interactive", "--trust-all-tools", "--agent-engine", engine(),
           "--agent", AGENT]
    if model:
        cmd += ["--model", model]
    env = {**os.environ, "AGENT_PIPELINE_SCHEMA": str(SCHEMA)}
    rc = 1
    for attempt in (1, 2):
        try:
            p = sh(cmd + [prompt], cwd=wt, check=False, timeout=timeout, env=env)
            out, rc = p.stdout + p.stderr, p.returncode
        except subprocess.TimeoutExpired as e:
            out, rc = f"{e.stdout or ''}{e.stderr or ''}\n[timed out after {timeout}s]", 124
        out = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", out if isinstance(out, str) else out.decode(errors="replace"))
        with transcript.open("a") as fh:
            fh.write(f"--- attempt {attempt} rc={rc}\n{out}\n")
        if rc == 0 or "throttl" not in out[-4000:].lower() or attempt == 2:
            break
        log("Kiro throttled the review; retrying in 120s")
        time.sleep(120)
    return rc


def same_review(old: str, new: str) -> bool:
    """Equal apart from commit SHAs, which change on every rebase."""
    def strip(t: str) -> str:
        return re.sub(r"\b[0-9a-f]{7,40}\b", "", t.replace("\r", "")).strip()
    return strip(old) == strip(new)


def post_comment(repo: str, number: int, body: str) -> str:
    """Create or update this tool's single comment on the PR.
    Returns 'created', 'updated', or 'unchanged' (same review: no edit, no notification)."""
    me = gh_json(["api", "user"])["login"]
    comments = gh_json(["api", "--paginate", "--slurp", f"repos/{repo}/issues/{number}/comments"]) or []
    flat = [c for page in comments for c in (page if isinstance(page, list) else [page])]
    mine = [c for c in flat if c.get("user", {}).get("login") == me and MARKER in (c.get("body") or "")]
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
        json.dump({"body": body}, fh)
    try:
        if mine and same_review(mine[-1].get("body") or "", body):
            return "unchanged"
        if mine:
            sh(["gh", "api", "--method", "PATCH", f"repos/{repo}/issues/comments/{mine[-1]['id']}",
                "--input", fh.name])
            return "updated"
        sh(["gh", "api", "--method", "POST", f"repos/{repo}/issues/{number}/comments", "--input", fh.name])
        return "created"
    finally:
        os.unlink(fh.name)


# --------------------------------------------------------------------------- auto-merge

SAFE_JUMPS = {"patch", "minor"}


_COUNT = re.compile(r"with (\d+) updates?\b")


def merge_blockers(repo: str, allowed: set[str], pr: dict, bumps: list[dict], ci: dict, gate: dict,
                   flag: str = "--auto-merge-repo") -> list[str]:
    """Reasons this PR must not be auto-merged (or auto-approved). Empty list means it may be."""
    why = []
    m = _COUNT.search(pr.get("title") or "")
    if m and int(m.group(1)) != len(bumps):
        why.append(f"title says {m.group(1)} updates but {len(bumps)} were read")
    if repo not in allowed:
        why.append(f"repo not in {flag}")
    if gate["verdict"] != "NO_CRITICALS":
        why.append("review found P0/P1")
    if not bumps:
        why.append("could not read the bumped versions")
    big = sorted({b["type"] for b in bumps} - SAFE_JUMPS)
    if big:
        why.append(f"has {'/'.join(big)} bumps")
    if ci["state"] != "pass":
        why.append(f"CI is {ci['state']}")
    if pr.get("isDraft"):
        why.append("draft")
    if pr.get("mergeable") != "MERGEABLE":
        why.append(f"mergeable is {pr.get('mergeable')}")
    if "behind_by" in pr and pr["behind_by"] != 0:
        # CI must have passed on top of the current base, not on an older one.
        why.append(f"{pr['behind_by']} commits behind {pr.get('baseRefName', 'base')}; CI did not test it "
                   "on the current base" if pr["behind_by"] else "could not tell if it is up to date")
    return why


APPROVE_BODY = ("Automated approval by dependabot-review, submitted under this account. A read-only "
                "review of commit {sha} found no P0/P1; every bump is a patch or minor; CI passed. "
                "See the dependency review comment for details.")


def approve(repo: str, number: int, head_sha: str) -> str:
    """Approve the reviewed commit as the gh login. Returns a short status line."""
    me = gh_json(["api", "user"])["login"]
    reviews = gh_json(["api", "--paginate", "--slurp", f"repos/{repo}/pulls/{number}/reviews"]) or []
    flat = [r for page in reviews for r in (page if isinstance(page, list) else [page])]
    mine = [r for r in flat if (r.get("user") or {}).get("login") == me and r.get("state") != "COMMENTED"]
    if mine and mine[-1].get("state") == "APPROVED" and mine[-1].get("commit_id") == head_sha:
        return "already approved"
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
        json.dump({"commit_id": head_sha, "event": "APPROVE",
                   "body": APPROVE_BODY.format(sha=head_sha[:7])}, fh)
    try:
        p = sh(["gh", "api", "--method", "POST", f"repos/{repo}/pulls/{number}/reviews",
                "--input", fh.name], check=False)
    finally:
        os.unlink(fh.name)
    if p.returncode == 0:
        return "approved"
    return f"approve failed: {(p.stderr or p.stdout).strip()[:200]}"


def merge(repo: str, number: int, head_sha: str) -> str:
    """Queue a squash merge for the reviewed commit. Returns a short status line."""
    p = sh(["gh", "pr", "merge", str(number), "--repo", repo, "--squash", "--auto",
            "--match-head-commit", head_sha], check=False)
    if p.returncode == 0:
        st = gh_json(["pr", "view", str(number), "--repo", repo, "--json", "state"]).get("state")
        return "merged" if st == "MERGED" else "merge queued (GitHub merges when branch protection is satisfied)"
    err = (p.stderr or p.stdout).strip()
    low = err.lower()
    if any(k in low for k in ("auto merge is not allowed", "enablepullrequestautomerge", "clean status")):
        # Auto-merge is off for the repo, or the PR can merge right now: merge directly,
        # still pinned to the reviewed commit.
        p = sh(["gh", "pr", "merge", str(number), "--repo", repo, "--squash",
                "--match-head-commit", head_sha], check=False)
        if p.returncode == 0:
            return "merged"
        err = (p.stderr or p.stdout).strip()
    return f"merge failed: {err[:200]}"


# --------------------------------------------------------------------------- one PR

def behind_base(repo: str, base_ref: str, head_sha: str) -> int | None:
    """Commits on the base branch that the PR head does not have. None when GitHub can't say."""
    p = sh(["gh", "api", f"repos/{repo}/compare/{base_ref}...{head_sha}", "--jq", ".behind_by"],
           check=False, timeout=60)
    try:
        return int(p.stdout.strip())
    except ValueError:
        return None


def ask_rebase(repo: str, number: int) -> str:
    """Ask Dependabot to rebase, so CI runs again on top of the current base branch."""
    p = sh(["gh", "pr", "comment", str(number), "--repo", repo, "--body", "@dependabot rebase"], check=False)
    return "asked Dependabot to rebase" if p.returncode == 0 else "rebase request failed"


def pr_diff(repo: str, number: int) -> str:
    """The PR's unified diff, or '' when GitHub refuses (very large diffs)."""
    p = sh(["gh", "pr", "diff", str(number), "--repo", repo], check=False, timeout=120)
    return p.stdout if p.returncode == 0 else ""


def settle_mergeable(repo: str, number: int, tries: int = 4, wait: float = 5.0) -> str:
    """GitHub computes `mergeable` lazily and reports UNKNOWN right after the base branch moves
    (for example after this run merged another PR). Ask again a few times before giving up."""
    state = "UNKNOWN"
    for _ in range(tries):
        time.sleep(wait)
        state = gh_json(["pr", "view", str(number), "--repo", repo, "--json", "mergeable"]).get("mergeable")
        if state != "UNKNOWN":
            break
    return state


def review_one(item: dict, args, run_dir: Path, prev: dict | None = None) -> dict:
    repo, number = item["repository"]["nameWithOwner"], item["number"]
    pr = gh_json(["pr", "view", str(number), "--repo", repo, "--json",
                  ("number,title,body,url,headRefOid,baseRefName,baseRefOid,files,additions,deletions,"
                   "mergeable,isDraft,labels")])
    head_sha = pr["headRefOid"]
    if (args.approve_repo or args.auto_merge_repo) and pr.get("mergeable") == "UNKNOWN":
        pr["mergeable"] = settle_mergeable(repo, number)
    checks = sh(["gh", "pr", "checks", str(number), "--repo", repo, "--json", "name,state,bucket,link"],
                check=False)
    try:
        ci = ci_summary(json.loads(checks.stdout or "[]"))
    except json.JSONDecodeError:
        ci = ci_summary([])
    bumps = parse_bumps(pr["title"], pr.get("body") or "")
    if args.approve_repo or args.auto_merge_repo:
        pr["behind_by"] = behind_base(repo, pr["baseRefName"], head_sha)
    result = {"repo": repo, "number": number, "url": pr["url"], "title": pr["title"], "sha": head_sha,
              "ci": ci["state"], "bumps": bumps}
    if ci["state"] == "pending":
        result["status"] = "SKIPPED_CI_PENDING"
        return result

    stem = run_dir / f"{repo.replace('/', '__')}-{number}"
    sig = change_signature(pr_diff(repo, number))
    result["change_sig"] = sig
    old = carry_over(prev or {}, sig, args.force)
    if old:
        # Dependabot rebased onto a newer base but the change is line-for-line the same:
        # reuse the agent's findings instead of paying for the same review again. CI is fresh.
        agent, notes = old["agent_findings"], old.get("notes", "")
        result.update(carried_from=old.get("reviewed_sha"), reviewed_sha=old.get("reviewed_sha"))
        log(f"{repo}#{number}: change identical to the review at {str(old.get('reviewed_sha'))[:7]}; "
            "reusing it (no model run)")
    else:
        agent, notes = review_with_agent(repo, number, pr, head_sha, bumps, ci, args, stem)
        if agent is None:
            result.update(status="ERROR", error=notes)
            return result
        result["reviewed_sha"] = head_sha
    result.update(agent_findings=agent, notes=notes)

    gate = verdict(ci_findings(ci) + bump_findings(bumps) + agent)
    body = render(pr, bumps, ci, gate, notes, head_sha, carried_from=result.get("carried_from"))
    stem.with_suffix(".md").write_text(body)
    stem.with_suffix(".json").write_text(json.dumps(gate, indent=2))
    result.update(status=gate["verdict"], blocking=len(gate["blocking"]), nits=len(gate["backlog"]),
                  escalations=gate["escalations"], report=str(stem.with_suffix(".md")))
    if args.post:
        result["comment"] = post_comment(repo, number, body)
    if args.approve_repo:
        why = merge_blockers(repo, full_names(args.org, args.approve_repo), pr, bumps, ci, gate,
                             flag="--approve-repo")
        result["approve"] = approve(repo, number, head_sha) if not why else "not approved: " + "; ".join(why)
    if args.auto_merge_repo:
        why = merge_blockers(repo, full_names(args.org, args.auto_merge_repo), pr, bumps, ci, gate)
        if not why:
            result["merge"] = merge(repo, number, head_sha)
        else:
            result["merge"] = "not merged: " + "; ".join(why)
            if all("commits behind" in w for w in why):
                result["merge"] += "; " + ask_rebase(repo, number)
    return result


def full_names(org: str, repos: list[str]) -> set[str]:
    return {r if "/" in r else f"{org}/{r}" for r in repos}


def action_pending(entry: dict, repo: str, args) -> bool:
    """A PR reviewed earlier at this commit that --approve-repo / --auto-merge-repo has not acted
    on yet, for example because the flag was added after the review. Re-evaluated from the stored
    review, without a model run."""
    if entry.get("status") != "NO_CRITICALS":
        return False
    want_approve = repo in full_names(args.org, args.approve_repo)
    want_merge = repo in full_names(args.org, args.auto_merge_repo)
    def settled(outcome, done: tuple[str, ...]) -> bool:
        # Done, or refused for a reason that cannot change at this commit (major bump, ...).
        text = str(outcome or "")
        return text.startswith(done) or any(r in text for r in PERMANENT_REFUSALS)
    approved = settled(entry.get("approve"), ("approved", "already approved"))
    merged = settled(entry.get("merge"), ("merged", "merge queued"))
    return (want_approve and not approved) or (want_merge and not merged)


# Blockers fixed for a given head commit. Anything else (CI, mergeable, a failed API call) may
# clear on its own, so the next run tries again.
PERMANENT_REFUSALS = ("bumps", "updates but", "could not read", "review found P0/P1")


def review_with_agent(repo: str, number: int, pr: dict, head_sha: str, bumps: list[dict], ci: dict,
                      args, stem: Path) -> tuple[list[dict] | None, str]:
    """Run the reviewer agent on a checkout of the PR head. Returns (findings, notes), or
    (None, error) when the agent's output is unusable."""
    wt = checkout(repo, number, head_sha, pr["baseRefName"])
    try:
        io = wt / ".dependabot-review"
        io.mkdir(exist_ok=True)
        (io / "pr-body.md").write_text(pr.get("body") or "")
        (io / "ci-logs.txt").write_text(failed_logs(repo, ci) if ci["failed"] else "")
        (io / "pr.json").write_text(json.dumps({
            "repo": repo, "number": number, "title": pr["title"], "base_ref": pr["baseRefName"],
            "base_sha": pr["baseRefOid"], "head_sha": head_sha, "mergeable": pr.get("mergeable"),
            "bumps": bumps, "ci": ci, "files": [f["path"] for f in pr.get("files") or []],
            "additions": pr.get("additions"), "deletions": pr.get("deletions")}, indent=2))
        (io / "scratch").mkdir(exist_ok=True)
        rc = run_agent(wt, args.model, args.agent_timeout, stem.with_suffix(".transcript.log"))
        try:
            agent = validate_findings(json.loads((io / "findings.json").read_text()))
        except (FileNotFoundError, json.JSONDecodeError, ValueError) as e:
            return None, f"agent exit {rc}; findings unusable: {e}"
        notes = (io / "notes.md").read_text() if (io / "notes.md").exists() else ""
    finally:
        if not args.keep_worktrees:
            drop_worktree(wt)
    return agent, notes


# --------------------------------------------------------------------------- whole run

def digest(results: list[dict], posted: bool) -> str:
    order = {"NEEDS_HUMAN": 0, "ERROR": 1, "NO_CRITICALS": 2, "SKIPPED_CI_PENDING": 3}
    rows = sorted(results, key=lambda r: (not r.get("escalations"), order.get(r["status"], 9),
                                          r["repo"], r["number"]))
    out = [f"# Dependabot review {dt.date.today()}", "",
           f"{len(results)} PR(s) reviewed or checked this run. Comments posted: {'yes' if posted else 'no'}.", "",
           "| Verdict | PR | Blocking | Nits | Approve | Merge | Title |", "|---|---|---|---|---|---|---|"]
    for r in rows:
        status = r["status"] + (" (carried over)" if r.get("carried_from") else "")
        if r.get("escalations"):
            status = f"ESCALATION: {', '.join(r['escalations'])} ({status})"
        out.append(f"| {status} | [{r['repo'].split('/')[-1]}#{r['number']}]({r['url']}) | "
                   f"{r.get('blocking', '')} | {r.get('nits', '')} | {r.get('approve', '')} | "
                   f"{r.get('merge', '')} | {r['title'][:70]} |")
    errs = [r for r in rows if r["status"] == "ERROR"]
    if errs:
        out += ["", f"Errors (retried next run, at most {MAX_ERRORS} times per commit):"] + [f"- {r['repo']}#{r['number']}: {r['error']}" for r in errs]
    return "\n".join(out) + "\n"


def has_automation(repo: str) -> bool:
    r = sh(["gh", "api", f"repos/{repo}/contents/{AUTOMATION_WORKFLOW}", "--silent"], check=False, timeout=60)
    return r.returncode == 0


def drop_automated(items: list[dict], check=has_automation) -> list[dict]:
    """Leave out PRs in repos whose own dependabot-auto workflow reviews and merges them, so the
    two never comment on the same PR. A failed lookup counts as no workflow."""
    repos = sorted({i["repository"]["nameWithOwner"] for i in items})
    auto = {r for r in repos if check(r)}
    for r in sorted(auto):
        log(f"{r}: skipped; its dependabot-auto workflow handles its Dependabot PRs")
    return [i for i in items if i["repository"]["nameWithOwner"] not in auto]


def search(org: str, repos: list[str], limit: int) -> list[dict]:
    items = gh_json(["search", "prs", "--owner", org, "--author", "app/dependabot", "--state", "open",
                     "--limit", str(limit), "--json", "repository,number,title,url,updatedAt,isDraft"]) or []
    if repos:
        want = {r if "/" in r else f"{org}/{r}" for r in repos}
        items = [i for i in items if i["repository"]["nameWithOwner"] in want]
    return sorted(items, key=lambda i: i["updatedAt"])


def cmd_review(args) -> int:
    for tool in ("gh", "git") + (() if args.list else ("kiro-cli",)):
        if not shutil.which(tool):
            log(f"{tool} not found on PATH")
            return 2
    base = home()
    base.mkdir(parents=True, exist_ok=True)
    lock = open(base / ".lock", "w")  # noqa: SIM115  held for the whole run, released at exit
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("another dependabot-review run is going; exiting")
        return 0
    state_path = base / "state.json"
    state = load_state(state_path)
    items = drop_automated(search(args.org, args.repo, args.search_limit))
    todo = [i for i in items if not i.get("isDraft")]
    log(f"{len(items)} open Dependabot PR(s) in {args.org}")

    if args.list:
        for i in todo:
            key = f"{i['repository']['nameWithOwner']}#{i['number']}"
            seen = state.get(key, {})
            print(f"{key:55} last: {seen.get('status', '-'):18} {i['title'][:60]}")
        return 0

    run_dir = base / f"{dt.date.today()}"
    run_dir.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + args.budget_minutes * 60
    results, reviewed = [], 0
    for i in todo:
        key = f"{i['repository']['nameWithOwner']}#{i['number']}"
        head = None
        if reviewed >= args.max_prs:
            log(f"reached --max-prs {args.max_prs}; the rest wait for the next run")
            break
        if time.monotonic() > deadline:
            log(f"reached --budget-minutes {args.budget_minutes}; the rest wait for the next run")
            break
        try:
            head = gh_json(["pr", "view", str(i["number"]), "--repo", i["repository"]["nameWithOwner"],
                            "--json", "headRefOid"])["headRefOid"]
            if not needs_review(state, key, head, args.force) and not action_pending(
                    state.get(key, {}), i["repository"]["nameWithOwner"], args):
                continue
            if gave_up(state, key, head, args.force):
                log(f"{key}: review failed {MAX_ERRORS} times at {head[:7]}; skipped until Dependabot "
                    "pushes or you pass --force")
                continue
            log(f"reviewing {key}: {i['title'][:70]}")
            r = review_one(i, args, run_dir, state.get(key))
        except Exception as e:  # noqa: BLE001  one bad PR must not stop the daily run; it is retried next time
            detail = getattr(e, "stderr", "") or f"{type(e).__name__}: {e}"
            r = {"repo": i["repository"]["nameWithOwner"], "number": i["number"], "url": i["url"],
                 "title": i["title"], "status": "ERROR", "error": str(detail).strip()[:300], "sha": head}
        results.append(r)
        if r["status"] in ("NO_CRITICALS", "NEEDS_HUMAN"):
            reviewed += 1  # --max-prs counts every PR the run reviews or acts on, carried over or not
            state[key] = {"sha": r["sha"], "status": r["status"], "merge": r.get("merge"),
                          "approve": r.get("approve"),
                          "at": dt.datetime.now().isoformat(timespec="seconds"),
                          "report": r.get("report"), "change_sig": r.get("change_sig"),
                          "reviewed_sha": r.get("reviewed_sha"),
                          "agent_findings": r.get("agent_findings", []), "notes": r.get("notes", "")}
            save_state(state_path, state)
        elif r["status"] == "ERROR":
            n = record_error(state, key, r.get("sha"), r.get("error", ""))
            r["error"] = f"{r.get('error', '')} (failure {n}/{MAX_ERRORS} at this commit)"
            save_state(state_path, state)
        log(f"{key}: {r['status']}" + (f" ({r.get('error')})" if r["status"] == "ERROR" else ""))

    text = digest(results, args.post)
    (run_dir / f"DIGEST-{dt.datetime.now():%H%M%S}.md").write_text(text)
    print(text)
    return 1 if any(r["status"] == "ERROR" for r in results) else 0


def cmd_crew_install(args) -> int:
    exe = PIPELINE_HOME / "bin" / "dependabot-review"
    merge_flags = ([x for r in args.approve_repo for x in ("--approve-repo", r)]
                   + [x for r in args.auto_merge_repo for x in ("--auto-merge-repo", r)])
    command = shlex.join([str(exe), *(["--post"] if args.post else []), *merge_flags, "--max-prs", str(args.max_prs),
                          "--budget-minutes", "50"])
    crew = shutil.which("kirocrew")
    cmd = ([crew] if crew else ["kiro-cli", "crew"]) + [
        "cron", "add", "dependabot-review", "", "--cron", args.cron, "--timezone", args.timezone,
        "--command", command, "--timeout", "3600", "--timeout-secs", "3610",
        "--no-persistent-session", "--minimal-context", "--alert-after", "1",
        "--managed-by", CREW_KEY]
    print("Kiro Crew job:\n  " + shlex.join(cmd))
    if args.print_only:
        return 0
    if not crew:
        print("kirocrew is not installed. Install it (kiro-cli crew --yes), run `kirocrew setup`, "
              "then run this again.", file=sys.stderr)
        return 2
    # Replace an earlier install so the schedule and flags match this call.
    subprocess.run([crew, "cron", "remove", "--managed-by", CREW_KEY], capture_output=True, check=False)
    return subprocess.run(cmd, check=False).returncode


def main(argv: list[str]) -> int:
    if argv[:1] == ["crew-install"]:
        p = argparse.ArgumentParser(prog="dependabot-review crew-install")
        p.add_argument("--cron", default="0 7 * * 1-5", help="cron expression (default weekdays 07:00)")
        p.add_argument("--timezone", default="America/Boise")
        p.add_argument("--post", action="store_true", help="the job posts PR comments")
        p.add_argument("--approve-repo", action="append", default=[], help="repo the job may approve in")
        p.add_argument("--auto-merge-repo", action="append", default=[], help="repo the job may auto-merge in")
        p.add_argument("--max-prs", type=int, default=10)
        p.add_argument("--print-only", action="store_true", help="show the kirocrew command, run nothing")
        return cmd_crew_install(p.parse_args(argv[1:]))
    p = argparse.ArgumentParser(prog="dependabot-review", description=__doc__.split("\n")[0])
    p.add_argument("--org", default=ORG)
    p.add_argument("--repo", action="append", default=[], help="limit to a repo name (repeatable)")
    p.add_argument("--post", action="store_true", help="post or update one comment per PR")
    p.add_argument("--approve-repo", action="append", default=[], metavar="REPO",
                   help="approve safe PRs (same conditions as auto-merge) in this repo as the gh login; repeatable")
    p.add_argument("--auto-merge-repo", action="append", default=[], metavar="REPO",
                   help="squash-merge safe PRs (no criticals, patch/minor, CI green) in this repo; repeatable")
    p.add_argument("--list", action="store_true", help="list PRs and last verdicts; run nothing")
    p.add_argument("--force", action="store_true", help="review even if this head commit was reviewed")
    p.add_argument("--max-prs", type=int, default=10, help="most PRs to review or act on per run (default 10)")
    p.add_argument("--budget-minutes", type=int, default=50, help="stop starting reviews after this")
    p.add_argument("--agent-timeout", type=int, default=900, help="seconds per PR review (default 900)")
    p.add_argument("--search-limit", type=int, default=200)
    p.add_argument("--model", help="Kiro model for the reviewer (default: your kiro-cli default)")
    p.add_argument("--keep-worktrees", action="store_true", help="keep checkouts for debugging")
    return cmd_review(p.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

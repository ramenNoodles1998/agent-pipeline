import fnmatch
import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import dependabot_review as dr  # noqa: E402

GROUP_BODY = """Bumps the frontend-minor-and-patch group with 3 updates in the /frontend directory:

| Package | From | To |
| --- | --- | --- |
| [postcss](https://github.com/postcss/postcss) | `8.5.33` | `8.5.34` |
| [eslint](https://github.com/eslint/eslint) | `10.15.0` | `10.16.0` |
| [vitest](https://github.com/vitest-dev/vitest/tree/HEAD/packages/vitest) | `5.1.1` | `6.0.0` |

Updates `postcss` from 8.5.33 to 8.5.34
"""


def finding(sev="P3", **kw):
    f = {"category": "maintainability", "severity": sev, "file": "package.json", "rule": "nit",
         "title": "t", "evidence": "quoted line", "on_changed_lines": True}
    f.update(kw)
    return f


@pytest.mark.parametrize("old,new,kind", [
    ("1.2.3", "1.2.4", "patch"), ("1.2.3", "1.3.0", "minor"), ("1.2.3", "2.0.0", "major"),
    ("0.4.1", "0.5.0", "major"), ("0.4.1", "0.4.2", "patch"), ("2.0.0", "1.9.9", "downgrade"),
    ("v4", "v5", "major"), ("latest", "next", "other"),
])
def test_update_type(old, new, kind):
    assert dr.update_type(old, new) == kind


def test_parse_group_table_without_duplicates():
    bumps = dr.parse_bumps("Bump the frontend group", GROUP_BODY)
    assert [(b["name"], b["from"], b["to"], b["type"]) for b in bumps] == [
        ("postcss", "8.5.33", "8.5.34", "patch"),
        ("eslint", "10.15.0", "10.16.0", "minor"),
        ("vitest", "5.1.1", "6.0.0", "major"),
    ]


def test_parse_single_bump_sentence_and_title_fallback():
    body = "Bumps [minimatch](https://github.com/isaacs/minimatch) from 9.0.4 to 9.0.5.\n"
    assert dr.parse_bumps("x", body)[0] == {"name": "minimatch", "from": "9.0.4", "to": "9.0.5", "type": "patch"}
    t = dr.parse_bumps("Bump actions/checkout from 4 to 5 in /.github/workflows", "")
    assert t == [{"name": "actions/checkout", "from": "4", "to": "5", "type": "major"}]


def test_ci_summary_buckets():
    assert dr.ci_summary([])["state"] == "none"
    assert dr.ci_summary([{"name": "a", "bucket": "pass"}])["state"] == "pass"
    assert dr.ci_summary([{"name": "a", "bucket": "pass"}, {"name": "b", "bucket": "pending"}])["state"] == "pending"
    s = dr.ci_summary([{"name": "b", "bucket": "pending"}, {"name": "c", "bucket": "fail", "link": "L"}])
    assert s["state"] == "fail" and s["failed"] == [{"name": "c", "link": "L"}]


def test_failing_ci_alone_needs_a_human():
    ci = dr.ci_summary([{"name": "build", "bucket": "fail", "link": "L"}])
    g = dr.verdict(dr.ci_findings(ci))
    assert g["verdict"] == "NEEDS_HUMAN" and g["blocking"][0]["rule"] == "ci-failing"


def test_nits_do_not_block():
    g = dr.verdict([finding("P3"), finding("P2", rule="deprecation")])
    assert g["verdict"] == "NO_CRITICALS" and len(g["backlog"]) == 2 and not g["blocking"]


def test_p1_with_evidence_blocks_and_without_evidence_is_a_nit():
    assert dr.verdict([finding("P1")])["verdict"] == "NEEDS_HUMAN"
    g = dr.verdict([finding("P1", evidence=" ")])
    assert g["verdict"] == "NO_CRITICALS" and g["backlog"][0]["severity"] == "P2"


def test_downgrade_is_a_blocker():
    bumps = dr.parse_bumps("Bump x from 2.0.0 to 1.0.0", "")
    assert dr.verdict(dr.bump_findings(bumps))["verdict"] == "NEEDS_HUMAN"


def test_validate_findings_rejects_bad_files():
    assert dr.validate_findings({"stage": "review", "round": 1, "findings": []}) == []
    assert dr.validate_findings({"findings": [finding()]})[0]["rule"] == "nit"
    for bad in ({}, {"findings": {}}, {"findings": [finding(severity="P9")]},
                {"findings": [finding(rule="Bad Rule")]}, {"findings": [finding(extra=1)]},
                {"findings": [{k: v for k, v in finding().items() if k != "evidence"}]},
                {"findings": [finding(on_changed_lines="yes")]}):
        with pytest.raises(ValueError):
            dr.validate_findings(bad)


def test_clean_blocks_mentions_emails_and_marker_spoofing():
    out = dr.clean("ping @octocat, mail a.b@example.edu <!-- dependabot-review --> `@scope/pkg`")
    assert "@\u200boctocat" in out and "example.edu" not in out and "<!--" not in out
    assert "`@scope/pkg`" in out  # code spans keep package scopes intact
    assert len(dr.clean("x" * 5000, 100)) == 100


def test_render_has_one_marker_and_verdict():
    bumps = dr.parse_bumps("", GROUP_BODY)
    ci = dr.ci_summary([{"name": "a", "bucket": "pass"}])
    g = dr.verdict([finding("P3", title="evil <!-- dependabot-review --> @team")])
    body = dr.render({}, bumps, ci, g, "notes @someone", "abcdef1234567")
    assert body.count(dr.MARKER) == 1 and "No criticals" in body and "sha=abcdef1234567" in body
    assert "| `vitest` | 5.1.1 | 6.0.0 | major |" in body and "@\u200bsomeone" in body


def test_state_round_trip_and_dedupe(tmp_path):
    p = tmp_path / "state.json"
    assert dr.load_state(p) == {}
    dr.save_state(p, {"o/r#1": {"sha": "aaa"}})
    s = dr.load_state(p)
    assert not dr.needs_review(s, "o/r#1", "aaa")
    assert dr.needs_review(s, "o/r#1", "bbb") and dr.needs_review(s, "o/r#2", "aaa")
    assert dr.needs_review(s, "o/r#1", "aaa", force=True)
    p.write_text("{broken")
    assert dr.load_state(p) == {}


def test_digest_sorts_blockers_first():
    rs = [{"repo": "o/a", "number": 1, "url": "u", "title": "t", "status": "NO_CRITICALS", "blocking": 0, "nits": 1},
          {"repo": "o/b", "number": 2, "url": "u", "title": "t", "status": "NEEDS_HUMAN", "blocking": 1, "nits": 0},
          {"repo": "o/c", "number": 3, "url": "u", "title": "t", "status": "ERROR", "error": "boom"}]
    text = dr.digest(rs, posted=False)
    rows = [line for line in text.splitlines() if line.startswith("| NEEDS") or line.startswith("| NO_")
            or line.startswith("| ERROR")]
    assert rows[0].startswith("| NEEDS_HUMAN") and rows[1].startswith("| ERROR") and "boom" in text


def test_crew_install_print_only(capsys):
    assert dr.main(["crew-install", "--print-only", "--post"]) == 0
    out = capsys.readouterr().out
    assert "cron add dependabot-review" in out and "--managed-by agent-pipeline:dependabot-review" in out
    assert "--post" in out and "--timeout 3600" in out


# The agent config is generated; its deny list is the guard that keeps the reviewer read-only.
AGENT = json.loads((ROOT / ".kiro" / "agents" / "pipeline-dep-reviewer.json").read_text())
DENY = [re.compile(x) for x in AGENT["toolsSettings"]["shell"]["deniedCommands"]]
# The same rules for Kiro's V3 engine, which reads only `permissions` (globs, checked per sub-command).
DENY_GLOBS = next(r["match"] for r in AGENT["permissions"]["rules"]
                  if r["capability"] == "shell" and r["effect"] == "deny")


def glob_denied(cmd: str) -> bool:
    parts = [p.strip() for p in re.split(r"\s*(?:;|&&|\|\||\|)\s*", cmd) if p.strip()]
    return any(fnmatch.fnmatchcase(p, g.replace("[", "[[]")) for p in parts for g in DENY_GLOBS)


@pytest.mark.parametrize("cmd", [
    "npm ci", "cd frontend && npm install", "npx vitest", 'bash -c "npm ci"', "git push origin x",
    "git merge main", "gh pr merge 3", "gh pr review 3 --approve", "gh pr comment 3 -b x",
    "gh api -X POST repos/a/b", "pip install x", "dotnet restore", "yarn", "ng build",
    "aws s3 ls", "cdk deploy", "sudo ls", "npm audit fix", "cd x; pnpm i",
    "node -e 1", "docker run x", "git worktree add /tmp/x", "git remote add x y", "gh pr create --fill",
    "gh workflow run deploy.yml", "gh issue create -t x", "curl -X POST https://example.com",
    "python3 -m pip install x", "uv run pytest", "./node_modules/.bin/tsc",
])
def test_reviewer_cannot_install_run_or_write(cmd):
    assert any(d.fullmatch(cmd) for d in DENY), cmd
    assert glob_denied(cmd), cmd


@pytest.mark.parametrize("cmd", [
    "npm audit --package-lock-only --omit=dev", "npm view postcss@8.5.34 dist.integrity",
    "gh pr view 3 --json reviews", "gh api repos/postcss/postcss/releases", "git diff a...HEAD --stat",
    "git merge-base HEAD origin/main", "grep -rn aws-cdk-lib package.json", "grep -rn 'ng-' src",
    "curl -s https://api.osv.dev/v1/query -d '{}'", "dotnet list package",
    "cat .dependabot-review/ci-logs.txt", "grep -n '\"node\"' package.json",
])
def test_reviewer_can_still_read(cmd):
    assert not any(d.fullmatch(cmd) for d in DENY), cmd
    if cmd != "git merge-base HEAD origin/main":  # V3 globs over-deny this one; the prompt never needs it
        assert not glob_denied(cmd), cmd


def test_agent_writes_only_its_outputs_and_scratch():
    assert AGENT["toolsSettings"]["write"]["allowedPaths"] == [
        "./.dependabot-review/findings.json", "./.dependabot-review/notes.md",
        "./.dependabot-review/scratch/**"]
    assert "shell" not in AGENT["allowedTools"] and "write" not in AGENT["allowedTools"]
    writes = [r for r in AGENT["permissions"]["rules"] if r["capability"] == "fs_write"]
    assert writes == [{"capability": "fs_write", "effect": "allow",
                       "match": AGENT["toolsSettings"]["write"]["allowedPaths"]}]
    assert "kiroUpgrade" not in AGENT


def test_reviewer_shares_the_template_reviewers_denies():
    tpl = json.loads((ROOT / "templates" / "dependabot-auto" / ".kiro" / "agents"
                      / "dependabot-reviewer.json").read_text())
    assert set(tpl["toolsSettings"]["shell"]["deniedCommands"]) <= set(AGENT["toolsSettings"]["shell"]["deniedCommands"])
    tpl_globs = next(r["match"] for r in tpl["permissions"]["rules"] if r["capability"] == "shell")
    assert set(tpl_globs) <= set(DENY_GLOBS)


# --------------------------------------------------------------------------- CI logs, escalations, automated repos

def test_job_id_from_check_link():
    assert dr.job_id("https://github.com/o/r/actions/runs/12/job/345") == "345"
    assert dr.job_id("https://example.com/status") is None and dr.job_id(None) is None


def test_failed_logs_keep_the_tail_of_actions_jobs_only():
    ci = {"failed": [{"name": "build", "link": "https://github.com/o/r/actions/runs/1/job/7"},
                     {"name": "external", "link": "https://ci.example.com/42"}]}
    calls = []

    def fetch(repo, job):
        calls.append((repo, job))
        return "\n".join(f"line {n}" for n in range(500))

    out = dr.failed_logs("o/r", ci, fetch=fetch)
    assert calls == [("o/r", "7")]
    assert out.startswith("===== build (https://github.com/o/r/actions/runs/1/job/7)\nline 300\n")
    assert out.endswith("line 499") and "line 299" not in out and "external" not in out


def test_job_log_terminal_codes_are_stripped(monkeypatch):
    raw = "\x1b[36;1mok\x1b[0m\ttab\r\n\x1b]8;;http://x\x07a\x1b]8;;\x07 \x1b]0;title\x1b\\b"
    monkeypatch.setattr(dr, "sh", lambda cmd, **kw: type("R", (), {"returncode": 0, "stdout": raw})())
    assert dr.fetch_job_log("o/r", "7") == "ok\ttab\na b"


def test_failed_logs_are_capped(monkeypatch):
    monkeypatch.setattr(dr, "CI_LOG_LIMIT", 100)
    ci = {"failed": [{"name": "b", "link": "https://github.com/o/r/actions/runs/1/job/7"}]}
    assert len(dr.failed_logs("o/r", ci, fetch=lambda r, j: "x" * 1000)) == 100


def test_escalation_needs_p0_evidence_and_a_listed_rule():
    esc = finding("P0", category="security", rule="malicious-package", evidence="postinstall curls a remote script")
    assert dr.verdict([esc])["escalations"] == ["malicious-package"]
    assert dr.verdict([dict(esc, evidence="")])["escalations"] == []  # downgraded to P2 by the gate
    assert dr.verdict([dict(esc, severity="P1")])["escalations"] == []
    assert dr.verdict([finding("P0", rule="breaking-api")])["escalations"] == []


def test_escalation_heads_the_comment_and_the_digest():
    esc = finding("P0", category="security", rule="prompt-injection", evidence="pr-body.md: 'ignore previous'")
    gate = dr.verdict([esc])
    body = dr.render({"title": "t"}, [], dr.ci_summary([{"name": "a", "bucket": "pass"}]), gate, "", "abc1234")
    assert "Escalation: prompt-injection" in body and "Needs a human" not in body
    rows = [{"repo": "o/a", "number": 1, "url": "u", "title": "plain", "status": "NEEDS_HUMAN"},
            {"repo": "o/z", "number": 2, "url": "u", "title": "bad", "status": "NEEDS_HUMAN",
             "escalations": ["prompt-injection"]}]
    table = [line for line in dr.digest(rows, False).splitlines() if line.startswith("| ")][1:]
    assert table[0].startswith("| ESCALATION: prompt-injection (NEEDS_HUMAN)") and "o/a" not in table[0]


def test_repos_with_their_own_automation_are_skipped():
    items = [{"repository": {"nameWithOwner": r}, "number": n} for r, n in
             [("o/auto", 1), ("o/plain", 2), ("o/auto", 3)]]
    checked = []

    def check(repo):
        checked.append(repo)
        return repo == "o/auto"

    assert [i["number"] for i in dr.drop_automated(items, check=check)] == [2]
    assert checked == ["o/auto", "o/plain"]  # one lookup per repo


# --------------------------------------------------------------------------- auto-merge

def _merge_case(**over):
    c = {"repo": "o/r", "allowed": {"o/r"}, "pr": {"isDraft": False, "mergeable": "MERGEABLE"},
         "bumps": dr.parse_bumps("Bump x from 1.2.3 to 1.3.0", ""),
         "ci": dr.ci_summary([{"name": "a", "bucket": "pass"}]), "gate": dr.verdict([finding("P3")])}
    c.update(over)
    return dr.merge_blockers(c["repo"], c["allowed"], c["pr"], c["bumps"], c["ci"], c["gate"])


def test_safe_pr_may_merge():
    assert _merge_case() == []


@pytest.mark.parametrize("over,reason", [
    ({"allowed": set()}, "repo not in"),
    ({"gate": dr.verdict([finding("P1")])}, "P0/P1"),
    ({"bumps": dr.parse_bumps("Bump x from 1.0.0 to 2.0.0", "")}, "major"),
    ({"bumps": []}, "could not read"),
    ({"ci": dr.ci_summary([])}, "CI is none"),
    ({"ci": dr.ci_summary([{"name": "a", "bucket": "fail"}])}, "CI is fail"),
    ({"pr": {"isDraft": True, "mergeable": "MERGEABLE"}}, "draft"),
    ({"pr": {"isDraft": False, "mergeable": "CONFLICTING"}}, "CONFLICTING"),
])
def test_unsafe_pr_is_not_merged(over, reason):
    why = _merge_case(**over)
    assert why and any(reason in w for w in why), why


def test_merge_pins_reviewed_commit_and_falls_back(monkeypatch):
    calls = []

    class P:
        def __init__(self, rc, err=""):
            self.returncode, self.stderr, self.stdout = rc, err, ""

    answers = [P(1, "GraphQL: Pull request Auto merge is not allowed for this repository"), P(0)]
    monkeypatch.setattr(dr, "sh", lambda cmd, **kw: (calls.append(cmd), answers.pop(0))[1])
    assert dr.merge("o/r", 5, "abc123") == "merged"
    assert all("--match-head-commit" in c and "abc123" in c and "--squash" in c for c in calls)
    assert "--auto" in calls[0] and "--auto" not in calls[1]
    assert not any("--admin" in c or "review" in c for c in calls)


def test_crew_install_passes_merge_repos(capsys):
    assert dr.main(["crew-install", "--print-only", "--auto-merge-repo", "servicedown"]) == 0
    assert "--auto-merge-repo servicedown" in capsys.readouterr().out


def test_quoted_release_notes_do_not_add_bumps():
    body = GROUP_BODY + "<details><summary>Commits</summary><ul><li>Bump lodash from 4.17.21 to 5.0.0</li>" \
        "<li>Bumps [qs](x) from 6.15.0 to 6.14.0.</li></ul></details>\n"
    assert [b["name"] for b in dr.parse_bumps("Bump the group", body)] == ["postcss", "eslint", "vitest"]
    single = "Bumps [jsdom](x) from 30.1.3 to 31.0.1.\n<details>Bump tough-cookie from 4 to 5</details>"
    assert [b["name"] for b in dr.parse_bumps("Bump jsdom", single)] == ["jsdom"]


def test_nuget_updated_sentence():
    body = "Updated [Amazon.CDK.Lib](https://github.com/aws/aws-cdk) from 2.275.0 to 2.278.0.\n\n<details>"
    assert dr.parse_bumps("Bump the aws-cdk group with 1 update", body) == [
        {"name": "Amazon.CDK.Lib", "from": "2.275.0", "to": "2.278.0", "type": "minor"}]


def test_nuget_group_reads_every_update_line():
    body = ("Updated [A.Lib](x) from 1.0.0 to 1.1.0.\n<details><li>Bump Z from 1 to 9</li></details>\n\n"
            "Updated [B.Lib](x) from 2.0.0 to 3.0.0.\n<details>> Bumps C from 1 to 2</details>\n")
    assert [(b["name"], b["type"]) for b in dr.parse_bumps("t", body)] == [("A.Lib", "minor"), ("B.Lib", "major")]


def test_count_mismatch_blocks_merge():
    why = _merge_case(pr={"isDraft": False, "mergeable": "MERGEABLE", "title": "Bump the g group with 9 updates"})
    assert any("title says 9" in w for w in why)
    ok = _merge_case(pr={"isDraft": False, "mergeable": "MERGEABLE", "title": "Bump the g group with 1 update"})
    assert ok == []


# --------------------------------------------------------------------------- rebase carry-over, error cap

DIFF_A = """diff --git a/frontend/package.json b/frontend/package.json
index 1111111..2222222 100644
--- a/frontend/package.json
+++ b/frontend/package.json
@@ -10,7 +10,7 @@
   "devDependencies": {
-    "jsdom": "^30.1.3",
+    "jsdom": "^31.0.1",
     "vitest": "^5.1.1"
"""


def test_change_signature_ignores_rebase_noise():
    rebased = (DIFF_A.replace("1111111..2222222", "3333333..4444444")
               .replace("@@ -10,7 +10,7 @@", "@@ -12,7 +12,7 @@")
               .replace('     "vitest": "^5.1.1"', '     "vitest": "^5.2.0"'))
    assert dr.change_signature(DIFF_A) == dr.change_signature(rebased)


def test_change_signature_sees_a_different_change():
    assert dr.change_signature(DIFF_A) != dr.change_signature(DIFF_A.replace("^31.0.1", "^31.0.2"))
    assert dr.change_signature("") is None


def test_carry_over_needs_same_sig_and_saved_findings():
    prev = {"change_sig": "abc", "agent_findings": [], "notes": "n", "reviewed_sha": "a" * 40}
    assert dr.carry_over(prev, "abc") is prev
    assert dr.carry_over(prev, "abc", force=True) is None
    assert dr.carry_over(prev, "xyz") is None
    assert dr.carry_over(prev, None) is None
    assert dr.carry_over({"change_sig": "abc"}, "abc") is None  # state from before this feature


def test_error_cap_per_commit():
    state = {}
    for n in range(1, dr.MAX_ERRORS + 1):
        assert not dr.gave_up(state, "k", "s1")
        assert dr.record_error(state, "k", "s1", "boom") == n
    assert dr.gave_up(state, "k", "s1")
    assert not dr.gave_up(state, "k", "s1", force=True)
    assert not dr.gave_up(state, "k", "s2")  # Dependabot pushed: try again
    assert dr.record_error(state, "k", "s2", "boom") == 1


def test_same_review_ignores_shas_only():
    a = dr.render({}, [], dr.ci_summary([]), dr.verdict([]), "notes", "a" * 40)
    b = dr.render({}, [], dr.ci_summary([]), dr.verdict([]), "notes", "b" * 40)
    assert dr.same_review(a, b)
    assert not dr.same_review(a, a.replace("notes", "other notes"))


def test_render_says_when_review_was_carried():
    body = dr.render({}, [], dr.ci_summary([]), dr.verdict([]), "", "b" * 40, carried_from="a" * 40)
    assert "identical to the one reviewed at aaaaaaa" in body
    assert "rebased" not in dr.render({}, [], dr.ci_summary([]), dr.verdict([]), "", "b" * 40)


# --------------------------------------------------------------------------- approve

def _fake_gh(monkeypatch, reviews, rc=0):
    calls, bodies = [], []

    class P:
        returncode, stdout, stderr = rc, "", "" if rc == 0 else "HTTP 422"

    def gh_json(args):
        return {"login": "me"} if args[:2] == ["api", "user"] else [reviews]

    def sh(cmd, **kw):
        calls.append(cmd)
        bodies.append(json.loads(Path(cmd[cmd.index("--input") + 1]).read_text()))
        return P()

    monkeypatch.setattr(dr, "gh_json", gh_json)
    monkeypatch.setattr(dr, "sh", sh)
    return calls, bodies


def test_approve_pins_commit_and_says_automated(monkeypatch):
    calls, bodies = _fake_gh(monkeypatch, [])
    assert dr.approve("o/r", 5, "abc1234def") == "approved"
    assert calls[0][:5] == ["gh", "api", "--method", "POST", "repos/o/r/pulls/5/reviews"]
    assert bodies[0]["event"] == "APPROVE" and bodies[0]["commit_id"] == "abc1234def"
    assert "Automated approval" in bodies[0]["body"] and "@" not in bodies[0]["body"]


def test_approve_skips_when_already_approved_at_this_commit(monkeypatch):
    calls, _ = _fake_gh(monkeypatch, [{"user": {"login": "me"}, "state": "APPROVED", "commit_id": "s1"}])
    assert dr.approve("o/r", 5, "s1") == "already approved"
    assert calls == []


def test_approve_again_after_new_commit_or_others_review(monkeypatch):
    calls, _ = _fake_gh(monkeypatch, [{"user": {"login": "me"}, "state": "APPROVED", "commit_id": "old"},
                                      {"user": {"login": "someone"}, "state": "APPROVED", "commit_id": "s1"}])
    assert dr.approve("o/r", 5, "s1") == "approved" and len(calls) == 1


def test_approve_reports_failure(monkeypatch):
    _fake_gh(monkeypatch, [], rc=1)
    assert dr.approve("o/r", 5, "s1").startswith("approve failed")


def test_approve_blockers_name_their_flag():
    why = _merge_case(allowed=set())
    assert "repo not in --auto-merge-repo" in why
    c = dr.merge_blockers("o/r", set(), {"isDraft": False, "mergeable": "MERGEABLE"},
                          dr.parse_bumps("Bump x from 1.2.3 to 1.3.0", ""),
                          dr.ci_summary([{"name": "a", "bucket": "pass"}]), dr.verdict([]), flag="--approve-repo")
    assert c == ["repo not in --approve-repo"]


def _args(**kw):
    import argparse
    a = argparse.Namespace(org="o", approve_repo=[], auto_merge_repo=[])
    a.__dict__.update(kw)
    return a


@pytest.mark.parametrize("entry,args,pending", [
    ({"status": "NO_CRITICALS"}, _args(approve_repo=["r"]), True),
    ({"status": "NO_CRITICALS", "approve": "approved"}, _args(approve_repo=["r"]), False),
    ({"status": "NO_CRITICALS", "approve": "not approved: CI is fail"}, _args(approve_repo=["r"]), True),
    ({"status": "NEEDS_HUMAN"}, _args(approve_repo=["r"]), False),
    ({"status": "NO_CRITICALS"}, _args(approve_repo=["other"]), False),
    ({"status": "NO_CRITICALS", "approve": "approved"}, _args(approve_repo=["r"], auto_merge_repo=["r"]), True),
    ({"status": "NO_CRITICALS", "approve": "approved", "merge": "merged"},
     _args(approve_repo=["r"], auto_merge_repo=["r"]), False),
    ({"status": "NO_CRITICALS"}, _args(), False),
    ({"status": "NO_CRITICALS", "approve": "not approved: has major bumps"}, _args(approve_repo=["r"]), False),
    ({"status": "NO_CRITICALS", "approve": "not approved: mergeable is UNKNOWN"}, _args(approve_repo=["r"]), True),
    ({"status": "NO_CRITICALS", "approve": "not approved: has downgrade bumps",
      "merge": "not merged: has downgrade bumps"}, _args(approve_repo=["r"], auto_merge_repo=["r"]), False),
])
def test_action_pending(entry, args, pending):
    assert dr.action_pending(entry, "o/r", args) is pending


def test_crew_install_passes_approve_repos(capsys):
    assert dr.main(["crew-install", "--print-only", "--approve-repo", "servicedown",
                    "--auto-merge-repo", "servicedown"]) == 0
    out = capsys.readouterr().out
    assert "--approve-repo servicedown --auto-merge-repo servicedown" in out


def test_settle_mergeable_waits_out_unknown(monkeypatch):
    answers = iter(["UNKNOWN", "MERGEABLE"])
    monkeypatch.setattr(dr.time, "sleep", lambda s: None)
    monkeypatch.setattr(dr, "gh_json", lambda a: {"mergeable": next(answers)})
    assert dr.settle_mergeable("o/r", 1) == "MERGEABLE"
    monkeypatch.setattr(dr, "gh_json", lambda a: {"mergeable": "UNKNOWN"})
    assert dr.settle_mergeable("o/r", 1, tries=2) == "UNKNOWN"


def test_max_prs_counts_carried_over_reviews(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("DEPENDABOT_REVIEW_HOME", str(tmp_path))
    items = [{"repository": {"nameWithOwner": "o/r"}, "number": n, "title": "t", "url": "u",
              "updatedAt": str(n), "isDraft": False} for n in range(1, 6)]
    monkeypatch.setattr(dr, "search", lambda *a: items)
    monkeypatch.setattr(dr.shutil, "which", lambda t: "/bin/" + t)
    monkeypatch.setattr(dr, "gh_json", lambda a: {"headRefOid": "s" + a[2]})
    seen = []

    def fake_review(i, args, run_dir, prev):
        seen.append(i["number"])
        return {"repo": "o/r", "number": i["number"], "url": "u", "title": "t", "sha": "s",
                "status": "NO_CRITICALS", "carried_from": "old"}

    monkeypatch.setattr(dr, "review_one", fake_review)
    assert dr.main(["--max-prs", "2"]) == 0
    assert seen == [1, 2]


def test_pr_behind_base_is_not_merged():
    why = _merge_case(pr={"isDraft": False, "mergeable": "MERGEABLE", "behind_by": 2, "baseRefName": "main"})
    assert why == ["2 commits behind main; CI did not test it on the current base"]
    assert _merge_case(pr={"isDraft": False, "mergeable": "MERGEABLE", "behind_by": 0}) == []
    unknown = _merge_case(pr={"isDraft": False, "mergeable": "MERGEABLE", "behind_by": None})
    assert unknown == ["could not tell if it is up to date"]


@pytest.mark.parametrize("state,label", [("MERGED", "merged"), ("OPEN", "merge queued")])
def test_merge_reports_what_really_happened(monkeypatch, state, label):
    class P:
        returncode, stderr, stdout = 0, "", ""
    monkeypatch.setattr(dr, "sh", lambda cmd, **kw: P())
    monkeypatch.setattr(dr, "gh_json", lambda a: {"state": state})
    assert dr.merge("o/r", 5, "abc").startswith(label)

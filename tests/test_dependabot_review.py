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


@pytest.mark.parametrize("cmd", [
    "npm ci", "cd frontend && npm install", "npx vitest", 'bash -c "npm ci"', "git push origin x",
    "git merge main", "gh pr merge 3", "gh pr review 3 --approve", "gh pr comment 3 -b x",
    "gh api -X POST repos/a/b", "pip install x", "dotnet restore", "yarn", "ng build",
    "aws s3 ls", "cdk deploy", "sudo ls", "npm audit fix", "cd x; pnpm i",
])
def test_reviewer_cannot_install_run_or_write(cmd):
    assert any(d.fullmatch(cmd) for d in DENY), cmd


@pytest.mark.parametrize("cmd", [
    "npm audit --package-lock-only --omit=dev", "npm view postcss@8.5.34 dist.integrity",
    "gh pr view 3 --json reviews", "gh api repos/postcss/postcss/releases", "git diff a...HEAD --stat",
    "git merge-base HEAD origin/main", "grep -rn aws-cdk-lib package.json", "grep -rn 'ng-' src",
    "curl -s https://api.osv.dev/v1/query -d '{}'", "dotnet list package",
])
def test_reviewer_can_still_read(cmd):
    assert not any(d.fullmatch(cmd) for d in DENY), cmd


def test_agent_writes_only_its_two_files():
    assert AGENT["toolsSettings"]["write"]["allowedPaths"] == [
        "./.dependabot-review/findings.json", "./.dependabot-review/notes.md"]
    assert "shell" not in AGENT["allowedTools"] and "write" not in AGENT["allowedTools"]

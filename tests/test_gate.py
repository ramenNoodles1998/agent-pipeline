import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from gate import decide  # noqa: E402


def f(sev="P1", rule="null-check", file="a.ts", changed=True, evidence="test X fails", cat="functionality"):
    return {"category": cat, "severity": sev, "file": file, "rule": rule, "title": "t",
            "evidence": evidence, "on_changed_lines": changed}


def test_no_findings_passes():
    assert decide(1, 3, [], [])["decision"] == "PASS"


def test_nits_never_loop():
    r = decide(1, 3, [], [f("P3"), f("P2", rule="naming")])
    assert r["decision"] == "PASS" and len(r["backlog"]) == 2


def test_blocking_requests_fix():
    r = decide(1, 3, [], [f("P0")])
    assert r["decision"] == "FIX" and r["next_round"] == 2


def test_blocker_without_evidence_is_downgraded():
    r = decide(1, 3, [], [f("P0", evidence="  ")])
    assert r["decision"] == "PASS" and r["backlog"][0]["severity"] == "P2"


def test_scope_lock_after_round_one():
    r = decide(2, 3, [{"round": 1, "blocking": []}], [f("P2", changed=False)])
    assert r["decision"] == "PASS" and r["backlog"][0]["scope_locked"]


def test_real_bug_on_unchanged_lines_still_blocks():
    r = decide(2, 3, [{"round": 1, "blocking": []}], [f("P0", changed=False)])
    assert r["decision"] == "FIX"


def test_same_blocker_three_rounds_escalates():
    fp = "functionality|a.ts|null-check"
    hist = [{"round": 1, "blocking": [fp]}, {"round": 2, "blocking": [fp]}]
    r = decide(3, 5, hist, [f()])
    assert r["decision"] == "ESCALATE"


def test_non_decreasing_blockers_escalates():
    hist = [{"round": 1, "blocking": ["x"]}, {"round": 2, "blocking": ["y"]}]
    r = decide(3, 5, hist, [f(rule="z")])
    assert r["decision"] == "ESCALATE"


def test_round_budget():
    r = decide(3, 3, [{"round": 1, "blocking": ["a", "b", "c"]}, {"round": 2, "blocking": ["d", "e"]}], [f()])
    assert r["decision"] == "ESCALATE"
    assert any("budget" in x for x in r["escalation_reasons"])

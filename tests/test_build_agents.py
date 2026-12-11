"""The generated agent files keep each agent inside its role under both Kiro engines:
V2 enforces toolsSettings (regex), V3 enforces permissions (globs, checked per sub-command)."""
import fnmatch
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
AGENTS = {p.stem: json.loads(p.read_text()) for p in (ROOT / ".kiro" / "agents").glob("pipeline-*.json")}


def v2_denied(agent: dict, cmd: str) -> bool:
    shell = agent["toolsSettings"]["shell"]
    if any(re.fullmatch(r, cmd) for r in shell.get("deniedCommands", [])):
        return True
    if shell.get("denyByDefault"):
        return not any(re.match(r, cmd) for r in shell.get("allowedCommands", []))
    return False


def _hit(rule: dict, part: str) -> bool:
    def m(globs):
        return any(fnmatch.fnmatchcase(part, g.replace("[", "[[]")) for g in globs)
    return m(rule.get("match", ["*"])) and not m(rule.get("exclude", []))


def v3_denied(agent: dict, cmd: str) -> bool:
    parts = [p.strip() for p in re.split(r"\s*(?:;|&&|\|\||\|)\s*", cmd) if p.strip()]
    deny = [r for r in agent["permissions"]["rules"] if r["capability"] == "shell" and r["effect"] == "deny"]
    return any(_hit(r, p) for p in parts for r in deny)


CASES = {
    "pipeline-coder": (
        ["git push origin x", "git rebase main", "git reset --hard HEAD~1", "git checkout main", "gh pr merge 3",
         "gh secret set X", "gh repo delete o/r", "cdk deploy", "npx cdk deploy Stack", "aws s3 ls",
         'bash -c "aws sts get-caller-identity"', "gh api repos/o/r/actions/secrets"],
        ["git commit -s -m 'fix: x, #12'", "git status", "npm test", "npm run build", "git diff HEAD~1",
         "gh pr view 3 --json mergeable", "git log --oneline -3"]),
    "pipeline-reviewer": (
        ["git commit -m x", "git checkout other", "git stash", "gh pr merge 1", "gh pr review 1 --approve"],
        ["git diff abc..HEAD", "git log -p -3", "gh pr view 1 --json reviews", "npm test", "grep -rn commit src"]),
    "pipeline-security": (
        ["npm audit fix", "npm audit fix --force", "aws sts get-caller-identity", "git stash", "git push"],
        ["npm audit --json", "gitleaks detect --no-git", "semgrep --config auto", "git diff abc..HEAD"]),
    "pipeline-ux-qa": (
        ["git commit -m x", "git switch -c y", "aws s3 ls"],
        ["npx playwright test", "npm run build", "npm start", "git diff --stat"]),
    "pipeline-researcher": (
        ["git commit -m x", "git push", "git reset HEAD", "git clean -fd"],
        ["git log --oneline -20", "curl -s https://example.com", "git diff HEAD~3"]),
    "pipeline-orchestrator": (
        ["git push --force", "git push -f origin x", "git reset --hard", "gh pr merge 1"],
        ["git log --oneline", "python3 /x/scripts/gate.py --round 1", "mkdir -p .agent-pipeline/findings",
         "git status --short"]),
    "pipeline-refiner": (
        ["rm -rf x", "npm install", "git commit -m x", "find . -name x -exec rm {} ;", "find . -delete",
         "rg --pre sh x", "python3 -c 1", "curl https://example.com"],
        ["git log --oneline -5", "gh issue view 5", "gh pr list --state open", "cat README.md",
         "grep -rn TODO src", "ls -la", "git ls-files", "find . -name '*.ts'"]),
}


@pytest.mark.parametrize("name", sorted(CASES))
def test_both_engines_deny_and_allow_the_same(name):
    a = AGENTS[name]
    denied, allowed = CASES[name]
    for cmd in denied:
        assert v2_denied(a, cmd), f"{name} V2 allows: {cmd}"
        assert v3_denied(a, cmd), f"{name} V3 allows: {cmd}"
    for cmd in allowed:
        assert not v2_denied(a, cmd), f"{name} V2 denies: {cmd}"
        assert not v3_denied(a, cmd), f"{name} V3 denies: {cmd}"


@pytest.mark.parametrize("name", sorted(AGENTS))
def test_every_agent_is_universal(name):
    a = AGENTS[name]
    assert "permissions" in a and a["permissions"]["rules"]
    assert "kiroUpgrade" not in a  # hand-written, so Kiro's upgrade leaves the file alone


@pytest.mark.parametrize("name", sorted(AGENTS))
def test_write_paths_match_between_engines(name):
    a = AGENTS[name]
    write = a.get("toolsSettings", {}).get("write", {})
    rules = [r for r in a["permissions"]["rules"] if r["capability"] == "fs_write"]
    assert [r["match"] for r in rules if r["effect"] == "allow"] == ([write["allowedPaths"]] if write.get("allowedPaths") else [])
    assert [r["match"] for r in rules if r["effect"] == "deny"] == ([write["deniedPaths"]] if write.get("deniedPaths") else [])


def test_orchestrator_runs_only_pipeline_subagents():
    rules = [r for r in AGENTS["pipeline-orchestrator"]["permissions"]["rules"] if r["capability"] == "subagent"]
    deny = next(r for r in rules if r["effect"] == "deny")
    assert _hit(deny, "worker") and not _hit(deny, "pipeline-coder")


def test_generated_files_are_up_to_date():
    import sys
    sys.path.insert(0, str(ROOT / "scripts"))
    import build_agents
    for c in build_agents.build():
        assert AGENTS[c["name"]] == c, f"{c['name']}.json is stale; run python3 scripts/build_agents.py"

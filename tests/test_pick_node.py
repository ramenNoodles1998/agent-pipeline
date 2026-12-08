import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from pick_node import choose, main, parse_version, satisfies  # noqa: E402

ANGULAR = "^22.22.3 || ^24.15.0 || >=26.0.0"


@pytest.mark.parametrize("v,rng,ok", [
    ("22.22.1", ANGULAR, False),
    ("22.22.3", ANGULAR, True),
    ("23.1.0", ANGULAR, False),
    ("24.15.0", ANGULAR, True),
    ("26.0.0", ANGULAR, True),
    ("20.1.0", ">=18", True),
    ("17.9.9", ">=18", False),
    ("22.5.0", "22", True),
    ("23.0.0", "22.x", False),
    ("20.3.0", "~20.3", True),
    ("20.4.0", "~20.3", False),
    ("18.0.0", "18.0.0 - 20", True),
    ("21.0.0", "18.0.0 - 20", False),
    ("20.0.0", ">= 18 < 21", True),
    ("21.0.0", ">=18 <21", False),
    ("22.0.0", "*", True),
    ("21.9.0", ">21", False),
    ("22.0.0", ">21", True),
])
def test_satisfies(v, rng, ok):
    assert satisfies(parse_version(v), rng) is ok


def test_choose_prefers_current_major():
    cands = [(parse_version(v), lts) for v, lts in
             [("22.22.3", True), ("22.23.5", True), ("24.15.0", True), ("26.1.0", False)]]
    assert choose(parse_version("22.22.1"), cands, [{"range": ANGULAR}]) == (22, 23, 5)


def test_choose_falls_back_to_newest_lts():
    cands = [(parse_version("24.15.0"), True), (parse_version("26.1.0"), False)]
    assert choose(parse_version("20.0.0"), cands, [{"range": ">=24"}]) == (24, 15, 0)


def _repo(tmp_path, cli_engines=ANGULAR, root_engines=None):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    app = tmp_path / "web"
    (app / "node_modules/@angular/cli").mkdir(parents=True)
    pj = {"name": "web"} | ({"engines": {"node": root_engines}} if root_engines else {})
    (app / "package.json").write_text(json.dumps(pj))
    (app / "node_modules/@angular/cli/package.json").write_text(json.dumps({"engines": {"node": cli_engines}}))
    subprocess.run(["git", "-C", str(tmp_path), "add", "web/package.json"], check=True)
    return tmp_path


def _index(tmp_path, versions):
    f = tmp_path / "index.json"
    f.write_text(json.dumps([{"version": f"v{v}", "lts": lts, "files": ["linux-x64"]} for v, lts in versions]))
    return str(f)


def _run(capsys, *args):
    assert main(list(args)) == 0
    return json.loads(capsys.readouterr().out)


def test_ok_when_current_fits(tmp_path, capsys):
    repo = _repo(tmp_path)
    out = _run(capsys, "--repo", str(repo), "--current", "v22.23.5", "--cache", str(tmp_path / "c"))
    assert out["ok"] is True


def test_reads_enforcing_cli_and_tracked_engines(tmp_path, capsys):
    """MUTATION GUARD: dropping either source makes the 24.x pick or the 'need' list wrong."""
    repo = _repo(tmp_path, root_engines=">=24")
    idx = _index(tmp_path, [("22.23.5", True), ("24.15.0", True), ("24.16.0", True)])
    out = _run(capsys, "--repo", str(repo), "--current", "v22.22.1", "--index", idx,
               "--cache", str(tmp_path / "c"))
    assert {n["source"] for n in out["need"]} == {"web/package.json",
                                                  "web/node_modules/@angular/cli/package.json"}
    assert out["pick"] == "24.16.0" and out["cached"] is None


def test_uses_cached_install_without_network(tmp_path, capsys):
    repo = _repo(tmp_path)
    cache = tmp_path / "c"
    (cache / "node-v22.23.5-linux-x64/bin").mkdir(parents=True)
    (cache / "node-v22.23.5-linux-x64/bin/node").write_text("")
    out = _run(capsys, "--repo", str(repo), "--current", "v22.22.1", "--cache", str(cache),
               "--index", "/nonexistent")
    assert out["pick"] == "22.23.5" and out["cached"].endswith("node-v22.23.5-linux-x64")


def test_no_fit_reports_error(tmp_path, capsys):
    repo = _repo(tmp_path)
    idx = _index(tmp_path, [("22.22.1", True)])
    out = _run(capsys, "--repo", str(repo), "--current", "v22.22.1", "--index", idx,
               "--cache", str(tmp_path / "c"))
    assert out["pick"] is None and "no Node release" in out["error"]


def test_untracked_package_json_is_ignored(tmp_path, capsys):
    repo = _repo(tmp_path)
    (repo / "scratch").mkdir()
    (repo / "scratch/package.json").write_text(json.dumps({"engines": {"node": ">=99"}}))
    out = _run(capsys, "--repo", str(repo), "--current", "v22.23.5", "--cache", str(tmp_path / "c"))
    assert out["ok"] is True

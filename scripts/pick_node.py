#!/usr/bin/env python3
"""Decide whether the Node on PATH can build and test this repo, and if not which to use.

agent-run calls this before a run so the agents don't discover mid-run that the
toolchain refuses the system Node (Angular CLI exits 3 below its engines range) and
each download their own copy into /tmp.

Requirements come from what the repo declares and what is enforced at runtime:
  - .nvmrc / .node-version at the repo root (numeric values only; "lts/*" is skipped)
  - engines.node of every git-tracked package.json outside node_modules
  - engines.node of installed CLIs that refuse to start outside it (ENFORCING)

Prints one JSON object:
  {"ok": true,  "current": "22.23.5", "need": [...]}                  nothing to do
  {"ok": false, "current": "22.22.1", "need": [...], "pick": "22.23.5", "cached": "/path" | null}
  {"ok": false, ..., "pick": null, "error": "..."}                     no version fits
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

# Packages that check process.version themselves and exit when it is out of range.
ENFORCING = ["@angular/cli"]
INDEX_URL = "https://nodejs.org/dist/index.json"

Version = tuple[int, int, int]


def parse_version(s: str) -> Version | None:
    m = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", s.strip())
    return (int(m[1]), int(m[2]), int(m[3])) if m else None


def _partial(s: str) -> list[int | None]:
    """'22' -> [22, None, None]; '22.x' -> same; '22.3.1' -> [22, 3, 1]."""
    parts = s.lstrip("v=").split(".")
    out: list[int | None] = []
    for p in parts[:3]:
        p = p.split("-")[0]  # drop prerelease tags
        out.append(None if p in ("x", "X", "*", "") else int(p))
    while len(out) < 3:
        out.append(None)
    return out


def _floor(p: list[int | None]) -> Version:
    return tuple(x or 0 for x in p)  # type: ignore[return-value]


def _comparators(token: str) -> list[tuple[str, Version]]:
    """One range token -> list of (op, version) comparators that must all hold."""
    m = re.fullmatch(r"(\^|~|>=|<=|>|<|=)?\s*(.+)", token)
    op, rest = (m[1] or ""), m[2]
    p = _partial(rest)
    lo = _floor(p)
    if op in (">=", ">", "<=", "<", "="):
        if None not in p:
            return [("==" if op == "=" else op, lo)]
        hi = _bump(p)  # a partial version is the x-range [lo, hi)
        return {">=": [(">=", lo)], "<": [("<", lo)], ">": [(">=", hi)],
                "<=": [("<", hi)], "=": [(">=", lo), ("<", hi)]}[op]
    if op == "^":
        if p[0]:
            hi = (p[0] + 1, 0, 0)
        elif p[1]:
            hi = (0, p[1] + 1, 0)
        else:
            hi = (0, 0, (p[2] or 0) + 1)
        return [(">=", lo), ("<", hi)]
    if op == "~":
        hi = (p[0], (p[1] or 0) + 1, 0) if p[1] is not None else ((p[0] or 0) + 1, 0, 0)
        return [(">=", lo), ("<", hi)]
    if None in p:  # bare x-range: 22, 22.x, *
        if p[0] is None:
            return []
        return [(">=", lo), ("<", _bump(p))]
    return [("==", lo)]


def _bump(p: list[int | None]) -> Version:
    if p[1] is None:
        return ((p[0] or 0) + 1, 0, 0)
    return (p[0], p[1] + 1, 0)  # type: ignore[return-value]


def satisfies(v: Version, rng: str) -> bool:
    """npm-style range check covering ||, hyphen ranges, ^ ~ >= > <= < = and x-ranges."""
    for alt in rng.split("||"):
        alt = alt.strip()
        if alt in ("", "*", "x", "latest"):
            return True
        h = re.fullmatch(r"(\S+)\s+-\s+(\S+)", alt)
        if h:
            comps = [(">=", _floor(_partial(h[1])))]
            hp = _partial(h[2])
            comps += [("<", _bump(hp))] if None in hp else [("<=", _floor(hp))]
        else:
            alt = re.sub(r"(\^|~|>=|<=|>|<|=)\s+", r"\1", alt)
            comps = [c for tok in alt.split() for c in _comparators(tok)]
        if all(_cmp(v, op, w) for op, w in comps):
            return True
    return False


def _cmp(v: Version, op: str, w: Version) -> bool:
    return {">=": v >= w, ">": v > w, "<=": v <= w, "<": v < w, "==": v == w}[op]


def requirements(repo: Path) -> list[dict]:
    need: list[dict] = []
    for name in (".nvmrc", ".node-version"):
        f = repo / name
        if f.is_file():
            text = f.read_text().strip()
            val = text.splitlines()[0].strip() if text else ""
            if re.fullmatch(r"v?\d+(\.\d+){0,2}", val):
                need.append({"source": name, "range": val.lstrip("v")})
    try:
        tracked = subprocess.run(["git", "-C", str(repo), "ls-files", "-z", "*package.json"],
                                 capture_output=True, text=True, check=True).stdout.split("\0")
    except (OSError, subprocess.CalledProcessError):
        tracked = []
    for rel in sorted(t for t in tracked if t.endswith("package.json") and "node_modules/" not in t):
        pj = repo / rel
        try:
            data = json.loads(pj.read_text())
        except (OSError, ValueError):
            continue
        rng = (data.get("engines") or {}).get("node")
        if isinstance(rng, str) and rng.strip():
            need.append({"source": rel, "range": rng.strip()})
        for pkg in ENFORCING:
            dep = pj.parent / "node_modules" / pkg / "package.json"
            try:
                rng = (json.loads(dep.read_text()).get("engines") or {}).get("node")
            except (OSError, ValueError):
                continue
            if isinstance(rng, str) and rng.strip():
                need.append({"source": str(dep.relative_to(repo)), "range": rng.strip()})
    return need


def choose(current: Version | None, candidates: list[tuple[Version, bool]], need: list[dict]) -> Version | None:
    """Pick a version satisfying every requirement: same major as the current Node if one fits
    (least surprise), else the newest LTS, else the newest of any kind. candidates: (version, is_lts)."""
    fits = [(v, lts) for v, lts in candidates if all(satisfies(v, n["range"]) for n in need)]
    if not fits:
        return None
    if current:
        same = [v for v, _ in fits if v[0] == current[0]]
        if same:
            return max(same)
    lts = [v for v, is_lts in fits if is_lts]
    return max(lts) if lts else max(v for v, _ in fits)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=".")
    ap.add_argument("--current", help="current Node version (default: node --version)")
    ap.add_argument("--cache", default=os.path.expanduser("~/.cache/agent-run/node"))
    ap.add_argument("--platform", default="linux-x64", help="e.g. linux-x64, linux-arm64")
    ap.add_argument("--index", help="path to a nodejs.org index.json (default: download it)")
    a = ap.parse_args(argv)

    cur_s = a.current
    if cur_s is None:
        try:
            cur_s = subprocess.run(["node", "--version"], capture_output=True, text=True).stdout
        except OSError:
            cur_s = ""
    current = parse_version(cur_s or "")
    need = requirements(Path(a.repo))
    out: dict = {"current": ".".join(map(str, current)) if current else None, "need": need}

    if not need or (current and all(satisfies(current, n["range"]) for n in need)):
        print(json.dumps({"ok": True, **out}))
        return 0

    # A cached install that fits needs no network.
    cache = Path(a.cache)
    cached = []
    for d in cache.glob(f"node-v*-{a.platform}") if cache.is_dir() else []:
        v = parse_version(d.name.split("-")[1])
        if v and (d / "bin" / "node").exists():
            cached.append((v, True))
    pick = choose(current, cached, need)
    if pick:
        path = cache / f"node-v{'.'.join(map(str, pick))}-{a.platform}"
        print(json.dumps({"ok": False, **out, "pick": ".".join(map(str, pick)), "cached": str(path)}))
        return 0

    try:
        if a.index:
            index = json.loads(Path(a.index).read_text())
        else:
            with urllib.request.urlopen(INDEX_URL, timeout=30) as r:
                index = json.load(r)
    except (OSError, ValueError) as e:
        print(json.dumps({"ok": False, **out, "pick": None, "error": f"cannot read {INDEX_URL}: {e}"}))
        return 0
    candidates = [(v, bool(e.get("lts"))) for e in index
                  if (v := parse_version(e.get("version", ""))) and a.platform in e.get("files", [])]
    pick = choose(current, candidates, need)
    if not pick:
        ranges = "; ".join(f"{n['source']}: {n['range']}" for n in need)
        print(json.dumps({"ok": False, **out, "pick": None, "error": f"no Node release satisfies {ranges}"}))
        return 0
    print(json.dumps({"ok": False, **out, "pick": ".".join(map(str, pick)), "cached": None}))
    return 0


if __name__ == "__main__":
    sys.exit(main())

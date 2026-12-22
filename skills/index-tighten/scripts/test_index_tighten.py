#!/usr/bin/env python3
"""Self-test for index_tighten.py on a synthetic fixture. Stdlib only, no repo needed.

  python3 test_index_tighten.py        # no arguments; --help prints this

Exit codes: 0 pass, 1 fail.
"""

import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

if "--help" in sys.argv or "-h" in sys.argv:
    print(__doc__)
    sys.exit(0)

HERE = Path(__file__).resolve().parent
TOOL = HERE / "index_tighten.py"
LINK = re.compile(r"\]\(([^)\s]+)\)")


def run(cwd, *args):
    r = subprocess.run([sys.executable, str(TOOL), *args, "--json"], cwd=cwd, capture_output=True, text=True)
    return r.returncode, (json.loads(r.stdout) if r.stdout.strip() else None), r.stderr


def links(root):
    return {m for p in root.rglob("*.md") for m in LINK.findall(p.read_text())}


def fixture(root):
    lines = ["---", "name: index-demo", "description: demo", "---", "", "Paths: relative.", "", "# Demo", "",
             "## Pinned now", ""]
    lines += [f"- [Now {i}](now-{i}.md) -- short" for i in range(3)]
    for sec in ("Alpha", "Beta", "Gamma"):
        lines += ["", f"## {sec}", ""]
        for i in range(12):
            long = "; ".join(f"clause {k} with `code; inside` and [a link](x-{k}.md)" for k in range(8))
            lines.append(f"- [{sec} item {i}](docs/{sec.lower()}-{i}.md) -- {long}; next: [handoff](h-{sec}-{i}.md)")
        for n in (1, 2, 3):
            lines.append(f"- [{sec} work iter {n}](iters/{sec.lower()}-work-iter{n}.md) -- iteration {n}")
        lines.append(f"- [{sec} item 0](docs/{sec.lower()}-0.md) -- dup")
        lines.append(lines[-2])  # exact duplicate
    (root / "index-demo.md").write_text("\n".join(lines) + "\n")
    (root / "index-tighten.json").write_text(json.dumps({
        "indexes": [{
            "glob": "index-*.md", "max_bytes": 4000, "max_entries": 30, "max_hook_chars": 120,
            "supersede_pattern": r"^(?P<stem>.+)-iter(?P<n>\d+)\.md$",
            "pinned_sections": ["pinned"], "carry_lines": ["^Paths:"],
        }]
    }))


def main():
    fails = []

    def expect(cond, msg):
        if not cond:
            fails.append(msg)

    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        fixture(root)
        before = links(root)
        original = (root / "index-demo.md").read_text()

        code, rep, err = run(root, "check")
        expect(code == 1 and rep["over"] == 1, f"check should flag 1 over, got {code} {err}")

        code, rep, err = run(root, "plan")
        expect((root / "index-demo.md").read_text() == original, "plan must not write")
        ops = {a["op"] for a in rep["indexes"][0]["actions"]}
        expect({"dedupe", "supersede", "trim"} <= ops, f"plan ops {ops}")

        code, rep, err = run(root, "apply")
        expect(code in (0, 1), f"apply exit {code}: {err}")
        after = links(root)
        expect(before <= after, f"lost links: {sorted(before - after)[:5]}")
        idx = (root / "index-demo.md").read_text()
        expect("work-iter3.md" in idx and "work-iter1.md" not in idx, "supersede keeps only the newest iteration")
        expect("Now 0" in idx and "## Pinned now" in idx, "pinned section stays")
        for ln in idx.splitlines():
            if ln.endswith(".md)") and " ... " in ln:
                expect(ln.count("[") == ln.count("]") and ln.count("`") % 2 == 0, f"trim broke markup: {ln}")
        archive = root / "index-demo-archive.md"
        sidecar = root / "index-demo-full-hooks.md"
        expect(archive.exists() and "work-iter1.md" in archive.read_text(), "archive holds old iterations")
        expect(sidecar.exists() and "clause 7" in sidecar.read_text(), "sidecar holds full hooks")
        expect("Paths: relative." in sidecar.read_text(), "carry_lines copied")

        def snap():
            return {p.name: p.read_text() for p in root.glob("*.md")}

        first = snap()
        run(root, "apply")
        expect(snap() == first, "second apply must change nothing")
        run(root, "apply", "--force")
        forced = snap()
        run(root, "apply", "--force")
        expect(snap() == forced, "apply --force must reach a fixed point")
        expect(links(root) >= before, "forced runs lost links")

    # a flat index that only trims: a tighter budget re-trims lines that are already trimmed
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        flat, cfg, sidecar = root / "index-flat.md", root / "index-tighten.json", root / "index-flat-full-hooks.md"
        full = [f"- [Item {i}](item-{i}.md) -- " + ", ".join(f"fact {k} of {i}" for k in range(30)) for i in range(6)]
        flat.write_text("# Flat\n\n" + "\n".join(full) + "\n")

        def at(limit):
            cfg.write_text(json.dumps({"indexes": [{"glob": "index-flat.md", "max_bytes": 200,
                                                    "max_hook_chars": limit, "ops": ["trim"]}]}))
            code, _, err = run(root, "apply")
            expect(code in (0, 1), f"trim at {limit} exit {code}: {err}")
            return flat.read_text().splitlines(), sidecar.read_text().splitlines()

        at(200)
        idx, side = at(100)
        expect(all(ln not in idx for ln in full) and max(map(len, idx)) < 140, "re-trim shortens the lines")
        expect(all(ln in side for ln in full), "re-trim must keep the full text in the sidecar")
        expect(sum(ln.startswith("- ") for ln in side) == len(full), "re-trim adds no partial copies")

        # a trimmed line edited since then: the edit and the old full text both survive
        edited = "- [Item 0](item-0.md) -- edited status, " + "more words here, " * 8 + "tail ..."
        flat.write_text(flat.read_text().replace(next(ln for ln in idx if "item-0.md" in ln), edited))
        _, side = at(100)
        expect(edited in side and full[0] in side, "edited trimmed line and old full text both kept")

    # content checks: a cut-off entry, a link to an older iteration, one trim mark, readable pointers
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        (root / "iters").mkdir()
        for n in (1, 2, 3):
            (root / "iters" / f"work-iter{n}.md").write_text("x\n")
        (root / "index-tighten.json").write_text(json.dumps({"indexes": [{
            "glob": "index-*.md", "max_bytes": 900, "max_hook_chars": 60, "min_section_entries": 3,
            "supersede_pattern": r"^(?P<stem>.+)-iter(?P<n>\d+)\.md$"}]}))
        idx = root / "index-c.md"
        idx.write_text("# C\n\n- [Cut off -- iter\n- [Work](iters/work-iter2.md) and [old](iters/work-iter1.md)\n"
                       "- [ ] a task\n- `a[0` in code\n- `[text](url)` example, [`code`](gone.md)\n")
        code, rep, err = run(root, "check")
        row = rep["indexes"][0]
        expect(row["broken_entries"] == ["- [Cut off -- iter"], f"broken entries: {row['broken_entries']}")
        expect(row["dead_links"] == ["gone.md"], f"dead links: {row['dead_links']}")
        expect(row["stale_iterations"] == [{"link": "iters/work-iter2.md", "newest": 3}],
               f"stale iterations: {row['stale_iterations']}")
        (root / "iters" / "work-iter3.md").write_text(
            "---\nname: work-iter3\ndescription: \"third pass, all done\"\n---\n")
        lead = "- [Work iter 2](iters/work-iter2.md) -- second pass"
        for body, want, left in (
                (lead, "- [Work iter 3](iters/work-iter3.md) -- third pass, all done", 0),
                ("- [Work iter 2](iters/work-iter2.md)", "- [Work iter 3](iters/work-iter3.md)", 0),
                ("- [Doc](doc.md) -- see [iter 2](iters/work-iter2.md)", None, 1)):
            idx.write_text(f"# C\n\n{body}\n")
            run(root, "refresh")
            expect(body in idx.read_text(), "refresh without --apply must not write")
            _, rep, err = run(root, "refresh", "--apply")
            expect((want or body) in idx.read_text().splitlines(), f"refresh of {body!r}: {idx.read_text()} {err}")
            expect(sum(len(r["manual"]) for r in rep["indexes"]) == left, f"manual count for {body!r}")
        expect(lead in (root / "index-c-archive.md").read_text(), "refresh archives the old line")
        label = "a very long label that says everything about the work and then some more " * 2
        idx.write_text("# C\n\n## Big\n\n" + "\n".join(
            f"- [{label}{i}](b{i}.md) -- " + "word " * 11 + "... tail" for i in range(5))
            + "\n\n## Small\n\n- [S](s.md) -- s\n")
        run(root, "apply")
        after = idx.read_text()
        expect("nested index: a very" in after and "nested index: ..." not in after, f"pointer hook: {after[-300:]}")
        expect("... ..." not in "".join(p.read_text() for p in root.glob("index-c*.md")), "doubled trim mark")

    if fails:
        for f in fails:
            print(f"FAIL {f}")
        sys.exit(1)
    print("PASS")


if __name__ == "__main__":
    main()

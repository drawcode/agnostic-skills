#!/usr/bin/env python3
"""Keep markdown indexes small and cheap to load, deterministically.

Measures every index a config names. When one is over its budget, tightens it in a fixed order
until it is back under a target (budget x target_ratio), and stops at the first step that is
enough:

  dedupe     drop exact duplicate entry lines (same link, different text is only reported)
  supersede  entries pointing at an older iteration of a doc (`<stem>-iter<N>.md`, the pattern is
             config) move to the archive; only the highest N stays. So do entries matching
             `superseded_marker`.
  trim       a hook longer than max_hook_chars is cut at the last top-level `;` / `,` / space that
             fits, keeps its last link, and ends ` ...`; the full line goes to a sidecar file
  nest       the biggest level-2 sections move to child indexes; the section keeps a pointer line
  group      a flat list is nested by a key read off each entry (`group_key` regexes, default a
             leading `Label:`); groups of `min_section_entries` or more become child indexes
  overflow   opt-in, for newest-first lists: keep the first `overflow_keep` entries, move the
             rest to the archive

Nothing is deleted. Before writing, every non-blank line of the original must still be present
verbatim in the index, its archive, its sidecar or a child (headings by text); if not, nothing is
written and the exit is 3. Same input, same output: no clocks, no randomness, sorted globs.

Exit codes: 0 fine or done, 1 over budget, 2 bad config or input, 3 verify failed (nothing written).

Usage:
  index_tighten.py check [--config F] [--root D] [--only GLOB] [--json]
  index_tighten.py plan  [--config F] [--root D] [--only GLOB] [--force] [--json]
  index_tighten.py apply [--config F] [--root D] [--only GLOB] [--force] [--json]
  index_tighten.py refresh [--apply] [--config F] [--root D] [--only GLOB] [--json]

  check  measure only; lists over-budget indexes, dead links, broken entries (a `- [label` whose
         link was cut off) and stale iterations (newest linked `-iterN` is older than one on disk)
  plan   what apply would do; writes nothing
  apply  write it; only indexes over budget unless --force
  refresh  point an entry that leads with a stale iteration at the newest one on disk: bumps the
         number in its label, takes the hook from the new file's `description`, moves the old line
         to the archive. A stale link elsewhere in a line is only listed (`manual`). Dry run
         unless --apply

Config: --config, else $INDEX_TIGHTEN_CONFIG, else the first `index-tighten.json` or
`.index-tighten.json` found walking up from the current directory. Every path in it is relative
to the config file's folder (or `root` in it, or --root). See `profiles/example.json`.

Output: TSV on stdout (or one JSON object with --json), progress on stderr. Paths printed are
relative to the root.

Exit: 0 within budget (check) or done (plan/apply); 1 over budget (check) or still over after
plan/apply; 2 bad config or input; 3 verify failed, nothing written.
"""

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

CONFIG_NAMES = ("index-tighten.json", ".index-tighten.json")
OPS_ALL = ("dedupe", "supersede", "trim", "nest", "group", "overflow")
DEFAULTS = {
    "max_bytes": 12000,
    "max_entries": 80,
    "max_hook_chars": 240,
    "target_ratio": 0.8,
    "ops": ["dedupe", "supersede", "trim", "nest", "group"],
    "hook_sep": " -- ",
    "supersede_pattern": None,
    "superseded_marker": None,
    "keep_last_link": True,
    "archive_file": "{stem}-archive.md",
    "full_hooks_file": "{stem}-full-hooks.md",
    "child_file": "{stem}-{slug}.md",
    "nest_level": 2,
    "min_section_entries": 5,
    "pinned_sections": [],
    "group_key": [r"^[-*]\s+(?:\*\*)?(?P<key>[A-Za-z][^\[\]:*`]{1,40}?)(?:\*\*)?:\s"],
    "group_max_share": 0.6,
    "overflow_keep": 40,
    "carry_lines": [],
}
MARKER_KEY = "index_tighten"
TRIM_MARK = " ..."

FENCE_RE = re.compile(r"^\s*(```|~~~)")
HEAD_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*$")
ENTRY_RE = re.compile(r"^[-*]\s+\S")
LINK_RE = re.compile(r"\[((?:[^\[\]]|\[[^\[\]]*\])*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")


def log(msg):
    print(msg, file=sys.stderr)


def die(msg, code=2):
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(code)


# ---------------------------------------------------------------- parse / serialize


class Item:
    __slots__ = ("kind", "lines", "under")

    def __init__(self, kind, lines, under):
        self.kind = kind  # entry | text
        self.lines = lines
        self.under = under  # nearest heading text above it

    @property
    def key(self):
        m = LINK_RE.search(self.lines[0])
        return m.group(2) if m else self.lines[0].strip()

    @property
    def title(self):
        m = LINK_RE.search(self.lines[0])
        t = m.group(1) if m else self.lines[0].lstrip("-* ")
        return t.replace("**", "").strip()

    def is_blank(self):
        return self.kind == "text" and len(self.lines) == 1 and not self.lines[0].strip()


class Section:
    __slots__ = ("heading", "items")

    def __init__(self, heading, items=None):
        self.heading = heading  # the heading line, or None for the preamble
        self.items = items or []

    @property
    def title(self):
        return HEAD_RE.match(self.heading).group(2) if self.heading else ""

    def entries(self):
        return [i for i in self.items if i.kind == "entry"]


class Doc:
    def __init__(self, frontmatter, sections, trailing_nl):
        self.frontmatter = frontmatter
        self.sections = sections
        self.trailing_nl = trailing_nl

    def lines(self):
        out = []
        for s in self.sections:
            if s.heading is not None:
                out.append(s.heading)
            for it in s.items:
                out.extend(it.lines)
        return out

    def text(self):
        body = "\n".join(self.lines())
        return self.frontmatter + body + ("\n" if self.trailing_nl else "")

    def entries(self):
        return [e for s in self.sections for e in s.entries()]


def split_frontmatter(text):
    if not text.startswith("---\n"):
        return "", text
    end = text.find("\n---\n", 3)
    if end < 0:
        return "", text
    return text[: end + 5], text[end + 5 :]


def frontmatter_value(text, key):
    fm, _ = split_frontmatter(text)
    m = re.search(rf"^\s*{re.escape(key)}:\s*(.+?)\s*$", fm, re.M)
    return m.group(1).strip("\"'") if m else None


def parse(text, nest_level):
    fm, body = split_frontmatter(text)
    trailing_nl = body.endswith("\n")
    lines = body[:-1].split("\n") if trailing_nl else body.split("\n")
    if lines == [""]:
        lines = []
    sections = [Section(None)]
    under = ""
    i, n = 0, len(lines)
    while i < n:
        line = lines[i]
        cur = sections[-1]
        if FENCE_RE.match(line):
            j = i + 1
            while j < n and not FENCE_RE.match(lines[j]):
                j += 1
            cur.items.append(Item("text", lines[i : j + 1], under))
            i = j + 1
            continue
        if line.lstrip().lower().startswith("<details"):
            depth, j = 0, i
            while j < n:
                depth += lines[j].lower().count("<details") - lines[j].lower().count("</details")
                if depth <= 0:
                    break
                j += 1
            cur.items.append(Item("text", lines[i : j + 1], under))
            i = j + 1
            continue
        m = HEAD_RE.match(line)
        if m:
            under = m.group(2)
            if len(m.group(1)) == nest_level:
                sections.append(Section(line))
            else:
                cur.items.append(Item("text", [line], under))
            i += 1
            continue
        if ENTRY_RE.match(line):
            j = i + 1
            while j < n and lines[j][:1] in (" ", "\t") and lines[j].strip():
                j += 1
            cur.items.append(Item("entry", lines[i:j], under))
            i = j
            continue
        cur.items.append(Item("text", [line], under))
        i += 1
    return Doc(fm, sections, trailing_nl)


def tidy(section):
    """Collapse runs of blank lines left behind by moved entries; drop trailing blanks
    except one separator before the next heading."""
    out = []
    for it in section.items:
        if it.is_blank() and out and out[-1].is_blank():
            continue
        out.append(it)
    section.items = out


# ---------------------------------------------------------------- config


def find_config(explicit):
    if explicit:
        return Path(explicit).expanduser().resolve()
    env = os.environ.get("INDEX_TIGHTEN_CONFIG")
    if env:
        return Path(env).expanduser().resolve()
    d = Path.cwd().resolve()
    for p in [d, *d.parents]:
        for name in CONFIG_NAMES:
            if (p / name).is_file():
                return p / name
    return None


def load_config(path):
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        die(f"cannot read config {path.name}: {e}")
    if not isinstance(cfg.get("indexes"), list) or not cfg["indexes"]:
        die("config needs a non-empty `indexes` list")
    for r in cfg["indexes"]:
        if "glob" not in r:
            die("every `indexes` rule needs a `glob`")
        for op in r.get("ops", []):
            if op not in OPS_ALL:
                die(f"unknown op {op!r}; known: {', '.join(OPS_ALL)}")
    return cfg


_GLOB_CACHE = {}


def glob_match(rel, pattern):
    """Path glob on a root-relative posix path: `*` and `?` stay inside one folder, `**` spans any."""
    rx = _GLOB_CACHE.get(pattern)
    if rx is None:
        out, i = [], 0
        while i < len(pattern):
            if pattern.startswith("**/", i):
                out.append("(?:.*/)?")
                i += 3
            elif pattern.startswith("**", i):
                out.append(".*")
                i += 2
            elif pattern[i] == "*":
                out.append("[^/]*")
                i += 1
            elif pattern[i] == "?":
                out.append("[^/]")
                i += 1
            else:
                out.append(re.escape(pattern[i]))
                i += 1
        rx = _GLOB_CACHE[pattern] = re.compile("".join(out) + r"\Z")
    return bool(rx.match(rel))


def rule_for(rel, cfg):
    for r in cfg["indexes"]:
        if glob_match(rel, r["glob"]) and not any(glob_match(rel, x) for x in r.get("exclude", [])):
            merged = dict(DEFAULTS)
            merged.update(cfg.get("defaults", {}))
            merged.update({k: v for k, v in r.items() if k not in ("glob", "exclude")})
            return merged
    return None


def companion(rule, key, path, slug="", root=None):
    rel_dir = path.parent.relative_to(root).as_posix() if root else path.parent.name
    dir_slug = re.sub(r"[^A-Za-z0-9]+", "-", rel_dir).strip("-").lower() or "root"
    name = rule[key].format(stem=path.stem, slug=slug, dir=dir_slug)
    if "/" in name or "\\" in name:
        die(f"`{key}` must be a bare file name (same folder as the index, so links still resolve): {name}")
    return path.parent / name


def tracked_files(root):
    try:
        out = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z"], capture_output=True, check=True
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        log("note: not a git checkout; tracked_only ignored")
        return None
    return {p for p in out.decode("utf-8", "replace").split("\0") if p}


def walk_files(root):
    """Every file under root, skipping dot-folders (.git and friends)."""
    out = []
    for d, dirs, names in os.walk(root):
        dirs[:] = sorted(x for x in dirs if not x.startswith("."))
        rel_d = Path(d).relative_to(root).as_posix()
        out.extend(n if rel_d == "." else f"{rel_d}/{n}" for n in names)
    return out


def discover(root, cfg, only):
    candidates = tracked_files(root) if cfg.get("tracked_only") else None
    if candidates is None:
        candidates = walk_files(root)
    found = {}
    for rel in sorted(candidates):
        if not rel.endswith(".md") or (only and not glob_match(rel, only)):
            continue
        rule = rule_for(rel, cfg)
        p = root / rel
        if rule and p.is_file():
            found[rel] = (p, rule)
    # companions (archives, sidecars) are cold storage, never indexes themselves
    companions = set()
    for rel, (p, rule) in found.items():
        for key in ("archive_file", "full_hooks_file"):
            companions.add(companion(rule, key, p, root=root).relative_to(root).as_posix())
    out = []
    for rel, (p, rule) in sorted(found.items()):
        if rel in companions:
            continue
        role = frontmatter_value(p.read_text(encoding="utf-8", errors="replace"), MARKER_KEY)
        if role in ("archive", "full-hooks"):
            continue
        out.append((rel, p, rule))
    return out


# ---------------------------------------------------------------- measure


def measure(text, doc, rule, bpt):
    b = len(text.encode("utf-8"))
    e = len(doc.entries())
    over = b > rule["max_bytes"] or e > rule["max_entries"]
    return {"bytes": b, "tokens": b // bpt, "entries": e, "over": over}


def within_target(text, doc, rule):
    r = rule["target_ratio"]
    return len(text.encode("utf-8")) <= rule["max_bytes"] * r and len(doc.entries()) <= rule["max_entries"] * r


def dead_links(path, text, root, link_roots):
    dead = []
    text = re.sub(r"`[^`\n]*`", "", text)  # an example link inside a code span is not a link
    for _, target in LINK_RE.findall(text):
        if re.match(r"^[a-z][a-z0-9+.-]*:", target, re.I) or target.startswith("#"):
            continue
        t = target.split("#", 1)[0]
        if not t:
            continue
        bases = [path.parent] + [(root / lr) for lr in link_roots]
        if not any((b / t).exists() for b in bases):
            dead.append(target)
    return sorted(set(dead))


def broken_entries(doc):
    """Entries that open a `[label` and never close it into a link: the target is lost."""
    out = []
    for e in doc.entries():
        text = "\n".join(e.lines)
        body = re.sub(r"`[^`]*`", "", text)
        if re.match(r"[-*]\s+(?:\*\*)?\[(?![ xX]\])", body) and body.count("[") > body.count("]"):
            out.append(e.lines[0])
    return out


def stale_iterations(path, text, rule, root, link_roots):
    """Links whose stem has a newer iteration on disk than the newest one this file links."""
    if not rule["supersede_pattern"]:
        return []
    pat = re.compile(rule["supersede_pattern"])
    newest = {}
    for _, target in LINK_RE.findall(text):
        t = target.split("#", 1)[0]
        m = pat.search(os.path.basename(t))
        if not m or re.match(r"^[a-z][a-z0-9+.-]*:", t, re.I):
            continue
        for b in [path.parent] + [(root / lr) for lr in link_roots]:
            if (b / t).exists():
                k = ((b / t).resolve().parent, m.group("stem"))
                newest[k] = max(newest.get(k, (-1, "")), (int(m.group("n")), target))
                break
    out = []
    for (folder, stem), (n, target) in newest.items():
        top = max((int(m.group("n")) for m in (pat.search(q.name) for q in folder.iterdir())
                   if m and m.group("stem") == stem), default=n)
        if top > n:
            out.append({"link": target, "newest": top})
    return sorted(out, key=lambda x: x["link"])


# ---------------------------------------------------------------- trim


def cut_points(s):
    """Indexes in s where a clause can end at top level: outside links, parens, code and bold."""
    sq = par = 0
    tick = bold = False
    cuts = []
    i = 0
    while i < len(s):
        c = s[i]
        if c == "`":
            tick = not tick
        elif not tick:
            if s.startswith("**", i):
                bold = not bold
                i += 2
                continue
            if c == "[":
                sq += 1
            elif c == "]":
                sq = max(0, sq - 1)
            elif c == "(":
                par += 1
            elif c == ")":
                par = max(0, par - 1)
            elif not sq and not par and not bold:
                if c in ";," and s[i + 1 : i + 2] == " ":
                    cuts.append((i, 0))
                elif c == " ":
                    cuts.append((i, 1))
        i += 1
    return cuts


def split_hook(line, sep):
    """Split an entry's first line into head and hook at the first top-level separator."""
    sq = par = 0
    i = 0
    while i < len(line):
        c = line[i]
        if c == "[":
            sq += 1
        elif c == "]":
            sq = max(0, sq - 1)
        elif c == "(":
            par += 1
        elif c == ")":
            par = max(0, par - 1)
        elif not sq and not par and line.startswith(sep, i):
            return line[:i], line[i + len(sep) :]
        i += 1
    return None, None


def trim_hook(hook, limit, keep_last_link):
    if len(hook) <= limit:
        return None
    tail = ""
    if keep_last_link:
        links = list(LINK_RE.finditer(hook))
        if links and len(links[-1].group(0)) <= limit // 2:
            tail = links[-1].group(0)
    budget = limit - len(TRIM_MARK) - (len(tail) + 1 if tail else 0)
    fits = [(i, kind) for i, kind in cut_points(hook) if i <= budget]
    clause = [i for i, kind in fits if kind == 0]
    space = [i for i, kind in fits if kind == 1]
    cut = clause[-1] if clause and clause[-1] >= budget // 2 else (space[-1] if space else None)
    if cut is None:
        cut = clause[-1] if clause else None
    if not cut:
        return None
    head = hook[:cut].rstrip(" ;,")
    while head.endswith(TRIM_MARK.strip()):  # already trimmed once: keep one mark, not two
        head = head[: -len(TRIM_MARK.strip())].rstrip(" ;,")
    if not head:
        return None
    if tail and tail in head:
        tail = ""
    return head + TRIM_MARK + (" " + tail if tail else "")


def is_trim_of(short, full, sep):
    """True when `short` is a line this tool trimmed from `full` (same hook start, less text)."""
    _, a = split_hook(short, sep)
    _, b = split_hook(full, sep)
    if not a or not b or TRIM_MARK not in a:
        return False
    return len(b) > len(a) and b.startswith(a[:a.rindex(TRIM_MARK)])


# ---------------------------------------------------------------- companions


class Files:
    """Overlay over disk: reads see pending writes; nothing touches disk until flush."""

    def __init__(self):
        self.pending = {}

    def read(self, p):
        if p in self.pending:
            return self.pending[p]
        return p.read_text(encoding="utf-8") if p.exists() else None

    def write(self, p, text):
        self.pending[p] = text

    def flush(self):
        for p, text in sorted(self.pending.items()):
            tmp = p.with_name(p.name + ".index-tighten.tmp")
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, p)
        self.pending.clear()


def new_file(path, role, title, intro, carried):
    desc = f"{title} -- " + LINK_RE.sub(lambda m: m.group(1), intro)
    intro = intro[:1].upper() + intro[1:]
    head = [
        "---",
        f"name: {path.stem}",
        f"description: {json.dumps(desc)}",
        "metadata:",
        "  type: index",
        f"  {MARKER_KEY}: {role}",
        "---",
        "",
    ]
    if carried:
        head += carried + [""]
    head += [f"# {title}", "", intro, ""]
    return "\n".join(head) + "\n"


def blank(under=""):
    return Item("text", [""], under)


def insert_into_sections(doc, groups, nest_level):
    """groups: list of (heading_text, [items]). Insert at the top of a same-titled section,
    else append a new section. Existing identical lines are skipped."""
    present = {ln.strip() for ln in doc.lines() if ln.strip()}
    prefix = "#" * nest_level
    for title, items in groups:
        items = [it for it in items if it.lines[0].strip() not in present]
        if not items:
            continue
        for it in items:
            present.add(it.lines[0].strip())
        sec = next((s for s in doc.sections if s.heading and s.title == title), None)
        if sec is None:
            last = doc.sections[-1]
            if last.items and not last.items[-1].is_blank():
                last.items.append(blank())
            sec = Section(f"{prefix} {title}" if title else f"{prefix} (untitled)", [blank()])
            doc.sections.append(sec)
            sec.items.extend(items)
            continue
        at = next((k for k, it in enumerate(sec.items) if it.kind == "entry"), None)
        if at is None:
            if sec.items and not sec.items[-1].is_blank():
                sec.items.append(blank())
            sec.items.extend(items)
        else:
            sec.items[at:at] = items


def group_by_under(items):
    groups, order = {}, []
    for it in items:
        if it.under not in groups:
            groups[it.under] = []
            order.append(it.under)
        groups[it.under].append(it)
    return [(u, groups[u]) for u in order]


def archive_text(files, archive_p, path, items, nl, carried):
    base = files.read(archive_p) or new_file(
        archive_p, "archive", f"{path.stem} archive",
        f"older and superseded entries moved out of [{path.name}]({path.name}); nothing deleted", carried)
    adoc = parse(base, nl)
    insert_into_sections(adoc, group_by_under(items), nl)
    for s in adoc.sections:
        tidy(s)
    return adoc.text()


# ---------------------------------------------------------------- refresh stale iterations


def bump(text, n, top):
    return re.sub(rf"(?i)\b(iter(?:ation)?[ -]?){n}\b", rf"\g<1>{top}", text)


def refresh(path, rule, files, root, link_roots):
    text = files.read(path)
    doc = parse(text, rule["nest_level"])
    pat = re.compile(rule["supersede_pattern"]) if rule["supersede_pattern"] else None
    stale = {x["link"]: x["newest"] for x in stale_iterations(path, text, rule, root, link_roots)}
    refreshed, manual, old = [], [], []
    for e in doc.entries():
        m = LINK_RE.search(e.lines[0])
        if len(e.lines) != 1 or not m or m.group(2) not in stale:
            continue
        link, top = m.group(2), stale[m.group(2)]
        head, base = os.path.split(link)
        n = int(pat.search(base).group("n"))
        new_link = "/".join(x for x in (head, re.sub(rf"-iter{n}(?=\.md)", f"-iter{top}", base)) if x)
        target = next((b / new_link for b in [path.parent] + [(root / lr) for lr in link_roots]
                       if (b / new_link).is_file()), None)
        if target is None:
            continue
        line = e.lines[0]
        front, hook = split_hook(line, rule["hook_sep"])
        front = line if front is None else front
        front = front.replace(m.group(0), f"[{bump(m.group(1), n, top)}]({new_link})", 1)
        desc = frontmatter_value(target.read_text(encoding="utf-8", errors="replace"), "description") if hook else None
        if hook and not desc:
            continue
        if desc:
            desc = desc.strip().strip("\"'")
            front += rule["hook_sep"] + (trim_hook(desc, rule["max_hook_chars"], False) or desc)
        old.append(Item("entry", [line], e.under))
        e.lines[0] = front
        refreshed.append({"from": link, "to": new_link})
    done = {x["from"] for x in refreshed}
    manual = [{"link": k, "newest": v} for k, v in sorted(stale.items()) if k not in done]
    writes = {}
    if refreshed:
        archive_p = companion(rule, "archive_file", path, root=root)
        writes[path] = doc.text()
        writes[archive_p] = archive_text(files, archive_p, path, old, rule["nest_level"],
                                         carried_lines(doc, rule["carry_lines"]))
        verify(text, path, writes)
    return refreshed, manual, writes


# ---------------------------------------------------------------- tighten one index


def make_pointer(title, child_p, items, rule):
    # cap each title so one long label cannot push the trim down to a bare "..."
    room = max(12, rule["max_hook_chars"] // 3 - 8)
    titles = [t if len(t) <= room else t[:room].rsplit(" ", 1)[0].rstrip(" ,;:-") + "..."
              for t in (e.title for e in items if e.kind == "entry")]
    hook = "nested index: " + ", ".join(titles[:3]) + (", ..." if len(titles) > 3 else "")
    hook = trim_hook(hook, rule["max_hook_chars"], False) or hook
    return Item("entry", [f"- [{title}]({child_p.name}){rule['hook_sep']}{hook}"], title)


def is_child(p, files):
    if p.suffix != ".md" or not p.name or "/" in p.name:
        return False
    try:
        text = files.read(p)
    except OSError:
        return False
    return bool(text) and frontmatter_value(text, MARKER_KEY) == "child"


def carried_lines(doc, patterns):
    pre = doc.sections[0]
    out = []
    for it in pre.items:
        if it.kind == "text" and any(re.search(p, it.lines[0]) for p in patterns):
            out.extend(it.lines)
    return out


def tighten(path, rule, files, root, force):
    rel = path.relative_to(root).as_posix()
    text = files.read(path)
    nl = rule["nest_level"]
    doc = parse(text, nl)
    ops = rule["ops"]
    actions, notes = [], []
    archive_p = companion(rule, "archive_file", path, root=root)
    sidecar_p = companion(rule, "full_hooks_file", path, root=root)
    carried = carried_lines(doc, rule["carry_lines"])
    to_archive, to_sidecar, children = [], [], {}

    def current():
        return doc.text()

    def done():
        return not force and within_target(current(), doc, rule)

    # dedupe
    if "dedupe" in ops:
        seen, by_key, dropped = set(), {}, 0
        for s in doc.sections:
            keep = []
            for it in s.items:
                if it.kind == "entry":
                    t = "\n".join(it.lines).strip()
                    if t in seen:
                        dropped += 1
                        continue
                    seen.add(t)
                    by_key.setdefault(it.key, set()).add(t)
                keep.append(it)
            s.items = keep
        if dropped:
            actions.append({"op": "dedupe", "count": dropped})
        for k, texts in sorted(by_key.items()):
            if len(texts) > 1:
                notes.append({"note": "DUP_LINK", "link": k, "variants": len(texts)})

    # supersede
    if "supersede" in ops and (rule["supersede_pattern"] or rule["superseded_marker"]) and not done():
        pat = re.compile(rule["supersede_pattern"]) if rule["supersede_pattern"] else None
        marker = re.compile(rule["superseded_marker"], re.I) if rule["superseded_marker"] else None
        best = {}
        if pat:
            for e in doc.entries():
                d, base = os.path.split(e.key)
                m = pat.search(base)
                if m:
                    k = (d, m.group("stem"))
                    best[k] = max(best.get(k, -1), int(m.group("n")))
        moved = 0
        for s in doc.sections:
            keep = []
            for it in s.items:
                old = False
                if it.kind == "entry":
                    if marker and marker.search(it.lines[0]):
                        old = True
                    elif pat:
                        d, base = os.path.split(it.key)
                        m = pat.search(base)
                        old = bool(m) and int(m.group("n")) < best[(d, m.group("stem"))]
                if old:
                    to_archive.append(it)
                    moved += 1
                else:
                    keep.append(it)
            s.items = keep
        if moved:
            actions.append({"op": "supersede", "count": moved, "to": archive_p.name})

    # trim
    if "trim" in ops and not done():
        trimmed = 0
        for e in doc.entries():
            if len(e.lines) != 1:
                continue
            head, hook = split_hook(e.lines[0], rule["hook_sep"])
            if head is None:
                continue
            short = trim_hook(hook, rule["max_hook_chars"], rule["keep_last_link"])
            if short is None:
                if len(hook) > rule["max_hook_chars"]:
                    notes.append({"note": "TRIM_SKIPPED", "link": e.key})
                continue
            to_sidecar.append(Item("entry", list(e.lines), e.under))
            e.lines[0] = head + rule["hook_sep"] + short
            trimmed += 1
        if trimmed:
            actions.append({"op": "trim", "count": trimmed, "full_text_to": sidecar_p.name})

    # nest
    if "nest" in ops and not done():
        pinned = [re.compile(p, re.I) for p in rule["pinned_sections"]]
        with_entries = [s for s in doc.sections[1:] if s.entries()]
        if len(with_entries) >= 2:
            cands = []
            for idx, s in enumerate(doc.sections[1:], 1):
                if any(p.search(s.title) for p in pinned):
                    continue
                slug = re.sub(r"[^a-z0-9]+", "-", s.title.lower()).strip("-")[:48] or f"section-{idx}"
                child_p = companion(rule, "child_file", path, slug, root=root)
                own = [e for e in s.entries() if e.key != child_p.name]
                if len(own) < rule["min_section_entries"]:
                    continue
                size = sum(len("\n".join(it.lines)) for it in s.items)
                cands.append((-size, idx, s, child_p))
            for _, _, s, child_p in sorted(cands, key=lambda c: (c[0], c[1])):
                if done():
                    break
                pointer = next((e for e in s.entries() if e.key == child_p.name), None)
                body = [it for it in s.items if it is not pointer]
                while body and body[0].is_blank():
                    body.pop(0)
                while body and body[-1].is_blank():
                    body.pop()
                n_moved = sum(1 for it in body if it.kind == "entry")
                pointer = pointer or make_pointer(s.title, child_p, body, rule)
                s.items = [blank(), pointer, blank()]
                children.setdefault(child_p, (s.title, []))[1].extend(body)
                actions.append({"op": "nest", "section": s.title, "count": n_moved, "to": child_p.name})

    # group: nest a flat list by a key read off each entry
    if "group" in ops and rule["group_key"] and not done():
        pinned = [re.compile(p, re.I) for p in rule["pinned_sections"]]
        keyres = [re.compile(k) for k in rule["group_key"]]
        child_names = set()

        def group_of(e):
            if e.key in child_names or is_child(path.parent / e.key, files):
                return None
            for kr in keyres:
                m = kr.search(e.lines[0])
                if m:
                    g = m.group("key") if "key" in kr.groupindex else m.group(1)
                    return g.strip() if g and g.strip() else None
            return None

        plans = []
        for idx, s in enumerate(doc.sections):
            if s.heading is not None and any(p.search(s.title) for p in pinned):
                continue
            buckets = {}
            for e in s.entries():
                g = group_of(e)
                if g:
                    buckets.setdefault(g.lower(), (g, []))[1].append(e)
            for low, (g, members) in buckets.items():
                slug = re.sub(r"[^a-z0-9]+", "-", low).strip("-")[:48]
                if not slug:
                    continue
                child_p = companion(rule, "child_file", path, slug, root=root)
                pointer = next((e for e in s.entries() if e.key == child_p.name), None)
                if not pointer and (
                    len(members) < rule["min_section_entries"]
                    or len(members) > rule["group_max_share"] * len(s.entries())
                ):
                    continue
                size = sum(len(e.lines[0]) for e in members)
                plans.append((-size, idx, low, g, s, members, child_p, pointer))
        for _, _, _, g, s, members, child_p, pointer in sorted(plans, key=lambda p: (p[0], p[1], p[2])):
            if done():
                break
            child_names.add(child_p.name)
            ids = {id(m) for m in members}
            first = next(k for k, it in enumerate(s.items) if id(it) in ids)
            if pointer is None:
                pointer = make_pointer(g, child_p, members, rule)
                s.items.insert(first, pointer)
            s.items = [it for it in s.items if id(it) not in ids]
            children.setdefault(child_p, (g, []))[1].extend(members)
            actions.append({"op": "group", "section": g, "count": len(members), "to": child_p.name})

    # overflow
    if "overflow" in ops and not done():
        pinned = [re.compile(p, re.I) for p in rule["pinned_sections"]]
        secs = [s for s in doc.sections if not any(p.search(s.title) for p in pinned) or s.heading is None]
        secs = sorted(secs, key=lambda s: -len(s.entries()))
        if secs and len(secs[0].entries()) > rule["overflow_keep"]:
            s, kept, keep = secs[0], 0, []
            moved = 0
            for it in s.items:
                if it.kind == "entry":
                    kept += 1
                    if kept > rule["overflow_keep"]:
                        to_archive.append(it)
                        moved += 1
                        continue
                keep.append(it)
            s.items = keep
            actions.append({"op": "overflow", "section": s.title or "(top)", "count": moved, "to": archive_p.name})

    for s in doc.sections:
        tidy(s)
    new_text = current()
    writes, covered = {}, set()
    if new_text != text:
        writes[path] = new_text

    # companions
    if to_archive:
        writes[archive_p] = archive_text(files, archive_p, path, to_archive, nl, carried)
    if to_sidecar:
        base = files.read(sidecar_p) or new_file(
            sidecar_p, "full-hooks", f"{path.stem} full hooks",
            f"untrimmed text of lines shortened in [{path.name}]({path.name}); open when a short line leaves a doubt", carried)
        sdoc = parse(base, nl)
        by_key = {}
        for e in sdoc.entries():
            by_key.setdefault(e.key, []).append(e)
        fresh = []
        for it in to_sidecar:
            have = by_key.get(it.key, [])
            if any(is_trim_of(it.lines[0], e.lines[0], rule["hook_sep"]) for e in have):
                covered.add(norm(it.lines[0]))  # the sidecar already holds the longer text
            elif have and TRIM_MARK not in it.lines[0]:
                have[-1].lines = list(it.lines)
            elif all(e.lines != it.lines for e in have):
                fresh.append(it)
        last = sdoc.sections[-1]
        if fresh and last.items and last.items[-1].is_blank() and last.entries():
            last.items.pop()
        if fresh and last.items and not last.items[-1].is_blank() and not last.entries():
            last.items.append(blank())
        last.items.extend(fresh)
        if fresh:
            last.items.append(blank())
        writes[sidecar_p] = sdoc.text()
    for child_p, (title, items) in sorted(children.items()):
        base = files.read(child_p) or new_file(
            child_p, "child", title, f"nested out of [{path.name}]({path.name}) to keep it short", carried)
        cdoc = parse(base, nl)
        pre = cdoc.sections[-1]
        present = {ln.strip() for ln in cdoc.lines() if ln.strip()}
        items = [it for it in items if it.kind != "entry" or it.lines[0].strip() not in present]
        at = next((k for k, it in enumerate(pre.items) if it.kind == "entry"), len(pre.items))
        pre.items[at:at] = items + ([blank()] if at < len(pre.items) else [])
        tidy(pre)
        writes[child_p] = cdoc.text()

    verify(text, path, writes, covered)
    after = parse(new_text, nl)
    return {
        "index": rel,
        "actions": actions,
        "notes": notes,
        "writes": sorted(p.relative_to(root).as_posix() for p in writes),
        "after": measure(new_text, after, rule, 1),
    }, writes


def norm(line):
    m = HEAD_RE.match(line)
    return ("h", m.group(2)) if m else ("l", line.strip())


def verify(original, path, writes, covered=frozenset()):
    """Every non-blank original line survives somewhere in the output set. `covered` lines are
    trimmed forms whose longer text the sidecar already holds."""
    out = set()
    if path not in writes:
        return
    for p, t in writes.items():
        out.update(norm(ln) for ln in t.split("\n") if ln.strip())
    lost = [ln for ln in original.split("\n") if ln.strip() and norm(ln) not in out and norm(ln) not in covered]
    if lost:
        for ln in lost[:5]:
            log(f"  lost: {ln[:120]}")
        die(f"verify failed: {len(lost)} line(s) would disappear; nothing written", 3)


# ---------------------------------------------------------------- main


def main():
    ap = argparse.ArgumentParser(description="Measure markdown indexes and tighten the ones over budget.")
    ap.add_argument("cmd", choices=("check", "plan", "apply", "refresh"))
    ap.add_argument("--apply", action="store_true", help="refresh: write the changes (default: dry run)")
    ap.add_argument("--config", help="config file (default: $INDEX_TIGHTEN_CONFIG or index-tighten.json walking up)")
    ap.add_argument("--root", help="root the config's globs are relative to (default: config folder or its `root`)")
    ap.add_argument("--only", help="only indexes whose root-relative path matches this glob")
    ap.add_argument("--force", action="store_true", help="plan/apply every index, not only those over budget")
    ap.add_argument("--json", action="store_true", help="one JSON object on stdout")
    args = ap.parse_args()

    cfg_path = find_config(args.config)
    if not cfg_path or not cfg_path.is_file():
        die("no config: pass --config, set INDEX_TIGHTEN_CONFIG, or add index-tighten.json at the repo root")
    cfg = load_config(cfg_path)
    root = Path(args.root).expanduser().resolve() if args.root else (cfg_path.parent / cfg.get("root", ".")).resolve()
    if not root.is_dir():
        die(f"root is not a directory: {root}")
    bpt = int(cfg.get("bytes_per_token", 4))
    link_roots = cfg.get("link_roots", [])

    indexes = discover(root, cfg, args.only)
    if not indexes:
        die("no indexes matched the config globs")

    report, files, still_over = [], Files(), False
    for rel, p, rule in indexes:
        text = p.read_text(encoding="utf-8")
        doc = parse(text, rule["nest_level"])
        if "\n".join(doc.lines()) + ("\n" if doc.trailing_nl else "") != split_frontmatter(text)[1]:
            die(f"{rel}: parse does not round-trip; refusing to touch it")
        m = measure(text, doc, rule, bpt)
        row = {"index": rel, **m, "max_bytes": rule["max_bytes"], "max_entries": rule["max_entries"]}
        if args.cmd == "check":
            row["dead_links"] = dead_links(p, text, root, link_roots)
            row["broken_entries"] = broken_entries(doc)
            row["stale_iterations"] = stale_iterations(p, text, rule, root, link_roots)
        elif args.cmd == "refresh":
            row["refreshed"], row["manual"], writes = refresh(p, rule, files, root, link_roots)
            row["writes"] = sorted(w.relative_to(root).as_posix() for w in writes)
            if args.apply:
                for wp, wt in writes.items():
                    files.write(wp, wt)
                files.flush()
        elif m["over"] or args.force:
            res, writes = tighten(p, rule, files, root, args.force)
            row.update({k: res[k] for k in ("actions", "notes", "writes")})
            row["after"] = dict(res["after"], tokens=res["after"]["bytes"] // bpt)
            still_over |= res["after"]["over"]
            for wp, wt in writes.items():
                files.write(wp, wt)
            if args.cmd == "apply":
                files.flush()
        report.append(row)

    over = [r for r in report if r["over"]]
    if args.cmd == "refresh":
        report = [r for r in report if r["refreshed"] or r["manual"]]
        if args.json:
            print(json.dumps({"root": root.name, "indexes": report, "written": args.apply}, indent=2))
        else:
            for r in report:
                for x in r["refreshed"]:
                    print("\t".join(("refresh", r["index"], x["from"], "-> " + os.path.basename(x["to"]))))
                for x in r["manual"]:
                    print("\t".join(("manual", r["index"], x["link"], f"newest is iter{x['newest']}")))
            log(f"{sum(len(r['refreshed']) for r in report)} link(s) "
                + ("refreshed" if args.apply else "would refresh")
                + f", {sum(len(r['manual']) for r in report)} need a person")
        sys.exit(0)
    if args.json:
        print(json.dumps({"root": root.name, "indexes": report, "over": len(over)}, indent=2))
    else:
        for r in report:
            state = "over" if r["over"] else "ok"
            line = [state, str(r["bytes"]), str(r["tokens"]), str(r["entries"]), r["index"]]
            if "after" in r:
                line.append(f"-> {r['after']['bytes']}B/{r['after']['entries']}e " + "; ".join(
                    f"{a['op']} {a['count']}" + (f" '{a['section']}'" if "section" in a else "")
                    + (f" -> {a.get('to') or a.get('full_text_to')}" if a.get("to") or a.get("full_text_to") else "")
                    for a in r["actions"]))
            if r.get("dead_links"):
                line.append(f"dead_links={len(r['dead_links'])}")
            if r.get("broken_entries"):
                line.append(f"broken={len(r['broken_entries'])}")
            if r.get("stale_iterations"):
                line.append(f"stale_iter={len(r['stale_iterations'])}")
            print("\t".join(line))
        log(f"{len(report)} indexes, {len(over)} over budget"
            + (f"; {args.cmd}: {sum(len(r.get('writes', [])) for r in report)} file(s) "
               + ("written" if args.cmd == "apply" else "would change") if args.cmd != "check" else ""))
    if args.cmd == "check":
        sys.exit(1 if over else 0)
    sys.exit(1 if still_over else 0)


if __name__ == "__main__":
    main()

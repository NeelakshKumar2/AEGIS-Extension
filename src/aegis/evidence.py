"""Objective 3: retrieve a MINIMAL set of relevant evidence for one code change.

    commit -> seeds (changed definitions) -> ranked candidates (Phases 2+3)
           -> node-level source spans -> character-budgeted evidence pack

The point of this module is what it leaves out. Instead of handing a reviewer (or a model) the
whole repository, it returns the changed definitions plus the few definitions that the graph and
the co-change history actually connect to them, trimmed to a budget, each one carrying the
evidence that justifies its presence: the edge path from a seed, whether that path is a certain
fact or a heuristic, and the co-change confidence.

Retrieval is node-level, not file-level: a candidate file contributes only the definitions the
graph reaches, never the whole file. `Pack.metrics` reports exactly how much of the repository
was retrieved and how much was skipped, so the saving is a measured number and not a claim.
"""
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import diff_mapper, gitutil, history, impact, rank
from .parser import build_graph

SEED, EVIDENCE = "seed", "evidence"


@dataclass(frozen=True)
class Budget:
    """Caps on what may be retrieved. Seeds are always kept (they are the change itself)."""
    max_chars: int = 20_000          # character budget for retrieved evidence source
    max_snippets: int = 25           # evidence snippets (seeds excluded)
    max_files: int = 12              # distinct evidence files
    max_nodes_per_file: int = 3      # definitions retrieved per evidence file
    head_lines: int = 40             # a longer definition is trimmed to head + tail
    tail_lines: int = 6
    context_lines: int = 3           # context around a module-level changed line range
    max_mentioned: int = 25          # rows in the 'named but not retrieved' table


@dataclass
class Snippet:
    node: str
    path: str
    kind: str                        # SEED | EVIDENCE
    start: int
    end: int
    nlines: int
    chars: int
    text: str
    truncated: bool = False
    why: str = ""
    distance: object = None          # int, or None for history-only
    edge_types: list = field(default_factory=list)
    sources: list = field(default_factory=list)
    from_seed: str = ""
    conf: float = 0.0
    support: int = 0
    score: float = 0.0


@dataclass
class Pack:
    commit: str = ""
    subject: str = ""
    query_file: str = ""
    seeds: list = field(default_factory=list)        # [Snippet]
    evidence: list = field(default_factory=list)     # [Snippet]
    mentioned: list = field(default_factory=list)    # candidates named but not retrieved
    truth_files: list = field(default_factory=list)  # only known when scoring a past commit
    metrics: dict = field(default_factory=dict)
    budget: dict = field(default_factory=dict)
    dropped_mentions: int = 0

    def to_dict(self):
        return {"commit": self.commit, "subject": self.subject, "query_file": self.query_file,
                "seeds": [asdict(s) for s in self.seeds],
                "evidence": [asdict(s) for s in self.evidence],
                "mentioned": self.mentioned, "dropped_mentions": self.dropped_mentions,
                "truth_files": self.truth_files, "metrics": self.metrics, "budget": self.budget}


# ------------------------------------------------------------------ source access
class _Source:
    """Reads repository files once and slices definition spans out of them."""

    def __init__(self, root):
        self.root = Path(root)
        self._lines = {}

    def lines(self, path):
        if path not in self._lines:
            try:
                text = (self.root / path).read_text(encoding="utf-8", errors="replace")
            except OSError:
                text = ""
            self._lines[path] = text.split("\n")
        return self._lines[path]

    def slice(self, path, start, end, budget: Budget):
        """Source text of lines start..end (1-based, inclusive), trimmed if very long."""
        lines = self.lines(path)
        if not lines:
            return "", False
        start = max(1, start)
        end = min(len(lines), max(start, end))
        body = lines[start - 1:end]
        keep = budget.head_lines + budget.tail_lines
        if len(body) > keep + 1:
            elided = len(body) - keep
            body = (body[:budget.head_lines]
                    + [f"# ... {elided} lines elided (budget) ..."]
                    + body[-budget.tail_lines:])
            return "\n".join(body), True
        return "\n".join(body), False


# ------------------------------------------------------------------ helpers
def _spans_of(G, node, budget: Budget, changes=None):
    """Line ranges to retrieve for one node.

    Definitions give their own spans. A *file* node is the module itself: for a seed that means
    the lines the commit changed (plus context); for a candidate it means the module header, which
    is where its imports live. ``changes`` is passed for seeds only -- never for candidates, or the
    pack would hand back the very lines a later phase is supposed to predict.
    """
    d = G.nodes.get(node, {})
    if d.get("type") == "file":
        if changes is None:
            return [(1, budget.head_lines)]
        ranges = changes.ranges.get(node) or []
        return sorted((max(1, a - budget.context_lines), b + budget.context_lines)
                      for a, b in ranges)
    spans = d.get("spans") or [[d.get("lineno", 1), d.get("end_lineno", 1)]]
    return [(int(a), int(b)) for a, b in spans]


def _merge(ranges):
    """Merge overlapping / touching (start, end) ranges."""
    out = []
    for a, b in sorted(ranges):
        if out and a <= out[-1][1] + 1:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


def _subtract(ranges, covered):
    """``ranges`` minus the lines already covered, so no line is retrieved twice."""
    out = []
    for a, b in ranges:
        pieces = [(a, b)]
        for ca, cb in covered:
            nxt = []
            for x, y in pieces:
                if cb < x or ca > y:
                    nxt.append((x, y))
                    continue
                if x < ca:
                    nxt.append((x, ca - 1))
                if y > cb:
                    nxt.append((cb + 1, y))
            pieces = nxt
        out += [(x, y) for x, y in pieces if y >= x]
    return sorted(out)


def seed_spans(G, seeds, budget: Budget, changes=None):
    """Ranges of the changed code itself, without retrieving the same lines twice.

    A commit that edits a function body makes BOTH the function and its file a seed, so the
    module-level ranges are dropped where they already sit inside a changed definition; what is
    left (edited imports, constants, class bodies) is kept with a little context.
    """
    defs, mods = [], []
    for node in seeds:
        d = G.nodes.get(node, {})
        path = d.get("path", node)
        if d.get("type") == "file":
            for a, b in ((changes.ranges.get(node) or []) if changes else []):
                mods.append((path, node, a, b))
        else:
            for a, b in _spans_of(G, node, budget):
                defs.append((path, node, a, b))
    out = list(defs)
    covered = {}
    for path, _, a, b in defs:
        covered.setdefault(path, []).append((a, b))
    loose = {}
    for path, node, a, b in mods:
        loose.setdefault((path, node), []).append(
            (max(1, a - budget.context_lines), b + budget.context_lines))
    for (path, node), ranges in loose.items():
        for a, b in _subtract(_merge(ranges), _merge(covered.get(path, []))):
            out.append((path, node, a, b))
    out.sort(key=lambda t: (t[0], t[2], t[3]))
    return out


def _why(row, node_c=None):
    """One human-readable sentence justifying retrieval."""
    bits = []
    if node_c is not None and node_c.distance is not None:
        hops = ">".join(node_c.edge_types) or "?"
        bits.append(f"{node_c.distance} hop(s) from {node_c.seed} via {hops} "
                    f"[{','.join(node_c.sources) or '-'}]")
    elif row.get("distance") is not None:
        hops = ">".join(row.get("edge_types") or []) or "?"
        bits.append(f"{row['distance']} hop(s) from a changed definition via {hops} "
                    f"[{','.join(row.get('sources') or []) or '-'}]")
    if row.get("support"):
        bits.append(f"changed together with the query file in {row['support']} earlier commits "
                    f"(confidence {row['conf']:.2f})")
    if row.get("is_test"):
        bits.append("test file")
    return "; ".join(bits) or "no evidence"


def repo_size(G, src: _Source):
    """Files / lines / characters of every Python file in the graph (the 'everything' baseline)."""
    files = [n for n, d in G.nodes(data=True) if d.get("type") == "file"]
    nlines = nchars = 0
    for f in files:
        lines = src.lines(f)
        nlines += len(lines)
        nchars += sum(len(l) + 1 for l in lines)
    return {"files": len(files), "lines": nlines, "chars": nchars}


# ------------------------------------------------------------------ selection
def select(G, root, impact_out, rows, weights: rank.Weights = rank.Weights(),
           budget: Budget = Budget(), changes=None, cands=None):
    """Build the evidence pack: seed source first, then ranked evidence until the budget is spent.

    rows  -- feature rows from `rank.features` (graph candidates + co-change partners)
    cands -- node-level candidates from `impact.expand`; recomputed if not given
    """
    src = _Source(root)
    pack = Pack(query_file=(impact_out["seed_files"] or [""])[0],
                truth_files=list(impact_out.get("truth_files", [])),
                budget={k: getattr(budget, k) for k in budget.__dataclass_fields__})

    # 1. the change itself -- always retrieved, never dropped for budget
    for path, node, a, b in seed_spans(G, impact_out["seeds"], budget, changes):
        text, cut = src.slice(path, a, b, budget)
        if not text.strip():
            continue
        pack.seeds.append(Snippet(node=node, path=path, kind=SEED, start=a, end=b,
                                  nlines=text.count("\n") + 1, chars=len(text), text=text,
                                  truncated=cut, why="changed in this commit"))

    # 2. ranked candidate files
    if cands is None:
        cands = impact.expand(G, impact_out["seeds"], impact.Config())
    by_file = {}
    for c in cands.values():
        by_file.setdefault(c.file, []).append(c)
    rows_by_file = {r["file"]: r for r in rows}
    order = rank.rank_aegis(rows, weights=weights)
    max_nodes = max((r["n_nodes"] for r in rows), default=0)

    used_chars, files_used, dropped = 0, 0, 0

    def skip(fname, row, sc, reason):
        nonlocal dropped
        if len(pack.mentioned) >= budget.max_mentioned:
            dropped += 1
            return
        pack.mentioned.append({"file": fname, "distance": row["distance"], "conf": row["conf"],
                               "support": row["support"], "is_test": row["is_test"],
                               "score": round(sc, 4), "reason": reason, "why": _why(row)})

    for fname in order:
        row = rows_by_file[fname]
        sc = rank.score(row, weights, max_nodes)
        nodes = sorted(by_file.get(fname, []),
                       key=lambda c: (c.distance, c.node))[:budget.max_nodes_per_file]
        if not nodes:
            skip(fname, row, sc, "no structural path (co-change history only)")
            continue
        if used_chars >= budget.max_chars:
            skip(fname, row, sc, "character budget spent")
            continue
        if len(pack.evidence) >= budget.max_snippets:
            skip(fname, row, sc, "snippet cap reached")
            continue
        if files_used >= budget.max_files:
            skip(fname, row, sc, "file cap reached")
            continue
        added = False
        for c in nodes:
            if len(pack.evidence) >= budget.max_snippets or used_chars >= budget.max_chars:
                break
            for a, b in _spans_of(G, c.node, budget):
                text, cut = src.slice(c.file, a, b, budget)
                if not text.strip():
                    continue
                if used_chars + len(text) > budget.max_chars and pack.evidence:
                    break
                used_chars += len(text)
                added = True
                pack.evidence.append(Snippet(
                    node=c.node, path=c.file, kind=EVIDENCE, start=a, end=b,
                    nlines=text.count("\n") + 1, chars=len(text), text=text, truncated=cut,
                    why=_why(row, c), distance=c.distance, edge_types=list(c.edge_types),
                    sources=list(c.sources), from_seed=c.seed, conf=row["conf"],
                    support=row["support"], score=round(sc, 4)))
        if added:
            files_used += 1
        else:
            skip(fname, row, sc, "character budget spent")
    pack.dropped_mentions = dropped

    pack.metrics = metrics(pack, G, src)
    return pack


def metrics(pack: Pack, G, src: _Source):
    """How much of the repository was retrieved, and how much of it was skipped."""
    whole = repo_size(G, src)
    snippets = pack.seeds + pack.evidence
    files = sorted({s.path for s in snippets})
    nlines = sum(s.nlines for s in snippets)
    nchars = sum(s.chars for s in snippets)
    out = {"repo_files": whole["files"], "repo_lines": whole["lines"], "repo_chars": whole["chars"],
           "retrieved_files": len(files), "retrieved_lines": nlines, "retrieved_chars": nchars,
           "retrieved_snippets": len(snippets), "seed_snippets": len(pack.seeds),
           "evidence_snippets": len(pack.evidence), "mentioned_files": len(pack.mentioned),
           "est_tokens": round(nchars / 4), "est_tokens_whole_repo": round(whole["chars"] / 4),
           "file_share": (len(files) / whole["files"]) if whole["files"] else 0.0,
           "char_share": (nchars / whole["chars"]) if whole["chars"] else 0.0}
    out["context_reduction"] = 1.0 - out["char_share"]
    if pack.truth_files:
        got = {s.path for s in pack.evidence} & set(pack.truth_files)
        named = ({s.path for s in pack.evidence} | {m["file"] for m in pack.mentioned}) \
            & set(pack.truth_files)
        out["truth_files"] = len(pack.truth_files)
        out["truth_retrieved"] = len(got)
        out["truth_recall"] = len(got) / len(pack.truth_files)
        out["truth_recall_incl_mentioned"] = len(named) / len(pack.truth_files)
    return out


# ------------------------------------------------------------------ rendering
def render(pack: Pack) -> str:
    """Markdown evidence pack: what changed, what it touches, and why each piece is here."""
    m = pack.metrics
    out = [f"# Evidence pack for {pack.commit[:10] or 'working tree'}"]
    if pack.subject:
        out.append(f"_{pack.subject}_")
    out += ["", f"Query file: `{pack.query_file}`", "",
            f"Retrieved **{m['retrieved_files']} of {m['repo_files']} files** "
            f"({m['file_share']:.1%}), **{m['retrieved_lines']} of {m['repo_lines']} lines**, "
            f"~{m['est_tokens']} tokens instead of ~{m['est_tokens_whole_repo']} for the whole "
            f"repository (**{m['context_reduction']:.1%}** less context).", ""]
    out += ["## 1. The change", ""]
    for s in pack.seeds:
        out += [f"### `{s.node}`  (lines {s.start}-{s.end})", "", "```python", s.text, "```", ""]
    out += ["## 2. Retrieved evidence", ""]
    if not pack.evidence:
        out += ["_nothing reached from the change within the configured depth._", ""]
    for i, s in enumerate(pack.evidence, 1):
        out += [f"### {i}. `{s.node}`  (lines {s.start}-{s.end})", "",
                f"**Why retrieved:** {s.why}", "", "```python", s.text, "```", ""]
    if pack.mentioned:
        out += ["## 3. Named but not retrieved", "",
                "| file | distance | co-change | why |", "|---|---|---|---|"]
        for mm in pack.mentioned:
            d = "-" if mm["distance"] is None else mm["distance"]
            out.append(f"| `{mm['file']}` | {d} | {mm['conf']:.2f} (n={mm['support']}) "
                       f"| {mm['reason']} |")
        if pack.dropped_mentions:
            out.append(f"| _+{pack.dropped_mentions} lower-ranked files_ | | | not listed |")
        out.append("")
    return "\n".join(out)


# ------------------------------------------------------------------ one commit
def evidence_for_commit(repo, rev="HEAD", cfg: impact.Config = impact.Config(), graph_opts=None,
                        budget: Budget = Budget(), weights: rank.Weights = rank.Weights(),
                        n_history=300, cochange=None):
    """Full Objective-3 path for one commit: diff -> seeds -> candidates -> budgeted pack.

    ``cochange`` lets a caller supply an index it maintains itself (scoring many commits oldest
    first, adding each commit only after it has been scored); otherwise history strictly before
    this commit is mined here.
    """
    sha = gitutil.rev_parse(repo, rev)
    changes = diff_mapper.changed_lines(repo, sha)
    index = cochange if cochange is not None else history.CoChange()
    if cochange is None and n_history:
        parent = gitutil.parent_of(repo, sha)
        if parent:
            for _, _, files in history.log(repo, n_history, rev=parent):
                index.add(files)
    with gitutil.worktree(repo, sha) as wt:
        G = build_graph(wt, **(graph_opts or {}))
        out = impact.impact_from_graph(G, changes, cfg)
        if not out["seeds"]:
            return {"skipped": "no non-test seeds", "commit": sha}
        cands = impact.expand(G, out["seeds"], cfg)
        rows, _ = rank.features(G, out, index)
        pack = select(G, wt, out, rows, weights, budget, changes, cands)
    pack.commit = sha
    pack.subject = gitutil.commit_subject(repo, sha)
    return pack


def write(pack: Pack, md_path=None, json_path=None):
    if md_path:
        Path(md_path).parent.mkdir(parents=True, exist_ok=True)
        Path(md_path).write_text(render(pack), encoding="utf-8")
    if json_path:
        Path(json_path).parent.mkdir(parents=True, exist_ok=True)
        Path(json_path).write_text(json.dumps(pack.to_dict(), indent=2), encoding="utf-8")

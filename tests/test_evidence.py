"""Objective 3: retrieval of a minimal evidence set (src/aegis/evidence.py).

These run on a throw-away git repository, so they work under `python tests/runner.py` as well
as under pytest.
"""
import subprocess
import tempfile
from pathlib import Path

from helpers import graph  # noqa: F401  (adds src/ to sys.path)

from aegis import evidence as evi
from aegis import impact

MARKER = "DEEP_MARKER_NOT_IN_THE_HEADER"


def _git(repo, *a):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                   check=True, capture_output=True)


def _repo(root):
    """A repo where pkg/use.py calls pkg/lib.py, plus an unrelated file and a test."""
    (root / "pkg").mkdir()
    (root / "tests").mkdir()
    (root / "pkg/__init__.py").write_text("")
    (root / "pkg/lib.py").write_text("def f():\n    return 1\n")
    filler = "".join(f"# filler {i}\n" for i in range(60))
    (root / "pkg/use.py").write_text(
        "from pkg.lib import f\n\n\ndef g():\n    return f()\n\n\n" + filler
        + f"def deep():\n    return '{MARKER}'\n")
    (root / "pkg/unrelated.py").write_text(
        "UNRELATED_CONSTANT = 7\n\n\ndef zzz():\n    return 'nothing'\n")
    (root / "tests/test_use.py").write_text(
        "from pkg.use import g\n\n\ndef test_g():\n    assert g() == 1\n")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "init")
    return root


def _commit_change(root, lib_body="2", touch_use=False):
    (root / "pkg/lib.py").write_text(f"def f():\n    return {lib_body}\n    # changed\n")
    if touch_use:
        text = (root / "pkg/use.py").read_text().replace(f"'{MARKER}'", f"'{MARKER}' + 'x'")
        (root / "pkg/use.py").write_text(text)
    (root / "tests/test_use.py").write_text(
        f"from pkg.use import g\n\n\ndef test_g():\n    assert g() == {lib_body}\n")
    _git(root, "commit", "-qam", "change f")


def _pack(root, budget=None, with_imports=False):
    cfg = impact.Config()
    if with_imports:
        cfg = impact.Config(edge_types=tuple(list(cfg.edge_types) + ["imports"]))
    return evi.evidence_for_commit(root, "HEAD", cfg, None, budget or evi.Budget(), n_history=20)


def test_pack_retrieves_the_change_and_what_calls_it():
    with tempfile.TemporaryDirectory() as td:
        root = _repo(Path(td))
        _commit_change(root)
        pack = _pack(root)
        assert pack.query_file == "pkg/lib.py"
        seed_text = "\n".join(s.text for s in pack.seeds)
        assert "def f():" in seed_text                       # the change itself is always there
        nodes = {s.node for s in pack.evidence}
        assert "pkg/use.py::g" in nodes                       # reached by a `calls` edge
        assert all("unrelated" not in s.path for s in pack.evidence)   # nothing indiscriminate
        assert "UNRELATED_CONSTANT" not in evi.render(pack)


def test_every_snippet_carries_its_justification():
    with tempfile.TemporaryDirectory() as td:
        root = _repo(Path(td))
        _commit_change(root)
        pack = _pack(root)
        assert pack.evidence
        for s in pack.evidence:
            assert s.why and s.why != "no evidence"
            assert s.from_seed and s.distance is not None
            assert set(s.sources) <= {impact.STRICT, impact.HEURISTIC}
        assert "Why retrieved:" in evi.render(pack)


def test_metrics_say_how_much_of_the_repo_was_left_out():
    with tempfile.TemporaryDirectory() as td:
        root = _repo(Path(td))
        _commit_change(root)
        m = _pack(root).metrics
        assert m["retrieved_files"] < m["repo_files"]
        assert 0.0 < m["context_reduction"] < 1.0
        assert m["retrieved_chars"] < m["repo_chars"]
        assert m["est_tokens"] < m["est_tokens_whole_repo"]
        assert m["truth_recall"] == 1.0                       # tests/test_use.py is reached


def test_budget_caps_evidence_but_never_drops_the_change():
    with tempfile.TemporaryDirectory() as td:
        root = _repo(Path(td))
        _commit_change(root)
        big = _pack(root, evi.Budget())
        tiny = _pack(root, evi.Budget(max_chars=1, max_snippets=1, max_files=1))
        assert tiny.seeds                                     # seeds survive any budget
        assert len(tiny.evidence) <= len(big.evidence)
        assert len(tiny.evidence) <= 1
        assert tiny.metrics["retrieved_chars"] < big.metrics["retrieved_chars"]
        assert tiny.mentioned                                 # what was dropped is still named
        assert any(m["reason"] != "no structural path (co-change history only)"
                   for m in tiny.mentioned)


def test_candidate_files_do_not_leak_the_lines_the_commit_changed():
    """A candidate *file* node must give its module header, never the commit's changed lines
    in that file -- those are the answer Phase 3/4 is asked to predict."""
    with tempfile.TemporaryDirectory() as td:
        root = _repo(Path(td))
        _commit_change(root, touch_use=True)
        pack = _pack(root, evi.Budget(head_lines=5, tail_lines=2), with_imports=True)
        file_nodes = [s for s in pack.evidence if s.node == "pkg/use.py"]
        assert file_nodes, "pkg/use.py should be reached over the imports edge"
        assert all(s.start == 1 for s in file_nodes)
        assert MARKER not in "\n".join(s.text for s in pack.evidence)


def test_a_changed_definition_is_not_retrieved_twice():
    with tempfile.TemporaryDirectory() as td:
        root = _repo(Path(td))
        _commit_change(root)
        pack = _pack(root)
        spans = [(s.path, s.start, s.end) for s in pack.seeds]
        assert len(spans) == len(set(spans))
        for p1, a1, b1 in spans:                              # no span sits inside another
            assert not any(p1 == p2 and (a2, b2) != (a1, b1) and a2 <= a1 and b1 <= b2
                           for p2, a2, b2 in spans)


def test_select_is_deterministic():
    with tempfile.TemporaryDirectory() as td:
        root = _repo(Path(td))
        _commit_change(root)
        a, b = _pack(root), _pack(root)
        assert [s.node for s in a.evidence] == [s.node for s in b.evidence]
        assert a.metrics == b.metrics


def test_long_definitions_are_trimmed_not_dropped():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _repo(root)
        body = "".join(f"    x = {i}\n" for i in range(200))
        (root / "pkg/use.py").write_text(
            "from pkg.lib import f\n\n\ndef g():\n" + body + "    return f()\n")
        _git(root, "commit", "-qam", "long caller")
        _commit_change(root)
        pack = _pack(root, evi.Budget(head_lines=10, tail_lines=3))
        long_ones = [s for s in pack.evidence if s.node == "pkg/use.py::g"]
        assert long_ones and long_ones[0].truncated
        assert "lines elided" in long_ones[0].text
        assert long_ones[0].nlines < 200

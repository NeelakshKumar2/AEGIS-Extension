#!/usr/bin/env python3
"""Objective 3 measured over real history: how little of the repository is retrieved, and is
the truth still inside what was retrieved?

    python validation/evidence_results.py <repo> [--n 300] [--max-commits 60] [--budget 20000]

Commits are scored oldest first and only added to the co-change index AFTER they are scored,
so no commit sees its own future (the same leakage rule as Phase 3).
"""
import argparse
import json
import statistics
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "src"))

from aegis import evidence as evi, history, impact, metrics as M, rank  # noqa: E402


def run(repo, n=300, max_commits=60, budget=None, cfg=None, weights=None):
    budget = budget or evi.Budget()
    cfg = cfg or impact.Config()
    weights = weights or rank.Weights()
    index = history.CoChange()
    rows, skipped = [], 0
    for i, (sha, _ts, files) in enumerate(history.log(repo, n)):
        if len(rows) >= max_commits:
            break
        if i == 0:
            index.add(files)
            continue
        try:
            pack = evi.evidence_for_commit(repo, sha, cfg, None, budget, weights, cochange=index)
        except Exception as e:                                  # noqa: BLE001 - report, keep going
            pack, skipped = {"skipped": str(e)}, skipped + 1
        if isinstance(pack, dict):
            skipped += 1
        else:
            m = pack.metrics
            if m.get("truth_files"):
                rows.append(m)
                print(f"  {sha[:10]}  files {m['retrieved_files']}/{m['repo_files']}"
                      f"  chars {m['char_share']:.2%}  truth {m['truth_recall']:.0%}", flush=True)
        index.add(files)
    return rows, skipped


def summarise(rows, skipped):
    if not rows:
        return {"commits": 0, "skipped": skipped}
    return {
        "commits": len(rows), "skipped": skipped,
        "mean_files_retrieved": M.mean(r["retrieved_files"] for r in rows),
        "repo_files": statistics.median(r["repo_files"] for r in rows),
        "mean_file_share": M.mean(r["file_share"] for r in rows),
        "mean_char_share": M.mean(r["char_share"] for r in rows),
        "mean_context_reduction": M.mean(r["context_reduction"] for r in rows),
        "median_tokens_retrieved": statistics.median(r["est_tokens"] for r in rows),
        "median_tokens_whole_repo": statistics.median(r["est_tokens_whole_repo"] for r in rows),
        "mean_truth_recall": M.mean(r["truth_recall"] for r in rows),
        "mean_truth_recall_incl_mentioned": M.mean(r["truth_recall_incl_mentioned"] for r in rows),
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("repo")
    ap.add_argument("--n", type=int, default=300, help="commits of history to walk")
    ap.add_argument("--max-commits", type=int, default=60, help="commits to score")
    ap.add_argument("--budget", type=int, default=20000)
    ap.add_argument("--depth", type=int, default=3)
    ap.add_argument("--with-imports", action="store_true")
    ap.add_argument("--out", help="write the summary JSON here")
    a = ap.parse_args()
    cfg = impact.Config(max_depth=a.depth)
    if a.with_imports:
        cfg = impact.Config(max_depth=a.depth,
                            edge_types=tuple(list(cfg.edge_types) + ["imports"]))
    rows, skipped = run(a.repo, a.n, a.max_commits, evi.Budget(max_chars=a.budget), cfg)
    s = summarise(rows, skipped)
    print()
    if not s["commits"]:
        print(f"no scorable commits ({skipped} skipped)")
        return
    print(f"commits scored: {s['commits']}  (skipped {s['skipped']})")
    print(f"retrieved per commit: {s['mean_files_retrieved']:.1f} of {s['repo_files']:.0f} files "
          f"({s['mean_file_share']:.1%}), {s['mean_char_share']:.2%} of repository characters")
    print(f"mean context reduction: {s['mean_context_reduction']:.2%}  "
          f"(~{s['median_tokens_retrieved']:.0f} tokens instead of "
          f"~{s['median_tokens_whole_repo']:.0f})")
    print(f"truth files inside the retrieved evidence: {s['mean_truth_recall']:.1%}  "
          f"(including files named but not retrieved: "
          f"{s['mean_truth_recall_incl_mentioned']:.1%})")
    if a.out:
        Path(a.out).parent.mkdir(parents=True, exist_ok=True)
        Path(a.out).write_text(json.dumps({"summary": s, "per_commit": rows}, indent=2))
        print(f"saved -> {a.out}")


if __name__ == "__main__":
    main()

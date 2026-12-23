"""Scores squeeze_signals.jsonl (the second model's forward test): the signal's side against the opposite-side control.

    python scripts/squeeze_scorecard.py [path]
"""
import json
import os
import sys

FEES_PER_TRADE = 0.0      # per contract, dollars; set to your broker's round-trip charge


def main() -> None:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(root, "squeeze_signals.jsonl")
    if not os.path.exists(path):
        print("No signals logged yet.")
        return
    with open(path, encoding="utf-8") as fh:
        rows = [json.loads(line) for line in fh if line.strip()]
    for chosen, label in ((True, "squeeze"), (False, "opposite side")):
        pnl = [r["per_share"] * 100 - FEES_PER_TRADE for r in rows if r.get("kind") == "exit" and r["chosen"] == chosen]
        won = sum(p > 0 for p in pnl)
        print(f"{label:14s} trades {len(pnl):3d}  won {won:3d}  total ${sum(pnl):+.0f}")


if __name__ == "__main__":
    main()

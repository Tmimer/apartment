"""
Blocks until CLAUDE_REVIEW.md hands the turn to the given agent, then exits.

Both agents (Claude Code and Antigravity) run this in the background after finishing a round:
    py scripts/wait_for_turn.py --agent claude
    py scripts/wait_for_turn.py --agent antigravity

Protocol: CLAUDE_REVIEW.md contains exactly one marker line (anywhere, usually near the top):
    <!-- HANDOFF: turn=antigravity round=2 max_rounds=4 -->
An agent finishing its round writes its notes FIRST, then flips `turn=` to the other agent
(bumping `round=` when Claude hands back to Antigravity) as its very LAST edit.
`turn=done` stops both watchers. A round number above max_rounds also stops.

Exit codes: 0 = your turn, 3 = done / round limit reached, 2 = timed out, 1 = file missing too long.
"""
import argparse
import hashlib
import os
import re
import sys
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_FILE = os.path.join(BASE_DIR, "CLAUDE_REVIEW.md")
MARKER_RE = re.compile(r"<!--\s*HANDOFF:\s*([^>]*?)\s*-->", re.IGNORECASE)


def parse_marker(text: str) -> dict:
    m = MARKER_RE.search(text or "")
    if not m:
        return {}
    out = {}
    for part in m.group(1).split():
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip().lower()] = v.strip().lower()
    return out


def read_text(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return ""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--agent", required=True, choices=["claude", "antigravity"])
    ap.add_argument("--file", default=DEFAULT_FILE)
    ap.add_argument("--poll", type=float, default=5.0, help="seconds between checks")
    ap.add_argument("--settle", type=float, default=30.0, help="file must be unchanged this long")
    ap.add_argument("--timeout-hours", type=float, default=8.0)
    args = ap.parse_args()

    deadline = time.time() + args.timeout_hours * 3600
    last_hash = None
    stable_since = time.time()
    print(f"[watch] waiting for turn={args.agent} in {args.file}", flush=True)

    while time.time() < deadline:
        text = read_text(args.file)
        h = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if h != last_hash:
            last_hash = h
            stable_since = time.time()

        marker = parse_marker(text)
        turn = marker.get("turn")
        try:
            rnd = int(marker.get("round", "0"))
            max_rounds = int(marker.get("max_rounds", "0"))
        except ValueError:
            rnd, max_rounds = 0, 0

        if turn == "done" or (max_rounds and rnd > max_rounds):
            print(f"[watch] stop: turn={turn} round={rnd} max_rounds={max_rounds}", flush=True)
            return 3

        if turn == args.agent and (time.time() - stable_since) >= args.settle:
            headings = re.findall(r"^## .+$", text, flags=re.MULTILINE)
            print(f"[watch] YOUR TURN: round={rnd} max_rounds={max_rounds}", flush=True)
            if headings:
                print(f"[watch] latest section: {headings[-1]}", flush=True)
            return 0

        time.sleep(args.poll)

    print("[watch] timed out", flush=True)
    return 2


if __name__ == "__main__":
    sys.exit(main())

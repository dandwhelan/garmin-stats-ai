#!/usr/bin/env python3
"""Regenerate codex.md and GEMINI.md from CLAUDE.md.

CLAUDE.md is the one guide that gets edited. The other coding assistants read
their own file, so each gets the same body under a short preamble of its own.

    python scripts/sync-agent-docs.py          # rewrite the copies
    python scripts/sync-agent-docs.py --check  # exit 1 if they have drifted
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BODY_START = "## Project Overview"

PREAMBLE = """# Garmin Stats AI — {title}

This file is generated from [CLAUDE.md](CLAUDE.md) by `scripts/sync-agent-docs.py`
— edit CLAUDE.md and re-run the script rather than editing this copy. The
architecture and runtime are the same whichever coding assistant you use. Your
assistant edits the code in this repo; it is separate from the AI inside the
deployed product (Claude by default, or Gemini when `GEMINI_API_KEY` is set).

"""

TARGETS = {
    "codex.md": "Codex / OpenAI Agent Guide",
    "GEMINI.md": "Gemini CLI Guide",
}


def build(title: str) -> str:
    source = (ROOT / "CLAUDE.md").read_text(encoding="utf-8")
    start = source.index(BODY_START)
    return PREAMBLE.format(title=title) + source[start:]


def main() -> int:
    check = "--check" in sys.argv[1:]
    stale = []
    for name, title in TARGETS.items():
        path, text = ROOT / name, build(title)
        if path.exists() and path.read_text(encoding="utf-8") == text:
            continue
        stale.append(name)
        if not check:
            path.write_text(text, encoding="utf-8")
    if check and stale:
        print("out of date: " + ", ".join(stale) + " — run scripts/sync-agent-docs.py")
        return 1
    print(("would update: " if check else "updated: ") + (", ".join(stale) or "nothing"))
    return 0


if __name__ == "__main__":
    sys.exit(main())

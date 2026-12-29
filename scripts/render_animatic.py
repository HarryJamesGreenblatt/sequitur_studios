"""Export a production's storyboard and scratch audio locally for Producer review."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sequitur.animatic import Animatic  # noqa: E402
from sequitur.cutter import Cutter  # noqa: E402
from sequitur.workspace import ProductionWorkspace  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, required=True)
    parser.add_argument("--board", type=Path, required=True, help="Project-relative storyboard JSON.")
    parser.add_argument("--out", type=Path, default=Path(".local/scratch/animatic.mp4"))
    args = parser.parse_args(argv)
    try:
        workspace = ProductionWorkspace.load(args.project_root)
        plan = Animatic.load(args.board, project_root=workspace.root)
        destination = workspace.local_path(args.out)
        if destination == workspace.local_path(args.board):
            raise ValueError("The output cannot overwrite the storyboard input.")
        result = Cutter().render_animatic(plan, out_path=destination)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"Animatic export failed: {exc}\n")
    print(f"{result.ref} ({plan.total_frames} frames at {plan.fps} fps)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

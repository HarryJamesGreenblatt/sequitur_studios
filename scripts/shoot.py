"""Preflight or render one production shot using board-approved media attachments."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sequitur.conditioning import ReferenceKind, ShotReference  # noqa: E402
from sequitur.config import AzureDevOpsConfig  # noqa: E402
from sequitur.production import AzureDevOpsProduction  # noqa: E402
from sequitur.workspace import ProductionWorkspace  # noqa: E402


@dataclass(frozen=True)
class Reference:
    kind: ReferenceKind
    subject: str
    review_id: int
    attachment_id: UUID


@dataclass(frozen=True)
class ShootSpec:
    shot_id: int
    prompt: str
    references: tuple[Reference, ...]

    @classmethod
    def load(cls, workspace: ProductionWorkspace, path: Path) -> ShootSpec:
        spec = json.loads(workspace.local_path(path).read_text(encoding="utf-8"))
        try:
            if (
                type(spec["schemaVersion"]) is not int or spec["schemaVersion"] != 1
                or UUID(spec["projectId"]) != UUID(workspace.project_id)
                or not isinstance(spec["references"], list)
            ):
                raise ValueError
            references = tuple(
                Reference(ReferenceKind(ref["kind"]), _text(ref["subject"]),
                          _item_id(ref["reviewId"]), UUID(ref["attachmentId"]))
                for ref in spec["references"]
            )
            if not references or any(not ref.attachment_id.int for ref in references):
                raise ValueError
            return cls(_item_id(spec["shotId"]), _text(spec["prompt"]), references)
        except (KeyError, TypeError, AttributeError, ValueError):
            raise ValueError("Invalid shoot spec or project ID. Each reference must specify a review and attachment.") from None


def _item_id(value: object) -> int:
    if type(value) is not int or value < 1:
        raise ValueError
    return value


def _text(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError
    return value.strip()


def _tags(item: dict) -> set[str]:
    return {tag.strip().lower() for tag in (item["fields"].get("System.Tags") or "").split(";")}


def _has_attachment(item: dict, attachment: UUID, workspace: ProductionWorkspace) -> bool:
    expected = f"/{workspace.organization}/{workspace.project_id}/_apis/wit/attachments/{attachment}".lower()
    for relation in item.get("relations", ()):
        if relation.get("rel") == "AttachedFile":
            url = urlsplit(relation.get("url", ""))
            if url.scheme == "https" and url.netloc == "dev.azure.com" and url.path.lower() == expected:
                return True
    return False


def run_shot(workspace, board, spec, *, execute=False, out_path=None, make_renderer=None):
    """Resolve all approvals before loading approved bytes or creating an Omni client."""
    shot = board.read_production_item(spec.shot_id, work_item_type="Shot")
    for ref in spec.references:
        review = board.read_production_item(ref.review_id, work_item_type="Deliverable")
        tags = _tags(review)
        if (
            review["fields"].get("System.State") != "Done"
            or not {"look-reference", f"approved-attachment-{ref.attachment_id}"} <= tags
            or tags.intersection({"rejected", "revise"})
            or not _has_attachment(review, ref.attachment_id, workspace)
        ):
            raise ValueError(f"Reference '{ref.subject}' on Deliverable #{ref.review_id} is not approved for that attachment.")

    blocked = _tags(shot).intersection({"rejected", "revise"})
    greenlit = "shoot-approved" in _tags(shot) and not blocked
    if execute and not greenlit:
        raise ValueError(f"Shot #{spec.shot_id} has no Producer shoot greenlight.")

    scratch = workspace.local_path(workspace.scratch)
    if execute:
        destination = workspace.local_path(out_path or scratch / f"shot-{spec.shot_id}.mp4")
        if not destination.is_relative_to(scratch) or destination.suffix.lower() != ".mp4" or destination.exists():
            raise ValueError("Shoot output must be a new .mp4 in this production's scratch directory.")
    scratch.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=scratch) as directory:
        sources = {}
        references = []
        for ref in spec.references:
            path = sources.get(ref.attachment_id)
            if path is None:
                path = Path(directory) / str(ref.attachment_id)
                path.write_bytes(board.read_reference_attachment(ref.attachment_id))
                sources[ref.attachment_id] = path
            references.append(ShotReference(ref.kind, ref.subject, path))

        if not execute:
            from sequitur.studio import Studio

            Studio._condition(spec.prompt, references)
            return {
                "shot": spec.shot_id, "references": [str(ref.attachment_id) for ref in spec.references],
                "shootApproved": greenlit, "rendered": False,
            }
        if make_renderer is None:
            from sequitur.studio import Studio

            make_renderer = Studio
        return make_renderer().render(spec.prompt, references=references, out_path=destination).ref


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", required=True, type=Path)
    parser.add_argument("--spec", required=True, type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--execute", action="store_true", help="Render only after the Producer's shoot greenlight.")
    args = parser.parse_args(argv)
    try:
        workspace = ProductionWorkspace.load(args.project_root)
        spec = ShootSpec.load(workspace, args.spec)
        board = AzureDevOpsProduction(config=AzureDevOpsConfig(
            org_url=f"https://dev.azure.com/{workspace.organization}", project=workspace.project_name,
            project_id=workspace.project_id, production_key=workspace.artifact_namespace,
        ))
        result = run_shot(workspace, board, spec, execute=args.execute, out_path=args.out)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"Shoot stopped: {exc}\n")
    print(json.dumps(result) if isinstance(result, dict) else result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

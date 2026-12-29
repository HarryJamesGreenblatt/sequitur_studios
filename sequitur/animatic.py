"""The authored, frame-timed plan for an offline storyboard preview."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Panel:
    image: Path
    frames: int


@dataclass(frozen=True)
class SoundCue:
    source: Path
    start_frame: int
    frames: int


@dataclass(frozen=True)
class Animatic:
    fps: int
    size: tuple[int, int]
    total_frames: int
    panels: tuple[Panel, ...]
    cues: tuple[SoundCue, ...]

    @classmethod
    def load(cls, path: Path, *, project_root: Path) -> Animatic:
        """Read a storyboard; all referenced media paths are relative to its project."""
        root = project_root.resolve()
        data = _object(json.loads(_inside(root, path).read_text(encoding="utf-8")), "Storyboard")
        if _integer(data, "schemaVersion", 1) != 1:
            raise ValueError("Storyboard must use schemaVersion 1.")
        fps = _integer(data, "fps", 1)
        size = (_integer(data, "width", 2), _integer(data, "height", 2))
        if any(dimension % 2 for dimension in size):
            raise ValueError("Storyboard width and height must be even for MP4 export.")
        total = _integer(data, "totalFrames", 1)
        panels = tuple(
            Panel(_media(root, panel, "image"), _integer(panel, "frames", 1))
            for panel in _entries(data.get("panels"), "panels")
        )
        if not panels or sum(panel.frames for panel in panels) != total:
            raise ValueError("Storyboard panel durations must sum to totalFrames.")
        cues = tuple(
            SoundCue(_media(root, cue, "source"), _integer(cue, "startFrame", 0), _integer(cue, "frames", 1))
            for cue in _entries(data.get("cues", []), "cues")
        )
        if any(cue.start_frame + cue.frames > total for cue in cues):
            raise ValueError("A storyboard sound cue extends past totalFrames.")
        return cls(fps, size, total, panels, cues)


def _inside(root: Path, path: Path) -> Path:
    resolved = (root / path).resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(f"Storyboard path must stay inside its production workspace: {path}")
    if not resolved.is_file():
        raise ValueError(f"Storyboard input does not exist: {path}")
    return resolved


def _media(root: Path, data: dict, field: str) -> Path:
    value = data.get(field)
    if not isinstance(value, str) or not value.strip() or Path(value).anchor:
        raise ValueError(f"{field} must be a project-relative file path.")
    return _inside(root, Path(value))


def _integer(data: dict, field: str, minimum: int) -> int:
    value = data.get(field)
    if type(value) is not int or value < minimum:
        raise ValueError(f"{field} must be an integer greater than or equal to {minimum}.")
    return value


def _object(value: object, name: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be an object.")
    return value


def _entries(value: object, name: str) -> list[dict]:
    if not isinstance(value, list):
        raise ValueError(f"{name} must be a list.")
    return [_object(entry, f"{name} entry") for entry in value]

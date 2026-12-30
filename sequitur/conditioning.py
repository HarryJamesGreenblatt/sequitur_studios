"""Visual references selected upstream for a particular video shot."""

from dataclasses import dataclass
from enum import Enum
from pathlib import Path


class ReferenceKind(Enum):
    CHARACTER = "character"
    PROP = "prop"
    SET = "set"
    STYLE = "style"
    MOTION = "motion"


@dataclass(frozen=True)
class ShotReference:
    """Bind an approved still or motion clip to a named subject."""

    kind: ReferenceKind
    subject: str
    source: str | Path

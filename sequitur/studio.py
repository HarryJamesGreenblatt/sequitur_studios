"""The Sequitur Studios render engine — a thin, correct wrapper over the
Gemini Omni Flash Interactions API for generating and iteratively editing video.
"""

from __future__ import annotations

import base64
from collections import Counter
from collections.abc import Sequence
from io import BytesIO
import re
import time
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from google import genai

from .conditioning import ReferenceKind, ShotReference
from .config import OUTPUT_DIR, get_api_key
from .render import Medium, RenderResult
from .shot import Shot
from .prompt import build_prompt

MODEL = "gemini-omni-1.2-flash"


class Studio:
    """A stateful film studio session.

    render()  -> generate a clip from a prompt or a Shot
    edit()    -> conversationally revise a previous clip (Omni is stateful)
    """

    medium = Medium.VIDEO

    def __init__(self, model: str = MODEL) -> None:
        self.client = genai.Client(api_key=get_api_key())
        self.model = model

    def render(
        self,
        shot: Shot | str,
        *,
        aspect_ratio: str | None = None,
        out_path: str | Path | None = None,
        references: Sequence[ShotReference] = (),
    ):
        """Generate a video clip. Returns a RenderResult (interaction, saved_path).

        Pass externally approved references for this shot when continuity matters.
        An unconditioned shot submits the original text-only input. The returned
        interaction id can be passed to :meth:`edit`.
        """
        if isinstance(shot, Shot):
            prompt = build_prompt(shot)
            aspect_ratio = aspect_ratio or shot.aspect_ratio
        else:
            prompt = shot
            aspect_ratio = aspect_ratio or "16:9"

        interaction = self.client.interactions.create(
            model=self.model,
            input=self._condition(prompt, references) if references else prompt,
            response_format={
                "type": "video",
                "aspect_ratio": aspect_ratio,
                "delivery": "uri",  # avoids the 4MB inline payload cap
            },
        )
        return RenderResult(interaction, self._save(interaction, out_path))

    def edit(
        self,
        previous_interaction_id: str,
        instruction: str,
        *,
        out_path: str | Path | None = None,
    ):
        """Revise a previous clip with a natural-language instruction.

        Keep instructions simple; add "Keep everything else the same." to hold
        continuity. Returns a RenderResult (interaction, saved_path).
        """
        interaction = self.client.interactions.create(
            model=self.model,
            previous_interaction_id=previous_interaction_id,
            input=instruction,
            response_format={"type": "video", "delivery": "uri"},
        )
        return RenderResult(interaction, self._save(interaction, out_path))

    # -- internals ---------------------------------------------------------

    @staticmethod
    def _condition(prompt: str, references: Sequence[ShotReference]) -> list[dict]:
        """Translate the studio's named references to ordered Omni input parts."""
        from PIL import Image

        from .output import fetch_reference

        counts = Counter(ref.kind for ref in references)
        image_count = len(references) - counts[ReferenceKind.MOTION]
        # Omni defaults to a ten-second generation, which allows up to three videos.
        if (
            image_count > 6
            or counts[ReferenceKind.MOTION] > 3
            or counts[ReferenceKind.CHARACTER] > 4
            or counts[ReferenceKind.STYLE] > 3
        ):
            raise ValueError("Shot exceeds the Omni reference budget; split coverage or revise references.")
        if any(not ref.subject.strip() for ref in references):
            raise ValueError("Every video reference must name its subject.")

        mime_types = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp"}
        parts = [{"type": "text", "text": prompt}]
        for ref in references:
            data = fetch_reference(ref.source)
            if ref.kind is ReferenceKind.MOTION:
                Studio._validate_motion(data, ref.subject)
                parts.extend((
                    {"type": "text", "text": f"The following video is a motion reference for {ref.subject}."},
                    {"type": "video", "data": base64.b64encode(data).decode("ascii"), "mime_type": "video/mp4"},
                ))
                continue
            try:
                with Image.open(BytesIO(data)) as image:
                    mime_type = mime_types.get(image.format)
                    image.verify()
            except (OSError, SyntaxError) as exc:
                raise ValueError(f"Unreadable video reference image for {ref.subject!r}.") from exc
            if mime_type is None:
                raise ValueError(f"Video reference for {ref.subject!r} must be PNG, JPEG, or WebP.")
            parts.extend((
                {"type": "text", "text": f"The following image is a {ref.kind.value} reference for {ref.subject}."},
                {"type": "image", "data": base64.b64encode(data).decode("ascii"), "mime_type": mime_type},
            ))
        return parts

    @staticmethod
    def _validate_motion(data: bytes, subject: str) -> None:
        """Require a decodable MP4 video of no more than three seconds."""
        from imageio_ffmpeg import get_ffmpeg_exe

        if (len(data) < 16 or data[4:8] != b"ftyp"
                or data[8:12] in (b"qt  ", b"M4A ") or data[8:11] in (b"3gp", b"3g2")):
            raise ValueError(f"Motion reference for {subject!r} must be an MP4 video.")
        try:
            with TemporaryDirectory() as directory:
                path = Path(directory) / "reference.mp4"
                path.write_bytes(data)
                result = subprocess.run(
                    [get_ffmpeg_exe(), "-v", "error", "-xerror", "-nostdin",
                     "-protocol_whitelist", "file", "-f", "mov", "-i", str(path),
                     "-map", "0:V:0", "-an", "-t", "3.2", "-fps_mode", "passthrough",
                     "-progress", "pipe:1", "-f", "null", "-"],
                    capture_output=True, text=True, check=True, timeout=30,
                )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError(f"Could not decode the MP4 motion reference for {subject!r}.") from exc
        times = re.findall(r"^out_time_us=(\d+)$", result.stdout, re.MULTILINE)
        if not times or int(times[-1]) == 0:
            raise ValueError(f"Motion reference for {subject!r} has no decodable video frames.")
        if int(times[-1]) > 3_000_000:
            raise ValueError(f"Motion reference for {subject!r} must be no longer than three seconds.")

    def _save(self, interaction, out_path: str | Path | None) -> Path:
        path = Path(out_path) if out_path else OUTPUT_DIR / f"clip_{int(time.time())}.mp4"
        path.parent.mkdir(parents=True, exist_ok=True)

        video = interaction.output_video
        data = getattr(video, "data", None)
        uri = getattr(video, "uri", None)

        if data:
            path.write_bytes(base64.b64decode(data))
        elif uri:
            self._download_uri(uri, path)
        else:
            raise RuntimeError("Interaction returned no video output.")
        return path

    def _download_uri(self, uri: str, path: Path) -> None:
        match = re.search(r"files/([^:?/]+)", uri)
        if match:
            file_id = match.group(1)
            while True:
                info = self.client.files.get(name=f"files/{file_id}")
                state = info.state.name
                if state == "ACTIVE":
                    break
                if state == "FAILED":
                    raise RuntimeError("Video generation failed during processing.")
                time.sleep(5)
        path.write_bytes(self.client.files.download(file=uri))

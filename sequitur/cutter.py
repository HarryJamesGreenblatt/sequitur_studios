"""The Cutter — executes an edit into a finished film with MoviePy.

Counterpart to :class:`~sequitur.studio.Studio` and
:class:`~sequitur.image.ImageStudio`: the edit grammar in :mod:`sequitur.edit`
*decides* the cuts; the Cutter *executes* them over the rendered coverage. It is a
deliberately **separate, swappable module** — the model layer (``edit.py``) stays
free of any rendering dependency so its decision state can live in a production
plan (a PM framework: Planner / ADO / GitHub Projects; see storyline 0005 / 0007),
while MoviePy lives only here on the data plane and is imported lazily.
"""

from __future__ import annotations

from bisect import bisect_right
from contextlib import ExitStack
from itertools import accumulate
from math import inf, nextafter
from tempfile import TemporaryDirectory
import time
from pathlib import Path

from .animatic import Animatic
from .config import OUTPUT_DIR
from .edit import Sequence, Transition
from .render import Medium, RenderResult


class Cutter:
    """Assemble a :class:`~sequitur.edit.Sequence`'s coverage into one film.

    render() -> stitch each clip's rendered ``source`` at its timeline position,
    applying the edit's transitions; returns a RenderResult (film, path).
    """

    medium = Medium.FILM

    def render(
        self,
        sequence: Sequence,
        *,
        out_path: str | Path | None = None,
        fps: int = 24,
    ) -> RenderResult:
        """Render the sequence to an .mp4. Raises if the edit is not renderable."""
        errors = [i for i in sequence.validate() if i.startswith("error")]
        if errors:
            raise ValueError(
                "Cannot render: the edit has blocking errors:\n  " + "\n  ".join(errors)
            )

        timeline = sequence.timeline()
        if not timeline:
            raise ValueError("Nothing to render: the sequence is empty.")

        missing = [e for e in timeline if not e.clip.source]
        if missing:
            raise ValueError(
                f"{len(missing)} of {len(timeline)} clip(s) have no rendered `source` to "
                "stitch — render the coverage (Studio) before cutting."
            )

        # Lazy import so edit.py and the model layer never require MoviePy.
        from moviepy import CompositeVideoClip, VideoFileClip, vfx

        placed = []
        for entry in timeline:
            vc = VideoFileClip(entry.clip.source)
            effects = self._transition_effects(entry.edit_in.transition, entry.edit_in.duration, vfx)
            if effects:
                vc = vc.with_effects(effects)
            # timeline() already offsets dissolves/wipes into the prior clip's tail.
            placed.append(vc.with_start(entry.start))

        film = CompositeVideoClip(placed)
        path = Path(out_path) if out_path else OUTPUT_DIR / f"film_{int(time.time())}.mp4"
        path.parent.mkdir(parents=True, exist_ok=True)
        film.write_videofile(str(path), fps=fps)
        return RenderResult(film, path)

    def render_animatic(self, plan: Animatic, *, out_path: Path) -> RenderResult:
        """Hold each panel for its authored frame count and mix timed scratch cues."""
        import numpy as np
        from moviepy import AudioFileClip, CompositeAudioClip, VideoClip
        from PIL import Image, ImageOps

        destination = out_path.resolve()
        sources = {panel.image for panel in plan.panels} | {cue.source for cue in plan.cues}
        if destination.suffix.lower() != ".mp4" or destination in sources:
            raise ValueError("Animatic output must be an MP4 distinct from its source media.")
        ends = list(accumulate(panel.frames for panel in plan.panels))
        images = {}
        for panel in plan.panels:
            if panel.image not in images:
                with Image.open(panel.image) as image:
                    resized = ImageOps.contain(ImageOps.exif_transpose(image).convert("RGB"), plan.size)
                    canvas = Image.new("RGB", plan.size)
                    canvas.paste(resized, ((canvas.width - resized.width) // 2, (canvas.height - resized.height) // 2))
                    images[panel.image] = np.array(canvas)

        def frame_at(seconds):
            index = min(round(seconds * plan.fps), plan.total_frames - 1)
            return images[plan.panels[bisect_right(ends, index)].image]

        seconds = plan.total_frames / plan.fps
        # MoviePy floors duration * fps when iterating the encoded frames.
        duration = nextafter(seconds, inf) if int(seconds * plan.fps) < plan.total_frames else seconds
        destination.parent.mkdir(parents=True, exist_ok=True)
        with ExitStack() as stack:
            scratch = Path(stack.enter_context(TemporaryDirectory(dir=destination.parent)))
            film = stack.enter_context(VideoClip(frame_at, duration=duration))
            sounds = []
            for cue in plan.cues:
                source = stack.enter_context(AudioFileClip(str(cue.source), fps=48000))
                length = cue.frames / plan.fps
                if length > source.duration:
                    raise ValueError(f"Animatic cue is longer than its source: {cue.source.name}")
                sounds.append(source.subclipped(0, length).with_start(cue.start_frame / plan.fps))
            if sounds:
                film = film.with_audio(CompositeAudioClip(sounds).with_duration(seconds))
            rendered = scratch / destination.name
            film.write_videofile(
                str(rendered), fps=plan.fps, codec="libx264", audio_codec="aac",
                audio_fps=48000, temp_audiofile=str(scratch / "scratch-audio.m4a"),
                ffmpeg_params=["-pix_fmt", "yuv420p"], logger=None,
            )
            rendered.replace(destination)
        return RenderResult(plan, destination)

    @staticmethod
    def _transition_effects(transition: Transition, duration: float, vfx):
        """Map an edit transition onto MoviePy incoming-clip effects."""
        d = duration or 1.0
        if transition in (Transition.FADE_IN, Transition.DIP_TO_BLACK):
            return [vfx.FadeIn(d)]
        if transition is Transition.FADE_OUT:
            return [vfx.FadeOut(d)]
        # Dissolve (and, for now, wipe) read as a cross-fade of the overlapped clips.
        if transition in (Transition.DISSOLVE, Transition.WIPE):
            return [vfx.CrossFadeIn(duration)]
        return []  # a straight cut needs no effect

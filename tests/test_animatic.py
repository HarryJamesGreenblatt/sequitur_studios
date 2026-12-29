"""Validate the storyboard timebase and production input boundaries."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import wave

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sequitur.animatic import Animatic


def storyboard():
    return {
        "schemaVersion": 1, "width": 64, "height": 36, "fps": 24, "totalFrames": 720,
        "panels": [{"image": "red.png", "frames": 192}, {"image": "blue.png", "frames": 528}],
        "cues": [{"source": "pop.wav", "startFrame": 360, "frames": 12}],
    }


def _load(root, data):
    for name in ("red.png", "blue.png", "pop.wav"):
        (root / name).touch()
    (root / "board.json").write_text(json.dumps(data), encoding="utf-8")
    return Animatic.load(Path("board.json"), project_root=root)


def test_animatic_loads_panel_and_cue_frame_counts():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        plan = _load(root, storyboard())
        assert plan.total_frames / plan.fps == 30
        assert [panel.frames for panel in plan.panels] == [192, 528]
        assert plan.panels[0].image == (root / "red.png").resolve()
        assert (plan.cues[0].start_frame, plan.cues[0].frames) == (360, 12)


def test_animatic_rejects_timing_drift_and_foreign_media():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        for field, value, expected in [
            ("totalFrames", 719, "sum to totalFrames"),
            ("fps", True, "fps must be an integer"),
            ("cues", [{"source": "pop.wav", "startFrame": 710, "frames": 12}], "extends past totalFrames"),
            ("panels", [{"image": "../red.png", "frames": 720}], "inside its production workspace"),
            ("panels", [{"image": str(root / "red.png"), "frames": 720}], "project-relative"),
        ]:
            try:
                _load(root, {**storyboard(), field: value})
            except ValueError as exc:
                assert expected in str(exc), str(exc)
            else:
                raise AssertionError(f"Accepted invalid {field}: {value}")


def test_workspace_exports_exactly_720_frames_with_the_cue_at_15_seconds():
    import imageio_ffmpeg
    import numpy as np
    from moviepy import VideoFileClip
    from PIL import Image

    engine = Path(__file__).resolve().parent.parent
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "production.json").write_text(json.dumps({
            "schemaVersion": 1, "organization": "example-org", "projectName": "Film",
            "projectId": "11111111-1111-4111-8111-111111111111",
            "process": "FilmProcess", "artifactNamespace": "Film",
        }), encoding="utf-8")
        Image.new("RGB", (40, 36), "red").save(root / "red.png")
        Image.new("RGB", (64, 20), "blue").save(root / "blue.png")
        with wave.open(str(root / "pop.wav"), "wb") as audio:
            audio.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
            samples = np.arange(48000)
            audio.writeframes((10000 * np.sin(2 * np.pi * 440 * samples / 48000)).astype("<i2").tobytes())
        _load(root, storyboard())
        output = root / ".local" / "scratch" / "animatic.mp4"
        result = subprocess.run([
            sys.executable, str(engine / "scripts" / "production_workspace.py"),
            "--project-root", str(root), "animatic", "--board", "board.json",
        ], capture_output=True, text=True, timeout=90)
        assert result.returncode == 0, result.stderr
        assert imageio_ffmpeg.count_frames_and_secs(str(output))[0] == 720
        with VideoFileClip(str(output)) as clip:
            assert clip.fps == 24 and clip.duration == 30
            assert clip.get_frame(191 / 24 + 0.001)[18, 32, 0] > 200
            assert clip.get_frame(192 / 24 + 0.001)[18, 32, 2] > 200
            assert np.max(np.abs(clip.audio.get_frame(np.linspace(14.8, 14.9, 500)))) < 0.01
            assert np.max(np.abs(clip.audio.get_frame(np.linspace(15.1, 15.2, 500)))) > 0.1
            assert np.max(np.abs(clip.audio.get_frame(np.linspace(15.6, 15.7, 500)))) < 0.01


if __name__ == "__main__":
    for run in [value for key, value in sorted(globals().items()) if key.startswith("test_")]:
        run()
        print(f"ok {run.__name__}")

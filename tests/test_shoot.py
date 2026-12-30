"""Verify that the project-bound shoot only consumes the exact approved media."""

import base64
import json
from io import BytesIO
from pathlib import Path
import sys
import subprocess
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from uuid import UUID

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.shoot import ShootSpec, run_shot
from sequitur.config import AzureDevOpsConfig
from sequitur.production import AzureDevOpsProduction
from sequitur.render import RenderResult
from sequitur.workspace import ProductionWorkspace


ATTACHMENT = UUID("22222222-2222-4222-8222-222222222222")
STILL_ATTACHMENT = UUID("33333333-3333-4333-8333-333333333333")
PROJECT = "11111111-1111-4111-8111-111111111111"
APPROVAL = f"look-reference; approved-attachment-{ATTACHMENT}"


def _fixture(directory, kind="prop"):
    root = Path(directory).resolve()
    workspace = ProductionWorkspace(root, "org", "Film", PROJECT, "Process", "Film")
    spec_path = root / "shot.json"
    spec_path.write_text(json.dumps({
        "schemaVersion": 1, "projectId": PROJECT, "shotId": 10, "prompt": "The box opens.",
        "references": [{"kind": kind, "subject": "the box", "reviewId": 20, "attachmentId": str(ATTACHMENT)}],
    }))
    spec = ShootSpec.load(workspace, spec_path)
    review = {
        "fields": {"System.State": "Done", "System.Tags": APPROVAL},
        "relations": [{"rel": "AttachedFile",
                       "url": f"https://dev.azure.com/org/{PROJECT}/_apis/wit/attachments/{ATTACHMENT}"}],
    }
    shot = {"fields": {"System.Tags": "shoot-approved"}}
    board = Mock()
    board.read_production_item.side_effect = lambda item_id, **_: {10: shot, 20: review}[item_id]
    with BytesIO() as data:
        Image.new("RGB", (4, 4), "red").save(data, format="PNG")
        board.read_reference_attachment.return_value = data.getvalue()
    return workspace, spec, board, shot, review


def _synthetic_motion(path, seconds):
    from imageio_ffmpeg import get_ffmpeg_exe

    subprocess.run([get_ffmpeg_exe(), "-v", "error", "-f", "lavfi",
                    "-i", "testsrc2=size=96x54:rate=10", "-t", str(seconds),
                    "-c:v", "libx264", str(path)], check=True, timeout=30)
    return path.read_bytes()


def test_approved_motion_and_still_use_distinct_media_parts_in_the_sdk_request():
    try:
        import httpx2 as httpx
    except ImportError:
        import httpx
    from google import genai
    from google.genai import types
    from sequitur.studio import Studio

    with TemporaryDirectory() as directory:
        workspace, _, board, shot, review = _fixture(directory, "motion")
        spec_path = workspace.root / "shot.json"
        spec_json = json.loads(spec_path.read_text())
        spec_json["references"].append({
            "kind": "prop", "subject": "the box finish", "reviewId": 21, "attachmentId": str(STILL_ATTACHMENT),
        })
        spec_path.write_text(json.dumps(spec_json))
        spec = ShootSpec.load(workspace, spec_path)
        still_review = {
            "fields": {"System.State": "Done", "System.Tags": f"look-reference; approved-attachment-{STILL_ATTACHMENT}"},
            "relations": [{"rel": "AttachedFile",
                           "url": f"https://dev.azure.com/org/{PROJECT}/_apis/wit/attachments/{STILL_ATTACHMENT}"}],
        }
        board.read_production_item.side_effect = lambda item_id, **_: {10: shot, 20: review, 21: still_review}[item_id]
        still = board.read_reference_attachment.return_value
        motion = _synthetic_motion(workspace.root / "fixture.mp4", 3)
        board.read_reference_attachment.side_effect = {ATTACHMENT: motion, STILL_ATTACHMENT: still}.__getitem__
        assert run_shot(workspace, board, spec)["rendered"] is False
        requests = []

        def respond(request):
            body = json.loads(request.content)
            requests.append(body)
            return httpx.Response(200, json={
                "id": "v1_synthetic", "object": "interaction", "status": "completed",
                "steps": [{"type": "model_output", "content": [
                    {"type": "video", "mime_type": "video/mp4",
                     "data": base64.b64encode(motion).decode("ascii")},
                ]}],
            })

        with httpx.Client(transport=httpx.MockTransport(respond)) as transport:
            client = genai.Client(api_key="synthetic-key", http_options=types.HttpOptions(httpx_client=transport))
            with patch("sequitur.studio.get_api_key"), patch("sequitur.studio.genai.Client", return_value=client):
                result = run_shot(workspace, board, spec, execute=True, make_renderer=Studio)

        body, = requests
        (step,) = body["input"]
        prompt, motion_label, video, still_label, image = step["content"]
        assert body["model"] == "gemini-omni-1.2-flash"
        assert prompt["text"] == spec.prompt and "motion reference for the box" in motion_label["text"]
        assert video["type"] == "video" and video["mime_type"] == "video/mp4"
        assert base64.b64decode(video["data"]) == motion
        assert "the box finish" in still_label["text"]
        assert image["type"] == "image" and image["mime_type"] == "image/png"
        assert base64.b64decode(image["data"]) == still
        assert result.read_bytes() == motion


def test_motion_preflight_rejects_non_mp4_and_oversized_duration():
    with TemporaryDirectory() as directory:
        workspace, spec, board, _, _ = _fixture(directory, "motion")
        for data, expected in (
            (board.read_reference_attachment.return_value, "must be an MP4"),
            (_synthetic_motion(workspace.root / "long.mp4", 3.1), "no longer than three seconds"),
        ):
            board.read_reference_attachment.return_value = data
            renderer = Mock(side_effect=AssertionError("Preflight rendered"))
            try:
                run_shot(workspace, board, spec, make_renderer=renderer)
            except ValueError as exc:
                assert expected in str(exc)
            else:
                raise AssertionError("Invalid motion reference passed preflight")
            renderer.assert_not_called()
            assert not list(workspace.scratch.iterdir())


def test_preflight_fetches_approved_bytes_without_constructing_a_renderer():
    with TemporaryDirectory() as directory:
        workspace, spec, board, shot, _ = _fixture(directory)
        shot["fields"]["System.Tags"] = ""
        renderer = Mock(side_effect=AssertionError("Preflight rendered"))
        result = run_shot(workspace, board, spec, make_renderer=renderer)
        assert result == {"shot": 10, "references": [str(ATTACHMENT)], "shootApproved": False, "rendered": False}
        board.read_reference_attachment.assert_called_once_with(ATTACHMENT)
        renderer.assert_not_called()
        assert not list(workspace.scratch.iterdir())


def test_render_refuses_missing_or_mismatched_review_and_missing_greenlight():
    for reason in ("pending", "unpinned", "missing attachment", "no shoot greenlight", "motion without greenlight"):
        with TemporaryDirectory() as directory:
            workspace, spec, board, shot, review = _fixture(directory, "motion" if reason.startswith("motion") else "prop")
            if reason == "pending":
                review["fields"]["System.State"] = "To do"
            elif reason == "unpinned":
                review["fields"]["System.Tags"] = "look-reference; approved"
            elif reason == "missing attachment":
                review["relations"] = []
            else:
                shot["fields"]["System.Tags"] = ""
            renderer = Mock(side_effect=AssertionError("Approval gate rendered"))
            try:
                run_shot(workspace, board, spec, execute=True, make_renderer=renderer)
            except ValueError as exc:
                assert ("no Producer shoot greenlight" if reason.endswith("greenlight") else "not approved") in str(exc)
            else:
                raise AssertionError(f"Gate accepted {reason}")
            board.read_reference_attachment.assert_not_called()
            renderer.assert_not_called()


def test_approved_render_uses_the_board_bytes_and_project_scratch():
    with TemporaryDirectory() as directory:
        workspace, spec, board, _, _ = _fixture(directory)
        renderer = Mock()

        def render(prompt, *, references, out_path):
            reference, = references
            assert prompt == spec.prompt and reference.subject == "the box"
            assert reference.source.read_bytes() == board.read_reference_attachment.return_value
            assert out_path == workspace.scratch / "shot-10.mp4"
            return RenderResult(None, out_path)

        renderer.render.side_effect = render
        assert run_shot(workspace, board, spec, execute=True, make_renderer=lambda: renderer) == workspace.scratch / "shot-10.mp4"
        renderer.render.assert_called_once()


def test_board_read_rejects_foreign_work_items_even_when_using_project_url():
    provider = AzureDevOpsProduction(config=AzureDevOpsConfig("https://dev.azure.com/org", "Film", project_id=PROJECT))
    with patch.object(provider, "_request", return_value={
        "id": 20, "fields": {"System.TeamProject": "DifferentFilm", "System.WorkItemType": "Deliverable"},
    }):
        try:
            provider.read_production_item(20, work_item_type="Deliverable")
        except ValueError as exc:
            assert "not a Deliverable in this production" in str(exc)
        else:
            raise AssertionError("Foreign work item was accepted")


if __name__ == "__main__":
    for test in [value for key, value in sorted(globals().items()) if key.startswith("test_")]:
        test()
        print(f"ok {test.__name__}")

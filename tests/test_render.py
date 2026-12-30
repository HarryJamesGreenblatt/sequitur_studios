"""Smoke tests for the renderer seam — the execution-plane protocol + registry.

Asserts against the *public* package surface (``sequitur``). Constructs only the
dependency-free backend (``Cutter``); the API-client backends are checked at the
class level so this test needs no credentials. Run directly
(``python tests/test_render.py``) or via pytest.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sequitur import (  # noqa: E402
    Cutter,
    ImageStudio,
    Medium,
    RenderResult,
    Renderer,
    SpeechRenderer,
    Studio,
    register,
    registered_media,
    renderer_for,
)


def test_each_backend_declares_its_medium() -> None:
    assert Studio.medium is Medium.VIDEO
    assert ImageStudio.medium is Medium.STILL
    assert SpeechRenderer.medium is Medium.VOICE
    assert Cutter.medium is Medium.FILM


def test_render_result_is_a_raw_ref_pair() -> None:
    r = RenderResult("native-result", Path("out.mp4"))
    raw, ref = r  # unpacks like the legacy 2-tuple callers still expect
    assert raw == "native-result" and ref == Path("out.mp4")
    assert r.raw == "native-result" and r.ref == Path("out.mp4")


def test_registry_covers_every_medium() -> None:
    assert set(registered_media()) == set(Medium)


def test_renderer_for_builds_and_satisfies_the_protocol() -> None:
    # Cutter needs no API client, so it can be built and structurally checked here.
    cutter = renderer_for(Medium.FILM)
    assert isinstance(cutter, Cutter)
    assert isinstance(cutter, Renderer)  # runtime_checkable structural match


def test_registry_is_overridable() -> None:
    sentinel = object()
    register(Medium.FILM, lambda: sentinel)
    try:
        assert renderer_for(Medium.FILM) is sentinel
    finally:
        register(Medium.FILM, Cutter)  # restore the default factory


def test_unknown_medium_raises() -> None:
    register(Medium.FILM, Cutter)  # ensure a clean baseline
    empty = Medium.FILM
    # A medium with no factory reports clearly.
    from sequitur.render import _FACTORIES

    saved = _FACTORIES.pop(empty)
    try:
        raised = False
        try:
            renderer_for(empty)
        except LookupError:
            raised = True
        assert raised
    finally:
        _FACTORIES[empty] = saved


def test_video_studio_conditions_distinct_shots_with_their_named_images() -> None:
    import base64
    import tempfile
    from types import SimpleNamespace
    from unittest.mock import Mock, patch

    from PIL import Image
    from sequitur.conditioning import ReferenceKind, ShotReference

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        portrait, prop, setting = (root / name for name in ("portrait.png", "prop.png", "set.png"))
        for path, colour in [(portrait, "blue"), (prop, "red"), (setting, "green")]:
            Image.new("RGB", (4, 4), colour).save(path)
        chosen = [
            ShotReference(ReferenceKind.CHARACTER, "Morgan", portrait),
            ShotReference(ReferenceKind.PROP, "toolbox", prop),
            ShotReference(ReferenceKind.SET, "workshop", setting),
        ]
        client = Mock()
        client.interactions.create.return_value = SimpleNamespace(
            output_video=SimpleNamespace(data=base64.b64encode(b"fake MP4"), uri=None),
        )
        with patch("sequitur.studio.get_api_key"), patch("sequitur.studio.genai.Client", return_value=client):
            studio = Studio()
        for index, scene in enumerate(("The toolbox opens.", "Morgan reacts.")):
            studio.render(scene, references=chosen, out_path=root / f"shot-{index}.mp4")
            parts = client.interactions.create.call_args.kwargs["input"]
            assert parts[0] == {"type": "text", "text": scene}
            assert len(parts) == 7
            for pos, ref in enumerate(chosen):
                assert ref.subject in parts[2 * pos + 1]["text"]
                assert ref.kind.value in parts[2 * pos + 1]["text"]
                image = parts[2 * pos + 2]
                assert image["type"] == "image" and image["mime_type"] == "image/png"
                assert base64.b64decode(image["data"]) == ref.source.read_bytes()
        studio.render("Text-only compatibility", out_path=root / "plain.mp4")
        assert client.interactions.create.call_args.kwargs["input"] == "Text-only compatibility"


def test_video_studio_refuses_to_drop_overbudget_references() -> None:
    from unittest.mock import Mock, patch

    from sequitur.conditioning import ReferenceKind, ShotReference

    refs = [ShotReference(ReferenceKind.CHARACTER, str(i), Path("missing.png")) for i in range(5)]
    client = Mock()
    with patch("sequitur.studio.get_api_key"), patch("sequitur.studio.genai.Client", return_value=client):
        studio = Studio()
    try:
        studio.render("Too many references", references=refs)
    except ValueError as exc:
        assert "reference budget" in str(exc)
    else:
        raise AssertionError("Overbudget request was not rejected")
    client.interactions.create.assert_not_called()


def test_image_studio_sends_generation_and_reference_edits_to_azure_v1() -> None:
    import base64
    import tempfile
    from unittest.mock import patch

    from openai import OpenAI

    from sequitur.config import AzureImageConfig

    try:
        import httpx2 as httpx
    except ImportError:
        import httpx

    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={
            "created": 1, "data": [{"b64_json": base64.b64encode(b"output").decode("ascii")}],
        })

    config = AzureImageConfig("https://studio.example.com/", "studio-sunburst", "v1", "test-key")
    with httpx.Client(transport=httpx.MockTransport(respond)) as http_client:
        with patch("openai.OpenAI", side_effect=lambda **kw: OpenAI(http_client=http_client, **kw)):
            studio = ImageStudio(config)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            reference = root / "cast.png"
            reference.write_bytes(b"reference-image")
            for name, refs in (("plain", None), ("conditioned", [reference])):
                result = studio.render("A clay figure", references=refs, out_path=root / f"{name}.png")
                assert result.ref.read_bytes() == b"output"

    assert [r.url.path for r in requests] == ["/openai/v1/images/generations", "/openai/v1/images/edits"]
    assert all(r.url.params["api-version"] == "preview" for r in requests)
    assert all(r.url.host == "studio.example.com" for r in requests)
    assert b"studio-sunburst" in requests[0].content
    assert b"studio-sunburst" in requests[1].content
    assert b"reference-image" in requests[1].content


def test_image_studio_keeps_explicit_versioned_azure_configuration() -> None:
    from unittest.mock import patch

    from sequitur.config import AzureImageConfig

    config = AzureImageConfig("https://studio.example.com/", "studio-image", "2025-04-01-preview", "test-key")
    with patch("openai.AzureOpenAI") as factory:
        studio = ImageStudio(config)
    factory.assert_called_once_with(
        azure_endpoint=config.endpoint, api_key=config.api_key, azure_ad_token_provider=None,
        api_version=config.api_version,
    )
    assert studio.client is factory.return_value


def test_image_entra_auth_does_not_read_the_legacy_image_key() -> None:
    import os
    from unittest.mock import patch

    from sequitur.config import get_azure_image_config

    settings = {
        "AZURE_OPENAI_IMAGE_ENDPOINT": "https://studio.example.com",
        "AZURE_OPENAI_IMAGE_AUTH": "entra",
    }
    with patch.dict(os.environ, settings, clear=True), patch("sequitur.config._get_secret") as secret:
        assert get_azure_image_config().api_key is None
        secret.assert_not_called()
        os.environ["AZURE_OPENAI_IMAGE_AUTH"] = "key"
        assert get_azure_image_config().api_key == secret.return_value
        secret.assert_called_once_with("azure-openai-image-key")


def test_image_studio_conditions_a_still_on_reference_images() -> None:
    # References route to the gpt-image EDITS endpoint (the casting-consistency lock,
    # storyline 0055); without them the render takes the plain generation path. An
    # injected client keeps this offline — no endpoint, credential, or network.
    import base64
    import tempfile
    import types

    def _result():
        b64 = base64.b64encode(b"img-bytes").decode()
        return types.SimpleNamespace(data=[types.SimpleNamespace(b64_json=b64)])

    recorded: dict = {}

    class _Images:
        def generate(self, **kw):
            recorded["generate"] = kw
            return _result()

        def edit(self, **kw):
            recorded["edit"] = {**kw, "image_names": [f.name for f in kw["image"]]}
            return _result()

    class _Client:
        images = _Images()

    cfg = types.SimpleNamespace(deployment="gpt-image-1")
    studio = ImageStudio(cfg, client=_Client())

    with tempfile.TemporaryDirectory() as d:
        ref = Path(d) / "nora-locked.png"
        ref.write_bytes(b"reference-bytes")

        conditioned = Path(d) / "scene.png"
        result = studio.render(
            "Nora on the platform at dusk", references=[ref], out_path=conditioned
        )
        # Routed to edit, conditioned on the locked reference — not generate.
        assert "edit" in recorded and "generate" not in recorded
        assert recorded["edit"]["image_names"] == [str(ref)]
        assert result.ref == conditioned and conditioned.read_bytes()

        recorded.clear()
        plain = Path(d) / "plain.png"
        studio.render("a lighthouse in a storm", out_path=plain)
        # No references -> the plain generation path.
        assert "generate" in recorded and "edit" not in recorded


def test_image_studio_derives_references_from_a_shots_cast() -> None:
    # A Shot carrying a cast Character with a locked reference conditions the render
    # automatically — the backend owns its conditioning (storyline 0057), no explicit
    # references argument needed.
    import base64
    import tempfile
    import types

    from sequitur import Actor, Character, Shot

    def _result():
        b64 = base64.b64encode(b"img-bytes").decode()
        return types.SimpleNamespace(data=[types.SimpleNamespace(b64_json=b64)])

    recorded: dict = {}

    class _Images:
        def generate(self, **kw):
            recorded["generate"] = kw
            return _result()

        def edit(self, **kw):
            recorded["edit"] = {**kw, "image_names": [f.name for f in kw["image"]]}
            return _result()

    class _Client:
        images = _Images()

    cfg = types.SimpleNamespace(deployment="gpt-image-1")
    studio = ImageStudio(cfg, client=_Client())

    with tempfile.TemporaryDirectory() as d:
        ref = Path(d) / "nora-locked.png"
        ref.write_bytes(b"reference-bytes")
        nora = Character(name="Nora", candidates=[Actor(look="weathered", reference=str(ref))])
        nora.select(nora.candidates[0])
        shot = Shot(scene="a platform at dusk", cast=[nora])

        out = Path(d) / "scene.png"
        studio.render(shot, out_path=out)
        # The shot's locked cast reference conditioned the render via the edit endpoint.
        assert "edit" in recorded and recorded["edit"]["image_names"] == [str(ref)]
        assert out.read_bytes()


def test_image_studio_fetches_a_url_reference_then_conditions() -> None:
    # A share-URL reference (a GraphOutputStore ref) is fetched to bytes, then conditioned
    # on via the edit endpoint (fetch-then-condition, storyline 0058).
    import base64
    import tempfile
    import types

    import sequitur.output as _output

    def _result():
        b64 = base64.b64encode(b"img-bytes").decode()
        return types.SimpleNamespace(data=[types.SimpleNamespace(b64_json=b64)])

    recorded: dict = {}

    class _Images:
        def edit(self, **kw):
            recorded["names"] = [getattr(f, "name", None) for f in kw["image"]]
            recorded["data"] = [f.read() for f in kw["image"]]
            return _result()

    class _Client:
        images = _Images()

    cfg = types.SimpleNamespace(deployment="gpt-image-1")
    studio = ImageStudio(cfg, client=_Client())

    saved = _output.fetch_reference
    _output.fetch_reference = lambda ref, **_: b"fetched-share-bytes"
    try:
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "scene.png"
            studio.render(
                "Nora on the platform",
                references=["https://contoso.sharepoint.com/x/nora-locked.png"],
                out_path=out,
            )
            # The URL was fetched to bytes and passed to the edit endpoint under its name.
            assert recorded["data"] == [b"fetched-share-bytes"]
            assert recorded["names"] == ["nora-locked.png"]
    finally:
        _output.fetch_reference = saved


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"ok  {t.__name__}")
    print(f"\n{len(tests)} passed")

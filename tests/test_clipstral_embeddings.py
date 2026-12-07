import sys
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from PIL import Image

from slidedesk import SlideProject, clipstral_embeddings, embeddings


@pytest.fixture
def project(tmp_path, monkeypatch):
    project = SlideProject(tmp_path)
    (tmp_path / "deck.pptx").touch()
    deck = project.conn.execute(
        "INSERT INTO decks (pptx_path, pptx_mtime) VALUES ('deck.pptx', 0)"
    ).lastrowid
    for i in range(3):
        project.conn.execute(
            "INSERT INTO slides (deck_id, index_in_deck, text) VALUES (?, ?, ?)",
            (deck, i, "" if i == 0 else f"<p>text {i}</p>"),
        )
    project.conn.commit()
    layouts = []

    def slide_image(sid, layout=True):
        layouts.append(layout)
        return Image.new("RGB", (32, 32))
    project.layouts = layouts
    monkeypatch.setattr(project, "slide_image", slide_image)
    monkeypatch.setattr(clipstral_embeddings, "is_available", lambda: True)
    monkeypatch.setattr(clipstral_embeddings, "embed_image", Mock(return_value=[1.0, 0.0]))
    monkeypatch.setattr(clipstral_embeddings, "embed_text", Mock(return_value=[0.0, 1.0]))
    try:
        yield project
    finally:
        project.close()


def count(project, table):
    return project.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def test_text_and_image_vectors_are_stored_separately(project):
    # 3 images, then the remaining budget goes to the 2 slides with text.
    assert project.embed_clipstral_pending(limit=4) == 4
    assert project.embed_clipstral_pending() == 1
    assert project.embed_clipstral_pending() == 0
    assert count(project, "slide_clipstral_image_embeddings") == 3
    assert count(project, "slide_clipstral_text_embeddings") == 2
    assert project.layouts == [False] * 3
    clipstral_embeddings.embed_text.assert_any_call("text 1", clipstral_embeddings.MODEL)
    status = project.embedding_status()
    assert status["clipstral_image"] == {"available": True, "enabled": True, "total": 3, "embedded": 3}
    assert status["clipstral_text"] == {"available": True, "enabled": True, "total": 2, "embedded": 2}
    # Image vectors follow the rendered source; text vectors follow the slide text.
    (project.folder / "deck.pptx").write_bytes(b"changed deck")
    assert project.embedding_status()["clipstral_image"]["embedded"] == 0
    assert project.embedding_status()["clipstral_text"]["embedded"] == 2
    assert project.embed_clipstral_pending() == 3
    project.conn.execute("DELETE FROM slides")
    project.conn.commit()
    assert count(project, "slide_clipstral_image_embeddings") == 0
    assert count(project, "slide_clipstral_text_embeddings") == 0


def test_similar_cached_per_modality(project):
    clipstral_embeddings.embed_image.side_effect = [[1, 0], [0, 1], [0.9, 0.1]]
    clipstral_embeddings.embed_text.side_effect = [[1, 0], [0, 1]]
    project.embed_clipstral_pending()
    assert project._similar_cached(1, clipstral="image") == [3, 2]
    assert project._similar_cached(2, clipstral="text") == [3]
    with pytest.raises(ValueError):
        project._similar_cached(1, clipstral="video")


def test_model_is_loaded_once_and_shared(monkeypatch):
    class Tensor:
        def __init__(self, value):
            self.value = value

        def to(self, *args, **kwargs):
            return self

    features = MagicMock(spec=["__getitem__"])
    features.__getitem__.return_value = (SimpleNamespace(
        float=lambda: SimpleNamespace(cpu=lambda: SimpleNamespace(tolist=lambda: [0.6, 0.8]))))
    encoder = Mock(dtype="float32", spec=["eval", "to", "dtype",
                                         "get_text_features", "get_image_features"])
    encoder.get_text_features.return_value = features
    encoder.get_image_features.return_value = features
    model_class = Mock()
    model_class.from_pretrained.return_value = encoder
    tokenizer = Mock(return_value={"input_ids": Tensor("ids"), "attention_mask": Tensor("mask")})
    processor = Mock(return_value={"pixel_values": ["pixels"]})
    tokenizer_class = Mock()
    tokenizer_class.from_pretrained.return_value = tokenizer
    processor_class = Mock()
    processor_class.from_pretrained.return_value = processor
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(
        inference_mode=nullcontext, bfloat16="bfloat16", float32="float32",
        as_tensor=Tensor))
    monkeypatch.setitem(sys.modules, "transformers", SimpleNamespace(
        AutoModel=model_class, AutoTokenizer=tokenizer_class,
        AutoImageProcessor=processor_class))
    monkeypatch.setattr(clipstral_embeddings, "_models", {})
    assert clipstral_embeddings.embed_text("cells") == [0.6, 0.8]
    with Image.new("RGBA", (16, 16)) as image:
        assert clipstral_embeddings.embed_image(image) == [0.6, 0.8]
    pinned = {"revision": clipstral_embeddings.REVISION, "trust_remote_code": True}
    model_class.from_pretrained.assert_called_once_with(
        clipstral_embeddings.REPO, **pinned, dtype="float32", low_cpu_mem_usage=False)
    tokenizer_class.from_pretrained.assert_called_once_with(clipstral_embeddings.REPO, **pinned)
    processor_class.from_pretrained.assert_called_once_with(clipstral_embeddings.REPO, **pinned)
    tokenizer.assert_called_once_with(["cells"], padding=True, truncation=True,
                                      return_tensors="pt")
    assert processor.call_args.args[0][0].mode == "RGB"


def test_failures_raise_embedding_error(monkeypatch):
    monkeypatch.setattr(clipstral_embeddings, "_load", Mock(side_effect=OSError("offline")))
    with pytest.raises(embeddings.EmbeddingError):
        clipstral_embeddings.embed_text("x")
    with pytest.raises(embeddings.EmbeddingError):
        clipstral_embeddings.preload()


def test_preload_loads_text_encoder(monkeypatch):
    load = Mock()
    monkeypatch.setattr(clipstral_embeddings, "_load", load)
    clipstral_embeddings.preload()
    load.assert_called_once_with(clipstral_embeddings.MODEL)


def test_unrenderable_slides_do_not_starve_others(project, monkeypatch):
    def render(sid, layout=True):
        if sid < 2:
            raise FileNotFoundError("render unavailable")
        return Image.new("RGB", (32, 32))
    monkeypatch.setattr(project, "slide_image", render)
    assert project._embed_images_into(
        "slide_clipstral_image_embeddings", project.CLIPSTRAL_MODEL,
        clipstral_embeddings.embed_image, "image", 1, None) == 1
    assert count(project, "slide_clipstral_image_embeddings") == 1


@pytest.mark.parametrize("change", ["delete", "pptx"])
def test_concurrent_refresh_discards_image_vector(project, monkeypatch, change):
    def embed(image, model):
        if change == "delete":
            with project._conn_lock:
                project.conn.execute("DELETE FROM slides")
                project.conn.commit()
        else:
            with (project.folder / "deck.pptx").open("ab") as pptx:
                pptx.write(b"changed")
        return [1.0, 0.0]
    monkeypatch.setattr(clipstral_embeddings, "embed_image", embed)
    assert project._embed_images_into(
        "slide_clipstral_image_embeddings", project.CLIPSTRAL_MODEL,
        clipstral_embeddings.embed_image, "image", 20, None) == 0


def test_bulk_source_keys_match_single_lookup(tmp_path):
    project = SlideProject(tmp_path)
    try:
        for name in ("a.pptx", "b.pptx", "missing.pptx"):
            if name != "missing.pptx":
                (tmp_path / name).write_bytes(name.encode())
            deck = project.conn.execute(
                "INSERT INTO decks (pptx_path, pptx_mtime) VALUES (?, 0)", (name,)
            ).lastrowid
            for i in range(3):
                project.conn.execute(
                    "INSERT INTO slides (deck_id, index_in_deck, text) VALUES (?, ?, 'x')", (deck, i)
                )
        project.conn.commit()
        slide_ids = [r[0] for r in project.conn.execute("SELECT id FROM slides")]
        expected = {sid: project._image_source_key(sid) for sid in slide_ids}
        expected = {sid: key for sid, key in expected.items() if key is not None}
        assert len(expected) == 6
        assert project._image_source_keys() == expected
        # Keys carry the strip-layout flag, so vectors computed from full-layout
        # renderings (flag False) in existing projects are recomputed.
        assert all(key.endswith(", True)") for key in expected.values())
    finally:
        project.close()


def test_similar_slides_checks_source_keys_in_bulk(project, monkeypatch):
    clipstral_embeddings.embed_image.side_effect = [[1, 0], [0, 1], [0.9, 0.1]]
    project.embed_clipstral_pending()
    monkeypatch.setattr(project, "_image_source_key", Mock(side_effect=AssertionError))
    assert [s.id for s in project.similar_slides(1, top_k=4)] == [3, 2]

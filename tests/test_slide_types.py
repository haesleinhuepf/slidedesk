"""Slide sizes, slide type classification and the search filters built on them."""
import json
from unittest.mock import Mock

import pytest
from pptx import Presentation
from pptx.util import Inches

from slidedesk import SlideProject, clipstral_embeddings, embeddings, images, slide_types
from slidedesk.scanner import BackgroundScanner
from slidedesk.server.app import create_app

ALL_TYPES = {"slide_types": list(slide_types.SLIDE_TYPES), "orientation": "all"}


@pytest.fixture
def project(tmp_path):
    """Six slides: landscape title/content/exercise/other, a portrait content slide
    and a slide without size or type. All have text and image embeddings."""
    project = SlideProject(tmp_path)
    (tmp_path / "deck.pptx").touch()
    deck = project.conn.execute(
        "INSERT INTO decks (pptx_path, pptx_mtime) VALUES ('deck.pptx', 0)"
    ).lastrowid
    landscape, portrait = (16, 9), (9, 16)
    slides = [("title", landscape), ("content", landscape), ("exercise", landscape),
              ("other", landscape), ("content", portrait), (None, (None, None))]
    for index, (slide_type, (width, height)) in enumerate(slides):
        slide_id = project.conn.execute(
            "INSERT INTO slides (deck_id, index_in_deck, text, width, height) "
            "VALUES (?, ?, 'cells', ?, ?)", (deck, index, width, height),
        ).lastrowid
        if slide_type is not None:
            project.conn.execute(
                "INSERT INTO slide_types VALUES (?, ?, 'key', ?, 0)",
                (slide_id, slide_types.MODEL, slide_type),
            )
    project.conn.commit()
    for slide_id in range(1, 7):
        vector = embeddings.pack_vector([1.0, slide_id / 10])
        project.conn.execute(
            "INSERT INTO slide_clipstral_image_embeddings VALUES (?, ?, ?, ?, 0)",
            (slide_id, project.CLIPSTRAL_MODEL, project._image_source_key(slide_id), vector),
        )
        project.conn.execute(
            "INSERT INTO slide_clipstral_text_embeddings VALUES (?, ?, ?, 0)",
            (slide_id, project.CLIPSTRAL_MODEL, vector),
        )
    project.conn.commit()
    try:
        yield project
    finally:
        project.close()


def save_deck(path, width, height, count=2):
    prs = Presentation()
    prs.slide_width, prs.slide_height = Inches(width), Inches(height)
    for _ in range(count):
        prs.slides.add_slide(prs.slide_layouts[6])
    prs.save(str(path))


@pytest.fixture
def no_rendering(monkeypatch):
    monkeypatch.setattr(images, "render_deck", lambda *args, **kwargs: None)


def test_scan_stores_slide_sizes(tmp_path, no_rendering):
    save_deck(tmp_path / "wide.pptx", 13.333, 7.5)
    save_deck(tmp_path / "tall.pptx", 7.5, 10)
    project = SlideProject(tmp_path)
    try:
        project.scan()
        sizes = {deck.name: {(s.width, s.height) for s in project.slides(deck.id)}
                 for deck in project.decks()}
        assert sizes == {"wide.pptx": {(Inches(13.333), Inches(7.5))},
                         "tall.pptx": {(Inches(7.5), Inches(10))}}
    finally:
        project.close()


def test_scan_fills_in_sizes_of_previously_indexed_decks(tmp_path, no_rendering):
    save_deck(tmp_path / "deck.pptx", 7.5, 10)
    project = SlideProject(tmp_path)
    try:
        project.scan()
        slide_ids = [s.id for s in project.slides(project.decks()[0].id)]
        project.conn.execute("UPDATE slides SET width = NULL, height = NULL")
        project.conn.commit()
        project.scan()
        slides = project.slides(project.decks()[0].id)
        # Not reindexed (same ids), only the size was added.
        assert [s.id for s in slides] == slide_ids
        assert {(s.width, s.height) for s in slides} == {(Inches(7.5), Inches(10))}
    finally:
        project.close()


def test_old_databases_get_size_columns(tmp_path):
    project = SlideProject(tmp_path)
    project.conn.execute("DROP TABLE slides")
    project.conn.execute(
        "CREATE TABLE slides (id INTEGER PRIMARY KEY, deck_id INTEGER, index_in_deck INTEGER, "
        "visible_pdf_page INTEGER, hidden INTEGER NOT NULL DEFAULT 0, text TEXT NOT NULL DEFAULT '')")
    project.conn.commit()
    project.close()
    project = SlideProject(tmp_path)
    try:
        columns = {row["name"] for row in project.conn.execute("PRAGMA table_info(slides)")}
        assert {"width", "height"} <= columns
    finally:
        project.close()


def test_default_filters_and_persistence(project):
    assert project.search_filters() == {"slide_types": ["content", "exercise"],
                                        "orientation": "landscape"}
    # Landscape content/exercise slides, plus the slide without size and type.
    assert project._allowed_slide_ids() == {2, 3, 6}
    project.set_search_filters(["other", "title"], "portrait")
    reopened = SlideProject(project.folder)
    try:
        assert reopened.search_filters() == {"slide_types": ["title", "other"],
                                             "orientation": "portrait"}
    finally:
        reopened.close()
    assert project._allowed_slide_ids() == {6}
    project.set_search_filters(orientation="all")
    assert project.search_filters()["slide_types"] == ["title", "other"]
    assert project._allowed_slide_ids() == {1, 4, 6}
    project.set_search_filters(list(slide_types.SLIDE_TYPES), "all")
    assert project._allowed_slide_ids() is None
    for types, orientation in (([], "all"), (["video"], "all"), (["content"], "square")):
        with pytest.raises(ValueError):
            project.set_search_filters(types, orientation)
    project.conn.execute("UPDATE meta SET value = 'not json' WHERE key = 'search_filters'")
    project.conn.commit()
    assert project.search_filters()["orientation"] == "landscape"


def test_portrait_includes_square_slides(project):
    project.conn.execute("UPDATE slides SET width = 10, height = 10 WHERE id = 2")
    project.conn.commit()
    assert 2 in project._allowed_slide_ids({"slide_types": ["content"], "orientation": "portrait"})
    assert 2 not in project._allowed_slide_ids({"slide_types": ["content"],
                                                "orientation": "landscape"})


def test_types_of_another_classifier_model_are_ignored(project):
    project.conn.execute("UPDATE slide_types SET model = 'old' WHERE slide_id = 1")
    project.conn.commit()
    assert 1 in project._allowed_slide_ids()


def test_searches_apply_the_filters(project, monkeypatch):
    monkeypatch.setattr(clipstral_embeddings, "embed_text", Mock(return_value=[1.0, 0.0]))
    assert [s.id for s in project.search("cells")] == [2, 3, 6]
    assert sorted(project.semantic_slide_ids("cells")) == [2, 3, 6]
    # top_k counts filtered slides only.
    assert len(project.search_semantic("cells", top_k=3)) == 3
    assert sorted(project.similar_slide_ids(1)) == [2, 3, 6]
    assert sorted(project.similar_slide_ids(2)) == [3, 6]
    assert len(project.similar_slides(1, top_k=3)) == 3
    assert sorted(project.semantic_slide_ids("cells", filters=ALL_TYPES)) == [1, 2, 3, 4, 5, 6]
    assert sorted(project.similar_slide_ids(1, filters=ALL_TYPES)) == [2, 3, 4, 5, 6]
    assert [s.id for s in project.search("cells", filters=ALL_TYPES)] == [1, 2, 3, 4, 5, 6]


def test_classify_pending_uses_stored_image_embeddings(project, monkeypatch):
    project.conn.execute("DELETE FROM slide_types")
    project.conn.commit()
    classify = Mock(side_effect=lambda vectors, model: ["title"] * len(vectors))
    monkeypatch.setattr(slide_types, "classify", classify)
    monkeypatch.setattr(slide_types, "is_available", lambda: True)

    assert project.classify_slide_types_pending(limit=4) == 4
    assert project.classify_slide_types_pending() == 2
    assert project.classify_slide_types_pending() == 0
    assert classify.call_count == 2
    vectors, model = classify.call_args.args
    assert model == slide_types.MODEL
    assert vectors[0] == pytest.approx([1.0, 0.5])
    rows = project.conn.execute("SELECT slide_id, slide_type, source_key FROM slide_types").fetchall()
    assert {row["slide_type"] for row in rows} == {"title"}
    assert len(rows) == 6

    # A recomputed image embedding is classified again.
    project.conn.execute(
        "UPDATE slide_clipstral_image_embeddings SET source_key = 'new' WHERE slide_id = 3")
    project.conn.commit()
    assert project.classify_slide_types_pending() == 1
    assert project.conn.execute(
        "SELECT source_key FROM slide_types WHERE slide_id = 3").fetchone()[0] == "new"


def test_classify_pending_skips_embeddings_changed_meanwhile(project, monkeypatch):
    project.conn.execute("DELETE FROM slide_types")
    project.conn.commit()

    def classify(vectors, model):
        project.conn.execute(
            "UPDATE slide_clipstral_image_embeddings SET source_key = 'new' WHERE slide_id = 1")
        project.conn.commit()
        return ["content"] * len(vectors)

    monkeypatch.setattr(slide_types, "classify", classify)
    monkeypatch.setattr(slide_types, "is_available", lambda: True)
    assert project.classify_slide_types_pending() == 5
    assert project.conn.execute(
        "SELECT COUNT(*) FROM slide_types WHERE slide_id = 1").fetchone()[0] == 0


def test_classify_pending_does_not_load_the_model_without_work(tmp_path, monkeypatch):
    classify = Mock(side_effect=AssertionError("model must not be loaded"))
    monkeypatch.setattr(slide_types, "classify", classify)
    project = SlideProject(tmp_path)
    try:
        assert project.classify_slide_types_pending() == 0
    finally:
        project.close()


def test_background_worker_classifies_slides(project, monkeypatch):
    scanner = BackgroundScanner(project, interval=0)
    monkeypatch.setattr(project, "embed_clipstral_pending", lambda **kwargs: 0)

    def classify():
        scanner._stop_event.set()
        return 0

    classify = Mock(side_effect=classify)
    monkeypatch.setattr(project, "classify_slide_types_pending", classify)
    scanner._run_images()
    classify.assert_called_once_with()


@pytest.fixture
def fake_hub(tmp_path, monkeypatch):
    """A classifier snapshot as uploaded to the Hub, without downloading anything."""
    torch = pytest.importorskip("torch")
    from safetensors.torch import save_file

    folder = tmp_path / "snapshot"
    folder.mkdir()
    layers = torch.nn.Sequential(torch.nn.Linear(4, 3), torch.nn.ReLU(), torch.nn.Dropout(0.3),
                                 torch.nn.Linear(3, 4))
    with torch.no_grad():
        for parameter in layers.parameters():
            parameter.zero_()
        # The output bias alone picks the class: "exercise".
        layers[3].bias[2] = 1.0
    save_file({f"layers.{name}": value.contiguous() for name, value in layers.state_dict().items()},
              str(folder / "model.safetensors"))
    config = {"input_dim": 4, "hidden_dim": 3, "dropout": 0.3,
              "labels": list(slide_types.SLIDE_TYPES.values()),
              "embedding_model": clipstral_embeddings.MODEL}
    (folder / "config.json").write_text(json.dumps(config), encoding="utf-8")
    download = Mock(return_value=str(folder))
    monkeypatch.setattr("huggingface_hub.snapshot_download", download)
    monkeypatch.setattr(slide_types, "_models", {})
    monkeypatch.setattr(slide_types, "_failures", {})
    return folder, config, download


def test_classifier_loads_pinned_snapshot_and_classifies(fake_hub):
    _, _, download = fake_hub
    assert slide_types.classify([[1, 0, 0, 0], [0, 2, 0, 0]]) == ["exercise", "exercise"]
    assert slide_types.classify([]) == []
    download.assert_called_once()
    assert download.call_args.args == (slide_types.REPO,)
    assert download.call_args.kwargs["revision"] == slide_types.REVISION


def test_classifier_rejects_unexpected_labels_and_retries_later(fake_hub, monkeypatch):
    folder, config, download = fake_hub
    config["labels"] = ["a", "b", "c", "d"]
    (folder / "config.json").write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(embeddings.EmbeddingError):
        slide_types.preload()
    assert slide_types.recently_failed()
    with pytest.raises(embeddings.EmbeddingError):
        slide_types.preload()
    assert download.call_count == 1
    monkeypatch.setattr(slide_types, "_RETRY_AFTER", 0.0)
    assert not slide_types.recently_failed()


def test_settings_endpoint_reads_and_stores_filters(project):
    client = create_app(project, scan_enabled=False).test_client()
    data = client.get("/api/embeddings/settings").get_json()["search_filters"]
    assert data["slide_types"] == ["content", "exercise"]
    assert data["orientation"] == "landscape"
    assert [o["key"] for o in data["slide_type_options"]] == list(slide_types.SLIDE_TYPES)
    assert [o["key"] for o in data["orientation_options"]] == ["all", "landscape", "portrait"]

    response = client.put("/api/embeddings/settings",
                          json={"slide_types": ["title"], "orientation": "portrait"})
    assert response.status_code == 200
    assert response.get_json()["search_filters"]["slide_types"] == ["title"]
    assert project.search_filters() == {"slide_types": ["title"], "orientation": "portrait"}
    assert project.enabled_embeddings() == {"clipstral"}

    for body in ({"slide_types": []}, {"slide_types": "title"}, {"slide_types": ["video"]},
                 {"orientation": "square"}, {"orientation": 1}, {},
                 # Nothing is stored if one of the values is invalid.
                 {"enabled": [], "orientation": "square"}):
        assert client.put("/api/embeddings/settings", json=body).status_code == 400
    assert project.search_filters() == {"slide_types": ["title"], "orientation": "portrait"}
    assert project.enabled_embeddings() == {"clipstral"}


def test_keyword_search_endpoint_applies_filters(project):
    client = create_app(project, scan_enabled=False).test_client()
    results = client.get("/api/search?q=cells").get_json()
    assert [s["id"] for s in results[0]["matched_slides"]] == [2, 3, 6]
    # The deck itself is still shown completely.
    assert len(results[0]["slides"]) == 6

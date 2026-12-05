from unittest.mock import Mock

import pytest

from slidedesk import SlideProject, clipstral_embeddings, embeddings
from slidedesk.project import EMBEDDING_KINDS
from slidedesk.scanner import BackgroundScanner
from slidedesk.server.app import create_app


@pytest.fixture
def project(tmp_path):
    project = SlideProject(tmp_path)
    (tmp_path / "deck.pptx").touch()
    deck = project.conn.execute(
        "INSERT INTO decks (pptx_path, pptx_mtime) VALUES ('deck.pptx', 0)"
    ).lastrowid
    for i in range(4):
        project.conn.execute(
            "INSERT INTO slides (deck_id, index_in_deck, text) VALUES (?, ?, 'text')", (deck, i)
        )
    project.conn.commit()
    try:
        yield project
    finally:
        project.close()


def insert(project, table, vectors, model, source_key=False):
    for sid, vector in vectors.items():
        if source_key:
            project.conn.execute(
                f"INSERT INTO {table} VALUES (?, ?, ?, ?, 0)",
                (sid, model, project._image_source_key(sid), embeddings.pack_vector(vector)),
            )
        else:
            project.conn.execute(
                f"INSERT INTO {table} VALUES (?, ?, ?, 0)",
                (sid, model, embeddings.pack_vector(vector)),
            )
    project.conn.commit()


def test_clipstral_is_the_default_and_settings_persist(project):
    assert project.enabled_embeddings() == {"clipstral"}
    project.set_enabled_embeddings([])
    reopened = SlideProject(project.folder)
    try:
        assert reopened.enabled_embeddings() == set()
    finally:
        reopened.close()
    project.set_enabled_embeddings(["clipstral"])
    assert project.enabled_embeddings() == {"clipstral"}
    project.set_enabled_embeddings([])
    with pytest.raises(ValueError):
        project.set_enabled_embeddings(["video"])
    assert project.enabled_embeddings() == set()
    project.conn.execute(
        "UPDATE meta SET value = 'not json' WHERE key = 'enabled_embeddings'")
    project.conn.commit()
    assert project.enabled_embeddings() == {"clipstral"}


def test_status_reports_enabled_caches(project):
    status = project.embedding_status()
    assert set(status) == {"clipstral_image", "clipstral_text"}
    assert status["clipstral_image"]["enabled"] is True
    assert status["clipstral_text"]["enabled"] is True
    assert "vision" not in status and "strip_vision" not in status


def test_semantic_search_uses_only_enabled_embeddings(project, monkeypatch):
    model = project.CLIPSTRAL_MODEL
    insert(project, "slide_clipstral_image_embeddings",
           {1: [1, 0], 2: [0, 1], 3: [0.8, 0.2]}, model, source_key=True)
    insert(project, "slide_clipstral_text_embeddings", {3: [1, 0], 4: [0, 1]}, model)
    monkeypatch.setattr(clipstral_embeddings, "embed_text", Mock(return_value=[1.0, 0.0]))

    # Slide 3 ranks high in both Clipstral caches, so fusion puts it first.
    assert [s.id for s in project.search_semantic("cells")] == [3, 1, 4, 2]
    clipstral_embeddings.embed_text.assert_called_once_with("cells", model)
    assert [s.id for s in project.search_semantic("cells", top_k=2)] == [3, 1]

    project.set_enabled_embeddings([])
    with pytest.raises(embeddings.EmbeddingError):
        project.search_semantic("cells")


def test_similar_slides_use_only_enabled_embeddings(project):
    model = project.CLIPSTRAL_MODEL
    insert(project, "slide_clipstral_image_embeddings",
           {1: [1, 0], 2: [0, 1], 3: [0.9, 0.1]}, model, source_key=True)
    insert(project, "slide_clipstral_text_embeddings", {1: [1, 0], 4: [0.8, 0.2]}, model)
    assert [s.id for s in project.similar_slides(1)] == [3, 2, 4]
    project.set_enabled_embeddings([])
    assert project.similar_slides(1) == []
    assert [s.id for s in project.similar_slides(1, kinds={"clipstral"})] == [3, 2, 4]


def test_full_rankings_extend_the_top_k_results(project, monkeypatch):
    model = project.CLIPSTRAL_MODEL
    insert(project, "slide_clipstral_image_embeddings",
           {1: [1, 0], 2: [0, 1], 3: [0.9, 0.1]}, model, source_key=True)
    insert(project, "slide_clipstral_text_embeddings", {1: [1, 0], 4: [0.8, 0.2]}, model)
    monkeypatch.setattr(clipstral_embeddings, "embed_text", Mock(return_value=[1.0, 0.0]))

    assert project.similar_slide_ids(1) == [3, 2, 4]
    assert project.similar_slide_ids(1, top_k=2) == [s.id for s in project.similar_slides(1, top_k=2)]
    ranking = project.semantic_slide_ids("cells")
    assert sorted(ranking) == [1, 2, 3, 4]
    assert ranking[:2] == [s.id for s in project.search_semantic("cells", top_k=2)]


@pytest.mark.parametrize("enabled, expected", [
    (["clipstral"], {"embed_clipstral_pending"}),
    ([], set()),
])
def test_background_worker_computes_only_enabled_embeddings(project, monkeypatch,
                                                            enabled, expected):
    project.set_enabled_embeddings(enabled)
    scanner = BackgroundScanner(project, interval=0)
    calls = {}

    def worker(name):
        def run(**kwargs):
            calls[name] = kwargs
            return 0
        return run
    monkeypatch.setattr(project, "embed_clipstral_pending", worker("embed_clipstral_pending"))
    original = project.enabled_embeddings

    def enabled_once():
        # Stop after one pass of the worker loop.
        scanner._stop_event.set()
        return original()
    monkeypatch.setattr(project, "enabled_embeddings", enabled_once)
    scanner._run_images()
    assert set(calls) == expected


def test_settings_endpoints(project):
    client = create_app(project, scan_enabled=False).test_client()
    data = client.get("/api/embeddings/settings").get_json()
    assert data["indexing"] is False
    assert [item["key"] for item in data["embeddings"]] == list(EMBEDDING_KINDS)
    assert {item["key"] for item in data["embeddings"] if item["enabled"]} == {"clipstral"}
    assert all({"label", "description", "query", "available"} <= set(item)
               for item in data["embeddings"])

    assert [item["key"] for item in data["embeddings"]] == ["clipstral"]

    response = client.put("/api/embeddings/settings", json={"enabled": []})
    assert response.status_code == 200
    assert not any(item["enabled"] for item in response.get_json()["embeddings"])
    assert project.enabled_embeddings() == set()

    for body in ({"enabled": "clipstral"}, {"enabled": [1]}, {"enabled": ["video"]},
                 {"enabled": ["text"]}, {"enabled": ["image"]},
                 {"enabled": ["strip_image"]}, None):
        assert client.put("/api/embeddings/settings", json=body).status_code == 400
    assert project.enabled_embeddings() == set()


def test_removed_mixed_embeddings_are_dropped(tmp_path):
    project = SlideProject(tmp_path)
    project.conn.execute("CREATE TABLE slide_mixed_embeddings (slide_id INTEGER)")
    project.conn.execute("INSERT INTO meta(key, value) VALUES ('enabled_embeddings', ?)",
                         ('["clipstral", "mixed"]',))
    project.conn.commit()
    project.close()
    project = SlideProject(tmp_path)
    try:
        assert project.conn.execute(
            "SELECT name FROM sqlite_master WHERE name = 'slide_mixed_embeddings'"
        ).fetchone() is None
        assert project.enabled_embeddings() == {"clipstral"}
    finally:
        project.close()


def test_removed_clip_embeddings_are_dropped(tmp_path):
    project = SlideProject(tmp_path)
    for table in ("slide_image_embeddings", "slide_strip_image_embeddings"):
        project.conn.execute(f"CREATE TABLE {table} (slide_id INTEGER)")
    project.conn.execute("INSERT INTO meta(key, value) VALUES ('enabled_embeddings', ?)",
                         ('["clipstral", "image", "strip_image"]',))
    project.conn.commit()
    project.close()
    project = SlideProject(tmp_path)
    try:
        assert project.conn.execute(
            "SELECT name FROM sqlite_master WHERE name IN "
            "('slide_image_embeddings', 'slide_strip_image_embeddings')"
        ).fetchall() == []
        assert project.enabled_embeddings() == {"clipstral"}
        assert [item["key"] for item in project.embedding_settings()] == ["clipstral"]
    finally:
        project.close()


def test_removed_e5_text_embeddings_are_dropped(tmp_path):
    project = SlideProject(tmp_path)
    project.conn.execute("CREATE TABLE slide_embeddings (slide_id INTEGER)")
    project.conn.execute("INSERT INTO meta(key, value) VALUES ('enabled_embeddings', ?)",
                         ('["clipstral", "text"]',))
    project.conn.commit()
    project.close()
    project = SlideProject(tmp_path)
    try:
        assert project.conn.execute(
            "SELECT name FROM sqlite_master WHERE name = 'slide_embeddings'"
        ).fetchone() is None
        assert project.enabled_embeddings() == {"clipstral"}
        assert [item["key"] for item in project.embedding_settings()] == ["clipstral"]
    finally:
        project.close()

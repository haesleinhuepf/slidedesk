import json
import os
import subprocess

import pytest

from slidedesk import SlideProject
from slidedesk.server.app import create_app


@pytest.fixture
def indexed_project(tmp_path):
    project = SlideProject(tmp_path)
    for name in ("available.pptx", "missing.pptx", "directory.pptx"):
        deck_id = project.conn.execute(
            "INSERT INTO decks (pptx_path, pptx_mtime) VALUES (?, 0)", (name,)
        ).lastrowid
        project.conn.execute(
            "INSERT INTO slides (deck_id, index_in_deck, text) VALUES (?, 0, 'match')",
            (deck_id,),
        )
    project.conn.commit()
    (tmp_path / "available.pptx").touch()
    (tmp_path / "directory.pptx").mkdir()
    try:
        yield project
    finally:
        project.close()


@pytest.mark.parametrize("url", ["/api/decks", "/api/search?q=match"])
def test_deck_lists_exclude_missing_files(indexed_project, url):
    project = indexed_project
    client = create_app(project).test_client()

    response = client.get(url)
    assert response.status_code == 200
    decks = response.get_json()
    assert [d["name"] for d in decks] == ["available.pptx"]
    assert len(decks[0]["slides"]) == 1
    if "search" in url:
        assert decks[0]["matched_slides"] == decks[0]["slides"]

    (project.folder / "available.pptx").unlink()
    assert client.get(url).get_json() == []
    (project.folder / "available.pptx").touch()
    assert len(client.get(url).get_json()) == 1
    assert len(project.decks()) == 3


def test_slide_lists_exclude_missing_files(indexed_project):
    project = indexed_project
    client = create_app(project).test_client()
    for deck in project.decks():
        response = client.get(f"/api/decks/{deck.id}/slides")
        assert response.status_code == 200
        assert len(response.get_json()) == (1 if deck.name == "available.pptx" else 0)
    assert client.get("/api/decks/999/slides").get_json() == []


def test_open_deck_actions_launch_selected_file(indexed_project, monkeypatch):
    project = indexed_project
    deck = next(d for d in project.decks() if d.name == "available.pptx")
    opened_files = []
    explorer_calls = []
    monkeypatch.setattr(os, "startfile", opened_files.append, raising=False)
    monkeypatch.setattr(subprocess, "Popen", lambda args: explorer_calls.append(args))
    client = create_app(project).test_client()

    assert client.post(f"/api/decks/{deck.id}/open").status_code == 200
    assert client.post(f"/api/decks/{deck.id}/open-folder").status_code == 200
    assert opened_files == [str(project.folder / deck.pptx_path)]
    assert explorer_calls == [["explorer", f"/select,{project.folder / deck.pptx_path}"]]
    assert client.post("/api/decks/999/open").status_code == 404
    assert client.post("/api/decks/999/open-folder").status_code == 404


def test_similar_slides_exclude_missing_files(indexed_project, monkeypatch):
    project = indexed_project
    slide_ids = [s.id for s in project.search("match")]
    monkeypatch.setattr(project, "similar_slide_ids", lambda slide_id: slide_ids)
    client = create_app(project).test_client()
    available = next(d for d in project.decks() if d.name == "available.pptx")
    source = project.slides(available.id)[0]

    response = client.get(f"/api/slides/{source.id}/similar")
    assert response.status_code == 200
    page = response.get_json()
    assert [s["id"] for s in page["slides"]] == [source.id]
    assert page["has_more"] is False and page["total"] == 3
    (project.folder / available.pptx_path).unlink()
    assert client.get(f"/api/slides/{source.id}/similar").status_code == 404


def many_slides_project(tmp_path):
    project = SlideProject(tmp_path)
    for name in ("a.pptx", "b.pptx"):
        (tmp_path / name).touch()
        deck_id = project.conn.execute(
            "INSERT INTO decks (pptx_path, pptx_mtime) VALUES (?, 0)", (name,)
        ).lastrowid
        for index in range(5):
            project.conn.execute(
                "INSERT INTO slides (deck_id, index_in_deck, text) VALUES (?, ?, 'x')",
                (deck_id, index),
            )
    project.conn.commit()
    return project


def test_semantic_search_pages_through_the_full_ranking(tmp_path, monkeypatch):
    project = many_slides_project(tmp_path)
    try:
        # Alternate decks: a1 b6 a2 b7 ... (ids 1-5 in a.pptx, 6-10 in b.pptx).
        ranking = [i for pair in zip(range(1, 6), range(6, 11)) for i in pair]
        queries = []
        monkeypatch.setattr(project, "semantic_slide_ids",
                            lambda query: queries.append(query) or ranking)
        client = create_app(project).test_client()

        first = client.get("/api/search/semantic?q=cells&limit=4").get_json()
        # Each page groups its slides by deck, decks ordered by their best match.
        assert [s["id"] for s in first["slides"]] == [1, 2, 6, 7]
        assert first["next_offset"] == 4 and first["has_more"] is True and first["total"] == 10

        (tmp_path / "b.pptx").unlink()
        url = f"/api/results/{first['result_id']}"
        second = client.get(f"{url}?offset=4&limit=4").get_json()
        assert [s["id"] for s in second["slides"]] == [3, 4]
        last = client.get(f"{url}?offset=8&limit=4").get_json()
        assert [s["id"] for s in last["slides"]] == [5]
        assert last["next_offset"] == 10 and last["has_more"] is False
        assert queries == ["cells"]  # pages come from the stored ranking

        for args in ("offset=-1", "limit=0", "limit=1000", "limit=x"):
            assert client.get(f"{url}?{args}").status_code == 400
        assert client.get("/api/results/unknown").status_code == 404
        assert client.get("/api/search/semantic?q=").status_code == 400
    finally:
        project.close()


def test_result_sets_expire_after_newer_searches(tmp_path, monkeypatch):
    project = many_slides_project(tmp_path)
    try:
        monkeypatch.setattr(project, "semantic_slide_ids", lambda query: [1, 2, 3])
        client = create_app(project).test_client()
        ids = [client.get(f"/api/search/semantic?q=q{i}&limit=1").get_json()["result_id"]
               for i in range(9)]
        assert client.get(f"/api/results/{ids[0]}?offset=1").status_code == 404
        assert all(client.get(f"/api/results/{i}?offset=1").status_code == 200 for i in ids[1:])
    finally:
        project.close()


def test_advanced_search_generation_endpoint(indexed_project, monkeypatch):
    from slidedesk import text_generation

    generate = monkeypatch.setattr(
        text_generation, "generate_list", lambda prompt: f"- {prompt}"
    )
    client = create_app(indexed_project).test_client()

    response = client.post(
        "/api/search/advanced/generate-list", json={"prompt": "List slides about AI"}
    )

    assert response.status_code == 200
    assert response.get_json() == {"list": "- List slides about AI"}
    assert client.post("/api/search/advanced/generate-list", json={}).status_code == 400


def test_advanced_search_generation_stream_endpoint(indexed_project, monkeypatch):
    from slidedesk import text_generation

    def generate(prompt, cancel_event):
        assert prompt == "List slides about AI"
        assert not cancel_event.is_set()
        yield "- Intro"
        yield "\n- Methods"

    monkeypatch.setattr(text_generation, "generate_list_stream", generate)
    client = create_app(indexed_project).test_client()

    response = client.post(
        "/api/search/advanced/generate-list/stream",
        json={"prompt": "List slides about AI", "generation_id": "test-generation"},
        buffered=False,
    )
    first_event = json.loads(next(response.response))
    cancel_response = client.post(
        "/api/search/advanced/generate-list/cancel", json={"generation_id": "test-generation"}
    )
    remaining_events = [json.loads(line) for line in response.response]
    assert response.status_code == 200
    assert first_event == {"text": "- Intro"}
    assert remaining_events == [{"cancelled": True, "done": True}]
    assert cancel_response.get_json() == {"ok": True, "cancelled": True}
    assert client.post("/api/search/advanced/generate-list/stream", json={"prompt": "test"}).status_code == 400


def test_advanced_semantic_search_preserves_rank_and_validates_limit(indexed_project, monkeypatch):
    project = indexed_project
    slides = project.search("match")
    (project.folder / "missing.pptx").touch()
    (project.folder / "directory.pptx").rmdir()
    (project.folder / "directory.pptx").touch()
    requested = []

    def search(query, top_k):
        requested.append((query, top_k))
        return list(reversed(slides))[:top_k]

    monkeypatch.setattr(project, "search_semantic", search)
    client = create_app(project).test_client()

    response = client.post(
        "/api/search/advanced/semantic", json={"query": "intro", "top_k": 2}
    )

    assert response.status_code == 200
    assert [slide["id"] for slide in response.get_json()] == [s.id for s in reversed(slides)][:2]
    assert requested == [("intro", 2)]
    assert client.post(
        "/api/search/advanced/semantic", json={"query": "intro", "top_k": True}
    ).status_code == 400


def test_slide_image_serves_cached_png_without_rendering(indexed_project, monkeypatch):
    from PIL import Image
    from slidedesk import images

    project = indexed_project
    deck = next(d for d in project.decks() if d.name == "available.pptx")
    slide_id = project.slides(deck.id)[0].id
    project.cache_dir.mkdir(parents=True, exist_ok=True)
    key = images._source_key(project.folder / deck.pptx_path, False)
    cached = images._cache_file(key, 0, project.cache_dir)
    Image.new("RGB", (4, 3), "red").save(cached)
    monkeypatch.setattr(project._renderer, "request", lambda *a, **k: pytest.fail("must not render"))

    response = create_app(project).test_client().get(f"/api/slides/{slide_id}/image?v=0")
    assert response.status_code == 200
    assert response.mimetype == "image/png"
    assert response.data == cached.read_bytes()
    response.close()


def test_slide_image_queues_uncached_slides_without_waiting(indexed_project, monkeypatch):
    project = indexed_project
    requested = []
    monkeypatch.setattr(project._renderer, "request",
                        lambda path, strip=False: requested.append((path.name, strip)))
    client = create_app(project).test_client()
    ids = {d.name: project.slides(d.id)[0].id for d in project.decks()}

    response = client.get(f"/api/slides/{ids['available.pptx']}/image?layout=false")
    assert response.status_code == 202
    assert response.headers["Cache-Control"] == "no-store"
    assert requested == [("available.pptx", True)]

    assert client.get(f"/api/slides/{ids['missing.pptx']}/image").status_code == 404
    assert client.get(f"/api/slides/{ids['directory.pptx']}/image").status_code == 404
    assert client.get("/api/slides/999/image").status_code == 404
    assert len(requested) == 1


def test_slide_image_reports_failed_rendering(indexed_project, monkeypatch):
    from slidedesk import images

    project = indexed_project
    deck = next(d for d in project.decks() if d.name == "available.pptx")
    slide_id = project.slides(deck.id)[0].id
    monkeypatch.setattr(project._renderer, "request", lambda *a, **k: pytest.fail("must not render"))
    key = images._source_key(project.folder / deck.pptx_path, False)
    monkeypatch.setitem(images._failures, key, "RuntimeError: boom")

    response = create_app(project).test_client().get(f"/api/slides/{slide_id}/image")
    assert response.status_code == 500
    assert "boom" in response.get_json()["error"]


def test_deck_list_groups_slides_by_deck_in_order(tmp_path):
    project = SlideProject(tmp_path)
    try:
        for name in ("a.pptx", "b.pptx"):
            (tmp_path / name).touch()
            deck_id = project.conn.execute(
                "INSERT INTO decks (pptx_path, pptx_mtime) VALUES (?, 0)", (name,)
            ).lastrowid
            for index in (2, 0, 1):
                project.conn.execute(
                    "INSERT INTO slides (deck_id, index_in_deck, text) VALUES (?, ?, ?)",
                    (deck_id, index, f"{name}-{index}"),
                )
        project.conn.commit()
        decks = create_app(project).test_client().get("/api/decks").get_json()
        assert [[s["text"] for s in d["slides"]] for d in decks] == [
            ["a.pptx-0", "a.pptx-1", "a.pptx-2"],
            ["b.pptx-0", "b.pptx-1", "b.pptx-2"],
        ]
    finally:
        project.close()


def test_deck_list_sends_only_changes_since_version(indexed_project):
    project = indexed_project
    client = create_app(project).test_client()

    first = client.get("/api/decks?since=").get_json()
    assert first["full"] is True
    assert [d["name"] for d in first["decks"]] == ["available.pptx"]
    deck = first["decks"][0]

    unchanged = client.get(f"/api/decks?since={first['version']}").get_json()
    assert unchanged == {"version": first["version"], "full": False, "decks": [], "removed": []}

    # Scan passes touch last_scanned only; that must not count as a change.
    project.conn.execute("UPDATE decks SET last_scanned = 123")
    project.conn.commit()
    assert client.get(f"/api/decks?since={first['version']}").get_json()["decks"] == []

    project.set_slide_hidden(deck["slides"][0]["id"], True)
    hidden = client.get(f"/api/decks?since={first['version']}").get_json()
    assert hidden["full"] is False and hidden["removed"] == []
    assert [s["hidden"] for d in hidden["decks"] for s in d["slides"]] == [True]

    # Reindexing replaces slides (new ids) even when the text stays the same.
    project.conn.execute("DELETE FROM slides WHERE deck_id = ?", (deck["id"],))
    project.conn.execute(
        "INSERT INTO slides (deck_id, index_in_deck, text) VALUES (?, 0, 'new text')", (deck["id"],)
    )
    project.conn.commit()
    reindexed = client.get(f"/api/decks?since={hidden['version']}").get_json()
    assert [s["text"] for d in reindexed["decks"] for s in d["slides"]] == ["new text"]

    (project.folder / "available.pptx").unlink()
    removed = client.get(f"/api/decks?since={reindexed['version']}").get_json()
    assert removed["decks"] == [] and removed["removed"] == [deck["id"]]

    assert client.get("/api/decks?since=unknown").get_json()["full"] is True

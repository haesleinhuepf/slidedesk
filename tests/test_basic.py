"""Basic smoke tests for the slidedesk DB layer and public API (no PowerPoint
files or LibreOffice/Poppler required for these).
"""
from pathlib import Path

from slidedesk import SlideProject


def test_project_creates_db(tmp_path):
    project = SlideProject(tmp_path)
    assert project.db_path == tmp_path / ".slidedesk" / "slidedesk.db"
    assert project.db_path.exists()
    assert project.decks() == []
    project.close()


def test_project_moves_legacy_db(tmp_path):
    project = SlideProject(tmp_path)
    project.conn.execute("INSERT INTO meta VALUES ('test', 'saved')")
    project.conn.commit()
    project.close()
    project.db_path.rename(tmp_path / "slidedesk.db")

    project = SlideProject(tmp_path)
    assert not (tmp_path / "slidedesk.db").exists()
    assert project.conn.execute("SELECT value FROM meta WHERE key = 'test'").fetchone()[0] == "saved"
    project.close()


def test_scan_empty_folder(tmp_path):
    project = SlideProject(tmp_path)
    project.scan()
    assert project.decks() == []
    project.close()


def test_broken_pptx_is_skipped_until_changed(tmp_path, monkeypatch):
    from slidedesk import scanner

    broken = tmp_path / "broken.pptx"
    broken.write_bytes(b"not a pptx")
    loads = []

    def fake_presentation(path):
        loads.append(path)
        raise ValueError("corrupt")

    monkeypatch.setattr(scanner, "Presentation", fake_presentation)
    project = SlideProject(tmp_path)
    project.scan()
    project.scan()
    assert len(loads) == 1
    row = project.conn.execute("SELECT load_failed FROM decks").fetchone()
    assert row["load_failed"] == 1
    assert project.decks() == []

    import os
    stat = broken.stat()
    os.utime(broken, (stat.st_atime, stat.st_mtime + 10))
    project.scan()
    assert len(loads) == 2
    project.close()


def test_scan_reports_file_progress_to_other_processes(tmp_path, monkeypatch):
    from slidedesk import scanner

    for name in ("a.pptx", "b.pptx", "c.pptx"):
        (tmp_path / name).write_bytes(b"not a pptx")
    project = SlideProject(tmp_path)
    # A second connection stands in for the GUI process reading the status.
    observer = SlideProject(tmp_path)
    seen = []

    def fake_presentation(path):
        status = observer.scan_status()
        seen.append((status["files_done"], status["files_total"], status["current_file"]))
        raise ValueError("corrupt")

    monkeypatch.setattr(scanner, "Presentation", fake_presentation)
    project.scan()
    assert [entry[:2] for entry in seen] == [(0, 3), (1, 3), (2, 3)]
    assert sorted(entry[2] for entry in seen) == ["a.pptx", "b.pptx", "c.pptx"]
    status = observer.scan_status()
    assert (status["files_done"], status["files_total"], status["current_file"]) == (3, 3, None)

    # Nothing changed: a re-scan has nothing to index.
    project.scan()
    assert observer.scan_status()["files_total"] == 0
    observer.close()
    project.close()


def test_scan_reports_slide_image_progress(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from slidedesk import images, scanner

    (tmp_path / "deck.pptx").write_bytes(b"placeholder")
    project = SlideProject(tmp_path)
    observer = SlideProject(tmp_path)
    seen = []

    def fake_render_deck(pptx_path, cache_dir, strip=False, stop_event=None,
                         on_progress=None):
        for done in (1, 2, 3):
            on_progress(done, 3)
            status = observer.scan_status()
            seen.append((status["images_done"], status["images_total"]))

    fake_prs = SimpleNamespace(slides=[object(), object(), object()])
    monkeypatch.setattr(scanner, "Presentation", lambda path: fake_prs)
    monkeypatch.setattr(images, "render_deck", fake_render_deck)
    monkeypatch.setattr(scanner, "_index_slides", lambda *args: None)
    project.scan()
    assert seen == [(1, 6), (2, 6), (3, 6), (4, 6), (5, 6), (6, 6)]
    status = observer.scan_status()
    assert (status["files_done"], status["images_total"]) == (1, None)
    observer.close()
    project.close()


def test_reset_scan_status_clears_stale_running_flag(tmp_path):
    project = SlideProject(tmp_path)
    project.update_scan_status(running=True, current_file="x.pptx", files_total=5)
    project.reset_scan_status()
    observer = SlideProject(tmp_path)
    status = observer.scan_status()
    assert status["running"] is False
    assert status["current_file"] is None
    observer.close()
    project.close()


def test_search_no_results(tmp_path):
    project = SlideProject(tmp_path)
    assert project.search("nothing") == []
    project.close()

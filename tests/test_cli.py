from unittest.mock import Mock

import pytest
from click.testing import CliRunner

from slidedesk import SlideProject, clipstral_embeddings, slide_types
from slidedesk.cli import main


@pytest.fixture(autouse=True)
def preload(monkeypatch):
    """Never load the real Clipstral model in CLI tests."""
    preload = Mock()
    monkeypatch.setattr(clipstral_embeddings, "preload", preload)
    monkeypatch.setattr(clipstral_embeddings, "is_available", lambda: True)
    return preload


@pytest.fixture(autouse=True)
def classifier_preload(monkeypatch):
    """Never download the real slide type classifier in CLI tests."""
    preload = Mock()
    monkeypatch.setattr(slide_types, "preload", preload)
    monkeypatch.setattr(slide_types, "is_available", lambda: True)
    return preload


def test_no_scan_serves_existing_database(tmp_path, monkeypatch):
    project = SlideProject(tmp_path)
    project.conn.execute(
        "INSERT INTO decks (pptx_path, pptx_mtime) VALUES ('indexed.pptx', 0)"
    )
    project.conn.commit()
    project.close()
    (tmp_path / "indexed.pptx").touch()
    (tmp_path / "new.pptx").touch()

    scanner = Mock(side_effect=AssertionError("Folder scan must not start"))
    monkeypatch.setattr(SlideProject, "scan_in_background", scanner)

    def run(app, **kwargs):
        client = app.test_client()
        assert client.get("/").status_code == 200
        assert [d["pptx_path"] for d in client.get("/api/decks").get_json()] == [
            "indexed.pptx"
        ]
        assert client.get("/api/scan/status").get_json()["running"] is False
        assert client.post("/api/scan").status_code == 403

    monkeypatch.setattr("flask.Flask.run", run)
    result = CliRunner().invoke(main, [str(tmp_path), "--no-browser", "--no-scan"])
    assert result.exit_code == 0, result.exception
    scanner.assert_not_called()


def test_serve_scans_by_default(tmp_path, monkeypatch):
    scanner = Mock()
    monkeypatch.setattr(SlideProject, "scan_in_background", scanner)
    proc = Mock()
    proc.poll.return_value = None
    popen = Mock(return_value=proc)
    monkeypatch.setattr("slidedesk.cli.subprocess.Popen", popen)
    monkeypatch.setattr("flask.Flask.run", Mock())
    result = CliRunner().invoke(
        main, [str(tmp_path), "--no-browser", "--scan-interval", "12"]
    )
    assert result.exit_code == 0, result.exception
    scanner.assert_not_called()
    cmd = popen.call_args.args[0]
    assert cmd[-3:] == ["--scan-only", "--scan-interval", "12.0"]
    proc.send_signal.assert_called_once()
    proc.wait.assert_called_once()


def test_scan_only_skips_server(tmp_path, monkeypatch):
    scanner = Mock()
    monkeypatch.setattr(SlideProject, "scan_in_background", scanner)
    run = Mock()
    monkeypatch.setattr("flask.Flask.run", run)
    monkeypatch.setattr("slidedesk.cli.signal.signal", Mock())
    monkeypatch.setattr("threading.Event.wait", lambda self, timeout=None: True)
    exit_mock = Mock()
    monkeypatch.setattr("slidedesk.cli.os._exit", exit_mock)
    monkeypatch.setattr("slidedesk.cli.threading.Thread", Mock())
    result = CliRunner().invoke(
        main, [str(tmp_path), "--scan-only", "--scan-interval", "12"]
    )
    assert result.exit_code == 0, result.exception
    exit_mock.assert_called_once_with(0)
    scanner.assert_called_once_with(interval=12.0)
    run.assert_not_called()


def test_serve_imports_torch_and_model_before_starting_server(tmp_path, monkeypatch, preload,
                                                              classifier_preload):
    calls = []
    monkeypatch.setattr("slidedesk.cli.importlib", Mock(import_module=calls.append))
    preload.side_effect = calls.append
    classifier_preload.side_effect = calls.append
    classify = Mock(side_effect=lambda: calls.append("classify") or 0)
    monkeypatch.setattr(SlideProject, "classify_slide_types_pending", classify)
    monkeypatch.setattr("flask.Flask.run", lambda app, **kwargs: calls.append("run"))
    result = CliRunner().invoke(main, [str(tmp_path), "--no-browser", "--no-scan"])
    assert result.exit_code == 0, result.exception
    # The classifier is loaded right after Clipstral and classifies stored embeddings.
    assert calls == ["torch", clipstral_embeddings.MODEL, slide_types.MODEL, "classify", "run"]


def test_serve_starts_when_classifier_loading_fails(tmp_path, monkeypatch, classifier_preload):
    classifier_preload.side_effect = clipstral_embeddings.EmbeddingError("offline")
    monkeypatch.setattr("slidedesk.cli.importlib", Mock())
    run = Mock()
    monkeypatch.setattr("flask.Flask.run", run)
    result = CliRunner().invoke(main, [str(tmp_path), "--no-browser", "--no-scan"])
    assert result.exit_code == 0, result.exception
    run.assert_called_once()


def test_serve_starts_without_torch(tmp_path, monkeypatch, preload):
    monkeypatch.setattr("slidedesk.cli.importlib", Mock(import_module=Mock(side_effect=ImportError)))
    run = Mock()
    monkeypatch.setattr("flask.Flask.run", run)
    result = CliRunner().invoke(main, [str(tmp_path), "--no-browser", "--no-scan"])
    assert result.exit_code == 0, result.exception
    run.assert_called_once()
    preload.assert_not_called()


def test_serve_skips_model_when_clipstral_disabled(tmp_path, monkeypatch, preload):
    project = SlideProject(tmp_path)
    project.set_enabled_embeddings([])
    project.close()
    monkeypatch.setattr("slidedesk.cli.importlib", Mock())
    monkeypatch.setattr("flask.Flask.run", Mock())
    result = CliRunner().invoke(main, [str(tmp_path), "--no-browser", "--no-scan"])
    assert result.exit_code == 0, result.exception
    preload.assert_not_called()


def test_serve_starts_when_model_loading_fails(tmp_path, monkeypatch, preload):
    preload.side_effect = clipstral_embeddings.EmbeddingError("offline")
    monkeypatch.setattr("slidedesk.cli.importlib", Mock())
    run = Mock()
    monkeypatch.setattr("flask.Flask.run", run)
    result = CliRunner().invoke(main, [str(tmp_path), "--no-browser", "--no-scan"])
    assert result.exit_code == 0, result.exception
    run.assert_called_once()

"""Folder scanning: find .pptx files and (re)index slide text/hidden flags into the DB."""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from pptx import Presentation

from . import images, pptx_tools

if TYPE_CHECKING:
    from .project import SlideProject

log = logging.getLogger(__name__)

IGNORED_PREFIXES = ("~$",)
IGNORED_DIRNAMES = {".slidedesk", ".slidedesk_cache", ".slidedeck_cache"}


def _iter_pptx_files(root: Path):
    for path in root.rglob("*.pptx"):
        if path.name.startswith(IGNORED_PREFIXES):
            continue
        if IGNORED_DIRNAMES.intersection(path.relative_to(root).parts[:-1]):
            continue
        yield path


def _rel(root: Path, path: Path) -> str:
    return path.relative_to(root).as_posix()


def _index_slides(conn, deck_id: int, pptx_path: Path, prs=None) -> None:
    if prs is None:
        prs = Presentation(str(pptx_path))
    overrides = {
        row["source_slide_id"]: row["user_hidden"]
        for row in conn.execute(
            "SELECT source_slide_id, user_hidden FROM slides WHERE deck_id = ?",
            (deck_id,),
        ) if row["source_slide_id"] is not None
    }
    legacy_overrides = {
        row["index_in_deck"]: row["user_hidden"]
        for row in conn.execute(
            "SELECT index_in_deck, user_hidden FROM slides "
            "WHERE deck_id = ? AND source_slide_id IS NULL", (deck_id,),
        )
    }
    conn.execute("DELETE FROM slides WHERE deck_id = ?", (deck_id,))
    # All slides of a deck share the presentation's slide size (EMU).
    width, height = prs.slide_width, prs.slide_height
    visible_counter = 0
    rows = []
    for idx, slide in enumerate(prs.slides):
        hidden = pptx_tools.is_slide_hidden(slide)
        text = pptx_tools.extract_text(slide)
        visible_page: Optional[int]
        if hidden:
            visible_page = None
        else:
            visible_counter += 1
            visible_page = visible_counter
        user_hidden = overrides.get(slide.slide_id, legacy_overrides.get(idx))
        rows.append((deck_id, idx, visible_page,
                     int(hidden) if user_hidden is None else user_hidden,
                     text, user_hidden, slide.slide_id, width, height))
    conn.executemany(
        "INSERT INTO slides (deck_id, index_in_deck, visible_pdf_page, hidden, text, "
        "user_hidden, source_slide_id, width, height) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )


def _store_slide_size(project: "SlideProject", deck_id: int, pptx_path: Path) -> None:
    """Fill in the slide size of a deck indexed before sizes were stored."""
    # Load the file outside the DB lock, so readers are not blocked meanwhile.
    prs = Presentation(str(pptx_path))
    with project._conn_lock, project.conn as conn:
        conn.execute(
            "UPDATE slides SET width = ?, height = ? "
            "WHERE deck_id = ? AND (width IS NULL OR height IS NULL)",
            (prs.slide_width, prs.slide_height, deck_id),
        )


def scan_once(
    project: "SlideProject", deck_id: Optional[int] = None, force: bool = False,
    stop_event: Optional[threading.Event] = None,
) -> None:
    # Serialize scans without blocking readers during conversion.
    with project._scan_lock:
        _scan_once(project, deck_id=deck_id, force=force, stop_event=stop_event)


def _scan_once(
    project: "SlideProject", deck_id: Optional[int] = None, force: bool = False,
    stop_event: Optional[threading.Event] = None,
) -> None:
    """Scan the project, optionally forcing a single deck to be reindexed."""
    conn = project.conn
    root = project.folder
    seen_paths = set()
    pending = set()

    target_path = None
    if deck_id is not None:
        with project._conn_lock:
            target = conn.execute(
                "SELECT pptx_path FROM decks WHERE id = ?", (deck_id,)
            ).fetchone()
        if target is None:
            return
        target_path = target["pptx_path"]

    # First pass: find the decks that need (re)indexing, so progress can be reported.
    project.update_scan_status(current_file=None, files_total=None, files_done=0,
                               images_done=0, images_total=None)
    with project._conn_lock:
        known = {
            row["pptx_path"]: (row["pptx_mtime"], row["load_failed"])
            for row in conn.execute("SELECT pptx_path, pptx_mtime, load_failed FROM decks")
        }
        # Decks indexed before slide sizes were stored.
        missing_size = {
            row["deck_id"] for row in conn.execute(
                "SELECT DISTINCT deck_id FROM slides WHERE width IS NULL OR height IS NULL")
        }
    candidates = []
    for pptx_path in _iter_pptx_files(root):
        if stop_event and stop_event.is_set():
            break
        rel_pptx = _rel(root, pptx_path)
        if target_path is not None and rel_pptx != target_path:
            continue
        try:
            mtime = pptx_path.stat().st_mtime
        except FileNotFoundError:
            continue
        candidates.append((pptx_path, rel_pptx))
        previous = known.get(rel_pptx)
        if force or previous is None or previous[0] != mtime:
            pending.add(rel_pptx)
    files_done = 0
    project.update_scan_status(files_total=len(pending), files_done=0)

    for pptx_path, rel_pptx in candidates:
        if stop_event and stop_event.is_set():
            break
        seen_paths.add(rel_pptx)
        try:
            mtime = pptx_path.stat().st_mtime
        except FileNotFoundError:
            continue

        with project._conn_lock:
            row = conn.execute(
                "SELECT * FROM decks WHERE pptx_path = ?", (rel_pptx,)
            ).fetchone()

        if row is not None and row["load_failed"] and row["pptx_mtime"] == mtime:
            # Known-broken file; retry only once it changes on disk.
            continue
        needs_reindex = force or row is None or row["pptx_mtime"] != mtime
        now = time.time()
        if needs_reindex:
            if rel_pptx in pending:
                pending.discard(rel_pptx)
            else:
                # Changed on disk since the first pass.
                project.update_scan_status(files_total=files_done + len(pending) + 1)
            project.update_scan_status(current_file=rel_pptx, files_done=files_done,
                                       images_done=0, images_total=None)
            files_done += 1

        prs = None
        if needs_reindex:
            try:
                prs = Presentation(str(pptx_path))
            except Exception as exc:
                log.warning("Could not load %s; skipping until it changes: %s", rel_pptx, exc)
                with project._conn_lock, conn:
                    if row is None:
                        conn.execute(
                            "INSERT INTO decks (pptx_path, pptx_mtime, last_scanned, load_failed) "
                            "VALUES (?, ?, ?, 1)",
                            (rel_pptx, mtime, now),
                        )
                    else:
                        conn.execute(
                            "UPDATE decks SET pptx_mtime=?, last_scanned=?, load_failed=1 "
                            "WHERE id=?",
                            (mtime, now, row["id"]),
                        )
                        conn.execute("DELETE FROM slides WHERE deck_id = ?", (row["id"],))
                    conn.commit()
                continue

            # Cache images before the deck is added to the database.
            # Each slide gets two images: the normal and the strip-layout rendering.
            images_total = 2 * len(prs.slides)
            project.update_scan_status(images_done=0, images_total=images_total)
            for pass_index, strip in enumerate((False, True)):
                def report(done, total, offset=pass_index * len(prs.slides)):
                    try:
                        project.update_scan_status(images_done=offset + done)
                    except Exception as exc:  # progress must not fail the rendering
                        log.warning("Could not store scan progress: %s", exc)
                try:
                    images.render_deck(pptx_path, project.cache_dir, strip=strip,
                                       stop_event=stop_event, on_progress=report)
                except Exception as exc:
                    log.warning("Image caching failed for %s: %s", rel_pptx, exc)
                    break
            if stop_event and stop_event.is_set():
                break

        if not needs_reindex and row is not None and row["id"] in missing_size:
            try:
                _store_slide_size(project, row["id"], pptx_path)
            except Exception as exc:
                log.warning("Could not read the slide size of %s: %s", rel_pptx, exc)

        with project._conn_lock, conn:
            if row is None:
                cur = conn.execute(
                    "INSERT INTO decks (pptx_path, pptx_mtime, last_scanned) VALUES (?, ?, ?)",
                    (rel_pptx, mtime, now),
                )
                deck_id = cur.lastrowid
            else:
                deck_id = row["id"]
                conn.execute(
                    "UPDATE decks SET pptx_mtime=?, last_scanned=?, load_failed=0 WHERE id=?",
                    (mtime, now, deck_id),
                )
            if needs_reindex:
                _index_slides(conn, deck_id, pptx_path, prs)
            conn.commit()

    project.update_scan_status(current_file=None, files_done=files_done,
                               images_done=0, images_total=None)
    with project._conn_lock, conn:
        if target_path is not None:
            if target_path not in seen_paths:
                # The deck's source .pptx is gone; drop the stale record.
                conn.execute("DELETE FROM decks WHERE id = ?", (deck_id,))
                conn.commit()
            return

        # Drop decks whose source .pptx has disappeared.
        existing = conn.execute("SELECT id, pptx_path FROM decks").fetchall()
        for row in existing:
            if row["pptx_path"] not in seen_paths:
                conn.execute("DELETE FROM decks WHERE id = ?", (row["id"],))
        conn.commit()


class BackgroundScanner:
    """Runs `scan_once` repeatedly on a daemon thread until stopped."""

    def __init__(self, project: "SlideProject", interval: float = 5.0):
        self.project = project
        self.interval = interval
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._image_thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        self._image_thread = threading.Thread(target=self._run_images, daemon=True)
        self._image_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread:
            self._thread.join()
        if self._image_thread:
            self._image_thread.join()

    def _run_images(self) -> None:
        while not self._stop_event.is_set():
            try:
                # Re-read every pass: the settings may change in the GUI process.
                enabled = self.project.enabled_embeddings()
                count = 0
                if "clipstral" in enabled:
                    count = self.project.embed_clipstral_pending(stop_event=self._stop_event)
            except Exception as exc:
                log.warning("Background image embeddings failed: %s", exc)
                self._stop_event.wait(max(60.0, self.interval))
                continue
            try:
                # Uses stored image embeddings only, so it runs even if Clipstral is disabled.
                count += self.project.classify_slide_types_pending()
            except Exception as exc:
                # The classifier retries loading on its own schedule; keep embedding.
                log.warning("Slide type classification failed: %s", exc)
            if count == 0:
                self._stop_event.wait(self.interval)

    def _run(self) -> None:
        project = self.project
        while not self._stop_event.is_set():
            error = None
            try:
                project.update_scan_status(running=True, last_run_started=time.time(),
                                           error=None)
                project.scan(stop_event=self._stop_event)
            except Exception as exc:  # keep the loop alive across transient errors
                log.exception("Scan failed")
                error = str(exc)
            try:
                project.update_scan_status(running=False, current_file=None, error=error,
                                           last_run_finished=time.time())
            except Exception:
                log.exception("Could not store scan status")
            self._stop_event.wait(self.interval)

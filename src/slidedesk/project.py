"""The unified slidedesk Python API: `SlideProject` ties together indexing,
slide-image rendering and search/export over one project folder.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from typing import List, Optional

from PIL import Image
from pptx import Presentation
from pptx.slide import Slide as PptxSlide

from . import clipstral_embeddings, convert, db, embeddings, images, pptx_tools
from .models import Deck, Slide
from .scanner import BackgroundScanner, scan_once

log = logging.getLogger(__name__)

DB_FILENAME = "slidedesk.db"
CACHE_DIRNAME = ".slidedesk/_cache"

# Embedding kinds the user can enable for indexing and search, in display order.
# `query`: whether a text query can be matched against the cache (semantic search);
# all kinds are used for "similar slides".
EMBEDDING_KINDS = {
    "clipstral": {
        "label": "Clipstral (slide images and text)",
        "description": "Mistral multimodal embeddings of slide images and slide text.",
        "query": True,
    },
}
DEFAULT_ENABLED_EMBEDDINGS = frozenset({"clipstral"})
_ENABLED_EMBEDDINGS_KEY = "enabled_embeddings"
# Scan progress, stored in the DB so the GUI process can see the scan subprocess.
_SCAN_STATUS_KEY = "scan_status"
# Reciprocal-rank-fusion constant for merging rankings from different embedding spaces.
_RRF_K = 60


class _EmbeddingTextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: List[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        if tag in {"br", "div", "li", "p"}:
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"div", "li", "p"}:
            self.parts.append(" ")

    def text(self) -> str:
        return " ".join("".join(self.parts).split())


def _text_for_embedding(text: str) -> str:
    parser = _EmbeddingTextParser()
    parser.feed(unescape(text))
    parser.close()
    return parser.text()



class SlideProject:
    """Opens or creates a slidedesk project rooted at `folder`."""

    CLIPSTRAL_MODEL = clipstral_embeddings.MODEL

    def __init__(self, folder: str | Path):
        self.folder = Path(folder).expanduser().resolve()
        self.folder.mkdir(parents=True, exist_ok=True)
        self.db_path = self.folder / ".slidedesk" / DB_FILENAME
        self.cache_dir = self.folder / CACHE_DIRNAME
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        legacy_db_path = self.folder / DB_FILENAME
        if not self.db_path.exists() and legacy_db_path.is_file():
            legacy_db_path.rename(self.db_path)
        self.conn = db.connect(self.db_path)
        self._conn_lock = threading.RLock()
        self._scan_lock = threading.Lock()
        self._status = {
            "running": False,
            "current_file": None,
            "files_total": None,
            "files_done": 0,
            "images_total": None,
            "images_done": 0,
            "last_run_started": None,
            "last_run_finished": None,
            "error": None,
        }
        self._scanner: Optional[BackgroundScanner] = None
        self._export_tempdir = tempfile.TemporaryDirectory(prefix="slidedesk-exports-")
        self.export_dir = Path(self._export_tempdir.name)
        self._export_lock = threading.Lock()
        self._export_number = 0
        self._clipstral_embedding_lock = threading.Lock()
        self._renderer = images.BackgroundRenderer(self.cache_dir)

    # -- indexing -----------------------------------------------------
    def scan(self, stop_event: Optional[threading.Event] = None) -> None:
        """Synchronously scan the folder once, updating the database."""
        scan_once(self, stop_event=stop_event)
    
    def refresh_deck(self, deck_id: int) -> None:
        """Delete a deck's cached PNGs and embeddings, then rescan it from scratch."""
        deck = self.deck(deck_id)
        if deck is None:
            return
        with self._scan_lock:
            slide_ids = [s.id for s in self.slides(deck_id)]
            pptx_path = self.folder / deck.pptx_path
            if pptx_path.is_file():
                images.delete_cached(pptx_path, len(slide_ids), self.cache_dir)
            with self._conn_lock, self.conn:
                for table in ("slide_clipstral_text_embeddings",
                              "slide_clipstral_image_embeddings"):
                    self.conn.executemany(
                        f"DELETE FROM {table} WHERE slide_id = ?", [(i,) for i in slide_ids]
                    )
        scan_once(self, deck_id=deck_id, force=True)

    def scan_in_background(self, interval: float = 5.0) -> BackgroundScanner:
        """Start (or return the existing) background scan loop."""
        if self._scanner is None:
            self._scanner = BackgroundScanner(self, interval=interval)
        self._scanner.start()
        return self._scanner

    def stop_background_scan(self) -> None:
        if self._scanner:
            self._scanner.stop()

    def _stored_scan_status(self) -> dict:
        row = self.conn.execute(
            "SELECT value FROM meta WHERE key = ?", (_SCAN_STATUS_KEY,)
        ).fetchone()
        try:
            stored = json.loads(row["value"]) if row is not None else None
        except (TypeError, ValueError):
            stored = None
        return stored if isinstance(stored, dict) else {}

    def scan_status(self) -> dict:
        """Current scan progress, as written by whichever process is scanning."""
        with self._conn_lock:
            stored = self._stored_scan_status()
        return {**self._status, **stored}

    def update_scan_status(self, **changes) -> None:
        """Update the scan status and share it with other processes via the DB."""
        with self._conn_lock, self.conn:
            status = {**self._status, **self._stored_scan_status(), **changes}
            self.conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                (_SCAN_STATUS_KEY, json.dumps(status)),
            )
            self._status = status

    def reset_scan_status(self) -> None:
        """Clear a status left behind by a scan process that did not exit cleanly."""
        self.update_scan_status(running=False, current_file=None, files_total=None,
                                files_done=0, images_total=None, images_done=0)

    def close(self) -> None:
        print("Closing SlideDesk project...")
        print("Stopping background scan...")
        self.stop_background_scan()
        print("Stopping slide rendering...")
        self._renderer.stop()
        convert.shutdown()
        print("Closing database connection...")
        self.conn.close()
        print("Cleaning up export temporary directory...")
        self._export_tempdir.cleanup()
        print("SlideDesk project closed.")

    # -- reading data ---------------------------------------------------
    def decks(self) -> List[Deck]:
        with self._conn_lock:
            rows = self.conn.execute(
                "SELECT * FROM decks WHERE load_failed = 0 ORDER BY pptx_path"
            ).fetchall()
        return [Deck.from_row(r) for r in rows]

    def deck(self, deck_id: int) -> Optional[Deck]:
        with self._conn_lock:
            row = self.conn.execute("SELECT * FROM decks WHERE id = ?", (deck_id,)).fetchone()
        return Deck.from_row(row) if row else None

    def slides(self, deck_id: int, include_hidden: bool = True) -> List[Slide]:
        with self._conn_lock:
            if include_hidden:
                rows = self.conn.execute(
                    "SELECT * FROM slides WHERE deck_id = ? ORDER BY index_in_deck", (deck_id,)
                ).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT * FROM slides WHERE deck_id = ? AND hidden = 0 "
                    "ORDER BY index_in_deck",
                    (deck_id,),
                ).fetchall()
        return [Slide.from_row(r) for r in rows]

    def slides_by_deck(self, deck_ids: Optional[List[int]] = None) -> dict:
        """Slides grouped by deck id, in deck order, from a single query.

        All decks by default, or only those in `deck_ids`.
        """
        with self._conn_lock:
            if deck_ids is None:
                rows = self.conn.execute(
                    "SELECT * FROM slides ORDER BY deck_id, index_in_deck"
                ).fetchall()
            else:
                ids = [int(i) for i in deck_ids]
                rows = []
                # Chunk to stay below SQLite's bound-parameter limit on old versions.
                for start in range(0, len(ids), 500):
                    chunk = ids[start:start + 500]
                    rows += self.conn.execute(
                        f"SELECT * FROM slides WHERE deck_id IN ({','.join('?' * len(chunk))}) "
                        "ORDER BY deck_id, index_in_deck",
                        chunk,
                    ).fetchall()
        grouped = {}
        for row in rows:
            slide = Slide.from_row(row)
            grouped.setdefault(slide.deck_id, []).append(slide)
        return grouped

    def deck_revisions(self) -> dict:
        """Map each deck id to a string that changes whenever the deck's metadata
        or its slides (added, reindexed, hidden/unhidden) change.

        `last_scanned` is excluded because every scan pass updates it. Reindexing
        always creates new slide ids (AUTOINCREMENT), so slide text changes are
        covered by the ids without reading the text.
        """
        with self._conn_lock:
            rows = self.conn.execute(
                "SELECT d.id, d.pptx_path, d.pptx_mtime, d.pdf_path, d.pdf_mtime, "
                "d.hidden_pdf_path, d.hidden_pdf_mtime, s.slides FROM decks d "
                "LEFT JOIN (SELECT deck_id, group_concat(id || ':' || hidden) AS slides "
                "FROM (SELECT deck_id, id, hidden FROM slides ORDER BY deck_id, id) "
                "GROUP BY deck_id) s ON s.deck_id = d.id"
            ).fetchall()
        return {row["id"]: repr(tuple(row)[1:]) for row in rows}

    def slide(self, slide_id: int) -> Optional[Slide]:
        with self._conn_lock:
            row = self.conn.execute("SELECT * FROM slides WHERE id = ?", (slide_id,)).fetchone()
        return Slide.from_row(row) if row else None

    def set_slide_hidden(self, slide_id: int, hidden: bool) -> None:
        """Persist a user's visibility choice without modifying the source PPTX."""
        with self._conn_lock, self.conn:
            if self.slide(slide_id) is None:
                raise KeyError(f"No such slide: {slide_id}")
            self.conn.execute(
                "UPDATE slides SET hidden = ?, user_hidden = ? WHERE id = ?",
                (int(hidden), int(hidden), slide_id),
            )

    def set_deck_slides_hidden(self, deck_id: int, hidden: bool) -> None:
        """Set visibility individually for every current slide in a deck."""
        with self._conn_lock, self.conn:
            if self.deck(deck_id) is None:
                raise KeyError(f"No such deck: {deck_id}")
            self.conn.execute(
                "UPDATE slides SET hidden = ?, user_hidden = ? WHERE deck_id = ?",
                (int(hidden), int(hidden), deck_id),
            )

    def search(self, query: str) -> List[Slide]:
        """Full-text search over slide text, newest decks first."""
        with self._conn_lock:
            rows = self.conn.execute(
                "SELECT slides.* FROM slides_fts "
                "JOIN slides ON slides.id = slides_fts.rowid "
                "WHERE slides_fts MATCH ? ORDER BY slides.deck_id, slides.index_in_deck",
                (query,),
            ).fetchall()
        return [Slide.from_row(r) for r in rows]

    # -- semantic search --------------------------------------------------
    def enabled_embeddings(self) -> set:
        """Embedding kinds (keys of `EMBEDDING_KINDS`) used for indexing and search.

        Stored in the project DB so the separate scan process sees changes.
        """
        with self._conn_lock:
            row = self.conn.execute(
                "SELECT value FROM meta WHERE key = ?", (_ENABLED_EMBEDDINGS_KEY,)
            ).fetchone()
        if row is None:
            return set(DEFAULT_ENABLED_EMBEDDINGS)
        try:
            kinds = json.loads(row["value"])
        except (TypeError, ValueError):
            return set(DEFAULT_ENABLED_EMBEDDINGS)
        if not isinstance(kinds, list):
            return set(DEFAULT_ENABLED_EMBEDDINGS)
        return {kind for kind in kinds if kind in EMBEDDING_KINDS}

    def set_enabled_embeddings(self, kinds) -> None:
        """Persist the enabled embedding kinds. Cached vectors of disabled kinds are kept."""
        kinds = list(kinds)
        unknown = [kind for kind in kinds if kind not in EMBEDDING_KINDS]
        if unknown:
            raise ValueError(f"Unknown embedding kind(s): {', '.join(map(str, unknown))}")
        value = json.dumps([kind for kind in EMBEDDING_KINDS if kind in kinds])
        with self._conn_lock, self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                (_ENABLED_EMBEDDINGS_KEY, value),
            )

    def embedding_settings(self) -> List[dict]:
        """All embedding kinds with their description and whether they are enabled."""
        enabled = self.enabled_embeddings()
        available = {"clipstral": clipstral_embeddings.is_available()}
        return [
            {"key": key, "label": info["label"], "description": info["description"],
             "query": info["query"], "enabled": key in enabled, "available": available[key]}
            for key, info in EMBEDDING_KINDS.items()
        ]

    def embedding_status(self) -> dict:
        """Report Clipstral text and image cache coverage without running inference."""
        with self._conn_lock:
            total = self.conn.execute(
                "SELECT COUNT(*) AS c FROM slides WHERE text != ''"
            ).fetchone()["c"]
            clipstral_text_done = self.conn.execute(
                "SELECT COUNT(*) AS c FROM slide_clipstral_text_embeddings WHERE model = ?",
                (self.CLIPSTRAL_MODEL,),
            ).fetchone()["c"]
            clipstral_image_rows = self.conn.execute(
                "SELECT s.id, e.source_key FROM slides s "
                "LEFT JOIN slide_clipstral_image_embeddings e "
                "ON e.slide_id = s.id AND e.model = ?",
                (self.CLIPSTRAL_MODEL,),
            ).fetchall()
        keys = self._image_source_keys()

        def current(rows, source_keys):
            return sum(
                row["source_key"] is not None and row["source_key"] == source_keys.get(row["id"])
                for row in rows
            )

        enabled = self.enabled_embeddings()
        return {
            "clipstral_text": {"available": clipstral_embeddings.is_available(),
                               "enabled": "clipstral" in enabled,
                               "total": total, "embedded": clipstral_text_done},
            "clipstral_image": {"available": clipstral_embeddings.is_available(),
                                "enabled": "clipstral" in enabled,
                                "total": len(clipstral_image_rows),
                                "embedded": current(clipstral_image_rows, keys)},
        }

    def _embed_texts_pending(self, table: str, model: str, embed, label: str,
                             limit: int, stop_event) -> int:
        """Cache `embed(text)` in `table` for slides with text but no vector for `model`."""
        with self._conn_lock:
            rows = self.conn.execute(
                f"SELECT slides.id, slides.text FROM slides "
                f"LEFT JOIN {table} e ON e.slide_id = slides.id AND e.model = ? "
                f"WHERE slides.text != '' AND e.slide_id IS NULL "
                f"LIMIT ?",
                (model, limit),
            ).fetchall()
        count = 0
        for row in rows:
            if stop_event and stop_event.is_set():
                break
            slide = self.slide(row["id"])
            deck = self.deck(slide.deck_id) if slide else None
            if slide and deck:
                print(f"Computing {label} embedding: {Path(deck.pptx_path).name}, "
                      f"slide {slide.index_in_deck + 1}")
            try:
                vector = embed(_text_for_embedding(row["text"])[:1024])
            except Exception as exc:
                log.warning("Embedding failed for slide %s: %s", row["id"], exc)
                continue
            with self._conn_lock:
                current = self.slide(row["id"])
                if current is None or current.text != row["text"]:
                    continue
                self.conn.execute(
                    f"INSERT INTO {table} (slide_id, model, vector, updated_at) "
                    "VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(slide_id) DO UPDATE SET "
                    "model=excluded.model, vector=excluded.vector, updated_at=excluded.updated_at",
                    (row["id"], model, embeddings.pack_vector(vector), time.time()),
                )
                self.conn.commit()
            count += 1
        return count

    def _image_source_key(self, slide_id: int) -> Optional[str]:
        """Identify the rendered source, including changes to the .pptx file.

        The trailing False (formerly the strip-layout flag) keeps keys of
        existing projects valid.
        """
        slide = self.slide(slide_id)
        if slide is None:
            return None
        deck = self.deck(slide.deck_id)
        if deck is None:
            return None
        try:
            stat = (self.folder / deck.pptx_path).stat()
        except OSError:
            return None
        return repr((deck.pptx_path, stat.st_mtime_ns, stat.st_size,
                     slide.index_in_deck, False))

    def _image_source_keys(self) -> dict:
        """Bulk `_image_source_key` for all slides: one query and one stat per deck.

        File system access happens outside the DB lock, so status polling does not
        block other requests on large collections.
        """
        with self._conn_lock:
            rows = self.conn.execute(
                "SELECT s.id, s.index_in_deck, d.pptx_path FROM slides s "
                "JOIN decks d ON d.id = s.deck_id"
            ).fetchall()
        stats = {}
        keys = {}
        for row in rows:
            pptx_path = row["pptx_path"]
            if pptx_path not in stats:
                try:
                    stats[pptx_path] = (self.folder / pptx_path).stat()
                except OSError:
                    stats[pptx_path] = None
            stat = stats[pptx_path]
            if stat is not None:
                keys[row["id"]] = repr((pptx_path, stat.st_mtime_ns, stat.st_size,
                                        row["index_in_deck"], False))
        return keys

    def embed_clipstral_pending(self, limit: int = 20, stop_event=None) -> int:
        """Cache Clipstral embeddings of slide images and slide texts.

        One model embeds both modalities into a shared space; the vectors are
        stored separately in `slide_clipstral_image_embeddings` (regular slide
        rendering) and `slide_clipstral_text_embeddings`.
        """
        if not clipstral_embeddings.is_available():
            return 0
        model = self.CLIPSTRAL_MODEL
        with self._clipstral_embedding_lock:
            count = self._embed_images_into(
                "slide_clipstral_image_embeddings", model, clipstral_embeddings.embed_image,
                "Clipstral image", limit, stop_event)
            if count < limit:
                count += self._embed_texts_pending(
                    "slide_clipstral_text_embeddings", model,
                    lambda text: clipstral_embeddings.embed_text(text, model),
                    "Clipstral text", limit - count, stop_event)
        return count

    def _embed_images_into(self, table: str, model: str, embed, label: str,
                           limit: int, stop_event) -> int:
        """Cache `embed(image, model)` in `table` for slides whose rendering changed.

        Rendering and inference run outside the DB lock. Recheck the source before
        writing so a concurrent refresh cannot store an obsolete vector.
        """
        count = 0
        if True:
            with self._conn_lock:
                rows = self.conn.execute(
                    f"SELECT s.id, e.model, e.source_key FROM slides s "
                    f"LEFT JOIN {table} e ON e.slide_id = s.id ORDER BY s.id"
                ).fetchall()
            keys = self._image_source_keys()
            for row in rows:
                if count >= limit or (stop_event is not None and stop_event.is_set()):
                    break
                key = keys.get(row["id"])
                if key is None or (row["model"] == model and row["source_key"] == key):
                    continue
                slide = self.slide(row["id"])
                deck = self.deck(slide.deck_id) if slide else None
                if slide and deck:
                    print(f"Computing {label} embedding: {Path(deck.pptx_path).name}, "
                          f"slide {slide.index_in_deck + 1}")
                try:
                    with self.slide_image(row["id"]) as image:
                        vector = embed(image, model)
                except embeddings.EmbeddingError:
                    # Model/dependency failures affect every slide; retry next pass.
                    raise
                except Exception as exc:
                    log.warning("Image rendering failed for slide %s: %s", row["id"], exc)
                    continue
                with self._conn_lock:
                    if stop_event is not None and stop_event.is_set():
                        break
                    if self._image_source_key(row["id"]) != key:
                        continue
                    self.conn.execute(
                        f"INSERT INTO {table} "
                        "(slide_id, model, source_key, vector, updated_at) VALUES (?, ?, ?, ?, ?) "
                        "ON CONFLICT(slide_id) DO UPDATE SET model=excluded.model, "
                        "source_key=excluded.source_key, vector=excluded.vector, updated_at=excluded.updated_at",
                        (row["id"], model, key,
                         embeddings.pack_vector(vector), time.time()),
                    )
                    self.conn.commit()
                count += 1
        return count

    def _similar_cached(self, slide_id: int, clipstral: str,
                        limit: Optional[int] = None) -> List[int]:
        """Slide ids ranked by cosine similarity within one embedding cache.

        `clipstral` selects a Clipstral cache, "text" or "image".
        """
        if clipstral == "image":
            table, model, image = ("slide_clipstral_image_embeddings",
                                   self.CLIPSTRAL_MODEL, True)
        elif clipstral == "text":
            table, model, image = ("slide_clipstral_text_embeddings",
                                   self.CLIPSTRAL_MODEL, False)
        else:
            raise ValueError(f"Unknown Clipstral modality: {clipstral!r}")
        # Bulk keys: one query and one stat per deck instead of per candidate slide.
        keys = self._image_source_keys() if image else None
        with self._conn_lock:
            row = self.conn.execute(
                f"SELECT * FROM {table} WHERE slide_id = ? AND model = ?",
                (slide_id, model),
            ).fetchone()
            if row is None or (image and row["source_key"] != keys.get(slide_id)):
                return []
            target = embeddings.unpack_vector(row["vector"])
            rows = self.conn.execute(
                f"SELECT * FROM {table} WHERE model = ? AND slide_id != ? ORDER BY slide_id",
                (model, slide_id),
            ).fetchall()
        if image:
            rows = [r for r in rows if r["source_key"] == keys.get(r["slide_id"])]
        order = embeddings.rank_by_cosine(target, [r["vector"] for r in rows], limit)
        return [rows[i]["slide_id"] for i in order]

    def similar_slide_ids(self, slide_id: int, top_k: Optional[int] = None,
                          kinds: Optional[set] = None) -> List[int]:
        """Ids of slides similar to `slide_id`, best first; all of them by default.

        Clipstral image matches come first, then slides found only by Clipstral
        text matches, without comparing scores from different embedding spaces.
        Only the `kinds` of embeddings are used (default: the enabled ones).
        """
        if top_k is not None and top_k <= 0:
            return []
        kinds = self.enabled_embeddings() if kinds is None else set(kinds)
        if "clipstral" not in kinds:
            return []
        visual = self._similar_cached(slide_id, "image", limit=top_k)
        textual = self._similar_cached(slide_id, "text", limit=top_k)
        return list(dict.fromkeys(visual + textual))[:top_k]

    def similar_slides(self, slide_id: int, top_k: int = 16,
                       kinds: Optional[set] = None) -> List[Slide]:
        """The `top_k` most similar slides, as ranked by `similar_slide_ids`."""
        slides = [self.slide(sid) for sid in self.similar_slide_ids(slide_id, top_k, kinds)]
        return [s for s in slides if s is not None]

    def _rank_query(self, query_vector: List[float], table: str, model: str,
                    image: bool, limit: Optional[int]) -> List[int]:
        """Slide ids in `table` ranked by cosine similarity to `query_vector`.

        For image-derived caches (`image`) only vectors whose source rendering
        is current are used.
        """
        keys = self._image_source_keys() if image else None
        with self._conn_lock:
            rows = self.conn.execute(
                f"SELECT * FROM {table} WHERE model = ? ORDER BY slide_id", (model,)
            ).fetchall()
        if keys is not None:
            rows = [r for r in rows if r["source_key"] == keys.get(r["slide_id"])]
        order = embeddings.rank_by_cosine(query_vector, [r["vector"] for r in rows], limit)
        return [rows[i]["slide_id"] for i in order]

    def search_semantic(self, query: str, top_k: int = 20,
                        kinds: Optional[set] = None) -> List[Slide]:
        """The `top_k` best semantic matches, as ranked by `semantic_slide_ids`."""
        slides = [self.slide(sid) for sid in self.semantic_slide_ids(query, top_k, kinds)]
        return [s for s in slides if s is not None]

    def semantic_slide_ids(self, query: str, top_k: Optional[int] = None,
                           kinds: Optional[set] = None) -> List[int]:
        """Ids of embedded slides by semantic match to `query`, best first; all by default.

        Searches every cache of the `kinds` (default: the enabled ones) that can
        be matched against a text query. Rankings from different caches are
        merged by reciprocal rank fusion, as their scores are not comparable.
        """
        kinds = self.enabled_embeddings() if kinds is None else set(kinds)
        rankings = []
        if "clipstral" in kinds:
            query_vector = clipstral_embeddings.embed_text(query, self.CLIPSTRAL_MODEL)
            rankings.append(self._rank_query(
                query_vector, "slide_clipstral_image_embeddings", self.CLIPSTRAL_MODEL,
                True, top_k))
            rankings.append(self._rank_query(
                query_vector, "slide_clipstral_text_embeddings", self.CLIPSTRAL_MODEL,
                False, top_k))
        if not rankings:
            raise embeddings.EmbeddingError(
                "No embedding that supports semantic search is enabled. "
                "Enable one in the embedding settings.")
        scores = {}
        for ranking in rankings:
            for rank, slide_id in enumerate(ranking):
                scores[slide_id] = scores.get(slide_id, 0.0) + 1.0 / (_RRF_K + rank + 1)
        # Stable sort: ties keep the order of the first ranking they appeared in.
        return sorted(scores, key=lambda sid: -scores[sid])[:top_k]

    # -- rendering --------------------------------------------------------
    def slide_image(self, slide_id: int, layout: bool = True) -> Image.Image:
        """Render the given slide directly from its .pptx to a PIL Image.

        With `layout=False`, the grayscale strip-layout rendering is used.
        """
        slide = self.slide(slide_id)
        if slide is None:
            raise KeyError(f"No such slide: {slide_id}")
        deck = self.deck(slide.deck_id)
        if deck is None:
            raise KeyError(f"No such deck: {slide.deck_id}")
        return images.render_slide_image(
            self.folder / deck.pptx_path, slide.index_in_deck, self.cache_dir, strip=not layout
        )

    def slide_image_path(self, slide_id: int, layout: bool = True) -> Optional[Path]:
        """Return the cached PNG of a slide without rendering it.

        If the slide is not rendered yet, its deck is queued for background rendering
        and None is returned. Raises KeyError or FileNotFoundError for unknown slides
        and missing decks, and images.RenderError if the deck cannot be rendered.
        """
        slide = self.slide(slide_id)
        if slide is None:
            raise KeyError(f"No such slide: {slide_id}")
        deck = self.deck(slide.deck_id)
        if deck is None:
            raise KeyError(f"No such deck: {slide.deck_id}")
        pptx_path = self.folder / deck.pptx_path
        if not pptx_path.is_file():
            raise FileNotFoundError(f"No such file: {deck.pptx_path}")
        cached = images.cached_path(pptx_path, slide.index_in_deck, self.cache_dir, strip=not layout)
        if cached is not None:
            return cached
        failure = images.render_failure(pptx_path, strip=not layout)
        if failure is not None:
            raise images.RenderError(f"Rendering {deck.pptx_path} failed: {failure}")
        self._renderer.request(pptx_path, strip=not layout)
        return None

    def slide_pptx_object(self, slide_id: int) -> PptxSlide:
        """Open the source .pptx and return the python-pptx Slide object."""
        slide = self.slide(slide_id)
        if slide is None:
            raise KeyError(f"No such slide: {slide_id}")
        deck = self.deck(slide.deck_id)
        prs = Presentation(str(self.folder / deck.pptx_path))
        return prs.slides[slide.index_in_deck]

    def slide_text(self, slide_id: int) -> str:
        slide = self.slide(slide_id)
        if slide is None:
            raise KeyError(f"No such slide: {slide_id}")
        return slide.text

    def copy_slide_to_clipboard(self, slide_id: int) -> None:
        """Copy one slide onto the OS clipboard via PowerPoint COM automation (Windows only)."""
        slide = self.slide(slide_id)
        if slide is None:
            raise KeyError(f"No such slide: {slide_id}")
        deck = self.deck(slide.deck_id)
        if deck is None:
            raise KeyError(f"No such deck: {slide.deck_id}")
        convert.copy_slide_to_clipboard(self.folder / deck.pptx_path, slide.index_in_deck)

    def _selection_pairs(self, slide_ids: List[int]) -> tuple:
        """Resolve slide ids to (pptx_path, index_in_deck) pairs, plus a template deck path."""
        pairs = []
        template_path: Optional[Path] = None
        for slide_id in slide_ids:
            slide = self.slide(slide_id)
            if slide is None:
                continue
            deck = self.deck(slide.deck_id)
            pptx_path = self.folder / deck.pptx_path
            if template_path is None:
                template_path = pptx_path
            pairs.append((pptx_path, slide.index_in_deck))

        if not pairs or template_path is None:
            raise ValueError("None of the given slide ids exist")
        return pairs, template_path

    def copy_selection_to_clipboard(self, slide_ids: List[int]) -> None:
        """Copy multiple slides (by id, in order) onto the OS clipboard as one
        multi-slide paste, via a temporary .pptx built the same way as export.
        """
        if not slide_ids:
            raise ValueError("No slides selected to copy")
        pairs, template_path = self._selection_pairs(slide_ids)
        with tempfile.TemporaryDirectory(prefix="slidedesk-clipboard-") as staging:
            source = Path(staging) / "source.pptx"
            repaired = Path(staging) / "repaired.pptx"
            pptx_tools.save_selection_as_pptx(pairs, template_path, source)
            convert.repair_pptx(source, repaired)
            if os.path.exists(repaired):
                convert.copy_slides_to_clipboard(repaired)
            else:
                convert.copy_slides_to_clipboard(source)

    # -- export -----------------------------------------------------------
    def export_selection(self, slide_ids: List[int], out_filename: Optional[str] = None) -> Path:
        """Copy the given slides (by id, in the given order) into a new .pptx
        saved in a temporary folder, returning its path. Exports remain available
        until the project is closed. By default, filenames are numbered starting
        at export_1.pptx for each project session.
        """
        if not slide_ids:
            raise ValueError("No slides selected for export")

        pairs, template_path = self._selection_pairs(slide_ids)

        with self._export_lock:
            if out_filename is None:
                while True:
                    self._export_number += 1
                    out_path = self.export_dir / f"export_{self._export_number}.pptx"
                    if not out_path.exists():
                        break
            else:
                out_path = self.export_dir / Path(out_filename).name
                if out_path.suffix.lower() != ".pptx":
                    out_path = out_path.with_suffix(".pptx")
            # Only publish the completed, resaved presentation to the download directory.
            with tempfile.TemporaryDirectory(prefix="slidedesk-repair-") as staging:
                source = Path(staging) / "source.pptx"
                repaired = Path(staging) / "repaired.pptx"
                pptx_tools.save_selection_as_pptx(pairs, template_path, source)
                convert.repair_pptx(source, repaired)
                if os.path.exists(repaired):
                    repaired.replace(out_path)
                else:
                    source.replace(out_path)
        return out_path

"""Lazy, process-local slide type classification.

A small MLP from the Hugging Face Hub maps a slide's Clipstral image embedding
(see `clipstral_embeddings`) to a slide type. It works on the vectors already
stored in the project DB, so classifying a slide needs no extra rendering or
embedding.
"""
from __future__ import annotations

import json
import threading
import time
from importlib.util import find_spec
from pathlib import Path
from typing import List, Sequence

from . import clipstral_embeddings
from .embeddings import EmbeddingError

REPO = "haesleinhuepf/slidedesk-slide-type-classifier"
# Pinned commit, so a new upload is only used after a deliberate bump.
REVISION = "164c3c54e6accaafdc91384d5766c263067e62ae"
# "<repo>@<revision>"; also stored in the DB, so a new revision reclassifies slides.
MODEL = f"{REPO}@{REVISION}"

# Slide type keys and the classifier's labels, in the order of its class ids.
SLIDE_TYPES = {
    "title": "Title slide",
    "content": "Content slide",
    "exercise": "Exercise/quiz slide",
    "other": "Other slide",
}
# Slide types considered for searching unless the user chooses otherwise.
DEFAULT_SEARCH_TYPES = ("content", "exercise")

# After a failed download/load, wait this long before trying again, so an
# offline background worker does not retry (and log) on every pass.
_RETRY_AFTER = 300.0

_lock = threading.Lock()
_models = {}
_failures = {}


def is_available() -> bool:
    """Check dependencies without loading or downloading the model."""
    return all(find_spec(name) is not None
               for name in ("torch", "huggingface_hub", "safetensors"))


def recently_failed(model: str = MODEL) -> bool:
    """Whether loading `model` failed less than `_RETRY_AFTER` seconds ago."""
    failed_at = _failures.get(model)
    return failed_at is not None and time.monotonic() - failed_at < _RETRY_AFTER


def _load(model: str):
    """Return the classifier as a torch module; call with `_lock` held."""
    if model in _models:
        return _models[model]
    if recently_failed(model):
        raise EmbeddingError("Slide type classifier unavailable; loading failed recently.")
    try:
        import torch
        from huggingface_hub import snapshot_download
        from safetensors.torch import load_file

        repo, _, revision = model.partition("@")
        folder = Path(snapshot_download(
            repo, revision=revision or None,
            allow_patterns=["config.json", "model.safetensors"],
        ))
        config = json.loads((folder / "config.json").read_text(encoding="utf-8"))
        labels = list(SLIDE_TYPES.values())
        if config.get("labels") != labels:
            raise ValueError(f"unexpected labels {config.get('labels')!r}, expected {labels!r}")
        if config.get("embedding_model") != clipstral_embeddings.MODEL:
            raise ValueError(f"trained on {config.get('embedding_model')!r} embeddings, "
                             f"but slides are embedded with {clipstral_embeddings.MODEL!r}")
        network = torch.nn.Sequential(
            torch.nn.Linear(config["input_dim"], config["hidden_dim"]),
            torch.nn.ReLU(),
            torch.nn.Dropout(config["dropout"]),
            torch.nn.Linear(config["hidden_dim"], len(labels)),
        )
        # Saved from a module holding the Sequential as `layers`.
        state = load_file(str(folder / "model.safetensors"))
        network.load_state_dict({
            key[len("layers."):] if key.startswith("layers.") else key: value
            for key, value in state.items()
        })
        network.eval()
    except Exception as exc:
        _failures[model] = time.monotonic()
        raise EmbeddingError(f"Slide type classifier loading failed: {exc}") from exc
    _failures.pop(model, None)
    _models[model] = network
    return network


def preload(model: str = MODEL) -> None:
    """Download and load the classifier now, so classification does not wait for it."""
    with _lock:
        _load(model)


def classify(vectors: Sequence[Sequence[float]], model: str = MODEL) -> List[str]:
    """Slide type keys (of `SLIDE_TYPES`) for Clipstral image embedding `vectors`."""
    if not vectors:
        return []
    with _lock:
        network = _load(model)
        try:
            import torch

            batch = torch.nn.functional.normalize(
                torch.tensor([list(v) for v in vectors], dtype=torch.float32), dim=1)
            with torch.inference_mode():
                class_ids = network(batch).argmax(dim=1).tolist()
        except Exception as exc:
            raise EmbeddingError(f"Slide type classification failed: {exc}") from exc
    keys = list(SLIDE_TYPES)
    return [keys[i] for i in class_ids]

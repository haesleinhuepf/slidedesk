"""Lazy, process-local Clipstral (Mistral Multimodal Embed) inference.

One dual-encoder model embeds both slide text and slide images into the same
1024-dimensional space. Both entry points share the loaded model; the vectors
are stored in separate tables of the project DB.
"""
from __future__ import annotations

import threading
from importlib.util import find_spec
from typing import List

from .embeddings import EmbeddingError, get_device

REPO = "mistralai/Mistral-Multimodal-Embed-1B"
# Pinned commit: the model ships its own Python code (trust_remote_code), so
# never run newer, unreviewed code silently. Bump deliberately after review.
REVISION = "bfdaf7bd6fd65a1c3c5cbb3cecf884ce153751ff"
# "<repo>@<revision>"; also stored in the DB, so a new revision re-embeds slides.
MODEL = f"{REPO}@{REVISION}"

_lock = threading.Lock()
_models = {}


def is_available() -> bool:
    """Check dependencies without loading or downloading the model."""
    return all(find_spec(name) is not None for name in ("torch", "transformers"))


def _load(model: str, image: bool = False):
    """Return `(encoder, tokenizer, image_processor, device)`; call with `_lock` held.

    The image processor (which needs torchvision) is only loaded when `image` is true.
    """
    import torch
    from transformers import AutoModel, AutoTokenizer

    repo, _, revision = model.partition("@")
    pinned = {"revision": revision or None, "trust_remote_code": True}
    device = get_device()
    cache_key = (model, str(device))
    if image and cache_key in _models and _models[cache_key][2] is None:
        from transformers import AutoImageProcessor

        processor = AutoImageProcessor.from_pretrained(repo, **pinned)
        _models[cache_key] = _models[cache_key][:2] + (processor, device)
    if cache_key not in _models:
        dtype = torch.bfloat16 if str(device) == "cuda" else torch.float32
        # low_cpu_mem_usage would place weights on the "meta" device; disable it
        # so the model is materialized directly and can be moved with .to(device).
        encoder = AutoModel.from_pretrained(
            repo, **pinned, dtype=dtype, low_cpu_mem_usage=False
        )
        encoder.eval()
        encoder.to(device)
        tokenizer = AutoTokenizer.from_pretrained(repo, **pinned)
        _models[cache_key] = encoder, tokenizer, None, device
        if image:
            return _load(model, image=True)
    return _models[cache_key]


def preload(model: str = MODEL) -> None:
    """Load the text encoder now, so the first semantic search doesn't wait for it."""
    with _lock:
        try:
            _load(model)
        except Exception as exc:
            raise EmbeddingError(f"Clipstral model loading failed: {exc}") from exc


def _to_list(features) -> List[float]:
    # Transformers 5 may return a model output instead of a tensor.
    if hasattr(features, "pooler_output"):
        features = features.pooler_output
    # Features are already L2-normalized by the model.
    return features[0].float().cpu().tolist()


def embed_text(text: str, model: str = MODEL) -> List[float]:
    """Embed `text` with the Clipstral text encoder."""
    with _lock:
        try:
            import torch

            encoder, tokenizer, _, device = _load(model)
            # The tokenizer adds BOS/EOS; the embedding is read at the EOS token.
            inputs = tokenizer([text], padding=True, truncation=True, return_tensors="pt")
            with torch.inference_mode():
                features = encoder.get_text_features(
                    input_ids=inputs["input_ids"].to(device),
                    attention_mask=inputs["attention_mask"].to(device),
                )
            return _to_list(features)
        except Exception as exc:
            raise EmbeddingError(f"Clipstral text embedding failed: {exc}") from exc


def embed_image(image, model: str = MODEL) -> List[float]:
    """Embed an RGB slide image with the Clipstral image encoder."""
    with _lock:
        try:
            import torch

            encoder, _, processor, device = _load(model, image=True)
            pixel_values = processor([image.convert("RGB")])["pixel_values"]
            # The image encoder takes a list of (3, H, W) tensors (sizes may differ).
            pixel_values = [
                torch.as_tensor(pv).to(device=device, dtype=encoder.dtype) for pv in pixel_values
            ]
            with torch.inference_mode():
                features = encoder.get_image_features(pixel_values)
            return _to_list(features)
        except Exception as exc:
            raise EmbeddingError(f"Clipstral image embedding failed: {exc}") from exc

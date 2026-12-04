"""Shared helpers for the local embedding models.

Device selection, the common error type, and packing/ranking of the embedding
vectors cached per slide in the project DB.
"""
from __future__ import annotations

import array
import math
from typing import List, Optional, Sequence


class EmbeddingError(RuntimeError):
    """Raised when an embedding could not be computed (missing deps, model errors, ...)."""


def get_device():
    """Pick the best available torch device (CUDA > MPS > CPU)."""
    import torch

    try:
        cuda = getattr(torch, "cuda", None)
        if cuda is not None and cuda.is_available():
            return torch.device("cuda")
        backends = getattr(torch, "backends", None)
        mps = getattr(backends, "mps", None) if backends is not None else None
        if mps is not None and mps.is_available():
            return torch.device("mps")
        return torch.device("cpu")
    except AttributeError:
        # torch module stubbed out (e.g. in tests) without a device API.
        return "cpu"


def pack_vector(vector: Sequence[float]) -> bytes:
    """Serialize an embedding vector to bytes for storage in the DB."""
    return array.array("f", vector).tobytes()


def unpack_vector(blob: bytes) -> array.array:
    """Deserialize an embedding vector previously stored with `pack_vector`."""
    arr = array.array("f")
    arr.frombytes(blob)
    return arr


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    """Compute the cosine similarity between two vectors.""" 
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)


def rank_by_cosine(target: Sequence[float], blobs: Sequence[bytes],
                   limit: Optional[int] = None) -> List[int]:
    """Return indices into `blobs` (packed vectors), most similar to `target` first.

    Scores all vectors in one matrix product. Ties keep their input order, and
    vectors whose size differs from `target` are skipped.
    """
    import torch

    size = len(target) * array.array("f").itemsize
    indices = [i for i, blob in enumerate(blobs) if len(blob) == size]
    if not indices or size == 0:
        return []
    matrix = torch.frombuffer(bytearray(b"".join(blobs[i] for i in indices)),
                              dtype=torch.float32).reshape(len(indices), len(target))
    query = torch.tensor(list(target), dtype=torch.float32)
    scores = torch.nn.functional.normalize(matrix, dim=1) @ torch.nn.functional.normalize(query, dim=0)
    order = torch.sort(scores, descending=True, stable=True).indices
    if limit is not None:
        order = order[:limit]
    return [indices[i] for i in order.tolist()]
    

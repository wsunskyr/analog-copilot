"""Replaceable local rerankers; learned and heuristic identities stay distinct."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import math
from pathlib import Path
import re
from typing import Protocol, Sequence


@dataclass(frozen=True)
class RerankerIdentity:
    provider: str
    model: str
    revision: str
    kind: str  # heuristic or learned_cross_encoder

    def __post_init__(self):
        if not all((self.provider, self.model, self.revision)) or self.kind not in ("heuristic", "learned_cross_encoder"):
            raise ValueError("Reranker requires an explicit valid identity and algorithm kind")


@dataclass(frozen=True)
class RerankDocument:
    id: str
    text: str
    metadata: dict


class Reranker(Protocol):
    identity: RerankerIdentity

    def score(self, query: str, documents: Sequence[RerankDocument]) -> Sequence[float]: ...


def validated_scores(backend: Reranker, query: str, documents: Sequence[RerankDocument]) -> list[float]:
    scores = list(backend.score(query, documents))
    if len(scores) != len(documents) or any(isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score) for score in scores):
        raise ValueError("Reranker must return one finite score for each input document in input order")
    return [float(score) for score in scores]


def _terms(text):
    return re.findall(r"[a-z0-9_]+|[\u3400-\u9fff]", text.casefold())


class LocalHeuristicReranker:
    """Deterministic phrase/coverage/proximity scoring, not a trained neural model.

    Executes after candidate fusion and can change its order. Useful offline and
    as a replaceable baseline, not evidence of neural/semantic reranking parity.
    """
    identity = RerankerIdentity("local", "phrase-coverage-proximity", "1", "heuristic")

    def score(self, query, documents):
        terms = list(dict.fromkeys(_terms(query)))
        phrase = " ".join(_terms(query))
        scores = []
        for document in documents:
            words = _terms(document.text)
            positions = [i for i, word in enumerate(words) if word in terms]
            coverage = len(set(words).intersection(terms)) / max(1, len(terms))
            phrase_match = float(bool(phrase) and phrase in " ".join(words))
            proximity = len(positions) / max(1, (positions[-1] - positions[0] + 1)) if positions else 0.0
            heading = " ".join(document.metadata.get("breadcrumb", []))
            heading_match = len(set(_terms(heading)).intersection(terms)) / max(1, len(terms))
            scores.append(3 * coverage + 2 * phrase_match + proximity + 0.5 * heading_match)
        return scores


def model_file_fingerprint(cache: Path) -> str:
    """Attest a dedicated model cache, without reading credentials/cache metadata."""
    files = sorted(path for path in cache.rglob("*") if path.is_file() and
                   (path.suffix in (".onnx", ".json", ".txt") or path.name.endswith(".onnx.data")) and ".cache" not in path.parts)
    if not any(path.suffix == ".onnx" for path in files):
        raise RuntimeError("Cannot attest ONNX model files in the configured local cache")
    digest = hashlib.sha256()
    for path in files:
        digest.update(str(path.relative_to(cache)).encode())
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
    return digest.hexdigest()


class FastEmbedCrossEncoder:
    """Optional CPU cross-encoder. Model download is explicit at construction.

    Once cached, local_files_only=True disallows model download. Inference is
    local: query/document text is never sent to the model hosting service.
    """
    def __init__(self, *, cache_dir: Path, model: str = "Xenova/ms-marco-MiniLM-L-6-v2",
                 threads: int = 1, local_files_only: bool = True):
        from fastembed.rerank.cross_encoder import TextCrossEncoder
        if threads < 1:
            raise ValueError("threads must be positive")
        self.cache = Path(cache_dir) / model.replace("/", "--")
        self.cache.mkdir(parents=True, exist_ok=True)
        self.model = TextCrossEncoder(model_name=model, cache_dir=str(self.cache), threads=threads,
                                      providers=["CPUExecutionProvider"], local_files_only=local_files_only)
        self.identity = RerankerIdentity("fastembed-onnx-cpu", model, model_file_fingerprint(self.cache), "learned_cross_encoder")

    def score(self, query, documents):
        if not documents:
            return []
        return [float(score) for score in self.model.rerank(query, [document.text for document in documents], batch_size=16)]


def build_reranker(settings) -> Reranker | None:
    injected = getattr(settings, "knowledge_reranker", None)
    if injected is not None:
        return injected
    selected = getattr(settings, "reranker_backend", None)
    if selected is None:
        return None
    if selected == "heuristic":
        settings.knowledge_reranker = LocalHeuristicReranker()
        return settings.knowledge_reranker
    if selected == "fastembed":
        settings.knowledge_reranker = FastEmbedCrossEncoder(cache_dir=Path(settings.data_dir) / "rerankers",
                                    model=getattr(settings, "reranker_model", "Xenova/ms-marco-MiniLM-L-6-v2"),
                                    threads=getattr(settings, "reranker_threads", 1),
                                    local_files_only=not getattr(settings, "reranker_allow_download", False))
        return settings.knowledge_reranker
    raise ValueError("Unsupported reranker backend")

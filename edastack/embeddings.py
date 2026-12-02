"""Optional local ONNX embeddings; vector identity includes actual model bytes."""
import hashlib
from pathlib import Path


class FastEmbedBackend:
    def __init__(self, settings):
        from fastembed import TextEmbedding
        from .knowledge import EmbeddingIdentity
        cache = Path(settings.data_dir) / "models" / settings.embedding_model.replace("/", "--")
        cache.mkdir(parents=True, exist_ok=True)
        self.model = TextEmbedding(model_name=settings.embedding_model, cache_dir=str(cache), threads=settings.embedding_threads,
                                   local_files_only=not getattr(settings, "embedding_allow_download", True))
        # Hash model/tokenizer contents, not a mutable symbolic model name.
        files = sorted(p for p in cache.rglob("*") if p.is_file() and
                       (p.suffix in (".onnx", ".json", ".txt") or p.name.endswith(".onnx.data")) and ".cache" not in p.parts)
        if not any(p.suffix == ".onnx" for p in files):
            raise RuntimeError("Cannot attest embedding model files in the configured local cache")
        sha = hashlib.sha256()
        for path in files:
            sha.update(str(path.relative_to(cache)).encode())
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    sha.update(chunk)
        dimension = len(next(self.model.embed(["EDA embedding dimension probe"])))
        self.identity = EmbeddingIdentity("fastembed-onnx-cpu", settings.embedding_model, dimension, sha.hexdigest())

    def embed_documents(self, texts):
        return [vector.tolist() for vector in self.model.passage_embed(texts, batch_size=16)]

    def embed_query(self, text):
        return next(self.model.query_embed(text)).tolist()

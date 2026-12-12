"""Local benchmark with synthetic 512-dimensional vectors and no external services."""

from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

import numpy as np

from douyin_wiki.config import AppConfig, EmbeddingSettings
from douyin_wiki.service import DouyinWikiService
from tests.support.retrieval import seed


def benchmark(service):
    seed(service)
    # Always exercise the full semantic path, including vector I/O.
    service.embeddings.provider_name = "synthetic"
    service.indexer.record_embedding_signature()
    db = service.database
    for entry in db.list_entries():
        if entry.id != "news":
            db.replace_chunks(entry.id, [])
    rng = np.random.default_rng(7)
    for size in (1000, 5000, 10000):
        # Keep vectors orthogonal to the query so no hit hydration affects timings.
        vectors = rng.standard_normal((size, 512), dtype=np.float32)
        vectors[:, 0] = 0
        db.replace_chunks(
            "news",
            [
                {"kind": "transcript", "text": f"样本{n}", "embedding": vector.tolist()}
                for n, vector in enumerate(vectors)
            ],
        )
        service.embeddings.embed = lambda texts, **kw: [[1.0] + [0.0] * 511 for _ in texts]
        durations = []
        for _ in range(4):
            start = perf_counter()
            assert not service.search_knowledge("不存在的查询词")
            durations.append((perf_counter() - start) * 1000)
        print(size, f"cold {durations[0]:.1f} ms, warm median {median(durations[1:]):.1f} ms")


if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        instance = DouyinWikiService(
            AppConfig(
                vault_path=Path(tmp) / "vault",
                embeddings=EmbeddingSettings(provider="hash", fallback_dimensions=512),
            )
        )
        instance.initialize(initialize_git=False)
        benchmark(instance)

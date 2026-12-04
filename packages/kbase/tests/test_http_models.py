from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import pytest
from corelib.errors import ConfigError, DependencyError
from kbase.config import EmbeddingsConfig, RerankConfig, load_kbase_config
from kbase.embeddings.http import HttpEmbedder
from kbase.retrieval.factory import build_embedder, build_reranker
from kbase.retrieval.rerank import HttpReranker
from pydantic import ValidationError as PydanticValidationError


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path.endswith("/embeddings"):
            answer: Any = {
                "data": [
                    {"index": i, "embedding": [3.0, 4.0]}
                    for i in reversed(range(len(body["input"])))
                ]
            }
        else:
            scores = [0.1, 0.9]
            answer = {
                "results": [
                    {"index": i, "relevance_score": s}
                    for i, s in enumerate(scores[: len(body["documents"])])
                ]
            }
        payload = json.dumps(answer).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *_: Any) -> None:
        pass


@pytest.fixture
def base_url() -> Iterator[str]:
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}/v1"
    server.shutdown()


def _embedder(base_url: str, dim: int = 2, batch_size: int = 2) -> HttpEmbedder:
    return HttpEmbedder(
        base_url=base_url,
        model_name="m",
        model_version="1",
        dim=dim,
        normalize=True,
        batch_size=batch_size,
        timeout_s=5,
    )


def test_embeds_in_batches_and_normalizes(base_url: str) -> None:
    vectors = _embedder(base_url).embed_documents(["a", "b", "c"])

    assert len(vectors) == 3
    assert list(vectors[0]) == pytest.approx([0.6, 0.8])


def test_a_dimension_mismatch_is_an_error(base_url: str) -> None:
    with pytest.raises(DependencyError, match="dimensions"):
        _embedder(base_url, dim=3).embed_query("a")


def test_truncation_keeps_the_leading_dimensions_and_renormalizes(base_url: str) -> None:
    embedder = HttpEmbedder(
        base_url=base_url, model_name="m", model_version="1", dim=1, normalize=True,
        batch_size=2, timeout_s=5, truncate_dim=True,
    )  # fmt: skip
    assert list(embedder.embed_query("a")) == pytest.approx([1.0])


def test_inputs_are_capped_in_characters(base_url: str) -> None:
    seen: list[str] = []
    original = _Handler.do_POST

    def recording(self: _Handler) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        seen.extend(body["input"])
        self.rfile = __import__("io").BytesIO(json.dumps(body).encode())
        self.headers.replace_header("Content-Length", str(len(json.dumps(body).encode())))
        original(self)

    _Handler.do_POST = recording  # type: ignore[method-assign]
    try:
        embedder = HttpEmbedder(
            base_url=base_url, model_name="m", model_version="1", dim=2, normalize=True,
            batch_size=2, timeout_s=5, max_input_chars=5,
        )  # fmt: skip
        embedder.embed_documents(["abcdefghij", "xy"])
    finally:
        _Handler.do_POST = original  # type: ignore[method-assign]
    assert seen == ["abcde", "xy"]


def test_an_unreachable_server_is_a_dependency_error() -> None:
    with pytest.raises(DependencyError):
        _embedder("http://127.0.0.1:1/v1").embed_query("a")


def test_factory_picks_the_configured_embedder() -> None:
    config = EmbeddingsConfig(
        provider="http",
        base_url="http://x",
        model_name="bge-m3",
        model_version="1",
        dim=8,
        batch_size=1,
        normalize=True,
    )

    assert isinstance(build_embedder(config), HttpEmbedder)
    with pytest.raises(ConfigError):
        build_embedder(config.model_copy(update={"base_url": None}))


def test_the_test_embedder_cannot_be_configured() -> None:
    # The hashing embedder once filled the real base from a shell that missed the
    # production file: vectors that mean nothing, invisible to vector search.
    with pytest.raises(PydanticValidationError):
        EmbeddingsConfig.model_validate(
            {
                "provider": "local",
                "model_name": "hashing-bow",
                "model_version": "1",
                "dim": 8,
                "batch_size": 1,
                "normalize": True,
            }
        )
    with pytest.raises(PydanticValidationError):
        RerankConfig.model_validate(
            {"provider": "lexical", "model_name": "m", "top_k": 8, "candidates": 50}
        )


def test_the_production_configuration_uses_the_model_servers() -> None:
    config = load_kbase_config()
    assert config.embeddings.provider == "http" and config.embeddings.model_name == "bge-m3"
    assert config.retrieval.rerank.provider == "http"
    assert config.chunking.strategy == "section"


def test_factory_picks_the_configured_reranker() -> None:
    config = RerankConfig(provider="none", model_name="m", top_k=8, candidates=50)

    assert build_reranker(config) is None
    assert isinstance(
        build_reranker(config.model_copy(update={"provider": "http", "base_url": "http://x"})),
        HttpReranker,
    )

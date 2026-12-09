"""Local unit tests for Cloudflare Vectorize quota and adapter behavior."""

import json
import os
import sys
import unittest
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

os.environ.setdefault("MY_QQ_ID", "1")
os.environ.setdefault("BOT_QQ_ID", "2")
os.environ.setdefault("MEM0_TELEMETRY", "false")

from src.qqbot.core.cloudflare_vector_store import (
    DIMENSIONS,
    CloudflareIndexClient,
    CloudflareVectorizeError,
    CloudflareVectorStore,
    FreeTierLimitReached,
)

from src.qqbot.core.function_long_turn_memory import LocalDictStore


class FakeResponse:
    status_code = 200
    text = ""

    def __init__(self, result):
        self.result = result

    def json(self):
        return {"success": True, "result": self.result}


class ErrorResponse:
    def __init__(self, status_code, message):
        self.status_code = status_code
        self.message = message

    def json(self):
        return {"success": False, "errors": [{"message": self.message}]}


class FakeSession:
    def __init__(self):
        self.headers = {}
        self.requests = []
        self.vectors = {}
        self.error = None

    def request(self, method, url, timeout, **kwargs):
        self.requests.append((method, url, kwargs))
        if self.error is not None:
            return self.error
        operation = url.rsplit("/", 1)[-1]

        if operation == "upsert":
            data = kwargs["files"]["vectors"][1].decode("utf-8")
            for line in data.splitlines():
                vector = json.loads(line)
                self.vectors[vector["id"]] = vector
            return FakeResponse({"mutationId": "mock"})
        if operation == "query":
            body = kwargs["json"]
            self.last_query = body
            matches = []
            for vector in self.vectors.values():
                if all(vector["metadata"].get(key) == value for key, value in body["filter"].items()):
                    matches.append({
                        "id": vector["id"],
                        "score": 0.9,
                        "metadata": vector["metadata"],
                    })
            return FakeResponse({"matches": matches[:body["topK"]]})
        if operation == "get_by_ids":
            return FakeResponse([self.vectors[item] for item in kwargs["json"]["ids"] if item in self.vectors])
        if operation == "delete_by_ids":
            for vector_id in kwargs["json"]["ids"]:
                self.vectors.pop(vector_id, None)
            return FakeResponse({"mutationId": "mock"})
        if operation == "list":
            ids = list(self.vectors)[:kwargs["params"]["count"]]
            return FakeResponse({"vectors": [{"id": item} for item in ids]})
        raise AssertionError(f"Unexpected API operation: {method} {url}")


class CloudflareVectorStoreTests(unittest.TestCase):
    def setUp(self):
        self.session = FakeSession()
        self.client = CloudflareIndexClient(
            account_id="account",
            api_token="test-token",
            index_name="test-index",
            session=self.session,
        )
        self.store = CloudflareVectorStore(self.client, "qq_memory")

    def test_persists_vectors_and_applies_user_filter(self):
        self.store.insert(
            vectors=[[1.0] * DIMENSIONS, [0.5] * DIMENSIONS],
            ids=["memory-1", "memory-2"],
            payloads=[
                {"data": "hello", "user_id": "alice"},
                {"data": "secret", "user_id": "bob"},
            ],
        )

        rows = self.store.search("hello", [1.0] * DIMENSIONS, top_k=3, filters={"user_id": "alice"})

        self.assertEqual([row.id for row in rows], ["memory-1"])
        self.assertEqual(self.session.last_query["filter"], {
            "record_type": "memory",
            "user_id": "alice",
        })

    def test_quota_error_stops_reads_and_writes_even_when_mem0_wraps_it(self):
        self.session.error = ErrorResponse(429, "Query quota exceeded")
        with patch("src.qqbot.core.function_long_turn_memory.config.ENABLE_LONG_TERM_MEMORY", True):
            memory_pool = LocalDictStore()

        class FakeMemory:
            vector_store = self.store

            def add(memory, messages, user_id):
                try:
                    memory.vector_store.insert(
                        [[1.0] * DIMENSIONS], [{"user_id": user_id}], ["memory-1"],
                    )
                except FreeTierLimitReached as error:
                    raise RuntimeError("Mem0 write failed") from error

        memory_pool.m = FakeMemory()
        memory_pool.add_turn("alice", "hello", "hi")

        self.assertFalse(memory_pool.enabled)
        self.assertEqual(memory_pool.get("alice", "hello"), {})
        memory_pool.add_turn("alice", "hello", "hi")
        self.assertEqual(len(self.session.requests), 1)

    def test_transient_rate_limit_does_not_disable_memory(self):
        self.session.error = ErrorResponse(429, "Too many requests")
        with self.assertRaises(CloudflareVectorizeError):
            self.store.search("hello", [1.0] * DIMENSIONS, filters={"user_id": "alice"})
        self.assertFalse(self.client.quota_exhausted)

    def test_rejects_wrong_embedding_dimensions(self):
        with self.assertRaises(ValueError):
            self.store.insert(vectors=[[1.0] * (DIMENSIONS - 1)], ids=["bad"], payloads=[{}])


if __name__ == "__main__":
    unittest.main()

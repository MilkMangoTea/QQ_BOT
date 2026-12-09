"""Cloudflare Vectorize adapter for Mem0's vector-store interface."""

import json
import logging
from typing import Any, Dict, List, Optional

import requests
from langchain_community.vectorstores import VectorStore
from mem0.vector_stores.base import VectorStoreBase
from pydantic import BaseModel, Field


DIMENSIONS = 1536
MAX_UPSERT_BATCH_SIZE = 500
logger = logging.getLogger(__name__)


class CloudflareVectorizeError(RuntimeError):
    """Raised when the Vectorize API rejects or cannot process a request."""


class FreeTierLimitReached(CloudflareVectorizeError):
    """Raised after disabling long-term memory to stay within free limits."""


class VectorResult(BaseModel):
    id: str
    score: Optional[float] = None
    payload: Dict[str, Any] = Field(default_factory=dict)


class CloudflareIndexClient(VectorStore):
    """Small REST client that satisfies Mem0's LangChain config type."""

    def __init__(
        self,
        account_id: str,
        api_token: str,
        index_name: str,
        session: Optional[requests.Session] = None,
        dimensions: int = DIMENSIONS,
    ):
        self.session = session or requests.Session()
        self.quota_exhausted = False
        self.dimensions = dimensions
        self.session.headers.update({"Authorization": f"Bearer {api_token}"})
        self.base_url = (
            "https://api.cloudflare.com/client/v4/accounts/"
            f"{account_id}/vectorize/v2/indexes/{index_name}"
        )

    def __deepcopy__(self, memo):
        return self

    def _request(self, method: str, operation: str, **kwargs):
        if self.quota_exhausted:
            raise FreeTierLimitReached("Cloudflare Vectorize quota exhausted")

        response = self.session.request(
            method,
            f"{self.base_url}/{operation}",
            timeout=10,
            **kwargs,
        )
        try:
            data = response.json()
        except ValueError:
            data = {}

        if not 200 <= response.status_code < 300 or data.get("success") is False:
            errors = data.get("errors") or []
            detail = "; ".join(
                item.get("message", "") for item in errors if isinstance(item, dict)
            ) or response.text[:300]
            lowered = detail.lower()
            if response.status_code == 402 or any(
                phrase in lowered for phrase in (
                    "quota exceeded", "quota has been exceeded", "quota exhausted", "quota reached",
                    "free tier limit", "free-tier limit", "free plan limit",
                    "usage limit exceeded", "usage limit reached", "exceeded your quota",
                )
            ):
                self.disable_for_quota()
                raise FreeTierLimitReached("Cloudflare Vectorize quota exhausted")
            raise CloudflareVectorizeError(
                f"Cloudflare Vectorize {operation} failed with HTTP "
                f"{response.status_code}: {detail}"
            )

        return data.get("result", data)

    def disable_for_quota(self):
        if not self.quota_exhausted:
            self.quota_exhausted = True
            logger.warning("Cloudflare 免费额度已用完，长期记忆已停用")

    def upsert(self, vectors: List[Dict[str, Any]]) -> None:
        for start in range(0, len(vectors), MAX_UPSERT_BATCH_SIZE):
            batch = vectors[start:start + MAX_UPSERT_BATCH_SIZE]
            ndjson = "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in batch)
            self._request(
                "POST",
                "upsert",
                files={"vectors": ("vectors.ndjson", ndjson.encode("utf-8"), "application/x-ndjson")},
            )

    def query(self, vector: List[float], top_k: int, filters: Dict[str, Any]) -> List[Dict[str, Any]]:
        if len(vector) != self.dimensions:
            raise ValueError(f"Expected a {self.dimensions}-dimensional embedding, received {len(vector)}")
        result = self._request(
            "POST",
            "query",
            json={
                "vector": vector,
                "topK": min(top_k, 50),
                "filter": filters,
                "returnMetadata": "all",
            },
        )
        return result.get("matches", []) if isinstance(result, dict) else []

    def get_by_ids(self, ids: List[str]) -> List[Dict[str, Any]]:
        if not ids:
            return []
        result = self._request("POST", "get_by_ids", json={"ids": ids})
        if isinstance(result, dict):
            result = result.get("vectors", result.get("matches", []))
        return result or []

    def list_id_batches(self):
        params = {"count": 100}
        while True:
            result = self._request("GET", "list", params=params)
            yield [item["id"] for item in result["vectors"]]
            cursor = result.get("nextCursor")
            if not cursor:
                return
            params["cursor"] = cursor

    def delete(self, ids: List[str]) -> None:
        if ids:
            self._request("POST", "delete_by_ids", json={"ids": ids})

    def similarity_search(self, query: str, k: int = 4, **kwargs):
        raise NotImplementedError("Mem0 passes precomputed vectors to Cloudflare Vectorize")

    @classmethod
    def from_texts(cls, texts, embedding, metadatas=None, *, ids=None, **kwargs):
        raise NotImplementedError("Mem0 passes precomputed vectors to Cloudflare Vectorize")


class CloudflareVectorStore(VectorStoreBase):
    """Mem0 vector-store adapter using one Vectorize index for both collections."""

    def __init__(self, client: CloudflareIndexClient, collection_name: str = "mem0"):
        self.client = client
        self.collection_name = collection_name
        self.embedding_model_dims = client.dimensions
        self.record_type = "entity" if collection_name.endswith("_entities") else "memory"

    def _filter(self, filters: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        result = {"record_type": self.record_type}
        for key, value in (filters or {}).items():
            if key.startswith("$"):
                raise ValueError("Cloudflare Vectorize adapter requires simple metadata filters")
            if isinstance(value, dict):
                operators = {
                    "eq": "$eq", "ne": "$ne", "gt": "$gt", "gte": "$gte",
                    "lt": "$lt", "lte": "$lte", "in": "$in", "nin": "$nin",
                }
                if len(value) != 1 or next(iter(value)) not in operators:
                    raise ValueError(f"Unsupported Cloudflare Vectorize filter for {key}")
                operator, operand = next(iter(value.items()))
                result[key] = {operators[operator]: operand}
            else:
                result[key] = value
        return result

    @staticmethod
    def _payload(document: Dict[str, Any]) -> Dict[str, Any]:
        payload = document.get("metadata") or {}
        return payload if isinstance(payload, dict) else {}

    def create_col(self, name, vector_size, distance):
        if vector_size != self.embedding_model_dims:
            raise ValueError(f"Cloudflare Vectorize index requires {self.embedding_model_dims} dimensions")
        self.collection_name = name
        self.record_type = "entity" if name.endswith("_entities") else "memory"
        return self

    def insert(self, vectors, payloads=None, ids=None):
        if not ids or len(ids) != len(vectors):
            raise ValueError("Cloudflare Vectorize requires one ID per vector")
        payloads = payloads or [{} for _ in vectors]
        if len(payloads) != len(vectors):
            raise ValueError("Cloudflare Vectorize requires one metadata payload per vector")
        records = []
        for vector_id, vector, payload in zip(ids, vectors, payloads):
            if len(vector) != self.embedding_model_dims:
                raise ValueError(
                    f"Expected a {self.embedding_model_dims}-dimensional embedding, received {len(vector)}"
                )
            metadata = dict(payload or {})
            metadata["record_type"] = self.record_type
            records.append({"id": str(vector_id), "values": vector, "metadata": metadata})
        self.client.upsert(records)

    def search(self, query, vectors, top_k=5, filters=None):
        matches = self.client.query(vectors, top_k, self._filter(filters))
        user_id = (filters or {}).get("user_id")
        return [
            VectorResult(
                id=str(match["id"]),
                score=float(match.get("score", 0.0)),
                payload=self._payload(match),
            )
            for match in matches
            if self._payload(match).get("record_type") == self.record_type
            and (user_id is None or self._payload(match).get("user_id") == user_id)
        ]

    def delete(self, vector_id):
        self.client.delete([str(vector_id)])

    def update(self, vector_id, vector=None, payload=None):
        existing = self.get(vector_id)
        if existing is None:
            return
        if vector is None:
            full = self.client.get_by_ids([str(vector_id)])
            vector = full[0].get("values") if full else None
        if vector is None:
            raise CloudflareVectorizeError(f"Vector {vector_id} has no stored values")
        merged_payload = dict(existing.payload or {})
        if payload:
            merged_payload.update(payload)
        self.insert([vector], [merged_payload], [str(vector_id)])

    def get(self, vector_id):
        rows = self.client.get_by_ids([str(vector_id)])
        if not rows:
            return None
        row = rows[0]
        payload = self._payload(row)
        if payload.get("record_type") != self.record_type:
            return None
        return VectorResult(id=str(row.get("id", vector_id)), score=None, payload=payload)

    def list_cols(self):
        return [self.collection_name]

    def delete_col(self):
        for ids in self.client.list_id_batches():
            self.client.delete([
                row["id"] for row in self.client.get_by_ids(ids)
                if self._payload(row).get("record_type") == self.record_type
            ])

    def col_info(self):
        return {"name": self.collection_name, "dimensions": self.embedding_model_dims}

    def list(self, filters=None, top_k=None):
        count = top_k or 100
        # Mem0's entity deduplication calls this before its semantic entity
        # search. That semantic search is authoritative and avoids fetching
        # every vector's metadata over REST on each background memory write.
        if self.record_type == "entity":
            return [[]]
        rows = []
        for ids in self.client.list_id_batches():
            for row in self.client.get_by_ids(ids):
                payload = self._payload(row)
                if payload.get("record_type") != self.record_type:
                    continue
                if any(payload.get(key) != value for key, value in (filters or {}).items()):
                    continue
                rows.append(VectorResult(id=str(row.get("id", "")), payload=payload))
                if len(rows) >= count:
                    return [rows]
        return [rows]

    def reset(self):
        self.delete_col()

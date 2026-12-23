"""Optional Elasticsearch BM25 index for permission-scoped RAG retrieval."""

from __future__ import annotations

import logging
import os
import json
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


class ElasticsearchRetrievalService:
    def __init__(self, url: Optional[str] = None, index_name: Optional[str] = None, client=None):
        self.url = url if url is not None else os.getenv("ELASTICSEARCH_URL", "")
        self.index_name = index_name or os.getenv("ELASTICSEARCH_CHUNK_INDEX", "knowledge_chunks")
        self.vector_enabled = os.getenv("ELASTICSEARCH_VECTOR_ENABLED", "false").lower() == "true"
        self.vector_dim = int(os.getenv("ELASTICSEARCH_VECTOR_DIM", "1024"))
        self._client = client
        self._ready = False

    @property
    def enabled(self) -> bool:
        return bool(self.url or self._client)

    def _get_client(self):
        if not self.enabled:
            return None
        if self._client is not None:
            return self._client
        try:
            from elasticsearch import Elasticsearch
            self._client = Elasticsearch(self.url, request_timeout=5)
            return self._client
        except Exception as exc:
            logger.warning("Elasticsearch client unavailable: %s", exc)
            return None

    def ensure_index(self) -> bool:
        client = self._get_client()
        if not client:
            return False
        if self._ready:
            return True
        try:
            exists = client.indices.exists(index=self.index_name)
            if not exists:
                client.indices.create(index=self.index_name, mappings={"properties": {
                    "chunk_id": {"type": "keyword"}, "document_id": {"type": "keyword"},
                    "tenant_id": {"type": "keyword"}, "visibility": {"type": "keyword"},
                    "owner_id": {"type": "keyword"}, "allowed_user_ids": {"type": "keyword"},
                    "allowed_role_ids": {"type": "keyword"}, "allowed_group_ids": {"type": "keyword"},
                    "content": {"type": "text"}, "search_text": {"type": "text"},
                    **({"embedding": {"type": "dense_vector", "dims": self.vector_dim, "index": True, "similarity": "cosine"}} if self.vector_enabled else {}),
                }})
            elif self.vector_enabled and hasattr(client.indices, "put_mapping"):
                client.indices.put_mapping(
                    index=self.index_name,
                    properties={"embedding": {"type": "dense_vector", "dims": self.vector_dim, "index": True, "similarity": "cosine"}},
                )
            self._ready = True
            return True
        except Exception as exc:
            logger.warning("Elasticsearch index unavailable: %s", exc)
            return False

    def upsert_chunks(self, chunks: List[Dict[str, Any]]) -> None:
        if not chunks or not self.ensure_index():
            return
        client = self._get_client()
        try:
            operations = []
            for chunk in chunks:
                chunk_id = str(chunk.get("id") or chunk.get("chunk_id") or "")
                if not chunk_id:
                    continue
                document = {
                    "chunk_id": chunk_id, "document_id": str(chunk.get("document_id", "")),
                    "tenant_id": str(chunk.get("tenant_id", "default")), "visibility": str(chunk.get("visibility", "tenant")),
                    "owner_id": str(chunk.get("owner_id", "")),
                    "allowed_user_ids": self._list_metadata(chunk.get("allowed_user_ids")),
                    "allowed_role_ids": self._list_metadata(chunk.get("allowed_role_ids")),
                    "allowed_group_ids": self._list_metadata(chunk.get("allowed_group_ids")),
                    "content": chunk.get("content", ""), "search_text": chunk.get("search_text") or chunk.get("content", ""),
                }
                embedding = self._embedding(chunk.get("embedding"))
                if self.vector_enabled and embedding and len(embedding) == self.vector_dim:
                    document["embedding"] = embedding
                operations.extend([{"index": {"_index": self.index_name, "_id": chunk_id}}, {
                    **document,
                }])
            if operations:
                client.bulk(operations=operations, refresh=False)
        except Exception as exc:
            logger.warning("Elasticsearch chunk indexing failed: %s", exc)

    @staticmethod
    def _list_metadata(value: Any) -> List[str]:
        if isinstance(value, list):
            return [str(item) for item in value]
        if isinstance(value, str):
            try:
                import json
                parsed = json.loads(value)
                return [str(item) for item in parsed] if isinstance(parsed, list) else []
            except ValueError:
                return [item.strip() for item in value.split(",") if item.strip()]
        return []

    @staticmethod
    def _embedding(value: Any) -> List[float]:
        try:
            raw = json.loads(value) if isinstance(value, str) else value
            return [float(item) for item in raw] if isinstance(raw, list) else []
        except (TypeError, ValueError, json.JSONDecodeError):
            return []

    @staticmethod
    def build_acl_filter(principal: Optional[Dict[str, Any]] = None, allowed_document_ids: Optional[List[str]] = None) -> Dict[str, Any]:
        """Build native Elasticsearch bool filter for tenant + ACL + optional document_id scoping."""
        filters: List[Dict[str, Any]] = []
        if allowed_document_ids:
            filters.append({"terms": {"document_id": sorted({str(d) for d in allowed_document_ids if d})}})
        if principal:
            tenant_id = str(principal.get("tenant_id") or "default")
            user_id = str(principal.get("user_id") or "anonymous")
            role_ids = [str(r) for r in (principal.get("role_ids") or []) if r]
            group_ids = [str(g) for g in (principal.get("group_ids") or []) if g]
            filters.append({"term": {"tenant_id": tenant_id}})
            should: List[Dict[str, Any]] = [
                {"terms": {"visibility": ["tenant", "public"]}},
                {"term": {"owner_id": user_id}},
                {"bool": {"must": [{"term": {"visibility": "restricted"}}, {"term": {"allowed_user_ids": user_id}}]}},
            ]
            if role_ids:
                should.append({"bool": {"must": [{"term": {"visibility": "restricted"}}, {"terms": {"allowed_role_ids": role_ids}}]}})
            if group_ids:
                should.append({"bool": {"must": [{"term": {"visibility": "restricted"}}, {"terms": {"allowed_group_ids": group_ids}}]}})
            filters.append({"bool": {"should": should, "minimum_should_match": 1}})
        return {"bool": {"filter": filters}}

    def rank_chunks(self, query: str, chunks: List[Dict[str, Any]], top_k: int, principal: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        if not chunks or not self.ensure_index():
            return []
        allowed_document_ids = list({str(chunk.get("document_id", "")) for chunk in chunks if chunk.get("document_id")})
        if not allowed_document_ids:
            return []
        try:
            acl_filter = self.build_acl_filter(principal=principal, allowed_document_ids=allowed_document_ids)
            response = self._get_client().search(index=self.index_name, size=top_k, query={"bool": {
                "must": [{"multi_match": {"query": query, "fields": ["search_text^2", "content"]}}],
                "filter": acl_filter["bool"]["filter"],
            }})
            by_id = {str(chunk.get("id") or chunk.get("chunk_id")): dict(chunk) for chunk in chunks}
            results = []
            for hit in response.get("hits", {}).get("hits", []):
                item = by_id.get(str(hit.get("_id")))
                if item:
                    item["_bm25_score"] = float(hit.get("_score") or 0.0)
                    item["_retrieval_source"] = "elasticsearch_bm25"
                    results.append(item)
            return results
        except Exception as exc:
            logger.warning("Elasticsearch search failed: %s", exc)
            return []

    def rank_vector_chunks(self, query: str, chunks: List[Dict[str, Any]], embedding_service, top_k: int, principal: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        """Run KNN within the document IDs and ACL scope allowed by the prior ACL query."""
        if not self.vector_enabled or not chunks or not self.ensure_index():
            return []
        allowed_document_ids = sorted({str(chunk.get("document_id", "")) for chunk in chunks if chunk.get("document_id")})
        if not allowed_document_ids:
            return []
        try:
            query_vector = embedding_service.embed_texts([query])[0]
            if len(query_vector) != self.vector_dim:
                logger.warning("Elasticsearch vector search skipped: expected dim=%s, got dim=%s", self.vector_dim, len(query_vector))
                return []
            knn_filter = (
                self.build_acl_filter(principal=principal, allowed_document_ids=allowed_document_ids)
                if principal
                else {"terms": {"document_id": allowed_document_ids}}
            )
            response = self._get_client().search(
                index=self.index_name,
                size=top_k,
                knn={
                    "field": "embedding", "query_vector": query_vector, "k": top_k,
                    "num_candidates": max(100, top_k * 3),
                    "filter": knn_filter,
                },
            )
            by_id = {str(chunk.get("id") or chunk.get("chunk_id")): dict(chunk) for chunk in chunks}
            results = []
            for hit in response.get("hits", {}).get("hits", []):
                item = by_id.get(str(hit.get("_id")))
                if item:
                    item["relevance_score"] = float(hit.get("_score") or 0.0)
                    item["_vector_score"] = item["relevance_score"]
                    item["_retrieval_source"] = "elasticsearch_vector"
                    results.append(item)
            return results
        except Exception as exc:
            logger.warning("Elasticsearch vector search failed: %s", exc)
            return []

    def delete_document(self, document_id: str) -> bool:
        """Remove all chunk records for a source document from Elasticsearch."""
        if not document_id or not self.ensure_index():
            return False
        try:
            self._get_client().delete_by_query(
                index=self.index_name,
                query={"term": {"document_id": str(document_id)}},
                refresh=False,
                conflicts="proceed",
            )
            return True
        except Exception as exc:
            logger.warning("Elasticsearch document index deletion failed: %s", exc)
            return False


_service: Optional[ElasticsearchRetrievalService] = None


def get_elasticsearch_retrieval_service() -> ElasticsearchRetrievalService:
    global _service
    if _service is None:
        _service = ElasticsearchRetrievalService()
    return _service

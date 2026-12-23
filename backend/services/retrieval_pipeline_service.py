"""Permission-aware Hybrid RAG retrieval, answer generation and auditing."""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from services.cross_encoder_rerank_service import get_cross_encoder_rerank_service
from services.document_embedding_service import DocumentEmbeddingService, get_document_embedding_service
from services.document_hybrid_retrieval_service import get_document_hybrid_retrieval_service
from services.document_vector_store_service import get_document_vector_store_service
from services.elasticsearch_retrieval_service import get_elasticsearch_retrieval_service


class RetrievalPipelineService:
    def __init__(self):
        self._cache_lock = threading.Lock()
        self._local_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        self._tenant_versions: Dict[str, int] = {}

    def invalidate_cache(self, tenant_id: str = "default") -> None:
        """Bump tenant retrieval cache version so updated documents are immediately visible."""
        tid = tenant_id or "default"
        with self._cache_lock:
            self._tenant_versions[tid] = self._tenant_versions.get(tid, 0) + 1
            self._local_cache.clear()
        try:
            from services.redis_client import get_redis_client
            client = get_redis_client()
            if client is not None:
                client.incr(f"vb:kb:ver:{tid}")
        except Exception:
            pass

    def _cache_ttl(self) -> int:
        try:
            return max(0, int(os.getenv("KB_QUERY_CACHE_TTL_SECONDS", "0")))
        except ValueError:
            return 0

    def _cache_key(self, query: str, principal: Dict[str, Any], top_k: int, options: Dict[str, Any]) -> str:
        tenant_id = str(principal.get("tenant_id") or "default")
        ver = self._tenant_versions.get(tenant_id, 0)
        try:
            from services.redis_client import get_redis_client
            client = get_redis_client()
            if client is not None:
                raw_ver = client.get(f"vb:kb:ver:{tenant_id}")
                if raw_ver is not None:
                    ver = int(raw_ver)
        except Exception:
            pass
        payload = {
            "v": ver,
            "tenant_id": tenant_id,
            "user_id": str(principal.get("user_id") or "anonymous"),
            "role_ids": sorted(str(r) for r in (principal.get("role_ids") or [])),
            "group_ids": sorted(str(g) for g in (principal.get("group_ids") or [])),
            "query": query,
            "top_k": top_k,
            "options": options,
        }
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:24]
        return f"vb:kb:q:{tenant_id}:{digest}"

    def _cache_get(self, key: str) -> Optional[Dict[str, Any]]:
        try:
            from services.redis_client import get_redis_client
            client = get_redis_client()
            if client is not None:
                raw = client.get(key)
                if raw:
                    data = json.loads(raw)
                    data["cache_hit"] = True
                    return data
        except Exception:
            pass
        now = time.time()
        with self._cache_lock:
            entry = self._local_cache.get(key)
            if entry and entry[0] > now:
                data = json.loads(json.dumps(entry[1], ensure_ascii=False))
                data["cache_hit"] = True
                return data
            if entry:
                self._local_cache.pop(key, None)
        return None

    def _cache_set(self, key: str, value: Dict[str, Any], ttl: int) -> None:
        if ttl <= 0:
            return
        try:
            from services.redis_client import get_redis_client
            client = get_redis_client()
            if client is not None:
                client.setex(key, ttl, json.dumps(value, ensure_ascii=False))
                return
        except Exception:
            pass
        with self._cache_lock:
            if len(self._local_cache) >= 256:
                self._local_cache.pop(next(iter(self._local_cache)), None)
            self._local_cache[key] = (time.time() + ttl, json.loads(json.dumps(value, ensure_ascii=False)))

    def retrieve(self, query: str, principal: Dict[str, Any], top_k: int = 6, options: Dict[str, Any] | None = None) -> Dict[str, Any]:
        from services.database_service import get_db_service

        started, options = time.perf_counter(), options or {}
        query = (query or "").strip()
        rewrites = self._rewrites(query, options)
        if not query:
            return self._empty(query, rewrites, 0, started)
        ttl = self._cache_ttl()
        cache_key = self._cache_key(query, principal, top_k, options) if ttl > 0 else ""
        if cache_key:
            cached = self._cache_get(cache_key)
            if cached is not None:
                return cached
        db = get_db_service()
        total_ready_documents = len(db.list_ready_documents_for_retrieval())
        documents = db.list_accessible_documents(
            principal.get("tenant_id", "default"),
            principal.get("user_id", "anonymous"),
            principal.get("role_ids", []),
            principal.get("group_ids", []),
        )
        if not documents:
            response = self._empty(query, rewrites, 0, started)
            self._audit(db, principal, response)
            return response

        timings: Dict[str, int] = {}
        embedding, store, hybrid, elasticsearch = get_document_embedding_service(), get_document_vector_store_service(), get_document_hybrid_retrieval_service(), get_elasticsearch_retrieval_service()
        document_top_k = max(top_k * 3, int(os.getenv("DOCUMENT_RETRIEVAL_TOP_K", "6")))
        stage_started = time.perf_counter()
        document_hits = self._merge_rewrites(rewrites, lambda q: store.query_documents(q, documents, embedding, document_top_k) or embedding.rank_documents(q, documents, document_top_k), document_top_k)
        timings['document_recall_ms'] = round((time.perf_counter() - stage_started) * 1000)
        document_ids = [item["id"] for item in document_hits if item.get("id")] or [item["id"] for item in documents]
        chunks = [item for item in db.get_chunks_by_documents(document_ids) if item.get("chunk_type") != "parent"]
        images, candidate_k = db.get_images_by_documents(document_ids), max(top_k * 5, int(os.getenv("DOCUMENT_RETRIEVAL_CANDIDATE_K", "30")))
        stages: Dict[str, List[Dict[str, Any]]] = {}
        if chunks:
            stage_started = time.perf_counter()
            stages["bm25"] = self._merge_rewrites(rewrites, lambda q: elasticsearch.rank_chunks(q, chunks, candidate_k, principal=principal) or hybrid.rank_bm25(q, chunks, candidate_k), candidate_k)
            timings['bm25_ms'] = round((time.perf_counter() - stage_started) * 1000)
            stage_started = time.perf_counter()
            stages["vector"] = self._merge_rewrites(rewrites, lambda q: elasticsearch.rank_vector_chunks(q, chunks, embedding, candidate_k, principal=principal) or store.query_chunks(q, chunks, embedding, candidate_k) or embedding.rank_chunks(q, chunks, candidate_k), candidate_k)
            timings['vector_ms'] = round((time.perf_counter() - stage_started) * 1000)
            for item in stages["vector"]:
                item["_vector_score"] = item.get("relevance_score", 0.0)
        stage_started = time.perf_counter()
        image_hits = self._image_recall(rewrites, images, store, candidate_k, options)
        timings['image_vector_ms'] = round((time.perf_counter() - stage_started) * 1000)
        if image_hits:
            stages["image_vector"] = image_hits
        weights = {"bm25": float(options.get("bm25_weight", 1.4)), "vector": float(options.get("vector_weight", 1.0)), "image_vector": float(options.get("image_weight", 1.1))}
        stage_started = time.perf_counter()
        fused = hybrid.reciprocal_rank_fusion(stages, candidate_k, weights) if stages else []
        timings['rrf_ms'] = round((time.perf_counter() - stage_started) * 1000)
        text_candidates = [item for item in fused if item.get("chunk_type") != "image"]
        stage_started = time.perf_counter()
        rerank_enabled = options.get(
            'rerank',
            os.getenv('RAG_RERANK_DEFAULT_ENABLED', 'false').lower() == 'true',
        )
        reranked = get_cross_encoder_rerank_service().rerank(query, text_candidates, top_k) if rerank_enabled else []
        timings['rerank_ms'] = round((time.perf_counter() - stage_started) * 1000)
        ranked = (reranked + [item for item in fused if item.get("chunk_type") == "image"][:max(1, top_k // 3)])[:top_k] if reranked else fused[:top_k]
        for item in ranked:
            item.setdefault("_rerank_score", item.get("_rrf_score", 0.0))
        expanded = self._expand_parents(ranked, db)
        names = {item["id"]: item.get("filename", item["id"]) for item in documents}
        results = [self._public_result(item, names, query) for item in expanded]
        no_answer = not results or max((item["rrf_score"] for item in results), default=0.0) < float(os.getenv("RAG_NO_ANSWER_THRESHOLD", "0.008"))
        stage_started = time.perf_counter()
        generation_enabled = options.get(
            'generate_answer',
            os.getenv('RAG_GENERATION_DEFAULT_ENABLED', 'false').lower() == 'true',
        )
        answer = "NOT_FOUND" if no_answer else self._validate_answer(self._generate_answer(query, results, generation_enabled), results)
        if answer.strip().upper() == 'NOT_FOUND':
            no_answer = True
        timings['answer_generation_ms'] = round((time.perf_counter() - stage_started) * 1000)
        response = {
            "query": query, "rewrites": rewrites, "documents_considered": len(documents), "results": results,
            "answer": answer, "no_answer": no_answer,
            "trace": self._trace(stages, document_hits, results, started, timings, answer, total_ready_documents - len(documents), rerank_enabled, generation_enabled),
        }
        self._audit(db, principal, response)
        if cache_key:
            self._cache_set(cache_key, response, ttl)
        return response

    @staticmethod
    def _merge_rewrites(rewrites, recall, top_k):
        merged = {}
        for rewrite in rewrites:
            for item in recall(rewrite["query"]):
                if item.get("id"):
                    merged.setdefault(str(item["id"]), dict(item))
        return list(merged.values())[:top_k]

    def _image_recall(self, rewrites, images, store, top_k, options):
        enabled = options.get(
            "multimodal",
            os.getenv("RAG_MULTIMODAL_DEFAULT_ENABLED", "false").lower() == "true",
        )
        if not images or not enabled:
            return []
        try:
            from services.document_multimodal_embedding_service import get_document_multimodal_embedding_service
            service = get_document_multimodal_embedding_service()
            if not service.is_available():
                return []
            hits = self._merge_rewrites(rewrites, lambda q: store.query_images(q, images, service, top_k) or service.rank_images(q, images, top_k), top_k)
            results = []
            for image in hits:
                item = dict(image)
                item["chunk_type"] = "image"
                item["content"] = "\n".join(filter(None, [item.get("caption", ""), item.get("ocr_text", "")])) or "[image without text]"
                item["search_text"] = item["content"]
                item["_vector_score"] = item.get("image_relevance_score", 0.0)
                results.append(item)
            return results
        except Exception:
            return []

    def _expand_parents(self, candidates, db):
        output = []
        for candidate in candidates:
            item = dict(candidate)
            if item.get("chunk_type") != "image" and item.get("parent_id"):
                for parent in db.get_chunks_by_document(item["document_id"]):
                    if parent.get("id") == item["parent_id"]:
                        item["parent_content"] = parent.get("content", "")
                        break
            output.append(item)
        return output

    @staticmethod
    def _rewrites(query, options):
        if not query:
            return []
        terms = DocumentEmbeddingService._tokenize(query)
        output = [{"type": "original", "query": query}]
        if options.get("rewrite", os.getenv("RAG_QUERY_REWRITE_ENABLED", "true").lower() == "true"):
            keywords = " ".join(terms[:12]) or query
            output.append({"type": "keywords", "query": keywords})
            synonym_map = {
                "rag": ["retrieval augmented generation", "检索增强生成"],
                "retrieval": ["search", "recall", "检索", "召回"],
                "hybrid": ["bm25", "vector", "混合检索"],
                "permission": ["acl", "rbac", "权限"],
            }
            synonyms = [value for term in terms for value in synonym_map.get(term.lower(), [])]
            expanded = " ".join(dict.fromkeys(terms + synonyms))
            if expanded and expanded != keywords:
                output.append({"type": "synonym_expansion", "query": expanded})
            if options.get("hyde", os.getenv("RAG_HYDE_ENABLED", "false").lower() == "true"):
                output.append({"type": "hyde", "query": f"Answer evidence for: {query}. Key facts, definitions and constraints."})
        return output

    @staticmethod
    def _public_result(item, document_names, query):
        is_image = item.get("chunk_type") == "image"
        terms = set(DocumentEmbeddingService._tokenize(query))
        text_terms = set(DocumentEmbeddingService._tokenize(item.get("search_text") or item.get("content", "")))
        return {
            "citation_chunk_id": None if is_image else item.get("id"), "citation_image_id": item.get("id") if is_image else None,
            "citation_type": "image" if is_image else "text", "document_id": item.get("document_id"),
            "document_name": document_names.get(item.get("document_id"), item.get("document_id")), "chunk_type": item.get("chunk_type"),
            "content": item.get("content", ""), "parent_content": item.get("parent_content", ""), "image_path": item.get("image_path") if is_image else None,
            "page_num": item.get("page_num"), "slide_num": item.get("slide_num"), "bm25_score": item.get("_bm25_score", 0.0),
            "vector_score": item.get("_vector_score", item.get("relevance_score", 0.0)), "rrf_score": item.get("_rrf_score", 0.0),
            "rerank_score": item.get("_rerank_score", item.get("_cross_encoder_score", 0.0)), "retrieval_sources": item.get("_retrieval_sources", []),
            "matched_terms": sorted(terms.intersection(text_terms)),
        }

    @staticmethod
    def _generate_answer(query, citations, generation_enabled=True):
        context = "\n\n".join(f"[{item['citation_chunk_id'] or item['citation_image_id']}] {item['content']}" for item in citations[:4])
        try:
            from services import get_llm_service
            llm = get_llm_service()
            if generation_enabled and llm and llm.is_available():
                answer = llm.chat([{"role": "system", "content": "Answer only from supplied evidence. If insufficient, reply NOT_FOUND. Cite IDs in brackets."}, {"role": "user", "content": f"Question: {query}\n\nEvidence:\n{context}"}], temperature=0.1, caller="knowledge_base_rag", tier="fast")
                if answer:
                    return answer.strip()
        except Exception:
            pass
        return "\n\n".join(item["content"] for item in citations[:3])

    @staticmethod
    def _validate_answer(answer, citations):
        """Ensure generated output has at least one citation from actual evidence."""
        answer = (answer or '').strip()
        citation_ids = [str(item['citation_chunk_id'] or item['citation_image_id']) for item in citations if item.get('citation_chunk_id') or item.get('citation_image_id')]
        if not answer or not citation_ids:
            return 'NOT_FOUND'
        if not any(f'[{citation_id}]' in answer for citation_id in citation_ids):
            return f"{answer}\n\nSources: {' '.join(f'[{citation_id}]' for citation_id in citation_ids[:3])}"
        return answer

    @staticmethod
    def _trace(stages, document_hits, results, started, timings=None, answer='', permission_filtered_documents=0, rerank_enabled=False, generation_enabled=False):
        matched = sum(1 for item in results if item.get('matched_terms'))
        def candidate(item):
            return {
                'id': item.get('id') or item.get('citation_chunk_id') or item.get('citation_image_id'), 'document_id': item.get('document_id'), 'chunk_type': item.get('chunk_type'),
                'bm25_score': item.get('_bm25_score', item.get('bm25_score', 0.0)), 'vector_score': item.get('_vector_score', item.get('vector_score', item.get('relevance_score', 0.0))),
                'rrf_score': item.get('_rrf_score', item.get('rrf_score', 0.0)), 'rerank_score': item.get('_rerank_score', item.get('rerank_score', item.get('_cross_encoder_score', 0.0))),
                'retrieval_sources': item.get('_retrieval_sources', item.get('retrieval_sources', [])),
            }
        return {
            "latency_ms": round((time.perf_counter() - started) * 1000),
            "document_candidates": len(document_hits),
            "stage_counts": {name: len(items) for name, items in stages.items()},
            "stage_latency_ms": timings or {}, "final_count": len(results),
            "rerank_enabled": rerank_enabled,
            "generation_enabled": generation_enabled,
            "permission_filtered_documents": max(0, permission_filtered_documents),
            "stage_candidates": {name: [candidate(item) for item in items[:12]] for name, items in stages.items()},
            "final_context": [candidate(item) for item in results],
            "evidence_hit_rate": round(matched / len(results), 4) if results else 0.0,
            "estimated_input_tokens": sum(max(1, len(item.get('content', '')) // 4) for item in results[:4]),
            "estimated_output_tokens": max(1, len(answer or '') // 4) if answer else 0,
        }

    def _empty(self, query, rewrites, documents_considered, started):
        return {"query": query, "rewrites": rewrites, "documents_considered": documents_considered, "results": [], "answer": "NOT_FOUND", "no_answer": True, "trace": self._trace({}, [], [], started)}

    @staticmethod
    def _audit(db, principal, response):
        db.save_retrieval_audit(principal.get("tenant_id", "default"), principal.get("user_id", "anonymous"), response["query"], len(response["results"]), response["trace"]["latency_ms"], response["no_answer"], response["trace"])


_service = RetrievalPipelineService()


def get_retrieval_pipeline_service() -> RetrievalPipelineService:
    return _service

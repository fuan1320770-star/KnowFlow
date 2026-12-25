"""Permission-aware Hybrid RAG retrieval, answer generation and auditing."""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from services.cross_encoder_rerank_service import get_cross_encoder_rerank_service
from services.document_embedding_service import DocumentEmbeddingService, get_document_embedding_service
from services.document_hybrid_retrieval_service import get_document_hybrid_retrieval_service
from services.document_vector_store_service import get_document_vector_store_service
from services.elasticsearch_retrieval_service import get_elasticsearch_retrieval_service

_ANSWERABILITY_STOPWORDS = frozenset("""a an the is are was were be been being am do does did how what which who whom whose when where why to of in on for with by from and or at as it its this that these those can could should would will shall may might must not no yes any all some there their them they we you your i me my he she his her has have had into about than then so if but also just only very more most such per""".split())
_ANSWERABILITY_INTENT_TERMS = frozenset("""find code implementation table image evidence evidence-backed backed summary section parent context child document documents retrieved topic create using list show describe explain explains about please need want know main""".split())
_ANSWERABILITY_QUALIFIERS = frozenset("""every always never complete official exactly universal entire guarantee guaranteed""".split())
_ANSWERABILITY_ENTITY_SKIP = frozenset("""what how does do is are can could which who whom whose when where why please find create list show tell give explain describe summary using evidence-backed about the a an i we you compare summarize generate write build make use using according based calculate count retrieve search identify determine recommend suggest outline draft produce provide name test verify check read review analyze evaluate interpret convert extract""".split())
_ANSWERABILITY_CJK_STOP = set("的了是在和与及或吗呢啊吧把被给让对向从到为以于之其这那有无不也都就还感觉很更最可能要想请问个些怎么什哪谁几多少我你他她它们")
_ANSWERABILITY_TOKEN_STOP = _ANSWERABILITY_STOPWORDS | _ANSWERABILITY_INTENT_TERMS | _ANSWERABILITY_QUALIFIERS | _ANSWERABILITY_CJK_STOP
_DOC_ID_PATTERN = re.compile(r"doc_[a-z0-9_]+", re.IGNORECASE)
_ENTITY_PATTERN = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:[.\-][A-Za-z0-9]+)*")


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

        answerability_enabled = options.get(
            "answerability",
            os.getenv("RAG_ANSWERABILITY_DEFAULT_ENABLED", "true").lower() == "true",
        )
        try:
            requery_attempts = max(0, int(options.get("answerability_requery_attempts", os.getenv("RAG_ANSWERABILITY_REQUERY_ATTEMPTS", "1"))))
        except (TypeError, ValueError):
            requery_attempts = 1
        documents_by_id = {str(document.get("id")): document for document in documents}

        timings: Dict[str, int] = {}
        stages, document_hits, results, rerank_enabled = self._retrieve_candidates(query, rewrites, options, db, documents, principal, top_k, timings)
        assessment = self._assess_answerability(query, results, documents_by_id) if answerability_enabled else None
        requery_log: List[Dict[str, Any]] = []
        attempts = 0
        while answerability_enabled and assessment is not None and not assessment["answerable"] and attempts < requery_attempts:
            attempts += 1
            requery = self._build_requery(query, assessment)
            if not requery or requery == query:
                break
            stage_started = time.perf_counter()
            stages2, document_hits2, results2, rerank_enabled2 = self._retrieve_candidates(requery, self._rewrites(requery, options), options, db, documents, principal, top_k, timings)
            assessment2 = self._assess_answerability(query, results2, documents_by_id)
            timings["requery_ms"] = timings.get("requery_ms", 0) + round((time.perf_counter() - stage_started) * 1000)
            requery_log.append({
                "attempt": attempts, "query": requery, "answerable": assessment2["answerable"],
                "reasons": assessment2["reasons"], "term_coverage": assessment2["term_coverage"],
            })
            if assessment2["answerable"] or assessment2["term_coverage"] >= assessment["term_coverage"]:
                stages, document_hits, results, rerank_enabled, assessment = stages2, document_hits2, results2, rerank_enabled2, assessment2
            if assessment["answerable"]:
                break

        no_answer = not results or max((item["rrf_score"] for item in results), default=0.0) < float(os.getenv("RAG_NO_ANSWER_THRESHOLD", "0.008"))
        answerability_refused = bool(answerability_enabled and assessment is not None and not assessment["answerable"])
        if answerability_refused:
            no_answer = True
        stage_started = time.perf_counter()
        generation_enabled = options.get(
            'generate_answer',
            os.getenv('RAG_GENERATION_DEFAULT_ENABLED', 'false').lower() == 'true',
        )
        if no_answer:
            answer = "NOT_FOUND"
        else:
            answer = self._validate_answer(self._generate_answer(query, results, generation_enabled), results)
            if answer.strip().upper() == 'NOT_FOUND':
                no_answer = True
        timings['answer_generation_ms'] = round((time.perf_counter() - stage_started) * 1000)
        # Refused evidence must not leak to callers that ignore the no_answer flag (e.g. workflow research).
        output_results = [] if answerability_refused else results
        trace = self._trace(stages, document_hits, output_results, started, timings, answer, total_ready_documents - len(documents), rerank_enabled, generation_enabled)
        if assessment is not None:
            trace["answerability"] = {
                **assessment,
                "enabled": True,
                "refused": answerability_refused,
                "requery_attempts": attempts,
                "requery_log": requery_log,
                "candidate_count": len(results),
                "max_rrf_score": round(max((item["rrf_score"] for item in results), default=0.0), 6),
                "top_candidates": [
                    {"id": item.get("citation_chunk_id") or item.get("citation_image_id"), "rrf_score": item.get("rrf_score", 0.0)}
                    for item in results[:top_k]
                ],
            }
        else:
            trace["answerability"] = {"enabled": False, "refused": False}
        response = {
            "query": query, "rewrites": rewrites, "documents_considered": len(documents), "results": output_results,
            "answer": answer, "no_answer": no_answer, "trace": trace,
        }
        if assessment is not None:
            response["answerability"] = {**assessment, "requery_attempts": attempts, "requery_log": requery_log}
        self._audit(db, principal, response)
        if cache_key:
            self._cache_set(cache_key, response, ttl)
        return response

    def _retrieve_candidates(self, query: str, rewrites: List[Dict[str, Any]], options: Dict[str, Any], db: Any, documents: List[Dict[str, Any]], principal: Dict[str, Any], top_k: int, timings: Dict[str, int]):
        embedding, store, hybrid, elasticsearch = get_document_embedding_service(), get_document_vector_store_service(), get_document_hybrid_retrieval_service(), get_elasticsearch_retrieval_service()
        document_top_k = max(top_k * 3, int(os.getenv("DOCUMENT_RETRIEVAL_TOP_K", "6")))

        def add_timing(key: str, started_at: float) -> None:
            timings[key] = timings.get(key, 0) + round((time.perf_counter() - started_at) * 1000)

        stage_started = time.perf_counter()
        document_hits = self._merge_rewrites(rewrites, lambda q: store.query_documents(q, documents, embedding, document_top_k) or embedding.rank_documents(q, documents, document_top_k), document_top_k)
        add_timing('document_recall_ms', stage_started)
        document_ids = [item["id"] for item in document_hits if item.get("id")] or [item["id"] for item in documents]
        chunks = [item for item in db.get_chunks_by_documents(document_ids) if item.get("chunk_type") != "parent"]
        images, candidate_k = db.get_images_by_documents(document_ids), max(top_k * 5, int(os.getenv("DOCUMENT_RETRIEVAL_CANDIDATE_K", "30")))
        stages: Dict[str, List[Dict[str, Any]]] = {}
        if chunks:
            stage_started = time.perf_counter()
            stages["bm25"] = self._merge_rewrites(rewrites, lambda q: elasticsearch.rank_chunks(q, chunks, candidate_k, principal=principal) or hybrid.rank_bm25(q, chunks, candidate_k), candidate_k)
            add_timing('bm25_ms', stage_started)
            stage_started = time.perf_counter()
            stages["vector"] = self._merge_rewrites(rewrites, lambda q: elasticsearch.rank_vector_chunks(q, chunks, embedding, candidate_k, principal=principal) or store.query_chunks(q, chunks, embedding, candidate_k) or embedding.rank_chunks(q, chunks, candidate_k), candidate_k)
            add_timing('vector_ms', stage_started)
            for item in stages["vector"]:
                item["_vector_score"] = item.get("relevance_score", 0.0)
        stage_started = time.perf_counter()
        image_hits = self._image_recall(rewrites, images, store, candidate_k, options)
        add_timing('image_vector_ms', stage_started)
        if image_hits:
            stages["image_vector"] = image_hits
        weights = {"bm25": float(options.get("bm25_weight", 1.4)), "vector": float(options.get("vector_weight", 1.0)), "image_vector": float(options.get("image_weight", 1.1))}
        stage_started = time.perf_counter()
        fused = hybrid.reciprocal_rank_fusion(stages, candidate_k, weights) if stages else []
        add_timing('rrf_ms', stage_started)
        text_candidates = [item for item in fused if item.get("chunk_type") != "image"]
        stage_started = time.perf_counter()
        rerank_enabled = options.get(
            'rerank',
            os.getenv('RAG_RERANK_DEFAULT_ENABLED', 'false').lower() == 'true',
        )
        reranked = get_cross_encoder_rerank_service().rerank(query, text_candidates, top_k) if rerank_enabled else []
        add_timing('rerank_ms', stage_started)
        ranked = (reranked + [item for item in fused if item.get("chunk_type") == "image"][:max(1, top_k // 3)])[:top_k] if reranked else fused[:top_k]
        for item in ranked:
            item.setdefault("_rerank_score", item.get("_rrf_score", 0.0))
        expanded = self._expand_parents(ranked, db)
        names = {item["id"]: item.get("filename", item["id"]) for item in documents}
        results = [self._public_result(item, names, query) for item in expanded]
        return stages, document_hits, results, rerank_enabled

    @staticmethod
    def _content_terms(query: str) -> List[str]:
        doc_tokens = set()
        for doc_id in _DOC_ID_PATTERN.findall(query or ""):
            doc_tokens.update(part for part in doc_id.lower()[4:].split("_") if part)
        terms: List[str] = []
        for raw in DocumentEmbeddingService._tokenize(query or ""):
            token = raw[:-1] if raw.endswith(".") else raw
            if not token or token in _ANSWERABILITY_TOKEN_STOP or token in doc_tokens or token.startswith("doc_"):
                continue
            terms.append(token)
        return list(dict.fromkeys(terms))

    @staticmethod
    def _named_entities(query: str) -> List[str]:
        entities: List[str] = []
        for match in _ENTITY_PATTERN.findall(query or ""):
            low = match.lower()
            if low in _ANSWERABILITY_ENTITY_SKIP or low.startswith("doc_"):
                continue
            if (match.isupper() and len(match) >= 2) or match[0].isupper() or (re.search(r"[.\-]", match) and re.search(r"\d", match)):
                entities.append(match)
        return list(dict.fromkeys(entities))

    @staticmethod
    def _qualifier_terms(query: str) -> List[str]:
        lowered = (query or "").lower()
        return [word for word in sorted(_ANSWERABILITY_QUALIFIERS) if re.search(r"(?<![a-z0-9_])" + re.escape(word) + r"(?![a-z0-9_])", lowered)]

    @classmethod
    def _assess_answerability(cls, query: str, results: List[Dict[str, Any]], documents_by_id: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, Any]:
        """Decide whether the retrieved evidence covers what the question asks about."""
        documents_by_id = documents_by_id or {}
        parts: List[str] = []
        for item in results or []:
            parts.extend([
                item.get("content") or "", item.get("parent_content") or "",
                item.get("document_name") or "", str(item.get("document_id") or ""),
            ])
            document = documents_by_id.get(str(item.get("document_id") or "")) or {}
            parts.extend([document.get("filename") or "", document.get("summary") or ""])
        evidence = "\n".join(part for part in parts if part)
        evidence_lower = evidence.lower()
        evidence_tokens = set(DocumentEmbeddingService._tokenize(evidence_lower))
        terms = cls._content_terms(query)
        matched = [term for term in terms if term in evidence_tokens]
        missing = [term for term in terms if term not in matched]
        coverage = round(len(matched) / len(terms), 4) if terms else 1.0
        missing_entities = [
            entity for entity in cls._named_entities(query)
            if not re.search(r"(?<![a-z0-9_])" + re.escape(entity.lower()) + r"(?![a-z0-9_])", evidence_lower)
        ]
        missing_qualifiers = [word for word in cls._qualifier_terms(query) if word not in evidence_tokens]
        try:
            min_coverage = float(os.getenv("RAG_ANSWERABILITY_MIN_COVERAGE", "0.5"))
        except ValueError:
            min_coverage = 0.5
        reasons: List[str] = []
        if not results:
            reasons.append("no_results")
        if missing_entities:
            reasons.append("missing_entities")
        if missing_qualifiers:
            reasons.append("missing_qualifiers")
        if terms and coverage < min_coverage:
            reasons.append("low_term_coverage")
        return {
            "answerable": not reasons,
            "reasons": reasons,
            "term_coverage": coverage,
            "min_term_coverage": min_coverage,
            "terms": terms,
            "matched_terms": matched,
            "missing_terms": missing,
            "missing_entities": missing_entities,
            "missing_qualifiers": missing_qualifiers,
        }

    @staticmethod
    def _build_requery(query: str, assessment: Dict[str, Any]) -> str:
        extra = list(assessment.get("missing_entities") or []) + list(assessment.get("missing_terms") or [])
        extra = [term for term in dict.fromkeys(extra) if term]
        if not extra:
            return ""
        return f"{query} {' '.join(extra)}"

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
        if answer.upper() == 'NOT_FOUND':
            return 'NOT_FOUND'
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

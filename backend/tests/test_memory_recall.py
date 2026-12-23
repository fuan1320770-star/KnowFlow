"""
长期记忆召回测试（阶段 G，§2.8 验收 9）：
向量+关键字+RRF 融合、原文回读一致、降级仅关键字、用户隔离、token 窗口、60s 缓存。
"""
import pytest

from services.memory import (
    FACT_STATUS_CANDIDATE,
    InMemoryVectorIndex,
    MemoryRecall,
    MemoryRepository,
    MemorySettings,
    MemoryVectorSync,
    NullVectorIndex,
)
from services.memory.recall import _rank_bm25


@pytest.fixture
def settings():
    return MemorySettings(
        enabled=True, cache_enabled=False, recall_top_k=8,
        vector_top_k=20, keyword_top_k=20, vector_min_similarity=0.15,
    )


@pytest.fixture
def repo(tmp_path, settings):
    r = MemoryRepository(db_path=str(tmp_path / "recall.db"), settings=settings)
    r.ensure_schema()
    return r


class KeywordEmbed:
    """把内容映射到可控二维向量，方便构造「语义相近」与「关键字命中但向量远」的用例。"""

    VECTORS = {
        "用户喜欢用代码示例讲解并发": [1.0, 0.0, 0.0],
        "用户偏好带可运行示例的编程教程": [0.98, 0.2, 0.0],
        "限流算法要讲令牌桶": [0.0, 1.0, 0.0],
        "用户讨厌冗长的开场白": [0.0, 0.0, 1.0],
        "并发": [1.0, 0.0, 0.0],
    }

    @classmethod
    def embed(cls, text):
        if text in cls.VECTORS:
            return cls.VECTORS[text]
        return cls.VECTORS.get("并发", [0.0, 0.0, 0.0])


@pytest.fixture
def index(repo, settings):
    idx = InMemoryVectorIndex(dim=3)
    sync = MemoryVectorSync(repo, index=idx, settings=settings, embed_fn=KeywordEmbed.embed)
    facts = {
        "f_code": ("用户喜欢用代码示例讲解并发", 0.9, "preference"),
        "f_example": ("用户偏好带可运行示例的编程教程", 0.85, "preference"),
        "f_token": ("限流算法要讲令牌桶", 0.8, "topic"),
        "f_verbose": ("用户讨厌冗长的开场白", 0.75, "style"),
    }
    for key, (content, conf, cat) in facts.items():
        repo.add_fact("u1", content, category=cat, confidence=conf, fact_id=key)
    repo.add_fact("u2", "u2 的并发偏好", category="preference", confidence=0.9, fact_id="f_u2")
    repo.add_fact("u1", "候选中的并发事实", category="preference", confidence=0.6,
                  status=FACT_STATUS_CANDIDATE, fact_id="f_cand")
    sync.process_once(limit=50)
    return idx


def _recall(repo, index, settings):
    return MemoryRecall(repo, vector_index=index, settings=settings, embed_fn=KeywordEmbed.embed)


class TestHybridRecall:
    def test_vector_and_keyword_fusion_contains_both(self, repo, index, settings):
        recall = _recall(repo, index, settings)
        # 查询词「并发」：向量命中 f_code/f_example（语义相近），关键字命中 content 含「并发」的 f_code
        facts = recall.recall("u1", "并发")
        ids = [f["id"] for f in facts]
        assert "f_code" in ids  # 双通道命中
        assert "f_example" in ids  # 仅向量（语义相近）
        by_id = {f["id"]: f for f in facts}
        assert set(by_id["f_code"]["_retrieval_sources"]) == {"vector", "keyword"}
        assert by_id["f_example"]["_retrieval_sources"] == ["vector"]
        # 融合后的排序：双通道命中排在最前
        assert ids[0] == "f_code"

    def test_keyword_hit_with_far_vector_still_returned(self, repo, index, settings):
        recall = _recall(repo, index, settings)
        # 「令牌桶」只在 f_token 的 content 中出现：向量相似度低，但关键字命中必须返回
        facts = recall.recall("u1", "令牌桶")
        ids = [f["id"] for f in facts]
        assert "f_token" in ids
        by_id = {f["id"]: f for f in facts}
        assert by_id["f_token"]["_retrieval_sources"] == ["keyword"]

    def test_returned_content_is_authoritative_from_db(self, repo, index, settings):
        recall = _recall(repo, index, settings)
        facts = recall.recall("u1", "并发")
        db_row = repo.get_fact("f_code")
        assert facts[0]["content"] == db_row["content"]
        assert facts[0]["category"] == db_row["category"]
        assert facts[0]["confidence"] == pytest.approx(db_row["confidence"])

    def test_user_isolation(self, repo, index, settings):
        recall = _recall(repo, index, settings)
        u1_ids = {f["id"] for f in recall.recall("u1", "并发")}
        u2_ids = {f["id"] for f in recall.recall("u2", "并发")}
        assert "f_u2" not in u1_ids
        assert u2_ids == {"f_u2"}

    def test_candidates_not_returned(self, repo, index, settings):
        recall = _recall(repo, index, settings)
        ids = [f["id"] for f in recall.recall("u1", "并发")]
        assert "f_cand" not in ids

    def test_degrade_to_keyword_when_vector_unavailable(self, repo, index, settings):
        recall = MemoryRecall(repo, vector_index=NullVectorIndex(), settings=settings)
        facts = recall.recall("u1", "并发")
        ids = [f["id"] for f in facts]
        assert ids == ["f_code"]
        assert facts[0]["_retrieval_sources"] == ["keyword"]

    def test_vector_exception_degrades_to_keyword(self, repo, index, settings):
        _ = index
        class BrokenIndex(InMemoryVectorIndex):
            def query(self, *a, **k):
                raise RuntimeError("chroma crashed")

        recall = MemoryRecall(repo, vector_index=BrokenIndex(), settings=settings)
        facts = recall.recall("u1", "令牌桶")
        assert [f["id"] for f in facts] == ["f_token"]

    def test_top_k_limits(self, repo, index, settings):
        recall = _recall(repo, index, settings)
        assert len(recall.recall("u1", "并发", top_k=1)) == 1
        assert len(recall.recall("u1", "并发", top_k=10)) <= 4

    def test_empty_query_returns_empty(self, repo, index, settings):
        recall = _recall(repo, index, settings)
        assert recall.recall("u1", "   ") == []

    def test_confidence_weighting_orders_equal_rrf(self, repo, index, settings):
        # 两条仅关键字命中的事实，置信度不同 → 高置信排在前面
        recall = _recall(repo, index, settings)
        repo.add_fact("u3", "并发高置信事实", category="preference", confidence=0.95, fact_id="f_high")
        repo.add_fact("u3", "并发低置信事实", category="preference", confidence=0.3, fact_id="f_low")
        facts = recall.recall("u3", "并发")
        ids = [f["id"] for f in facts]
        assert ids.index("f_high") < ids.index("f_low")


class TestWindow:
    def test_build_window_within_token_budget(self, repo, index, settings):
        recall = _recall(repo, index, settings)
        repo.update_profile_field("u1", "writingProfile", "preferredStyle", "深度技术风")
        window = recall.build_window("u1", "并发", max_tokens=60)
        assert window.startswith("<user-memory>") and window.endswith("</user-memory>")
        assert "深度技术风" in window
        from services.memory import estimate_tokens
        assert estimate_tokens(window) <= 60 + 10  # 标签开销

    def test_build_window_with_no_facts_but_profile(self, repo, index, settings):
        recall = _recall(repo, index, settings)
        repo.update_profile_field("u9", "topicHistory", "recentTopics", "Rust")
        window = recall.build_window("u9", "完全无关queryzzz")
        assert "Rust" in window
        assert "关键事实" not in window

    def test_build_window_empty_user(self, repo, index, settings):
        recall = _recall(repo, index, settings)
        assert recall.build_window("nobody", "并发") == ""


class TestBm25:
    def test_rank_bm25_selects_matching_docs(self):
        items = [
            {"id": "a", "_text": "分布式限流 令牌桶 算法"},
            {"id": "b", "_text": "博客写作 大纲 规划"},
            {"id": "c", "_text": "令牌桶 与 漏桶 对比"},
        ]
        ranked = _rank_bm25("令牌桶", items, "_text", 5)
        assert [r["id"] for r in ranked] == ["a", "c"] or [r["id"] for r in ranked] == ["c", "a"]
        assert all("_bm25_score" in r for r in ranked)
        assert ranked[0]["_bm25_rank"] == 1

    def test_rank_bm25_empty_cases(self):
        assert _rank_bm25("", [{"id": "a", "_text": "x"}], "_text", 5) == []
        assert _rank_bm25("q", [], "_text", 5) == []
        assert _rank_bm25("zzz", [{"id": "a", "_text": "abc"}], "_text", 5) == []


class TestRecallCaching:
    def test_same_query_uses_cache_second_time(self, repo, settings):
        fakeredis = pytest.importorskip("fakeredis")
        client = fakeredis.FakeRedis(decode_responses=True)
        idx = InMemoryVectorIndex(dim=3)
        repo.add_fact("u1", "并发事实", confidence=0.9, fact_id="f1")
        MemoryVectorSync(repo, index=idx, settings=settings).process_once()
        calls = {"n": 0}
        orig = idx.query

        def counting(*a, **k):
            calls["n"] += 1
            return orig(*a, **k)

        idx.query = counting  # type: ignore[method-assign]
        cache = MemorySettings(enabled=True, cache_enabled=True, recall_cache_ttl_seconds=60)
        recall = MemoryRecall(repo, vector_index=idx, settings=cache, redis_client=client,
                              embed_fn=lambda t: [1.0, 0.0, 0.0])
        first = recall.recall("u1", "并发")
        second = recall.recall("u1", "并发")
        assert [f["id"] for f in first] == [f["id"] for f in second]
        assert calls["n"] == 1
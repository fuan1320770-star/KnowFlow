"""
长期记忆抽取测试（阶段 G，§2.8 验收 8）：
置信度过滤/去重/合并/冲突覆盖/容量衰减/审计与回滚/解析容错/重复抽取幂等。
"""
import pytest

from services.memory import (
    FACT_STATUS_ACTIVE,
    FACT_STATUS_CANDIDATE,
    FACT_STATUS_DELETED,
    FACT_STATUS_SUPERSEDED,
    MemoryExtractor,
    MemoryRepository,
    MemorySettings,
    build_task_summary,
    parse_fact_candidates,
)
from services.memory.extractor import PROMPT_VERSION, render_extract_prompt


@pytest.fixture
def settings():
    return MemorySettings(enabled=True, cache_enabled=False, min_confidence=0.7, candidate_min_confidence=0.5)


@pytest.fixture
def repo(tmp_path, settings):
    r = MemoryRepository(db_path=str(tmp_path / "extract.db"), settings=settings)
    r.ensure_schema()
    return r


@pytest.fixture
def extractor_factory(repo, settings):
    def _make(llm_output):
        return MemoryExtractor(repo, settings=settings, llm_call=lambda prompt: llm_output, model_name="test-model")
    return _make


TASK_INFO = {
    "topic": "Rust 异步编程",
    "article_type": "tutorial",
    "target_audience": "intermediate",
    "target_length": "medium",
    "review_score": 88,
    "section_titles": ["Future 与 Poll", "Tokio 运行时"],
}


class TestParse:
    def test_parse_plain_json(self):
        raw = '[{"subject":"引用风格","content":"引用要附原文链接","category":"style","confidence":0.85,"evidence":"e"}]'
        cands = parse_fact_candidates(raw)
        assert len(cands) == 1
        assert cands[0]["category"] == "style"
        assert cands[0]["confidence"] == pytest.approx(0.85)

    def test_parse_fenced_json_with_noise(self):
        raw = '好的，结果如下：\n```json\n[{"content":"禁止标题党","category":"constraint","confidence":0.9}]\n```\n'
        cands = parse_fact_candidates(raw)
        assert [c["content"] for c in cands] == ["禁止标题党"]

    def test_parse_invalid_returns_empty(self):
        assert parse_fact_candidates("") == []
        assert parse_fact_candidates("not json at all") == []
        assert parse_fact_candidates('{"single":"object"}') == []
        assert parse_fact_candidates('[{"confidence":0.9}]') == []  # no content
        assert parse_fact_candidates("[1, 2, 'x']") == []

    def test_parse_clamps_and_defaults(self):
        raw = '[{"content":"  x  ","confidence":9,"category":"weird"},{"content":"y","confidence":"abc"}]'
        cands = parse_fact_candidates(raw)
        assert cands[0]["confidence"] == 1.0
        assert cands[0]["category"] == "behavior"
        assert cands[1]["confidence"] == 0.0

    def test_build_summary_and_prompt(self):
        summary = build_task_summary(TASK_INFO)
        assert "Rust 异步编程" in summary
        assert "Future 与 Poll" in summary
        prompt = render_extract_prompt(summary, ["已有事实 A"])
        assert "已有事实 A" in prompt
        assert "JSON 数组" in prompt
        # 模板文件可被 PromptManager 渲染
        rendered = render_extract_prompt(summary)
        assert "Rust 异步编程" in rendered


class TestExtraction:
    def test_high_confidence_becomes_active(self, repo, extractor_factory):
        llm = ('[{"subject":"引用风格","content":"引用必须附原文链接","category":"style",'
               '"confidence":0.85,"evidence":"e"}]')
        ex = extractor_factory(llm)
        result = ex.extract_from_task("t1", "u1", TASK_INFO)
        assert result.candidates == 1 and result.accepted == 1
        facts = repo.list_facts("u1")
        assert len(facts) == 1
        assert facts[0]["status"] == FACT_STATUS_ACTIVE
        assert facts[0]["source_task_id"] == "t1"
        assert facts[0]["evidence"] == "e"

    def test_low_confidence_candidate_and_discard(self, repo, extractor_factory):
        llm = ('[{"subject":"a","content":"中等置信事实","category":"preference","confidence":0.6},'
               '{"subject":"b","content":"太低置信事实","category":"preference","confidence":0.4}]')
        ex = extractor_factory(llm)
        result = ex.extract_from_task("t2", "u1", TASK_INFO)
        assert result.candidates == 2
        assert result.accepted == 1
        assert result.rejected == 1
        active = repo.list_facts("u1", status="active")
        candidate = repo.list_facts("u1", status="candidate")
        assert [f["content"] for f in active] == []
        assert [f["content"] for f in candidate] == ["中等置信事实"]

    def test_duplicate_content_not_inserted_twice(self, repo, extractor_factory):
        llm = '[{"subject":"s","content":"用户偏好深度文章","category":"preference","confidence":0.9}]'
        ex = extractor_factory(llm)
        r1 = ex.extract_from_task("t1", "u1", TASK_INFO)
        r2 = ex.extract_from_task("t1", "u1", TASK_INFO)  # 同一任务重复抽取
        assert r1.accepted == 1
        assert r2.accepted == 0 and r2.rejected == 1
        assert repo.count_active("u1") == 1
        assert len(repo.list_extract_runs(task_id="t1")) == 2

    def test_candidate_upgraded_to_active_when_repeated_with_high_confidence(self, repo, extractor_factory):
        r1 = extractor_factory(
            '[{"subject":"s","content":"用户喜欢短句","category":"style","confidence":0.6}]'
        ).extract_from_task("t1", "u1", TASK_INFO)
        assert r1.accepted == 1
        assert repo.count_active("u1") == 0
        r2 = extractor_factory(
            '[{"subject":"s","content":"用户喜欢短句","category":"style","confidence":0.9}]'
        ).extract_from_task("t2", "u1", TASK_INFO)
        assert r2.accepted == 1
        assert repo.count_active("u1") == 1
        fact = repo.list_facts("u1")[0]
        assert fact["status"] == FACT_STATUS_ACTIVE

    def test_same_subject_similar_content_merges_supersedes(self, repo, settings):
        # 使用自定义 embed，让两段内容相似度 > 0.92
        vectors = {
            "使用正式的技术书面语": [1.0, 0.0, 0.0],
            "使用正式的技术书面语言": [0.99, 0.1, 0.0],
        }
        ex = MemoryExtractor(
            repo, settings=settings,
            llm_call=lambda p: (
                '[{"subject":"语气","content":"使用正式的技术书面语","category":"style","confidence":0.9}]'
            ),
            embed_fn=lambda text: vectors.get(text, [0.0, 0.0, 1.0]),
        )
        ex.extract_from_task("t1", "u1", TASK_INFO)
        old = repo.list_facts("u1")[0]
        ex2 = MemoryExtractor(
            repo, settings=settings,
            llm_call=lambda p: (
                '[{"subject":"语气","content":"使用正式的技术书面语言","category":"style","confidence":0.95}]'
            ),
            embed_fn=lambda text: vectors.get(text, [0.0, 0.0, 1.0]),
        )
        result = ex2.extract_from_task("t2", "u1", TASK_INFO)
        assert result.merged == 1 and result.accepted == 0
        active = repo.list_facts("u1", status="active")
        assert [f["content"] for f in active] == ["使用正式的技术书面语言"]
        old_row = repo.get_fact(old["id"])
        assert old_row["status"] == FACT_STATUS_SUPERSEDED
        assert old_row["superseded_by"] == active[0]["id"]

    def test_same_subject_dissimilar_appends_new(self, repo, settings):
        ex = MemoryExtractor(
            repo, settings=settings,
            llm_call=lambda p: (
                '[{"subject":"语气","content":"语气活泼幽默","category":"style","confidence":0.9}]'
            ),
            embed_fn=lambda text: [1.0, 0.0] if "活泼" in text else [0.0, 1.0],
        )
        ex.extract_from_task("t1", "u1", TASK_INFO)
        res = ex.apply_candidates("u1", [
            {"subject": "语气", "content": "语气严谨克制", "category": "style", "confidence": 0.9}
        ])
        assert res["accepted"] == 1 and res["merged"] == 0
        assert repo.count_active("u1") == 2

    def test_eviction_capacity_after_extract(self, tmp_path):
        settings = MemorySettings(
            enabled=True, cache_enabled=False, min_confidence=0.7,
            candidate_min_confidence=0.5, max_facts=2,
        )
        repo = MemoryRepository(db_path=str(tmp_path / "cap.db"), settings=settings)
        cands = [
            {"subject": f"s{i}", "content": f"事实内容 {i} 各不相同", "category": "preference",
             "confidence": 0.9 - i * 0.1}
            for i in range(4)
        ]
        ex = MemoryExtractor(repo, settings=settings, embed_fn=lambda t: [float(len(t)), 1.0])
        ex.apply_candidates("u1", cands)
        repo.evict_if_needed("u1")
        active = repo.list_facts("u1", status="active")
        assert len(active) == 2
        assert {f["content"] for f in active} == {"事实内容 0 各不相同", "事实内容 1 各不相同"}

    def test_extract_run_audit_and_rollback(self, repo, extractor_factory):
        llm = ('[{"subject":"a","content":"任务 t5 事实一","category":"preference","confidence":0.9},'
               '{"subject":"b","content":"任务 t5 事实二","category":"constraint","confidence":0.95}]')
        ex = extractor_factory(llm)
        result = ex.extract_from_task("t5", "u1", TASK_INFO)
        assert result.accepted == 2
        runs = repo.list_extract_runs(task_id="t5")
        assert len(runs) == 1
        run = runs[0]
        assert run["model"] == "test-model"
        assert run["prompt_version"] == PROMPT_VERSION
        assert run["candidates"] == 2 and run["accepted"] == 2
        assert run["merged"] == 0 and run["rejected"] == 0
        # 回滚：按 source_task_id 删除
        removed = repo.delete_by_source_task("t5", "u1")
        assert removed == 2
        assert repo.count_active("u1") == 0
        assert all(f["status"] == FACT_STATUS_DELETED for f in repo.list_facts("u1", status="all"))

    def test_llm_failure_recorded_not_raised(self, repo, settings):
        def boom(prompt):
            raise RuntimeError("llm down")

        ex = MemoryExtractor(repo, settings=settings, llm_call=boom, model_name="m")
        result = ex.extract_from_task("t6", "u1", TASK_INFO)
        assert result.error is not None
        runs = repo.list_extract_runs(task_id="t6")
        assert len(runs) == 1 and "llm down" in (runs[0]["error"] or "")

    def test_empty_llm_output_is_noop_with_audit(self, repo, extractor_factory):
        result = extractor_factory("[]").extract_from_task("t7", "u1", TASK_INFO)
        assert result.candidates == 0 and result.accepted == 0
        assert len(repo.list_extract_runs(task_id="t7")) == 1
        assert repo.count_active("u1") == 0

    def test_empty_summary_records_run(self, repo, extractor_factory):
        result = extractor_factory("[]").extract_from_task("t8", "u1", {})
        assert result.error == "empty summary"
        assert len(repo.list_extract_runs(task_id="t8")) == 1

    def test_user_isolation_on_extract(self, repo, extractor_factory):
        ex = extractor_factory(
            '[{"subject":"s","content":"偏好深度技术文章","category":"preference","confidence":0.9}]'
        )
        ex.extract_from_task("t1", "u1", TASK_INFO)
        ex.extract_from_task("t2", "u2", TASK_INFO)
        assert repo.count_active("u1") == 1 and repo.count_active("u2") == 1
        assert repo.list_facts("u1")[0]["id"] != repo.list_facts("u2")[0]["id"]

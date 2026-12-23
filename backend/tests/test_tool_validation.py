"""
工具参数校验（表驱动：空 query、超长 query、负 max_results、ftp://、内网 IP、非字符串）
+ tool_calls 幂等/审计 + 重试 + 策略（required/optional/never）。
"""
import pytest

from services.blog_generator.tools.invoke import (
    MAX_QUERY_CHARS,
    STATUS_FAILED,
    STATUS_OK,
    STATUS_REJECTED,
    ToolCallStore,
    ToolValidationError,
    hash_args,
    normalize_max_results,
    normalize_query,
    policy_allows_call,
    run_tool_with_retry,
    tool_policy_for,
    validate_crawl_url,
    validate_tool_args,
)


# ══════════════════════════ 表驱动：非法参数被拒 ══════════════════════════


INVALID_SEARCH_CASES = [
    ("empty_query", {"query": ""}),
    ("whitespace_query", {"query": "   "}),
    ("control_only", {"query": "\x00\x01\x02"}),
    ("non_string_query", {"query": 123}),
    ("none_query", {"query": None}),
    ("missing_query", {}),
    ("too_long", {"query": "x" * (MAX_QUERY_CHARS + 100)}),  # schema maxLength 先拒
    ("negative_max_results", {"query": "ok", "max_results": -1}),
    ("zero_max_results", {"query": "ok", "max_results": 0}),
    ("overflow_max_results", {"query": "ok", "max_results": 999}),
    ("float_max_results", {"query": "ok", "max_results": 2.5}),
    ("bool_max_results", {"query": "ok", "max_results": True}),
    ("string_max_results", {"query": "ok", "max_results": "ten"}),
]

INVALID_CRAWL_CASES = [
    ("missing_url", {}),
    ("empty_url", {"url": ""}),
    ("non_string_url", {"url": 1}),
    ("ftp_scheme", {"url": "ftp://example.com/file"}),
    ("file_scheme", {"url": "file:///etc/passwd"}),
    ("javascript_scheme", {"url": "javascript:alert(1)"}),
    ("localhost", {"url": "http://localhost:8000/x"}),
    ("localhost_subdomain", {"url": "http://foo.localhost/x"}),
    ("loopback_ip", {"url": "http://127.0.0.1/admin"}),
    ("ten_net", {"url": "http://10.0.0.5/secret"}),
    ("one_seventy_two", {"url": "http://172.16.1.1/"}),
    ("one_ninety_two", {"url": "http://192.168.1.1/"}),
    ("metadata", {"url": "http://169.254.169.254/latest/meta-data/"}),
    ("ipv6_loopback", {"url": "http://[::1]/"}),
    ("private_port", {"url": "http://example.com:6379/"}),
    ("no_host", {"url": "http:///path"}),
    ("too_long_url", {"url": "https://example.com/" + "a" * 3000}),
]


class TestSearchValidationTable:
    @pytest.mark.parametrize("name,args", INVALID_SEARCH_CASES, ids=[c[0] for c in INVALID_SEARCH_CASES])
    def test_invalid_search_args_rejected(self, name, args):
        with pytest.raises(ToolValidationError) as excinfo:
            validate_tool_args("search:zhipu", args, expected="search")
        assert excinfo.value.field
        assert excinfo.value.reason

    def test_query_is_normalized(self):
        out = validate_tool_args("search:zhipu", {"query": "  Redis\t\t缓存\n穿透  ", "max_results": 5}, expected="search")
        assert out["query"] == "Redis 缓存 穿透"
        assert out["max_results"] == 5

    def test_query_normalize_long_string_truncated_in_helper(self):
        # schema 层会先按 maxLength 拒绝；直接调 normalize_query 时按上限截断
        value = normalize_query("a" * (MAX_QUERY_CHARS + 50))
        assert len(value) == MAX_QUERY_CHARS

    def test_query_control_chars_removed(self):
        assert normalize_query("ab\x00cd\x1fef") == "abcdef"


class TestCrawlValidationTable:
    @pytest.mark.parametrize("name,args", INVALID_CRAWL_CASES, ids=[c[0] for c in INVALID_CRAWL_CASES])
    def test_invalid_crawl_args_rejected(self, name, args):
        with pytest.raises(ToolValidationError) as excinfo:
            validate_tool_args("crawl:jina", args, expected="crawl")
        assert excinfo.value.field in ("url", "args")

    def test_valid_url_kept_and_fragment_stripped(self):
        out = validate_tool_args("crawl:jina", {"url": "https://example.com/post#section-2"}, expected="crawl")
        assert out["url"] == "https://example.com/post"

    def test_dns_resolution_can_be_enabled(self):
        # example.com 解析结果取决于网络环境：只断言不抛 ToolValidationError 时是正常 URL
        try:
            validate_crawl_url("https://example.com", resolve_dns=True)
        except ToolValidationError as exc:
            assert "解析" in exc.reason

    def test_http_allowed(self):
        assert validate_crawl_url("http://example.com") == "http://example.com"


class TestMaxResultsNormalization:
    def test_clamp_in_range(self):
        assert normalize_max_results(None) == 5
        assert normalize_max_results(10) == 10
        assert normalize_max_results("7") == 7

    def test_out_of_range_clamped(self):
        assert normalize_max_results(-5) == 1
        assert normalize_max_results(999) == 50

    def test_bool_rejected(self):
        with pytest.raises(ToolValidationError):
            normalize_max_results(True)


class TestAutoFixForRequiredTools:
    def test_required_search_auto_fixes_long_query_to_clamp_under_schema(self):
        """required 工具：超长 query 被自动截断；越界 max_results 被 clamp。"""
        # 注意：schema 校验（maxLength 512）发生在业务归一化之前，所以 auto_fix 的截断
        # 需要 schema 放宽：这里传自定义 schema 模拟「可修正」的路径
        schema = {
            "type": "object",
            "properties": {"query": {"type": "string", "minLength": 1}, "max_results": {"type": "integer"}},
            "required": ["query"],
        }
        out = validate_tool_args(
            "search:zhipu", {"query": "a" * 800, "max_results": 999},
            schema=schema, expected="search", auto_fix=True, clamp=True,
        )
        assert len(out["query"]) == MAX_QUERY_CHARS
        assert out["max_results"] == 50

    def test_auto_fix_rejects_still_empty_after_fix(self):
        with pytest.raises(ToolValidationError):
            validate_tool_args("search:zhipu", {"query": "\x00\x01"}, expected="search", auto_fix=True)

    def test_optional_rejects_without_fix(self):
        with pytest.raises(ToolValidationError):
            validate_tool_args("search:sogou", {"query": "x" * 600}, expected="search", auto_fix=False)


# ══════════════════════════ run_tool_with_retry：校验失败不外呼 ══════════════════════════


class TestRunToolWithRetry:
    @pytest.fixture
    def store(self, tmp_path):
        from services.db.schema import INFRA_SCHEMA_SQL
        from services.db.connection import connection_scope
        from services.db.dialect import apply_ddl, SQLITE_DIALECT

        db_path = str(tmp_path / "tools.db")
        with connection_scope(db_path) as conn:
            apply_ddl(conn, INFRA_SCHEMA_SQL, SQLITE_DIALECT)
        return ToolCallStore(db_path=db_path)

    def test_rejected_args_never_calls_fn(self, store):
        calls = []
        result = run_tool_with_retry(
            tool="search:zhipu", task_id="t-reject", step="researcher.search",
            args={"query": ""}, fn=lambda a: calls.append(a) or {"ok": True},
            store=store, expected="search",
        )
        assert result["status"] == STATUS_REJECTED
        assert result["ok"] is False
        assert calls == []
        rows = store.list_for_task("t-reject")
        assert len(rows) == 1 and rows[0]["status"] == "rejected"

    def test_success_writes_tool_calls(self, store):
        result = run_tool_with_retry(
            tool="search:zhipu", task_id="t-ok", step="researcher.search",
            args={"query": "Redis 缓存"}, fn=lambda a: {"results": ["r1"]},
            store=store, expected="search",
        )
        assert result["ok"] is True and result["status"] == STATUS_OK
        rows = store.list_for_task("t-ok")
        assert len(rows) == 1
        assert rows[0]["status"] == "ok"
        assert rows[0]["tool"] == "search:zhipu"
        assert rows[0]["step"] == "researcher.search"

    def test_idempotent_cache_hit_skips_fn(self, store):
        calls = []
        fn = lambda a: calls.append(1) or {"results": ["r"]}
        first = run_tool_with_retry(
            tool="search:zhipu", task_id="t-cache", step="researcher.search",
            args={"query": "same"}, fn=fn, store=store, expected="search",
        )
        second = run_tool_with_retry(
            tool="search:zhipu", task_id="t-cache", step="researcher.search",
            args={"query": "  same  "}, fn=fn, store=store, expected="search",
        )
        assert first["ok"] and second["ok"]
        assert second["cached"] is True
        assert len(calls) == 1
        assert second["result"] == first["result"]

    def test_args_hash_normalization_stable(self):
        assert hash_args({"query": "a", "max_results": 3}) == hash_args({"max_results": 3, "query": "a"})
        assert hash_args({"query": "a"}) != hash_args({"query": "b"})

    def test_retry_until_success(self, store):
        attempts = []

        def flaky(args):
            attempts.append(1)
            if len(attempts) < 3:
                raise ConnectionError("timeout")
            return {"results": ["ok"]}

        result = run_tool_with_retry(
            tool="search:serper", task_id="t-retry", step="researcher.search",
            args={"query": "flaky"}, fn=flaky, store=store, attempts=3,
            expected="search", sleep=lambda s: None,
        )
        assert result["ok"] is True
        assert len(attempts) == 3
        row = store.list_for_task("t-retry")[0]
        assert row["status"] == "ok" and row["attempts"] == 3

    def test_all_attempts_fail_marks_failed_and_returns_not_raise(self, store):
        calls = []

        def always_fail(args):
            calls.append(1)
            raise TimeoutError("upstream timeout")

        result = run_tool_with_retry(
            tool="search:serper", task_id="t-fail", step="researcher.search",
            args={"query": "x"}, fn=always_fail, store=store, attempts=3,
            expected="search", sleep=lambda s: None,
        )
        assert result["ok"] is False
        assert result["status"] == STATUS_FAILED
        assert "TimeoutError" in result["error"]
        assert len(calls) == 3
        row = store.list_for_task("t-fail")[0]
        assert row["status"] == "failed" and row["attempts"] == 3

    def test_failed_call_not_cached(self, store):
        calls = []
        fn = lambda a: calls.append(1) or (_ for _ in ()).throw(RuntimeError("boom"))
        run_tool_with_retry(tool="search:zhipu", task_id="t-nf", step="s", args={"query": "q"}, fn=fn,
                            store=store, attempts=1, expected="search", sleep=lambda s: None)
        # 再次调用仍会尝试（failed 不命中缓存）
        run_tool_with_retry(tool="search:zhipu", task_id="t-nf", step="s", args={"query": "q"}, fn=lambda a: {"ok": 1},
                            store=store, attempts=1, expected="search", sleep=lambda s: None)
        assert len(calls) == 1
        row = store.list_for_task("t-nf")[0]
        assert row["status"] == "ok"


# ══════════════════════════ 策略 ══════════════════════════


class TestToolPolicy:
    def test_default_policies(self):
        assert tool_policy_for("zhipu_search", "search")["policy"] == "required"
        assert tool_policy_for("zhipu_search", "search")["required_in"] == ["researcher"]
        assert tool_policy_for("jina_reader", "crawl")["policy"] == "optional"

    def test_required_policy_only_in_listed_nodes(self):
        policy = tool_policy_for("zhipu_search", "search")
        assert policy_allows_call(policy, "researcher", 0) is True
        assert policy_allows_call(policy, "writer", 0) is False

    def test_optional_policy_allows_any_node(self):
        policy = tool_policy_for("jina_reader", "crawl")
        assert policy_allows_call(policy, "researcher", 0) is True
        assert policy_allows_call(policy, "artist", 0) is True

    def test_never_policy_blocks(self):
        assert policy_allows_call({"policy": "never"}, "researcher", 0) is False

    def test_registry_resolves_yaml_policies(self):
        from services.blog_generator.tools.registry import ToolRegistry

        registry = ToolRegistry()
        registry.load_from_yaml()
        zhipu = registry.get_policy("zhipu_search")
        assert zhipu["policy"] == "required" and "researcher" in zhipu["required_in"]
        assert zhipu["capabilities"]["rate_domain"] == "search_zhipu"
        jina = registry.get_policy("jina_reader")
        assert jina["policy"] == "optional"

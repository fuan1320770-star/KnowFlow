"""
test_pipeline.py — 发布流水线测试 (L1-L6)

发布流水线契约（阶段 2 起）：
- auto_publish=False → status=skipped
- 质检（word_count < 500 不通过；skip_quality_check 可跳过）
- 已配置平台但未绑定账号 / 无 Cookie → status=failed（逐平台给出原因）
- 未配置平台 → status=skipped + error
"""
import pytest

from services.task_queue.models import (
    BlogTask, BlogGenerationConfig, PublishConfig,
)
from services.task_queue.pipeline import PublishPipeline


def _make_task(auto_publish=True, platform=None, platforms=None,
               skip_quality=False, **kwargs):
    return BlogTask(
        name="pipeline测试",
        generation=BlogGenerationConfig(topic="AI"),
        publish=PublishConfig(
            auto_publish=auto_publish,
            platform=platform,
            platforms=platforms or [],
            skip_quality_check=skip_quality,
        ),
        **kwargs,
    )


@pytest.fixture
def isolated_publish_env(monkeypatch, tmp_path):
    """隔离发布账号目录与历史库，避免读到本机已绑定账号/旧库。"""
    monkeypatch.setenv("PUBLISH_ACCOUNT_STATE_DIR", str(tmp_path / "publish_accounts"))
    import services.database_service as database_service_module
    from services.database_service import DatabaseService

    db = DatabaseService(str(tmp_path / "svc.db"))
    monkeypatch.setattr(database_service_module, "_db_service", db)
    return tmp_path


def _seed_history(task_tag: str) -> str:
    from services.database_service import get_db_service

    history_id = f"pipe_hist_{task_tag}"
    get_db_service().save_history(
        history_id=history_id,
        topic="流水线测试文章",
        article_type="tutorial",
        target_length="medium",
        markdown_content="# 正文\n" + "内容" * 400,
        outline="{}",
    )
    return history_id


class TestQualityCheck:
    """L1-L3: 质量检查"""

    @pytest.mark.asyncio
    async def test_l1_pass(self):
        """L1: auto_publish=False 时流水线直接跳过"""
        pipeline = PublishPipeline()
        task = _make_task(auto_publish=False)
        result = await pipeline.execute(task, {
            'word_count': 3000, 'image_count': 5,
        })
        assert result['status'] == 'skipped'

    @pytest.mark.asyncio
    async def test_l2_fail_low_words(self):
        """L2: 字数不足质检失败"""
        pipeline = PublishPipeline()
        task = _make_task()
        result = await pipeline.execute(task, {
            'word_count': 100, 'image_count': 5,
        })
        assert result['status'] == 'quality_check_failed'
        assert any('字数' in i for i in result['issues'])

    @pytest.mark.asyncio
    async def test_l3_fail_low_words_by_markdown_length(self):
        """L3: 无 word_count 时按正文长度判定字数不足"""
        pipeline = PublishPipeline()
        task = _make_task()
        result = await pipeline.execute(task, {
            'markdown': '太短了',
        })
        assert result['status'] == 'quality_check_failed'
        assert any('字数' in i for i in result['issues'])

    @pytest.mark.asyncio
    async def test_quality_passes_with_enough_words(self, isolated_publish_env):
        """字数达标：进入发布阶段；未配置平台 → skipped + error"""
        pipeline = PublishPipeline()
        task = _make_task(skip_quality=False)
        result = await pipeline.execute(task, {
            'word_count': 3000, 'image_count': 0,
        })
        assert result['status'] == 'skipped'
        assert '未配置发布平台' in result['error']


class TestPublish:
    """L4-L6: 发布"""

    @pytest.mark.asyncio
    async def test_l4_skip_quality(self, isolated_publish_env):
        """L4: 跳过质检后不再因字数失败；未配置平台时给出明确原因"""
        pipeline = PublishPipeline()
        task = _make_task(skip_quality=True)
        result = await pipeline.execute(task, {
            'word_count': 100, 'image_count': 0,
        })
        assert result['status'] == 'skipped'
        assert '未配置发布平台' in result['error']

    @pytest.mark.asyncio
    async def test_l5_publish_without_bound_account_fails_per_platform(self, isolated_publish_env):
        """L5: 自动发布到已配置但未绑定账号的平台 → failed，逐平台列出原因"""
        pipeline = PublishPipeline()
        task = _make_task(platform='juejin', skip_quality=True)
        result = await pipeline.execute(task, {
            'word_count': 3000, 'image_count': 5, 'history_id': _seed_history('l5'),
        })
        assert result['status'] == 'failed'
        assert result['success'] is False
        assert [item['platform'] for item in result['results']] == ['juejin']
        assert result['results'][0]['success'] is False
        assert '未绑定' in result['results'][0]['message']

    @pytest.mark.asyncio
    async def test_l6_unsupported_platform_fails(self, isolated_publish_env):
        """L6: 不支持的平台名同样进入失败结果（逐平台失败，不抛异常）"""
        pipeline = PublishPipeline()
        task = _make_task(platform='unknown', skip_quality=True)
        result = await pipeline.execute(task, {
            'word_count': 3000, 'image_count': 5, 'history_id': _seed_history('l6'),
        })
        assert result['status'] == 'failed'
        assert result['results'][0]['platform'] == 'unknown'
        assert result['results'][0]['success'] is False

    @pytest.mark.asyncio
    async def test_l7_platforms_alias_normalized(self, isolated_publish_env):
        """L7: 平台别名归一化（小红书/xhs → xiaohongshu）并去重"""
        pipeline = PublishPipeline()
        task = _make_task(platforms=['xhs', '小红书'], skip_quality=True)
        result = await pipeline.execute(task, {
            'word_count': 3000, 'image_count': 5, 'history_id': _seed_history('l7'),
        })
        assert result['status'] == 'failed'
        assert [item['platform'] for item in result['results']] == ['xiaohongshu']

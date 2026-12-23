"""
长文博客生成器 - LangGraph 工作流主入口
"""

import logging
import os
import hashlib
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, Any, Optional, Literal, Callable

from langgraph.graph import StateGraph, START, END
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import interrupt

from .schemas.state import SharedState, create_initial_state
from .style_profile import StyleProfile
from .agents.researcher import ResearcherAgent
from .agents.planner import PlannerAgent
from .agents.writer import WriterAgent
from .agents.coder import CoderAgent
from .agents.artist import ArtistAgent
from .agents.questioner import QuestionerAgent
from .agents.reviewer import ReviewerAgent
from .agents.assembler import AssemblerAgent
from .agents.search_coordinator import SearchCoordinator
from .agents.humanizer import HumanizerAgent
from utils.session_tracker import SessionTracker
from .agents.thread_checker import ThreadCheckerAgent
from .agents.voice_checker import VoiceCheckerAgent
from .agents.factcheck import FactCheckAgent
from .agents.summary_generator import SummaryGeneratorAgent
from .middleware import (
    MiddlewarePipeline, TracingMiddleware, ReducerMiddleware,
    ErrorTrackingMiddleware, TokenBudgetMiddleware, ContextPrefetchMiddleware,
    TaskLogMiddleware,
    ErrorTrackingMiddleware, TokenBudgetMiddleware, ContextPrefetchMiddleware,
)
from .context_management_middleware import ContextManagementMiddleware
from .parallel import ParallelTaskExecutor, TaskConfig
from .llm_proxy import TieredLLMProxy
from .llm_tier_config import get_agent_tier
import uuid

logger = logging.getLogger(__name__)


def _get_content_word_count(state: Dict[str, Any]) -> int:
    """计算当前 state 中所有章节内容的总字数"""
    sections = state.get('sections', [])
    total = 0
    for section in sections:
        content = section.get('content', '')
        if content:
            total += len(content)
    return total


def _log_word_count_diff(agent_name: str, before: int, after: int):
    """记录字数变化的 diff"""
    diff = after - before
    if diff >= 0:
        logger.info(f"📊 [{agent_name}] 字数变化: {before} → {after} (+{diff} 字)")
    else:
        logger.info(f"📊 [{agent_name}] 字数变化: {before} → {after} ({diff} 字)")


class BlogGenerator:
    """
    长文博客生成器
    
    基于 LangGraph 实现的 Multi-Agent 协同生成系统
    """
    
    def __init__(
        self,
        llm_client,
        search_service=None,
        knowledge_service=None,
        max_questioning_rounds: int = 2,
        max_revision_rounds: int = 3,
        style: StyleProfile = None
    ):
        """
        初始化博客生成器

        Args:
            llm_client: LLM 客户端
            search_service: 搜索服务 (可选)
            knowledge_service: 知识服务 (可选，用于文档知识融合)
            max_questioning_rounds: 最大追问轮数
            max_revision_rounds: 最大修订轮数
            style: 风格配置（可选，不传则从环境变量构建默认值）
        """
        self.llm = llm_client
        self.search_service = search_service
        self.knowledge_service = knowledge_service
        self.max_questioning_rounds = max_questioning_rounds
        self.style = style  # 延迟初始化：generate() 时根据 target_length 确定

        # max_revision_rounds 向后兼容：优先用 StyleProfile，否则用参数
        self.max_revision_rounds = max_revision_rounds

        # 初始化各 Agent（41.06: 通过 TieredLLMProxy 按级别路由模型）
        def _proxy(agent_name):
            return TieredLLMProxy(llm_client, get_agent_tier(agent_name))

        self.researcher = ResearcherAgent(_proxy('researcher'), search_service, knowledge_service)
        self.planner = PlannerAgent(_proxy('planner'))
        self.writer = WriterAgent(_proxy('writer'))
        self.coder = CoderAgent(_proxy('coder'))
        self.artist = ArtistAgent(_proxy('artist'))
        self.questioner = QuestionerAgent(_proxy('questioner'))
        self.reviewer = ReviewerAgent(_proxy('reviewer'))
        self.assembler = AssemblerAgent()
        self.search_coordinator = SearchCoordinator(_proxy('search_coordinator'), search_service)

        # 增强 Agent：环境变量作为全局开关（StyleProfile 作为运行时开关）
        self._env_humanizer = os.getenv('HUMANIZER_ENABLED', 'true').lower() == 'true'
        self._env_thread_check = os.getenv('THREAD_CHECK_ENABLED', 'true').lower() == 'true'
        self._env_voice_check = os.getenv('VOICE_CHECK_ENABLED', 'true').lower() == 'true'
        self._env_factcheck = os.getenv('FACTCHECK_ENABLED', 'true').lower() == 'true'
        self._env_text_cleanup = os.getenv('TEXT_CLEANUP_ENABLED', 'true').lower() == 'true'
        self._env_summary = os.getenv('SUMMARY_GENERATOR_ENABLED', 'true').lower() == 'true'

        # 初始化增强 Agent（只要环境变量没禁用就创建实例）
        self.humanizer = HumanizerAgent(_proxy('humanizer')) if self._env_humanizer else None
        self.thread_checker = ThreadCheckerAgent(_proxy('thread_checker')) if self._env_thread_check else None
        self.voice_checker = VoiceCheckerAgent(_proxy('voice_checker')) if self._env_voice_check else None
        self.factcheck = FactCheckAgent(_proxy('factcheck')) if self._env_factcheck else None

        # 业务级状态追踪（69.05）
        self.tracker = SessionTracker()
        self.summary_generator = SummaryGeneratorAgent(_proxy('summary_generator')) if self._env_summary else None

        # 配图异步任务字典：避免把 Future 对象放入 LangGraph state 导致 msgpack 序列化失败
        # key = 随机字符串（存在 state['_image_task_id']），value = (Future, ThreadPoolExecutor)
        self._image_tasks: dict = {}
        self._image_tasks_lock = threading.Lock()

        # 37.12 分层架构校验器（可选）
        self._layer_validator = None
        if os.environ.get('LAYER_VALIDATION_ENABLED', 'false').lower() == 'true':
            try:
                from .orchestrator.layer_definitions import BLOG_LAYERS, LayerValidator
                self._layer_validator = LayerValidator(BLOG_LAYERS)
                logger.info("🏗️ 分层架构校验已启用")
            except Exception as e:
                logger.warning(f"分层架构校验初始化失败: {e}")

        # 102.10 迁移：中间件管道
        self._task_log_middleware = TaskLogMiddleware()
        self.pipeline = MiddlewarePipeline(middlewares=[
            TracingMiddleware(),
            self._task_log_middleware,
            ReducerMiddleware(),
            ErrorTrackingMiddleware(),
            ContextManagementMiddleware(
                llm_service=llm_client,
                model_name=os.getenv("LLM_MODEL", "gpt-4o"),
            ),
            TokenBudgetMiddleware(
                compressor=getattr(self, '_context_compressor', None),
                token_tracker=getattr(self, '_token_tracker', None),
            ),
            ContextPrefetchMiddleware(
                knowledge_service=knowledge_service,
            ),
        ])

        # 102.01 迁移：统一并行任务执行引擎
        self.executor = ParallelTaskExecutor()

        # 102.06 迁移：写作方法论技能管理器
        self._writing_skill_manager = None
        if os.getenv('WRITING_SKILL_ENABLED', 'true').lower() == 'true':
            try:
                from .skills.writing_skill_manager import WritingSkillManager
                self._writing_skill_manager = WritingSkillManager()
                self._writing_skill_manager.load()
                logger.info("102.06 WritingSkillManager 已启用")
            except Exception as e:
                logger.warning(f"WritingSkillManager 初始化失败: {e}")

        # 长期记忆（阶段 G）：MEMORY_ENABLED=true 时走 MemoryService（MySQL/SQLite 权威 +
        # 向量索引 + 混合召回）；MEMORY_STORAGE_BACKEND=json 时保留旧 JSON 文件存储。
        self._memory_storage = None
        self._memory_service = None
        if os.getenv('MEMORY_ENABLED', 'false').lower() == 'true':
            try:
                backend = os.getenv('MEMORY_STORAGE_BACKEND', 'hybrid').strip().lower()
                if backend == 'json':
                    from .memory import MemoryStorage, BlogMemoryConfig
                    mem_config = BlogMemoryConfig.from_env()
                    self._memory_storage = MemoryStorage(storage_path=mem_config.storage_path)
                    logger.info("102.03 MemoryStorage(JSON) 已启用")
                else:
                    from services.memory import get_memory_service
                    self._memory_service = get_memory_service()
                    logger.info("阶段 G MemoryService 已启用（双写 + 混合召回）")
            except Exception as e:
                logger.warning(f"记忆存储初始化失败: {e}")

        # 构建工作流
        self.workflow = self._build_workflow()
        self.app = None

    def _validate_layer(self, layer_name: str, state: Dict[str, Any]):
        """37.12 层间数据契约校验（仅日志警告，不阻断流程）"""
        if not self._layer_validator:
            return
        try:
            ok, missing = self._layer_validator.validate_inputs(layer_name, state)
            if not ok:
                logger.warning(f"🏗️ [{layer_name}] 层输入缺失: {missing}")
        except Exception as e:
            logger.debug(f"层校验异常: {e}")
    
    def _build_workflow(self) -> StateGraph:
        """
        构建 LangGraph 工作流
        
        Returns:
            StateGraph 实例
        """
        workflow = StateGraph(SharedState)
        
        # 添加节点（102.10 迁移：通过中间件管道包装）
        workflow.add_node("researcher", self.pipeline.wrap_node("researcher", self._researcher_node))
        workflow.add_node("planner", self.pipeline.wrap_node("planner", self._planner_node))
        workflow.add_node("writer", self.pipeline.wrap_node("writer", self._writer_node))
        # 多轮搜索相关节点
        workflow.add_node("check_knowledge", self.pipeline.wrap_node("check_knowledge", self._check_knowledge_node))
        workflow.add_node("refine_search", self.pipeline.wrap_node("refine_search", self._refine_search_node))
        workflow.add_node("enhance_with_knowledge", self.pipeline.wrap_node("enhance_with_knowledge", self._enhance_with_knowledge_node))
        # 追问和审核节点
        workflow.add_node("questioner", self.pipeline.wrap_node("questioner", self._questioner_node))
        workflow.add_node("deepen_content", self.pipeline.wrap_node("deepen_content", self._deepen_content_node))
        workflow.add_node("coder_and_artist", self.pipeline.wrap_node("coder_and_artist", self._coder_and_artist_node))  # 并行节点
        workflow.add_node("cross_section_dedup", self.pipeline.wrap_node("cross_section_dedup", self._cross_section_dedup_node))  # 41.09 跨章节去重
        workflow.add_node("section_evaluate", self.pipeline.wrap_node("section_evaluate", self._section_evaluate_node))  # 段落评估
        workflow.add_node("section_improve", self.pipeline.wrap_node("section_improve", self._section_improve_node))  # 段落改进
        workflow.add_node("consistency_check", self.pipeline.wrap_node("consistency_check", self._consistency_check_node))  # 一致性检查
        workflow.add_node("reviewer", self.pipeline.wrap_node("reviewer", self._reviewer_node))
        workflow.add_node("revision", self.pipeline.wrap_node("revision", self._revision_node))
        workflow.add_node("factcheck", self.pipeline.wrap_node("factcheck", self._factcheck_node))
        workflow.add_node("text_cleanup", self.pipeline.wrap_node("text_cleanup", self._text_cleanup_node))
        workflow.add_node("humanizer", self.pipeline.wrap_node("humanizer", self._humanizer_node))
        workflow.add_node("wait_for_images", self.pipeline.wrap_node("wait_for_images", self._wait_for_images_node))
        workflow.add_node("assembler", self.pipeline.wrap_node("assembler", self._assembler_node))
        workflow.add_node("summary_generator", self.pipeline.wrap_node("summary_generator", self._summary_generator_node))
        
        # 定义边
        workflow.add_edge(START, "researcher")
        workflow.add_edge("researcher", "planner")
        workflow.add_edge("planner", "writer")
        
        # Writer 后：mini 模式跳过知识空白检查，直接进入 questioner
        workflow.add_conditional_edges(
            "writer",
            self._should_check_knowledge,
            {
                "check": "check_knowledge",
                "skip": "questioner"
            }
        )
        
        # 条件边：检查后决定是搜索还是继续到 Questioner
        workflow.add_conditional_edges(
            "check_knowledge",
            self._should_refine_search,
            {
                "search": "refine_search",
                "continue": "questioner"
            }
        )
        
        # 搜索后增强内容，然后回到知识检查
        workflow.add_edge("refine_search", "enhance_with_knowledge")
        workflow.add_edge("enhance_with_knowledge", "check_knowledge")
        
        # 条件边：追问后决定是深化还是继续
        workflow.add_conditional_edges(
            "questioner",
            self._should_deepen,
            {
                "deepen": "deepen_content",
                "continue": "section_evaluate"  # 进入段落评估
            }
        )
        # 深化后判断是否需要继续追问（避免已达轮数上限仍执行 questioner）
        workflow.add_conditional_edges(
            "deepen_content",
            self._should_continue_questioning,
            {
                "questioner": "questioner",
                "section_evaluate": "section_evaluate"
            }
        )

        # 段落评估 → 条件边：需要改进则进入改进节点，否则跳过
        workflow.add_conditional_edges(
            "section_evaluate",
            self._should_improve_sections,
            {
                "improve": "section_improve",
                "continue": "coder_and_artist",
            }
        )
        workflow.add_edge("section_improve", "section_evaluate")  # 改进后重新评估
        
        # Coder 和 Artist 并行执行（通过单个节点内部并行实现）
        workflow.add_edge("coder_and_artist", "cross_section_dedup")
        workflow.add_edge("cross_section_dedup", "consistency_check")
        workflow.add_edge("consistency_check", "reviewer")
        
        # 条件边：审核后决定是修订还是进入去 AI 味
        workflow.add_conditional_edges(
            "reviewer",
            self._should_revise,
            {
                "revision": "revision",
                "assemble": "factcheck"
            }
        )
        workflow.add_edge("revision", "reviewer")  # 修订后重新审核
        workflow.add_edge("factcheck", "text_cleanup")  # 事实核查后文本清理
        workflow.add_edge("text_cleanup", "humanizer")  # 文本清理后去 AI 味
        workflow.add_edge("humanizer", "wait_for_images")  # 去 AI 味后等待配图
        workflow.add_edge("wait_for_images", "assembler")  # 配图就绪后组装
        workflow.add_edge("assembler", "summary_generator")
        workflow.add_edge("summary_generator", END)
        
        return workflow
    
    def _researcher_node(self, state: SharedState) -> SharedState:
        """素材收集节点"""
        if state.get('skip_researcher'):
            logger.info("=== Step 1: 素材收集（已跳过） ===")
            return state
        logger.info("=== Step 1: 素材收集 ===")
        self._validate_layer("research", state)
        return self.researcher.run(state)
    
    def _planner_node(self, state: SharedState) -> SharedState:
        """大纲规划节点"""
        logger.info("=== Step 2: 大纲规划 ===")
        self._validate_layer("structure", state)
        # 使用实例变量中的流式回调
        on_stream = getattr(self, '_outline_stream_callback', None)
        result = self.planner.run(state, on_stream=on_stream)

        # 交互式模式：使用 LangGraph 原生 interrupt 暂停图执行
        outline = result.get('outline') if isinstance(result, dict) else None

        # mini 模式或环境变量指定时自动确认大纲，跳过人工 interrupt
        auto_confirm = (
            state.get('target_length') == 'mini'
            or os.getenv('OUTLINE_AUTO_CONFIRM', 'false').lower() == 'true'
        )

        if outline and getattr(self, '_interactive', False) and not auto_confirm:
            sections = outline.get('sections', [])
            interrupt_data = {
                "type": "confirm_outline",
                "title": outline.get("title", ""),
                "sections": sections,
                "sections_titles": [s.get("title", "") for s in sections],
                "narrative_mode": outline.get("narrative_mode", ""),
                "narrative_flow": outline.get("narrative_flow", {}),
                "sections_narrative_roles": [s.get("narrative_role", "") for s in sections],
            }
            user_decision = interrupt(interrupt_data)

            # 处理用户决策
            if isinstance(user_decision, dict) and user_decision.get("action") == "edit":
                edited_outline = user_decision.get("outline", outline)
                logger.info(f"大纲已被用户修改: {edited_outline.get('title', '')}")
                result['outline'] = edited_outline
                result['sections'] = []  # 清空已有章节，重新写作
            else:
                logger.info("大纲已被用户确认")
        elif outline and auto_confirm:
            logger.info(f"[AutoConfirm] 自动确认大纲 (target_length={state.get('target_length')})")

        # 102.06: 匹配写作技能，注入到 state 供 writer 使用
        if self._writing_skill_manager:
            try:
                topic = state.get('topic', '')
                article_type = state.get('article_type', '')
                skill = self._writing_skill_manager.match_skill(topic, article_type)
                if skill:
                    result['_writing_skill_prompt'] = self._writing_skill_manager.build_system_prompt_section(skill)
                    logger.info(f"匹配写作技能: {skill.name}")
            except Exception as e:
                logger.debug(f"写作技能匹配跳过: {e}")

        # 41.05 图片预规划：在大纲确认后、写作前生成全局图片计划
        if os.environ.get('IMAGE_PREPLAN_ENABLED', 'false').lower() == 'true':
            try:
                from .image_preplanner import ImagePreplanner
                preplanner = ImagePreplanner(self.llm)
                outline = result.get('outline', {})
                image_plan = preplanner.plan(
                    outline=outline,
                    background_knowledge=state.get('background_knowledge', ''),
                    article_type=state.get('article_type', 'tutorial'),
                )
                result['image_preplan'] = image_plan
                logger.info(f"[41.05] 图片预规划完成: {len(image_plan)} 张")
            except Exception as e:
                logger.warning(f"[41.05] 图片预规划失败: {e}")

        return result
    
    def _writer_node(self, state: SharedState) -> SharedState:
        """内容撰写节点"""
        logger.info("=== Step 3: 内容撰写 ===")
        self._validate_layer("content", state)

        # 102.03 / 阶段 G: 注入用户记忆到 background_knowledge（混合召回：向量 + 关键字 + RRF）
        if self._memory_storage or self._memory_service:
            try:
                user_id = state.get('user_id', 'default')
                if self._memory_service is not None:
                    query = " ".join(filter(None, [
                        state.get('topic', ''),
                        state.get('article_type', ''),
                        state.get('target_audience', ''),
                    ]))
                    memory_injection = self._memory_service.format_for_injection(user_id, query=query)
                else:
                    memory_injection = self._memory_storage.format_for_injection(user_id)
                if memory_injection:
                    bg = state.get('background_knowledge', '')
                    state['background_knowledge'] = bg + "\n\n" + memory_injection if bg else memory_injection
                    logger.info(f"注入用户记忆: {len(memory_injection)} 字符")
            except Exception as e:
                logger.debug(f"用户记忆注入跳过: {e}")

        # 41.10: 注入人设 Prompt 到 state（供 Writer 使用）
        style = self._get_style(state)
        persona_prompt = style.get_persona_prompt()
        if persona_prompt:
            state['_persona_prompt'] = persona_prompt
            logger.info(f"[41.10] 注入人设 Prompt: {persona_prompt[:60]}...")

        before_count = _get_content_word_count(state)
        result = self.writer.run(state)
        after_count = _get_content_word_count(result)
        _log_word_count_diff("Writer", before_count, after_count)
        # 初始化累积知识（首次写作后）
        if not result.get('accumulated_knowledge'):
            result['accumulated_knowledge'] = result.get('background_knowledge', '')
        return result
    
    def _check_knowledge_node(self, state: SharedState) -> SharedState:
        """知识空白检查节点"""
        search_count = state.get('search_count', 0)
        max_count = state.get('max_search_count', 5)
        logger.info(f"=== Step 3.5: 知识空白检查 (搜索次数: {search_count}/{max_count}) ===")
        state = self.search_coordinator.run(state)
        state['knowledge_gaps'] = self._normalize_knowledge_gaps(state.get('knowledge_gaps', []), state)
        return state

    def _knowledge_gap_issue_id(self, gap: dict) -> str:
        """稳定生成知识空白 issue_id，用于跨轮去重和闭环追踪。"""
        raw = '|'.join([
            str(gap.get('gap_type') or ''),
            str(gap.get('description') or gap.get('gap') or ''),
            str(gap.get('suggested_query') or gap.get('refined_query') or ''),
            str(gap.get('section_id') or ''),
        ]).lower().strip()
        return 'kg_' + hashlib.md5(raw.encode('utf-8', errors='ignore')).hexdigest()[:10]

    def _normalize_knowledge_gaps(self, gaps: list, state: SharedState) -> list:
        """为知识空白补齐 issue_id/severity/status，并过滤已闭环的重复 gap。"""
        registry = state.setdefault('knowledge_gap_registry', {})
        normalized = []
        search_count = state.get('search_count', 0)

        for gap in gaps or []:
            if not isinstance(gap, dict):
                continue
            item = dict(gap)
            issue_id = item.get('issue_id') or self._knowledge_gap_issue_id(item)
            item['issue_id'] = issue_id

            gap_type = item.get('gap_type') or 'unknown'
            severity = item.get('severity') or item.get('priority')
            if severity not in {'blocking', 'high', 'supporting', 'medium', 'nice_to_have', 'low'}:
                severity = 'blocking' if gap_type in {'missing_data', 'vague_concept'} else 'supporting'
            item['severity'] = severity

            record = registry.get(issue_id) or {}
            if record.get('status') in {'resolved', 'searched_no_new_evidence'}:
                logger.info("[KnowledgeGap] 跳过已闭环 gap: %s", issue_id)
                continue

            item['status'] = record.get('status') or 'unresolved'
            item['first_seen_round'] = record.get('first_seen_round', search_count)
            item['last_seen_round'] = search_count
            registry[issue_id] = {
                **record,
                'issue_id': issue_id,
                'description': item.get('description') or item.get('gap') or '',
                'gap_type': gap_type,
                'severity': severity,
                'status': item['status'],
                'first_seen_round': item['first_seen_round'],
                'last_seen_round': search_count,
            }
            normalized.append(item)

        return normalized

    def _actionable_knowledge_gaps(self, state: SharedState) -> list:
        """只让新的、未解决的高影响知识空白触发下一轮搜索。"""
        registry = state.get('knowledge_gap_registry', {})
        actionable = []
        for gap in state.get('knowledge_gaps', []) or []:
            issue_id = gap.get('issue_id') or self._knowledge_gap_issue_id(gap)
            record = registry.get(issue_id, {})
            severity = gap.get('severity')
            if severity not in {'blocking', 'high'}:
                continue
            if record.get('status') in {'resolved', 'searched_no_new_evidence'}:
                continue
            if record.get('search_attempts', 0) >= int(os.getenv('KNOWLEDGE_GAP_MAX_ATTEMPTS_PER_ISSUE', '1')):
                continue
            actionable.append(gap)
        return actionable

    def _mark_knowledge_gaps(self, state: SharedState, gaps: list, status: str, results_count: int = 0):
        registry = state.setdefault('knowledge_gap_registry', {})
        for gap in gaps or []:
            issue_id = gap.get('issue_id') or self._knowledge_gap_issue_id(gap)
            record = registry.get(issue_id, {})
            registry[issue_id] = {
                **record,
                'issue_id': issue_id,
                'status': status,
                'search_attempts': record.get('search_attempts', 0) + 1,
                'last_results_count': results_count,
            }
    
    def _refine_search_node(self, state: SharedState) -> SharedState:
        """细化搜索节点"""
        search_count = state.get('search_count', 0) + 1
        max_count = state.get('max_search_count', 5)
        logger.info(f"=== Step 3.6: 细化搜索 (第 {search_count} 轮) ===")
        
        gaps = self._actionable_knowledge_gaps(state)
        state['knowledge_gaps'] = gaps
        result = self.search_coordinator.refine_search(gaps, state)
        
        if result.get('success'):
            logger.info(f"细化搜索完成: 获取 {len(result.get('results', []))} 条结果")
            results_count = len(result.get('results', []))
            self._mark_knowledge_gaps(
                state,
                gaps,
                'searched' if results_count else 'searched_no_new_evidence',
                results_count=results_count,
            )
        else:
            logger.warning(f"细化搜索失败: {result.get('reason', '未知原因')}")
            self._mark_knowledge_gaps(state, gaps, 'searched_no_new_evidence', results_count=0)
        
        return state
    
    def _enhance_with_knowledge_node(self, state: SharedState) -> SharedState:
        """基于新知识增强内容节点（102.01 迁移：使用 ParallelTaskExecutor）"""
        logger.info("=== Step 3.7: 知识增强 ===")

        sections = state.get('sections', [])
        gaps = state.get('knowledge_gaps', [])
        new_knowledge = state.get('accumulated_knowledge', '')

        if not gaps or not new_knowledge:
            logger.info("没有需要增强的内容")
            return state

        from .prompts import get_prompt_manager
        pm = get_prompt_manager()

        # 收集需要增强的任务
        enhance_items = []
        for section in sections:
            section_gaps = [g for g in gaps if not g.get('section_id') or g.get('section_id') == section.get('id')]
            if section_gaps:
                enhance_items.append((section, section_gaps))

        if not enhance_items:
            logger.info("没有需要增强的章节")
            state['knowledge_gaps'] = []
            return state

        def enhance_single(section, section_gaps):
            prompt = pm.render_writer_enhance_with_knowledge(
                original_content=section.get('content', ''),
                new_knowledge=new_knowledge,
                knowledge_gaps=section_gaps,
            )
            return self.writer.llm.chat(messages=[{"role": "user", "content": prompt}])

        tasks = [
            {
                "name": f"增强-{section.get('title', '')}",
                "fn": enhance_single,
                "args": (section, section_gaps),
            }
            for section, section_gaps in enhance_items
        ]

        results = self.executor.run_parallel(tasks, config=TaskConfig(
            name="knowledge_enhance", timeout_seconds=120,
        ))

        for i, r in enumerate(results):
            if r.success:
                enhance_items[i][0]['content'] = r.result
                logger.info(f"章节增强完成: {enhance_items[i][0].get('title', '')}")
            else:
                logger.error(f"章节增强失败: {r.error}")

        enhanced_count = sum(1 for r in results if r.success)
        logger.info(f"知识增强完成: {enhanced_count} 个章节")
        if enhanced_count > 0:
            self._mark_knowledge_gaps(state, gaps, 'resolved', results_count=enhanced_count)
        state['knowledge_gaps'] = []
        return state
    
    
    
    def _questioner_node(self, state: SharedState) -> SharedState:
        """追问检查节点"""
        logger.info("=== Step 4: 追问检查 ===")
        return self.questioner.run(state)
    
    def _deepen_content_node(self, state: SharedState) -> SharedState:
        """内容深化节点（102.01 迁移：使用 ParallelTaskExecutor）"""
        logger.info("=== Step 4.1: 内容深化 ===")
        before_count = _get_content_word_count(state)
        state['questioning_count'] = state.get('questioning_count', 0) + 1

        sections_to_deepen = [
            r for r in state.get('question_results', [])
            if not r.get('is_detailed_enough', True)
        ]
        total_to_deepen = len(sections_to_deepen)

        if total_to_deepen == 0:
            logger.info("没有需要深化的章节")
            return state

        # 构建任务列表
        tasks = []
        for idx, result in enumerate(sections_to_deepen, 1):
            section_id = result.get('section_id', '')
            vague_points = result.get('vague_points', [])

            for section in state.get('sections', []):
                if section.get('id') == section_id:
                    section_title = section.get('title', section_id)
                    progress_info = f"[{idx}/{total_to_deepen}]"
                    tasks.append({
                        "name": f"深化-{section_title}",
                        "fn": self.writer.enhance_section,
                        "kwargs": {
                            "original_content": section.get('content', ''),
                            "vague_points": vague_points,
                            "section_title": section_title,
                            "progress_info": progress_info,
                        },
                        "_section_id": section_id,
                    })
                    break

        results = self.executor.run_parallel(tasks, config=TaskConfig(
            name="content_deepen", timeout_seconds=120,
        ))

        # 回写结果
        for i, r in enumerate(results):
            if r.success:
                target_id = tasks[i]["_section_id"]
                for section in state.get('sections', []):
                    if section.get('id') == target_id:
                        section['content'] = r.result
                        logger.info(f"章节深化完成: {section.get('title', '')}")
                        break
            else:
                logger.error(f"章节深化失败: {r.error}")

        after_count = _get_content_word_count(state)
        _log_word_count_diff("内容深化", before_count, after_count)

        # 69.05: 记录深化迭代快照
        self.tracker.log_deepen_snapshot(
            round_num=state.get('questioning_count', 0),
            sections_deepened=total_to_deepen,
            chars_added=after_count - before_count,
        )

        return state

    # ========== 段落级 Generator-Critic Loop (#69.04) ==========

    def _section_evaluate_node(self, state: SharedState) -> SharedState:
        """段落多维度评估节点（Critic 角色）"""
        # 双开关：环境变量 + StyleProfile
        style = self._get_style(state)
        if not self._is_enabled("SECTION_EVAL_ENABLED", getattr(style, "enable_thread_check", True)):
            logger.info("段落评估已禁用，跳过")
            state["section_evaluations"] = []
            state["needs_section_improvement"] = False
            return state

        logger.info("=== Step 4.2: 段落多维度评估 ===")
        sections = state.get("sections", [])
        evaluations = []
        needs_improvement = False

        max_workers = max(1, min(int(os.getenv('BLOG_GENERATOR_MAX_WORKERS', '3')), len(sections) or 1))

        def evaluate_one(i, section):
            prev_summary = sections[i - 1].get("title", "") if i > 0 else ""
            next_preview = sections[i + 1].get("title", "") if i < len(sections) - 1 else ""

            evaluation = self.questioner.evaluate_section(
                section_content=section.get("content", ""),
                section_title=section.get("title", ""),
                prev_summary=prev_summary,
                next_preview=next_preview,
            )
            evaluation["section_idx"] = i
            evaluation["blocking_issues"] = self._normalize_section_issues(
                evaluation.get("blocking_issues", []),
                section_idx=i,
                section_title=section.get("title", ""),
            )
            return evaluation

        if len(sections) > 1 and max_workers > 1:
            logger.info("段落评估并行执行: sections=%s, workers=%s", len(sections), max_workers)
            results = {}
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                futures = {
                    executor.submit(evaluate_one, i, section): i
                    for i, section in enumerate(sections)
                }
                for future in as_completed(futures):
                    idx = futures[future]
                    try:
                        results[idx] = future.result()
                    except Exception as exc:
                        logger.warning("段落评估失败，降级为通过: section=%s, error=%s", idx, exc)
                        results[idx] = {
                            "section_idx": idx,
                            "overall_quality": 7.0,
                            "scores": {},
                            "issues": [],
                        }
            evaluations = [results[i] for i in sorted(results)]
        else:
            for i, section in enumerate(sections):
                evaluations.append(evaluate_one(i, section))

        improve_threshold = float(os.getenv('SECTION_IMPROVE_THRESHOLD', '6.8'))
        critical_threshold = float(os.getenv('SECTION_IMPROVE_CRITICAL_THRESHOLD', '5.8'))
        trigger_mode = os.getenv('SECTION_IMPROVE_TRIGGER_MODE', 'blocking_only').strip().lower()

        for evaluation in evaluations:
            blocking_issues = evaluation.get("blocking_issues") or []
            low_quality_blocking = (
                trigger_mode != 'blocking_only'
                and evaluation["overall_quality"] < improve_threshold
            ) or evaluation["overall_quality"] < critical_threshold
            if blocking_issues or low_quality_blocking:
                needs_improvement = True
                section = sections[evaluation.get("section_idx", 0)]
                logger.info(
                    f"  段落 [{section.get('title', '')}] 需改进: "
                    f"overall={evaluation['overall_quality']}, blocking={len(blocking_issues or [])}"
                )

        state["section_evaluations"] = evaluations
        state["needs_section_improvement"] = needs_improvement

        avg_score = (
            sum(e["overall_quality"] for e in evaluations) / max(len(evaluations), 1)
        )
        logger.info(f"段落评估完成: 平均分 {avg_score:.1f}, 需改进={needs_improvement}")

        # 69.05: 记录段落评估分数
        for evaluation in evaluations:
            self.tracker.log_section_evaluation(
                section_title=sections[evaluation.get("section_idx", 0)].get("title", ""),
                scores=evaluation.get("scores", {}),
                overall=evaluation["overall_quality"],
            )

        return state

    def _section_issue_id(self, section_idx: int, issue: Any) -> str:
        if isinstance(issue, dict):
            raw_issue = issue.get('issue') or issue.get('description') or issue.get('text') or str(issue)
        else:
            raw_issue = str(issue)
        raw = f"{section_idx}|{raw_issue}".lower().strip()
        return 'sec_' + hashlib.md5(raw.encode('utf-8', errors='ignore')).hexdigest()[:10]

    def _normalize_section_issues(self, issues: list, section_idx: int, section_title: str = '') -> list:
        normalized = []
        for issue in issues or []:
            if isinstance(issue, dict):
                item = dict(issue)
            else:
                item = {'description': str(issue)}
            item.setdefault('severity', 'blocking')
            item.setdefault('section_title', section_title)
            item['issue_id'] = item.get('issue_id') or self._section_issue_id(section_idx, item)
            normalized.append(item)
        return normalized

    def _should_improve_sections(self, state: SharedState) -> str:
        """判断是否需要段落级改进"""
        if not state.get("needs_section_improvement", False):
            return "continue"

        improve_count = state.get("section_improve_count", 0)
        max_rounds = int(os.getenv('SECTION_IMPROVE_MAX_ROUNDS', '1'))
        if improve_count >= max_rounds:
            logger.info("段落改进达到最大轮数(%s)，跳过", max_rounds)
            return "continue"

        evaluations = state.get("section_evaluations", [])
        current_issue_ids = set()
        for e in evaluations:
            for issue in e.get("blocking_issues", []) or []:
                if isinstance(issue, dict) and issue.get('issue_id'):
                    current_issue_ids.add(issue['issue_id'])

        if not current_issue_ids:
            logger.info("没有 blocking issue，跳过段落改进")
            return "continue"

        previous_issue_ids = set(state.get("previous_section_blocking_issue_ids", []))
        if improve_count > 0 and current_issue_ids == previous_issue_ids:
            logger.info("段落 blocking issue 未发生变化，停止重复改进: %s", sorted(current_issue_ids))
            return "continue"

        state["previous_section_blocking_issue_ids"] = sorted(current_issue_ids)
        return "improve"

    def _section_improve_node(self, state: SharedState) -> SharedState:
        """段落精准改进节点（Generator 角色）"""
        logger.info("=== Step 4.3: 段落精准改进 ===")
        evaluations = state.get("section_evaluations", [])
        sections = state.get("sections", [])
        max_workers = max(1, min(int(os.getenv('BLOG_GENERATOR_MAX_WORKERS', '3')), len(sections) or 1))
        tasks = []

        for evaluation in evaluations:
            idx = evaluation.get("section_idx", -1)
            blocking_issues = evaluation.get("blocking_issues") or []
            critical_threshold = float(os.getenv('SECTION_IMPROVE_CRITICAL_THRESHOLD', '5.8'))
            if (
                (evaluation["overall_quality"] >= critical_threshold and not blocking_issues)
                or idx < 0
                or idx >= len(sections)
            ):
                continue
            tasks.append((idx, evaluation, sections[idx]))

        def improve_one(idx, evaluation, section):
            return idx, self.writer.improve_section(
                original_content=section.get("content", ""),
                critique=evaluation,
                section_title=section.get("title", ""),
            )

        improved_count = 0
        if len(tasks) > 1 and max_workers > 1:
            logger.info("段落改进并行执行: sections=%s, workers=%s", len(tasks), min(max_workers, len(tasks)))
            with ThreadPoolExecutor(max_workers=min(max_workers, len(tasks))) as executor:
                futures = {
                    executor.submit(improve_one, idx, evaluation, section): idx
                    for idx, evaluation, section in tasks
                }
                for future in as_completed(futures):
                    idx = futures[future]
                    try:
                        section_idx, improved_content = future.result()
                        sections[section_idx]["content"] = improved_content
                        improved_count += 1
                    except Exception as exc:
                        logger.warning("段落改进失败，保留原文: section=%s, error=%s", idx, exc)
        else:
            for idx, evaluation, section in tasks:
                try:
                    section_idx, improved_content = improve_one(idx, evaluation, section)
                    sections[section_idx]["content"] = improved_content
                    improved_count += 1
                except Exception as exc:
                    logger.warning("段落改进失败，保留原文: section=%s, error=%s", idx, exc)

        state["section_improve_count"] = state.get("section_improve_count", 0) + 1
        logger.info(f"段落改进完成: 改进了 {improved_count} 个段落 (第 {state['section_improve_count']} 轮)")

        # 69.05: 记录段落改进快照
        new_avg = (
            sum(e["overall_quality"] for e in evaluations) / max(len(evaluations), 1)
        )
        self.tracker.log_section_improve_snapshot(
            round_num=state["section_improve_count"],
            improved_count=improved_count,
            avg_score_before=state.get("prev_section_avg_score", 0),
            avg_score_after=new_avg,
        )

        return state
    
    def _coder_and_artist_node(self, state: SharedState) -> SharedState:
        """代码生成（同步） + 配图生成（异步后台）

        配图生成耗时长（~400s），但后续节点（dedup/reviewer/humanizer）不依赖图片。
        因此将配图作为后台任务启动，在 assembler 前等待结果。
        """
        logger.info("=== Step 5: 代码生成 + 配图异步启动 ===")

        # 1. 代码生成（同步，很快）
        try:
            state = self.coder.run(state)
        except Exception as e:
            logger.error(f"代码生成失败: {e}")

        code_count = len(state.get('code_blocks', []))
        logger.info(f"代码生成完成: {code_count} 个代码块")

        # 2. 配图生成（后台异步）
        image_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="artist")
        future = image_executor.submit(self.artist.run, state)

        # 将 Future 存到实例字典，而非 state，避免 LangGraph msgpack 序列化失败
        image_task_id = str(uuid.uuid4())
        with self._image_tasks_lock:
            self._image_tasks[image_task_id] = (future, image_executor)
        state['_image_task_id'] = image_task_id
        logger.info("配图生成已异步启动，不阻塞后续流程")

        return state

    def _wait_for_images_node(self, state: SharedState) -> SharedState:
        """等待异步配图生成完成，合并结果到 state"""
        image_task_id = state.pop('_image_task_id', None)
        with self._image_tasks_lock:
            future, executor = self._image_tasks.pop(image_task_id, (None, None)) \
                if image_task_id else (None, None)

        if future is None:
            logger.warning("无配图异步任务，跳过等待")
            return state

        logger.info("=== 等待配图生成完成 ===")
        try:
            result = future.result(timeout=600)  # 最多等 10 分钟
            if isinstance(result, dict):
                if 'section_images' in result:
                    state['section_images'] = result['section_images']
                    logger.info(f"合并 section_images: {len(state['section_images'])} 张")
                if 'images' in result:
                    state['images'] = result['images']

            image_count = len(state.get('images', []))
            logger.info(f"=== 配图生成完成: {image_count} 张图片 ===")

            # 69.05: 记录配图生成结果
            for img in state.get('images', []):
                self.tracker.log_image_generation(
                    image_id=img.get('id', ''),
                    image_type=img.get('render_method', ''),
                    success=True,
                )
        except Exception as e:
            logger.error(f"配图生成失败或超时: {e}")
        finally:
            if executor:
                executor.shutdown(wait=False)

        return state
    
    def _reviewer_node(self, state: SharedState) -> SharedState:
        """质量审核节点"""
        logger.info("=== Step 7: 质量审核 ===")

        # mini 模式：修订后跳过 R2 审核（revision_count 已达上限时，R2 结果不影响路由）
        style = self._get_style(state)
        revision_count = state.get('revision_count', 0)
        if revision_count >= style.max_revision_rounds:
            logger.info(f"[Reviewer] 已达最大修订轮数 ({style.max_revision_rounds})，跳过 R2 审核")
            state['review_approved'] = True
            return state

        state = self.reviewer.run(state)

        # 合并一致性检查发现的问题到 review_issues。
        # 职责边界：consistency_check 只负责全文级问题；只有 high 级问题会推翻最终发布裁决，
        # medium/low 作为记录保留，避免轻微风格问题触发整轮 revision。
        raw_consistency_issues = state.get('thread_issues', []) + state.get('voice_issues', [])
        consistency_issues = [
            {
                **issue,
                'issue_type': issue.get('issue_type') or issue.get('check_type') or 'consistency',
                'source': issue.get('source') or 'consistency_check',
            }
            for issue in raw_consistency_issues
            if issue.get('severity') in ('high', 'medium')
        ][:5]
        if consistency_issues:
            existing = state.get('review_issues', [])
            state['review_issues'] = existing + consistency_issues
            logger.info(f"[Reviewer] 合并一致性检查问题: {len(consistency_issues)} 条")
            if any(i.get('severity') == 'high' for i in consistency_issues):
                state['review_approved'] = False

        # 69.05: 记录审核分数到 Langfuse
        self.tracker.log_review_score(
            score=state.get('review_score', 0),
            round_num=state.get('revision_count', 0),
            summary=f"issues={len(state.get('review_issues', []))} approved={state.get('review_approved', False)}",
        )

        return state
    
    def _revision_node(self, state: SharedState) -> SharedState:
        """修订节点（102.01 迁移：使用 ParallelTaskExecutor）"""
        logger.info("=== Step 7.1: 修订 ===")
        before_count = _get_content_word_count(state)
        state['revision_count'] = state.get('revision_count', 0) + 1

        review_issues = state.get('review_issues', [])
        total_issues = len(review_issues)
        style = self._get_style(state)

        if total_issues == 0:
            logger.info("没有需要修订的问题")
            return state

        if style.revision_strategy == "correct_only":
            self._revision_correct_only(state, review_issues)
        else:
            self._revision_enhance(state, review_issues)

        after_count = _get_content_word_count(state)
        _log_word_count_diff("修订", before_count, after_count)
        return state

    def _revision_correct_only(self, state, review_issues):
        """correct_only 模式：按章节分组，使用 correct_section"""
        section_issues = {}
        for issue in review_issues:
            section_id = issue.get('section_id', '')
            if section_id not in section_issues:
                section_issues[section_id] = []
            section_issues[section_id].append({
                'severity': issue.get('severity', 'medium'),
                'description': issue.get('description', ''),
                'affected_content': issue.get('affected_content', ''),
            })

        tasks = []
        for idx, (section_id, issues) in enumerate(section_issues.items(), 1):
            for section in state.get('sections', []):
                if section.get('id') == section_id:
                    section_title = section.get('title', section_id)
                    progress_info = f"[{idx}/{len(section_issues)}]"
                    tasks.append({
                        "name": f"更正-{section_title}",
                        "fn": self.writer.correct_section,
                        "kwargs": {
                            "original_content": section.get('content', ''),
                            "issues": issues,
                            "section_title": section_title,
                            "progress_info": progress_info,
                        },
                        "_section_id": section_id,
                    })
                    break

        results = self.executor.run_parallel(tasks, config=TaskConfig(
            name="revision_correct", timeout_seconds=120,
        ))

        for i, r in enumerate(results):
            if r.success:
                target_id = tasks[i]["_section_id"]
                for section in state.get('sections', []):
                    if section.get('id') == target_id:
                        section['content'] = r.result
                        break
            else:
                logger.error(f"章节更正失败: {r.error}")

    def _revision_enhance(self, state, review_issues):
        """enhance 模式：按问题逐个修订"""
        tasks = []
        for idx, issue in enumerate(review_issues, 1):
            section_id = issue.get('section_id', '')
            suggestion = issue.get('suggestion', '')

            for section in state.get('sections', []):
                if section.get('id') == section_id:
                    section_title = section.get('title', section_id)
                    progress_info = f"[{idx}/{len(review_issues)}]"
                    tasks.append({
                        "name": f"修订-{section_title}",
                        "fn": self.writer.enhance_section,
                        "kwargs": {
                            "original_content": section.get('content', ''),
                            "vague_points": [{
                                'location': section_title,
                                'issue': issue.get('description', ''),
                                'question': suggestion,
                                'suggestion': '根据审核建议修改',
                            }],
                            "section_title": section_title,
                            "progress_info": progress_info,
                        },
                        "_section_id": section_id,
                    })
                    break

        results = self.executor.run_parallel(tasks, config=TaskConfig(
            name="revision_enhance", timeout_seconds=240,
        ))

        for i, r in enumerate(results):
            if r.success:
                target_id = tasks[i]["_section_id"]
                for section in state.get('sections', []):
                    if section.get('id') == target_id:
                        section['content'] = r.result
                        break
            else:
                logger.error(f"章节修订失败: {r.error}")

    def _cross_section_dedup_node(self, state: SharedState) -> SharedState:
        """41.09 跨章节语义去重节点"""
        if os.environ.get('CROSS_SECTION_DEDUP_ENABLED', 'false').lower() != 'true':
            return state
        sections = state.get('sections', [])
        if len(sections) < 2:
            return state
        logger.info("=== Step 5.5: 跨章节语义去重 ===")
        try:
            from .cross_section_dedup import CrossSectionDeduplicator
            dedup = CrossSectionDeduplicator(llm_client=self.llm)
            state['sections'] = dedup.deduplicate(sections)
        except Exception as e:
            logger.warning(f"[Dedup] 异常，跳过去重: {e}")
        return state

    def _consistency_check_node(self, state: SharedState) -> SharedState:
        """一致性检查节点（102.01 迁移：使用 ParallelTaskExecutor）"""
        sections = state.get('sections', [])
        if len(sections) < 2:
            state['thread_issues'] = []
            state['voice_issues'] = []
            return state

        style = self._get_style(state)
        thread_enabled = self._is_enabled(self._env_thread_check, style.enable_thread_check)
        voice_enabled = self._is_enabled(self._env_voice_check, style.enable_voice_check)

        if not thread_enabled and not voice_enabled:
            state['thread_issues'] = []
            state['voice_issues'] = []
            return state

        logger.info("=== Step 6.5: 一致性检查（叙事 + 语气）===")

        tasks = []
        if thread_enabled:
            tasks.append({"name": "叙事一致性", "fn": self.thread_checker.run, "args": (state,)})
        if voice_enabled:
            tasks.append({"name": "语气一致性", "fn": self.voice_checker.run, "args": (state,)})

        results = self.executor.run_parallel(tasks, config=TaskConfig(
            name="consistency_check", timeout_seconds=120,
        ))

        for r in results:
            if not r.success:
                logger.error(f"[ConsistencyCheck] {r.task_name} 异常: {r.error}")

        if not thread_enabled:
            state['thread_issues'] = []
        if not voice_enabled:
            state['voice_issues'] = []

        thread_count = len(state.get('thread_issues', []))
        voice_count = len(state.get('voice_issues', []))
        logger.info(f"[ConsistencyCheck] 完成: 叙事问题 {thread_count}, 语气问题 {voice_count}")
        return state

    def _get_style(self, state: SharedState) -> StyleProfile:
        """获取当前运行的 StyleProfile（实例级 > state 级 > target_length 推断）"""
        if self.style:
            return self.style
        target_length = state.get('target_length', 'medium')
        return StyleProfile.from_target_length(target_length)

    def _build_config(self, state: dict) -> dict:
        """构建 LangGraph 执行配置，动态计算 recursion_limit"""
        style = self._get_style(state)
        base_nodes = 20  # _build_workflow() 实际节点数，新增节点时需同步更新
        max_loops = (
            style.max_questioning_rounds * 2
            + style.max_revision_rounds * 2
            + 2  # section_evaluate <-> improve
        )
        recursion_limit = base_nodes + max_loops + 5

        return {
            "configurable": {"thread_id": f"blog_{state.get('topic', 'default')}"},
            "recursion_limit": recursion_limit,
        }

    def _is_enabled(self, env_flag: bool, style_flag: bool) -> bool:
        """环境变量 AND StyleProfile 双重开关"""
        return env_flag and style_flag

    def _factcheck_node(self, state: SharedState) -> SharedState:
        """事实核查节点"""
        # mini 模式跳过事实核查（节省 ~280s）
        target_length = state.get('target_length', 'medium')
        if target_length == 'mini':
            logger.info("[FactCheck] mini 模式，跳过事实核查")
            return state
        style = self._get_style(state)
        if not self._is_enabled(self._env_factcheck, style.enable_fact_check):
            logger.info("=== Step 7.3: 事实核查（已禁用，跳过）===")
            return state
        logger.info("=== Step 7.3: 事实核查 ===")
        try:
            return self.factcheck.run(state)
        except Exception as e:
            logger.error(f"[FactCheck] 异常，降级跳过: {e}")
            return state

    def _text_cleanup_node(self, state: SharedState) -> SharedState:
        """确定性文本清理节点（纯正则，零 LLM）"""
        style = self._get_style(state)
        if not self._is_enabled(self._env_text_cleanup, style.enable_text_cleanup):
            logger.info("=== Step 7.4: 文本清理（已禁用，跳过）===")
            return state
        logger.info("=== Step 7.4: 确定性文本清理 ===")
        from utils.text_cleanup import apply_full_cleanup
        total_fixes = 0
        for section in state.get('sections', []):
            content = section.get('content', '')
            if not content:
                continue
            result = apply_full_cleanup(content)
            section['content'] = result['text']
            fixes = result['total_fixes']
            if fixes:
                logger.info(f"  [{section.get('title', '')}] 修复 {fixes} 处: {result['stats']}")
                total_fixes += fixes
        logger.info(f"[TextCleanup] 完成: 共修复 {total_fixes} 处")
        return state

    def _humanizer_node(self, state: SharedState) -> SharedState:
        """去 AI 味节点"""
        style = self._get_style(state)
        if not self._is_enabled(self._env_humanizer, style.enable_humanizer):
            logger.info("=== Step 7.5: 去 AI 味（已禁用，跳过）===")
            return state
        logger.info("=== Step 7.5: 去 AI 味 ===")
        try:
            return self.humanizer.run(state)
        except Exception as e:
            logger.error(f"[Humanizer] 异常，降级使用原始内容: {e}")
            return state

    def _summary_generator_node(self, state: SharedState) -> SharedState:
        """博客导读 + SEO 关键词生成节点"""
        style = self._get_style(state)
        if not self._is_enabled(self._env_summary, style.enable_summary_gen):
            logger.info("=== Step 9: 导读+SEO（已禁用，跳过）===")
            return state
        logger.info("=== Step 9: 导读 + SEO 关键词生成 ===")
        try:
            return self.summary_generator.run(state)
        except Exception as e:
            logger.error(f"[SummaryGenerator] 异常，降级跳过: {e}")
            return state

    def _assembler_node(self, state: SharedState) -> SharedState:
        """文档组装节点"""
        logger.info("=== Step 8: 文档组装 ===")
        return self.assembler.run(state)
    
    def _should_deepen(self, state: SharedState) -> Literal["deepen", "continue"]:
        """判断是否需要深化内容 — 统一用 StyleProfile 控制"""
        count = state.get('questioning_count', 0)
        style = self._get_style(state)
        max_rounds = style.max_questioning_rounds

        if count >= max_rounds:
            logger.info(f"[Deepen] 已达最大轮数 {count}/{max_rounds}，停止深化")
            return "continue"

        if not state.get('all_sections_detailed', True):
            logger.info(f"[Deepen] 第 {count+1}/{max_rounds} 轮深化")
            return "deepen"

        return "continue"

    def _should_continue_questioning(self, state: SharedState) -> Literal["questioner", "section_evaluate"]:
        """深化后判断是否需要继续追问 — 避免已达轮数上限仍执行 questioner"""
        count = state.get('questioning_count', 0)
        style = self._get_style(state)
        max_rounds = style.max_questioning_rounds
        if count >= max_rounds:
            logger.info(f"[Deepen] 深化后已达最大轮数 {count}/{max_rounds}，跳过追问")
            return "section_evaluate"
        return "questioner"

    def _should_check_knowledge(self, state: SharedState) -> Literal["check", "skip"]:
        """mini 模式跳过知识空白检查"""
        target_length = state.get('target_length', 'medium')
        if target_length == 'mini':
            logger.info("[check_knowledge] mini 模式，跳过知识空白检查")
            return "skip"
        return "check"

    def _should_revise(self, state: SharedState) -> Literal["revision", "assemble"]:
        """判断是否需要修订 — 由 StyleProfile 控制"""
        style = self._get_style(state)
        revision_count = state.get('revision_count', 0)

        # 达到最大修订轮数
        if revision_count >= style.max_revision_rounds:
            logger.info(f"已达到最大修订轮数 ({style.max_revision_rounds})，跳过修订")
            return "assemble"

        review_issues = state.get('review_issues', [])

        # 修订问题过滤（high_only 模式）
        if style.revision_severity_filter == "high_only":
            high_issues = [i for i in review_issues if i.get('severity') == 'high']
            if high_issues:
                logger.info(f"[{style.revision_severity_filter}] 只处理 {len(high_issues)} 个 high 级别问题")
                state['review_issues'] = high_issues
                return "revision"
            logger.info(f"[{style.revision_severity_filter}] 无 high 级别问题，跳过修订")
            return "assemble"

        # 完整修订模式
        if not state.get('review_approved', True):
            return "revision"

        logger.info("审核通过或修订完成，进入组装")
        return "assemble"

    def _should_refine_search(self, state: SharedState) -> Literal["search", "continue"]:
        """判断是否需要细化搜索 — 由 StyleProfile 控制"""
        style = self._get_style(state)
        if not style.enable_knowledge_refinement:
            logger.info("知识增强已禁用，跳过")
            return "continue"

        gaps = state.get('knowledge_gaps', [])
        search_count = state.get('search_count', 0)
        max_count = state.get('max_search_count', 5)
        effective_max = min(max_count, int(os.getenv('KNOWLEDGE_REFINE_EFFECTIVE_MAX_ROUNDS', '2')))

        if gaps and search_count < effective_max:
            important_gaps = self._actionable_knowledge_gaps(state)
            if important_gaps:
                logger.info(
                    "检测到 %s 个未闭环 blocking 知识空白，触发细化搜索 (%s/%s)",
                    len(important_gaps), search_count, effective_max,
                )
                return "search"

        logger.info("无需细化搜索，继续到追问阶段")
        return "continue"

    def _run_derivative_skills(self, final_state: Dict[str, Any]) -> Dict[str, Any]:
        """37.14/37.16 运行博客衍生物 Skills（MindMap/Flashcard/StudyNote）"""
        if os.environ.get('SKILL_DERIVATIVES_ENABLED', 'false').lower() != 'true':
            return {}
        try:
            from .skills.executor import SkillExecutor
            from .skills.registry import SkillRegistry
            # 确保 skills 已注册（导入触发 @register 装饰器）
            from .skills import mindmap, flashcard, study_note  # noqa: F401

            executor = SkillExecutor()
            markdown = final_state.get('final_markdown', '')
            if not markdown:
                return {}

            input_data = {"markdown": markdown, "topic": final_state.get('topic', '')}
            results = {}
            for skill_name in SkillRegistry.get_post_process_skills():
                try:
                    result = executor.execute(skill_name, input_data)
                    if result.get('success'):
                        results[skill_name] = result.get('output')
                        logger.info(f"🎯 衍生物 [{skill_name}] 生成完成")
                except Exception as e:
                    logger.warning(f"衍生物 [{skill_name}] 生成失败: {e}")
            return results
        except Exception as e:
            logger.warning(f"衍生物系统初始化失败: {e}")
            return {}

    def _build_draft_from_state(self, state: Optional[Dict[str, Any]], error: str = "") -> Dict[str, Any]:
        """从失败前最后可用 state 构造可审核草稿，避免长任务失败后成果丢失。"""
        if not state:
            return {}

        markdown = (state.get('final_markdown') or '').strip()
        sections = state.get('sections') or []
        if not markdown and sections:
            parts = []
            for section in sections:
                if not isinstance(section, dict):
                    continue
                title = (section.get('title') or '').strip()
                content = (section.get('content') or '').strip()
                if not content:
                    continue
                parts.append(f"## {title}\n\n{content}" if title else content)
            markdown = "\n\n".join(parts).strip()

        if len(markdown) < int(os.getenv('FAILED_DRAFT_MIN_CHARS', '1000')):
            return {}

        topic = state.get('topic') or 'failed_draft'
        draft_id = f"failed_draft_{uuid.uuid4().hex[:10]}"
        draft_path = ''
        try:
            output_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', 'outputs', 'failed_drafts'))
            os.makedirs(output_dir, exist_ok=True)
            safe_topic = ''.join(c if c.isalnum() else '_' for c in str(topic))[:60].strip('_') or 'failed_draft'
            draft_path = os.path.join(output_dir, f"{safe_topic}_{draft_id}.md")
            with open(draft_path, 'w', encoding='utf-8') as f:
                f.write(markdown)
        except Exception:
            logger.warning("[FailedDraft] 保存失败草稿文件失败", exc_info=True)

        return {
            'draft_id': draft_id,
            'draft_path': draft_path,
            'markdown': markdown,
            'outline': state.get('outline') or {'title': topic, 'sections': []},
            'sections_count': len(sections),
            'word_count': len(markdown),
            'error': error,
        }

    def compile(self, checkpointer=None):
        """
        编译工作流
        
        Args:
            checkpointer: 检查点存储 (可选)
        """
        if checkpointer is None:
            checkpointer = MemorySaver()
        
        self.app = self.workflow.compile(checkpointer=checkpointer)
        return self.app
    
    def generate(
        self,
        topic: str,
        article_type: str = "tutorial",
        target_audience: str = "intermediate",
        target_length: str = "medium",
        source_material: str = None,
        on_progress: Callable[[str, str], None] = None,
        user_id: str = "default",
    ) -> Dict[str, Any]:
        """
        生成博客
        
        Args:
            topic: 技术主题
            article_type: 文章类型
            target_audience: 目标受众
            target_length: 目标长度
            source_material: 参考资料
            on_progress: 进度回调
            
        Returns:
            生成结果
        """
        if self.app is None:
            self.compile()

        # 根据 StyleProfile 配置并行执行引擎
        style = StyleProfile.from_target_length(target_length)
        self.executor = ParallelTaskExecutor(enable_parallel=style.enable_parallel)

        # 创建 Token 追踪器并注入 LLMService
        token_tracker = None
        cost_tracker = None
        try:
            import os
            if os.environ.get('TOKEN_TRACKING_ENABLED', 'true').lower() == 'true':
                from utils.token_tracker import TokenTracker
                token_tracker = TokenTracker()
                self.llm.token_tracker = token_tracker
            # 41.08 成本追踪增强
            if os.environ.get('COST_TRACKING_ENABLED', 'false').lower() == 'true':
                from utils.cost_tracker import CostTracker
                cost_tracker = CostTracker()
                self.llm._cost_tracker = cost_tracker
        except Exception:
            pass

        # 创建结构化任务日志
        task_log = None
        try:
            import os as _os
            if _os.environ.get('BLOG_TASK_LOG_ENABLED', 'true').lower() == 'true':
                from .utils.task_log import BlogTaskLog
                task_log = BlogTaskLog(
                    topic=topic,
                    article_type=article_type,
                    target_length=target_length,
                )
                self.task_log = task_log
                # 注入到中间件，自动记录每个节点耗时
                self._task_log_middleware.set_task_log(task_log)
        except Exception:
            pass

        # 创建 ToolManager 并注册现有工具（37.09）
        try:
            from utils.tool_manager import BlogToolManager
            tool_manager = BlogToolManager(task_log=task_log)
            if self.search_service:
                tool_manager.register(
                    "web_search", self.search_service.search,
                    description="搜索互联网获取背景知识", timeout=30,
                )
            self.tool_manager = tool_manager
        except Exception:
            pass

        # 创建初始状态
        initial_state = create_initial_state(
            topic=topic,
            article_type=article_type,
            target_audience=target_audience,
            target_length=target_length,
            source_material=source_material,
            user_id=user_id,
        )

        logger.info(f"开始生成博客: {topic}")
        logger.info(f"  类型: {article_type}, 受众: {target_audience}, 长度: {target_length}")
        
        # 执行工作流
        config = self._build_config(initial_state)
        logger.info(f"[RecursionBudget] limit={config['recursion_limit']}")

        last_state = None
        try:
            final_state = None
            for chunk in self.app.stream(initial_state, config):
                for _, node_state in chunk.items():
                    if isinstance(node_state, dict):
                        last_state = node_state
                        final_state = node_state
            if final_state is None:
                final_state = self.app.invoke(initial_state, config)
            
            logger.info("博客生成完成!")

            # 输出 Token 用量摘要
            token_summary = None
            if token_tracker:
                logger.info(token_tracker.format_summary())
                token_summary = token_tracker.get_summary()

            # 41.08 成本摘要
            cost_summary = None
            if cost_tracker:
                logger.info(cost_tracker.format_summary())
                cost_summary = cost_tracker.get_summary()

            # 完成任务日志
            if task_log:
                task_log.complete(
                    score=final_state.get('review_score', 0),
                    word_count=len(final_state.get('final_markdown', '')),
                    revision_rounds=final_state.get('revision_count', 0),
                )
                if token_summary:
                    task_log.token_summary = token_summary
                try:
                    task_log.save()
                except Exception as save_err:
                    logger.warning(f"任务日志保存失败: {save_err}")
                logger.info(task_log.get_summary())

            final_error = final_state.get('error')
            final_markdown = final_state.get('final_markdown', '') or ''
            section_content_len = sum(
                len((section.get('content') or '').strip())
                for section in (final_state.get('sections') or [])
                if isinstance(section, dict)
            )
            if final_error:
                raise RuntimeError(final_error)
            if not final_markdown.strip() and section_content_len <= 0:
                raise RuntimeError('博客生成失败：最终正文为空')

            result = {
                "success": True,
                "markdown": final_markdown,
                "outline": final_state.get('outline', {}),
                "sections_count": len(final_state.get('sections', [])),
                "images_count": len(final_state.get('images', [])),
                "code_blocks_count": len(final_state.get('code_blocks', [])),
                "review_score": final_state.get('review_score', 0),
                "seo_keywords": final_state.get('seo_keywords', []),
                "social_summary": final_state.get('social_summary', ''),
                "meta_description": final_state.get('meta_description', ''),
                "error": None
            }
            if token_summary:
                result["token_summary"] = token_summary
            if cost_summary:
                result["cost_summary"] = cost_summary

            # 37.14/37.16 博客衍生物生成（Skill 后处理）
            derivatives = self._run_derivative_skills(final_state)
            if derivatives:
                result["derivatives"] = derivatives

            return result
            
        except Exception as e:
            logger.error(f"博客生成失败: {e}", exc_info=True)
            failed_draft = self._build_draft_from_state(last_state, str(e))
            if task_log:
                task_log.fail(str(e))
                try:
                    task_log.save()
                except Exception:
                    pass
            result = {
                "success": False,
                "error": str(e)
            }
            if failed_draft:
                result.update({
                    "markdown": failed_draft.get('markdown', ''),
                    "outline": failed_draft.get('outline', {}),
                    "sections_count": failed_draft.get('sections_count', 0),
                    "word_count": failed_draft.get('word_count', 0),
                    "failed_draft": failed_draft,
                    "draft_available": True,
                })
            else:
                result["markdown"] = ""
            return result
    
    async def generate_stream(
        self,
        topic: str,
        article_type: str = "tutorial",
        target_audience: str = "intermediate",
        target_length: str = "medium",
        source_material: str = None
    ):
        """
        流式生成博客 (异步生成器)
        
        Args:
            topic: 技术主题
            article_type: 文章类型
            target_audience: 目标受众
            target_length: 目标长度
            source_material: 参考资料
            
        Yields:
            生成进度和中间结果
        """
        if self.app is None:
            self.compile()
        
        initial_state = create_initial_state(
            topic=topic,
            article_type=article_type,
            target_audience=target_audience,
            target_length=target_length,
            source_material=source_material
        )

        config = self._build_config(initial_state)
        logger.info(f"[RecursionBudget] limit={config['recursion_limit']}")
        for event in self.app.stream(initial_state, config):
            for node_name, state in event.items():
                yield {
                    "stage": node_name,
                    "state": state
                }

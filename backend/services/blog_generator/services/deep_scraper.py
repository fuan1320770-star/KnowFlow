"""
75.03 DeepScraper — 深度抓取统一入口

两层架构：
1. JinaReader 抓取全文 Markdown（降级 HttpxScraper）
2. LLM 提取与主题相关的关键信息

对搜索结果 Top N URL 进行深度抓取，结果作为高质量素材注入 Writer。
"""
import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, List, Optional
from urllib.parse import urlparse

import requests

logger = logging.getLogger(__name__)

# 已知低质量域名（SEO 垃圾站、内容农场）
LOW_QUALITY_DOMAINS = {
    "csdn.net", "jianshu.com", "360doc.com", "baijiahao.baidu.com",
    "sohu.com", "163.com", "toutiao.com", "zhidao.baidu.com",
    "wenku.baidu.com", "docin.com", "doc88.com",
}

# 高质量域名（优先抓取）
HIGH_QUALITY_DOMAINS = {
    "github.com", "arxiv.org", "openai.com", "anthropic.com",
    "huggingface.co", "pytorch.org", "tensorflow.org",
    "docs.python.org", "developer.mozilla.org",
    "medium.com", "dev.to", "stackoverflow.com",
}


class HttpxScraper:
    """httpx 降级抓取器（带 User-Agent 伪装）"""

    def __init__(self, timeout: int = 20, max_retries: int = 3, base_wait: float = 1.0):
        self.timeout = timeout
        self.max_retries = max_retries
        self.base_wait = base_wait

    def scrape(self, url: str) -> Optional[str]:
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml",
        }
        for attempt in range(self.max_retries):
            try:
                resp = requests.get(url, headers=headers, timeout=self.timeout)
                if resp.status_code == 200 and resp.text.strip():
                    # 简单提取正文（去除 HTML 标签）
                    text = self._html_to_text(resp.text)
                    if text:
                        logger.info(f"httpx 抓取成功: {url} ({len(text)} chars)")
                        return text
            except Exception as e:
                logger.warning(f"httpx 抓取失败 (attempt {attempt + 1}): {e}")
            if attempt < self.max_retries - 1:
                time.sleep(self.base_wait * (2 ** attempt))
        return None

    @staticmethod
    def _html_to_text(html: str) -> str:
        """简单 HTML → 纯文本"""
        # PLACEHOLDER_MORE_CONTENT
        text = re.sub(r'<script[^>]*>.*?</script>', '', html, flags=re.DOTALL)
        text = re.sub(r'<style[^>]*>.*?</style>', '', text, flags=re.DOTALL)
        text = re.sub(r'<[^>]+>', ' ', text)
        text = re.sub(r'\s+', ' ', text).strip()
        return text


class DeepScraper:
    """深度抓取统一入口"""

    def __init__(
        self,
        jina_api_key: str = None,
        llm_service=None,
        timeout: int = 30,
        top_n: int = 3,
        max_workers: int = None,
        extract_mode: str = None,
    ):
        from services.blog_generator.services.jina_reader import JinaReader
        self.jina = JinaReader(api_key=jina_api_key, timeout=timeout)
        self.httpx = HttpxScraper(timeout=timeout)
        self.llm_service = llm_service
        self.top_n = top_n
        self.max_workers = max_workers or int(
            os.environ.get(
                "RESEARCH_PARALLEL_FETCH_WORKERS",
                os.environ.get("DEEP_SCRAPE_MAX_WORKERS", "4"),
            )
        )
        self.max_workers = max(1, min(self.max_workers, 10))
        self.extract_mode = (extract_mode or os.environ.get("DEEP_SCRAPE_EXTRACT_MODE", "none")).lower()
        if self.extract_mode not in {"none", "llm", "goal"}:
            logger.warning("未知 DEEP_SCRAPE_EXTRACT_MODE=%s，回退为 none", self.extract_mode)
            self.extract_mode = "none"

        self.cache = None
        if os.environ.get("RESEARCHER_CACHE_ENABLED", "true").lower() == "true":
            try:
                from services.blog_generator.utils.cache_utils import get_cache_manager
                self.cache = get_cache_manager()
            except Exception as e:
                logger.debug("DeepScraper 缓存不可用: %s", e)

        # Goal-directed extractor (feature toggle, default off)
        self._extractor = None
        goal_enabled = (
            self.extract_mode == "goal"
            or os.environ.get("GOAL_EXTRACTION_ENABLED", "false").lower() == "true"
        )
        if goal_enabled:
            try:
                from services.blog_generator.services.goal_directed_extractor import GoalDirectedExtractor
                self._extractor = GoalDirectedExtractor(llm_service=llm_service)
                logger.info("Goal-directed extraction enabled")
            except Exception as e:
                logger.warning(f"GoalDirectedExtractor init failed: {e}")

    def scrape_top_n(
        self,
        results: List[Dict],
        topic: str,
        n: int = None,
        goal: str = None,
    ) -> List[Dict]:
        """对搜索结果 Top N 进行深度抓取 + LLM 提取（并行）

        Args:
            results: search results
            topic: research topic
            n: max URLs to scrape
            goal: specific extraction goal (used by GoalDirectedExtractor)
        """
        n = n or self.top_n
        selected = self._select_urls(results, n)
        if not selected:
            return []

        effective_goal = goal or f"收集与「{topic}」相关的关键技术信息、核心概念和实践案例"

        def _process_one(item: Dict) -> Optional[Dict]:
            url = item.get("url", "")
            cached = self._get_cached(url, topic, effective_goal)
            if cached:
                return cached

            full_text = self._scrape_single(url)
            if not full_text:
                return None

            # 显式 llm 模式优先；否则只要 Goal 提取器已启用（extract_mode=goal 或 GOAL_EXTRACTION_ENABLED=true）就走目标导向提取
            if self.extract_mode == "llm":
                extracted = self._extract_info(full_text, topic)
                result = {
                    "url": url,
                    "title": item.get("title", ""),
                    "full_text": full_text,
                    "extracted_info": extracted,
                }
            elif self._extractor:
                extraction = self._extractor.extract(full_text, effective_goal)
                result = {
                    "url": url,
                    "title": item.get("title", ""),
                    "rational": extraction.rational,
                    "evidence": extraction.evidence,
                    "summary": extraction.summary,
                    "extraction_success": extraction.success,
                    "full_text_length": len(full_text),
                }
            else:
                # 低 token 成本模式：只做 IO 抓取 + 本地截断，不对每个 URL 再调用 LLM。
                result = {
                    "url": url,
                    "title": item.get("title", ""),
                    "summary": self._select_relevant_chunks(
                        full_text,
                        topic=topic,
                        title=item.get("title", ""),
                        max_chars=int(os.environ.get("DEEP_SCRAPE_RAW_MAX_CHARS", "8000")),
                    ),
                    "full_text_length": len(full_text),
                    "extraction_success": True,
                    "extract_mode": "none",
                }

            self._set_cached(url, topic, effective_goal, result)
            return result

        enriched_by_url = {}
        worker_count = min(n, self.max_workers)
        logger.info(
            "URL 并行抓取启动: selected=%s, workers=%s, extract_mode=%s",
            len(selected), worker_count, self.extract_mode,
        )
        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            futures = {executor.submit(_process_one, item): item for item in selected}
            for future in as_completed(futures):
                try:
                    result = future.result()
                    if result:
                        enriched_by_url[result.get("url", "")] = result
                except Exception as e:
                    url = futures[future].get("url", "")
                    logger.warning(f"深度抓取并行任务失败 [{url}]: {e}")

        enriched = [enriched_by_url.get(item.get("url", "")) for item in selected]
        enriched = [item for item in enriched if item]
        logger.info(f"深度抓取完成: {len(enriched)}/{len(selected)} 成功（并行模式）")
        return enriched

    def _get_cached(self, url: str, topic: str, goal: str) -> Optional[Dict]:
        if not self.cache or not url:
            return None
        return self.cache.get(
            "deep_scrape_url",
            url=url,
            topic=topic,
            goal=goal,
            extract_mode=self.extract_mode,
        )

    def _set_cached(self, url: str, topic: str, goal: str, result: Dict) -> None:
        if not self.cache or not url or not result:
            return
        self.cache.set(
            "deep_scrape_url",
            result,
            url=url,
            topic=topic,
            goal=goal,
            extract_mode=self.extract_mode,
        )

    def _select_urls(self, results: List[Dict], n: int) -> List[Dict]:
        """筛选 Top N 高质量 URL"""
        if not results:
            return []

        # 过滤低质量 URL
        filtered = [r for r in results if not self._is_low_quality_url(r.get("url", ""))]

        # 按质量排序：高质量域名优先
        def quality_score(r):
            domain = urlparse(r.get("url", "")).netloc.lower()
            base = domain.lstrip("www.")
            if any(hq in base for hq in HIGH_QUALITY_DOMAINS):
                return 0  # 最高优先
            return 1

        filtered.sort(key=quality_score)
        return filtered[:n]

    def _is_low_quality_url(self, url: str) -> bool:
        """检查是否为低质量 URL"""
        if not url:
            return True
        domain = urlparse(url).netloc.lower().lstrip("www.")
        return any(lq in domain for lq in LOW_QUALITY_DOMAINS)

    def _scrape_single(self, url: str) -> Optional[str]:
        """抓取单个 URL（Jina → httpx 降级）"""
        # 先尝试 Jina
        text = self.jina.scrape(url)
        if text:
            return text

        # 降级到 httpx
        logger.info(f"Jina 失败，降级 httpx: {url}")
        return self.httpx.scrape(url)

    def _extract_info(self, full_text: str, topic: str) -> str:
        """使用 LLM 从全文提取与主题相关的信息"""
        truncated = self._truncate(full_text, max_chars=40000)

        if not self.llm_service:
            # 无 LLM 时返回截断后的原文
            return truncated

        prompt = (
            f"从以下文章中提取与「{topic}」相关的关键信息。"
            f"只保留与主题直接相关的内容，去除无关信息。"
            f"输出精炼的要点摘要（中文，500-1500 字）。\n\n"
            f"---\n{truncated}\n---"
        )
        try:
            result = self.llm_service.chat(
                [{"role": "user", "content": prompt}],
                caller="deep_scraper",
            )
            return result or truncated
        except Exception as e:
            logger.warning(f"LLM 提取失败: {e}")
            return truncated

    @staticmethod
    def _truncate(text: str, max_chars: int = 40000) -> str:
        """智能截断"""
        if len(text) <= max_chars:
            return text
        return text[:max_chars]

    def _select_relevant_chunks(
        self,
        text: str,
        topic: str = "",
        title: str = "",
        max_chars: int = 8000,
    ) -> str:
        """低 token 成本的本地相关片段选择。

        不调用 LLM。先清理网页噪声，再按段落/标题切块，最后根据主题词和标题词打分，
        选择最相关的片段拼接到 max_chars 以内。相比前缀截断，更容易保留正文中与主题相关的部分。
        """
        cleaned = self._clean_text(text)
        if len(cleaned) <= max_chars:
            return cleaned

        chunks = self._chunk_text(cleaned)
        if not chunks:
            return self._truncate(cleaned, max_chars=max_chars)

        query_terms = self._tokenize_for_relevance(f"{topic} {title}")
        if not query_terms:
            return self._truncate(cleaned, max_chars=max_chars)

        scored = []
        for idx, chunk in enumerate(chunks):
            score = self._score_chunk(chunk, query_terms, idx)
            if score > 0:
                scored.append((score, idx, chunk))

        if not scored:
            return self._truncate(cleaned, max_chars=max_chars)

        # 选高相关 chunk，同时保留原文顺序，避免拼接后逻辑乱。
        scored.sort(key=lambda item: item[0], reverse=True)
        selected = []
        total = 0
        max_chunks = int(os.environ.get("DEEP_SCRAPE_MAX_CHUNKS", "8"))
        for _, idx, chunk in scored[:max_chunks * 2]:
            chunk_len = len(chunk)
            if total + chunk_len > max_chars and selected:
                continue
            selected.append((idx, chunk))
            total += chunk_len
            if total >= max_chars:
                break
            if len(selected) >= max_chunks:
                break

        selected.sort(key=lambda item: item[0])
        result = "\n\n".join(chunk for _, chunk in selected)
        return self._truncate(result, max_chars=max_chars)

    @staticmethod
    def _clean_text(text: str) -> str:
        text = text or ""
        # 去掉常见 Markdown/网页噪声行。
        noise_patterns = [
            r"^\s*(目录|导航|上一篇|下一篇|相关推荐|相关阅读|版权声明|免责声明|广告|登录|注册|关注|分享|点赞|收藏|评论)\s*$",
            r"^\s*(Copyright|All rights reserved|Subscribe|Sign in|Log in|Share|Follow)\b.*$",
            r"^\s*\[.*?\]\(.*?\)\s*$",
        ]
        cleaned_lines = []
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line:
                cleaned_lines.append("")
                continue
            if any(re.search(pattern, line, flags=re.IGNORECASE) for pattern in noise_patterns):
                continue
            if len(line) <= 2:
                continue
            cleaned_lines.append(line)
        cleaned = "\n".join(cleaned_lines)
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
        cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
        return cleaned.strip()

    @staticmethod
    def _chunk_text(text: str, target_chars: int = 900, max_chars: int = 1400) -> List[str]:
        paragraphs = [p.strip() for p in re.split(r"\n\s*\n+", text) if p.strip()]
        chunks = []
        current = []
        current_len = 0

        for para in paragraphs:
            if len(para) > max_chars:
                if current:
                    chunks.append("\n\n".join(current))
                    current = []
                    current_len = 0
                for start in range(0, len(para), max_chars):
                    piece = para[start:start + max_chars].strip()
                    if piece:
                        chunks.append(piece)
                continue

            if current and current_len + len(para) > target_chars:
                chunks.append("\n\n".join(current))
                current = [para]
                current_len = len(para)
            else:
                current.append(para)
                current_len += len(para)

        if current:
            chunks.append("\n\n".join(current))
        return chunks

    @staticmethod
    def _tokenize_for_relevance(text: str) -> List[str]:
        raw = (text or "").lower()
        tokens = re.findall(r"[\u4e00-\u9fff]{2,}|[a-zA-Z][a-zA-Z0-9_+#.-]{1,}", raw)
        stopwords = {
            "about", "with", "from", "this", "that", "what", "when", "where", "which",
            "blog", "article", "guide", "tutorial", "的博客", "文章", "教程", "指南",
            "关于", "以及", "如何", "什么", "为什么", "一个", "一种", "实现",
        }
        result = []
        seen = set()
        for token in tokens:
            token = token.strip(" -_.,，。:：;；()（）[]【】")
            if not token or token in stopwords or len(token) < 2:
                continue
            if token not in seen:
                seen.add(token)
                result.append(token)
        return result[:24]

    @staticmethod
    def _score_chunk(chunk: str, query_terms: List[str], idx: int) -> float:
        lowered = chunk.lower()
        score = 0.0
        for term in query_terms:
            count = lowered.count(term.lower())
            if count:
                # 多次出现有帮助，但做轻微饱和，避免关键词堆砌片段过度得分。
                score += min(count, 4) * (2.0 if len(term) >= 4 else 1.2)

        # 标题/小标题块更可能是正文结构核心。
        if re.search(r"(^|\n)\s{0,3}#{1,4}\s+", chunk):
            score += 2.0

        # 代码、列表、数字常常是技术文章里的高价值信息。
        if "```" in chunk or re.search(r"(^|\n)\s*[-*]\s+", chunk):
            score += 1.0
        if re.search(r"\d+(\.\d+)?\s*(ms|秒|分钟|%|倍|qps|rps|mb|gb|kb)", chunk, flags=re.IGNORECASE):
            score += 1.5

        # 稍微偏好靠前正文，但权重很低，防止退化为前缀截断。
        score += max(0, 1.0 - idx * 0.08)
        return score

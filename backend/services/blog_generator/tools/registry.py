"""
ToolRegistry — 配置驱动的工具注册表

移植自 DeerFlow 的 resolve_variable + ToolConfig 模式。

职责：
1. 从 YAML 加载工具声明
2. 通过反射加载工具实例
3. 按组过滤工具
4. 支持运行时重载
"""

import logging
import os
from importlib import import_module
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from .base import BaseCrawlTool, BaseSearchTool

logger = logging.getLogger(__name__)


class ToolConfig:
    """工具配置项"""

    def __init__(self, name: str, group: str, use: str, **extra):
        self.name = name
        self.group = group
        self.use = use
        self.extra = extra  # max_results, api_key, timeout 等

    @property
    def policy(self) -> Dict[str, Any]:
        """工具调用策略（policy / required_in / fail_open / capabilities / args_schema）。"""
        from .invoke import tool_policy_for

        merged = tool_policy_for(self.name, self.group)
        for key in ("policy", "required_in", "fail_open", "capabilities", "args_schema"):
            if key in self.extra:
                merged[key] = self.extra[key]
        return merged


class ToolRegistry:
    """
    配置驱动的工具注册表

    从 YAML 加载工具声明，通过反射实例化，按组过滤。
    """

    def __init__(self):
        self._tools: Dict[str, Any] = {}
        self._configs: Dict[str, ToolConfig] = {}
        self._groups: Dict[str, List[str]] = {}
        self._config_path: Optional[str] = None
        self._policies: Dict[str, Any] = {}

    def load_from_yaml(self, config_path: str = None) -> None:
        """从 YAML 文件加载工具配置"""
        if config_path is None:
            config_path = self._config_path or os.environ.get(
                "VIBE_BLOG_TOOL_CONFIG",
                os.path.join(
                    os.path.dirname(__file__), "..", "..", "..", "tool_config.yaml"
                ),
            )
        self._config_path = config_path

        path = Path(config_path)
        if not path.exists():
            logger.warning(f"工具配置文件不存在: {config_path}")
            return

        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}

        # 解析环境变量
        data = self._resolve_env_vars(data)

        # 加载工具组
        for group in data.get("tool_groups", []):
            self._groups.setdefault(group["name"], [])
        self._policies = {
            "default": data.get("tool_policies", {}).get("default", {}),
            "overrides": data.get("tool_overrides", {}) or {},
        }

        # 加载工具
        for tool_data in data.get("tools", []):
            tool_data = dict(tool_data)  # 避免修改原始数据
            name = tool_data.pop("name")
            group = tool_data.pop("group")
            use = tool_data.pop("use")
            config = ToolConfig(name=name, group=group, use=use, **tool_data)
            self._configs[name] = config
            self._groups.setdefault(group, []).append(name)

            # 反射加载
            try:
                tool = self._resolve_variable(use, config)
                self._tools[name] = tool
                logger.info(f"工具加载成功: {name} ({use})")
            except Exception as e:
                logger.error(f"工具加载失败: {name} ({use}): {e}")

    def _resolve_variable(self, variable_path: str, config: ToolConfig) -> Any:
        """反射加载工具（移植自 DeerFlow resolve_variable）"""
        module_path, variable_name = variable_path.rsplit(":", 1)
        module = import_module(module_path)
        tool_class_or_instance = getattr(module, variable_name)

        # 如果是类，用 config.extra 实例化
        if isinstance(tool_class_or_instance, type):
            return tool_class_or_instance(**config.extra)
        # 如果是实例，注入配置
        if hasattr(tool_class_or_instance, "configure"):
            tool_class_or_instance.configure(config.extra)
        return tool_class_or_instance

    def _resolve_env_vars(self, data: Any) -> Any:
        """递归解析 $ENV_VAR 引用"""
        if isinstance(data, str) and data.startswith("$"):
            return os.getenv(data[1:], "")
        elif isinstance(data, dict):
            return {k: self._resolve_env_vars(v) for k, v in data.items()}
        elif isinstance(data, list):
            return [self._resolve_env_vars(item) for item in data]
        return data

    # ===== 查询接口 =====

    def get_tool(self, name: str) -> Optional[Any]:
        """按名称获取工具"""
        return self._tools.get(name)

    def get_tools_by_group(self, group: str) -> List[Any]:
        """按组获取工具列表"""
        names = self._groups.get(group, [])
        return [self._tools[n] for n in names if n in self._tools]

    def get_search_tools(self) -> List[BaseSearchTool]:
        """获取所有搜索工具"""
        return self.get_tools_by_group("search")

    def get_crawl_tools(self) -> List[BaseCrawlTool]:
        """获取所有爬虫工具"""
        return self.get_tools_by_group("crawl")

    def get_available_search_tools(self) -> List[BaseSearchTool]:
        """获取所有可用的搜索工具（API Key 已配置）"""
        return [t for t in self.get_search_tools() if t.is_available()]

    def get_tool_config(self, name: str) -> Optional[ToolConfig]:
        """获取工具配置"""
        return self._configs.get(name)

    def get_policy(self, name: str) -> Dict[str, Any]:
        """解析工具策略：工具自身 extra → tool_overrides → tool_policies.default → 内置默认。"""
        from .invoke import tool_policy_for

        config = self._configs.get(name)
        group = config.group if config else ""
        policy = tool_policy_for(name, group)
        default = (self._policies.get("default") or {}).get(group or "search")
        if isinstance(default, dict):
            policy.update(default)
        override = (self._policies.get("overrides") or {}).get(name)
        if isinstance(override, dict):
            policy.update(override)
        if config is not None:
            for key in ("policy", "required_in", "fail_open", "capabilities", "args_schema"):
                if key in config.extra:
                    policy[key] = config.extra[key]
        return policy

    def execute(
        self,
        name: str,
        args: Dict[str, Any],
        *,
        task_id: str = "",
        step: str = "",
        attempts: int = 3,
    ) -> Dict[str, Any]:
        """
        执行一个注册工具调用：参数校验 → 幂等/审计（tool_calls）→ 重试 → 返回统一结果。
        """
        from .invoke import run_tool_with_retry

        tool = self._tools.get(name)
        if tool is None:
            return {"ok": False, "result": None, "cached": False, "status": "missing", "error": f"未知工具: {name}"}
        policy = self.get_policy(name)
        if isinstance(tool, BaseCrawlTool):
            fn = lambda a: tool.scrape(a["url"])
            expected = "crawl"
        else:
            fn = lambda a: tool.search(a["query"], max_results=a.get("max_results", 5))
            expected = "search"
        return run_tool_with_retry(
            tool=name,
            task_id=task_id,
            step=step,
            args=args,
            fn=fn,
            attempts=attempts,
            schema=policy.get("args_schema"),
            expected=expected,
            fail_open=policy.get("fail_open", True),
            auto_fix=(policy.get("policy") == "required"),
        )

    def list_tools(self) -> List[str]:
        """列出所有已加载工具名"""
        return list(self._tools.keys())

    def reload(self) -> None:
        """重新加载配置"""
        self._tools.clear()
        self._configs.clear()
        self._groups.clear()
        self.load_from_yaml()


# ===== 全局单例 =====

_registry: Optional[ToolRegistry] = None


def get_tool_registry() -> ToolRegistry:
    """获取工具注册表单例"""
    global _registry
    if _registry is None:
        _registry = ToolRegistry()
        _registry.load_from_yaml()
    return _registry


def reset_tool_registry() -> None:
    """重置注册表（测试用）"""
    global _registry
    _registry = None

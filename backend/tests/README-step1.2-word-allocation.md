# Step 1.2 字数分配规则 — E2E 测试说明

## 一、需求目标

在 `planner.j2` 模板中新增**字数分配规则**，让 Planner Agent 按 `narrative_role` 推荐比例为每章分配目标字数（`target_words`），确保总和等于目标字数。

## 二、测试文件

**文件**: `backend/tests/test_70_1_2_word_allocation_e2e.py`

**对齐方案文档**: `knowflow-plan-方案/70.1.2. Step1.2-字数分配规则.md`

## 三、运行方式

### 3.1 前置条件

确保前后端服务已启动：

```bash
bash docker/start-local.sh
```

### 3.2 运行测试

```bash
# 1. 有头模式（可看到浏览器操作）
cd backend && python tests/test_70_1_2_word_allocation_e2e.py --headed

# 2. 无头模式（默认，后台运行）
cd backend && python tests/test_70_1_2_word_allocation_e2e.py

# 3. API 模式（不启动浏览器，直接调用 API）
cd backend && python tests/test_70_1_2_word_allocation_e2e.py --api-only

# 4. 运行单个用例
cd backend && python tests/test_70_1_2_word_allocation_e2e.py --headed --cases 1

# 5. 运行指定用例
cd backend && python tests/test_70_1_2_word_allocation_e2e.py --headed --cases 1,3
```

## 四、测试用例

| 用例 | 主题 | target_length | 期望总字数 | 验证点 |
|------|------|--------------|-----------|--------|
| 1 | 什么是 RAG | mini | 2000 字 | 字段完整性 + 总和准确性 |
| 2 | 手把手搭建 RAG 系统 | medium | 6000 字 | 字段完整性 + 总和准确性 |
| 3 | 10 个 RAG 性能优化技巧 | long | 10000 字 | 字段完整性 + 总和准确性 |

## 五、验证内容

### A表 — 字段检查（3项）

| 检查项 | 通过标准 |
|--------|---------|
| A1: 每个 section 有 `target_words` 字段 | 整数，> 0 |
| A2: 所有 `target_words` 为正整数 | 无负数或 0 |
| A3: 字数总和准确性 | 与总目标字数误差 ≤10% |

### B表 — 合理性检查（3项）

| 检查项 | 通过标准 |
|--------|---------|
| B1: 最大章节字数 ≤ 总字数 40% | 避免单章过长 |
| B2: 最小章节字数 ≥ 200 字 | 避免章节过短 |
| B3: 字数分配与 narrative_role 匹配 | 至少 60% 章节符合推荐比例 |

### narrative_role 推荐比例

| narrative_role | 推荐比例 | 说明 |
|---------------|---------|------|
| hook | 10-15% | 引子章节，快速吸引注意力 |
| what | 15-20% | 概念定义，需要充分解释 |
| why | 10-15% | 动机说明，适中篇幅 |
| how | 25-35% | 操作步骤，核心内容，篇幅最大 |
| deep_dive | 20-30% | 深入原理，需要详细展开 |
| compare | 15-20% | 对比分析，需要充分论证 |
| verify | 10-15% | 验证测试，适中篇幅 |
| summary | 5-10% | 总结章节，简洁收尾 |

## 六、通过标准

| 维度 | 通过条件 |
|------|---------|
| **字段完整性** | 3 个主题全部输出 `target_words` |
| **总和准确** | 3 个主题的字数总和误差均 ≤10% |
| **比例合理** | 至少 2/3 主题的字数分配符合推荐比例 |

## 七、技术实现

### 7.1 测试架构

```
Playwright 浏览器
    → 注入 SSE Hook JS（拦截 EventSource）
    → 使用 e2e_utils.run_playwright_generation()
    → 输入主题 + 选择长度
    → 点击生成按钮
    → 等待 outline_complete 事件
    → 验证 target_words 字段
    → 取消任务
```

### 7.2 复用 e2e_utils

本测试复用了 `e2e_utils.py` 中的共享工具：

- `SSE_HOOK_JS`: EventSource 代理脚本
- `run_playwright_generation()`: 通用前端交互流程
- `cancel_task()`: 取消任务工具函数

### 7.3 验证逻辑

```python
# A表：字段检查
field_results = validate_field_completeness(outline, expected_total_words)

# B表：合理性检查
ratio_results = validate_allocation_ratios(outline, expected_total_words)

# 判定通过/失败
passed = (
    field_results["has_target_words"] and
    field_results["all_positive"] and
    field_results["sum_accuracy"] and
    ratio_results["max_section_ok"] and
    ratio_results["min_section_ok"]
)
```

## 八、输出示例

```
============================================================
📊 Step 1.2 字数分配规则 E2E 验证汇总
============================================================
  ✅ 用例 1: 什么是 RAG
      实际字数: 2000, 期望: 2000
  ✅ 用例 2: 手把手搭建 RAG 系统
      实际字数: 6000, 期望: 6000
  ✅ 用例 3: 10 个 RAG 性能优化技巧
      实际字数: 10000, 期望: 10000

────────────────────────────────────────────────────────────
  通过标准（对齐 70.1.2 验证方案）：
    ✅ 字段完整性: 3/3 主题通过（要求全部）
    ✅ 总和准确: 3/3 主题误差 ≤10%（要求全部）
    ✅ 比例合理: 3/3 主题符合比例（要求 ≥2）
────────────────────────────────────────────────────────────
  🎉 总体判定：通过
============================================================
```

## 九、常见问题

### 9.1 Playwright 未安装

**现象**: 提示 `Playwright 未安装，回退到 API E2E 模式`

**解决**:
```bash
pip install playwright
playwright install chromium
```

### 9.2 前端未启动

**现象**: 测试卡在 "打开首页" 步骤

**解决**: 确保前端服务运行在 `http://localhost:5173`
```bash
cd frontend && npm run dev
```

### 9.3 后端未启动

**现象**: API 调用失败

**解决**: 确保后端服务运行在 `http://localhost:5001`
```bash
cd backend && python app.py
```

### 9.4 字数总和误差过大

**现象**: A3 检查失败，误差 > 10%

**可能原因**:
- planner.j2 中的字数分配规则描述不够清晰
- LLM 数学能力不足

**排查方式**:
- 检查 planner.j2 中是否有 "总和必须等于 X" 的强约束
- 查看 outline JSON 中各章节的 target_words 分配

### 9.5 比例不合理

**现象**: B3 检查失败，字数分配与 narrative_role 不匹配

**可能原因**:
- planner.j2 中的比例表描述不够清晰
- 缺少具体数字示例

**排查方式**:
- 检查 planner.j2 中是否有比例表和示例
- 查看具体哪些章节的比例超出范围

## 十、与 Step 1.1 的关系

Step 1.2 依赖 Step 1.1 的 `narrative_role` 字段：

```
Step 1.1: 叙事流设计
    → 输出 narrative_mode, narrative_flow, narrative_role

Step 1.2: 字数分配规则
    → 根据 narrative_role 分配 target_words
    → 确保总和等于目标字数
```

因此，运行 Step 1.2 测试前，需要确保 Step 1.1 已经实现并通过测试。

## 十一、提交信息

```bash
git add backend/tests/test_70_1_2_word_allocation_e2e.py
git commit -m "test(planner): add E2E test with Playwright for word allocation

- Use Playwright for real browser automation (with --headed/--api-only modes)
- Test field completeness (A表): target_words existence and sum accuracy
- Test allocation ratios (B表): max/min constraints and role-based ratios
- Support 3 test cases: mini (2000字), medium (6000字), long (10000字)
- Reuse e2e_utils for SSE hook and frontend interaction
- Ref: 70.1.2 Step1.2-字数分配规则.md

Co-Authored-By: Claude Sonnet 4.5 <noreply@anthropic.com>"
```

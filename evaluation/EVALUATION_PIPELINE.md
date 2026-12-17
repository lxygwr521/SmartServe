# SmartServe 端到端评测体系 —— 完整链路分析

> 对应代码：[evaluator.py](evaluator.py)，关联模块：`core/intent_recognizer.py`、`agents/agent_orchestrator.py`、`api/main.py`

---

## 一、整体架构概览

评测体系由 **三层、五模块** 构成，入口为 FastAPI 的 `POST /eval/run`：

```
POST /eval/run  (api/main.py)
       │
       ▼
EndToEndEvaluator.run()                     ← evaluation/evaluator.py（主评测器）
       │
       ├─ Phase 1: IntentEvaluator.evaluate()
       │      └─ IntentRecognizer.recognize()    ← core/intent_recognizer.py（意图分类）
       │
       ├─ Phase 2: _evaluate_dialog_case()
       │      ├─ AgentOrchestrator.run()          ← agents/agent_orchestrator.py（回复生成）
       │      │      └─ BaseAgent 子类（General / Technical / Billing）
       │      └─ LLMJudge.judge()                 ← evaluator.py（LLM 评分）
       │
       ├─ Phase 3: _detect_regressions()          ← 回归检测（vs 基线）
       └─ Phase 4: _recommendations()             ← 优化建议生成
```

---

## 二、核心数据结构

评测链路中的数据载体，定义在 [evaluator.py:35-77](evaluator.py#L35-L77)：

| 结构 | 职责 | 关键字段 |
|------|------|----------|
| `IntentTestCase` | 意图识别的一条测试样本 | `message`（用户输入）、`expected_intent`（标注真值）、`context`（可选的额外上下文） |
| `QualityScores` | LLM Judge 对单条回复的四维评分 | `relevance` / `accuracy` / `completeness` / `helpfulness`（均为 0.0~1.0 浮点）；`overall` 属性取四者均值 |
| `EvalResult` | 单条测试的执行结果 | `test_id`、`passed`（布尔）、`scores`（各维度分数字典）、`detail`（可读摘要）、`metadata`（自由扩展） |
| `EvalReport` | 一次完整评测的聚合报告 | `timestamp`、`total` / `passed` 计数、`pass_rate`、`avg_scores`、`regressions`（退化列表）、`recommendations`（优化建议）、`results`（全部 EvalResult） |

**数据流向：**
```
IntentTestCase[] ──→ IntentEvaluator ──→ EvalResult (test_id="intent_recognition")
                                                      │
dialog_cases[] ────→ _evaluate_dialog_case() ──→ EvalResult[] (test_id="dialog_N" / "dialog_N_turn_M")
                                                      │
                                                      ▼
                                              EvalReport（聚合 + 回归 + 建议）
```

---

## 三、评测四阶段详解

### Phase 1：意图识别准确率评测

**入口：** `IntentEvaluator.evaluate()`（[行 158-206](evaluator.py#L158-L206)）

**流程：**
1. 遍历所有 `IntentTestCase`，对每条消息调用 `IntentRecognizer.recognize(message)`
2. 获取预测意图 `predicted.intent.value`，与 `expected_intent` 比较
3. 纯 Python 计算指标（不依赖 sklearn）：
   - **Accuracy** = correct / total
   - **Per-class** Precision / Recall / F1（逐类统计 TP/FP/FN）
   - **Macro-F1** = 各类 F1 的算术平均
4. 通过标准：accuracy ≥ 0.75（`PASS_THRESHOLD`）

**底层 IntentRecognizer 三路融合策略**（来自 `core/intent_recognizer.py`）：

| 路径 | 权重 | 原理 |
|------|------|------|
| LLM 语义理解 | 70% | Few-shot prompt → Claude 返回 JSON（intent/confidence/reasoning） |
| Embedding 向量相似度 | 20% | 输入文本 vs 预置模板的余弦相似度（远程不可用时回退到字符 n-gram hash） |
| 关键词模式匹配 | 10% | 同步正则/关键词匹配，零延迟快速通道 |

> 使用第三方 API（设置了 `ANTHROPIC_BASE_URL`）时 Embedding 路径禁用，权重调整为 LLM 85% / Pattern 15%。

**输出示例：**
```json
{
  "accuracy": 0.875,
  "macro_f1": 0.862,
  "per_class": {
    "query":   {"precision": 0.90, "recall": 0.90, "f1": 0.90},
    "billing": {"precision": 0.85, "recall": 0.85, "f1": 0.85}
  },
  "total": 8, "correct": 7
}
```

---

### Phase 2：对话质量评测（LLM-as-Judge）

**入口：** `_evaluate_dialog_case()`（[行 321-376](evaluator.py#L321-L376)）

这是评测体系的核心创新点。传统人工评测成本高、主观性强，LLM-as-Judge 实现了**可规模化、可重复**的自动评测。

**流程（逐轮评测）：**

```
For each dialog_case:
  For each turn:
    1. 构建 Orchestrator Request
       - message:  当前轮用户问题
       - user_id / conv_id: 评测专用 ID
       - context:  历史对话上下文（前几轮 user/assistant 消息）
       - history:  最近 6 条消息
    2. 调用 AgentOrchestrator.run(request)
       → 走完整 Agent 链路（意图识别 → 路由 → 专家 Agent → 回复）
       → 获得 actual_answer
    3. 调用 LLMJudge.judge(question, actual_answer)
       → Claude 从四维度打分（temperature=0.0 保证可重复）
    4. 将本轮 QA 追加到 history，影响下一轮
```

**支持两种对话模式：**

| 模式 | 输入格式 | 示例 |
|------|----------|------|
| 单轮 | `{"question": "..."}` | `{"question": "我的订单还没到"}` |
| 多轮 | `{"turns": ["turn1", "turn2", ...]}` | `{"turns": ["你好我想退款", "订单号#12345", "多久到账？"]}` |

**LLMJudge 工作原理**（[行 80-153](evaluator.py#L80-L153)）：
- 使用结构化的 Judge Prompt，要求 Claude 以 JSON 返回四个 0.0~1.0 的分数
- `temperature=0.0` 保证确定性
- JSON 解析失败时回退到 0.5（`judge_failed=True`）
- `_clean_text()` 过滤 Unicode 代理字符，防止 API 编码失败

**通过标准：** `QualityScores.overall`（四维均值）≥ 0.75

---

### Phase 3 & 4：回归检测与优化建议（[行 302-305](evaluator.py#L302-L305)）

**回归检测** (`_detect_regressions`, [行 393-407](evaluator.py#L393-L407))：
- 将当前 `avg_scores` 与上一次评测报告（内存中 `_history[-1]`，或磁盘上 `baseline.json`）逐指标对比
- 退化超过 5%（相对变化 < -5%）的指标被标记为回归
- 每个回归以格式 `"{metric}: {prev} → {current} (退化 X%)"` 记录

**优化建议** (`_recommendations`, [行 409-425](evaluator.py#L409-L425))：

| 触发条件 | 建议 |
|----------|------|
| intent_accuracy < 90% | 增加 Few-shot 示例，或对低 F1 意图类别补充训练数据 |
| relevance < 0.75 | 检查 Agent system_prompt，确保聚焦用户问题 |
| completeness < 0.75 | Agent 可能过早结束回答，要求提供完整方案 |
| helpfulness < 0.75 | 回答可能过于抽象，要求给出具体操作步骤 |
| 全部达标 | "所有指标均达标，继续保持" |

---

## 四、完整数据流（从 HTTP 请求到 JSON 响应）

```
1. POST /eval/run
   Body（可选）: { "intent_cases": [...], "dialog_cases": [...] }
   未提供时使用 DEFAULT_INTENT_CASES（8条）+ DEFAULT_DIALOG_CASES（5条，含1个多轮）
                              │
2. EndToEndEvaluator.run(intent_cases, dialog_cases)
                              │
   ┌──────────────────────────┼──────────────────────────┐
   │ Phase 1                  │ Phase 2                  │
   │ IntentEvaluator          │ Per dialog case:         │
   │                          │   AgentOrchestrator       │
   │  ┌─────────────────┐     │   ┌──────────────────┐   │
   │  │ IntentRecognizer │     │   │ 1. recognize()   │   │
   │  │  ├─ LLM (70%)    │     │   │ 2. route()       │   │
   │  │  ├─ Embed (20%)  │     │   │ 3. execute()     │   │
   │  │  └─ Pattern(10%) │     │   │    ├─ General     │   │
   │  └─────────────────┘     │   │    ├─ Technical   │   │
   │          │               │   │    └─ Billing     │   │
   │          ▼               │   └──────────────────┘   │
   │   Accuracy / F1          │          │               │
   │          │               │          ▼               │
   │          ▼               │   LLMJudge.judge()       │
   │   EvalResult             │   四维评分 0.0-1.0       │
   │                          │          │               │
   │                          │          ▼               │
   │                          │   EvalResult[]           │
   └──────────────────────────┼──────────────────────────┘
                              │
3. 聚合 ──────────────────────┤
   avg_scores = 各维度均值     │
   pass_rate  = passed/total   │
                              │
4. 回归检测 ←→ baseline.json   │
                              │
5. 优化建议                    │
                              ▼
6. EvalReport → JSON Response
   同时写入 baseline.json（供下次回归对比）
```

---

## 五、Agent 路由与会话上下文

评测中每个对话轮次如何走到正确的 Agent：

```
AgentOrchestrator.run(request)
  │
  ├─ 1. 意图识别（若 request.intent 未预设）
  │      IntentRecognizer.recognize(message) → IntentCategory
  │
  ├─ 2. 协作检测：消息是否跨领域（如同时含"error"和"refund"）
  │      是 → run_parallel() 多 Agent 并行
  │
  └─ 3. 三层路由 (_route)：
        Layer 1: IntentCategory → AgentType 静态映射
                  TECHNICAL → TechnicalAgent
                  BILLING/ACCOUNT → BillingAgent
                  ESCALATION → 升级处理
        Layer 2: CRITICAL urgency → 强制走 ESCALATION
        Layer 3: 默认 → GeneralAgent
        │
        └─ 4. 执行 (_execute)：
               routing_score() 选最优 Agent（成功率 70% + 延迟 30% - 监控扣分）
               失败降级 → GeneralAgent
```

**多轮评测的会话上下文传递：**
- 每轮结束后，QA 对追加到 `history` 列表
- 下一轮构建 Request 时，取最近 6 条消息作为 `history`
- 取最近 8 条消息格式化为 `context` 字符串（标注 `[评测多轮历史]`）

---

## 六、持久化与配置

### baseline.json 机制

- **路径：** 由环境变量 `EVAL_BASELINE_PATH` 指定（默认 `./data/eval/baseline.json`）
- **内容：** 上一次 `EvalReport` 的 JSON 序列化（`asdict(report)`）
- **作用：** 每次评测完成后覆盖写入，下一次评测时读取作为回归对比基线
- **容错：** 读取失败不阻塞评测，`_load_baseline()` 静默返回 `None`，回归检测跳过

### 环境变量

| 变量 | 默认值 | 作用 |
|------|--------|------|
| `EVAL_BASELINE_PATH` | `./data/eval/baseline.json` | 基线文件路径 |
| `ENABLE_EVALUATION` | `true` | 评测功能开关（定义但当前代码未校验） |
| `ANTHROPIC_API_KEY` | （必填） | LLM API 密钥 |
| `ANTHROPIC_BASE_URL` | （空） | 第三方 API 代理地址 |
| `ANTHROPIC_MODEL` | `claude-3-5-sonnet-20241022` | Judge 和 Agent 共用模型 |

### Docker 部署

`docker-compose.yml` 中：
- `EVAL_BASELINE_PATH` 覆盖为 `/app/data/eval/baseline.json`
- `./data/eval:/app/data/eval` 卷挂载，保证基线数据持久化

---

## 七、内置测试用例

### 默认意图识别用例（8 条，[行 479-488](evaluator.py#L479-L488)）

| 消息 | 期望意图 |
|------|----------|
| "我的订单什么时候到？" | `query` |
| "帮我取消订单" | `request` |
| "你们服务太差了！" | `complaint` |
| "应用一直报500错误" | `technical` |
| "为什么扣了两次款？" | `billing` |
| "我要投诉，转人工！" | `escalation` |
| "你好" | `greeting` |
| "修改我的邮箱地址" | `account` |

### 默认对话用例（5 条，[行 490-496](evaluator.py#L490-L496)）

- 4 条单轮：订单超时、401 报错、扣费疑问、地址修改
- 1 条多轮（3 轮）：退款流程（发起退款 → 提供单号 → 询问到账时间）

> 总计：默认配置下产生 8 个意图结果 + (4 + 3) = 7 个对话结果 = **15 个 EvalResult**

---

## 八、设计亮点与注意事项

### 亮点

1. **LLM-as-Judge 可规模化**：用 Claude 替代人工标注，四维评分（相关性/准确性/完整性/有用性）比简单的"对/错"更细粒度
2. **回归检测自动化**：每次评测自动与基线对比，5% 退化阈值防止模型/代码变更导致性能劣化
3. **逐轮多轮评测**：多轮对话的每一轮独立评分，且历史上下文逐轮累积，真实模拟用户体验
4. **零外部依赖**：指标计算（准确率、F1）纯 Python 实现，不依赖 sklearn 等重型库
5. **内置默认用例**：8 条意图 + 5 条对话用例，开箱即用
6. **底层的意图识别采用三路融合**：LLM 语义 + Embedding 相似度 + 关键词模式，互补增强鲁棒性

### 注意事项

- **LLM Judge 偏差**：LLM 评分本身存在偏好（如对长回答打分偏高），建议定期用人工标注校准（代码注释中也提到这点）
- **temperature=0.0**：仅保证 API 层面的确定性，模型更新后评分分布仍可能漂移
- **基线对比逻辑**：回归检测对比的是 `_history[-1]`（内存中上一次）或 `baseline.json`（磁盘上上一次），而非历史最优值
- **Judge 故障静默降级**：JSON 解析失败时所有维度回退到 0.5，标记 `judge_failed=True`，不阻塞评测流程

---

## 九、涉及文件清单

| 文件 | 角色 |
|------|------|
| [evaluation/evaluator.py](evaluator.py) | 主评测器：LLMJudge、IntentEvaluator、EndToEndEvaluator、数据结构、默认用例 |
| [core/intent_recognizer.py](../core/intent_recognizer.py) | IntentCategory 枚举（10 类）、IntentRecognizer 三路融合策略 |
| [agents/agent_orchestrator.py](../agents/agent_orchestrator.py) | Request/Result 数据结构、AgentOrchestrator 路由与执行、BaseAgent 基类及 3 个子类 |
| [api/main.py](../api/main.py) | FastAPI 入口：组件初始化与注入、`POST /eval/run` 端点 |
| [core/skill_loader.py](../core/skill_loader.py) | SkillManager：加载业务规则 Skill，注入 Agent system prompt |
| [data/eval/baseline.json](../data/eval/baseline.json) | 上一次评测报告序列化，用于回归对比 |
| [.env.example](../.env.example) | 环境变量模板（EVAL_BASELINE_PATH、ENABLE_EVALUATION） |
| [docker-compose.yml](../docker-compose.yml) | Docker 部署：数据卷挂载、基线路径覆盖 |

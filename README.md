# 微店智能助手

> 微店商家订单处理智能助手：从 Excel 导入纠错 → 漏斗分诊 → 预售拆单 → 话术生成 → 复核 → 导出，扩展到赠品追加、智能问数与订单查询。

## 1. 项目简介

### 一句话定位

面向微店商家的订单处理智能助手：**Excel 上传 → 字段映射与校验 → AI 漏斗分诊（地址/留言/预售）→ 待拆单确认 → 生成处理结果与话术 → 复核 → 导出 → 智能赠品追加 → 智能问数 → 订单查询**。

### 解决什么问题

- 微店导出的订单表不能直接提交给物流公司。地址问题、买家留言冲突、预售与现货混合订单需要人工逐单判断；
- 人工对表单回填和核对，耗时且容易漏单、错发；
- 售后营销赠品需要人工手动打单；分析统计依赖人工导表。

### 核心亮点

1. **漏斗式批量 AI 处理**：全表批量分诊，只对疑似异常订单做地址/留言深检，商品库命中直接判定，仅未知 SKU 调 AI 兜底，并支持并发批处理。
2. **零容错赠品追加**：无状态单次指令执行器 + `原始商品快照` 重算覆盖 + 一键撤销，避免历史指令叠加污染。
3. **严格匹配与零校验分离**：主商品只在当前导出记录的 `processed_order` 内做三档匹配；赠品零商品库校验，只保留“赠品名 ≠ 主商品名”。
4. **只读分析与查询**：智能问数通过大模型输出受控 `query_plan`，后端白名单聚合；订单查询只读分页，不修改任何业务表。
5. **统一智能助手入口**：右下角悬浮机器人按钮，一个弹层 + 共享导出任务选择器 + 三段 Tab，集中承载赠品追加、智能问数、订单查询。

---

## 2. 架构总览

### 技术栈

| 层 | 技术 |
| --- | --- |
| 后端 | FastAPI + Pydantic v2 + SQLAlchemy 2.0（同步）+ PyMySQL |
| 数据库 | MySQL 8.0，库名 `weidian`，9 张业务表 |
| 队列 / 缓存 | Redis（List + BRPOPLPUSH + 处理中队列；智能问数结果缓存） |
| Worker | 单 Worker 进程消费 |
| 图编排 | LangGraph 1.3.2，SQLite checkpoint（`data/langgraph_checkpoints.sqlite`） |
| LLM | DeepSeek（OpenAI 兼容协议，`chat_json` 强制 JSON + 重试） |
| 前端 | 原生 HTML + CSS + Vanilla JS，单页应用，粉红主题 |
| Excel | openpyxl（导入 / 导出） |

### 架构流程

```mermaid
flowchart TD
    A["浏览器 SPA / 上传 Excel"] --> B["POST /api/tasks/import<br/>必需表头校验 + AI 字段映射"]
    B --> C[("MySQL: raw_order + process_task")]
    B --> D[("Redis: weidian:task:queue")]
    D --> E["单 Worker BRPOPLPUSH"]
    E --> F["LangGraph: importing"]
    F --> G["triage_validate<br/>批量分诊 / 地址留言深检 / 商品库预售判定 / AI名称兜底"]
    G --> H{"await_split_confirm<br/>预售+现货混合?"}
    H -- "是" --> I["interrupt 等待商户确认<br/>POST split/confirm -> resume"]
    I --> J["generating<br/>拆单 / 合并 / 批量话术 / 写 processed_order & undelivered_order"]
    H -- "否 / 自动跳过" --> J
    J --> K["completing<br/>回填 export_record 快照"]
    K --> L["完成"]

    L --> M["复核纳入 review/include"]
    L --> N["导出 Excel<br/>processed / undelivered / combined"]
    L --> O["智能赠品追加<br/>ai-preview / ai-confirm / ai-revoke"]
    L --> P["智能问数<br/>GET insight / POST ask"]
    L --> Q["订单查询<br/>GET processed-orders"]

    M --> C
    N --> C
    O --> C
    P --> C
    Q --> C
```

> 旁路能力（复核、导出、赠品追加、智能问数、订单查询）只操作已经生成的导出记录结果表；预设智能问数与订单查询为只读。

---

## 3. 四大智能体（按现有代码实际名称）

所有 Prompt 与 LLM 调用集中在 `app/agents/__init__.py`；字段映射 Prompt 在 `app/services/task_service.py`。

| 智能体 | 职责（一句话） | 代码位置 |
| --- | --- | --- |
| 分诊 / 导入纠错 | 把 Excel 列名语义映射到标准字段，并对订单做批量分诊与地址电话深检 | 字段映射：`app/services/task_service.py` `_map_headers_with_ai()`；单条地址纠错：`correct_address_phone()`；批量分诊：`triage_orders_batch()`、`check_addresses_batch()`（`app/agents/__init__.py`） |
| 留言冲突拦截 | 判断买家留言是否与正常发货冲突，低置信度/存疑标记并生成可解释 `thought` | `detect_message_conflict()`（单条）、`check_messages_batch()`（批量，含 `thought`，`app/agents/__init__.py`） |
| 预售拆单识别 | 识别订单逐行预售/现货属性并给出拆单建议；商品库明确命中时优先走确定性判定 | `detect_presale_split()`（单条）、`detect_presale_batch()`（批量）、`fallback_presale_verdicts()`；确定性判定在 `app/services/graph.py` 的 `_library_presale_verdict()` |
| 话术生成 | 按未发类型（地址/留言/拆单/存疑）、商品与到货月份生成发给买家的说明话术 | `generate_reply_script()`（单条）、`generate_reply_scripts_batch()`（批量）、`fallback_reply_script()`（`app/agents/__init__.py`） |

> 另有两个专用 LLM 解析器：`parse_append_instruction()`（赠品追加单次指令 → 结构化 action/条件）与 `parse_insight_question()`（智能问数自然语言 → `query_plan`）。

---

## 4. 核心功能清单

### 4.1 首次订单处理

- 四步顺序：**导入 / 字段映射 → 校验分诊 → 生成（话术/拆单） → 完成**（图中节点：`importing → triage_validate → await_split_confirm → generating → completing`）。
- 状态机五态：`导入中 → 校验中 → 待拆单确认 → 生成中 → 完成`，异常进入 `失败`。
- 失败处理与重试：Worker 失败写 `失败原因`、`重试次数 + 1`、写 `operation_log`；网页失败态显示失败原因与“重试任务”按钮（`POST /api/tasks/{task_id}/retry`），也可用 `python tools/task_cli.py run --task-id <id>` 重投；恢复后从最近 checkpoint / 已成功步骤继续。
- 模型故障分级：401/402/403 等全局不可用立即失败，不静默兜底；单批超时/429/解析失败保持原降级策略（详见 4.9）。
- 断点续传：节点开头检查任务状态，已完成步骤直接跳过；`await_split_confirm` 使用 LangGraph `interrupt()`，商户确认后 resume，不重复执行前面节点。
- 导入前置校验：Excel 必须具备 `订单编号 / 商品名称 / 商品件数`（支持别名），缺失时直接报错，不创建任务、不写 `raw_order`、不投递队列。

### 4.2 复核纳入

- 未发货行软删为 `已纳入`，不物理删除；
- 同订单号按 `导出记录ID + 订单编号` 合并到处理后表；
- 复核纳入同步更新 `原始商品快照`（若已存在）并把商品行明细与商品字符串用统一拼装函数重建；
- 每次纳入写入 `misjudge_sample` 误判样本；地址 `critical` 行禁止纳入。

### 4.3 导出

- 处理后订单 Excel（8 列）；
- 未发货订单 Excel（仅状态=未处理）；
- 双 Sheet 合并 Excel；
- 接口：`GET /api/exports/{export_id}/download?scope=processed|undelivered|combined`。

### 4.4 商品配置中心

- 页面顶部导航“商品配置”打开 Modal；
- 支持开关 `can_ship`（不可发货 → 预售判定直接拦截）与 `arrival_time`（预计到货月份 `YYYY-MM`）；
- 商品库 Excel Upsert 导入不会覆盖人工配置的 `can_ship / arrival_time`。

### 4.5 智能赠品追加

- 入口：统一智能助手 → “🎁 赠品追加” Tab（记录卡片按钮也可直达）；
- **无状态单次指令**：不传历史消息；历史修改词（刚才/上次/改成/把…改成…）后端正则前置拦截；
- **快照重算覆盖**：有 `原始商品快照` 只认快照，每次新指令在原始基础上重算并覆盖上次追加，不堆叠；不再命中的旧赠品订单确认时恢复快照、清除旧赠品；
- **一键撤销**：`POST /api/exports/{id}/ai-revoke` 恢复商品快照、清空追加记录、移除赠品行；
- **【】前置硬伤校验**：无【】/不成对、空内容、`*数字` 拦截；语义漏包裹由大模型判断；
- **条件过滤**：顶层 `conditions` / action 级 `condition`，action 优先，AND/OR 由模型结构化；字段名严格标准中文列名，条件值严格原文匹配；
- **主商品匹配基准**：只从当前导出记录 `processed_order`（商品字符串 + `product_lines`）构建目录，绝不用 `shop_product`；支持完整名精确（括号/空格归一化）、名称/型号唯一命中、歧义候选返回；
- **赠品零校验**：不查商品库/不判唯一性，只校验“赠品名 ≠ 主商品名”；
- 满赠计算：`is_stackable=true` 按 `件数 // N * M`；`false` 达 N 只送 M（默认保守封顶）。

### 4.6 智能问数

- 入口：统一智能助手 → “📊 智能问数” Tab；
- **预设分析（GET `/api/exports/{id}/insight`，不调模型）**：总览、拦截分布、Top 商品（件数/订单数）、预售占比、同单多件合并、地区 Top、AI 追赠品、异常；
- **自然语言问数（POST `/api/exports/{id}/ask`）**：
  - 模型只输出 `query_plan` JSON，不生成 SQL；
  - 白名单校验 metric / dimension / filter / sort / limit，非法项返回“不支持该统计口径”；
  - 所有数字由后端聚合，结论按模板生成；
  - 支持 Redis 缓存（同 export_id + 归一化问句，TTL 300s，返回 `cached=true`）；
  - 每次 ask 写一条 `operation_log(stage="智能问数")` 审计；
- 只读，不改业务表。

### 4.7 订单查询

- 接口：`GET /api/exports/{id}/processed-orders?page=1&size=20`；
- 只读分页展示 `processed_order`，每页 20 条；
- 行内“展开”显示 `product_lines` 商品行明细（商品名/型号/件数/是否赠品）；
- 标记 `has_gift`（依据 `product_lines` 赠品标记或 `追加记录` 非空）；
- 无搜索框、无自然语言、不展示未发货；导出记录不存在 404，非完成状态 400。

### 4.8 宏观智能助手入口

- 页面右下角悬浮机器人 FAB（`🤖 智能助手`），点击打开统一弹层；
- 弹层顶部固定：
  - 标题区 + 关闭按钮；
  - 当前导出任务选择器（只列“完成”状态导出记录，默认最近一条，三模式共享 export_id）；
  - 三段 Tab：`🎁 赠品追加（写操作）`、`📊 智能问数（只读分析）`、`🔍 订单查询（只读明细）`；
- 未选任务：显示“请先选择导出任务”，输入禁用置灰；
- 切换任务：清空三模式各自的输入/预览/分页/结果状态，避免串数据。

### 4.9 模型故障分级与失败恢复

- **全局不可用（立即失败，不降级）**：
  - 401/403、鉴权失败、Key 未配置 → `LLMConfigError`；
  - HTTP 402 余额不足 → `LLMQuotaError`；
  - 均属于 `LLMFatalError`，立即抛出，任务不进入兜底流程。
- **瞬时/局部失败（保持兜底）**：
  - 超时、429、单批 JSON 解析失败、偶发网络错误 → `chat_json` 重试后抛出 `LLMResponseError`；
  - 单批失败仍按“地址待核实 / 留言存疑 / 预售规则兜底 / 话术模板兜底”继续处理。
- **连续失败阈值**：
  - `LLM_CONSECUTIVE_FAILURE_THRESHOLD`（默认 3）可配置；
  - 连续失败批次数达到阈值，或同一阶段 ≥2 批且全部失败 → `LLMUnavailableError`，任务判定失败；
  - 成功完成一个阶段会重置连续失败计数。
- **不产生假结果**：
  - 致命错误发生时任务状态下 `失败`，写 `fail_reason`（如 `DeepSeek 余额不足（HTTP 402）`、`DeepSeek 鉴权失败`）、`retry_count + 1`、ERROR 日志；
  - B 类未发货记录延迟到 triage 全部 AI 批次成功后统一写入；导出记录延迟到 generating 全部 AI 成功后的最终事务创建；
  - 失败批次不写 `processed_order / undelivered_order / export_record`。
- **失败任务恢复**：
  - 网页进度页失败态：显示失败原因 + **重试任务** 按钮；
  - 接口：`POST /api/tasks/{task_id}/retry`（仅失败任务可重试；非失败 400、不存在 404）；
  - 重投后任务状态重置为 `导入中`、清空失败原因、写 `operation_log(stage="重试")`，Worker 从最近 checkpoint / 已成功步骤继续，不重复已完成步骤。

---

## 5. 目录结构

```text
微店智能助手/
├── app/
│   ├── main.py                     # FastAPI 入口、/health、静态资源挂载
│   ├── core/
│   │   ├── config.py               # pydantic-settings 读取 .env
│   │   ├── constants.py            # TaskStatus / UndeliveredType / OrderStatus / LogLevel
│   │   ├── db.py                   # SQLAlchemy engine / SessionLocal / Base
│   │   ├── redis.py                # Redis 连接池（普通 + 阻塞）
│   │   ├── llm.py                  # DeepSeek client、JSON 解析、Schema 校验与重试、全局故障分级
│   │   └── errors.py               # BusinessError / NotFoundError / ServiceUnavailableError
│   ├── models/
│   │   ├── __init__.py             # ORM 模型重导出
│   │   └── entities.py             # 9 张业务表 ORM 定义
│   ├── schemas/
│   │   └── __init__.py             # Pydantic 请求/响应模型
│   ├── api/
│   │   └── routes.py               # 全部 /api 路由
│   ├── agents/
│   │   └── __init__.py             # 四个单条/批量 Agent、赠品指令解析、智能问数 Prompt
│   ├── services/
│   │   ├── graph.py                # LangGraph 漏斗流水线、状态机、话术/拆单生成
│   │   ├── queue.py                # Redis 队列封装
│   │   ├── worker.py               # 单 Worker 消费循环
│   │   ├── task_service.py         # Excel 导入校验、AI 字段映射、任务状态、拆单确认
│   │   ├── review_service.py       # 复核纳入、未发货列表、导出概要
│   │   ├── export_service.py       # 三种 Excel 导出、导出列表
│   │   ├── stats_service.py        # 拦截统计、撤销率、低置信度、误判趋势
│   │   ├── product_service.py      # 商品库导入 Upsert、商品列表、商品配置更新
│   │   ├── product_format.py       # 商品字符串统一拼装（node_generating/复核共用）
│   │   ├── ai_append_service.py    # 智能赠品追加：预览/确认/撤销、快照重算、条件过滤
│   │   ├── insight_service.py      # 智能问数：预设分析、query_plan 校验、聚合、缓存、审计
│   │   └── processed_order_service.py # 订单查询：处理后订单只读分页
│   └── static/
│       ├── index.html              # 单页应用（上传/进度/拆单/记录/助手统一弹层/FAB）
│       ├── style.css               # 粉红主题、抽屉/弹层/表格/卡片/FAB 样式
│       └── app.js                  # 全部前端交互、轮询、复核、导出、助手三模式
├── tests/
│   ├── __init__.py
│   ├── test_agents.py              # 单条 Agent 真实调用样例
│   └── test_review.py              # 复核/合并/导出/统计 34 项断言
├── tools/
│   └── task_cli.py                 # seed / run / resume / status / dump / queue 辅助工具
├── sql/
│   ├── weidian_schema.sql          # 最新全量建表脚本（新环境只需执行这一份）
│   ├── migration_shop_product_config.sql
│   ├── migration_processed_order_unique.sql
│   └── migration_processed_order_ai_append.sql
├── docs/
│   ├── 项目文档.md
│   └── project_overview.md
├── exports/                        # 运行产物：导出 Excel（gitignore）
├── data/                           # LangGraph SQLite checkpoint（gitignore）
├── 订单/                           # 原始样例 Excel
├── demo.xlsx                       # 演示订单文件
├── .env                            # 环境配置（包含真实 Key/密码，勿外传；当前工作区无 .env.example）
├── requirements.txt
├── 项目介绍.md
├── 提示词.md
└── 项目交接.md
```

> `tests/test_products.py` 目前尚未落地（待确认 / 可选补充）。

---

## 6. 环境与启动

### 6.1 依赖安装

要求 Python 3.11+（`requirements.txt` 注释）；Windows 下可使用项目自带 `.venv`：

```bash
cd C:\Users\bwf\Desktop\微店智能助手
.venv\Scripts\activate
pip install -r requirements.txt
```

### 6.2 `.env` 需填项

在项目根目录创建/编辑 `.env`（当前工作区仅存在 `.env`，没有 `.env.example`；如需模板请新建 `.env.example` 并使用占位值），至少填写：

```env
# MySQL
MYSQL_HOST=127.0.0.1
MYSQL_PORT=3306
MYSQL_USER=root
MYSQL_PASSWORD=<你的 MySQL 密码>
MYSQL_DB=weidian

# Redis
REDIS_HOST=127.0.0.1
REDIS_PORT=6379
REDIS_PASSWORD=

# DeepSeek
DEEPSEEK_API_KEY=<你的 DeepSeek Key>
DEEPSEEK_BASE_URL=https://api.deepseek.com/v1
DEEPSEEK_MODEL=deepseek-chat
LLM_CONSECUTIVE_FAILURE_THRESHOLD=3
```

按需调整：`LLM_CONSECUTIVE_FAILURE_THRESHOLD`（默认 3，连续失败批次数阈值）、`LOW_CONFIDENCE_THRESHOLD=0.7`、`AI_MAX_CONCURRENCY=5`、`TRIAGE_BATCH_SIZE / VALIDATION_BATCH_SIZE / PRESALE_BATCH_SIZE / SCRIPT_BATCH_SIZE`、`PRESALE_SHIPPING_CUTOFF_MONTHS=0`（0=关闭截止强制拦截）。

> 安全提醒：`.env` 包含真实 Key/密码，不要提交、截图或外传；如需示例文件请另建 `.env.example` 并全部使用占位值。

### 6.3 MySQL 建表 / 迁移

**新环境**：只执行最新全量脚本（已包含 `can_ship / arrival_time`、`原始商品快照 / 追加记录`、`uk_export_order_no`）：

```bash
mysql --default-character-set=utf8mb4 -u root -p < sql/weidian_schema.sql
```

**已有旧库升级**：按需执行一次迁移脚本（脚本不可重复执行，列/索引已存在会报错）：

```bash
mysql --default-character-set=utf8mb4 -u root -p < sql/migration_shop_product_config.sql
mysql --default-character-set=utf8mb4 -u root -p < sql/migration_processed_order_unique.sql
mysql --default-character-set=utf8mb4 -u root -p < sql/migration_processed_order_ai_append.sql
```

### 6.4 Redis 启动（Docker）

```bash
# 已有容器：启动即可
docker start weidian-redis

# 或首次创建
docker run -d --name weidian-redis -p 6379:6379 redis:7
```

### 6.5 启动顺序与命令

按顺序：**MySQL / Redis → API（8010） → Worker**。

```bash
# 1. 确认 MySQL 已启动
# 2. 确认 Redis 已启动
docker ps --filter name=weidian-redis

# 3. 启动 API（统一使用 8010）
.venv\Scripts\activate
python -m uvicorn app.main:app --host 127.0.0.1 --port 8010 --reload

# 4. 另开终端启动 Worker（只启动一个）
.venv\Scripts\activate
python -m app.services.worker
```

健康检查：

```bash
curl http://127.0.0.1:8010/health
```

页面访问：

```text
http://127.0.0.1:8010/
http://127.0.0.1:8010/?view=records
http://127.0.0.1:8010/?products=1
```

### 6.6 重要提醒

- **只保留一个 Worker**：多个 Worker 会争抢同一个 Redis 队列，且旧代码进程会造成“改了代码不生效”的假象。
- **历史脏批次不要重跑**：旧任务 checkpoint 与重构后的节点不兼容，停在中间态的任务建议重新上传新批次，不要强行 resume。
- 8010 端口被占用时可先排查旧的 uvicorn 进程；项目历史上 8000 可能残留旧进程。

---

## 7. 使用流程

### 7.1 上传订单 Excel

- 在“上传处理”页拖拽/选择 `.xlsx`；
- **必需表头**：`订单编号`、`商品名称`、`商品件数`；
  - 订单编号别名：订单号 / 主订单号 / 平台订单号 等；
  - 商品名称别名：商品标题 / 品名 / 宝贝名称 等；
  - 商品件数别名：件数 / 数量 / 购买数量 等；
- 缺必需列会直接拒绝上传并返回错误提示与当前识别到的全部表头，**不创建任务、不写数据库、不投递队列**；
- 后台依次进行 AI 字段映射（失败自动降级别名匹配），映射报告写入 `operation_log(stage="字段映射")`。

### 7.2 漏斗分诊与拆单确认

- 进度页展示五步状态条与 `progress_msg`；
- 全表批量分诊（A 类规则放行 / B 类地址留言深检 / C 类多行或预售）；
- 地址/留言命中写入未发货表并生成说明话术；
- 仅“预售 + 现货混合”订单进入“待拆单确认”页面，商户可默认策略或逐行勾选确认；纯现货多行自动合并、不打断。

### 7.3 完成后处理

- 任务完成后进入“导出记录”页：
  - 统计卡片与误判趋势；
  - 每条导出记录可下载处理后 Excel / 未发货 Excel / 双 Sheet；
  - 可打开“复核”抽屉，将未发货行纳入处理后订单（软删 + 合并 + 误判样本）；
  - “✅ 智能追加赠品 / 📊 智能问数”按钮或右下角悬浮机器人按钮均可进入智能助手。

### 7.4 智能助手三功能

点击右下角悬浮机器人按钮，弹层顶部选择“完成”状态的导出任务（默认最近一条），三段 Tab 共用该任务：

1. **🎁 赠品追加**
   - 输入最终完整规则（不再使用“修改刚才的话”等历史表述）；
   - 例如：`识别【卖家备注】，含【有特典】，买2个【商品A】送1个【赠品B】，仅限一次`；
   - 预览展示改前/改后、命中规则、新增赠品、跳过订单、待撤销旧追加；
   - 点击“确认执行（覆盖上一次追加）”落库；确认前数据变化会拒绝并要求重新预览；
   - 顶部“撤销追加”可恢复原始快照并清除赠品。
2. **📊 智能问数**
   - 上方自动展示预设分析卡片（不调模型）；
   - 可在底部输入自然语言或点击快捷 chips（拦截分布 / Top5 商品 / 预售占比 / 未发货 / AI 追赠品总数）；
   - 返回一句话结论 + 数字卡片 + 可选明细表；超范围问题返回“不支持该统计口径”；
   - 相同问句再次提问命中 Redis 缓存并标记“缓存命中”。
3. **🔍 订单查询**
   - 只读展示当前导出记录的处理后订单（每页 20 条，可翻页）；
   - 每行“展开”查看 `product_lines` 明细（商品名/型号/件数/是否赠品）；
   - 赠品订单显示“含 AI 赠品”徽标。

切换导出任务会自动清空三个模式的输入、预览、结果和分页；未选任务时显示“请先选择导出任务”且输入禁用。

---

## 8. 关键设计决策（答辩重点）

1. **AI 抽语义，代码做事实**
   - 大模型只负责自然语言 → 结构化 JSON（字段映射、分诊、预售判断、追加规则、query_plan）；
   - 商品名/型号匹配、件数计算、条件过滤、否定/拦截、白名单校验全部由后端代码完成，避免模型编造数字或绕过规则。

2. **商品库只用于预售判定，不反向补商品名**
   - `graph.py` 的 `_load_batch()` 一次性加载 `shop_product`，仅用于 `product_type / expected_finish_month / can_ship / arrival_time` 等预售相关判定与展示；
   - 原始订单商品名称必须来自导入表；商品名称为空不会被商品库标题悄悄补齐，而是导入拦截 / 生成阶段告警跳过。

3. **内存字典一次性加载，防 N+1；只对未知 SKU 调 AI**
   - `_load_batch()` 一次 `SELECT * FROM shop_product` 建 `(商品ID, SKU_ID) → 商品` 内存映射；
   - C 类订单先用内存字典确定性判定现货/预售，仅未知商品行进入 `detect_presale_batch()`；
   - 批量 AI 调用使用 `ThreadPoolExecutor`（`AI_MAX_CONCURRENCY=5`）。

4. **快照重算 + 覆盖 + 撤销，避免上下文污染**
   - 赠品追加为单次无状态指令，不传历史消息；
   - 首次追加写 `原始商品快照`；后续预览/确认始终以快照为基准重算，覆盖上次追加；
   - 确认时更新 `商品行明细`（赠品行 `is_gift=true`, `source="ai_append"`）与 `追加记录`，撤销时恢复快照并清空；
   - 当前导出记录内主商品目录只来自 `processed_order`，与 `shop_product` 解耦。

5. **状态机 MySQL 为唯一事实源 + LangGraph checkpoint 断点续传**
   - `process_task.当前状态` 是任务状态的唯一依据，节点执行前按状态跳过已完成步骤；
   - SQLite checkpoint 只保存流程中间结果（如拆单结论/确认结果），进程重启可续跑；
   - 队列使用 Redis 处理中队列，Worker 启动时回搬残留消息；失败写失败原因/日志并支持网页重试或 CLI 重投；
   - 模型故障分级：401/402/403 与连续多批失败立即置失败（不写假结果），单批瞬时失败才走业务兜底；阈值可通过 `LLM_CONSECUTIVE_FAILURE_THRESHOLD` 配置。

6. **只读分析与写操作分离**
   - 智能问数（预设 + ask）与订单查询只读 `processed_order / undelivered_order`（以及仅用于样本计数的 `misjudge_sample`）；
   - 问数每次 ask 最多写一条 `operation_log(stage="智能问数")` 审计；不提供写操作入口；
   - 赠品追加是唯一会修改 `processed_order` 的助手模式，且仅允许追加，不允许改写/删除。

---

## 9. 已知边界与不做的事

- **单商户假设**：默认使用 `merchant_info` 首条商户名称作为导出操作人，未实现多商户隔离。
- **单 Worker 串行**：当前设计要求只运行一个 Worker；不支持多 Worker 并行消费。
- **SQLite checkpoint 单机**：LangGraph checkpoint 存在本地 `data/langgraph_checkpoints.sqlite`，不适合多机部署。
- **智能问数为单轮**：每次提问独立解析，不接收/不引用历史对话，不做上下文继承与指代消解；仅支持白名单统计口径，不做自由 SQL。
- **订单查询范围有限**：仅只读分页展示处理后订单，不支持搜索、自然语言查询、未发货明细（未发货在复核里）；不提供写操作。
- **商品名称为空行处理**：生成阶段逐行跳过并记 WARN；整单所有行都为空时不创建 `products=""` 的处理后订单，改记 ERROR 并跳过该订单；系统不编造商品名。
- **赠品零校验**：赠品不做商品库存在性/唯一性/歧义判断，只保留“赠品名不能与主商品名完全相同”的安全校验。
- **AI 失败兜底**：分诊失败转深检、地址失败按待核实、留言失败按存疑、预售失败规则兜底、话术失败模板兜底；不会因单批瞬时 AI 失败中断整批处理。但 401/402/403 鉴权或余额错误、连续多批失败属于全局不可用，会直接置任务失败并保留失败原因，不产出假结果。
- **未实现项**：`tests/test_products.py` 尚未落地（待确认 / 可选）；自由多轮对话、导出分析报告文件均不在本期范围。

---

## 10. 常见问题排查

| 现象 | 可能原因 | 排查 / 处理 |
| --- | --- | --- |
| Redis 连接失败 / 启动 `/health` 报 Redis 不健康 | Redis 未启动、端口/密码不对 | `docker ps --filter name=weidian-redis`；检查 `.env` 中 `REDIS_*`；必要时 `docker start weidian-redis` |
| 上传立即报“缺少必需表头【商品名称】…” | Excel 缺少必需列（订单编号/商品名称/商品件数） | 查看报错中的“当前识别到的表头”；补齐列名或使用支持别名后重新上传 |
| 生成结果出现“存在商品名称为空的原始订单行，可能表头缺失”错误日志 | 历史批次导入时缺少商品名称列或整列值为空 | 重新用含“商品名称”列的完整表上传；系统不会用商品库标题补写商品名；空的商品行会被跳过并告警 |
| 复核纳入报唯一索引冲突 / 重复订单号 | 旧库仍使用全局 `唯一(订单编号)`，或同导出记录内重复 | 确认已执行 `sql/migration_processed_order_unique.sql`，当前唯一键应为 `(导出记录ID, 订单编号)`；同批次内仍不允许重复订单号 |
| 改了代码但运行效果没变 | 存在多个 Worker / 旧 Worker 进程占用队列 | 检查并关闭多余 `python -m app.services.worker`，只保留一个；排查旧 uvicorn 8000/8010 进程 |
| DeepSeek 调用失败，HTTP 402 / 余额不足 / 401 鉴权失败 | API Key 余额不足或无效；任务已被置为失败并写失败原因/ERROR 日志，不产出假结果 | 检查 `.env` 的 `DEEPSEEK_API_KEY` 与账户余额；修复后在进度页点击“重试任务”（`POST /api/tasks/{id}/retry`）或 `python tools/task_cli.py run --task-id <id>`；从 checkpoint 续跑 |
| 任务失败且处理后 0 单 / 未发货异常多 | 可能触发了模型全局错误（401/402 或连续多批失败），系统已阻止降级“假成功” | 查看任务 `失败原因` 与 `operation_log(stage="失败")`；修复 DeepSeek 后重试；若日志显示“模型服务不可用”检查 Key 余额/限流并适当降低 `AI_MAX_CONCURRENCY` |
| 重试按钮报“仅失败任务支持重试” | 任务当前已不是失败状态（可能已完成/处理中） | 刷新任务状态；仅 `失败` 状态允许重试，无需重复投递 |
| 连续失败阈值不生效 / 想调整全局失败判定 | 默认阈值 3，可通过环境变量配置 | 在 `.env` 设置 `LLM_CONSECUTIVE_FAILURE_THRESHOLD=N` 后重启 Worker；401/402/403 不受阈值影响，始终立即失败 |
| 任务卡在“导入中/校验中/失败” | Worker 未启动、处理超时或旧 checkpoint | 查看 Worker 日志与 `operation_log`；确认只有一个 Worker；卡住的导入中任务有定时重投递；重构前旧任务建议重新导入 |
| 智能问数返回“不支持该统计口径” | 超范围问题（利润/改数据等）或 plan 中 metric/filter 不在白名单 | 使用预设分析或白名单问题；查看返回 detail 定位非法项 |
| 下单记录页“智能问数”按钮不可点 | 导出记录关联任务不是“完成” | 等任务完成后再使用；未完成导出记录接口返回 400 |
| 8010 端口无法启动 | 端口被旧进程占用 | 结束占用 8010 的旧 uvicorn 进程，或确认已有 API 在运行 |

---

## 11. 测试

### 11.1 自动化回归

```bash
.venv\Scripts\activate

# 复核纳入 / 合并 / 导出 / 统计回归（34 项断言，当前已通过）
python -m tests.test_review

# 可选：4 个单条 Agent 真实调用样例（会调用 DeepSeek，产生费用）
python -m tests.test_agents
```

说明：

- `tests/test_review.py` 会在数据库中保留 `WD-REVIEW-*` 前缀的测试数据，并把测试 Excel 输出到 `exports/`；正式演示前可清理测试数据或使用新订单号；
- `tests/test_products.py` 当前未创建（待确认 / 可选）。

### 11.2 手工验收要点

1. **导入校验**：上传缺少“商品名称”列的 Excel → 接口返回明确错误、任务数不变、`raw_order` 不增加、队列不投递；上传正常表 → 处理后 `processed_order.商品` 格式为 `名称(型号)*件数`（无型号为 `名称*件数`）。
2. **主流程**：上传混合订单 → 进度页五步状态 → 待拆单确认 → 完成 → 导出记录出现。
3. **复核**：未发货抽屉纳入一单 / 二次合并 / 重复纳入跳过 / critical 地址拒绝；商品字符串与 `商品行明细` 同步包含型号。
4. **导出**：处理后 / 未发货 / 双 Sheet 均可下载并打开正常。
5. **智能助手入口**：右下角悬浮机器人按钮可见、hover 上浮；顶部导航不再有“智能助手”；打开后任务选择器只列已完成记录、默认最近一条；切换任务清空三模式状态；无任务时显示“请先选择导出任务”且输入禁用。
6. **赠品追加**：预览→确认→再次新指令覆盖旧追加→撤销恢复快照；条件过滤跳过订单显示；主商品歧义候选可复制；赠品名等于主商品被拦截。
7. **智能问数**：预设卡片不调模型即可显示；真实提问出数；超范围问题被 blocked；同问句第二次命中缓存（`cached=true`）；不存在的 export_id 返回 404。
8. **订单查询**：分页正常（每页 20）；行展开显示商品行明细；含 AI 赠品订单显示徽标；未完成/不存在导出记录返回明确错误。
9. **模型故障与重试**：使用无效 Key（401）或余额不足（402）触发任务失败 → 失败原因准确、`retry_count+1`、ERROR 日志存在、不生成 `processed_order / undelivered_order / export_record`；修复 Key 后点击进度页“重试任务”，任务从最近 checkpoint 续跑成功且不重复已完成步骤。

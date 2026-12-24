# OpsDesk-Bot · 企业知识库 + 工单流转 Bot（v0.2）

员工用自然语言问公司制度，Bot **只依据知识库原文回答，并标明出处**；没有依据就**明确拒答**；要报修或申请时，Bot 先起草工单，**由人点击确认后才写入数据库**。默认完全离线运行，不需要任何付费接口。

![对话、执行轨迹与原文对照](screenshots_v02/v02_chat_drawer.png)

> 知识库内置的 5 份制度文档是演示用的虚构内容，联系方式均为示例。

## v0.2 新增

| 能力 | 说明 |
| --- | --- |
| 新界面 | 深色三栏布局：导航与会话、对话、原文对照抽屉 |
| 执行轨迹 | 每条回答都能展开查看：意图识别、检索候选与得分、置信度和阈值、决策依据、耗时 |
| 原文对照 | 点击引用编号，右侧打开完整文档，自动滚动并高亮被引用的章节 |
| 流式输出 | `POST /api/chat/stream`（SSE），事件依次为 `trace`、`delta`、`final`、`done` |
| 多轮追问 | 「那超过 3 天呢？」「帮我直接提个工单吧」会结合上一轮主题；会话保存在 SQLite |
| 文档上传 | 拖入 MD / TXT / PDF，立即可检索；内置文档受保护，不能删除 |
| 工单通知 | 飞书 / 企业微信 / 通用 JSON Webhook；发送失败不影响工单，结果写入审计日志 |
| 大模型配置 | 在界面中填写 OpenAI 兼容接口；回答必须通过引用编号校验，否则改用原文摘录 |

更多截图：[工单确认](screenshots_v02/v02_ticket_card.png) · [知识库管理](screenshots_v02/v02_kb_manager.png) · [评测与审计](screenshots_v02/v02_eval_dashboard.png)

## 快速开始

```bash
cd enterprise-kb-bot
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt

uvicorn app.main:app               # 打开 http://127.0.0.1:8000

pytest                             # 运行测试
python eval/run_eval.py            # 30 题主评测
python eval/run_eval.py --holdout  # 41 题保留测试
```

PDF 优先用 `pdftotext`（poppler）解析；没有安装时（例如 Windows）自动改用 `pypdf`，不需要额外设置。

## 工作流程

```mermaid
flowchart LR
    U[员工] --> UI[Web 界面] -->|SSE| E[Bot 引擎]
    E --> C[意图识别<br/>上下文消解]
    C -->|提问| R[混合检索<br/>BM25 + Bigram + 标题加权]
    D[(docs/ 内置<br/>data/uploads/ 上传)] --> R
    R -->|置信度 ≥ 0.46| A[依据原文回答 + 出处]
    R -->|置信度 < 0.46| X[拒答 + 转人工草稿]
    C -->|报修 / 申请| T[工单草稿]
    X --> T
    T -->|人工确认| TK[(正式工单)]
    TK --> W[Webhook 通知]
    E -.-> AU[(审计日志，只追加)]
    TK -.-> AU
    W -.-> AU
```

## 评测结果

| 指标 | 30 题主评测 | 41 题保留测试 |
| --- | --- | --- |
| 有据作答 | 12 / 12 | 16 / 20 |
| 超范围拒答 | 10 / 10 | 14 / 15 |
| 工单字段抽取 | 8 / 8 | 6 / 6 |
| **总体** | **30 / 30（100%）** | **36 / 41（87.8%）** |
| 未经确认写入的工单 | 0 | 0 |

- **主评测的题目在调试规则时用过**，满分只能说明没有退步，不代表真实准确率。
- **保留测试更接近真实表现。** 题目固定在 `eval/holdout_cases.json`，没有根据结果调整过规则或题目。
- v0.1 的说明里写过「41 题盲测全部通过」，但那批题目没有保存，无法复现，因此作废。现在这 41 题是在修改 v0.2 代码之前重新编写的，v0.1 在同一批题上也是 36 / 41。
- 未通过的 5 题：4 题是换了说法（如「溅到眼睛里」对原文「溅入眼睛」）被误拒，1 题是「产假可以休多久」被误答。完整结果见 `eval/holdout_report.md`。

## 设计要点

1. **怎样做到拒答？** 把问题拆成二字词组，看有多少能在命中章节里找到；知识库从没出现过的概念会被重罚。得分低于 0.46 就拒答。
2. **追问会不会绕过拒答？** 不会只靠上一轮抬高得分。如果追问里出现知识库没有的概念，例如先问住宿标准再问「那比特币能报吗」，会取两种检索中较低的置信度。
3. **怎样保证 Bot 不擅自建单？** 引擎只能创建草稿。正式工单只能由确认接口产生，重复确认会返回 409。
4. **流式输出安全吗？** 先完成引用校验和落库，再逐段发送。未经校验的大模型内容不会出现在界面上。代价是启用大模型时，要等它生成完才开始显示。
5. **密钥怎么保管？** API Key 和 Webhook 地址只存在本机 SQLite，接口只返回打码后的值。更换接口地址时必须重新填写 Key，防止旧 Key 被发往别处。

## API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | /api/chat | 一次性返回；可选 `session_id` |
| POST | /api/chat/stream | SSE 流式返回 |
| GET / POST | /api/sessions | 会话列表 / 新建 |
| GET / DELETE | /api/sessions/{session_id} | 会话详情 / 删除 |
| GET | /api/kb/docs | 文档清单 |
| GET / DELETE | /api/kb/doc/{doc_name} | 全文与章节 / 删除已上传文档 |
| POST | /api/kb/upload | 上传（表单字段 `file`，可选 `overwrite`） |
| GET / POST | /api/settings | 读取 / 保存配置 |
| POST | /api/settings/test-webhook | 发送测试通知 |
| POST | /api/tickets/confirm | 确认草稿（请求体含 `draft_id`），返回 `webhook_status` |
| POST | /api/tickets/drafts/{draft_id}/confirm、/cancel | 确认 / 取消（兼容 v0.1） |
| GET | /api/tickets | 按状态、分类、优先级筛选 |
| PATCH | /api/tickets/{ticket_id}/status | 变更状态 |
| GET | /api/audit | 审计日志 |
| GET / POST | /api/eval-report、/api/eval/run | 读取 / 重新运行评测 |

## 环境变量（均可不设）

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| OPENAI_API_KEY / OPENAI_BASE_URL / OPENAI_MODEL | 无 | 界面未填 Key 时使用；也兼容 v0.1 的 LLM_* |
| OPSDESK_DB_PATH | data/opsdesk.db | 数据库路径 |
| OPSDESK_UPLOADS_DIR | 数据库所在目录下的 uploads/ | 上传文件目录 |
| OPSDESK_DOCS_DIR | docs/ | 内置文档目录 |
| OPSDESK_REFUSAL_THRESHOLD | 0.46 | 拒答阈值 |
| OPSDESK_MAX_UPLOAD_MB | 10 | 单个文件上限 |
| OPSDESK_STREAM_DELAY_MS | 12 | 打字效果的间隔 |

## 目录

```
app/        FastAPI 接口与前端（static/index.html、app.css、app.js）
bot/        engine.py 主流程 · context.py 多轮消解 · llm.py 可选大模型
kb/         retriever.py 检索与置信度 · ingest.py 文件解析与上传校验
tickets/    store.py 工单与审计 · sessions.py 会话 · settings.py 配置
notify/     webhook.py 飞书 / 企微 / 通用格式与发送
eval/       评测题、脚本与报告
tests/      test_opsdesk.py（v0.1）· test_v02.py（v0.2）
docs/       5 份内置制度文档
```

## 已知局限

- **离线检索匹配的是字词，不是语义。** 换了说法可能被误拒，库中有相近字词时也可能误答。下一步适合加入本地向量模型，例如 bge-small-zh。
- **上传文档会影响检索得分。** 评测成绩只针对内置文档。
- **没有登录和权限。** 请只在本机或可信内网使用，不要直接暴露到公网。
- **飞书和企业微信尚未用真实地址验证。** 目前只用模拟服务测试过格式与失败处理。飞书机器人如启用了「签名校验」则暂不支持，可改用关键词 `OpsDesk`。
- **大模型尚未用真实 Key 验证**，只用本机模拟服务测试过请求与引用校验。
- **扫描版 PDF 不支持**，需要先做 OCR。

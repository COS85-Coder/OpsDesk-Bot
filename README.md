# OpsDesk-Bot · 企业知识库 + 工单流转 Bot（v0.3.0）

员工用自然语言问公司制度，Bot **只依据知识库原文回答，并标明出处**；没有依据就**明确拒答**；要报修或申请时，Bot 先起草工单，**由人点击确认后才写入数据库**。默认完全离线运行，不需要任何付费接口。

![对话、执行轨迹与原文对照](screenshots_v02/v02_chat_drawer.png)

> 上图拍摄于 v0.2，单机模式的布局至今不变。

> 知识库内置的 5 份制度文档是演示用的虚构内容，联系方式均为示例。

## v0.3.0 新增：多人登录与权限

默认仍是**单机模式**，不需要登录，用法和 v0.2.1 一样。设置 `OPSDESK_AUTH_PROVIDER=local`（Windows 上删掉 `一键启动.bat` 里对应行开头的 `rem`）后启用多人模式：

| 登录页 | 用户管理 | 员工视角 |
| --- | --- | --- |
| ![登录页](screenshots_v03/v03_login.png) | ![用户管理](screenshots_v03/v03_admin_users.png) | ![员工视角](screenshots_v03/v03_employee_view.png) |

| 角色 | 能做什么 |
| --- | --- |
| 员工 employee | 提问、提交工单，只能看到自己的会话、草稿和工单 |
| 处理人 agent | 另外能看到并处理本团队受理的工单。「人力资源部 / 行政部」这类共同受理的工单，两个部门都能处理 |
| 审计员 auditor | 只读查看全部工单、评测和审计日志，任何写操作都返回 403 |
| 管理员 admin | 全部功能，包括用户管理、知识库和系统配置 |

- **首次启动**会创建管理员 `admin`，随机初始密码只在启动窗口显示一次，登录后必须修改。忘记密码时在本机运行 `python -m tickets.auth reset-password admin`。
- **归属按用户 ID 判断，不看显示名。** 重名或改名都不会看到别人的数据；访问别人的会话、草稿或工单一律返回 404，和不存在时完全一样。
- **请求里自带的提交人不采用。** 与登录账号不符时会记一条「冒用身份」审计。
- **密码**用标准库 `hashlib.scrypt` 加盐保存，不增加依赖。同一账号连续输错 5 次、同一 IP 连续输错 20 次，锁定 15 分钟。
- **登录状态**放在签名的 HttpOnly Cookie 中，默认 8 小时。改密码、改角色或停用账号后，旧登录立即失效。所有写接口校验同源或 CSRF Token。
- **敏感操作**（删文档、删会话、停用用户、改角色、改配置）需要 `confirm=true`，审计日志记录改动前后的值，密钥打码。
- **从 v0.2.1 升级**：复制旧的 `data/` 文件夹即可，数据库自动升级，已有审计记录不改动，哈希链继续有效。旧工单和旧会话没有账号归属，管理员可见，旧工单也能由受理团队处理。

要让局域网内的同事访问，请把 `一键启动.bat` 中的 `OPSDESK_HOST` 改为 `0.0.0.0`（未启用登录时会拒绝启动）。HTTP 会明文传输密码，正式使用应放在 HTTPS 反向代理后面，并设置 `OPSDESK_COOKIE_SECURE=1`。

## v0.2.1 修复

| 方面 | 改动 |
| --- | --- |
| Windows | 补上时区数据 `tzdata`，缺失时退回固定的 UTC+8；默认时区改为 `Asia/Shanghai`；数据库连接用完即关，不再占用文件 |
| 工单分级 | 安全事件一律「信息安全 / P1」；按强弱特征打分，分不出高下归「其他」；「洒、漏」只有涉及危险品才算事故；丢东西只有涉及设备或门禁卡才是 P1 |
| 草稿 | 同一提交人 10 分钟内重复提同一件事，沿用已有草稿；闲聊被拒答时不再自动建草稿，改为提供「转人工」按钮 |
| 大模型 | 回答里的数字、金额、天数、钟点必须出现在被引用的原文中，否则改用原文摘录，并在轨迹里写明原因 |
| 审计日志 | 数据库触发器禁止修改和删除；每条记录带 SHA-256 哈希链，界面显示校验结果 |
| 密钥 | Windows 上用系统自带的 DPAPI 加密，不需要额外组件 |
| 出站请求 | 默认禁止访问本机和内网地址；大模型请求不跟随重定向 |
| 性能与界面 | SQLite WAL 与索引；会话草稿批量读取；流式输出不再闪烁；扫描版 PDF 给出 OCR 提示 |

从 v0.2 升级时，把旧的 `data/` 文件夹复制过来即可，数据库会自动升级。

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
| 大模型配置 | 在界面中填写 OpenAI 兼容接口；回答必须通过引用与数字校验，否则改用原文摘录 |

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
    R -->|置信度 < 0.46| X[拒答 + 转人工入口]
    C -->|报修 / 申请| T[工单草稿]
    X -->|求助 / 重复追问 / 点击转人工| T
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
- **v0.2.1 改了拒答题的一条判定标准。** 旧标准要求每次拒答都自动生成草稿，这正是草稿池堆满闲聊的原因；新标准是提供草稿或转人工入口，二者有其一即可。其余标准和全部题目不变。
- **v0.3.0 修正了评测脚本的一处核对方式。** 旧版本会把脱敏号码 `138****5678` 的星号当成加粗标记删掉，评测脚本核对原文时也做了同样的删除。现在两边都只去掉加粗标记，保留脱敏星号；题目不变，成绩仍是 36 / 41。
- 未通过的 5 题：4 题是换了说法（如「溅到眼睛里」对原文「溅入眼睛」）被误拒，1 题是「产假可以休多久」被误答。完整结果见 `eval/holdout_report.md`。

## 设计要点

1. **怎样做到拒答？** 把问题拆成二字词组，看有多少能在命中章节里找到；知识库从没出现过的概念会被重罚。得分低于 0.46 就拒答。
2. **追问会不会绕过拒答？** 不会只靠上一轮抬高得分。如果追问里出现知识库没有的概念，例如先问住宿标准再问「那比特币能报吗」，会取两种检索中较低的置信度。
3. **怎样保证 Bot 不擅自建单？** 引擎只能创建草稿。正式工单只能由确认接口产生，重复确认会返回 409。
4. **流式输出安全吗？** 先完成引用、数字校验和落库，再逐段发送。未经校验的大模型内容不会出现在界面上。代价是启用大模型时，要等它生成完才开始显示。
5. **密钥怎么保管？** API Key 和 Webhook 地址只存在本机 SQLite，接口只返回打码后的值。Windows 上用 DPAPI 加密，只有同一台电脑的同一个 Windows 用户能解开；macOS / Linux 上不加密，只把文件权限设为仅本人可读。更换接口地址时必须重新填写 Key，防止旧 Key 被发往别处。
6. **大模型编造数字怎么办？** 把回答和原文里的数字统一格式（全角、中文数字、万元、钟点）后逐个比对，必须出现在它引用的那几段里。只比对数字，不比较整句相似度，所以正常换个说法不会被误拒；文字上的曲解仍需要人点开原文核对。
7. **审计链能防什么？** 能发现日志被改、被删或被插入。它不能阻止拥有数据库文件的人删掉触发器并重算整条链，需要更强保证时应定期把最新哈希（`/api/audit/verify` 的 `head`）另存到别处。

## API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | /api/auth/me | 当前登录状态 |
| POST | /api/auth/login、/logout、/change-password | 登录 / 退出 / 改密（仅多人模式） |
| GET / POST | /api/users | 用户列表 / 新建（仅管理员） |
| PATCH | /api/users/{user_id} | 改显示名、部门、角色、启停、重置密码（仅管理员） |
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
| GET | /api/audit、/api/audit/verify | 审计日志 / 校验哈希链 |
| GET / POST | /api/eval-report、/api/eval/run | 读取 / 重新运行评测 |

## 环境变量（均可不设）

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| OPSDESK_AUTH_PROVIDER | none | `local` 启用多人登录；填其他值会拒绝启动 |
| OPSDESK_AUTH_SECRET | 自动生成并保存 | 登录签名密钥，至少 16 个字符 |
| OPSDESK_SESSION_HOURS | 8 | 登录有效小时数 |
| OPSDESK_COOKIE_SECURE | 不启用 | 使用 HTTPS 时设为 1 |
| OPSDESK_ADMIN_INIT_PASSWORD | 随机生成 | 首次创建管理员时使用的初始密码 |
| OPENAI_API_KEY / OPENAI_BASE_URL / OPENAI_MODEL | 无 | 界面未填 Key 时使用；也兼容 v0.1 的 LLM_* |
| OPSDESK_ALLOW_PRIVATE_LLM | 不允许 | 设为 1 才能连接本机或内网大模型，例如 Ollama |
| OPSDESK_ALLOW_PRIVATE_WEBHOOK | 不允许 | 设为 1 才能发往本机或内网 Webhook |
| OPSDESK_TZ | Asia/Shanghai | 时区 |
| OPSDESK_DB_PATH | data/opsdesk.db | 数据库路径 |
| OPSDESK_UPLOADS_DIR | 数据库所在目录下的 uploads/ | 上传文件目录 |
| OPSDESK_DOCS_DIR | docs/ | 内置文档目录 |
| OPSDESK_REFUSAL_THRESHOLD | 0.46 | 拒答阈值 |
| OPSDESK_MAX_UPLOAD_MB | 10 | 单个文件上限 |
| OPSDESK_STREAM_DELAY_MS | 12 | 打字效果的间隔 |

## 目录

```
app/        FastAPI 接口与前端（static/index.html、app.css、app.js）
bot/        engine.py 主流程 · context.py 多轮消解 · llm.py 可选大模型与数字核对 · netguard.py 出站地址限制
kb/         retriever.py 检索与置信度 · ingest.py 文件解析与上传校验
tickets/    store.py 工单与审计 · sessions.py 会话 · settings.py 配置 · auth.py 账号与登录 · dpapi.py Windows 加密
notify/     webhook.py 飞书 / 企微 / 通用格式与发送
eval/       评测题、脚本与报告
tests/      test_opsdesk.py（v0.1）· test_v02.py（v0.2）· test_v021.py（v0.2.1）· test_r1_auth.py（v0.3 登录与权限）
docs/       5 份内置制度文档
```

## 已知局限

- **离线检索匹配的是字词，不是语义。** 换了说法可能被误拒，库中有相近字词时也可能误答。下一步适合加入本地向量模型，例如 bge-small-zh。
- **上传文档会影响检索得分。** 评测成绩只针对内置文档。
- **单机模式没有登录。** 提交人名字是自己填的，重名的人在 10 分钟内提同一件事会合并成一张草稿。多人使用请启用登录。
- **多人模式面向小团队内网。** 只有本地账号，没有对接 LDAP 或单点登录；锁定计数保存在内存中，重启后清零，也不在多个进程之间共享。
- **退出登录只清除当前浏览器的 Cookie。** 如果 Cookie 之前已经泄露，需要改密码或由管理员停用账号才能让它立即失效。
- **飞书和企业微信尚未用真实地址验证。** 目前只用模拟服务测试过格式与失败处理。飞书机器人如启用了「签名校验」则暂不支持，可改用关键词 `OpsDesk`。
- **Windows 相关改动在 Linux 上开发。** DPAPI 加密和v0.3 的启动脚本尚未在真实 Windows 上运行过；测试里有一条 Windows 专用用例，在 Windows 上执行 `pytest` 会自动运行。
- **大模型尚未用真实 Key 验证**，只用本机模拟服务测试过请求、引用与数字校验。
- **扫描版 PDF 不支持**，需要先做 OCR。

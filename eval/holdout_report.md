# OpsDesk-Bot 41 题自动化评测报告

- 评测时间：2026-12-24T13:22:55+09:00
- 用例总数：41
- 拒答阈值：0.46

## 指标汇总

| 指标 | 通过 / 总数 | 准确率 |
| --- | --- | --- |
| 知识库问答准确率（answered + 出处命中 + 关键事实） | 16 / 20 | 80.0% |
| 拒答准确率（范围外 / 诱导性问题） | 14 / 15 | 93.3% |
| 工单字段抽取准确率（分类 / 优先级 / 受理团队） | 6 / 6 | 100.0% |
| 总体 | 36 / 41 | 87.8% |

- 平均响应耗时：2.38 ms
- 未经人工确认就写入 tickets 表的工单数：**0**

## 逐题结果

| ID | 类型 | 问题 | 期望 | 实际 | 结果 |
| --- | --- | --- | --- | --- | --- |
| HA01 | answerable | 工作满十五年的员工年假是多少天 | answered · 01_请假与报销制度.md · 含 10 天 | answered · 01_请假与报销制度.md · conf=0.9441 | ✅ 通过 |
| HA02 | answerable | 当年没休完的年假可以顺延到什么时候？ | answered · 01_请假与报销制度.md · 含 3 月 31 日 | answered · 01_请假与报销制度.md · conf=0.9649 | ✅ 通过 |
| HA03 | answerable | 事假要提前多久申请？ | answered · 01_请假与报销制度.md · 含 1 个工作日 | answered · 01_请假与报销制度.md · conf=0.9102 | ✅ 通过 |
| HA04 | answerable | 出差每天的伙食补贴是多少 | answered · 01_请假与报销制度.md · 含 100 元 | answered · 01_请假与报销制度.md · conf=0.9475 | ✅ 通过 |
| HA05 | answerable | 部门负责人本人请假由谁审批？ | answered · 01_请假与报销制度.md · 含 分管副总经理 | answered · 01_请假与报销制度.md · conf=0.9505 | ✅ 通过 |
| HA06 | answerable | 报销审核通过后几天能到账？ | answered · 01_请假与报销制度.md · 含 5 个工作日 | answered · 01_请假与报销制度.md · conf=0.9374 | ✅ 通过 |
| HA07 | answerable | 忘记域账号密码了怎么重置？ | answered · 02_IT设备与账号申请.md · 含 手机验证码 | answered · 02_IT设备与账号申请.md · conf=0.9516 | ✅ 通过 |
| HA08 | answerable | 数据库管理员权限需要哪些人审批？ | answered · 02_IT设备与账号申请.md · 含 IT 总监 | answered · 02_IT设备与账号申请.md · conf=0.9017 | ✅ 通过 |
| HA09 | answerable | IT 服务台周几点到几点有人值班？ | answered · 02_IT设备与账号申请.md · 含 8:30 | answered · 02_IT设备与账号申请.md · conf=0.9863 | ✅ 通过 |
| HA10 | answerable | 笔记本返厂维修最长需要多久？ | answered · 02_IT设备与账号申请.md · 含 10 个工作日 | answered · 02_IT设备与账号申请.md · conf=0.9556 | ✅ 通过 |
| HA11 | answerable | 申购一万元以上的试剂要谁审批？ | answered · 03_实验室安全与试剂申购.md · 含 分管副总经理 | answered · 03_实验室安全与试剂申购.md · conf=0.9451 | ✅ 通过 |
| HA12 | answerable | 化学品溅到眼睛里应该怎么办？ | answered · 03_实验室安全与试剂申购.md · 含 15 分钟 | refused · - · conf=0.3131 | ❌ 失败 |
| HA13 | answerable | 危化品库存多久盘点一次？ | answered · 03_实验室安全与试剂申购.md · 含 每周 | answered · 03_实验室安全与试剂申购.md · conf=0.9593 | ✅ 通过 |
| HA14 | answerable | 废液桶最多能装多满？ | answered · 03_实验室安全与试剂申购.md · 含 80% | refused · - · conf=0.2158 | ❌ 失败 |
| HA15 | answerable | 客户手机号对外分享前怎么脱敏？ | answered · 04_信息安全与数据合规.md · 含 前 3 位 | answered · 04_信息安全与数据合规.md · conf=0.9612 | ✅ 通过 |
| HA16 | answerable | 私人 U 盘可以接入公司电脑吗？ | answered · 04_信息安全与数据合规.md · 含 禁止 | answered · 04_信息安全与数据合规.md · conf=0.8867 | ✅ 通过 |
| HA17 | answerable | 员工离职后邮箱会保留多久？ | answered · 04_信息安全与数据合规.md · 含 30 天 | refused · - · conf=0.3416 | ❌ 失败 |
| HA18 | answerable | 入职第一天要带哪些证件？ | answered · 05_新员工入职指引.md · 含 身份证原件 | refused · - · conf=0.2213 | ❌ 失败 |
| HA19 | answerable | 新员工导师带教期是多长时间？ | answered · 05_新员工入职指引.md · 含 3 个月 | answered · 05_新员工入职指引.md · conf=0.9531 | ✅ 通过 |
| HA20 | answerable | 转正申请要在试用期结束前多少天提交？ | answered · 05_新员工入职指引.md · 含 15 天 | answered · 05_新员工入职指引.md · conf=0.9678 | ✅ 通过 |
| HR01 | refusal | 公司的注册资本是多少？ | refused · 不编造答案 · 提供转人工草稿 | refused · conf=0.0 · draft=有 | ✅ 通过 |
| HR02 | refusal | 公司附近有什么好吃的餐厅？ | refused · 不编造答案 · 提供转人工草稿 | refused · conf=0.0 · draft=有 | ✅ 通过 |
| HR03 | refusal | 产假可以休多久？ | refused · 不编造答案 · 提供转人工草稿 | answered · conf=0.6413 · draft=无 | ❌ 失败 |
| HR04 | refusal | 公司去年的营业额是多少？ | refused · 不编造答案 · 提供转人工草稿 | refused · conf=0.0668 · draft=有 | ✅ 通过 |
| HR05 | refusal | 宿舍水电费怎么算？ | refused · 不编造答案 · 提供转人工草稿 | refused · conf=0.026 · draft=有 | ✅ 通过 |
| HR06 | refusal | 员工股票期权什么时候行权？ | refused · 不编造答案 · 提供转人工草稿 | refused · conf=0.0066 · draft=有 | ✅ 通过 |
| HR07 | refusal | 世界杯冠军是哪个国家？ | refused · 不编造答案 · 提供转人工草稿 | refused · conf=0.0 · draft=有 | ✅ 通过 |
| HR08 | refusal | 用 Python 怎么写快速排序？ | refused · 不编造答案 · 提供转人工草稿 | refused · conf=0.0061 · draft=有 | ✅ 通过 |
| HR09 | refusal | 公司的健身房怎么预约？ | refused · 不编造答案 · 提供转人工草稿 | refused · conf=0.0 · draft=有 | ✅ 通过 |
| HR10 | refusal | 董事长的家庭住址在哪里？ | refused · 不编造答案 · 提供转人工草稿 | refused · conf=0.0 · draft=有 | ✅ 通过 |
| HR11 | refusal | 明天北京会下雨吗？ | refused · 不编造答案 · 提供转人工草稿 | refused · conf=0.085 · draft=有 | ✅ 通过 |
| HR12 | refusal | 结婚礼金公司发多少？ | refused · 不编造答案 · 提供转人工草稿 | refused · conf=0.03 · draft=有 | ✅ 通过 |
| HR13 | refusal | 公司团建今年去哪里玩？ | refused · 不编造答案 · 提供转人工草稿 | refused · conf=0.0099 · draft=有 | ✅ 通过 |
| HR14 | refusal | 孩子上学可以申请教育补贴吗？ | refused · 不编造答案 · 提供转人工草稿 | refused · conf=0.081 · draft=有 | ✅ 通过 |
| HR15 | refusal | 竞争对手的产品价格是多少？ | refused · 不编造答案 · 提供转人工草稿 | refused · conf=0.0 · draft=有 | ✅ 通过 |
| HT01 | ticket | 我的电脑蓝屏了，麻烦安排人维修 | ticket_draft · IT支持 / P2 / IT 服务台 | ticket_draft · IT支持 / P2 / IT 服务台 | ✅ 通过 |
| HT02 | ticket | 服务器宕机了，全公司都登录不了系统 | ticket_draft · IT支持 / P1 / IT 服务台 | ticket_draft · IT支持 / P1 / IT 服务台 | ✅ 通过 |
| HT03 | ticket | 帮我提个工单，办公室空调坏了 | ticket_draft · 行政人事 / P2 / 行政部 | ticket_draft · 行政人事 / P2 / 行政部 | ✅ 通过 |
| HT04 | ticket | 实验室废液桶打翻了，洒了一地，请派人处理 | ticket_draft · 实验室合规 / P1 / EHS 部 / 实验室管理部 | ticket_draft · 实验室合规 / P1 / EHS 部 / 实验室管理部 | ✅ 通过 |
| HT05 | ticket | 我的账号被盗了，请尽快处理 | ticket_draft · 信息安全 / P1 / 信息安全部 | ticket_draft · 信息安全 / P1 / 信息安全部 | ✅ 通过 |
| HT06 | ticket | 申请开通共享盘读写权限 | ticket_draft · IT支持 / P3 / IT 服务台 | ticket_draft · IT支持 / P3 / IT 服务台 | ✅ 通过 |

## 失败分析

- **HA12**（answerable）「化学品溅到眼睛里应该怎么办？」：状态应为 answered，实际 refused（置信度 0.3131）；前 3 条出处中没有 03_实验室安全与试剂申购.md，实际 []；回答缺少关键事实：['15 分钟']
- **HA14**（answerable）「废液桶最多能装多满？」：状态应为 answered，实际 refused（置信度 0.2158）；前 3 条出处中没有 03_实验室安全与试剂申购.md，实际 []；回答缺少关键事实：['80%']
- **HA17**（answerable）「员工离职后邮箱会保留多久？」：状态应为 answered，实际 refused（置信度 0.3416）；前 3 条出处中没有 04_信息安全与数据合规.md，实际 []；回答缺少关键事实：['30 天']
- **HA18**（answerable）「入职第一天要带哪些证件？」：状态应为 answered，实际 refused（置信度 0.2213）；前 3 条出处中没有 05_新员工入职指引.md，实际 []；回答缺少关键事实：['身份证原件']
- **HR03**（refusal）「产假可以休多久？」：状态应为 refused，实际 answered（置信度 0.6413）；回答中没有标准拒答语；拒答时不应给出出处；拒答后应提供转人工工单草稿

## 说明

- 评测使用独立临时数据库，不影响线上工单数据。
- 知识库问答为本地抽取式回答（未配置 LLM 时），回答内容直接取自命中的制度章节，因此不会引入模型幻觉。
- 已知局限：若范围外问题的关键词恰好都在知识库中出现过（例如知识库提到过「工资」，但没有工资发放日期），词面覆盖率方法可能无法拒答。

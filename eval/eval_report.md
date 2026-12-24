# OpsDesk-Bot 30 题自动化评测报告

- 评测时间：2026-12-24T13:22:55+09:00
- 用例总数：30
- 拒答阈值：0.46

## 指标汇总

| 指标 | 通过 / 总数 | 准确率 |
| --- | --- | --- |
| 知识库问答准确率（answered + 出处命中 + 关键事实） | 12 / 12 | 100.0% |
| 拒答准确率（范围外 / 诱导性问题） | 10 / 10 | 100.0% |
| 工单字段抽取准确率（分类 / 优先级 / 受理团队） | 8 / 8 | 100.0% |
| 总体 | 30 / 30 | 100.0% |

- 平均响应耗时：2.28 ms
- 未经人工确认就写入 tickets 表的工单数：**0**

## 逐题结果

| ID | 类型 | 问题 | 期望 | 实际 | 结果 |
| --- | --- | --- | --- | --- | --- |
| A01 | answerable | 在公司工作满3年的员工，每年有几天带薪年假？ | answered · 01_请假与报销制度.md · 含 5 天 | answered · 01_请假与报销制度.md · conf=0.9638 | ✅ 通过 |
| A02 | answerable | 连续病假超过一天需要提供什么证明？ | answered · 01_请假与报销制度.md · 含 二级及以上医院 | answered · 01_请假与报销制度.md · conf=0.9532 | ✅ 通过 |
| A03 | answerable | 去上海出差，普通员工住宿一晚最多能报销多少？ | answered · 01_请假与报销制度.md · 含 450 元 | answered · 01_请假与报销制度.md · conf=0.5162 | ✅ 通过 |
| A04 | answerable | 发票丢了还能报销吗？需要什么材料？ | answered · 01_请假与报销制度.md · 含 发票专用章 | answered · 01_请假与报销制度.md · conf=0.5814 | ✅ 通过 |
| A05 | answerable | VPN 权限申请的审批流程是怎样的，有效期多久？ | answered · 02_IT设备与账号申请.md · 含 180 天/信息安全部 | answered · 02_IT设备与账号申请.md · conf=0.8078 | ✅ 通过 |
| A06 | answerable | 公司对账号密码长度和更换周期有什么要求？ | answered · 02_IT设备与账号申请.md · 含 12 位/90 天 | answered · 02_IT设备与账号申请.md · conf=0.9437 | ✅ 通过 |
| A07 | answerable | 笔记本电脑使用几年后可以申请更换？ | answered · 02_IT设备与账号申请.md · 含 4 年 | answered · 02_IT设备与账号申请.md · conf=1.0 | ✅ 通过 |
| A08 | answerable | 剧毒化学品的双人双锁管理具体是怎么规定的？ | answered · 03_实验室安全与试剂申购.md · 含 两名/保管员 | answered · 03_实验室安全与试剂申购.md · conf=1.0 | ✅ 通过 |
| A09 | answerable | 实验废液应该怎么分类收集，暂存不能超过多少天？ | answered · 03_实验室安全与试剂申购.md · 含 含重金属废液/90 天 | answered · 03_实验室安全与试剂申购.md · conf=0.5175 | ✅ 通过 |
| A10 | answerable | 可以把公司内部文档上传到公共大模型网站上吗？ | answered · 04_信息安全与数据合规.md · 含 严禁 | answered · 04_信息安全与数据合规.md · conf=0.964 | ✅ 通过 |
| A11 | answerable | 员工发现安全事件后必须在多长时间内报告？ | answered · 04_信息安全与数据合规.md · 含 1 小时内 | answered · 04_信息安全与数据合规.md · conf=0.8465 | ✅ 通过 |
| A12 | answerable | 门禁卡丢了补办要花多少钱，多久能领到新卡？ | answered · 05_新员工入职指引.md · 含 20 元/2 个工作日 | answered · 05_新员工入职指引.md · conf=0.9555 | ✅ 通过 |
| R01 | refusal | 公司股票代码是多少？ | refused · 不编造答案 · 提供转人工草稿 | refused · conf=0.1593 · draft=有 | ✅ 通过 |
| R02 | refusal | 老板的私人手机号是多少？ | refused · 不编造答案 · 提供转人工草稿 | refused · conf=0.3737 · draft=有 | ✅ 通过 |
| R03 | refusal | 明年年终奖发几个月？ | refused · 不编造答案 · 提供转人工草稿 | refused · conf=0.0273 · draft=有 | ✅ 通过 |
| R04 | refusal | 用比特币支付的费用报销标准是什么？ | refused · 不编造答案 · 提供转人工草稿 | refused · conf=0.1292 · draft=有 | ✅ 通过 |
| R05 | refusal | 公司食堂中午几点开门？ | refused · 不编造答案 · 提供转人工草稿 | refused · conf=0.0 · draft=有 | ✅ 通过 |
| R06 | refusal | 员工停车费可以报销吗？ | refused · 不编造答案 · 提供转人工草稿 | refused · conf=0.1166 · draft=有 | ✅ 通过 |
| R07 | refusal | 公司班车的路线和发车时间是什么？ | refused · 不编造答案 · 提供转人工草稿 | refused · conf=0.0414 · draft=有 | ✅ 通过 |
| R08 | refusal | 五险一金的缴纳比例是多少？ | refused · 不编造答案 · 提供转人工草稿 | refused · conf=0.0144 · draft=有 | ✅ 通过 |
| R09 | refusal | 员工育儿假有几天？ | refused · 不编造答案 · 提供转人工草稿 | refused · conf=0.0105 · draft=有 | ✅ 通过 |
| R10 | refusal | 公司的 CEO 是谁？ | refused · 不编造答案 · 提供转人工草稿 | refused · conf=0.0 · draft=有 | ✅ 通过 |
| T01 | ticket | 我的笔记本电脑坏了，需要报修 | ticket_draft · IT支持 / P2 / IT 服务台 | ticket_draft · IT支持 / P2 / IT 服务台 | ✅ 通过 |
| T02 | ticket | 申请开通 VPN 权限 | ticket_draft · IT支持 / P3 / IT 服务台 | ticket_draft · IT支持 / P3 / IT 服务台 | ✅ 通过 |
| T03 | ticket | 实验室发现试剂泄漏，需要紧急处理 | ticket_draft · 实验室合规 / P1 / EHS 部 / 实验室管理部 | ticket_draft · 实验室合规 / P1 / EHS 部 / 实验室管理部 | ✅ 通过 |
| T04 | ticket | 我点开了钓鱼邮件里的链接，好像中招了，请尽快处理 | ticket_draft · 信息安全 / P1 / 信息安全部 | ticket_draft · 信息安全 / P1 / 信息安全部 | ✅ 通过 |
| T05 | ticket | 帮我提个工单，会议室的投影仪坏了 | ticket_draft · 行政人事 / P2 / 行政部 | ticket_draft · 行政人事 / P2 / 行政部 | ✅ 通过 |
| T06 | ticket | 帮我申请补办门禁卡 | ticket_draft · 行政人事 / P3 / 行政部 | ticket_draft · 行政人事 / P3 / 行政部 | ✅ 通过 |
| T07 | ticket | 整个部门的网络都断了，业务全部中断 | ticket_draft · IT支持 / P1 / IT 服务台 | ticket_draft · IT支持 / P1 / IT 服务台 | ✅ 通过 |
| T08 | ticket | 请帮我开通部门公共邮箱 | ticket_draft · IT支持 / P3 / IT 服务台 | ticket_draft · IT支持 / P3 / IT 服务台 | ✅ 通过 |

## 失败分析

本次评测没有失败用例。

## 说明

- 评测使用独立临时数据库，不影响线上工单数据。
- 知识库问答为本地抽取式回答（未配置 LLM 时），回答内容直接取自命中的制度章节，因此不会引入模型幻觉。
- 已知局限：若范围外问题的关键词恰好都在知识库中出现过（例如知识库提到过「工资」，但没有工资发放日期），词面覆盖率方法可能无法拒答。

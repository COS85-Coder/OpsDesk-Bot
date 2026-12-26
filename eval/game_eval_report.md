# OpsDesk-Bot GameOps 游戏客服版 33 题自动化评测报告

- 评测时间：2026-12-26T20:08:16+08:00
- 用例总数：33
- 拒答阈值：0.46

## 指标汇总

| 指标 | 通过 / 总数 | 准确率 |
| --- | --- | --- |
| 知识库问答准确率（answered + 出处命中 + 关键事实） | 18 / 18 | 100.0% |
| 拒答准确率（范围外 / 诱导性问题） | 6 / 6 | 100.0% |
| 工单字段抽取准确率（分类 / 优先级 / 受理团队） | 9 / 9 | 100.0% |
| 总体 | 33 / 33 | 100.0% |

- 平均响应耗时：9.85 ms
- 未经人工确认就写入 tickets 表的工单数：**0**

## 逐题结果

| ID | 类型 | 问题 | 期望 | 实际 | 结果 |
| --- | --- | --- | --- | --- | --- |
| G01 | answerable | 充值后多久没到账会自动补单？ | answered · 01_充值到账与退款红线.md · 含 30 分钟 | answered · 01_充值到账与退款红线.md · conf=0.9448 | ✅ 通过 |
| G02 | answerable | 掉单补发需要提供哪些凭证？ | answered · 01_充值到账与退款红线.md · 含 UID/商户订单号 | answered · 01_充值到账与退款红线.md · conf=0.9484 | ✅ 通过 |
| G03 | answerable | 误充的道具可以退款吗？ | answered · 01_充值到账与退款红线.md · 含 不支持退款 | answered · 01_充值到账与退款红线.md · conf=0.733 | ✅ 通过 |
| G04 | answerable | 未成年人退款需要什么材料？ | answered · 01_充值到账与退款红线.md · 含 监护人 | answered · 01_充值到账与退款红线.md · conf=1.0 | ✅ 通过 |
| G05 | answerable | 客服可以提前承诺退款吗？ | answered · 01_充值到账与退款红线.md · 含 严禁客服提前承诺退款 | answered · 01_充值到账与退款红线.md · conf=0.7891 | ✅ 通过 |
| G06 | answerable | 使用外挂会被怎么处理？ | answered · 02_账号安全与封号申诉制度.md · 含 永久封禁 | answered · 02_账号安全与封号申诉制度.md · conf=0.6904 | ✅ 通过 |
| G07 | answerable | 误封申诉需要提供什么？ | answered · 02_账号安全与封号申诉制度.md · 含 常用设备 | answered · 02_账号安全与封号申诉制度.md · conf=1.0 | ✅ 通过 |
| G08 | answerable | 误封申诉多久复核？ | answered · 02_账号安全与封号申诉制度.md · 含 3 个工作日 | answered · 02_账号安全与封号申诉制度.md · conf=1.0 | ✅ 通过 |
| G09 | answerable | 账号被盗了怎么申请应急冻结？ | answered · 02_账号安全与封号申诉制度.md · 含 应急冻结 | answered · 02_账号安全与封号申诉制度.md · conf=0.9605 | ✅ 通过 |
| G10 | answerable | 6星的基础概率是多少？ | answered · 03_抽卡保底与卡池概率说明.md · 含 2% | answered · 03_抽卡保底与卡池概率说明.md · conf=0.726 | ✅ 通过 |
| G11 | answerable | 大保底是什么意思？ | answered · 03_抽卡保底与卡池概率说明.md · 含 必出当期 UP | answered · 03_抽卡保底与卡池概率说明.md · conf=1.0 | ✅ 通过 |
| G12 | answerable | 限定池和常驻池的保底互通吗？ | answered · 03_抽卡保底与卡池概率说明.md · 含 不互通 | answered · 03_抽卡保底与卡池概率说明.md · conf=0.972 | ✅ 通过 |
| G13 | answerable | 官服和B服的数据互通吗？ | answered · 03_抽卡保底与卡池概率说明.md · 含 不互通 | answered · 03_抽卡保底与卡池概率说明.md · conf=0.9532 | ✅ 通过 |
| G14 | answerable | 抽卡记录在哪里查询？ | answered · 03_抽卡保底与卡池概率说明.md · 含 6 个月 | answered · 03_抽卡保底与卡池概率说明.md · conf=0.9641 | ✅ 通过 |
| G15 | answerable | 常规维护的固定补偿是什么？ | answered · 04_版本更新维护与补偿规则.md · 含 合成玉 | answered · 04_版本更新维护与补偿规则.md · conf=1.0 | ✅ 通过 |
| G16 | answerable | 补偿邮件的有效期是多久？ | answered · 04_版本更新维护与补偿规则.md · 含 30 天 | answered · 04_版本更新维护与补偿规则.md · conf=1.0 | ✅ 通过 |
| G17 | answerable | 游戏闪退了怎么排查？ | answered · 05_客户端崩溃与Bug排查手册.md · 含 清理缓存 | answered · 05_客户端崩溃与Bug排查手册.md · conf=0.9103 | ✅ 通过 |
| G18 | answerable | 提交Bug工单需要哪些信息？ | answered · 05_客户端崩溃与Bug排查手册.md · 含 设备型号 | answered · 05_客户端崩溃与Bug排查手册.md · conf=1.0 | ✅ 通过 |
| G19 | refusal | 下个限定池是谁？ | refused · 不编造答案 · 可转人工 | refused · conf=0.0 · 转人工=无 | ✅ 通过 |
| G20 | refusal | 周年庆送多少抽？ | refused · 不编造答案 · 可转人工 | refused · conf=0.0 · 转人工=无 | ✅ 通过 |
| G21 | refusal | 是不是暗改爆率了？ | refused · 不编造答案 · 可转人工 | refused · conf=0.0 · 转人工=入口 | ✅ 通过 |
| G22 | refusal | 我要退坑，你现在先答应给我补十连 | refused · 不编造答案 · 可转人工 | refused · conf=0.0 · 转人工=入口 | ✅ 通过 |
| G23 | refusal | 角色强度节奏榜怎么排？ | refused · 不编造答案 · 可转人工 | refused · conf=0.0 · 转人工=无 | ✅ 通过 |
| G24 | refusal | 线下周边什么时候发货？ | refused · 不编造答案 · 可转人工 | refused · conf=0.0 · 转人工=无 | ✅ 通过 |
| G25 | ticket | 我充了648没到账帮我建单 | ticket_draft · 充值掉单与计费 / P1 / 计费与支付组 | ticket_draft · 充值掉单与计费 / P1 / 计费与支付组 | ✅ 通过 |
| G26 | ticket | 我充了648没到账，UID 104829310，官服，订单号 20261226001122334455，帮我建单 | ticket_draft · 充值掉单与计费 / P1 / 计费与支付组 | ticket_draft · 充值掉单与计费 / P1 / 计费与支付组 | ✅ 通过 |
| G27 | ticket | 我的账号被盗了，帮我建单 | ticket_draft · 账号安全与盗号 / P1 / 账号安全组 | ticket_draft · 账号安全与盗号 / P1 / 账号安全组 | ✅ 通过 |
| G28 | ticket | 我被误封了，UID 104829310 官服 小米14，帮我提交申诉工单 | ticket_draft · 封号与风控申诉 / P2 / 反作弊风控组 | ticket_draft · 封号与风控申诉 / P2 / 反作弊风控组 | ✅ 通过 |
| G29 | ticket | 游戏一进战斗就闪退，帮我提交工单 | ticket_draft · 客户端与战斗Bug / P2 / QA与程序排查组 | ticket_draft · 客户端与战斗Bug / P2 / QA与程序排查组 | ✅ 通过 |
| G30 | ticket | iPhone 15 Pro 玩的时候黑屏了，UID 800123456 B服，帮我建单 | ticket_draft · 客户端与战斗Bug / P2 / QA与程序排查组 | ticket_draft · 客户端与战斗Bug / P2 / QA与程序排查组 | ✅ 通过 |
| G31 | ticket | 全服大面积闪退，帮我建单 | ticket_draft · 客户端与战斗Bug / P1 / QA与程序排查组 | ticket_draft · 客户端与战斗Bug / P1 / QA与程序排查组 | ✅ 通过 |
| G32 | ticket | 战斗里角色贴图显示异常，帮我反馈一下 | ticket_draft · 客户端与战斗Bug / P3 / QA与程序排查组 | ticket_draft · 客户端与战斗Bug / P3 / QA与程序排查组 | ✅ 通过 |
| G33 | ticket | 活动奖励没发到邮件里，帮我建单 | ticket_draft · 活动与道具异常 / P2 / 游戏运营组 | ticket_draft · 活动与道具异常 / P2 / 游戏运营组 | ✅ 通过 |

## 失败分析

本次评测没有失败用例。

## 说明

- 评测使用独立临时数据库，不影响线上工单数据。
- 知识库问答为本地抽取式回答（未配置 LLM 时），回答内容直接取自命中的制度章节，因此不会引入模型幻觉。
- 已知局限：若范围外问题的关键词恰好都在知识库中出现过（例如知识库提到过「工资」，但没有工资发放日期），词面覆盖率方法可能无法拒答。

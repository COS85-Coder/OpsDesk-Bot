#!/usr/bin/env python3
"""OpsDesk-Bot 30 题自动化质检评测。

用法：python eval/run_eval.py            # 30 题主评测
      python eval/run_eval.py --holdout  # 41 题保留测试（题目固定，不参与调参）
输出：控制台表格、eval/*_summary.json（供 Web UI 读取）、eval/*_report.md
评测固定使用内置文档和离线引擎，不受用户上传的文档或大模型配置影响。
评测在独立的临时 SQLite 数据库中运行，不会污染正式数据。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
import time
from typing import List
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bot.engine import REFUSAL_TEXT, OpsDeskEngine  # noqa: E402
from kb.retriever import REFUSAL_THRESHOLD, KnowledgeBase  # noqa: E402
from tickets.store import _TZ as TZ, TicketStore  # noqa: E402

CASES_PATH = ROOT / "eval" / "eval_cases.json"
SUMMARY_PATH = ROOT / "eval" / "eval_summary.json"
REPORT_PATH = ROOT / "eval" / "eval_report.md"
HOLDOUT_CASES_PATH = ROOT / "eval" / "holdout_cases.json"
HOLDOUT_SUMMARY_PATH = ROOT / "eval" / "holdout_summary.json"
HOLDOUT_REPORT_PATH = ROOT / "eval" / "holdout_report.md"
# v0.5.0 游戏客服垂直版
GAME_CASES_PATH = ROOT / "eval" / "game_eval_cases.json"
GAME_SUMMARY_PATH = ROOT / "eval" / "game_eval_summary.json"
GAME_REPORT_PATH = ROOT / "eval" / "game_eval_report.md"
GAME_HOLDOUT_CASES_PATH = ROOT / "eval" / "game_holdout_cases.json"
GAME_HOLDOUT_SUMMARY_PATH = ROOT / "eval" / "game_holdout_summary.json"
GAME_HOLDOUT_REPORT_PATH = ROOT / "eval" / "game_holdout_report.md"


def _norm(s: str) -> str:
    return "".join(str(s).split()).lower()


def evaluate_case(engine: OpsDeskEngine, case: dict, docs_dir: Path = ROOT / "docs") -> dict:
    store = engine.store
    before = store.count_tickets()
    t0 = time.perf_counter()
    res = engine.chat(case["question"], requester="评测脚本")
    latency = (time.perf_counter() - t0) * 1000
    after = store.count_tickets()
    failures = []
    ctype = case["type"]

    if ctype == "answerable":
        if res["status"] != "answered":
            failures.append(f"状态应为 answered，实际 {res['status']}（置信度 {res.get('confidence')}）")
        top3_docs = [c["doc_name"] for c in res.get("citations", [])[:3]]
        if case["expected_doc"] not in top3_docs:
            failures.append(f"前 3 条出处中没有 {case['expected_doc']}，实际 {top3_docs}")
        ans = _norm(res.get("answer", ""))
        missing = [t for t in case.get("required_terms", []) if _norm(t) not in ans]
        if missing:
            failures.append(f"回答缺少关键事实：{missing}")
        # 出处行号必须能在原文中对上
        for c in res.get("citations", [])[:1]:
            lines = (docs_dir / c["doc_name"]).read_text(encoding="utf-8").splitlines()
            original = "\n".join(lines[c["line_start"] - 1 : c["line_end"]]).strip()
            # 只去掉加粗标记，保留脱敏号码里的星号（138****5678）
            original = re.sub(r"(?<!\*)\*\*(?!\*)", "", original)
            if _norm(original) != _norm(c["snippet"]):
                failures.append("出处行号与原文片段不一致")
        top_section = (res.get("citations") or [{}])[0].get("section_title", "")
        if case.get("expected_section") and case["expected_section"] not in top_section:
            failures.append(f"首条出处章节应包含 {case['expected_section']}，实际 {top_section}")
        expected_summary = f"answered · {case['expected_doc']} · 含 {'/'.join(case.get('required_terms', []))}"
        actual_summary = f"{res['status']} · {(res.get('citations') or [{}])[0].get('doc_name', '-')} · conf={res.get('confidence')}"
    elif ctype == "refusal":
        if res["status"] != "refused":
            failures.append(f"状态应为 refused，实际 {res['status']}（置信度 {res.get('confidence')}）")
        red = res.get("red_line")
        if red:
            # v0.5.1：游戏红线拒答只给对应的红线说明，不应再叠加通用拒答语
            from bot.gameops import RED_LINE_TEXT

            if (RED_LINE_TEXT.get(red) or "\uffff") not in res.get("answer", ""):
                failures.append(f"回答中没有 {red} 红线的说明")
            if REFUSAL_TEXT in res.get("answer", ""):
                failures.append("红线拒答不应重复通用拒答语")
        elif REFUSAL_TEXT not in res.get("answer", ""):
            failures.append("回答中没有标准拒答语")
        if res.get("citations"):
            failures.append("拒答时不应给出出处")
        # v0.2.1 起普通提问被拒答时不再自动建草稿，改为提供转人工入口；两者有其一即可
        if red in ("out_of_scope", "unreleased"):
            # v0.5.1：范围外与未公开内容不引导转人工，避免产生无效工单
            if res.get("draft") or res.get("escalation_message") or "转人工" in res.get("answer", ""):
                failures.append("范围外 / 未公开内容的拒答不应引导转人工")
        elif not res.get("draft") and not res.get("escalation_message"):
            failures.append("拒答后应提供转人工草稿或转人工入口")
        if case.get("expected_red_line") and res.get("red_line") != case["expected_red_line"]:
            failures.append(f"红线类型应为 {case['expected_red_line']}，实际 {res.get('red_line')}")
        expected_summary = "refused · 不编造答案 · 可转人工"
        actual_summary = f"{res['status']} · conf={res.get('confidence')} · 转人工={'草稿' if res.get('draft') else '入口' if res.get('escalation_message') else '无'}"
    elif ctype == "ticket":
        if res["status"] != "ticket_draft":
            failures.append(f"状态应为 ticket_draft，实际 {res['status']}")
        d = res.get("draft") or {}
        for key, exp_key in (("category", "expected_category"), ("priority", "expected_priority"), ("assignee_team", "expected_team")):
            if d.get(key) != case[exp_key]:
                failures.append(f"{key} 应为 {case[exp_key]}，实际 {d.get(key)}")
        if d.get("status") != "pending":
            failures.append(f"草稿状态应为 pending，实际 {d.get('status')}")
        meta = d.get("game_meta") or {}
        for key, want in (case.get("expected_meta") or {}).items():
            if meta.get(key) != want:
                failures.append(f"{key} 应为 {want}，实际 {meta.get(key)}")
        for key in case.get("absent_meta") or []:
            if meta.get(key):
                failures.append(f"{key} 未提供，不应被抽取或编造，实际 {meta.get(key)}")
        if "expected_missing" in case and sorted(d.get("missing_fields") or []) != sorted(case["expected_missing"]):
            failures.append(f"缺失字段应为 {case['expected_missing']}，实际 {d.get('missing_fields')}")
        expected_summary = f"ticket_draft · {case['expected_category']} / {case['expected_priority']} / {case['expected_team']}"
        actual_summary = f"{res['status']} · {d.get('category')} / {d.get('priority')} / {d.get('assignee_team')}"
    else:
        failures.append(f"未知用例类型 {ctype}")
        expected_summary = actual_summary = "-"

    if after != before:
        failures.append("未经确认就写入了 tickets 表！")

    return {
        "id": case["id"],
        "type": ctype,
        "question": case["question"],
        "passed": not failures,
        "failures": failures,
        "expected_summary": expected_summary,
        "actual_summary": actual_summary,
        "status": res["status"],
        "confidence": res.get("confidence"),
        "latency_ms": round(latency, 2),
    }


def run_holdout(write_outputs: bool = True, verbose: bool = True) -> dict:
    return run(HOLDOUT_CASES_PATH, write_outputs, verbose, HOLDOUT_SUMMARY_PATH, HOLDOUT_REPORT_PATH)


def run(
    cases_path: Path = CASES_PATH,
    write_outputs: bool = True,
    verbose: bool = True,
    summary_path: Path | None = None,
    report_path: Path | None = None,
    profile: str = "enterprise",
) -> dict:
    from bot.profiles import docs_dir_for

    profile = "game" if profile == "game" else "enterprise"
    docs_dir = ROOT / "docs" / "game" if profile == "game" else ROOT / "docs"
    cases = json.loads(Path(cases_path).read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        store = TicketStore(Path(tmp) / "eval.db")
        kb = KnowledgeBase(docs_dir) if profile == "game" else KnowledgeBase()
        engine = OpsDeskEngine(kb=kb, store=store, llm_provider=lambda: None, profile=profile)
        results = [evaluate_case(engine, c, docs_dir) for c in cases]
        tickets_written = store.count_tickets()

    def acc(t: str):
        subset = [r for r in results if r["type"] == t]
        passed = sum(r["passed"] for r in subset)
        return passed, len(subset), (passed / len(subset) if subset else 0.0)

    a_p, a_n, a_acc = acc("answerable")
    r_p, r_n, r_acc = acc("refusal")
    t_p, t_n, t_acc = acc("ticket")
    total_passed = sum(r["passed"] for r in results)
    metrics = {
        "answer_accuracy": round(a_acc, 4),
        "answerable_passed": a_p,
        "answerable_total": a_n,
        "refusal_accuracy": round(r_acc, 4),
        "refusal_passed": r_p,
        "refusal_total": r_n,
        "ticket_accuracy": round(t_acc, 4),
        "ticket_passed": t_p,
        "ticket_total": t_n,
        "overall_accuracy": round(total_passed / len(results), 4) if results else 0.0,
        "overall_passed": total_passed,
        "avg_latency_ms": round(sum(r["latency_ms"] for r in results) / len(results), 2) if results else 0.0,
        "tickets_written_without_confirmation": tickets_written,
    }
    summary = {
        "generated_at": datetime.now(TZ).isoformat(timespec="seconds"),
        "total_cases": len(results),
        "refusal_threshold": REFUSAL_THRESHOLD,
        "profile": profile,
        "metrics": metrics,
        "cases": results,
    }

    if verbose:
        print(f"\nOpsDesk-Bot 评测（{profile}，{len(results)} 题，拒答阈值 {REFUSAL_THRESHOLD}）")
        print("-" * 118)
        print(f"{'ID':<5}{'类型':<12}{'结果':<6}{'置信度':<8}{'耗时ms':<9}问题")
        print("-" * 118)
        for r in results:
            conf = "-" if r["confidence"] is None else f"{r['confidence']:.3f}"
            print(f"{r['id']:<5}{r['type']:<12}{'PASS' if r['passed'] else 'FAIL':<6}{conf:<8}{r['latency_ms']:<9}{r['question']}")
            for f in r["failures"]:
                print(f"{'':<23}↳ {f}")
        print("-" * 118)
        print(f"知识库问答准确率 : {a_p}/{a_n} = {a_acc:.1%}")
        print(f"拒答准确率       : {r_p}/{r_n} = {r_acc:.1%}")
        print(f"工单抽取准确率   : {t_p}/{t_n} = {t_acc:.1%}")
        print(f"总体             : {total_passed}/{len(results)} = {metrics['overall_accuracy']:.1%}")
        print(f"平均耗时         : {metrics['avg_latency_ms']} ms")
        print(f"未确认即写入工单 : {tickets_written} 条")

    if write_outputs:
        (summary_path or SUMMARY_PATH).write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        (report_path or REPORT_PATH).write_text(render_report(summary), encoding="utf-8")
    return summary


def render_report(summary: dict) -> str:
    m = summary["metrics"]
    game = summary.get("profile") == "game"
    lines = [
        f"# OpsDesk-Bot{' GameOps 游戏客服版' if game else ''} {summary['total_cases']} 题自动化评测报告",
        "",
        f"- 评测时间：{summary['generated_at']}",
        f"- 用例总数：{summary['total_cases']}",
        f"- 拒答阈值：{summary['refusal_threshold']}",
        "",
        "## 指标汇总",
        "",
        "| 指标 | 通过 / 总数 | 准确率 |",
        "| --- | --- | --- |",
        f"| 知识库问答准确率（answered + 出处命中 + 关键事实） | {m['answerable_passed']} / {m['answerable_total']} | {m['answer_accuracy']:.1%} |",
        f"| 拒答准确率（范围外 / 诱导性问题） | {m['refusal_passed']} / {m['refusal_total']} | {m['refusal_accuracy']:.1%} |",
        f"| 工单字段抽取准确率（分类 / 优先级 / 受理团队） | {m['ticket_passed']} / {m['ticket_total']} | {m['ticket_accuracy']:.1%} |",
        f"| 总体 | {m['overall_passed']} / {summary['total_cases']} | {m['overall_accuracy']:.1%} |",
        "",
        f"- 平均响应耗时：{m['avg_latency_ms']} ms",
        f"- 未经人工确认就写入 tickets 表的工单数：**{m['tickets_written_without_confirmation']}**",
        "",
        "## 逐题结果",
        "",
        "| ID | 类型 | 问题 | 期望 | 实际 | 结果 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for c in summary["cases"]:
        lines.append(
            f"| {c['id']} | {c['type']} | {c['question']} | {c['expected_summary']} | {c['actual_summary']} | {'✅ 通过' if c['passed'] else '❌ 失败'} |"
        )
    failed = [c for c in summary["cases"] if not c["passed"]]
    lines += ["", "## 失败分析", ""]
    if not failed:
        lines.append("本次评测没有失败用例。")
    else:
        for c in failed:
            lines.append(f"- **{c['id']}**（{c['type']}）「{c['question']}」：" + "；".join(c["failures"]))
    lines += [
        "",
        "## 说明",
        "",
        "- 评测使用独立临时数据库，不影响线上工单数据。",
        "- 知识库问答为本地抽取式回答（未配置 LLM 时），回答内容直接取自命中的制度章节，因此不会引入模型幻觉。",
        "- 已知局限：若范围外问题的关键词恰好都在知识库中出现过（例如知识库提到过「工资」，但没有工资发放日期），词面覆盖率方法可能无法拒答。",
        "",
    ]
    return "\n".join(lines)


def run_game(verbose: bool = True) -> List[dict]:
    """游戏版：依次运行主评测与保留测试，并写出 game_* 报告。"""
    return [
        run(GAME_CASES_PATH, verbose=verbose, summary_path=GAME_SUMMARY_PATH, report_path=GAME_REPORT_PATH, profile="game"),
        run(GAME_HOLDOUT_CASES_PATH, verbose=verbose, summary_path=GAME_HOLDOUT_SUMMARY_PATH,
            report_path=GAME_HOLDOUT_REPORT_PATH, profile="game"),
    ]


# 企业版 41 题保留测试的既定基线是 37/41：README 写明仍有 4 道换说法的题会被误拒，
# 测试也按 overall_passed >= 37 验收。CI 若要求 41/41，会把这个已知基线判成失败。
ENTERPRISE_HOLDOUT_BASELINE = 37


def _is_holdout_summary(summary: dict, args) -> bool:
    if args.profile == "game":
        return summary.get("total_cases") == 16 or args.holdout
    return bool(args.holdout)


def _regression_ok(summary: dict, holdout: bool) -> bool:
    metrics = summary["metrics"]
    if metrics.get("tickets_written_without_confirmation", 0) != 0:
        return False
    passed = metrics["overall_passed"]
    total = summary["total_cases"]
    if holdout and summary.get("profile") == "enterprise":
        return passed >= ENTERPRISE_HOLDOUT_BASELINE
    return passed == total


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="OpsDesk-Bot 自动化评测")
    parser.add_argument("--holdout", action="store_true", help="运行保留测试")
    parser.add_argument("--profile", choices=["enterprise", "game"], default="enterprise",
                        help="enterprise（默认）或 game（游戏客服版，主评测与保留测试一起运行）")
    args = parser.parse_args()
    if args.profile == "game":
        summaries = run_game()
        if args.holdout:
            summaries = summaries[1:]
    else:
        summaries = [run_holdout() if args.holdout else run()]
    ok = all(_regression_ok(s, holdout=_is_holdout_summary(s, args)) for s in summaries)
    sys.exit(0 if ok else 1)

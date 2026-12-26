"use strict";
const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => [...r.querySelectorAll(s)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const icon = (n, c = "") => `<svg class="${c}" aria-hidden="true"><use href="#i-${n}"/></svg>`;
const CATS = ["IT支持", "行政人事", "实验室合规", "信息安全", "其他"];
const TEAMS = { "IT支持": "IT 服务台", "行政人事": "人力资源部 / 行政部", "实验室合规": "EHS 部 / 实验室管理部", "信息安全": "信息安全部", "其他": "综合服务台" };
const TSTATUS = { open: ["待处理", "amber"], in_progress: ["处理中", "cyan"], resolved: ["已解决", "green"], closed: ["已关闭", "dim"] };
const NEXT = { open: ["in_progress", "resolved", "closed"], in_progress: ["resolved", "closed", "open"], resolved: ["closed", "in_progress"], closed: [] };
const RED_LINE_BADGE = { unreleased: ["红线 · 未公开内容", "rose"], drop_rate: ["红线 · 概率质疑", "rose"], promise: ["红线 · 禁止承诺", "rose"], out_of_scope: ["红线 · 超范围", "rose"] };
const REPLY = { answered: ["依据原文作答", "green"], refused: ["知识库没有依据", "rose"], ticket_draft: ["工单待您确认", "amber"], smalltalk: ["使用说明", "dim"] };
const HOOK = { sent: ["通知已发送", "green"], failed: ["通知发送失败", "rose"], skipped: ["未发送通知", "dim"] };
const ACTIONS = {
  kb_query: "知识问答", kb_refusal: "拒答", ticket_drafted: "生成草稿", ticket_draft_reused: "沿用草稿", ticket_confirmed: "确认工单",
  ticket_cancelled: "取消草稿", ticket_status_updated: "变更状态", webhook_delivery: "工单通知", webhook_test: "测试通知",
  kb_doc_uploaded: "上传文档", kb_doc_deleted: "删除文档", settings_updated: "修改配置", session_deleted: "删除会话",
  login_success: "登录成功", login_failed: "登录失败", logout: "退出登录", password_changed: "修改密码",
  user_created: "新建用户", user_updated: "修改用户", user_disabled: "停用用户", role_changed: "变更角色", identity_override_attempt: "冒用身份", eval_run: "运行评测", ticket_context_viewed: "查看工单原对话",
  ticket_replied: "工单回复", ticket_reopened: "重开工单",
};
const ROLES = {
  employee: ["员工", "dim", "提问、提交工单，只能看到自己的会话和工单。"],
  agent: ["处理人", "cyan", "另外能看到并处理本团队受理的工单。部门必须选择受理团队。"],
  auditor: ["审计员", "amber", "只读查看全部工单、评测和审计日志。"],
  admin: ["管理员", "green", "可以使用全部功能，包括用户管理和系统配置。"],
};
const TABS = { employee: ["chat", "tickets"], agent: ["chat", "tickets"], auditor: ["tickets", "eval"], admin: ["chat", "tickets", "kb", "eval", "users"] };
const LOGIN_FAIL = { bad_password: "密码错误", unknown_user: "用户不存在", user_disabled: "账号已停用", locked: "锁定期间尝试" };
let ME = null; // 当前账号；单机模式下始终为 null
const can = (...roles) => !ME || roles.includes(ME.role);
const csrf = () => document.cookie.match(/(?:^|; )opsdesk_csrf=([^;]*)/)?.[1] || "";
const roleBadge = (r) => `<span class="role r-${r}">${ROLES[r][0]}</span>`;
let PROFILE = { id: "enterprise" };
let STARTERS = [
  ["查制度", "请事假要找谁审批？"], ["查标准", "一线城市普通员工出差住宿标准是多少？"],
  ["报修", "我的笔记本电脑坏了，需要报修"], ["申请权限", "申请开通 VPN 权限"],
];
const tag = ([t, c]) => `<span class="tag c-${c}">${t}</span>`;
const time = (iso) => (iso || "").slice(5, 16).replace("T", " ");
const size = (n) => (n < 1024 ? n + " B" : n < 1048576 ? (n / 1024).toFixed(1) + " KB" : (n / 1048576).toFixed(1) + " MB");

async function api(path, opt = {}) {
  const o = { ...opt, headers: { ...opt.headers } };
  if (o.json !== undefined) { o.body = JSON.stringify(o.json); o.headers["Content-Type"] = "application/json"; o.method ||= "POST"; }
  if (o.method && o.method !== "GET") o.headers["X-CSRF-Token"] = csrf();
  let r;
  try { r = await fetch(path, o); } catch { throw new Error("连接不上服务，请确认程序还在运行"); }
  const d = await r.json().catch(() => ({}));
  if (!r.ok) {
    if (r.status === 401 && path !== "/api/auth/login") expired();
    if (r.status === 403 && d.code === "password_change_required") askPassword(true);
    throw new Error(typeof d.detail === "string" ? d.detail : "填写的内容不符合要求，请检查后重试");
  }
  return d;
}
let toastTimer;
function toast(t) { if (!$("#login").hidden) return; const e = $("#toast"); e.textContent = t; e.classList.add("on"); clearTimeout(toastTimer); toastTimer = setTimeout(() => e.classList.remove("on"), 3200); }

/* ---------- Markdown（先转义，再加标签） ---------- */
function inline(s) {
  // 连续 3 个以上的星号是脱敏号码（138****5678），先换成占位符，避免被当成加粗标记
  return esc(s).replace(/\*{3,}/g, (m) => "\u0001".repeat(m.length)).replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>").replace(/\u0001/g, "*");
}
function md(text, line = inline) {
  const L = text.split("\n"); let out = "", i = 0;
  const cells = (r) => r.trim().replace(/^\||\|$/g, "").split("|").map((c) => c.trim());
  const LI = /^(\s*)([-*]|\d+[.)])\s+(.*)$/;
  function list(ind) {
    const ord = /\d/.test(L[i].match(LI)[2]); let h = ord ? `<ol start="${parseInt(L[i].match(LI)[2])}">` : "<ul>";
    while (i < L.length) {
      const m = L[i].match(LI); if (!m || m[1].length < ind) break;
      if (m[1].length > ind) { h = h.replace(/<\/li>$/, "") + list(m[1].length) + "</li>"; continue; }
      h += "<li>" + line(m[3]) + "</li>"; i++;
    }
    return h + (ord ? "</ol>" : "</ul>");
  }
  while (i < L.length) {
    const s = L[i];
    if (!s.trim()) { i++; continue; }
    const h = s.match(/^(#{1,6})\s+(.*)$/);
    if (h) { out += `<h3 class="l${h[1].length}">${line(h[2])}</h3>`; i++; continue; }
    if (LI.test(s)) { out += list(s.match(LI)[1].length); continue; }
    if (s.trim().startsWith("|")) {
      const rows = []; while (i < L.length && L[i].trim().startsWith("|")) rows.push(L[i++]);
      const sep = rows[1] && /^[\s|:-]+$/.test(rows[1]);
      const body = rows.slice(sep ? 2 : 0).map((r) => "<tr>" + cells(r).map((c) => "<td>" + line(c) + "</td>").join("") + "</tr>").join("");
      out += "<table>" + (sep ? "<thead><tr>" + cells(rows[0]).map((c) => "<th>" + line(c) + "</th>").join("") + "</tr></thead>" : "") + "<tbody>" + body + "</tbody></table>"; continue;
    }
    if (s.startsWith(">")) { const q = []; while (i < L.length && L[i].startsWith(">")) q.push(line(L[i++].replace(/^>\s?/, ""))); out += "<blockquote>" + q.join("<br>") + "</blockquote>"; continue; }
    out += "<p>" + line(s) + "</p>"; i++;
  }
  return out;
}

/* ---------- 回答渲染 ---------- */
const citeBtn = (c, n) => `<button type="button" class="cite" data-doc="${esc(c.doc_name)}" data-sec="${esc(c.chunk_id)}" title="查看原文：${esc(c.section_title)}">${n}</button>`;
function answerHtml(text, cites) {
  let html = "";
  for (const part of text.split(/^(根据《.+》§ .+：)$/m)) {
    const m = part.match(/^根据《(.+)》§ (.+)：$/);
    if (m) {
      const n = cites.findIndex((c) => c.doc_name === m[1] && c.section_title === m[2]);
      html += `<div class="src"><span>${esc(m[2])}</span>${n >= 0 ? citeBtn(cites[n], n + 1) : ""}</div>`;
    } else html += md(part, (s) => inline(s).replace(/\[(\d+)\]/g, (x, n) => (cites[n - 1] ? citeBtn(cites[n - 1], n) : x)));
  }
  return html;
}
const place = (c) => (c.page ? `第 ${c.page} 页 · ` : "") + `L${c.line_start}-${c.line_end}`;

function stepHtml(s) {
  const d = s.detail || {}; let body = "", color = "var(--cyan)";
  if (s.status === "skipped") color = "#4B5364";
  if (s.key === "intent") {
    body = d.used ? `<div class="kv">结合上文 <b>${esc(d.resolved_query)}</b></div>` : "";
    body += `<div class="kv">${esc(d.reason)}</div>`;
  } else if (s.key === "retrieval" && d.candidates) {
    const ok = d.confidence >= d.threshold; color = ok ? "var(--green)" : "var(--rose)";
    body = `<div class="meter" style="--c:${color}"><span class="mono">置信度 ${d.confidence.toFixed(3)}</span><span class="trk"><i style="width:${Math.min(100, d.confidence * 100)}%"></i><u style="left:${d.threshold * 100}%"></u></span><span class="mono dim">阈值 ${d.threshold}</span></div>
      <div class="kv">${esc(d.method)} · 共 ${d.chunks_total} 个章节${d.oov_terms.length ? " · 库中没有：<b>" + esc(d.oov_terms.slice(0, 6).join("、")) + "</b>" : ""}</div>` +
      d.candidates.map((c) => `<button type="button" class="cand" data-doc="${esc(c.doc_name)}" data-sec="${esc(c.chunk_id)}"><span><b class="n">${esc(c.section_title)}</b>${c.cited ? '<span class="badge">已引用</span>' : ""}<span class="mono">BM25 ${c.score.toFixed(2)}</span></span><p>${esc(c.snippet.replace(/\|?\s*-{3,}\s*/g, " ").replace(/[|\s]+/g, " ").replace(/^ ?- /, ""))}</p></button>`).join("");
  } else if (s.key === "decision") {
    color = { answer: "var(--green)", refuse: "var(--rose)", ticket_draft: "var(--amber)" }[d.decision];
    body = `<div class="kv">${esc(d.rule)}</div>` + (d.fallback_reason ? `<div class="kv">改用原文摘录：<b>${esc(d.fallback_reason)}</b></div>` : "");
  } else if (s.key === "timing") {
    color = "#4B5364";
    body = `<div class="kv mono">${d.breakdown.map((b) => esc(b.title) + " " + b.ms + " ms").join("  /  ")}</div>`;
  }
  return `<div class="st" style="--c:${color}"><div class="st-h"><b>${esc(s.title)}</b><span>${esc(s.summary)}</span>${s.key === "timing" ? "" : `<span class="mono">${s.ms} ms</span>`}</div>${body}</div>`;
}

class Reply {
  constructor() {
    this.el = document.createElement("div"); this.el.className = "a";
    this.el.innerHTML = `<div class="trace"><button type="button" aria-expanded="false">${icon("chev", "chev")}<b>思考与工具轨迹</b><span class="sum">正在处理</span><span class="mono"></span></button><div class="steps"></div></div><div class="status"></div><div class="md caret"></div><div class="extra"></div>`;
    this.steps = []; this.live = null; this.cites = [];
    $(".trace > button", this.el).onclick = (e) => { const o = $(".trace", this.el).classList.toggle("open"); e.currentTarget.setAttribute("aria-expanded", o); };
  }
  trace(s) {
    this.steps.push(s); $(".steps", this.el).insertAdjacentHTML("beforeend", stepHtml(s));
    if (s.key === "timing") $(".trace .mono", this.el).textContent = s.ms + " ms"; else $(".sum", this.el).textContent = s.summary;
    if (s.key === "retrieval") this.cites = (s.detail.candidates || []).filter((c) => c.cited);
  }
  // 流式阶段只往同一个文本节点追加，不反复重排；完整的 Markdown 和引用按钮在 final 时渲染一次
  delta(t) {
    if (!this.live) { const m = $(".md", this.el); m.classList.add("live"); m.textContent = ""; this.live = m.appendChild(document.createTextNode("")); }
    this.live.appendData(t);
  }
  final(p) {
    this.cites = p.citations || [];
    const m = $(".md", this.el); m.classList.remove("caret", "live"); m.innerHTML = answerHtml(p.answer, this.cites); this.live = null;
    const redBadge = p.status === "refused" && RED_LINE_BADGE[p.red_line];
    $(".status", this.el).innerHTML = redBadge ? tag(redBadge) : REPLY[p.status] ? tag(REPLY[p.status]) : "";
    const x = $(".extra", this.el); x.innerHTML = "";
    if (this.cites.length) x.innerHTML = '<div class="cites">' + this.cites.map((c, i) => `<button type="button" data-doc="${esc(c.doc_name)}" data-sec="${esc(c.chunk_id)}"><span class="cite">${i + 1}</span><span class="n">${esc(c.doc_name)} · ${esc(c.section_title)}</span><span class="mono">${place(c)}</span></button>`).join("") + "</div>";
    if (p.draft) x.append(ticketCard(p.draft));
    else if (p.escalation_message) x.innerHTML += `<button type="button" class="btn" data-q="${esc(p.escalation_message)}">${icon("ticket")}转人工</button>`;
  }
  fail(msg, retry) {
    const m = $(".md", this.el); m.classList.remove("caret", "live"); this.live = null;
    m.innerHTML = `<span class="err">${esc(msg)}<button type="button" class="link">重试</button></span>`; $("button", m).onclick = retry;
    if (!this.steps.length) $(".trace", this.el).remove();
  }
}

/* ---------- 工单卡片 ---------- */
function ticketCard(d) {
  const el = $("#tpl-ticket").content.firstElementChild.cloneNode(true); el.dataset.draft = d.draft_id;
  $("[data-id]", el).textContent = d.draft_id;
  const f = (k) => $(`[data-f=${k}]`, el);
  f("category").innerHTML = CATS.map((c) => `<option>${c}</option>`).join("");
  for (const k of ["title", "category", "description"]) f(k).value = d[k];
  let pri = d.priority; const team = () => ($("[data-team]", el).textContent = f("category").value === d.category ? d.assignee_team : TEAMS[f("category").value]);
  const paint = () => $$("[data-pri] button", el).forEach((b) => { b.classList.toggle("on", b.dataset.v === pri); b.setAttribute("aria-pressed", b.dataset.v === pri); });
  $$("[data-pri] button", el).forEach((b) => (b.onclick = () => { pri = b.dataset.v; paint(); })); f("category").onchange = team; paint(); team();
  const cands = d.context_candidates || [];
  if (cands.length) {
    const box = document.createElement("div"); box.className = "ctx";
    box.innerHTML = '<div class="ctx-h"><b>附带原对话</b><span class="dim">勾选的内容会在确认时原样保存给受理团队，之后会话里的新消息不会包含在内</span><span class="mono dim ctx-n"></span></div><div class="ctx-l"></div>';
    $(".ctx-l", box).innerHTML = cands.map((m) => `<label class="ctx-i"><input type="checkbox" data-ctx="${m.id}"${m.selected ? " checked" : ""} /><span class="ctx-r">${m.role === "user" ? "提问" : "回答"}</span><span class="ctx-t">${esc(m.content)}</span></label>`).join("");
    const count = () => ($(".ctx-n", box).textContent = `共 ${cands.length} 条，将共享 ${$$("[data-ctx]:checked", box).length} 条`);
    box.onchange = count; count();
    $(".tk-b", el).append(box); el._ctx = () => $$("[data-ctx]:checked", box).map((x) => Number(x.dataset.ctx));
  }
  const busy = (b) => $$(".tk-f button", el).forEach((x) => (x.disabled = b));
  $("[data-ok]", el).onclick = async () => {
    if (!f("title").value.trim()) { f("title").focus(); return toast("请填写标题"); }
    busy(true);
    try {
      const r = await api("/api/tickets/confirm", { json: { draft_id: d.draft_id, actor: who(), title: f("title").value, category: f("category").value, priority: pri, description: f("description").value, ...(el._ctx ? { context_message_ids: el._ctx() } : {}) } });
      settle(d.draft_id, "confirmed", r.ticket.id, r.webhook); counts();
    } catch (e) { busy(false); toast(e.message); }
  };
  $("[data-cancel]", el).onclick = async () => {
    busy(true);
    try { await api(`/api/tickets/drafts/${d.draft_id}/cancel`, { json: { actor: who() } }); settle(d.draft_id, "cancelled"); } catch (e) { busy(false); toast(e.message); }
  };
  if (d.game_meta || (d.missing_fields && d.missing_fields.length)) {
    const meta = d.game_meta || {}, miss = d.missing_fields || [];
    const fields = [["uid", "UID"], ["server", "区服"], ["device", "机型"], ["order_id", "支付订单号"]];
    const box = document.createElement("div"); box.className = "gmeta" + (miss.length ? " warn" : "");
    box.innerHTML = `<div class="gmeta-h"><b>游戏信息</b>${miss.length ? `<span class="tag c-amber">缺少 ${miss.length} 项</span>` : '<span class="tag c-green">信息齐全</span>'}</div>`
      + `<div class="gmeta-f">${fields.map(([k, l]) => `<span class="${meta[k] ? "" : "miss"}"><small>${l}</small><b>${esc(meta[k] || "未提供")}</b></span>`).join("")}</div>`
      + (miss.length ? `<p class="gmeta-w">确认提交前请补充：<b>${esc(miss.join("、"))}</b>。可以直接写进上方描述，系统不会替你编造 UID 或订单号。</p>` : "");
    $(".tk-b", el).prepend(box);
  }
  setState(el, d.status, d.ticket_id); return el;
}
function setState(el, st, id, hook) {
  $("[data-state]", el).innerHTML = tag({ pending: ["等待确认", "amber"], confirmed: ["已提交", "green"], cancelled: ["已取消", "dim"] }[st]);
  if (st === "pending") return;
  el.classList.add("done"); $(".tk-h b", el).textContent = st === "confirmed" ? "工单已创建" : "工单草稿"; $(".res", el)?.remove();
  if (st === "confirmed") el.insertAdjacentHTML("beforeend", `<div class="res"><span>编号 <b class="mono" style="color:var(--ink)">${esc(id)}</b></span>${hook ? tag(HOOK[hook.webhook_status]) + (hook.reason ? `<span class="dim">${esc(hook.reason)}</span>` : "") : ""}</div>`);
}
// 同一张草稿可能在多轮里出现，状态要一起更新
const settle = (id, st, tid, hook) => $$(".tk").filter((e) => e.dataset.draft === id).forEach((e) => setState(e, st, tid, hook));

/* ---------- 对话 ---------- */
const S = { id: null, busy: false, token: 0 };
const who = () => (ME ? undefined : $("#requester").value.trim() || "员工"); // 登录后由服务端决定提交人
const stream = $("#stream"), scroller = $("#scroll");
const near = () => scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 90;
const bottom = () => (scroller.scrollTop = scroller.scrollHeight);
function welcome() {
  const wt = PROFILE.welcome_title || "今天要处理什么？";
  const wp = PROFILE.welcome_text || "回答只依据公司制度原文，并标明出处。没有依据时会直接告诉您。";
  stream.innerHTML = `<div class="welcome"><h2>${esc(wt)}</h2><p>${esc(wp)}</p><div class="starters">${STARTERS.map(([k, q]) => `<button type="button" data-q="${esc(q)}"><small>${k}</small><b>${esc(q)}</b>${icon("chev")}</button>`).join("")}</div></div>`;
  $("#chat-title").textContent = "新会话"; $("#chat-meta").textContent = "";
}
const addUser = (t) => { const d = document.createElement("div"); d.className = "u"; d.innerHTML = "<div>" + esc(t) + "</div>"; stream.append(d); };

async function send(q) {
  q = q.trim(); if (!q || S.busy) return;
  S.busy = true; $("#send").disabled = true; const token = ++S.token;
  $(".welcome")?.remove(); addUser(q); const r = new Reply(); stream.append(r.el); bottom();
  const live = () => token === S.token;
  try {
    if (!S.id) { S.id = (await api("/api/sessions", { json: {} })).id; $("#chat-title").textContent = q.slice(0, 30); }
    const res = await fetch("/api/chat/stream", { method: "POST", headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf() }, body: JSON.stringify({ message: q, requester: who(), session_id: S.id }) });
    if (res.status === 401) expired();
    if (!res.ok) throw new Error(res.status === 401 ? "登录已失效，请重新登录" : res.status === 404 ? "这个会话已被删除，请新建会话" : "请求没有成功，请重试");
    const reader = res.body.getReader(), dec = new TextDecoder(); let buf = "", finished = false;
    for (;;) {
      const { value, done } = await reader.read(); if (done) break;
      buf += dec.decode(value, { stream: true }); let k;
      while ((k = buf.indexOf("\n\n")) >= 0) {
        const block = buf.slice(0, k); buf = buf.slice(k + 2);
        const ev = block.match(/^event: (.*)$/m)?.[1], data = JSON.parse(block.match(/^data: (.*)$/m)?.[1] || "{}");
        const stick = near();
        if (ev === "trace") r.trace(data); else if (ev === "delta") r.delta(data.text); else if (ev === "final") { r.final(data); finished = true; } else if (ev === "error") throw new Error(data.message);
        if (live() && stick) bottom();
      }
    }
    if (!finished) throw new Error("回答中断了，请重试");
  } catch (e) {
    r.fail(e instanceof TypeError ? "连接不上服务，请确认程序还在运行" : e.message, () => { r.el.previousElementSibling?.remove(); r.el.remove(); send(q); });
  }
  S.busy = false; $("#send").disabled = false; loadSessions();
}
async function loadSessions() {
  if (!can("employee", "agent", "admin")) return;
  const { sessions } = await api("/api/sessions").catch(() => ({ sessions: [] }));
  $("#sessions").innerHTML = sessions.map((s) => `<div class="sess ${s.id === S.id ? "on" : ""}"><button type="button" data-open="${s.id}" title="${esc(s.title)}">${esc(s.title)}</button><button type="button" class="del" data-del="${s.id}" aria-label="删除会话">${icon("trash")}</button></div>`).join("") || '<div class="empty-s">还没有会话</div>';
  const cur = sessions.find((s) => s.id === S.id);
  if (cur) { $("#chat-title").textContent = cur.title; $("#chat-meta").textContent = cur.message_count / 2 + " 轮"; }
}
async function openSession(id) {
  if (S.busy) return toast("请等当前回答结束");
  try {
    const s = await api("/api/sessions/" + id); S.id = id; S.token++; stream.innerHTML = "";
    if (!s.messages.length) welcome();
    for (const m of s.messages) { if (m.role === "user") addUser(m.content); else { const r = new Reply(); m.payload.trace.forEach((t) => r.trace(t)); r.final(m.payload); stream.append(r.el); } }
    show("chat"); loadSessions(); bottom();
  } catch (e) { toast(e.message); }
}
function newSession() { if (S.busy) return toast("请等当前回答结束"); S.id = null; S.token++; welcome(); closeDoc(); show("chat"); loadSessions(); $("#input").focus(); }

/* ---------- 原文抽屉 ---------- */
let opener = null;
async function openDoc(name, sec, from) {
  let d; try { d = await api("/api/kb/doc/" + encodeURIComponent(name)); } catch (e) { return toast(e.message.includes("不存在") ? "这份文档已被删除" : e.message); }
  opener = from || null; $("#d-title").textContent = d.title; $("#d-meta").textContent = `${d.doc_name} · ${d.line_count} 行`;
  const plain = d.type !== "md";
  $("#d-body").innerHTML = d.sections.map((s) => {
    const hl = sec && s.section_id === sec;
    const h = s.heading ? `<h3 class="l${s.heading_level}">${inline(s.heading)}</h3>` : "";
    return `<div class="sec ${hl ? "hl" : ""}">${hl ? `<div class="ln mono"><span>引用位置</span><span>${place(s)}</span></div>` : ""}<div class="md ${plain ? "plain" : ""}">${h}${plain ? esc(s.content) : md(s.content)}</div></div>`;
  }).join("");
  $("#app").classList.add("open"); $("#drawer").inert = false;
  $$(".cite").forEach((c) => c.classList.toggle("on", !!sec && (c.dataset.sec || c.parentElement.dataset.sec) === sec));
  const hl = $(".hl", $("#d-body")), body = $("#d-body");
  body.scrollTop = 0; if (hl) body.scrollTo({ top: Math.max(0, hl.offsetTop - body.offsetTop - 70), behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
}
function closeDoc() { $("#app").classList.remove("open"); $("#drawer").inert = true; $$(".cite.on").forEach((c) => c.classList.remove("on")); if (opener?.isConnected) opener.focus({ preventScroll: true }); opener = null; }

/* ---------- 工单中心 ---------- */
const opts = (all, list) => `<option value="">${all}</option>` + list.map(([v, t]) => `<option value="${v}">${t}</option>`).join("");
$("#f-status").innerHTML = opts("全部状态", Object.entries(TSTATUS).map(([k, v]) => [k, v[0]])); $("#f-cat").innerHTML = opts("全部分类", CATS.map((c) => [c, c])); $("#f-pri").innerHTML = opts("全部优先级", ["P1", "P2", "P3"].map((p) => [p, p])); $("#f-audit").innerHTML = opts("全部操作", Object.entries(ACTIONS));
async function loadTickets() {
  try {
    const { tickets: all } = await api("/api/tickets"); const [s, c, p] = ["#f-status", "#f-cat", "#f-pri"].map((x) => $(x).value);
    const rows = all.filter((t) => (!s || t.status === s) && (!c || t.category === c) && (!p || t.priority === p));
    const overdue = all.filter((t) => t.overdue).length;
    $("#tickets-meta").textContent = `${rows.length} / ${all.length}`; $("#n-tickets").textContent = all.length || "";
    $("#ticket-stats").innerHTML = Object.entries(TSTATUS).map(([k, v]) => `<div><b>${all.filter((t) => t.status === k).length}</b><span>${v[0]}</span></div>`).join("")
      + `<div class="${overdue ? "warn" : ""}" title="超过首次响应时限仍未回复"><b>${overdue}</b><span>响应超时</span></div>`;
    $("#ticket-table").innerHTML = rows.length ? `<table class="t"><thead><tr><th>编号</th><th>标题</th><th>优先级</th><th>受理团队</th><th>提交人</th><th>状态</th><th class="num">回复</th><th>创建时间</th><th></th></tr></thead><tbody>${rows.map((t) => `<tr><td class="mono nw">${esc(t.id)}</td><td class="main">${esc(t.title)}<details><summary>描述</summary><pre>${esc(t.description)}</pre></details></td><td><span class="badge ${t.priority}">${t.priority}</span></td><td class="nw">${esc(t.assignee_team)}</td><td>${esc(t.requester)}</td><td class="nw">${tag(TSTATUS[t.status])}${t.overdue ? ' <span class="tag c-rose" title="超过首次响应时限仍未回复">超时</span>' : ""}</td><td class="num mono">${t.reply_count || ""}${t.internal_count ? `<small class="int-n" title="其中内部备注">+${t.internal_count}</small>` : ""}</td><td class="mono nw dim">${time(t.created_at)}</td><td class="act"><button type="button" class="btn sm" data-tk="${esc(t.id)}">${icon("reply")}详情</button>${NEXT[t.status].length && (can("admin") || (ME && ME.role === "agent" && t.assignee_team.split(" / ").includes(ME.department))) ? `<select data-move="${esc(t.id)}" aria-label="变更状态"><option value="">变更状态</option>${NEXT[t.status].map((n) => `<option value="${n}">${TSTATUS[n][0]}</option>`).join("")}</select>` : ""}</td></tr>`).join("")}</tbody></table>` : `<div class="nil">${all.length ? "没有符合条件的工单" : "还没有工单。在智能工作台确认草稿后，工单会出现在这里。"}</div>`;
  } catch (e) { toast(e.message); }
}

function gameMetaBlock(t) {
  const meta = t.game_meta || {}, miss = t.missing_fields || [];
  if (!Object.values(meta).some(Boolean) && !miss.length && t.game_meta === undefined) return "";
  if (t.game_meta === undefined && t.missing_fields === undefined) return "";
  const fields = [["uid", "UID"], ["server", "区服"], ["device", "机型"], ["order_id", "支付订单号"]];
  return `<div class="gmeta tk-gmeta${miss.length ? " warn" : ""}"><div class="gmeta-h"><b>游戏信息</b>${miss.length ? `<span class="tag c-amber">缺少 ${miss.length} 项</span>` : '<span class="tag c-green">信息齐全</span>'}</div>`
    + `<div class="gmeta-f">${fields.map(([k, l]) => `<span class="${meta[k] ? "" : "miss"}"><small>${l}</small><b>${esc(meta[k] || "未提供")}</b></span>`).join("")}</div>`
    + (miss.length ? `<p class="gmeta-w">待补充：<b>${esc(miss.join("、"))}</b></p>` : "") + "</div>";
}

/* ---------- 工单详情（站内回复闭环） ---------- */
let TK = null;
const ROLE_NAME = { employee: "提交人", agent: "处理人", admin: "管理员", auditor: "审计员" };
function slaText(t) {
  if (!t.sla_due_at) return '<span class="dim">旧工单无时限</span>';
  if (t.first_reply_at) return `<span class="c-green">已响应 ${time(t.first_reply_at)}</span>`;
  if (t.status === "resolved" || t.status === "closed") return `<span class="c-green">已结束</span>`;
  return t.overdue
    ? `<span class="c-rose">已超时 · 应于 ${time(t.sla_due_at)} 前首次响应</span>`
    : `<span class="dim">应于 ${time(t.sla_due_at)} 前首次响应</span>`;
}
function renderThread(d) {
  const box = $("#tk-thread");
  box.innerHTML = d.replies.length ? d.replies.map((r) => {
    const who = ROLE_NAME[r.author_role] || r.author_role || "系统";
    const me = (ME && r.author_id === ME.id) || (!ME && r.author_role === "admin");
    return `<div class="rp${r.internal ? " int" : ""}${me ? " me" : ""}">
      <div class="rp-h"><b>${esc(r.author_name || who)}</b><span class="tag c-${r.author_role === "employee" ? "cyan" : r.internal ? "amber" : "green"}">${who}</span>${r.internal ? '<span class="tag c-amber">仅内部可见</span>' : ""}<span class="mono dim">${time(r.created_at)}</span></div>
      <div class="rp-b">${md(r.body)}</div></div>`;
  }).join("") : `<div class="nil">还没有回复。${d.can_reply ? "在下面写下第一条。" : ""}</div>`;
  $("#tk-form").hidden = !d.can_reply;
  $("#tk-int-box").hidden = !d.can_internal;
  $("#tk-note").textContent = d.is_team ? "发送后立即出现在提交人的工单进度里" : "发送后由受理团队跟进，回复会显示在这里";
  $("#tk-text").placeholder = d.is_team ? "回复提交人，说明处理进展或结论…" : "补充说明，或反馈问题是否已解决…";
}
function renderTicket(d) {
  TK = d; const t = d.ticket;
  $("#tk-h").textContent = t.title; $("#tk-id").textContent = t.id;
  $("#tk-state").innerHTML = tag(TSTATUS[t.status]) + (t.overdue ? ' <span class="tag c-rose">超时</span>' : "");
  $("#tk-meta").innerHTML = [
    ["提交人", esc(t.requester)], ["受理团队", esc(t.assignee_team)],
    ["优先级", `<span class="badge ${t.priority}">${t.priority}</span>`],
    ["创建时间", `<span class="mono">${time(t.created_at)}</span>`],
    ["回复", `<span class="mono">${d.replies.length}</span> 条`], ["首次响应", slaText(t)],
  ].map(([k, v]) => `<div><span>${k}</span><b>${v}</b></div>`).join("");
  const statusOk = can("admin") || (ME && ME.role === "agent" && t.assignee_team.split(" / ").includes(ME.department));
  $("#tk-main").innerHTML = gameMetaBlock(t) + `<div class="tk-desc"><span class="dim">工单描述</span><pre>${esc(t.description)}</pre></div>
    <div class="tk-ops"><button type="button" class="btn sm" data-conv="${esc(t.id)}">${icon("kb")}查看共享的原对话</button>
    ${statusOk && NEXT[t.status].length ? `<select data-move="${esc(t.id)}" aria-label="变更状态"><option value="">变更状态</option>${NEXT[t.status].map((n) => `<option value="${n}">${TSTATUS[n][0]}</option>`).join("")}</select>` : ""}</div>`;
  renderThread(d);
}
async function refreshTicket(tid) {
  try { renderTicket(await api("/api/tickets/" + encodeURIComponent(tid) + "/replies")); }
  catch (e) { toast(e.message); }
}
async function openTicket(tid) {
  const dlgEl = $("#tk-dlg");
  TK = null; $("#tk-id").textContent = tid; $("#tk-h").textContent = "工单详情"; $("#tk-state").innerHTML = "";
  $("#tk-meta").innerHTML = ""; $("#tk-main").innerHTML = ""; $("#tk-thread").innerHTML = '<div class="nil">正在读取…</div>'; $("#tk-form").hidden = true;
  if (!dlgEl.open) dlgEl.showModal();
  await refreshTicket(tid);
}
$("#tk-close").onclick = () => $("#tk-dlg").close();
$("#tk-form").onsubmit = async (e) => {
  e.preventDefault();
  if (!TK) return;
  const text = $("#tk-text").value.trim(); if (!text) return $("#tk-text").focus();
  const btn = $("#tk-send"); btn.disabled = true;
  try {
    const r = await api("/api/tickets/" + encodeURIComponent(TK.ticket.id) + "/replies", { json: { body: text, internal: $("#tk-int").checked } });
    $("#tk-text").value = ""; $("#tk-int").checked = false;
    renderTicket(r);
    toast(r.reopened ? "已回复，工单自动重开为处理中" : "回复已发送");
    if ($("#ticket-table").children.length) loadTickets();
  } catch (x) { toast(x.message); } finally { btn.disabled = false; }
};

async function openConversation(tid) {
  // 只读查看工单确认时冻结的原对话快照：只渲染文字，不读取会话本身，也不会切换或改动当前聊天会话
  const body = $("#conv-body"); $("#conv-meta").textContent = tid || ""; $("#conv-note").textContent = "";
  body.innerHTML = '<div class="nil">正在读取…</div>'; $("#conv-dlg").showModal();
  try {
    const c = await api("/api/tickets/" + encodeURIComponent(tid) + "/context");
    $("#conv-meta").textContent = `${tid} · ${c.title} · 共享 ${c.messages.length} / ${c.total_count} 条`;
    if (c.omitted_count > 0) $("#conv-note").textContent = `另有 ${c.omitted_count} 条对话未共享给服务台`;
    body.innerHTML = c.messages.map((m) => m.role === "user"
      ? '<div class="u"><div>' + esc(m.content) + "</div></div>"
      : '<div class="conv-a"><div class="md">' + md(m.content) + "</div></div>").join("")
      || '<div class="nil">提交人未附带原对话，仅提交了工单描述</div>';
  } catch (e) { body.innerHTML = '<div class="nil">' + esc(e.message) + "</div>"; }
}
$("#conv-close").onclick = () => $("#conv-dlg").close();

/* ---------- 知识库 ---------- */
async function loadKb() {
  loadGaps();
  try {
    const d = await api("/api/kb/docs"); $("#kb-meta").textContent = `${d.docs.length} 份文档 · ${d.total_sections} 个章节`; $("#n-docs").textContent = d.docs.length; $("#max-mb").textContent = d.max_upload_mb;
    $("#kb-table").innerHTML = `<table class="t"><thead><tr><th>文档</th><th>格式</th><th>来源</th><th class="num">章节</th><th class="num">字数</th><th class="num">大小</th><th>更新时间</th><th></th></tr></thead><tbody>${d.docs.map((x) => `<tr><td class="main">${esc(x.doc_name)}</td><td><span class="badge">${x.type.toUpperCase()}</span></td><td>${tag(x.source === "builtin" ? ["内置", "dim"] : ["已上传", "cyan"])}</td><td class="num mono">${x.section_count}</td><td class="num mono">${x.char_count.toLocaleString()}</td><td class="num mono nw">${size(x.size_bytes)}</td><td class="mono nw dim">${time(x.updated_at)}</td><td class="act"><button type="button" data-doc="${esc(x.doc_name)}">预览</button>${x.deletable ? `<button type="button" class="rm" data-rm="${esc(x.doc_name)}">删除</button>` : ""}</td></tr>`).join("")}</tbody></table>`;
    for (const [n, m] of Object.entries(d.errors)) toast(n + "：" + m);
  } catch (e) { toast(e.message); }
}
/* ---------- 知识缺口（知识运营） ---------- */
let GAP = null, GAP_DAYS = 30;
function gapBars(series) {
  const max = Math.max(1, ...series.map((s) => s.count));
  return series.map((s) => `<i style="height:${Math.max(8, Math.round((s.count / max) * 100))}%" class="${s.count ? "" : "z"}" title="${s.date}：${s.count} 条"></i>`).join("");
}
function templateFor(c) {
  return [
    `# ${c.topic}（待补充）`, "",
    `> 由 OpsDesk-Bot 知识缺口报告生成：最近 ${GAP.window_days} 天有 ${c.count} 次提问没能答上来。`,
    "> 填完后按「知识库管理」上传，立即参与检索。", "",
    "## 适用范围", "", "（适用人群、生效日期、与现有制度的关系）", "",
    "## 规定", "", "（先给一句话结论，再补条件、金额、时限、审批人；回答会直接引用这里的原文）", "",
    "## 常见问法", "", ...c.samples.map((q) => `- ${q}`), "",
    "## 办理流程", "", "1. ", "",
  ].join("\n");
}
function saveFile(name, text) {
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([text], { type: "text/markdown;charset=utf-8" }));
  a.download = name; a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1500);
}
function renderGaps(d) {
  GAP = d;
  const box = $("#gaps");
  const win = `<select id="gap-days" aria-label="统计窗口">${[7, 30, 90].map((n) => `<option value="${n}"${n === d.window_days ? " selected" : ""}>近 ${n} 天</option>`).join("")}</select>`;
  const head = `<div class="gaps-h"><div><b>知识缺口</b><span class="dim">最近 ${d.window_days} 天 ${d.total} 次提问没能答上来 · ${d.unique_questions} 种问法</span></div>
    <div class="right">${win}</div></div>
    <div class="gaps-trend"><span class="dim">近 ${d.series.length} 天拒答趋势</span><div class="gap-bars">${gapBars(d.series)}</div></div>`;
  box.innerHTML = head + (d.clusters.length
    ? `<div class="gaps-l">${d.clusters.map((c, i) => `<div class="gap">
        <div class="gap-h2"><b>${esc(c.topic)}</b><span class="mono n">${c.count} 次</span>${c.variants > 1 ? `<span class="dim">${c.variants} 种问法</span>` : ""}<span class="mono dim">最后 ${time(c.last_seen)}</span></div>
        <p class="gap-s">${c.samples.map((q) => esc(q)).join("<br>")}</p>
        <div class="gap-m">${c.closest
          ? `<span class="dim">最接近的现有章节：${esc(c.closest.doc_name)} · ${esc(c.closest.section_title)}</span><span class="mono ${c.closest.confidence >= c.closest.threshold ? "c-amber" : "c-rose"}">置信度 ${c.closest.confidence.toFixed(3)} / 阈值 ${c.closest.threshold}</span>`
          : '<span class="dim">没有可用的相近章节</span>'}
          <button type="button" class="btn sm" data-gap="${i}">${icon("file")}生成文档模板</button></div>
      </div>`).join("")}</div><p class="gaps-n">${esc(d.advice)}这是历史记录，补完文档后旧的拒答不会自动清零。</p>`
    : `<div class="nil">这段时间没有被拒答的问题，知识库覆盖得不错。</div>`);
  const sel = $("#gap-days"); if (sel) sel.onchange = () => { GAP_DAYS = +sel.value; loadGaps(); };
  box.querySelectorAll("[data-gap]").forEach((b) => (b.onclick = () => {
    const c = GAP.clusters[+b.dataset.gap];
    if (c) { saveFile(`知识缺口-${c.topic}.md`, templateFor(c)); toast("已下载模板，填完上传即可参与检索"); }
  }));
}
async function loadGaps() {
  const box = $("#gaps"); if (!box) return;
  box.innerHTML = '<div class="gaps-h"><b>知识缺口</b><span class="dim">正在统计…</span></div>';
  try { renderGaps(await api(`/api/kb/gaps?days=${GAP_DAYS}&limit=6`)); }
  catch { box.innerHTML = ""; }
}

function upload(file, overwrite = false) {
  const row = document.createElement("div"); row.className = "upl"; row.innerHTML = `<span>${esc(file.name)}</span><span class="mono">0%</span><i></i>`; $("#uploads").prepend(row);
  const [, label, bar] = row.children, fail = (t) => { row.classList.add("bad"); label.textContent = t; };
  const max = +$("#max-mb").textContent; if (file.size > max * 1048576) return fail(`超过 ${max} MB 上限`);
  const fd = new FormData(); fd.append("file", file); fd.append("overwrite", overwrite);
  const x = new XMLHttpRequest(); x.open("POST", "/api/kb/upload"); x.setRequestHeader("X-CSRF-Token", csrf());
  x.upload.onprogress = (e) => { const p = Math.round((e.loaded / e.total) * 90); bar.style.width = p + "%"; label.textContent = p >= 90 ? "正在建立索引" : p + "%"; };
  x.onerror = () => fail("上传中断，请重试");
  x.onload = () => {
    let d = {}; try { d = JSON.parse(x.responseText); } catch {}
    if (x.status === 401) expired();
    if (x.status === 201) { bar.style.width = "100%"; row.classList.add("ok"); label.textContent = `已入库，${d.doc.section_count} 个章节`; loadKb(); health(); setTimeout(() => row.remove(), 6000); }
    else if (x.status === 409 && /已存在/.test(d.detail) && !overwrite && confirm(`${file.name} 已存在，要用新文件覆盖吗？`)) { row.remove(); upload(file, true); }
    else if (/扫描件/.test(d.detail)) {
      fail("没有识别到文字");
      row.insertAdjacentHTML("beforeend", "<p>这份 PDF 很可能是扫描件或图片，里面没有可提取的文字。请先用带「文字识别（OCR）」功能的软件转换一遍，再重新上传。</p>");
    }
    else fail(d.detail || "上传失败");
  };
  x.send(fd);
}

/* ---------- 评测与审计 ---------- */
function bars(m) {
  const safe = m.tickets_written_without_confirmation === 0;
  const rows = [["有据作答", m.answerable_passed, m.answerable_total], ["超范围拒答", m.refusal_passed, m.refusal_total], ["工单字段抽取", m.ticket_passed, m.ticket_total], ["未确认不落库", safe ? 1 : 0, 1]];
  return `<svg viewBox="0 0 560 146" role="img" aria-label="分项通过率">${rows.map(([n, a, b], i) => { const y = 10 + i * 36, w = b ? (a / b) * 330 : 0, c = a === b ? "#10B981" : "#F59E0B"; return `<text class="zh" x="0" y="${y + 12}" font-size="13" fill="#C6CCD8">${n}</text><rect x="112" y="${y + 3}" width="330" height="10" fill="rgba(255,255,255,.07)"/><rect x="112" y="${y + 3}" width="${w}" height="10" fill="${c}"/><text x="560" y="${y + 13}" font-size="13" text-anchor="end" fill="#EEF1F6">${i === 3 ? "误写 " + m.tickets_written_without_confirmation : a + " / " + b}</text>`; }).join("")}</svg>`;
}
function ring(a, b) {
  const p = b ? a / b : 0, C = 2 * Math.PI * 52, c = p === 1 ? "#10B981" : "#F59E0B";
  return `<svg viewBox="0 0 128 128" role="img" aria-label="总体通过率 ${Math.round(p * 100)}%"><circle cx="64" cy="64" r="52" fill="none" stroke="rgba(255,255,255,.08)" stroke-width="8"/><circle cx="64" cy="64" r="52" fill="none" stroke="${c}" stroke-width="8" stroke-dasharray="${p * C} ${C}" transform="rotate(-90 64 64)"/><text x="64" y="70" text-anchor="middle" font-size="24" font-weight="600" fill="#EEF1F6">${+(p * 100).toFixed(1)}%</text><text x="64" y="88" text-anchor="middle" font-size="11" fill="#8A93A5">${a} / ${b}</text></svg>`;
}
function renderEval(d) {
  if (!d.available) { $("#eval-body").innerHTML = '<div class="panel nil">还没有评测结果，点击右上角运行。</div>'; return; }
  const m = d.metrics, l = d.cases.map((c) => c.latency_ms).sort((a, b) => a - b), q = (p) => l[Math.min(l.length - 1, Math.ceil(p * l.length) - 1)].toFixed(2);
  $("#eval-meta").textContent = time(d.generated_at) + " 运行";
  const h = d.holdout, hm = h?.metrics, bad = h ? h.cases.filter((c) => !c.passed) : [], mainBad = d.cases.filter((c) => !c.passed);
  const failList = (cs) => "<ul>" + cs.map((c) => `<li>${esc(c.question)} <span class="dim">${esc(c.failures[0])}</span></li>`).join("") + "</ul>";
  $("#eval-body").innerHTML = `<div class="ev"><div class="ring"><h2>主评测通过率</h2>${ring(m.overall_passed, d.total_cases)}<p>规则调试时使用过这 ${d.total_cases} 题</p></div><div><h2>分项结果</h2>${bars(m)}</div><div><h2>响应耗时</h2><div class="lat">${[["平均", m.avg_latency_ms.toFixed(2)], ["P50", q(0.5)], ["P95", q(0.95)], ["最慢", q(1)]].map(([k, v]) => `<div><span>${k}</span><b>${v} <small>ms</small></b></div>`).join("")}</div></div></div>` +
    (mainBad.length ? `<div class="fails">${failList(mainBad)}</div>` : "") +
    (h ? `<div class="hold"><div><b>保留测试</b><span class="big">${hm.overall_passed} / ${h.total_cases}</span></div><div>题目未参与调参，更接近真实表现。作答 ${hm.answerable_passed}/${hm.answerable_total}，拒答 ${hm.refusal_passed}/${hm.refusal_total}，工单 ${hm.ticket_passed}/${hm.ticket_total}</div>${bad.length ? '<div class="btns"><button type="button" class="link" id="show-fails">查看未通过的 ' + bad.length + " 题</button></div>" : ""}</div><div class="fails" id="fails" hidden>${failList(bad)}</div>` : "");
  const b = $("#show-fails"); if (b) b.onclick = () => { const f = $("#fails"); f.hidden = !f.hidden; b.textContent = f.hidden ? `查看未通过的 ${bad.length} 题` : "收起"; };
}
const loadEval = () => api("/api/eval-report").then(renderEval).catch((e) => toast(e.message));
function auditSummary(l) {
  const d = l.detail;
  if (l.action === "kb_query" || l.action === "kb_refusal") return esc(d.resolved_query || d.question) + ` <span class="mono dim">${(d.confidence ?? 0).toFixed(3)}</span>`;
  if (l.action === "webhook_delivery" || l.action === "webhook_test") return esc((l.target_id || "测试") + (d.reason ? "，" + d.reason : ""));
  if (l.action === "ticket_status_updated") return `${esc(l.target_id)} ${TSTATUS[d.from]?.[0]} → ${TSTATUS[d.to]?.[0]}`;
  if (l.action === "login_success" || l.action === "logout") return `<span class="mono">${esc(d.username)}</span>` + (d.client_ip ? ` <span class="dim">来自 ${esc(d.client_ip)}</span>` : "");
  if (l.action === "login_failed") return `<span class="mono">${esc(d.username)}</span> ${LOGIN_FAIL[d.reason] || esc(d.reason)} <span class="dim">来自 ${esc(d.client_ip)}</span>`;
  if (l.action === "identity_override_attempt") return `试图以「${esc(d.attempted)}」的身份操作，已忽略`;
  if (l.action === "role_changed") return `<span class="mono">${esc(d.username)}</span> ${ROLES[d.before.role][0]} → ${ROLES[d.after.role][0]}`;
  if (/^user_|^password_/.test(l.action)) return `<span class="mono">${esc(d.username || l.actor)}</span>` + (d.method === "admin_reset" ? " 由管理员重置" : "");
  if (l.action === "ticket_context_viewed") return `${esc(l.target_id)} 显示 ${esc(d.shown)} 条，未共享 ${esc(d.omitted)} 条`;
  if (l.action === "ticket_replied") return `${esc(l.target_id)} ${d.internal ? "内部备注" : "回复"} ${esc(d.chars)} 字：${esc(d.preview)}`;
  if (l.action === "ticket_reopened") return `${esc(l.target_id)} ${TSTATUS[d.from]?.[0] || d.from} → ${TSTATUS[d.to]?.[0] || d.to}（${esc(d.reason || "")}）`;
  if (l.action === "eval_run") return '主评测 ${esc(d.main_passed)} / ${esc(d.main_total)}，保留测试 ${esc(d.holdout_passed)} / ${esc(d.holdout_total)}';
  if (l.action === "session_deleted") return esc(d.before?.title || l.target_id);
  if (l.action === "settings_updated") return `大模型${d.llm_active ? "启用" : "未启用"}，通知${d.webhook_enabled ? "启用" : "未启用"}`;
  return esc(d.title || d.question || l.target_id || "");
}
async function loadChain() {
  const e = $("#audit-chain");
  try {
    const v = await api("/api/audit/verify"); e.innerHTML = tag(v.ok ? ["审计链校验通过", "green"] : ["审计链断裂", "rose"]);
    e.title = v.ok ? `已从头校验 ${v.total} 条记录` : `第 ${v.broken_at} 条：${v.reason}`;
    if (!v.ok) e.insertAdjacentHTML("beforeend", ` <span class="dim">${esc(e.title)}</span>`);
  } catch { e.innerHTML = tag(["审计链未能校验", "amber"]); }
}
async function loadAudit() {
  loadChain();
  try {
    const a = $("#f-audit").value, { logs } = await api("/api/audit?limit=200" + (a ? "&action=" + a : ""));
    $("#audit-meta").textContent = logs.length >= 200 ? "最近 200 条" : `${logs.length} 条`;
    $("#audit-table").innerHTML = logs.length ? `<table class="t"><thead><tr><th>时间</th><th>操作人</th><th>操作</th><th>内容</th><th>轨迹</th><th>通知</th></tr></thead><tbody>${logs.map((l) => `<tr><td class="mono nw dim">${time(l.timestamp)}</td><td class="nw">${esc(l.detail.display_name || l.actor)}${l.detail.display_name ? `<small class="mono uid">${esc(l.actor)}</small>` : ""}</td><td class="nw">${esc(ACTIONS[l.action] || l.action)}</td><td class="main">${auditSummary(l)}</td><td>${l.detail.trace ? `<details><summary>${l.detail.trace.length} 步</summary><pre>${esc(l.detail.trace.map((t) => t.title + "  " + t.summary + "  " + t.ms + " ms").join("\n"))}</pre></details>` : '<span class="dim">无</span>'}</td><td class="nw">${l.detail.webhook_status ? tag(HOOK[l.detail.webhook_status]) : '<span class="dim">无</span>'}</td></tr>`).join("")}</tbody></table>` : '<div class="nil">没有记录</div>';
  } catch (e) { toast(e.message); }
}

/* ---------- 设置 ---------- */
const dlg = $("#settings"); let hookType = "feishu", clearKey = false;
const STORAGE = { dpapi: "密钥已用 Windows 系统加密（DPAPI）保存，只有当前 Windows 用户能解开。", file_0600: "密钥保存在本机数据库，未加密，文件仅限当前系统用户读取。", plaintext: "密钥未加密保存在本机数据库，请勿在多人共用的电脑上填写。" };
const say = (t, c = "") => { const m = $("#s-msg"); m.textContent = t; m.className = c; };
const paintType = () => $$("#s-type button").forEach((b) => b.classList.toggle("on", b.dataset.v === hookType));
function fillSettings(d) {
  $("#s-storage").textContent = d.secret_unreadable ? "已保存的密钥无法解密，可能是从另一台电脑拷贝过来的，请重新填写。" : STORAGE[d.secret_storage_mode];
  $("#s-llm-on").checked = d.llm.enabled; $("#s-base").value = d.llm.base_url; $("#s-model").value = d.llm.model; $("#s-key").value = ""; $("#s-key").placeholder = d.llm.api_key_masked || (d.llm.source === "env" ? "正在使用环境变量" : "sk-");
  $("#s-clear").hidden = !d.llm.api_key_set; $("#s-hook-on").checked = d.webhook.enabled; $("#s-url").value = ""; $("#s-url").placeholder = d.webhook.url_masked || "https://"; hookType = d.webhook.type; clearKey = false; paintType();
}
async function saveSettings() {
  if (ME && !confirm("保存后对所有用户生效，并写入审计日志。确定保存吗？")) return null;
  const d = await api("/api/settings", { json: { confirm: true,
    llm: { enabled: $("#s-llm-on").checked, base_url: $("#s-base").value, model: $("#s-model").value, api_key: $("#s-key").value || (clearKey ? "" : null) },
    webhook: { enabled: $("#s-hook-on").checked, type: hookType, url: $("#s-url").value || null } } });
  fillSettings(d); health(); return d;
}
$("#open-settings").onclick = async () => { try { fillSettings(await api("/api/settings")); say(""); dlg.showModal(); } catch (e) { toast(e.message); } };
$("#s-close").onclick = () => dlg.close(); $("#settings-form").onsubmit = (e) => e.preventDefault();
$$("#s-type button").forEach((b) => (b.onclick = () => { hookType = b.dataset.v; paintType(); }));
$("#s-clear").onclick = () => { clearKey = true; $("#s-key").value = ""; $("#s-key").placeholder = "保存后清除"; };
$("#s-save").onclick = async () => { try { if (await saveSettings()) say("已保存", "c-green"); } catch (e) { say(e.message, "c-rose"); } };
$("#s-test").onclick = async (e) => {
  const b = e.currentTarget; b.disabled = true; say("正在保存并发送测试消息");
  try { if (await saveSettings()) { const r = await api("/api/settings/test-webhook", { method: "POST" }); say(HOOK[r.webhook_status][0] + (r.reason ? "：" + r.reason : ""), "c-" + HOOK[r.webhook_status][1]); } else say(""); } catch (x) { say(x.message, "c-rose"); }
  b.disabled = false;
};

/* ---------- 登录与账号 ---------- */
let leaving = false;
function showLogin(msg = "") {
  $$("dialog[open]").forEach((d) => d.close()); $("#app").inert = true; $("#login").hidden = false; $("#lg-msg").textContent = msg; $("#lg-user").focus();
}
function expired() { if (!leaving && $("#login").hidden) showLogin(ME ? "登录已失效，请重新登录" : ""); }
$("#login-form").onsubmit = async (e) => {
  e.preventDefault(); const b = $("#lg-go"); b.disabled = true; $("#lg-msg").textContent = "";
  // 登录后整页重新加载，不会留下上一个账号的内容
  try { await api("/api/auth/login", { json: { username: $("#lg-user").value, password: $("#lg-pw").value } }); leaving = true; location.reload(); }
  catch (x) { $("#lg-msg").textContent = x.message; $("#lg-pw").select(); b.disabled = false; }
};
async function logout() {
  try { await api("/api/auth/logout", { method: "POST" }); } catch (x) { if ($("#login").hidden) toast(x.message); return; }
  leaving = true; location.reload();
}
let forced = false;
function askPassword(must) {
  forced = must; const d = $("#pw-dlg"); if (d.open) return; $("#pw-form").reset(); $("#pw-user").value = ME?.username || ""; $("#pw-msg").textContent = "";
  $("#pw-title").textContent = must ? "请先设置新密码" : "修改密码"; $("#pw-note").textContent = must ? "您正在使用初始密码，修改后才能继续使用。" : "修改后，其他设备上的登录会立即失效。";
  $("[data-close]", d).hidden = must; $("#pw-out").hidden = !must; d.showModal(); $("#pw-old").focus();
}
$("#pw-dlg").addEventListener("cancel", (e) => { if (forced) e.preventDefault(); });
$("#pw-dlg").addEventListener("close", () => { if (forced && !leaving && $("#login").hidden) askPassword(true); }); // 连按 Esc 时浏览器会强制关闭
$("#pw-form").onsubmit = async (e) => {
  e.preventDefault(); if ($("#pw-new").value !== $("#pw-again").value) { $("#pw-msg").textContent = "两次输入的新密码不一致"; return; }
  try {
    await api("/api/auth/change-password", { json: { old_password: $("#pw-old").value, new_password: $("#pw-new").value } });
    if (forced) { leaving = true; location.reload(); } else { $("#pw-dlg").close(); toast("密码已修改"); }
  } catch (x) { $("#pw-msg").textContent = x.message; }
};
$$("dialog [data-close]").forEach((b) => (b.onclick = () => b.closest("dialog").close()));
$("#me-pw").onclick = () => askPassword(false); $("#me-out").onclick = $("#pw-out").onclick = logout;

/* ---------- 用户管理 ---------- */
let USERS = [], editing = null;
$("#u-role").innerHTML = Object.entries(ROLES).map(([k, v]) => `<option value="${k}">${v[0]}</option>`).join("");
$("#u-team").innerHTML = [...new Set(Object.values(TEAMS).flatMap((t) => t.split(" / ")))].map((t) => `<option>${t}</option>`).join("");
async function loadUsers() {
  try {
    USERS = (await api("/api/users")).users; $("#users-meta").textContent = `${USERS.length} 个账号`;
    $("#user-stats").innerHTML = Object.entries(ROLES).map(([k, v]) => `<div><b>${USERS.filter((u) => u.role === k && u.is_active).length}</b><span>${v[0]}</span></div>`).join("");
    $("#user-table").innerHTML = `<table class="t"><thead><tr><th>显示名</th><th>用户名</th><th>角色</th><th>部门</th><th>状态</th><th>创建时间</th><th></th></tr></thead><tbody>${USERS.map((u) => `<tr class="${u.is_active ? "" : "off"}"><td class="main">${esc(u.display_name)}${u.id === ME.id ? ' <span class="dim">（我）</span>' : ""}</td><td class="mono nw">${esc(u.username)}</td><td>${roleBadge(u.role)}</td><td>${esc(u.department) || '<span class="dim">未填写</span>'}</td><td>${tag(!u.is_active ? ["已停用", "rose"] : u.must_change_password ? ["待改初始密码", "amber"] : ["正常", "green"])}</td><td class="mono nw dim">${time(u.created_at)}</td><td class="act"><button type="button" data-u="edit" data-id="${esc(u.id)}">编辑</button>${u.id === ME.id ? "" : `<button type="button" data-u="reset" data-id="${esc(u.id)}">重置密码</button><button type="button" class="${u.is_active ? "rm" : ""}" data-u="toggle" data-id="${esc(u.id)}">${u.is_active ? "停用" : "启用"}</button>`}</td></tr>`).join("")}</tbody></table>`;
  } catch (e) { toast(e.message); }
}
function paintRole() { const r = $("#u-role").value; $("#u-dept").hidden = r === "agent"; $("#u-team").hidden = r !== "agent"; $("#u-note").textContent = ROLES[r][2]; }
$("#u-role").onchange = paintRole;
function editUser(u) {
  editing = u; $("#user-form").reset(); $("#u-msg").textContent = ""; $("#u-title").textContent = u ? "编辑用户" : "新建用户"; $("#u-save").textContent = u ? "保存" : "创建";
  $("#u-username").disabled = !!u; $("#u-pw-box").hidden = !!u;
  if (u) { $("#u-username").value = u.username; $("#u-name").value = u.display_name; $("#u-role").value = u.role; $("#u-dept").value = u.department; if (u.role === "agent") $("#u-team").value = u.department; }
  paintRole(); $("#user-dlg").showModal(); $(u ? "#u-name" : "#u-username").focus();
}
$("#new-user").onclick = () => editUser(null);
function showSecret(title, user, pw) { $("#sec-title").textContent = title; $("#sec-user").textContent = user; $("#sec-pw").textContent = pw; $("#secret-dlg").showModal(); }
const patchUser = (id, json) => api("/api/users/" + encodeURIComponent(id), { method: "PATCH", json });
$("#user-form").onsubmit = async (e) => {
  e.preventDefault(); const role = $("#u-role").value, body = { display_name: $("#u-name").value, role, department: $(role === "agent" ? "#u-team" : "#u-dept").value };
  try {
    if (editing) {
      if (role !== editing.role && !confirm(`把 ${editing.display_name} 的角色从「${ROLES[editing.role][0]}」改为「${ROLES[role][0]}」？对方需要重新登录。`)) return;
      await patchUser(editing.id, { ...body, confirm: true });
      if (editing.id === ME.id) { leaving = true; return location.reload(); }
      $("#user-dlg").close(); toast("已保存");
    } else {
      const r = await api("/api/users", { json: { ...body, username: $("#u-username").value, password: $("#u-pw").value || null } });
      $("#user-dlg").close(); if (r.initial_password) showSecret("用户已创建", r.user.username, r.initial_password); else toast("用户已创建");
    }
    loadUsers();
  } catch (x) { $("#u-msg").textContent = x.message; }
};
$("#user-table").onclick = async (e) => {
  const b = e.target.closest("[data-u]"); if (!b) return; const u = USERS.find((x) => x.id === b.dataset.id);
  try {
    if (b.dataset.u === "edit") return editUser(u);
    if (b.dataset.u === "toggle") {
      if (u.is_active && !confirm(`停用 ${u.display_name}（${u.username}）？对方会立即退出登录，已有的工单和记录会保留。`)) return;
      await patchUser(u.id, { is_active: !u.is_active, confirm: true }); toast(u.is_active ? "已停用" : "已启用");
    } else {
      if (!confirm(`重置 ${u.display_name}（${u.username}）的密码？对方会立即退出登录。`)) return;
      const pw = [...crypto.getRandomValues(new Uint8Array(12))].map((n) => "abcdefghijkmnpqrstuvwxyz23456789"[n % 32]).join("");
      await patchUser(u.id, { password: pw, confirm: true }); showSecret("密码已重置", u.username, pw);
    }
    loadUsers();
  } catch (x) { toast(x.message); }
};

/* ---------- 全局 ---------- */
function show(tab) { if ($("#tab-" + tab).classList.contains("on")) return; closeDoc(); $$("nav button").forEach((b) => b.classList.toggle("on", b.dataset.tab === tab)); $$(".tab").forEach((t) => t.classList.toggle("on", t.id === "tab-" + tab)); ({ tickets: loadTickets, kb: loadKb, eval: () => { loadEval(); loadAudit(); }, users: loadUsers })[tab]?.(); }
async function health() {
  const e = $("#engine");
  try { const h = await api("/api/health"); e.className = "engine " + (h.llm_enabled ? "llm" : "ok"); e.innerHTML = `<i></i><span>${h.llm_enabled ? "LLM 增强" : "离线混合检索"}</span><span class="mono">${h.chunks} 章节</span>`; $("#n-docs").textContent = h.docs_loaded; }
  catch { e.className = "engine bad"; e.innerHTML = "<i></i><span>服务未连接</span>"; }
}
const counts = () => api("/api/tickets").then((d) => ($("#n-tickets").textContent = d.count || "")).catch(() => {});
document.addEventListener("click", async (e) => {
  const t = e.target.closest("[data-doc],[data-q],[data-open],[data-del],[data-rm],[data-conv],[data-tk]"); if (!t) return; const d = t.dataset;
  if (d.doc) openDoc(d.doc, d.sec, t);
  else if (d.q) send(d.q);
  else if (d.open) openSession(d.open);
  else if (d.tk) openTicket(d.tk);
  else if (d.del) { if (S.busy) return toast("请等当前回答结束"); if (!confirm("删除这个会话？已提交的工单和审计日志会保留。")) return; try { await api("/api/sessions/" + d.del + "?confirm=true", { method: "DELETE" }); if (d.del === S.id) newSession(); else loadSessions(); } catch (x) { toast(x.message); } }
  else if (d.conv) openConversation(d.conv);
  else if (d.rm) { if (!confirm(`删除 ${d.rm}？删除后将不再参与检索。`)) return; try { await api("/api/kb/doc/" + encodeURIComponent(d.rm) + "?confirm=true", { method: "DELETE" }); closeDoc(); loadKb(); health(); toast("已删除"); } catch (x) { toast(x.message); } }
});
document.addEventListener("change", async (e) => {
  if (e.target.dataset.move && e.target.value) {
    const tid = e.target.dataset.move;
    try {
      await api(`/api/tickets/${tid}/status`, { method: "PATCH", json: { status: e.target.value, actor: "服务台" } });
      if ($("#tk-dlg").open && TK && TK.ticket.id === tid) await refreshTicket(tid);
    } catch (x) { toast(x.message); }
    loadTickets();
  }
});
document.addEventListener("keydown", (e) => { if (e.key === "Escape" && !dlg.open && $("#app").classList.contains("open")) closeDoc(); });
$$("nav button").forEach((b) => (b.onclick = () => show(b.dataset.tab)));
$("#new-session").onclick = newSession; $("#d-close").onclick = closeDoc;
for (const s of ["#f-status", "#f-cat", "#f-pri"]) $(s).onchange = loadTickets; $("#f-audit").onchange = loadAudit;
$("#run-eval").onclick = async (e) => { const b = e.currentTarget; b.disabled = true; b.classList.add("busy"); $("span", b).textContent = "评测中"; try { renderEval(await api("/api/eval/run", { method: "POST" })); toast("评测完成"); } catch (x) { toast(x.message); } b.disabled = false; b.classList.remove("busy"); $("span", b).textContent = "重新运行评测"; };
const input = $("#input"), grow = () => { input.style.height = "auto"; input.style.height = Math.min(140, input.scrollHeight) + "px"; };
input.oninput = grow;
input.onkeydown = (e) => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); $("#composer").requestSubmit(); } };
$("#composer").onsubmit = (e) => { e.preventDefault(); if (S.busy || !input.value.trim()) return; const q = input.value; input.value = ""; grow(); send(q); };
const drop = $("#drop"); let depth = 0;
$("#file").onchange = (e) => { [...e.target.files].forEach((f) => upload(f)); e.target.value = ""; };
drop.addEventListener("dragenter", () => { depth++; drop.classList.add("over"); }); drop.addEventListener("dragleave", () => { if (--depth <= 0) { depth = 0; drop.classList.remove("over"); } });
drop.addEventListener("drop", (e) => { depth = 0; drop.classList.remove("over"); [...e.dataTransfer.files].forEach((f) => upload(f)); });
for (const ev of ["dragover", "drop"]) window.addEventListener(ev, (e) => e.preventDefault());
function applyProfile(pm) {
  if (!pm) return;
  PROFILE = pm;
  if (pm.id !== "game") return;
  document.title = pm.title;
  document.body.classList.add("game");
  if (pm.categories) { CATS.splice(0, CATS.length, ...pm.categories); }
  if (pm.teams) { for (const k of Object.keys(TEAMS)) delete TEAMS[k]; Object.assign(TEAMS, pm.teams); }
  if (pm.starters) STARTERS = pm.starters;
  if (pm.input_placeholder) $("#input").placeholder = pm.input_placeholder;
  if (pm.requester_default) $("#requester").value = pm.requester_default;
  for (const [role, label] of Object.entries(pm.roles || {})) if (ROLES[role]) ROLES[role][0] = label;
  $$(".brand small").forEach((e) => (e.textContent = "v0.5.2 · GameOps"));
  $("#f-cat").innerHTML = opts("全部分类", CATS.map((c) => [c, c]));
  $("#u-team").innerHTML = [...new Set(Object.values(TEAMS).flatMap((t) => t.split(" / ")))].map((t) => `<option>${t}</option>`).join("");
  $("#u-role").innerHTML = Object.entries(ROLES).map(([k, v]) => `<option value="${k}">${v[0]}</option>`).join("");
  const sub = $("#login-form p") || $(".login p"); if (sub) sub.textContent = pm.subtitle;
}
async function start() {
  const me = await api("/api/auth/me").catch(() => ({ provider: "none" }));
  const h0 = await api("/api/health").catch(() => null);
  applyProfile(h0 && h0.profile_meta);
  document.body.classList.remove("boot");
  if (me.provider !== "none") {
    if (!me.authenticated) return showLogin();
    ME = me.user; const tabs = TABS[ME.role], name = ME.display_name + (ME.department ? `（${ME.department}）` : "");
    $$("nav button").forEach((b) => (b.hidden = !tabs.includes(b.dataset.tab)));
    $("#me").hidden = false; $("#me-name").textContent = $("#me-name").title = name; $("#me-role").outerHTML = roleBadge(ME.role);
    $("#requester-edit").hidden = true; $("#requester-fixed").hidden = false; $("#requester-fixed").innerHTML = `以 <b>${esc(name)}</b> 的身份提交`;
    $("#open-settings").hidden = !can("admin"); $("#run-eval").hidden = !can("admin");
    if (!tabs.includes("chat")) { $(".sess-head").hidden = $("#sessions").hidden = true; }
    if (ME.must_change_password) return askPassword(true);
    if (!tabs.includes("chat")) show(tabs[0]);
  }
  welcome(); health(); loadSessions(); counts();
}
start();

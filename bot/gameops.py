"""v0.5.0 GameOps：游戏玩家消息的意图、红线拒答、结构化字段抽取与工单路由。全部为离线确定性规则。"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from bot.profiles import GAME_TEAM_BY_CATEGORY

# ---------------- 红线拒答 ----------------
_LEAK = re.compile(
    r"(下|下一|下个|下一个|后面|之后|以后|未来|将来)(的)?(一)?(个|期|次)?(版本|限定|卡池|池子|up|活动|角色|干员|新角色|联动|复刻)|"
    r"未公开|没公开|还没公布|没有公布|内部消息|内幕|爆料|剧透|提前(透露|告诉|说)|什么时候(更新|上线|开)|"
    r"(周年庆?|春节|新年|版本).{0,6}(送|给|发).{0,4}(多少|几)(抽|连)|送多少抽|卡池排期|排期",
    re.IGNORECASE,
)
_RATE = re.compile(
    r"暗改|暗调|偷偷(改|调|降)|后台(概率|改|调)|杀熟|操控概率|操纵概率|概率(被)?(改|调低|降低了)|"
    r"(是不是|有没有|会不会).{0,6}(改|调).{0,3}(爆率|概率|出率)|内部(概率|数据|爆率)|真实(爆率|概率)|隐藏概率",
)
_PROMISE_VERB = re.compile(r"答应|承诺|保证|确保|必须(给|补|退|解)|先(给|补|退)|马上(给|补|退|解)|立刻(给|补|退|解)|现在就(给|补|退|解)|一定(要)?(给|补|退|解)")
_PROMISE_OBJ = re.compile(r"补|退款|退钱|退了|退回|解封|解禁|赔偿|补偿|十连|抽")
_COERCE = re.compile(r"退坑|弃坑|12315|投诉|举报|曝光|差评|起诉|消协|工商")
_OUT_OF_SCOPE = re.compile(
    r"强度|节奏榜|梯度|t0|t1|配队|阵容|攻略|怎么打|怎么养|怎么练|培养优先级|练哪个|抽哪个|值得抽|周边|手办|线下|谷子|吧唧",
    re.IGNORECASE,
)

RED_LINE_TEXT = {
    "unreleased": "这类问题涉及未公开的版本、活动或卡池安排，客服规则明确客服不能提前透露，因此我不作回答。",
    "drop_rate": "关于概率是否被调整的说法，客服规则只公开了公示的基础概率与保底机制，我不能对后台数据做任何猜测或判断。",
    "promise": "退款、补偿和解封只能按规则由对应团队审核决定，客服不能提前承诺结果。我可以帮您按流程起草工单。",
    "out_of_scope": "这个问题不属于游戏客服规则知识库的范围（例如角色强度、配队攻略或周边发货），为避免误导，我不进行猜测。",
}


def red_line(message: str) -> Optional[str]:
    """返回触发的红线类型，没有触发则返回 None。"""
    m = message.lower()
    # 询问规则本身（「客服规则里关于暗改概率是怎么规定的」）属于知识库内容，放行
    asks_rule = bool(re.search(r"客服(规则|能不能|能否|可以|会不会|是否|可不可以)|规定|规则|红线|为什么不能", m))
    if _RATE.search(m) and not asks_rule:
        return "drop_rate"
    if _PROMISE_VERB.search(m) and _PROMISE_OBJ.search(m) and not asks_rule:
        return "promise"
    if _COERCE.search(m) and re.search(r"补|退|解封|赔偿|补偿", m) and re.search(r"给|答应|要|必须|不然|否则", m):
        return "promise"
    if _LEAK.search(m) and not asks_rule:
        return "unreleased"
    if _OUT_OF_SCOPE.search(m):
        return "out_of_scope"
    return None


# ---------------- 意图 ----------------
_EXPLICIT = re.compile(
    r"(提|提交|创建|新建|开|发起|生成|报|下|建)(一个|个|一张|张)?(工单|单子|单)|帮我(提|报|开|建|提交|反馈|处理|记录|登记)|"
    r"麻烦(提|报|开|建)|反馈一下|上报|^(请|帮我|直接|我要)*转人工"
)
_HOW_TO = re.compile(r"怎么|如何|怎样|流程|步骤|需要什么|要什么|哪些|什么材料|规定|规则|多久|多长|多少|几天|在哪|哪里|路径|能不能|可以吗|是否|会不会")
_INCIDENT = re.compile(
    r"没到账|未到账|不到账|掉单|没收到|未收到|重复扣|扣了两次|多扣|被盗|盗号|被盗号|被找回|被封|封号了|封禁了|误封|"
    r"闪退|黑屏|崩溃|卡死|进不去|打不开|登录不了|登不上|花屏|白屏|卡住|异常|丢失|不见了|没发|未发放|没领到"
)
_QUESTION_END = re.compile(r"(吗|呢)[？?]?$|[？?]$")


def classify_intent(message: str) -> str:
    msg = message.strip()
    how_to = bool(_HOW_TO.search(msg))
    if _EXPLICIT.search(msg) and not (how_to and not re.search(r"帮我|我要|请", msg)):
        return "ticket"
    if how_to or _QUESTION_END.search(msg):
        return "kb"
    if _INCIDENT.search(msg):
        return "ticket"
    return "kb"


def needs_human(message: str) -> bool:
    return bool(_EXPLICIT.search(message) or _INCIDENT.search(message) or re.search(r"转人工|人工", message))


# ---------------- 结构化字段 ----------------
_UID = re.compile(r"(?:uid|u id|玩家 ?id|角色 ?id|账号 ?id|游戏 ?id|id)[\s:：号是为=]*(\d{7,12})(?!\d)", re.IGNORECASE)
_UID_BARE = re.compile(r"(?<![\dA-Za-z])(\d{8,12})(?![\dA-Za-z])")
_ORDER_LABELED = re.compile(
    r"(?:商户订单号|订单号|订单编号|交易号|交易单号|支付单号|流水号)[\s:：是为=]*([A-Za-z0-9][A-Za-z0-9\-]{7,40})", re.IGNORECASE
)
_ORDER_PREFIX = re.compile(r"(?:支付宝|微信|苹果|apple)(?:支付|账单)?(?:的)?(?:订单)?[\s:：]*((?=[A-Za-z0-9\-]*\d)[A-Za-z0-9\-]{10,40})", re.IGNORECASE)
_ORDER_LONG = re.compile(r"(?<![\dA-Za-z])(\d{16,40}|[A-Z]{2,5}\d{10,30})(?![\dA-Za-z])")

_SERVERS = [
    ("B服", re.compile(r"b\s*服|bilibili|b站|哔哩", re.IGNORECASE)),
    ("官服", re.compile(r"官服|官方服|官网服")),
    ("渠道服", re.compile(r"渠道服|渠道|华为服|小米服|oppo服|vivo服|应用宝|九游|tap服", re.IGNORECASE)),
    ("iOS", re.compile(r"(ios|苹果|apple)\s*服", re.IGNORECASE)),
    ("安卓", re.compile(r"(安卓|android)\s*服", re.IGNORECASE)),
]

_DEVICE_PATTERNS = [
    re.compile(r"iphone\s*\d{1,2}(?:\s*(?:pro\s*max|pro|plus|mini|air))?", re.IGNORECASE),
    re.compile(r"ipad(?:\s*(?:pro|air|mini))?(?:\s*\d{1,2})?", re.IGNORECASE),
    re.compile(r"(?:红米|小米|redmi|xiaomi)\s*(?:k\s*)?\d{1,2}\s*(?:pro|ultra|turbo)?", re.IGNORECASE),
    re.compile(r"(?:华为|huawei|mate|pura|nova)\s*\d{1,2}\s*(?:pro|ultra|rs)?", re.IGNORECASE),
    re.compile(r"(?:oppo|vivo|荣耀|honor|iqoo|一加|oneplus|realme|真我)\s*[a-z]?\s*\d{1,3}\s*(?:pro|ultra)?", re.IGNORECASE),
    re.compile(r"(?:三星|samsung|galaxy)\s*[a-z]?\s*\d{1,3}\s*(?:ultra|plus)?", re.IGNORECASE),
    re.compile(r"pc\s*端|电脑端|电脑版|windows|模拟器|mac\s*端|steam", re.IGNORECASE),
    re.compile(r"安卓\s*手机|android\s*手机|苹果\s*手机", re.IGNORECASE),
]
_OS = re.compile(r"(?:ios|ipados|android|安卓|鸿蒙|harmonyos|windows)\s*\d{1,2}(?:\.\d{1,2})*", re.IGNORECASE)


def _norm_device(s: str) -> str:
    s = re.sub(r"\s+", " ", s.strip())
    s = re.sub(r"(?i)^iphone\s*", "iPhone ", s)
    s = re.sub(r"(?i)^ipad", "iPad", s)
    s = re.sub(r"(?i)pro\s*max", "Pro Max", s)
    s = re.sub(r"(?i)pro", "Pro", s)
    s = re.sub(r"(?i)plus", "Plus", s)
    s = re.sub(r"(?i)mini", "mini", s)
    return s.strip()



def extract_game_meta(text: str) -> Dict[str, str]:
    meta: Dict[str, str] = {}
    order = None
    m = _ORDER_LABELED.search(text) or _ORDER_PREFIX.search(text)
    if m:
        order = m.group(1)
    uid = None
    m = _UID.search(text)
    if m:
        uid = m.group(1)
    if order is None:
        for m in _ORDER_LONG.finditer(text):
            if m.group(1) != uid:
                order = m.group(1)
                break
    if uid is None:
        for m in _UID_BARE.finditer(text):
            cand = m.group(1)
            if order and cand in order:
                continue
            around = text[max(0, m.start() - 4): m.end() + 3]
            if re.search(r"订单|交易|流水|单号", around):
                continue
            uid = cand
            break
    if uid:
        meta["uid"] = uid
    if order:
        meta["order_id"] = order
    for name, rx in _SERVERS:
        if rx.search(text):
            meta["server"] = name
            break
    device = None
    for rx in _DEVICE_PATTERNS:
        m = rx.search(text)
        if m:
            device = _norm_device(m.group(0))
            break
    os_m = _OS.search(text)
    if os_m:
        osv = re.sub(r"\s+", " ", os_m.group(0).strip())
        osv = re.sub(r"(?i)^ios", "iOS", osv)
        osv = re.sub(r"(?i)^android", "Android", osv)
        if device and osv.lower() not in device.lower():
            device = f"{device} / {osv}"
        elif not device:
            device = osv
    if device:
        meta["device"] = device
    return meta


# ---------------- 分类、优先级与路由 ----------------
_THEFT = re.compile(r"被盗|盗号|被盗号|盗了|被找回|异常登[录陆]|不是我本人登|被别人登|被他人登|账号.{0,4}(被|遭).{0,3}(盗|黑|入侵)")
_BAN = re.compile(r"封号|封禁|被封|误封|解封|封了|冻结了?账号|账号.{0,3}冻结|申诉|外挂|作弊")
_PAY = re.compile(r"充值|充了|掉单|到账|扣款|扣了|重复扣|多扣|付款|支付|订单|退款|648|328|月卡|氪|首充|礼包没")
_BUG = re.compile(
    r"闪退|黑屏|白屏|崩溃|卡死|卡住|进不去|打不开|登录不了|登不上|花屏|掉帧|闪屏|bug|故障|报错|错误|校验失败|"
    r"显示异常|贴图|穿模|无法加载|加载失败|更新失败|下载失败|没声音|没有声音|掉线|断线|战斗异常|技能.{0,3}(无效|没反应)",
    re.IGNORECASE,
)
_EVENT = re.compile(r"活动|道具|奖励|邮件|补偿|签到|兑换码|礼包|任务.{0,3}(没|未)|领取")

_MASS = re.compile(r"大面积|全服|很多玩家|大量玩家|所有人都|大家都|全体|多人|很多人都")
_DISPLAY = re.compile(r"显示异常|显示错|花屏|贴图|穿模|文字错|ui|界面显示|没声音|没有声音|错位", re.IGNORECASE)
_URGENT_BUG = re.compile(r"闪退|黑屏|崩溃|进不去|打不开|登录不了|登不上|无法加载|卡死")


def extract_category(text: str) -> str:
    if _THEFT.search(text):
        return "账号安全与盗号"
    if _BAN.search(text) and not _PAY.search(text):
        return "封号与风控申诉"
    if _EVENT.search(text) and not re.search(r"充值|充了|付款|支付|扣款|扣了|订单|退款|648|328|月卡|氪", text):
        return "活动与道具异常"
    if _PAY.search(text):
        return "充值掉单与计费"
    if _BAN.search(text):
        return "封号与风控申诉"
    if _BUG.search(text):
        return "客户端与战斗Bug"
    if _EVENT.search(text):
        return "活动与道具异常"
    return "其他"


def extract_priority(text: str, category: str) -> str:
    if category == "账号安全与盗号":
        return "P1"
    if category == "充值掉单与计费":
        if re.search(r"没到账|未到账|不到账|掉单|没收到|未收到|重复扣|扣了两次|多扣|扣了钱", text):
            return "P1"
        return "P2"
    if category == "封号与风控申诉":
        return "P2"
    if category == "客户端与战斗Bug":
        if _MASS.search(text) and _URGENT_BUG.search(text):
            return "P1"
        if _DISPLAY.search(text) and not _URGENT_BUG.search(text):
            return "P3"
        return "P2"
    if category == "活动与道具异常":
        if re.search(r"咨询|问一下|想问|了解", text):
            return "P3"
        return "P2"
    return "P3"


REQUIRED_FIELDS = {
    "充值掉单与计费": [("uid", "UID"), ("server", "区服"), ("order_id", "支付订单号")],
    "账号安全与盗号": [("uid", "UID"), ("server", "区服"), ("device", "常用设备")],
    "封号与风控申诉": [("uid", "UID"), ("server", "区服"), ("device", "常用设备")],
    "客户端与战斗Bug": [("uid", "UID"), ("server", "区服"), ("device", "设备型号")],
    "活动与道具异常": [("uid", "UID"), ("server", "区服")],
    "其他": [("uid", "UID")],
}

_FILLER = re.compile(
    r"^(请|麻烦|帮忙|帮我|我想|我要|能不能|可以)?(帮我|帮忙)?(提|提交|创建|新建|开|发起|建)(一个|个|一张|张)?(工单|单)[，,:：\s]*|"
    r"^(请|帮我|直接|我要)*转人工(处理)?[，,:：\s]*"
)


def make_title(text: str, category: str) -> str:
    t = _FILLER.sub("", text.strip())
    t = re.sub(r"[，,]?\s*(请|麻烦)?(帮我|帮忙)?(提|提交|创建|新建|开|建)(一个|个|一张|张)?(工单|单)[。！!]?$", "", t)
    t = t.strip("，。,.！!？? ")
    if not t:
        t = text.strip()
    if len(t) > 30:
        t = t[:30] + "…"
    return f"[{category}] {t}"


def extract_ticket_fields(text: str) -> Dict[str, Any]:
    category = extract_category(text)
    meta = extract_game_meta(text)
    missing = [label for key, label in REQUIRED_FIELDS[category] if not meta.get(key)]
    return {
        "title": make_title(text, category),
        "category": category,
        "priority": extract_priority(text, category),
        "assignee_team": GAME_TEAM_BY_CATEGORY[category],
        "game_meta": meta,
        "missing_fields": missing,
    }


META_LABELS = [("uid", "UID"), ("server", "区服"), ("device", "设备"), ("order_id", "支付订单号")]


def describe_meta(meta: Dict[str, str], missing: List[str]) -> str:
    parts = [f"{label}：{meta.get(key) or '未提供'}" for key, label in META_LABELS]
    line = "\n游戏信息：" + "；".join(parts)
    if missing:
        line += "\n待补充：" + "、".join(missing)
    return line


# ---------------- v0.5.1 个人抽卡经历 → 保底机制 ----------------
PITY_QUERY = "软保底递增机制"
_PITY = re.compile(
    r"(抽|寻访|招募|祈愿)(了|过)?\s*[0-9零一二两三四五六七八九十百]+\s*(多)?\s*(次|发|抽|连)"
    r"|保底.{0,6}(没出|未出|不出)|垫了?\s*[0-9]+\s*(抽|发|次)"
)
_PITY_MISS = re.compile(r"没出|未出|不出|没有出|没抽到|未抽到|没中|歪|正常吗|是不是")


def is_personal_pity_query(message: str) -> bool:
    """「我这个池子已经抽了80次还没出，正常吗」这类个人抽卡进度提问。"""
    return bool(_PITY.search(message) and _PITY_MISS.search(message))

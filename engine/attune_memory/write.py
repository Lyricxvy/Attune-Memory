"""写入管线（对齐 MEMORY_WRITE_PIPELINE.md）。

流程：Candidate → 校验 → Value Gate → Explicit/Inferred 约束 → 同槽位检索
→ 决策表 → 单事务落库（记忆行 + 时间轴）。

一条铁律：**不确定就不写，或者写成更弱的形态**。宁可漏记，不可记错。
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
import re
from typing import Any

from . import const
from .search import _exclusive, _key_values_conflict, find_similar
from .store import InvariantError, Store
from .text import auto_keywords, fact_text, join_keywords, normalize, segments, split_keywords
from .util import now_iso, new_id, parse_iso

#: 内容长度上下界（P3 §2.1：太短没有信息量，太长是聊天记录不是记忆）
MIN_CONTENT_CHARS = 4
MAX_CONTENT_CHARS = 300

#: 推断出来的记忆 confidence 上限（P3 §4）
INFERRED_CONFIDENCE_CAP = 0.7

#: TOUCH 每次 +0.05，封顶 0.95（永远不给 1.0，1.0 意味着"不可错"）
CONFIDENCE_STEP = 0.05
CONFIDENCE_CAP = 0.95
SUPERSEDE_AUTO_CONFIDENCE = 0.8
#: 单次写入最多回看多少条同槽位记忆（W-2.3：槽位可以是几百条）
SLOT_SCAN_LIMIT = 30   # 显式 + ≥0.8 才允许自动取代旧条目
SUPERSEDE_KEEP_CONFIDENCE = 0.6   # 0.6–0.8：并存 + 标注冲突
MERGE_POLICY_ORDER = ("never", "on_demand", "contextual", "always")


class CandidateError(ValueError):
    """候选本身不合法。消息里必须包含"合法值清单"，否则模型只会反复重试。"""


@dataclass
class Candidate:
    content: str
    type: str
    subtype: str
    subject_type: str = "user"
    subject_name: str | None = None
    domain_key: str | None = None
    scope: str = "global"
    importance: str = "normal"
    injection_policy: str = "contextual"
    confidence: float = 0.8
    keywords: list[str] | None = None
    #: 用户这一轮**明确陈述**过、且授权本次写入在置信度≥0.8 时取代冲突旧条。
    #: 默认 False：模型不主动声明，就按"推断"处理（压 0.7 / 禁 always / 禁自动取代）。
    #: 这是 deliberate opt-in 的深思屏障（计划书 §5.2）——它不保证真实性，只把
    #: "误标导致静默覆盖"从默认行为降级成必须主动踩油门。
    explicit: bool = False
    source_message_id: str | None = None
    source_conversation_id: str | None = None
    valid_from: str | None = None
    #: 已经知道什么时候失效（例如"这学期在准备考研"），没有就留空
    valid_until: str | None = None
    metadata: dict | None = None
    user_id: str = "default"
    #: 调用方明确要取代的条目（memory_update/_supersede 传入）
    supersede_id: str | None = None
    #: v0.3.0（W-3.2）时态四字段。temporal_kind 默认 current（"现在仍然成立"），
    #: 说过去的事标 historical，一次性的标 event 并给 event_date，
    #: 拿不准的标 uncertain（读路径会降权，但不假装它不存在）。
    temporal_kind: str = "current"
    #: 覆盖旧条时用的失效方式：superseded = 事实变了；corrected = 原来记错了。
    invalidation: str | None = None
    event_date: str | None = None
    last_verified: str | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Candidate":
        known = {f for f in cls.__dataclass_fields__}
        unknown = set(data) - known
        if unknown:
            raise CandidateError(
                f"未知字段：{sorted(unknown)}；可用字段：{sorted(known)}"
            )
        return cls(**data)


@dataclass
class Decision:
    """一次写入尝试的结论。``action`` 与 P3 §5.3 决策表同名。"""

    action: str
    reason: str
    memory: dict | None = None
    related: list[dict] = field(default_factory=list)
    merge_suggestion: dict | None = None

    def as_dict(self) -> dict:
        return {
            "action": self.action,
            "reason": self.reason,
            "memory": self.memory,
            "related": [
                {"id": r["memory"]["id"], "relation": r["relation"], "reason": r["reason"]}
                for r in self.related
            ],
            "merge_suggestion": self.merge_suggestion,
        }


# ---------------------------------------------------------------- 校验


def _task_key(metadata: dict | None) -> str | None:
    key = metadata.get("task_key") if isinstance(metadata, dict) else None
    return key if isinstance(key, str) and key.strip() else None


def validate(cand: Candidate) -> None:
    if cand.type not in const.TYPES:
        raise CandidateError(f"非法 type：{cand.type}；合法值：{list(const.TYPES)}")
    if cand.subtype not in const.SUBTYPES[cand.type]:
        raise CandidateError(
            f"{cand.type} 不支持 subtype：{cand.subtype}；合法值：{list(const.SUBTYPES[cand.type])}"
        )
    if cand.temporal_kind not in const.TEMPORAL_KINDS:
        raise CandidateError(
            f"非法 temporal_kind：{cand.temporal_kind}；合法值：{list(const.TEMPORAL_KINDS)}"
        )
    if cand.invalidation is not None and cand.invalidation not in const.INVALIDATIONS:
        raise CandidateError(
            f"非法 invalidation：{cand.invalidation}；合法值：{list(const.INVALIDATIONS)}"
        )
    for name in ("event_date", "last_verified"):
        value = getattr(cand, name)
        if value is not None:
            try:
                if not isinstance(value, str):
                    raise TypeError
                parse_iso(value)
            except (TypeError, ValueError, OverflowError) as exc:
                raise CandidateError(
                    f"{name} 不是合法的 ISO 时间：{value!r}；形如 2026-01-31T00:00:00Z"
                ) from exc
    if cand.temporal_kind != "event" and cand.event_date is not None:
        raise CandidateError(
            f"event_date 只对 temporal_kind='event' 有意义（当前 temporal_kind={cand.temporal_kind}）"
        )
    if cand.subject_type not in const.SUBJECT_TYPES:
        raise CandidateError(
            f"非法 subject_type：{cand.subject_type}；合法值：{list(const.SUBJECT_TYPES)}"
        )
    if cand.importance not in const.IMPORTANCE:
        raise CandidateError(f"非法 importance：{cand.importance}；合法值：{list(const.IMPORTANCE)}")
    if cand.injection_policy not in const.POLICIES:
        raise CandidateError(
            f"非法 injection_policy：{cand.injection_policy}；合法值：{list(const.POLICIES)}"
        )
    if cand.scope not in const.SCOPES:
        raise CandidateError(f"非法 scope：{cand.scope}；合法值：{list(const.SCOPES)}")
    if not (0.0 <= float(cand.confidence) <= 1.0):
        raise CandidateError("confidence 必须在 [0,1]")

    content = (cand.content or "").strip()
    if not content:
        raise CandidateError("content 不能为空")
    if len(content) > MAX_CONTENT_CHARS:
        raise CandidateError(
            f"content 超过 {MAX_CONTENT_CHARS} 字（{len(content)}）；请压缩成一条可复用的事实"
        )

    # W4 ①：明确第一人称（"我/我的/本人"开头）必须记在 user 名下。
    # 反过来"我朋友喜欢红色"必须以 person 落库——两侧都拦，主体才不会坍缩。
    if (cand.subject_type != "user" and content.startswith(("我", "本人"))
            and not any(m in content for m in const.THIRD_PARTY_MARKERS)):
        raise CandidateError(
            f"content 以第一人称开头（{content[:6]}…），但 subject_type={cand.subject_type}；"
            "如果这条讲的是用户本人，用 subject_type=user；如果是别人，请把话改成以对方为主语"
        )

    # 主体防坍缩：说"我朋友"却挂在 user 名下，是 V1 最危险的错误
    if cand.subject_type == "user":
        for marker in const.THIRD_PARTY_MARKERS:
            if marker in content:
                raise CandidateError(
                    f"content 出现「{marker}」但 subject_type=user；"
                    "这是第三方主体的记忆，请把 subject_type 设为 person/project/org/other "
                    "并用 subject_name 指明是谁"
                )
    if cand.subject_type != "user" and not (cand.subject_name or "").strip():
        raise CandidateError(f"subject_type={cand.subject_type} 时 subject_name 必填")

    # W6：always 是"每轮都注入"的名额，必须有类型白名单，否则 important 会被误当成 always。
    # 只有"长期怎么跟这个人说话/长期约束/身份"值得每轮出现；领域内的做事方式只该在
    # 那个领域出现（scope=domain），一次性任务更不该常驻。
    if cand.injection_policy == "always":
        if cand.subject_type != "user":
            raise InvariantError("非用户主体的记忆不允许 always 注入（防污染 User Model）")
        allowed = const.ALWAYS_ALLOWED.get(cand.type, ())
        if cand.subtype not in allowed:
            raise CandidateError(
                f"{cand.type}/{cand.subtype} 不允许 always 注入；"
                f"always 只给 {[(t, list(s)) for t, s in const.ALWAYS_ALLOWED.items()]}。"
                "可以用 contextual（按话题命中时注入）"
            )
        if cand.scope != "global":
            raise CandidateError(
                f"scope={cand.scope} 的记忆不允许 always（它只在一个领域/任务里成立）；"
                "改用 contextual"
            )

    if cand.scope == "domain" and not cand.domain_key:
        raise CandidateError("scope=domain 时 domain_key 必填")
    if cand.scope == "task" and _task_key(cand.metadata) is None:
        raise CandidateError("scope=task 时 metadata.task_key 必须是非空字符串")
    # W1：valid_until 是"这条事实什么时候失效"，只有 state 有起止语义。
    # profile 挂一个到期时间会让"偏好"突然消失，episodic 更不该有——直接报错比默默忽略好。
    if cand.valid_until and cand.type != "state":
        raise CandidateError(
            f"valid_until 只对 state（有起止的计划/活动）有意义，当前 type={cand.type}。"
            "如果要表达\"这个偏好只在这段时间成立\"，请写成 state，或去掉 valid_until"
        )

    # valid_until 允许调用方指定（"这学期到 2026-01 结束"），但必须是可比较的 ISO 时间：
    # 它会被拿去跟 now 比字符串，格式错一次，这条记忆就永远不过期或立刻过期。
    dates = {}
    for name in ("valid_from", "valid_until"):
        value = getattr(cand, name)
        if value is not None:
            try:
                if not isinstance(value, str):
                    raise TypeError
                dates[name] = parse_iso(value)
            except (TypeError, ValueError, OverflowError) as exc:
                raise CandidateError(f"{name} 不是合法的 ISO 时间：{value!r}") from exc
    if len(dates) == 2 and dates["valid_until"] <= dates["valid_from"]:
        raise CandidateError(
            f"valid_until({cand.valid_until}) 必须晚于 valid_from({cand.valid_from})"
        )


DISCARDED_PREVIEW = 120  # 只留前 120 字：丢弃日志要能解释"为什么没记"，不需要全文


def _discarded(cand: Candidate, reason: str, store: Store | None) -> str:
    """写一条丢弃观测（模块 8）。只给人看，永不进模型上下文。

    这是"不存聊天记录"原则的一个有意识例外：不记下被丢弃的原话，用户就无法回答
    "我明明说过，为什么没记住"。代价是库里多了用户原话片段，所以只留前 120 字、
    保留 14 天、可 `--purge-discarded` 一键清空。
    """
    if store is not None:
        try:
            store.observe(
                "discarded",
                subject=(cand.content or "")[:DISCARDED_PREVIEW],
                detail=reason,
            )
        except Exception:  # noqa: BLE001 - 日志失败绝不能影响写入决策
            pass
    return reason


def type_hint(cand: Candidate) -> str | None:
    """类型可能选错时的提示（W1）。**只提示，不拦**——类型判断最终仍是模型的活。

    真实缺陷 #10 就是"备考被写成 profile/identity"：profile 是"他是谁"，备考是
    "他这段时间在做什么"，后者有起点也会结束。这里用最保守的句式线索给一句提醒，
    让写管线把它记进 Decision.reason，并计数供事后统计误判率。
    """
    content = (cand.content or "")
    if cand.type == "profile" and any(w in content for w in ("备考", "正在准备考", "复习", "考研", "找工作", "实习")):
        return "content 看起来是「有计划、会结束」的状态，type 可能应该是 state"
    if cand.type == "state" and any(w in content for w in ("总是", "从不", "习惯", "一律", "每次")):
        return "content 看起来是长期习惯，type 可能应该是 profile"
    return None


def _starts_like_question(raw: str) -> str | None:
    """疑问词出现在**句首**才算提问（W3）。

    旧实现是"出现问词就拒"——"为什么天气一冷膝盖就疼"会被当提问拒掉，可它明明是一条
    身体事实。句式化之后：只有 `怎么/为什么/如何…` 打头，或整句以问号结尾，才算提问。
    """
    head = raw.lstrip("，,。.、；;：: 　")
    for pat in const.QUESTION_PATTERNS:
        if head.startswith(pat):
            return pat
    return None


def _starts_like_task(raw: str) -> str | None:
    """祈使句只在句首才算任务指令（W3）。

    "帮我"出现在句中（"这个习惯帮我省了很多时间"）不是任务；打头才是。
    """
    head = raw.lstrip("，,。.、；;：: 　")
    for pat in const.TASK_PATTERNS:
        if head.startswith(pat):
            return pat
    return None


def _durable_statement(cand: Candidate, content: str) -> bool:
    explicit_shape = (
        "长期", "一直", "总是", "从不", "习惯", "偏好", "每次", "每周", "每天", "一贯",
        "约定", "一律", "必须", "默认要求", "原则上",
    )
    return (cand.explicit and cand.type in ("profile", "domain")
            and cand.subtype in ("interaction", "preference", "constraint", "convention", "decision")
            and any(marker in content for marker in explicit_shape))


def intent_gate(cand: Candidate, *, store: Store | None = None) -> str | None:
    """意图准入门（W-1.1）：返回"不该记"的理由；None 表示可以进价值闸门。

    三组确定性规则，放在 :func:`value_gate` **之前**——它们判的不是"这句话好不好"，
    而是"这类东西根本不该进长期记忆"：

    1. **可从文件验证**：项目状态、仓库结构、配置项。这些下次读一遍文件就有，
       记进库里只会过期成噪声（用户还会奇怪"它为什么记这个"）。
    2. **运行时状态 / 一次性安排**：只在当前窗口成立、或者只发生一次的东西，
       是 state 都不该是（它们没有"会持续一段时间"的语义），更不该是全局事实。
    3. **否定极性**：状态动词的否定式（"不考"）意味着**状态变了**。如果照原样落库，
       下次检索会把"不考数学一"当成"考数学一"的同义句召回——记反比不记更坏。
       句子里已经给出"改成什么"（改考/改为/而是…）时放行，交给决策表做取代。

    这三条对 ``explicit=True`` 同样生效：用户说"记住，我在这个窗口负责记忆分析"
    依然不该进库——那不是偏好，是工位。
    """
    content = (cand.content or "").strip()
    low = content.lower()
    durable = _durable_statement(cand, content)

    for pat in const.RUNTIME_MARKERS:
        if pat in content:
            return _discarded(
                cand, f"运行时状态（命中「{pat}」）只在本会话成立，不该进长期事实层", store
            )
    for pat in const.FILE_VERIFIABLE_PATTERNS:
        if pat.lower() in low and not durable:
            return _discarded(
                cand, f"可从文件/仓库直接查到（命中「{pat}」），不需要记成记忆", store
            )
    ongoing = (cand.type == "state" and cand.explicit and cand.valid_from
               and any(marker in content for marker in ("开始实习", "开始备考", "开始任职", "开始就读", "持续")))
    for pat in const.ONE_OFF_PATTERNS:
        if pat in content and not ongoing:
            return _discarded(cand, f"一次性安排（命中「{pat}」），不是跨时间的长期事实", store)

    if not durable and not any(mark in content for mark in const.CORRECTION_MARKERS):
        for verb in const.NEGATION_STATE_VERBS:
            for neg in (f"不{verb}", f"取消{verb}", f"没有{verb}"):
                if neg in content:
                    return _discarded(
                        cand,
                        f"否定句式（「{neg}」）不记反向事实；请改成肯定表述（如「已改为…」）",
                        store,
                    )
    return None


def value_gate(cand: Candidate, *, store: Store | None = None) -> str | None:
    """Value Gate：返回 IGNORE 的理由；None 表示值得记。

    判断顺序是先"形态"（是不是一句可复用的事实陈述）再"内容"（是不是时效/任务）。
    模型**显式**调用 `memory_remember` 的候选（``cand.explicit``）不受低级词表限制：
    词表只该拦兜底抽取（那是正则猜的），不该拦"模型明确说这值得记"。唯一例外是
    时效性内容——"今天天气不错"再显式也不该进长期记忆。
    """
    norm = normalize(cand.content)
    if len(norm) < MIN_CONTENT_CHARS:
        return _discarded(cand, "内容过短，不含可复用信息", store)
    raw = (cand.content or "").strip()

    for pat in const.TRANSIENT_PATTERNS:
        if pat in raw and not (pat == "晚饭" and _durable_statement(cand, raw)):
            return _discarded(cand, f"时效性内容（命中「{pat}」），明天就没用了", store)

    # 问号与祈使句是结构，不是词表：哪怕模型显式要记，这两类也不该进库。
    if raw.endswith(("?", "？")):
        return _discarded(cand, "这是一个问题，不是一条事实", store)
    task = _starts_like_task(raw)
    if task:
        return _discarded(cand, f"一次性任务指令（句首「{task}」），不是关于用户的事实", store)
    # 显式写入跳过的只是"词表容易误伤"的两类（句首疑问词、指代开头）。
    if cand.explicit:
        return None
    pat = _starts_like_question(raw)
    if pat:
        return _discarded(cand, f"这是一个提问（句首「{pat}」），不是一条事实", store)
    for word in const.ANAPHORA:
        if raw.startswith(word):
            return _discarded(cand, f"以指代词「{word}」开头，脱离上下文读不懂", store)
    return None


# ---------------------------------------------------------------- 决策


@dataclass
class _WritePlan:
    action: str
    reason: str
    target: dict | None = None
    counter: str | None = None
    discard_reason: str | None = None
    change_reason: str = "新增"
    merge_suggestion: dict | None = None


def _prepare_candidate(cand: Candidate) -> tuple[Candidate, str | None]:
    cand = replace(cand)
    # 推断出来的记忆：降 confidence、禁 always（P3 §4）
    if not cand.explicit:
        cand.confidence = min(float(cand.confidence), INFERRED_CONFIDENCE_CAP)
        if cand.injection_policy == "always":
            cand.injection_policy = "contextual"
        # W5：正则抽出来的 interaction 常常是"这一章用这种方法讲"这种任务局部要求，
        # 记成 global 常驻偏好的代价是每次对话都背着它。默认收窄成 on_demand：
        # 需要时能被检索到，但不主动注入；等模型明确判定为长期偏好再升级。
        if (cand.type == "profile" and cand.subtype == "interaction"
                and cand.scope == "global" and cand.injection_policy == "contextual"):
            cand.injection_policy = "on_demand"
            cand.metadata = dict(cand.metadata or {})
            cand.metadata["scope_hint"] = "inferred-interaction-narrowed"

    validate(cand)
    hint = type_hint(cand)
    if hint:
        cand.metadata = dict(cand.metadata or {})
        cand.metadata["type_hint"] = hint
    return cand, hint


def _slot_fields(cand: Candidate) -> dict:
    return dict(subject_type=cand.subject_type, subject_name=cand.subject_name,
                type=cand.type, subtype=cand.subtype, domain_key=cand.domain_key,
                user_id=cand.user_id, scope=cand.scope, task_key=_task_key(cand.metadata))


def _decide(store: Store, cand: Candidate, now: str) -> tuple[_WritePlan, list[dict]]:
    for gate, counter in ((intent_gate, "intent_rejected"), (value_gate, "gate_rejected")):
        reason = gate(cand)
        if reason:
            return _WritePlan("ignore", reason, counter=counter, discard_reason=reason), []

    related = find_similar(store, cand.content, now=now, **_slot_fields(cand))
    slot = store.same_slot(limit=SLOT_SCAN_LIMIT, **_slot_fields(cand))
    if cand.supersede_id:
        old = store.get(cand.supersede_id)
        if old is None or old["user_id"] != cand.user_id:
            raise InvariantError(f"要取代的记忆不存在：{cand.supersede_id}")
        if (old["scope"] != cand.scope
                or (cand.scope == "task" and _task_key(old["metadata"]) != _task_key(cand.metadata))):
            raise InvariantError("只能取代相同作用域和任务下的记忆")
        if old["status"] != "active":
            raise InvariantError(f"{old['id']} 当前 status={old['status']}，只能取代 active 条目")
        return _WritePlan("supersede", "调用方显式指定取代", target=old), related

    for old in slot:
        if _equivalent(cand.content, old):
            reason = f"与已有记忆 {old['id']} 等价，保留原内容"
            return _WritePlan("touch", reason, target=old), related
    for old in slot:
        if _wording_fix(cand.content, old):
            reason = f"与 {old['id']} 是同一件事换个说法，就地改措辞"
            return _WritePlan("update", reason, target=old), related

    conf = float(cand.confidence)
    for old in slot:
        if not _exclusive({"content": cand.content}, old):
            continue
        old_id = old["id"]
        if cand.explicit and conf >= SUPERSEDE_AUTO_CONFIDENCE:
            old_conf = float(old.get("confidence") or 0.0)
            reason = (f"事实变了：用户明确纠正（置信度 {conf:.2f}），"
                      f"与 {old_id}（置信度 {old_conf:.2f}）互斥")
            return _WritePlan("supersede", reason, target=old), related
        if conf >= SUPERSEDE_KEEP_CONFIDENCE:
            cand.metadata = {**(cand.metadata or {}), "conflict_with": old_id}
            reason = (f"与 {old_id} 互斥，但置信度 {conf:.2f} 不足以自动取代；"
                      "已并存并标注冲突，等用户确认")
            return _WritePlan("add", reason, change_reason=f"与 {old_id} 冲突，置信不足，两条并存"), related
        return _WritePlan(
            "ignore", f"与已有记忆 {old_id} 冲突，且置信度 {conf:.2f} 太低，不写入",
            counter="supersede_low_confidence",
            discard_reason=f"与 {old_id} 冲突且置信度 {conf:.2f} 过低，未写入",
        ), related

    suggestion = None
    if len(slot) >= 2:
        suggestion = {
            "ids": [m["id"] for m in slot] + ["<new>"],
            "hint": "同槽位已有 ≥2 条互补事实，可用 memory_merge 收成一条",
        }
    return _WritePlan(
        "add", "新事实，且同槽位没有等价或互斥条目", merge_suggestion=suggestion,
    ), related


def consider(store: Store, cand: Candidate, *, now: str | None = None) -> Decision:
    """获取写锁后重新判定，并在同一事务执行动作与记账。"""
    cand, hint = _prepare_candidate(cand)
    with store.tx():
        now = now or now_iso()
        plan, related = _decide(store, cand, now)
        store.counter_bump("candidates_total")
        if hint:
            store.counter_bump("type_hint_suspected")

        if plan.action == "ignore":
            _discarded(cand, plan.discard_reason or plan.reason, store)
            store.counter_bump(plan.counter)
            return Decision(action=plan.action, reason=plan.reason, related=related)
        if plan.action == "supersede":
            return _commit_supersede(store, cand, plan.target["id"], related, now, reason=plan.reason)

        if plan.action == "touch":
            saved = _touch(store, plan.target, cand, now)
        elif plan.action == "update":
            old = plan.target
            policy = "contextual" if old["injection_policy"] == "always" else old["injection_policy"]
            saved = store.update_fields(
                old["id"],
                {
                    "content": cand.content.strip(),
                    "keywords": join_keywords(cand.keywords or auto_keywords(cand.content)),
                    "confidence": round(max(float(old.get("confidence") or 0), float(cand.confidence)), 3),
                    "injection_policy": policy,
                    "updated_at": now,
                },
                reason=f"措辞修正：{cand.content.strip()[:40]}",
                actor=_actor(cand),
                action="update",
            )
        else:
            saved = _insert(store, cand, now, reason=plan.change_reason)
        _count_op(store, plan.action)
        return Decision(action=plan.action, reason=plan.reason, memory=saved, related=related,
                        merge_suggestion=plan.merge_suggestion)


_REDUNDANT_PRESENT = re.compile(r"^(用户|我)(?:目前|当前)(?=正在)")


def _wording_fix(content: str, old: dict) -> bool:
    """只自动处理明确冗余的当前时态表述。"""
    a, b = fact_text(content), fact_text(old.get("content") or "")
    return (a != b and _REDUNDANT_PRESENT.sub(r"\1", a) == _REDUNDANT_PRESENT.sub(r"\1", b)
            and not _exclusive({"content": content}, old))


def _equivalent(content: str, old: dict) -> bool:
    old_content = old.get("content") or ""
    return fact_text(content) == fact_text(old_content) and not _key_values_conflict(content, old_content)


def _new_row(cand: Candidate, now: str) -> dict:
    return {
        "id": new_id(),
        "user_id": cand.user_id,
        "type": cand.type,
        "subtype": cand.subtype,
        "subject_type": cand.subject_type,
        "subject_name": cand.subject_name,
        "domain_key": cand.domain_key,
        "content": cand.content.strip(),
        "keywords": join_keywords(cand.keywords or auto_keywords(cand.content)),
        "confidence": round(float(cand.confidence), 3),
        "importance": cand.importance,
        "injection_policy": cand.injection_policy,
        "scope": cand.scope,
        "status": "active",
        "source_message_id": cand.source_message_id,
        "source_conversation_id": cand.source_conversation_id,
        "valid_from": cand.valid_from or now,
        "valid_until": cand.valid_until,
        "superseded_by": None,
        "created_at": now,
        "updated_at": now,
        "metadata": cand.metadata or {},
        "inject_count": 0,
        "use_count": 0,
        "temporal_kind": cand.temporal_kind,
        "invalidation": cand.invalidation,
        "event_date": cand.event_date,
        "last_verified": cand.last_verified,
    }


def _insert(store: Store, cand: Candidate, now: str, *, reason: str) -> dict:
    row = _new_row(cand, now)
    store.check_row(row)
    return store.insert(row, reason=reason, actor=_actor(cand))


def _actor(cand: Candidate) -> str:
    return "user" if cand.explicit else "inferred"


def _touch(store: Store, old: dict, cand: Candidate, now: str) -> dict:
    conf = float(old["confidence"])
    # 重复写入不能把尚未达到注入门槛的常驻条目自动启用。
    preserve_approval = old["injection_policy"] == "always"
    if not preserve_approval:
        conf = min(CONFIDENCE_CAP, conf + CONFIDENCE_STEP)
    fields = {"confidence": round(conf, 3), "updated_at": now}
    if cand.source_message_id:
        fields["source_message_id"] = cand.source_message_id
    return store.update_fields(
        old["id"], fields,
        reason="等价重复出现，维持常驻授权" if preserve_approval else "等价重复出现，加固置信度",
        actor=_actor(cand),
        action="touch",
    )


def _count_op(store: Store, action: str) -> None:
    """写操作分布计数（模块 6）。只在真的落库之后调用。"""
    store.counter_bump(f"op_{action}")


def _commit_supersede(
    store: Store, cand: Candidate, old_id: str, related: list[dict], now: str, *, reason: str,
) -> Decision:
    """旧条目 → superseded（valid_until/superseded_by），新条目 → active，同一事务。"""
    with store.tx():
        old = store.get(old_id)
        if old is None:
            raise InvariantError(f"要取代的记忆不存在：{old_id}")
        if old["status"] != "active":
            raise InvariantError(
                f"{old_id} 当前 status={old['status']}，只能取代 active 条目"
            )
        new_row = _new_row(cand, now)
        store.check_row(new_row)
        # 先插新行：memories.superseded_by 是指向 memories(id) 的外键，
        # 新行还不存在时给旧行写 superseded_by 会直接 FOREIGN KEY constraint failed。
        saved = store.insert(new_row, reason=reason, actor=_actor(cand))
        invalidation = cand.invalidation or "superseded"
        store.update_fields(
            old_id,
            {
                # W-3.3：corrected = 原来记错了 → archived（任何视图都不召回）；
                # superseded = 事实变了 → 仍是 superseded，as-of 查询可召回。
                "status": "archived" if invalidation == "corrected" else "superseded",
                "invalidation": invalidation,
                "valid_until": now,
                "superseded_by": saved["id"],
                "updated_at": now,
            },
            reason=reason,
            actor=_actor(cand),
            action="supersede",
        )
    _count_op(store, "supersede")
    return Decision(action="supersede", reason=reason, memory=saved, related=related)


# ---------------------------------------------------------------- 显式操作


def preview(store: Store, cand: Candidate, *, now: str | None = None) -> dict:
    """用与提交相同的规则预览，不写入事实、计数或观测。"""
    cand, _ = _prepare_candidate(cand)
    plan, related = _decide(store, cand, now or now_iso())
    slot_total = 0
    if plan.counter not in ("intent_rejected", "gate_rejected"):
        slot_total = store.count_slot(**_slot_fields(cand))
    return {
        "would": plan.action,
        "reason": plan.reason,
        "duplicates": [r for r in related if r["relation"] == "equivalent"],
        "conflicts": [r for r in related if r["relation"] == "exclusive"],
        "slot_active": slot_total,
    }


def update(store: Store, memory_id: str, fields: dict, *, reason: str, origin: str = "local") -> dict:
    """同一条事实改措辞/补细节。不改"事实本身"，事实变了要用 supersede。"""
    # subtype 可以改（同一角色内的细分修正，例如 identity → preference 是错的，
    # 但 "identity" 写错成别的 profile 子类是常见笔误）；type 与 subject_type 不能改——
    # 那两类变了说明"这是另一条事实"，必须新增一条，否则历史会读成"同一条改了口径"。
    allowed = {"content", "keywords", "importance", "injection_policy", "confidence",
               "subtype", "domain_key", "scope", "metadata", "subject_name", "valid_until",
               "temporal_kind", "event_date", "last_verified"}
    bad = set(fields) - allowed
    if bad:
        raise CandidateError(
            f"update 不允许改这些字段：{sorted(bad)}；"
            f"可用：{sorted(allowed)}（type / subject_type 变了请新增一条）"
        )
    with store.tx():
        old = store.get(memory_id)
        if old is None:
            raise InvariantError(f"记忆不存在：{memory_id}")
        if "subtype" in fields and fields["subtype"] not in const.SUBTYPES.get(old["type"], ()):
            raise CandidateError(
                f"subtype 只能是 {'/'.join(const.SUBTYPES.get(old['type'], ()))} 之一"
                f"（{old['type']} 类型下），收到 {fields['subtype']!r}"
            )
        if old["status"] != "active":
            raise InvariantError(f"{memory_id} 当前 status={old['status']}，只能修改 active 条目")
        payload = dict(fields)
        if origin not in ("local", "model"):
            raise CandidateError("无效的更新来源")
        if origin == "model":
            if payload.get("injection_policy") == "always":
                raise CandidateError("常驻注入需在管理页确认")
        # 枚举先在这里校验一遍再落库：让 SQLite 的 CHECK 报错漏到界面上，等于把表结构
        # 暴露给用户，而且用户看不懂 "CHECK constraint failed: importance IN (...)"。
        for key, allowed_values in (("importance", const.IMPORTANCE),
                                    ("injection_policy", const.POLICIES),
                                    ("scope", const.SCOPES)):
            if key in payload and payload[key] not in allowed_values:
                raise CandidateError(
                    f"{key} 只能是 {'/'.join(allowed_values)} 之一，收到 {payload[key]!r}"
                )
        if "confidence" in payload:
            try:
                payload["confidence"] = float(payload["confidence"])
            except (TypeError, ValueError) as exc:
                raise CandidateError(f"confidence 必须是 0–1 的小数，收到 {payload['confidence']!r}") from exc
            if not 0.0 <= payload["confidence"] <= 1.0:
                raise CandidateError(f"confidence 必须在 0–1 之间，收到 {payload['confidence']!r}")
        if "content" in payload:
            payload["content"] = str(payload["content"]).strip()
            if len(payload["content"]) < MIN_CONTENT_CHARS:
                raise CandidateError(f"内容太短（至少 {MIN_CONTENT_CHARS} 个字）")
            if len(payload["content"]) > MAX_CONTENT_CHARS:
                raise CandidateError(f"内容太长（最多 {MAX_CONTENT_CHARS} 个字）")
            if "keywords" not in payload:
                payload["keywords"] = join_keywords(auto_keywords(payload["content"]))
        if "keywords" in payload:
            # 面板/工具传进来可能是数组（["李四","考研"]），库里存的是空格分隔的字符串；
            # 不归一化会让 sqlite3 抛 "Error binding parameter: type 'list' is not supported"。
            payload["keywords"] = join_keywords(payload["keywords"])
        if old["injection_policy"] == "always" and "injection_policy" not in payload:
            approval_fields = ("content", "subtype", "scope", "domain_key", "subject_name",
                               "confidence", "importance", "valid_until")
            if any(field in payload and payload[field] != old[field] for field in approval_fields):
                payload["injection_policy"] = "contextual"
        # W-2.2：改完的整行必须仍然是一条合法记忆。不再单点校验，而是用同一套 validate
        # 复核——否则 update 就成了"绕过写入口校验"的后门（#22）。
        merged = {**old, **payload}
        validate(Candidate(
            content=merged["content"], type=merged["type"], subtype=merged["subtype"],
            subject_type=merged["subject_type"], subject_name=merged.get("subject_name"),
            domain_key=merged.get("domain_key"), scope=merged["scope"],
            importance=merged["importance"], injection_policy=merged["injection_policy"],
            confidence=float(merged["confidence"]), keywords=split_keywords(merged["keywords"]),
            explicit=True, valid_from=merged.get("valid_from"), valid_until=merged.get("valid_until"),
            metadata=merged["metadata"], user_id=merged["user_id"],
            temporal_kind=merged["temporal_kind"], invalidation=merged["invalidation"],
            event_date=merged["event_date"], last_verified=merged["last_verified"],
        ))
        now = now_iso()
        payload["updated_at"] = now
        updated = store.update_fields(memory_id, payload, reason=reason, actor="tool", action="update")
        # 生命周期（#22）：把 valid_until 改到过去，等于当场宣布这条失效。
        # 只"写进去"却继续注入，是最危险的一种不一致（库里有状态、行为上没状态）。
        if payload.get("valid_until") and parse_iso(payload["valid_until"]) <= parse_iso(now):
            updated = store.set_status(
                memory_id, "archived",
                reason=f"有效期为 {payload['valid_until']}，已过（update 时触发归档）",
                actor="tool", action="archive", extra={"updated_at": now},
            )
        return updated


def merge(
    store: Store,
    ids: list[str],
    *,
    content: str,
    reason: str,
    importance: str | None = None,
    keywords: list[str] | None = None,
) -> dict:
    """把同槽位的多条收成一条（MERGE ≠ UPDATE）。

    新的那条是 active，被合并的条目转 archived（**不是 deleted**，
    因为它们的信息没作废，只是被概括了）。
    """
    if len(ids) < 2:
        raise CandidateError("merge 至少需要 2 条记忆")
    if len(set(ids)) != len(ids):
        raise CandidateError("merge 不允许重复 ID")
    with store.tx():
        rows_by_id = {row["id"]: row for row in store.get_many(ids)}
        if len(rows_by_id) != len(ids):
            raise InvariantError("有 id 不存在")
        rows = [rows_by_id[memory_id] for memory_id in ids]
        for r in rows:
            if r["status"] != "active":
                raise InvariantError(f"{r['id']} 当前 status={r['status']}，只能合并 active 条目")
        if len({r["user_id"] for r in rows}) != 1:
            raise InvariantError("merge 只能合并同一用户的记忆")
        if len({r["scope"] for r in rows}) != 1:
            raise InvariantError("merge 只能合并相同 scope 的记忆")
        slots = {(r["subject_type"], r["subject_name"], r["type"], r["subtype"], r["domain_key"])
                 for r in rows}
        if len(slots) != 1:
            raise InvariantError("merge 只能作用于同一槽位的条目（主体/类型/子类型/领域必须一致）")

        first = rows[0]
        temporal_fields = ("temporal_kind", "event_date", "invalidation", "valid_until")
        if any(row[field] != first[field] for row in rows for field in temporal_fields):
            raise InvariantError("merge 只能合并时态、事件日期、失效类型和有效期一致的记忆")
        if first["invalidation"] is not None:
            raise InvariantError("merge 不能重新生成已失效的事实")
        metadata = {"merged_from": list(ids)}
        if first["scope"] == "task":
            keys = {_task_key(row["metadata"]) for row in rows}
            if None in keys or len(keys) != 1:
                raise InvariantError("merge 只能合并相同且有效的 metadata.task_key")
            metadata["task_key"] = keys.pop()
        now = now_iso()
        valid_from = max([now, *(r["valid_from"] for r in rows)], key=parse_iso)
        last_verified = [r["last_verified"] for r in rows]
        cand = Candidate(
            content=content,
            type=first["type"],
            subtype=first["subtype"],
            subject_type=first["subject_type"],
            subject_name=first["subject_name"],
            domain_key=first["domain_key"],
            scope=first["scope"],
            importance=importance or max((r["importance"] for r in rows),
                                         key=lambda i: const.IMPORTANCE_VALUE[i]),
            injection_policy=next(
                "contextual" if policy == "always" else policy
                for policy in MERGE_POLICY_ORDER
                if any(r["injection_policy"] == policy for r in rows)
            ),
            confidence=max(float(r["confidence"]) for r in rows),
            keywords=keywords,
            source_message_id=first["source_message_id"],
            source_conversation_id=first["source_conversation_id"],
            metadata=metadata,
            user_id=first["user_id"],
            temporal_kind=first["temporal_kind"],
            event_date=first["event_date"],
            valid_from=valid_from,
            valid_until=first["valid_until"],
            last_verified=min(last_verified, key=parse_iso) if all(last_verified) else None,
        )
        # W-2.2：合并出来的新条也是一条新记忆，必须过和 add 同一套校验（#13/#35）。
        # 以前这里直接 _insert，空内容/非法 importance 都能写进库。
        validate(cand)
        reject = value_gate(cand, store=None)
        if reject:
            raise CandidateError(f"合并后的内容没通过价值闸门：{reject}")
        saved = _insert(store, cand, now, reason=f"合并 {len(ids)} 条：{reason}")
        for r in rows:
            store.set_status(
                r["id"], "archived",
                reason=f"已合并进 {saved['id']}",
                actor="tool", action="merge",
                extra={"updated_at": now},
            )
        _count_op(store, "merge")
        return saved


def forget(store: Store, memory_id: str, *, reason: str) -> dict:
    """用户说"忘掉这个"。**只能软删**（可 restore）。

    物理删除不在这里：它不可逆、且会连 memory_change 一起抹掉（无审计痕迹）。
    硬删只保留在 CLI（``memctl forget --hard``）与管理页，
    模型工具没有任何路径能直接触发。
    """
    return store.set_status(memory_id, "deleted", reason=reason, actor="user", action="delete")


def purge(store: Store, memory_id: str, *, reason: str) -> dict:
    """物理删除：**只允许对已 deleted 的条目做**，防止手滑。"""
    row = store.get(memory_id)
    if row is None:
        raise InvariantError(f"记忆不存在：{memory_id}")
    if row["status"] != "deleted":
        raise InvariantError(
            f"{memory_id} 当前 status={row['status']}；物理删除前必须先 forget（status=deleted）"
        )
    # 被 supersede 链指着的条目不能直接删：superseded_by 是外键，删了会留下断链。
    refs = store.conn.execute(
        "SELECT count(*) AS n FROM memories WHERE superseded_by=?", (memory_id,)
    ).fetchone()["n"]
    if refs:
        raise InvariantError(
            f"{memory_id} 仍被 {refs} 条历史记忆的 superseded_by 指向；"
            "先处理这些历史条目（归档或改写），否则会把取代链删断"
        )
    # W-2.1：记 tombstone + 删主行必须在同一个事务里（#12）。
    # 以前是"更新流水（自带事务）→ 裸删流水 → 裸删记忆"，中途崩溃会留下
    # "流水没了、记忆还在"或者"记忆没了、流水还在"的不一致。
    # 另外流水**不再删除**：那条 action=purge 的记录就是 tombstone，审计链必须留着（#36）。
    with store.tx():
        store._add_change(  # noqa: SLF001 - 同包内复用流水写入，避免再抄一份
            memory_id=memory_id, action="purge", old=row, new=None, reason=reason,
            actor="user", source_message_id=row.get("source_message_id"),
        )
        gone = [
            r["gram"]
            for r in store.conn.execute(
                "SELECT gram FROM memory_gram WHERE memory_id=?", (memory_id,)
            ).fetchall()
        ]
        if gone:
            store.conn.execute("DELETE FROM memory_gram WHERE memory_id=?", (memory_id,))
            store._df_dec(gone)
        store.conn.execute("DELETE FROM memories WHERE id=?", (memory_id,))
    return row

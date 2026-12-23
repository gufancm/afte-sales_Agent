"""Ticket-scoped conversation clues. No authorization or external state crosses turns."""
from __future__ import annotations

import re
from decimal import Decimal

from app.domain.enums import Intent, SafetyFlag, SlotSource, SpeechAct
from app.domain.reason_codes import resolve_reason_code
from app.domain.schemas import ExtractedSlots, IntentResult, SlotSources

LABELS = {"order_id": "订单号", "waybill_no": "物流单号", "sku_id": "商品编号",
          "order_line_id": "订单行号", "reason_code": "售后原因", "quantity": "数量",
          "requested_amount_minor": "申请金额", "product_category": "商品类别"}
IDENTIFIERS = ("order_id", "sku_id", "order_line_id", "waybill_no")
ORDER_SCOPE = {"order_id", "waybill_no", "sku_id", "order_line_id", "product_category"}
ITEM_SCOPE = {"sku_id", "order_line_id", "product_category", "reason_code", "quantity",
              "requested_amount_minor"}
ID = r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}(?![a-zA-Z0-9_-])"
ORDER_LABEL = r"(?:订单(?:编号|号)?(?!行)|(?<!物流)(?<!运)(?<!快递)单号)"
CONNECT = r"\s*(?:是|为|改成|改为|换成|更正为)?\s*[:：]?\s*"
FIELD_LABELS = {
    "order_id": ORDER_LABEL,
    "sku_id": r"(?:sku(?:编号|号)?|商品编号)",
    "order_line_id": r"订单行号",
    "waybill_no": r"(?:运单号|快递单号|物流单号)",
}
FIELDS = {k: re.compile(label + CONNECT + f"({ID})", re.I) for k, label in FIELD_LABELS.items()}
BARE_ID = re.compile(r"(?:是|改为|改成|正确的是|应该是|换成|单号是)?\s*(" + ID + r")[。.!！]?")
ORDER_INLINE = re.compile(r"(?<![a-zA-Z0-9_-])(?:o_|ord[-_]?|od)\d{3,}(?![a-zA-Z0-9_-])", re.I)
CORRECTION = re.compile(r"不是|说错|填错|写错|搞错|输错|报错|错了|不对|更正|改成|改为|换成|应该是|正确的是")
REPLACE = re.compile(r"(?:不是.+?[,， ]*是|(?:(?<!买)(?<!发)(?<!拍)错了|不对)[,， ]*(?:是)?|应(?:该)?是|正确的是|更正为|改成|改为|换成|实际是)")
NEGATE = re.compile(r"(?:不(?:想|要|需要|用|再|是)?|别|取消|停止|放弃|先不)(?:帮我)?(?:退款|退钱|退货(?:退款)?|补发|催单|拦截|投诉|退了)")
STOP = re.compile(r"^(?:算了|不用了|不办了|取消办理|暂时不用|不需要了|先不办|先不退了|取消(?:申请|本次申请)?|不要了先|先不处理|撤销申请|先等等|暂停办理)[吧了。！!]*$")
SWITCH = re.compile(r"(?:改成|改为|换成|改要|改办|改申请|还是要|只想|只要|只查|我选|先处理|帮我|我要|请|想要)")
ACTIONS = (
    (Intent.STATUS_QUERY, r"查(?:一下|下|询|看)?(?:我的|一下)?(?:物流|快递|订单|进度)|物流进度|到哪了|发货了吗|订单状态|什么时候到|配送进度|查件"),
    (Intent.INTERCEPT_REFUND, r"拦截|拦下"),
    (Intent.RETURN_REFUND, r"退货(?:退款)?|换货|寄回|想退$"),
    (Intent.REFUND_ONLY, r"退款|退钱|退我|仅退|只退|赔付|退差价"),
    (Intent.RESHIPMENT, r"补发|重发|重新发"),
    (Intent.EXPEDITE, r"催发货|催单|加急|催促|催物流|催配送|尽快发货|赶紧发货|快点发货"),
    (Intent.COMPLAINT, r"投诉|举报"),
)
AMOUNT = re.compile(r"(?<![\d.])(\d{1,10}(?:\.\d{1,2})?)\s*(?:元|块钱|块|人民币)")
COUNT = re.compile(r"(?<![\d.])([1-9]\d{0,5}|[一二两三四五六七八九十])\s*(?:件|个|份|箱|台|本|套|双)")
NUMBERS = {c: i for i, c in enumerate("零一二三四五六七八九十")} | {"两": 2}


DRAFT_LABELS = {
    Intent.REFUND_ONLY: "退款", Intent.RETURN_REFUND: "退货退款", Intent.RESHIPMENT: "补发",
    Intent.EXPEDITE: "催发货", Intent.INTERCEPT_REFUND: "拦截退款",
}
SIDE_QUERY = re.compile(r"顺便|先(?:帮我|给我)?查|插问|临时查|另外查|先看")
RESUME = re.compile(
    r"(?:请|帮我|我想|现在)?(?:继续(?:办理|处理|申请)?|恢复|接着(?:办|处理)?|回到)"
    r"(?:刚才|刚刚|之前|上次|原来|前面)?(?:那个|那笔|那单)?的?"
    r"(?:仅退款|退货退款|退货|退款|拦截退款|补发|催发货|售后|申请|任务|操作|事项|办理)?(?:申请)?[吧。！!]*"
    r"|(?:刚才|刚刚|之前|原来)(?:那个|那笔|那单)?的?(?:退货退款|退款|补发|申请)?继续(?:办理|处理|退款|补发)?[吧。！!]*"
)
GROUP_STOP = re.compile(r"(?:两个|这两个|全部|所有|都)(?:都)?(?:不要了|取消|算了|不办了|不需要了|不用了)[吧。！!]*")


def _draft(data):
    """Copy user clues only. Never retain execution IDs, authorizations or nested drafts."""
    if data.get("intent") not in DRAFT_LABELS:
        return None
    return {
        "intent": data["intent"],
        "slots": {k: v for k, v in data.get("slots", {}).items() if k in LABELS and v is not None},
        "missing": [k for k in data.get("missing", []) if k in LABELS],
        "speech_act": data.get("speech_act") or "DECIDE",
        "subject": data.get("subject"),
    }


def snapshot(result: dict, status: str) -> dict | None:
    current = _snapshot_active(result, status)
    if current is None or status not in ("WAITING_USER", "COMPLETED"):
        return current
    prior = result.get("dialogue") or {}
    meta = result.get("intent_meta") or {}
    paused = _draft(prior if meta.get("pause_draft") else (prior.get("paused") or {}))
    if (paused and meta.get("keep_paused") and result.get("error_code") != "NOT_OWNER"
            and result.get("response_type") in (None, "ANSWER", "NEED_INFO")):
        current["paused"] = paused
    return current


def _snapshot_active(result: dict, status: str) -> dict | None:
    """Persist only the active draft. A finished request cannot be replayed by a bare reply."""
    intent = result.get("intent_result") or {}
    if not intent or result.get("error_code") in ("INTENT_SCHEMA_ERROR", "INTENT_UPSTREAM_ERROR"):
        return None
    slots = {k: v for k, v in (result.get("slots") or {}).items() if k in LABELS and v is not None}
    flags = set(intent.get("safety_flags") or [])
    if flags - {SafetyFlag.AMBIGUOUS} or result.get("error_code") == "NOT_OWNER":
        return {"slots": {}}
    if status != "WAITING_USER":
        return {"slots": {k: v for k, v in slots.items() if k == "order_id"}}
    ambiguous = flags or intent.get("secondary_intents")
    if ambiguous:
        slots = {key: value for key, value in slots.items() if key in ORDER_SCOPE}
    missing = missing_fields(result)
    reasons = (result.get("validated_decision") or {}).get("failure_reasons", [])
    if "REQUEST_AMOUNT_MISMATCH" in reasons:
        missing = ["requested_amount_minor"]
    if "REQUEST_ITEM_MISMATCH" in reasons:
        missing = ["sku_id"]
    return {"slots": slots, "intent": "UNKNOWN" if ambiguous else intent.get("intent", "UNKNOWN"),
            "speech_act": intent.get("speech_act", "DECIDE"), "subject": intent.get("subject"),
            "missing": missing}


def missing_fields(state):
    slots = state.get("slots") or {}
    missing = ((state.get("action_plan") or {}).get("missing_information")
               or (state.get("policy_decision") or {}).get("missing_facts")
               or (state.get("decision_proposal") or {}).get("missing_fields")
               or (state.get("intent_result") or {}).get("missing_slots") or [])
    if not slots.get("order_id") and state.get("error_code") == "NEED_ORDER_ID":
        return ["order_id"]
    return [key for key in missing if key not in slots or slots[key] is None]


def _targets(text):
    # Compound actions are a single request, e.g. 退货退款 or 拦截退款.
    targets = set()
    for intent, pattern in ACTIONS:
        if re.search(pattern, text):
            targets.add(intent)
            text = re.sub(pattern, "", text)
    if Intent.INTERCEPT_REFUND in targets:
        targets.discard(Intent.REFUND_ONLY)
    return targets


def _bare_reply(text, tail, old, missing, correction, values, unclear):
    """Use the requested field to distinguish a number of units from an order number."""
    bare = BARE_ID.fullmatch(tail)
    numeric_field = next((k for k in ("quantity", "requested_amount_minor") if k in missing), None)
    if "数量" in text:
        numeric_field = "quantity"
    if "金额" in text:
        numeric_field = "requested_amount_minor"
    if "order_id" in missing and not correction:
        numeric_field = None
    if numeric_field and re.fullmatch(r"[0-9]{1,8}(?:\.\d{1,2})?", tail) and not re.search(ORDER_LABEL, text):
        if numeric_field == "requested_amount_minor":
            values[numeric_field] = int(Decimal(tail) * 100)
        elif tail.isdigit() and int(tail) > 0:
            values[numeric_field] = int(tail)
    elif bare and any(c.isdigit() for c in bare[1]):
        field = next((k for k in IDENTIFIERS if k in missing), None)
        if correction:
            field = next((k for k, label in FIELD_LABELS.items() if re.search(label, text, re.I)), field)
        if field is None and (not old.get("order_id") or correction or bare[1].isdigit() or bare[1] == old.get("order_id")):
            field = "order_id"
        if field and (not bare[1].isdigit() or len(bare[1]) >= 4):
            values[field] = bare[1]
            unclear.discard(field)


def _extract(text, prior):
    """Resolve explicit corrections before considering an LLM's possibly stale extraction."""
    old = prior.get("slots", {})
    missing = prior.get("missing", [])
    values = {}
    unclear = set()
    tail = REPLACE.split(text)[-1].strip(" ，,。")
    correction = bool(CORRECTION.search(text))
    for key, pattern in FIELDS.items():
        matches = pattern.findall(text)
        if key == "order_id":
            matches = list(dict.fromkeys(matches + ORDER_INLINE.findall(text)))
        if matches:
            if len(set(matches)) > 1 and not (correction and matches[-1] in tail and matches[0] not in tail):
                unclear.add(key)
            else:
                values[key] = matches[-1]
    _bare_reply(text, tail, old, missing, correction, values, unclear)
    if correction:
        for key, label in FIELD_LABELS.items():
            if re.search(label, text, re.I) and key not in values and not _targets(tail):
                unclear.add(key)
    if correction and values.get("order_id") and values["order_id"] not in tail and (
            re.search(r"(?:订单(?:号|编号)?|单号).{0,68}(?:错了|不对)", text) or not tail):
        unclear.add("order_id")
    if re.search(r"另(?:一|外一)(?:个|笔)订单|换个订单|换一单", text) and "order_id" not in values:
        unclear.add("order_id")
    for key, pattern in (("requested_amount_minor", AMOUNT), ("quantity", COUNT)):
        matches = pattern.findall(text)
        if not matches:
            continue
        if len(set(matches)) > 1 and not (correction and pattern.findall(tail) == [matches[-1]]):
            unclear.add(key)
            continue
        value = matches[-1]
        if key == "quantity":
            values[key] = NUMBERS[value] if value in NUMBERS else int(value)
        elif correction or key in missing or re.search(r"退款?|金额|申请|赔付|补偿", text) or AMOUNT.fullmatch(tail):
            values[key] = int(Decimal(value) * 100)
    if "不是" in text and tail == text and not _targets(text):
        # A negated value without a replacement invalidates it.
        for key in ("order_id", "quantity", "requested_amount_minor"):
            if key in values:
                unclear.add(key)
    reason, _ = resolve_reason_code(tail)
    if reason and tail == text and re.search("不是.*(?:破损|发错货|质量问题|少发)", text):
        unclear.add("reason_code")
        reason = None
    if not reason and re.search("坏了|烂了|碎掉|破掉", tail) and "不是" not in tail:
        reason = "DAMAGED"
    if reason:
        values["reason_code"] = reason
    if re.search(r"(?<![0-9])(?:0|零)(?:件|个|份|台)", text):
        unclear.add("quantity")
    for key, label in (("requested_amount_minor", "金额"), ("quantity", "数量"), ("reason_code", "原因")):
        if correction and label in text and key not in values:
            unclear.add(key)
    return values, unclear


def _resolve_goal(text, prior, previous, result, supplement):
    """Handle replacement, withdrawal, ambiguous alternatives and read-only questions."""
    intent = result.intent
    act, subject = result.speech_act, result.subject
    flags = list(result.safety_flags)
    secondary = list(result.secondary_intents)
    hint = None
    negated = bool(NEGATE.search(text))
    positive = NEGATE.sub("", text)
    targets = _targets(positive)
    if previous in (Intent.RETURN_REFUND, Intent.INTERCEPT_REFUND) and re.search("退款金额|退款原因", text):
        targets.discard(Intent.REFUND_ONLY)
    replacement = re.split(r"改成|改为|换成|改办|改要|改申请", positive)
    if len(replacement) > 1 and _targets(replacement[-1]):
        targets = _targets(replacement[-1])
    stopped = STOP.fullmatch(text.strip()) or (negated and not targets)
    change = bool(SWITCH.search(positive) or negated or CORRECTION.search(text))
    multi = len(targets) > 1 and not (
        targets == {Intent.RETURN_REFUND, Intent.REFUND_ONLY} and "不退货" not in text
        and not re.search(r"或者|还是|都行|二选一", positive))
    # A question about an existing refund must never become a new refund.
    if re.search(r"退款(?:到账|进度|状态|到哪|多久|到没|成功了|了吗|什么时候)", positive):
        targets = set()
        intent, secondary, flags = Intent.UNKNOWN, [], [SafetyFlag.AMBIGUOUS]
        hint = "您可以在原退款工单查看进度。如需协助，请说明具体问题。"
        supplement = False
    if stopped:
        intent, secondary, flags = Intent.UNKNOWN, [], [SafetyFlag.AMBIGUOUS]
        hint = "已停止本轮信息收集。已提交的业务不会自动撤销。请问接下来需要什么帮助？"
    elif multi:
        flags = [SafetyFlag.AMBIGUOUS]
        hint = "您提到了多个诉求，请先选择本次要处理的一项。"
    elif len(targets) == 1 and (change or prior) and act != SpeechAct.ELIGIBILITY_QUERY:
        target = next(iter(targets))
        if not secondary or negated or (change and set(secondary) <= {target, previous}):
            if not re.search(r"还是|或者|都行|随便|[?？]", text) or target == Intent.STATUS_QUERY:
                intent, secondary, flags = target, [], []
    elif not targets and prior and act != SpeechAct.ELIGIBILITY_QUERY and not hint:
        if supplement and previous != Intent.UNKNOWN and not secondary and intent != Intent.COMPLAINT:
            intent, flags = previous, []
        elif intent not in (Intent.STATUS_QUERY, Intent.COMPLAINT) and not secondary:
            # A stale model prediction on "好的" or a bare ID after completion cannot trigger a write.
            if not supplement or previous == Intent.UNKNOWN:
                intent, flags = Intent.UNKNOWN, [SafetyFlag.AMBIGUOUS]
                hint = "请说明您本次需要办理的售后事项，例如查询物流、退款或补发。"

    if (prior.get("speech_act") == SpeechAct.ELIGIBILITY_QUERY and intent == previous
            and (not targets or not re.search(r"申请|办理|帮我|给我|直接|提交|确认要|我要", positive))):
        act, subject = SpeechAct.ELIGIBILITY_QUERY, prior.get("subject")
    if stopped:
        act, subject = SpeechAct.DECIDE, None
    return result.model_copy(update={"intent": intent, "secondary_intents": secondary,
                                     "safety_flags": flags, "speech_act": act, "subject": subject}), hint, stopped, multi


def _resume_turn(text, result, prior):
    paused = _draft(prior.get("paused") or {})
    draft = paused or _draft(prior)
    requested = _targets(text)
    if not draft or (requested and requested != {draft["intent"]}):
        hint = "没有匹配的待办，请重新说明订单号和要办理的事项。"
        return result.model_copy(update={
            "intent": Intent.UNKNOWN, "secondary_intents": [], "slots": ExtractedSlots(),
            "slot_sources": SlotSources(**dict.fromkeys(LABELS)), "safety_flags": [SafetyFlag.AMBIGUOUS],
        }), {"dialogue_hint": hint, "keep_paused": bool(paused)}
    slots = draft["slots"]
    missing = draft["missing"]
    if not slots.get("order_id") and "order_id" not in missing:
        missing = ["order_id", *missing]
    subject = DRAFT_LABELS[draft["intent"]]
    suffix = "咨询" if draft["speech_act"] == SpeechAct.ELIGIBILITY_QUERY else "申请"
    label = f"订单 {slots['order_id']} 的" if slots.get("order_id") else ""
    ask = "请补充" + "、".join(LABELS[k] for k in missing) if missing else "请再次说明具体诉求"
    hint = f"已回到{label}{subject}{suffix}，{ask}。尚未提交操作。"
    return result.model_copy(update={
        "intent": Intent(draft["intent"]), "secondary_intents": [], "safety_flags": [],
        "slots": ExtractedSlots(**slots), "missing_slots": missing,
        "slot_sources": SlotSources(**{k: SlotSource.CONTEXT_INFERRED if k in slots else None for k in LABELS}),
        "speech_act": SpeechAct(draft["speech_act"]), "subject": draft["subject"],
    }), {"dialogue_hint": hint, "resumed_draft": True, "inherited_slots": sorted(slots)}


def merge_turn(text: str, result: IntentResult, prior: dict) -> tuple[IntentResult, dict]:
    """Merge a single user turn. Missing data is never an approval to repeat a past action."""
    if set(result.safety_flags) - {SafetyFlag.AMBIGUOUS}:
        return result, {}
    old = prior.get("slots", {})
    if GROUP_STOP.fullmatch(text.strip()):
        return result.model_copy(update={
            "intent": Intent.UNKNOWN, "secondary_intents": [], "safety_flags": [SafetyFlag.AMBIGUOUS],
            "slots": ExtractedSlots(), "slot_sources": SlotSources(**dict.fromkeys(LABELS)),
        }), {"dialogue_hint": "已清除本工单待补充的事项。已提交的业务不会自动撤销。"}
    if RESUME.fullmatch(text.strip()):
        return _resume_turn(text, result, prior)
    if (prior.get("paused") and re.search("刚才|刚刚|之前|原来|上次", text)
            and re.search("继续|接着|恢复|回到", text) and not NEGATE.search(text)):
        return result.model_copy(update={
            "intent": Intent.UNKNOWN, "secondary_intents": [], "slots": ExtractedSlots(),
            "slot_sources": SlotSources(**dict.fromkeys(LABELS)), "safety_flags": [SafetyFlag.AMBIGUOUS],
        }), {"dialogue_hint": "请回复“继续刚才的申请”返回待办，或明确新订单号和诉求。", "keep_paused": True}
    previous = Intent(prior.get("intent", "UNKNOWN"))
    explicit, unclear = _extract(text, prior)
    # Include model-recognized identifiers in scope invalidation before merging.
    for key in IDENTIFIERS:
        value = getattr(result.slots, key)
        if not value or key in explicit or key in unclear or value in explicit.values():
            continue
        if re.search(r"(?<![\w-])" + re.escape(value) + r"(?![\w-])", text, re.ASCII):
            explicit[key] = value
    supplement = bool(explicit or unclear)
    result, hint, stopped, multi = _resolve_goal(text, prior, previous, result, supplement)
    side = bool(previous in DRAFT_LABELS and SIDE_QUERY.search(text) and not NEGATE.search(text)
                and _targets(text) == {Intent.STATUS_QUERY} and not multi and not stopped)
    if side:
        result = result.model_copy(update={"intent": Intent.STATUS_QUERY, "secondary_intents": [],
                                           "safety_flags": [], "speech_act": SpeechAct.DECIDE, "subject": None})
        hint = None
    intent = result.intent
    switched = previous not in (Intent.UNKNOWN, intent)
    order_changed = "order_id" in unclear or bool(
        old.get("order_id") and explicit.get("order_id") and old["order_id"] != explicit["order_id"])
    item_changed = any(k in unclear or (k in explicit and old.get(k) and old[k] != explicit[k])
                       for k in ("sku_id", "order_line_id"))
    keep = set(old)
    if prior.get("paused") and intent in DRAFT_LABELS and "order_id" not in explicit:
        # Never apply a new write to the order of a side query by default.
        keep.clear()
        unclear.add("order_id")
    if order_changed:
        keep.clear()
    if switched or multi:
        keep &= ORDER_SCOPE
    if item_changed:
        keep -= ITEM_SCOPE
    if stopped:
        keep &= {"order_id"}
        explicit.clear()
    keep -= unclear
    slots = {k: old[k] for k in keep}
    # On follow-ups reject IDs copied from another turn, and dependent fields from a
    # discarded scope. Numeric values must be grounded in this turn.
    for key, value in result.slots.model_dump(exclude_none=True).items():
        if key in explicit or key in unclear or stopped or key in IDENTIFIERS:
            continue
        if prior and (key in ("requested_amount_minor", "quantity") or order_changed
                      or item_changed or switched or multi or (supplement and key in old)
                      or getattr(result.slot_sources, key) != SlotSource.USER_STATED):
            continue
        slots[key] = value
        keep.discard(key)
    slots.update(explicit)
    for key in unclear:
        slots.pop(key, None)
    if unclear and not stopped:
        hint = "请确认正确的" + "、".join(LABELS[k] for k in sorted(unclear)) + "。"
    inherited = sorted(keep - explicit.keys())
    sources = SlotSources(**{k: (SlotSource.CONTEXT_INFERRED if k in inherited else
                                 SlotSource.USER_STATED if k in explicit else getattr(result.slot_sources, k))
                             if k in slots else None for k in LABELS})
    missing = [k for k in result.missing_slots if k not in slots]
    missing.extend(sorted(unclear - set(missing)))
    if "order_id" not in slots and "order_id" not in missing and intent != Intent.COMPLAINT:
        missing.append("order_id")
    merged = result.model_copy(update={
        "intent": intent, "slots": ExtractedSlots(**slots),
        "slot_sources": sources, "missing_slots": missing,
    })
    meta = {"inherited_slots": inherited, "corrected_slots": sorted(
        k for k in explicit if k in old and old[k] != explicit[k]),
        "order_changed": order_changed, "intent_switched": switched, "dialogue_hint": hint}
    if side:
        meta.update(pause_draft=True, keep_paused=True)
    elif (prior.get("paused") and not stopped and not NEGATE.search(text)
          and intent in (Intent.STATUS_QUERY, Intent.UNKNOWN)):
        meta["keep_paused"] = True
    return merged, meta

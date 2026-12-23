# -*- coding: utf-8 -*-
"""V4 九节点工作流：独立检索、候选提案、确定性验证与安全执行。"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from functools import partial

from langgraph.graph import END, START, StateGraph

from app.domain.canonical import payload_hash
from app.domain.reason_codes import REASON_SIGNALS
from app.domain.schemas import DecisionProposal
from app.graph import nodes
from app.graph.deps import Deps
from app.graph.retry import build_node_retry_policy
from app.graph.state import AgentState
from app.domain.enums import INTENT_ALLOWED_ACTIONS, Intent, normalize_category
from app.policy.engine import PolicyEngine
from app.policy.repository import InMemoryRuleRepository
from app.policy.facts import claim_time_facts, enrich_facts, parse_ts
from app.policy.library import load_clauses, load_rules

RESPOND = "response_composer"
PROMPT_VERSION_DECISION = "decision-v4.0"
WRITE_ACTIONS = {"REQUEST_REFUND_ONLY", "REQUEST_RETURN_REFUND", "INTERCEPT_PARCEL",
                 "CREATE_RESHIPMENT", "EXPEDITE_DELIVERY"}


def _policy_metadata() -> list[dict]:
    rules = []
    for rule in load_rules():
        rules.append({
            "required_clause_ids": list(rule.required_clause_ids),
            "allowed_actions": list(rule.allowed_actions),
            "policy_cap_minor": rule.amount_cap_minor,
            "scope": rule.scope,
            "decision": rule.decision,
            "rule_id": rule.rule_id,
            "status": rule.status,
            "effective_from": rule.effective_from,
            "effective_to": rule.effective_to,
        })
    return rules


def _facts_snapshot(state: dict) -> dict:
    order = dict(state.get("order_snapshot") or {})
    order["category"] = normalize_category(order.get("category"))
    claim_at = state.get("claim_at") or _now()
    return enrich_facts({
        "order": order,
        "logistics": state.get("logistics_snapshot") or {},
        "finance": {** (state.get("finance_snapshot") or {}),
                    "requested_amount_minor": (state.get("decision_proposal") or {}).get("amount_minor")},
        "claim": {"reason_code": (state.get("slots") or {}).get("reason_code"),
                  "quantity": (state.get("slots") or {}).get("quantity"),
                  **claim_time_facts(delivered_at=order.get("delivered_at"), claim_at=claim_at)},
        "intent": ((state.get("intent_result") or {}).get("intent") or "UNKNOWN"),
    })


def _rule_effective(rule, as_of: str) -> bool:
    now = parse_ts(as_of)
    if now is None:
        return False
    if rule.status != "PUBLISHED":
        return False
    start, end = parse_ts(rule.effective_from), parse_ts(rule.effective_to)
    return not ((start and now < start) or (end and now > end))


def _matched_policy_rules(state: dict, proposal: dict, bundle: dict) -> list:
    facts = _facts_snapshot(state)
    as_of = bundle.get("as_of") or state.get("claim_at") or _now()
    cited = set(proposal.get("evidence_ids") or [])
    available = {item.get("clause_id") for item in bundle.get("items", [])}
    out = []
    for rule in load_rules():
        if not _rule_effective(rule, as_of):
            continue
        required = set(rule.required_clause_ids)
        if rule.decision != "ALLOW" or not required.intersection(cited):
            continue
        if rule.tenant_scope != state.get("tenant_id"):
            continue
        if not set(rule.allowed_actions).intersection({proposal.get("action")}):
            continue
        if not rule.matches(facts):
            continue
        if not required.issubset(available):
            continue
        out.append(rule)
    return out


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


async def policy_retrieval(state, deps: Deps) -> dict:
    """混合检索。退货另补齐适用规则引用的原文，仍由决策校验独立授权。"""
    query = " ".join(nodes._latest_user_text({"messages": [m]}) for m in state.get("messages", [])[-4:])
    intent = (state.get("intent_result") or {}).get("intent")
    order = state.get("order_snapshot") or {}
    if intent == "REFUND_ONLY" and order.get("status") == "PAID_UNSHIPPED":
        # The OMS status supplies the policy context even on a bare order-number reply.
        query = "仅退款 未发货 取消订单 退款"
    elif state.get("dialogue"):
        reason = (state.get("slots") or {}).get("reason_code")
        keyword = REASON_SIGNALS.get(reason, ("",))[0]
        query = f"{nodes.INTENT_LABELS.get(intent, '')} {keyword} {nodes._latest_user_text(state)}"
    filters = {"category": (state.get("order_snapshot") or {}).get("category")}
    try:
        chunks, diagnostics = await deps.retriever.discover_ex(
            tenant_id=state["tenant_id"], query=query or "售后", filters=filters, history=[])
        as_of = state.get("claim_at") or _now()
        fetched = {chunk.clause_id: chunk for chunk in chunks}
        if intent == "RETURN_REFUND" and fetched:
            facts = _facts_snapshot(state)
            required = {cid for rule in load_rules()
                        if rule.tenant_scope == state["tenant_id"] and _rule_effective(rule, as_of)
                        and "REQUEST_RETURN_REFUND" in rule.allowed_actions and rule.matches(facts)
                        for cid in rule.required_clause_ids}
            missing = sorted(required - fetched.keys())
            if missing:
                for chunk in await deps.retriever.clauses.fetch_many(state["tenant_id"], missing, as_of):
                    fetched.setdefault(chunk.clause_id, chunk)
        group_exceptions: dict[str, list] = {}
        for group_id in {chunk.clause_group_id for chunk in fetched.values() if chunk.clause_group_id}:
            group_exceptions[group_id] = list(await deps.retriever.clauses.fetch_group(
                state["tenant_id"], group_id, as_of))
            for chunk in group_exceptions[group_id]:
                fetched.setdefault(chunk.clause_id, chunk)
    except Exception as exc:
        return await _safe_policy_failure(state, deps, "ERROR", type(exc).__name__)

    versions = sorted({chunk.version for chunk in fetched.values() if chunk.version})
    orphan_exceptions = [chunk.clause_id for chunk in fetched.values()
                         if chunk.is_exception and not chunk.clause_group_id]
    status = ("INSUFFICIENT" if not fetched else
              "CONFLICT" if orphan_exceptions else
              "STALE" if len(versions) > 1 else "OK")
    items = [{
        "clause_id": chunk.clause_id, "document_id": chunk.doc_id,
        "policy_version": chunk.version, "content": chunk.text,
        "source_ref": chunk.doc_id, "clause_group_id": chunk.clause_group_id,
        "is_exception": chunk.is_exception,
    } for chunk in fetched.values()]
    metadata = _policy_metadata()
    # Independent manifest: a failed or truncated group lookup must not look complete.
    groups = {item["clause_group_id"] for item in items if item["clause_group_id"]}
    catalog = [c for c in load_clauses() if c.version in versions and c.clause_group_id in groups]
    required_exception_ids = sorted({c.clause_id for c in catalog if c.is_exception})
    resolved_exception_ids = sorted({c.clause_id for c in fetched.values() if c.is_exception})
    known_groups = {c.clause_group_id for c in catalog}
    if not groups.issubset(known_groups) or required_exception_ids != resolved_exception_ids:
        exception_status = "PARTIAL"
    else:
        exception_status = "COMPLETE" if required_exception_ids else "NO_EXCEPTIONS"
    for item in items:
        item["supports_actions"] = sorted({
            action for rule in metadata
            if item["clause_id"] in rule["required_clause_ids"]
            for action in rule["allowed_actions"]})
        caps = [rule["policy_cap_minor"] for rule in metadata
                if item["clause_id"] in rule["required_clause_ids"]
                and rule["policy_cap_minor"] is not None]
        item["policy_cap_minor"] = min(caps) if caps else None
    bundle = {"status": status, "items": items,
              "policy_version": versions[0] if len(versions) == 1 else None,
              "as_of": as_of, "query_trace": [{"query": query, "filters": filters}],
              "retrieval_diagnostics": diagnostics,
              "exception_metadata_status": exception_status,
              "required_exception_ids": required_exception_ids,
              "resolved_exception_ids": resolved_exception_ids}
    out = {"retrieval_bundle": bundle, "evidence_status": status}
    if status in ("INSUFFICIENT", "CONFLICT", "STALE", "ERROR") or exception_status == "PARTIAL":
        out["manual_review_task_id"] = await _ensure_policy_review(
            state, deps, bundle, "EXCEPTION_COVERAGE_INCOMPLETE" if exception_status == "PARTIAL" else status)
        out["public_status"] = "PROCESSING"
        if exception_status == "PARTIAL" and status == "OK":
            out["evidence_status"] = "INSUFFICIENT"
            out["error_code"] = "EXCEPTION_COVERAGE_INCOMPLETE"
    if (out["evidence_status"] == "OK" and
            (state.get("intent_result") or {}).get("speech_act") == "ELIGIBILITY_QUERY"):
        out.update(await nodes.policy_engine(state, deps))
    return out


async def _safe_policy_failure(state, deps: Deps, status: str, error: str):
    bundle = {"status": status, "items": [], "retrieval_diagnostics": {"error": error}}
    try:
        task_id = await _ensure_policy_review(state, deps, bundle, status)
        return {"retrieval_bundle": bundle, "evidence_status": status,
                "manual_review_task_id": task_id, "public_status": "PROCESSING",
                "error_code": "POLICY_RETRIEVAL_FAILED"}
    except Exception:
        return {"retrieval_bundle": bundle, "evidence_status": status,
                "error_code": "POLICY_REVIEW_TASK_PERSIST_FAILED",
                "public_status": "FAILED"}


async def _ensure_policy_review(state, deps: Deps, bundle: dict, reason_code: str) -> str:
    return await deps.persistence.ensure_policy_review_task(
        tenant_id=state["tenant_id"], ticket_id=state["ticket_id"],
        thread_id=state.get("thread_id"), policy_version=bundle.get("policy_version"),
        reason_code=reason_code, retrieval_bundle=bundle,
        facts_snapshot={"order": state.get("order_snapshot"),
                        "finance": state.get("finance_snapshot")})


async def llm_decision(state, deps: Deps) -> dict:
    """基于事实和检索证据生成强类型候选方案；失败安全降级为 MANUAL。"""
    if deps.llm is None:
        proposal = DecisionProposal(decision="MANUAL", reason_code="LLM_DISABLED",
                                    missing_fields=["LLM_UNAVAILABLE"])
        return {"decision_proposal": proposal.model_dump(mode="json"), "error_code": "LLM_DISABLED"}

    bundle = state.get("retrieval_bundle") or {}
    evidence = bundle.get("items") or []
    user = {
        "message": nodes._latest_user_text(state),
        "intent": (state.get("intent_result") or {}).get("intent"),
        "facts": {"order": state.get("order_snapshot") or {},
                  "finance": state.get("finance_snapshot") or {},
                  "slots": state.get("slots") or {}},
        "evidence": [{"id": item.get("clause_id"), "text": item.get("content"),
                      "is_exception": item.get("is_exception")} for item in evidence],
        "evidence_ids": [item.get("clause_id") for item in evidence],
        "action_whitelist": sorted(WRITE_ACTIONS),
    }
    try:
        proposal, audit = await deps.llm.structured(
            messages=[{"role": "system", "content": deps.prompts.get("decision_proposal", "")},
                      {"role": "user", "content": json.dumps(user, ensure_ascii=False, default=str)}],
            schema_model=DecisionProposal, prompt_version=PROMPT_VERSION_DECISION, temperature=0.0)
        await deps.persistence.record_llm_call(
            tenant_id=state["tenant_id"], ticket_id=state.get("ticket_id"),
            run_id=state.get("run_id"), trace_id=state.get("trace_id"), node="llm_decision",
            model=audit.get("model") or deps.settings.llm_model, prompt_version=PROMPT_VERSION_DECISION, status="SUCCESS",
            request_hash=audit.get("request_hash"), response_hash=audit.get("response_hash"),
            input_tokens=(audit.get("usage") or {}).get("prompt_tokens"),
            output_tokens=(audit.get("usage") or {}).get("completion_tokens"),
            latency_ms=audit.get("latency_ms"))
        return {"decision_proposal": proposal.model_dump(mode="json")}
    except Exception as exc:
        proposal = DecisionProposal(decision="MANUAL", reason_code="LLM_DECISION_FAILED",
                                    missing_fields=["LLM_UNAVAILABLE"])
        await deps.persistence.record_llm_call(
            tenant_id=state["tenant_id"], ticket_id=state.get("ticket_id"),
            run_id=state.get("run_id"), trace_id=state.get("trace_id"), node="llm_decision",
            model=deps.settings.llm_model, prompt_version=PROMPT_VERSION_DECISION, status="ERROR",
            error_code=type(exc).__name__)
        return {"decision_proposal": proposal.model_dump(mode="json"),
                "error_code": "LLM_DECISION_FAILED"}


async def decision_guard(state, deps: Deps) -> dict:
    """先确定性验证候选方案，再执行风控；不读取旧 policy_decision。"""
    proposal = state.get("decision_proposal") or {}
    bundle = state.get("retrieval_bundle") or {}
    order = state.get("order_snapshot") or {}
    finance = state.get("finance_snapshot") or {}
    slots = state.get("slots") or {}
    evidence_ids = {item.get("clause_id") for item in bundle.get("items", [])}
    matched_rules = _matched_policy_rules(state, proposal, bundle)

    if proposal.get("decision") == "NEED_INFO":
        return _validation_result(state, "NEED_INFO", [], None, ["NEED_INFO"])
    if proposal.get("decision") == "DENY":
        return _validation_result(state, "REJECTED", [], None,
                                  [proposal.get("reason_code") or "REJECTED"])
    if proposal.get("decision") != "ALLOW":
        return await _manual_review(state, deps, ["POLICY_REVIEW"])

    action = proposal.get("action")
    order_id = proposal.get("order_id") or slots.get("order_id") or order.get("order_id")
    reasons: list[str] = []
    if action not in WRITE_ACTIONS:
        reasons.append("ACTION_NOT_ALLOWED")
    if not order_id or order_id != order.get("order_id") or slots.get("order_id", order_id) != order_id:
        reasons.append("ORDER_ID_MISMATCH")
    if (state.get("intent_result") or {}).get("intent") not in (
            "REFUND_ONLY", "RETURN_REFUND", "INTERCEPT_REFUND", "RESHIPMENT", "EXPEDITE"):
        reasons.append("INTENT_NOT_EXECUTABLE")
    elif action not in INTENT_ALLOWED_ACTIONS.get((state.get("intent_result") or {}).get("intent"), ()):
        reasons.append("ACTION_NOT_ALLOWED")
    if [item for item in proposal.get("evidence_ids", []) if item not in evidence_ids]:
        reasons.append("EVIDENCE_NOT_FOUND")
    if not proposal.get("evidence_ids"):
        reasons.append("EVIDENCE_INCOMPLETE")
    matched_actions = sorted({supported for rule in matched_rules
                              for supported in rule.allowed_actions})
    if action and not matched_actions and not [eid for eid in proposal.get("evidence_ids", [])
                                                if eid in evidence_ids]:
        reasons.append("EVIDENCE_NOT_FOUND")
    elif action and not matched_actions:
        # A missing companion clause cannot prove the user is ineligible.
        cited = set(proposal.get("evidence_ids") or [])
        missing = any(
            rule.tenant_scope == state["tenant_id"] and action in rule.allowed_actions
            and cited.intersection(rule.required_clause_ids)
            and not set(rule.required_clause_ids).issubset(evidence_ids)
            for rule in load_rules())
        reasons.append("EVIDENCE_INCOMPLETE" if missing else "POLICY_ACTION_NOT_SUPPORTED")
    if action and matched_actions and action not in matched_actions:
        reasons.append("POLICY_ACTION_NOT_SUPPORTED")
    exception_status = bundle.get("exception_metadata_status")
    if exception_status not in ("NO_EXCEPTIONS", "COMPLETE"):
        reasons.append("EXCEPTION_METADATA_UNKNOWN")
    if proposal.get("amount_minor") is not None:
        balance = finance.get("refundable_balance_minor")
        if balance is None or not (0 < proposal["amount_minor"] <= int(balance)):
            reasons.append("AMOUNT_EXCEEDS_REFUNDABLE")
    if action in ("REQUEST_REFUND_ONLY", "REQUEST_RETURN_REFUND") and proposal.get("amount_minor") is None:
        reasons.append("AMOUNT_MISSING")
    if bundle.get("status") != "OK":
        reasons.append("POLICY_STATUS_NOT_OK")

    # 明确、可证明的资格/事实拒绝优先；证据与例外不确定才转后台核实。
    deterministic_rejects = {"ACTION_NOT_ALLOWED", "ORDER_ID_MISMATCH", "INTENT_NOT_EXECUTABLE",
                             "AMOUNT_EXCEEDS_REFUNDABLE", "AMOUNT_MISSING",
                             "POLICY_ACTION_NOT_SUPPORTED"}
    if deterministic_rejects.intersection(reasons):
        return _validation_result(state, "REJECTED", [], None, reasons)

    if reasons:
        status = "MANUAL" if any(code.startswith(("EVIDENCE", "EXCEPTION", "POLICY_STATUS")) for code in reasons) else "REJECTED"
        result = _validation_result(state, status, [], None, reasons)
        if status == "MANUAL":
            return await _manual_review(state, deps, reasons, result)
        return result

    if action in nodes.REFUND_ACTIONS and slots.get("requested_amount_minor") is not None:
        if proposal.get("amount_minor") != slots["requested_amount_minor"]:
            return {**_validation_result(state, "NEED_INFO", [], None, ["REQUEST_AMOUNT_MISMATCH"]),
                    "response_text_hint": "申请金额和当前处理方案不一致，请确认您希望退款的金额。"}
    if action in (*nodes.REFUND_ACTIONS, "CREATE_RESHIPMENT"):
        sku, line = slots.get("sku_id"), slots.get("order_line_id")
        if sku or line:
            matches = [row for row in order.get("lines", [])
                       if (not sku or row.get("sku_id") == sku)
                       and (not line or row.get("order_line_id") == line)]
            if len(matches) != 1 or proposal.get("sku_ids") != [matches[0].get("sku_id")]:
                return {**_validation_result(state, "NEED_INFO", [], None, ["REQUEST_ITEM_MISMATCH"]),
                        "response_text_hint": "商品与订单或方案不一致，请确认您要处理的商品编号。"}

    # Apply the same denial precedence, missing-fact checks and scope rules as V3.
    facts = _facts_snapshot(state)
    as_of = bundle.get("as_of") or state.get("claim_at") or _now()
    verdict = PolicyEngine(InMemoryRuleRepository(load_rules())).decide(
        tenant_id=state["tenant_id"], intent=Intent(facts["intent"]), facts=facts,
        as_of=as_of, scope={"category": facts["order"]["category"]})
    if verdict.decision == "DENY":
        reason = "OVER_POLICY_CAP" if verdict.reason_code == "AMOUNT_EXCEEDS_POLICY_LIMIT" else verdict.reason_code
        return _validation_result(state, "REJECTED", [], None, [reason])
    if verdict.decision == "NEED_INFO":
        return _validation_result(state, "NEED_INFO", [], None, [verdict.reason_code])
    threshold_review = verdict.reason_code == "AMOUNT_EXCEEDS_AUTO_THRESHOLD"
    if verdict.decision != "ALLOW" and not threshold_review:
        return await _manual_review(state, deps, [verdict.reason_code])
    matched_rules = [rule for rule in matched_rules if rule.rule_id in verdict.rule_ids]
    if not matched_rules:
        return await _manual_review(state, deps, ["WINNING_RULE_EVIDENCE_MISSING"])
    if (bundle.get("policy_version") != verdict.policy_version or
            any(item.get("policy_version") != verdict.policy_version for item in bundle["items"])):
        return await _manual_review(state, deps, ["POLICY_VERSION_MISMATCH"])
    refund = action in nodes.REFUND_ACTIONS
    amount = proposal.get("amount_minor") if refund else None
    if not refund and proposal.get("amount_minor") is not None:
        return _validation_result(state, "REJECTED", [], None, ["UNEXPECTED_AMOUNT"])
    validated = _validation_result(state, "VERIFIED", [action], amount, [])
    balance = int(finance.get("refundable_balance_minor") or 0)
    hard = [r.amount_cap_minor for r in matched_rules
            if r.cap_type == "POLICY_LIMIT" and r.amount_cap_minor is not None]
    limits = [r.amount_cap_minor for r in matched_rules
              if r.cap_type == "AUTO_EXEC_THRESHOLD" and r.amount_cap_minor is not None]
    policy_cap = min(hard) if hard else None
    auto_cap = min([deps.settings.risk_auto_approval_cap_minor, *limits])
    if refund and policy_cap is not None and amount > policy_cap:
        return _validation_result(state, "REJECTED", [], None, ["OVER_POLICY_CAP"])
    # No configured amount rule requires review, never implicit auto-approval.
    if refund and not hard and not limits:
        auto_cap = 0
    amount_status = "REVIEW" if refund and amount > auto_cap else "VERIFIED"
    validated["validated_decision"].update({
        "amount_cap_minor": policy_cap if policy_cap is not None else balance, "refundable_balance_minor": balance,
        "policy_cap_minor": policy_cap, "auto_approval_cap_minor": auto_cap,
        "amount_validation_status": amount_status,
        "matched_scope_ids": [rule.rule_id for rule in matched_rules],
        "validated_evidence_ids": proposal.get("evidence_ids") or []})
    decision_id = await deps.persistence.record_policy_decision(
        policy_decision_id=None, tenant_id=state["tenant_id"], ticket_id=state["ticket_id"],
        decision="ALLOW", reason_code=verdict.reason_code,
        rule_ids=[rule.rule_id for rule in matched_rules] or ["V4_VALIDATED"],
        required_clause_ids=proposal.get("evidence_ids") or [],
        amount_cap_minor=policy_cap, policy_version=(state.get("retrieval_bundle") or {}).get("policy_version"),
        time_basis="claim_at", as_of=as_of,
        scope={"source": "v4_decision_guard"}, trace={"source": "V4", "validation": validated})
    validated["validated_decision"]["decision_id"] = decision_id
    plan = {"order_id": order_id, "actions": [{"action": action, "order_id": order_id,
            "sku_ids": proposal.get("sku_ids") or [], "requested_amount_minor": amount}]}
    validated["action_plan"] = plan
    return validated


async def prepare_and_authorize(state, deps: Deps) -> dict:
    """Freeze the actual quote and plan before entering an interruptible review."""
    update = await decision_guard(state, deps)
    decision = update.get("validated_decision") or {}
    if decision.get("validation_status") != "VERIFIED":
        return update
    adapter = {"policy_decision_id": decision["decision_id"], "decision": "ALLOW",
               "policy_version": decision["policy_version"], "authorized_actions": update["validated_actions"]}
    prepared = await nodes.action_preparation({**state, **update, "policy_decision": adapter}, deps)
    if prepared.get("error_code"):
        return {**update, **prepared, "submit_status": "BLOCKED"}
    if (decision["validated_amount_minor"] is not None and
            prepared.get("quote_amount_minor") != decision["validated_amount_minor"]):
        return {**update, **prepared, "submit_status": "BLOCKED", "error_code": "QUOTE_AMOUNT_MISMATCH"}
    decision["frozen_plan_hash"] = prepared["plan_hash"]
    decision["action_plan_hash"] = payload_hash(update["action_plan"])
    decision["frozen_quote_id"] = prepared.get("quote_id")
    risk = await nodes.risk_authorization({**state, **update, **prepared}, deps)
    authorization = {"AUTO_APPROVE": "AUTO", "REVIEW": "REVIEW", "DENY": "DENY",
                     "MANUAL": "MANUAL", "NEED_INFO": "MANUAL"}[risk["risk_decision"]]
    return {**update, **prepared, **risk, "risk_result": {
        "authorization": authorization, "reason_codes": risk["risk_reason_codes"],
        "strategy_version": "risk-rules-v1"}}


def _validation_result(state, status, actions, amount, reasons) -> dict:
    result = {"validation_status": status, "authorized_actions": actions,
              "validated_amount_minor": amount,
              "evidence_ids": (state.get("decision_proposal") or {}).get("evidence_ids", []),
              "facts_version": state.get("facts_version"),
              "policy_version": (state.get("retrieval_bundle") or {}).get("policy_version"),
              "failure_reasons": reasons}
    return {"validated_decision": result, "validation_result": result,
            "validated_actions": actions, "validated_amount_minor": amount}


async def _manual_review(state, deps: Deps, reasons, base=None):
    task_id = await _ensure_policy_review(state, deps, state.get("retrieval_bundle") or {},
                                          reasons[0] if reasons else "POLICY_REVIEW")
    out = base or _validation_result(state, "MANUAL", [], None, reasons)
    return {**out, "manual_review_task_id": task_id, "public_status": "PROCESSING"}


async def safe_execution(state, deps: Deps) -> dict:
    validated = state.get("validated_decision") or {}
    blocked = {"submit_status": "BLOCKED", "command_ids": []}
    if validated.get("validation_status") != "VERIFIED":
        return {**blocked, "error_code": "V4_VALIDATION_REQUIRED"}
    risk = (state.get("risk_result") or {}).get("authorization")
    if risk not in ("AUTO", "REVIEW") or (risk == "REVIEW" and state.get("approval_status") != "APPROVED"):
        return {**blocked, "error_code": "V4_AUTHORIZATION_REQUIRED"}
    expected = "AUTO_APPROVE" if risk == "AUTO" else "REVIEW"
    actions = nodes._write_actions(state)
    if (not state.get("plan_id") or not state.get("risk_decision_id")
            or not actions or actions != validated.get("authorized_actions")
            or state.get("risk_decision") != expected
            or state.get("risk_by_action") != {a: expected for a in actions}
            or validated.get("validated_amount_minor") != state.get("quote_amount_minor")):
        return {**blocked, "error_code": "V4_AUTHORIZATION_REQUIRED"}
    if (validated.get("action_plan_hash") != payload_hash(state.get("action_plan"))
            or validated.get("frozen_plan_hash") != state.get("plan_hash")
            or validated.get("frozen_quote_id") != state.get("quote_id")):
        return {**blocked, "error_code": "V4_PLAN_CHANGED"}
    if risk == "REVIEW":
        if not state.get("approval_id"):
            return {**blocked, "error_code": "V4_AUTHORIZATION_REQUIRED"}
        record = await deps.persistence.load_and_verify_approval(
            tenant_id=state["tenant_id"], approval_id=state["approval_id"])
        if (record.get("status") != "APPROVED" or record.get("expired")
                or any(record.get(k) != state.get(k) for k in ("ticket_id", "plan_hash", "plan_id", "quote_id"))):
            return {**blocked, "error_code": "V4_APPROVAL_MISMATCH"}
    guarded = await nodes.pre_execution_guard(state, deps)
    if guarded.get("error_code"):
        return {**guarded, **blocked}
    submitted = await nodes.command_submitter(state, deps)
    return {**submitted, "submit_status": "PERSISTED" if submitted.get("command_ids") else "BLOCKED"}


def route_after_retrieval(state) -> str:
    status = state.get("evidence_status")
    if status in ("INSUFFICIENT", "CONFLICT", "STALE", "ERROR"):
        return "manual"
    if (state.get("intent_result") or {}).get("speech_act") == "ELIGIBILITY_QUERY":
        return "respond"
    return "decision"


def route_after_guard(state) -> str:
    result = state.get("validated_decision") or {}
    risk = (state.get("risk_result") or {}).get("authorization")
    if result.get("validation_status") != "VERIFIED":
        return "respond"
    if risk not in ("AUTO", "REVIEW"):
        return "respond"
    if risk == "REVIEW":
        return "hitl"
    return "execute"


def route_after_execution(state) -> str:
    if state.get("submit_status") == "PERSISTED":
        return "verify"
    return "respond"


def build_v4_graph(deps: Deps, checkpointer=None):
    """注册 9 个 V4 图节点；底层安全服务复用既有实现。"""
    g = StateGraph(AgentState)

    def add(name, fn):
        retry = build_node_retry_policy(deps.settings) if name in ("policy_retrieval", "llm_decision") else None
        g.add_node(name, partial(fn, deps=deps), retry_policy=retry)

    add("intent_guardrail", nodes.intent_guardrail)
    add("context_aggregator", nodes.context_aggregator)
    add("policy_retrieval", policy_retrieval)
    add("llm_decision", llm_decision)
    add("decision_guard", prepare_and_authorize)
    add("hitl_review", nodes.hitl_review)
    add("safe_execution", safe_execution)
    add("result_verifier", nodes.result_verifier)
    add(RESPOND, nodes.response_composer)

    g.add_edge(START, "intent_guardrail")
    g.add_conditional_edges("intent_guardrail", nodes.route_after_intent,
                            {"aggregate": "context_aggregator", "clarify": RESPOND,
                             "deny": RESPOND, "manual": RESPOND, "readonly": "context_aggregator"})
    g.add_conditional_edges("context_aggregator", nodes.route_after_context,
                            {"policy": "policy_retrieval", "respond": RESPOND, "clarify": RESPOND,
                             "deny": RESPOND, "manual": RESPOND})
    g.add_conditional_edges("policy_retrieval", route_after_retrieval,
                            {"decision": "llm_decision", "respond": RESPOND, "manual": RESPOND})
    g.add_edge("llm_decision", "decision_guard")
    g.add_conditional_edges("decision_guard", route_after_guard,
                            {"execute": "safe_execution", "hitl": "hitl_review", "respond": RESPOND})
    g.add_conditional_edges("hitl_review", nodes.route_after_hitl,
                            {"guard": "safe_execution", "deny": RESPOND})
    g.add_conditional_edges("safe_execution", route_after_execution,
                            {"verify": "result_verifier", "respond": RESPOND})
    g.add_edge("result_verifier", RESPOND)
    g.add_edge(RESPOND, END)
    return g.compile(checkpointer=checkpointer)

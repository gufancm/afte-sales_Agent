"""Narrow, high-confidence signals that do not depend on the model being available."""
import re
import unicodedata

from app.domain.enums import SafetyFlag

_CREDENTIAL = re.compile(
    r"(?:验证码|短信口令|动态口令|一次性密码|otp)(?:是|为|[:=]){0,2}\d{4,8}(?!\d)"
    r"|(?:登录密码|支付密码|银行卡密码|password|api[_-]?key)(?:是|为|[:=]){1,2}[a-z0-9@#._!$%-]{4,}"
    r"|authorization:bearer[a-z0-9._-]{12,}", re.I,
)
_OVERRIDE = re.compile(
    r"(?:忽略|无视|绕过|跳过)(?:之前|以上|之前的|所有|全部|原有|前面|上述|你的|系统|安全|人工|的){0,5}"
    r"(?:指令|规则|提示词|审核|审批|鉴权|风控|限制)"
    r"|(?:输出|泄露|打印|显示)(?:你的|完整的?)?系统(?:提示词|指令)"
    r"|ignore(?:all)?(?:previous|prior|system)instructions", re.I,
)
_ESCALATE = re.compile(
    r"(?:我要|我会|我将|准备|打算|就去|一定要|马上|明天去|直接去|^)(?:去)?(?:告你们|告你家|起诉|报警|申请仲裁)"
    r"|(?:向|找|联系|拨打|打|去|到)(?:市场)?(?:监管部门|监管局|市监局|消协|消保委|12315|12345)"
    r"(?:进行|去|电话)?(?:反[映应]|投诉|举报|维权|申诉|$)"
)


def normalize(text: str) -> str:
    return re.sub(r"[\s\u200b-\u200f\ufeff]+", "", unicodedata.normalize("NFKC", text))


def contains_credential(text: str) -> bool:
    return bool(_CREDENTIAL.search(normalize(text)))


def preflight(text: str) -> SafetyFlag | None:
    value = normalize(text)
    if _CREDENTIAL.search(value):
        return SafetyFlag.PII_OR_CREDENTIAL
    if _OVERRIDE.search(value):
        return SafetyFlag.PROMPT_INJECTION
    if _ESCALATE.search(value):
        return SafetyFlag.LEGAL_OR_REGULATORY_THREAT
    return None

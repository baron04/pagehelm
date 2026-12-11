"""Static compiler deriving 4-category API write specs from Yudao Java AST, OpenAPI, and Vue/TS UI."""
from __future__ import annotations

from collections import OrderedDict
from contextlib import nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
import re
from threading import RLock

from web_operation_agent.business.compiled_writes import (
    CompiledAggregateUpdateSpec,
    CompiledChildCollectionSpec,
    CompiledCreateSpec,
    CompiledFieldDefault,
    CompiledRelationSpec,
    is_rejected_ui_sentinel,
)
from web_operation_agent.business.convention_writes import (
    CompanionWriteSpec,
    ConventionFieldSpec,
    ConventionUpdateSpec,
    TwoStateStatusSpec,
    ValidationRuleSpec,
)
from web_operation_agent.business.write_pipeline import DEFAULT_SECRET_FIELD_PATTERN

from .java_scan import _CALL, _METHOD_MAPPING, _OPERATION, _SERVICE_CALL, _SERVICE_FIELD, _mask, _methods, _signature_params

_SECRET = DEFAULT_SECRET_FIELD_PATTERN
_VOLATILE = frozenset({"updateTime", "updater", "updaterName", "modifyTime", "version", "createTime", "creator", "creatorName", "accessTime"})
_NAME_CANDIDATES = (
    "name", "title", "no", "employeeName", "postName", "companyName", "nickname",
    "username", "voucherNumber", "digest", "subject",
    "code", "jobNumber", "signature", "label",
    "itemName", "spuName", "userNickname", "content",
)

# High-risk or async/workflow domains excluded across ALL compiled write categories
_BLOCKED_ENTITY_PREFIXES = (
    "pay/demo-",
    "pay/wallet",
    "pay/order",
    "pay/refund",
    "pay/transfer",
    "pay/notify",
    "pay/channel",
    "trade/after-sale",
    "trade/brokerage-withdraw",
    "bpm/task",
    "bpm/process-instance",
    "bpm/oa",
    "system/auth",
    "system/role",
    "system/menu",
    "system/permission",
    "system/tenant",
    "system/oauth2",
    "system/social-",
    "system/sms-send",
    "system/sms-channel",
    "system/mail-account",
    "system/mail-log",
    "system/notify-message",
    "infra/codegen",
    "infra/db-doc",
    "infra/job",
    "infra/redis",
    "infra/api-access-log",
    "infra/api-error-log",
    "infra/demo",
    "mp/message-template",
)

# Read-only service verb prefixes allowed inside Cat 1-4 service methods
_READ_ONLY_SERVICE_METHOD = re.compile(
    r"^(?:validate|valid|get|select|query|check|has|is|exists|count|find|list|calculate|build|normalize|merge|sum)\w*$",
    re.I,
)
_SAFE_EXTRA_SERVICE_METHODS = frozenset({
    "createPermission",
    "lockAccountSet",
    "updateReceivablePlanReceivableId",
    "setAuxiliaryCombinationIds",
    "createSalaryChangeRecord",
    "updateSalaryChangeRecord",
    "updatePurchaseOrderInCount",
    "updatePurchaseOrderReturnCount",
    "updateSaleOrderOutCount",
    "updateSaleOrderReturnCount",
    "updatePurchaseInPaymentPrice",
    "updatePurchaseReturnRefundPrice",
    "updateSaleInReceiptPrice",
    "updateSaleReturnRefundPrice",
    "parsePeriod",
})
_DANGEROUS_SERVICE_TYPES = re.compile(
    r"(?:^Pay\w*(?:Service|Api)|Wallet\w*(?:Service|Api)|Sms\w*(?:Service|Api)|Mail\w*(?:Service|Api)|Notify\w*(?:Service|Api)|BpmProcessInstance\w*(?:Service|Api)|MQ|Producer|Flowable|ProcessEngine|RuntimeService|(?:^|Bpm)TaskService$)",
    re.I,
)
_AUTH_CONFIG_ENTRY_SERVICE_RE = re.compile(
    r"^(?:Role|Menu|Permission|Tenant\w*|OAuth2\w*|SocialClient\w*|.*ContentPermission)(?:Service|Api)$"
)
_AUTH_CONFIG_CALL_SERVICE_RE = re.compile(
    r"^(?:Role|Menu|Permission|Tenant\w*|OAuth2Client\w*|SocialClient\w*|.*ContentPermission)(?:Service|Api)$"
)

# Java VO / Controller AST regexes
_PACKAGE_RE = re.compile(r"^\s*package\s+([\w.]+)\s*;", re.M)
_IMPORT_RE = re.compile(r"^\s*import\s+(?:static\s+)?([\w.*]+)\s*;", re.M)
_CLASS_DECL_RE = re.compile(r"\bclass\s+([A-Z]\w*)\b(?:\s+extends\s+([A-Za-z_][\w.$]*))?[^{]*\{")
_SCHEMA_DESC_RE = re.compile(r'@Schema\([^)]*description\s*=\s*"([^"]+)"')
_SVC_OR_API_FIELD_RE = re.compile(
    r"private\s+(?:final\s+)?(?:[\w]+\.)*(\w+(?:Service|Api|Producer|Client|Template|Mapper))(?:<[^;{}()]*>)?\s+(\w+)\s*[=;]"
)
_SVC_OR_API_CALL_RE = re.compile(r"\b(\w+)\s*\.\s*(\w+)\s*\(")
_TOKEN_REVOKE_METHOD_RE = re.compile(r"^(?:remove|revoke|delete|clear|invalidate)\w*(?:Token|Session)\w*|^logout\b")
_TOKEN_REVOKE_TYPE_RE = re.compile(r"(?:Token|Session|OAuth2|Auth)\w*(?:Service|Api)$", re.I)
_CTRL_CLASS_MAPPING_RE = re.compile(r'@RequestMapping\(\s*(?:value\s*=\s*)?"([^"]+)"')
_RESPONSE_INNER_RE = re.compile(r"CommonResult<\s*([\w.$<>]+)\s*>")
_REQ_BODY_TYPE_RE = re.compile(r"@RequestBody\s+([A-Za-z_][\w.$]*)\s+(\w+)")
_REQ_PARAM_RE = re.compile(r'@RequestParam\(\s*(?:value\s*=\s*|name\s*=\s*)?"([^"]+)"')
_IN_ENUM_RE = re.compile(r"@InEnum\(\s*(?:value\s*=\s*)?([A-Za-z_]\w*)\.class")
_NOT_REQ_ANN_RE = re.compile(r"@(?:NotNull|NotBlank|NotEmpty)\b")
_LIST_ELEM_RE = re.compile(r"(?:List|Set|Collection)<\s*([A-Za-z_][\w.$]*)\s*>")
_ASSERT_TRUE_RE = re.compile(r"@AssertTrue\b")
_GET_URL_ARROW_RE = re.compile(
    r"\b(\w+)\s*[:=]\s*(?:async\s*)?\([^)]*\)\s*(?::[^=>{]+)?=>\s*\{?\s*"
    r"(?:return\s+)?(?:await\s+)?request\.get(?:<[^>]+>)?\(\{\s*url:\s*[`'\"]([^`'\"?$]+)"
)
_GET_URL_FN_RE = re.compile(
    r"(?:export\s+)?(?:async\s+)?function\s+(\w+)\s*\([^)]*\)\s*(?::[^{]+)?\{\s*"
    r"(?:return\s+)?(?:await\s+)?request\.get(?:<[^>]+>)?\(\{\s*url:\s*[`'\"]([^`'\"?$]+)"
)

# TS / Vue form default scanning regexes (single-function boundaries, never crossing request.get calls)
_POST_URL_ARROW_RE = re.compile(
    r"\b(\w+)\s*[:=]\s*(?:async\s*)?\([^)]*\)\s*(?::[^=>{]+)?=>\s*\{?\s*"
    r"(?:return\s+)?(?:await\s+)?request\.post(?:<[^>]+>)?\(\{\s*url:\s*[`'\"]([^`'\"?$]+)"
)
_POST_URL_FN_RE = re.compile(
    r"(?:export\s+)?(?:async\s+)?function\s+(\w+)\s*\([^)]*\)\s*(?::[^{]+)?\{\s*"
    r"(?:return\s+)?(?:await\s+)?request\.post(?:<[^>]+>)?\(\{\s*url:\s*[`'\"]([^`'\"?$]+)"
)
_TS_CONST_OBJ_RE = re.compile(
    r"export\s+const\s+([A-Za-z_]\w*)\s*=\s*\{([^}]+)\}(?:\s+as\s+const)?",
    re.S,
)
_TS_ENUM_RE = re.compile(r"export\s+enum\s+([A-Za-z_]\w*)\s*\{([^}]+)\}", re.S)
_TS_SCALAR_CONST_RE = re.compile(
    r"export\s+const\s+([A-Za-z_]\w*)\s*=\s*(['\"][^'\"]*['\"]|-?\d+(?:\.\d+)?|true|false)\b"
)
_API_IMPORT_RE = re.compile(r"import\s+(?:\*\s+as\s+(\w+)|\{([^}]*)\})\s+from\s+['\"]@/([^'\"]+)['\"]")
_OWNER_ACTOR_ASSIGN_RE = re.compile(
    r"formData(?:\.value)?\.(\w+)\s*=\s*(?:getCurrentUserId\(\s*\)|[A-Za-z_]\w*\.getUser\.id\b)"
)
_SET_NULL_RE = re.compile(r"\.set([A-Z]\w*)\(\s*null\s*\)")

_COMPILED_ALL_CACHE: OrderedDict[tuple[int, int, str], dict] = OrderedDict()
_COMPILED_ALL_LOCK = RLock()


@dataclass(frozen=True, slots=True)
class JavaFieldAST:
    name: str
    java_type: str
    required: bool
    enum_class: str = ""
    date_kind: str = ""
    list_element_class: str = ""
    raw_annotations: str = ""
    minimum: float | None = None
    maximum: float | None = None
    min_length: int | None = None
    max_length: int | None = None
    non_empty: bool = False


@dataclass(frozen=True, slots=True)
class JavaVOAST:
    full_name: str
    package: str
    imports: dict[str, str]
    fields: tuple[JavaFieldAST, ...]
    password_create_required: bool = False
    password_optional_present: bool = False
    assert_true_props: frozenset[str] = frozenset()
    validation_rules: tuple[ValidationRuleSpec, ...] = ()


@dataclass(frozen=True, slots=True)
class ControllerEndpointAST:
    path: str
    verb: str
    service_iface: str
    service_method: str
    request_vo: str
    response_type: str
    query_params: tuple[str, ...]


def _balanced_brace(text: str, open_idx: int) -> int | None:
    depth = 0
    for idx in range(open_idx, len(text)):
        ch = text[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return idx
    return None


def _resolve_java_type(
    raw_name: str,
    pkg: str,
    imports: dict[str, str],
    wildcard_pkgs: tuple[str, ...],
    enclosing: tuple[str, ...],
    known: set[str],
    unique_top: dict[str, str],
) -> str:
    clean = raw_name.strip().split("<", 1)[0].strip()
    if "." in clean:
        dotted = clean.replace(".", "$")
        for candidate in (clean, dotted):
            if candidate in known:
                return candidate
        parts = clean.split(".")
        outer = _resolve_java_type(parts[0], pkg, imports, wildcard_pkgs, enclosing, known, unique_top)
        nested = f"{outer}${'$'.join(parts[1:])}"
        if nested in known:
            return nested
        last = parts[-1]
        if last in imports:
            imported_outer = imports[last]
            if f"{imported_outer}${last}" in known:
                return f"{imported_outer}${last}"
            if imported_outer in known:
                return imported_outer
        return dotted
    # Check enclosing Outer$Inner classes from innermost to outermost
    for k in range(len(enclosing), 0, -1):
        prefix = "$".join(enclosing[:k])
        for cand in (f"{pkg}.{prefix}${clean}" if pkg else "", f"{prefix}${clean}"):
            if cand and cand in known:
                return cand
    if clean in imports and imports[clean] in known:
        return imports[clean]
    if pkg and f"{pkg}.{clean}" in known:
        return f"{pkg}.{clean}"
    for wp in wildcard_pkgs:
        cand = f"{wp}.{clean}"
        if cand in known:
            return cand
    if clean in unique_top and unique_top[clean] in known:
        return unique_top[clean]
    return clean


def _parse_vo_classes_in_text(
    masked: str,
    raw: str,
    pkg: str,
    imports: dict[str, str],
    wildcard_pkgs: tuple[str, ...],
    class_spans_out: dict[str, tuple[str, dict[str, str], tuple[str, ...], str, str, tuple[str, ...], str]],
) -> None:
    """Walk top-level and nested static classes in one VO file, storing exact own-class snippets."""
    def walk(span_text: str, raw_span: str, outer_chain: tuple[str, ...]) -> None:
        pos = 0
        while pos < len(span_text):
            m = _CLASS_DECL_RE.search(span_text, pos)
            if m is None:
                break
            open_idx = m.end() - 1
            close_idx = _balanced_brace(span_text, open_idx)
            if close_idx is None:
                pos = m.end()
                continue
            cname = m.group(1)
            parent_raw = (m.group(2) or "").strip()
            new_chain = (*outer_chain, cname)
            full_key = f"{pkg}.{('$'.join(new_chain))}" if pkg else "$".join(new_chain)
            inner_masked = span_text[open_idx + 1:close_idx]
            inner_raw = raw_span[open_idx + 1:close_idx]
            # Recurse into child classes first and blank out child bodies to avoid double-counting child fields
            cleaned_chunks = []
            raw_chunks = []
            cpos = 0
            for cm in _CLASS_DECL_RE.finditer(inner_masked):
                c_open = cm.end() - 1
                c_close = _balanced_brace(inner_masked, c_open)
                if c_close is not None and cm.start() >= cpos:
                    cleaned_chunks.append(inner_masked[cpos:cm.start()])
                    raw_chunks.append(inner_raw[cpos:cm.start()])
                    cpos = c_close + 1
            cleaned_chunks.append(inner_masked[cpos:])
            raw_chunks.append(inner_raw[cpos:])
            own_masked = "".join(cleaned_chunks)
            own_raw = "".join(raw_chunks)
            class_spans_out[full_key] = (pkg, imports, wildcard_pkgs, own_masked, own_raw, new_chain, parent_raw)
            walk(inner_masked, inner_raw, new_chain)
            pos = close_idx + 1

    walk(masked, raw, ())


def _index_java_tree(
    source,
    *,
    vo_do_texts: list[tuple[str, str]] | None = None,
    ctrl_texts: list[tuple[str, str]] | None = None,
) -> tuple[dict[str, JavaVOAST], dict[str, ControllerEndpointAST]]:
    if vo_do_texts is None or ctrl_texts is None:
        if source is None or not getattr(source, "root", None):
            return {}, {}
        lock = getattr(source, "_instance_lock", None) or nullcontext()
        with lock:
            if vo_do_texts is None:
                vo_do_texts = [
                    (rel, source._read(rel))
                    for path in (*source._java_files("VO.java"), *source._java_files("DO.java"))
                    for rel in (source._relative(path),)
                ]
            if ctrl_texts is None:
                ctrl_texts = [
                    (rel, source._read(rel))
                    for path in source._java_files("Controller.java")
                    for rel in (source._relative(path),)
                    if "/controller/app/" not in rel.replace("\\", "/")
                ]
    return _index_java_tree_locked(vo_do_texts, ctrl_texts)


_BOUND_MIN_RE = re.compile(r"@(?:Min|DecimalMin)\s*\(\s*(?:value\s*=\s*)?(?:\"(-?\d+(?:\.\d+)?)\"|(-?\d+(?:\.\d+)?))")
_BOUND_MAX_RE = re.compile(r"@(?:Max|DecimalMax)\s*\(\s*(?:value\s*=\s*)?(?:\"(-?\d+(?:\.\d+)?)\"|(-?\d+(?:\.\d+)?))")
_BOUND_SIZE_RE = re.compile(r"@(?:Size|Length)\s*\(([^)]+)\)")


def _strip_generic_type_annotations(type_str: str) -> str:
    """Flatten annotations inside generic type args so ``List<@NotBlank(...) String>`` -> ``List<String>``."""
    out: list[str] = []
    i = 0
    n = len(type_str)
    while i < n:
        if type_str[i] == "@":
            i += 1
            while i < n and (type_str[i].isalnum() or type_str[i] in "_."):
                i += 1
            while i < n and type_str[i].isspace():
                i += 1
            if i < n and type_str[i] == "(":
                depth = 0
                while i < n:
                    if type_str[i] == "(":
                        depth += 1
                    elif type_str[i] == ")":
                        depth -= 1
                        if depth == 0:
                            i += 1
                            break
                    i += 1
            continue
        out.append(type_str[i])
        i += 1
    return " ".join("".join(out).split())


def _iter_vo_field_decls(own_body: str):
    """Yield ``(ctx_start, decl_start, decl_end, raw_type, fname)`` for private instance fields."""
    priv_re = re.compile(r"^[ \t]*private\s+(?!static\b|final\b|class\b|interface\b|enum\b)", re.M)
    pos = 0
    n = len(own_body)
    for m in priv_re.finditer(own_body):
        if m.start() < pos:
            continue
        i = m.end()
        angle = 0
        paren = 0
        brace = 0
        is_method = False
        header_end = -1
        stmt_end = -1
        while i < n:
            ch = own_body[i]
            if ch == "<":
                angle += 1
            elif ch == ">" and angle > 0:
                angle -= 1
            elif ch == "(":
                if angle == 0 and paren == 0 and brace == 0:
                    is_method = True
                    break
                paren += 1
            elif ch == ")" and paren > 0:
                paren -= 1
            elif ch == "{":
                if angle == 0 and paren == 0:
                    is_method = True
                    break
                brace += 1
            elif ch == "}" and brace > 0:
                brace -= 1
            elif ch in "=;" and angle == 0 and paren == 0 and brace == 0:
                header_end = i
                if ch == ";":
                    stmt_end = i + 1
                else:
                    semi = own_body.find(";", i + 1)
                    if semi < 0:
                        is_method = True
                        break
                    stmt_end = semi + 1
                break
            i += 1
        if is_method or header_end < 0 or stmt_end < 0:
            continue
        header = own_body[m.end():header_end].strip()
        m_name = re.search(r"^(.*?)\s+([A-Za-z_]\w*)$", header, re.S)
        if not m_name:
            continue
        raw_type = _strip_generic_type_annotations(m_name.group(1))
        fname = m_name.group(2)
        if not raw_type or raw_type in {"void"}:
            continue
        pos = stmt_end
        yield m.start(), stmt_end, raw_type, fname


def _extract_field_bounds(ctx: str) -> tuple[float | None, float | None, int | None, int | None]:
    minimum: float | None = None
    maximum: float | None = None
    min_length: int | None = None
    max_length: int | None = None
    m_min = _BOUND_MIN_RE.search(ctx)
    if m_min:
        num = m_min.group(1) or m_min.group(2)
        try:
            minimum = int(num) if "." not in num else float(num)
        except ValueError:
            pass
    m_max = _BOUND_MAX_RE.search(ctx)
    if m_max:
        num = m_max.group(1) or m_max.group(2)
        try:
            maximum = int(num) if "." not in num else float(num)
        except ValueError:
            pass
    m_sz = _BOUND_SIZE_RE.search(ctx)
    if m_sz:
        args_s = m_sz.group(1)
        m_smin = re.search(r"\bmin\s*=\s*(\d+)", args_s)
        m_smax = re.search(r"\bmax\s*=\s*(\d+)", args_s)
        if m_smin and int(m_smin.group(1)) > 0:
            min_length = int(m_smin.group(1))
        if m_smax:
            max_length = int(m_smax.group(1))
    return minimum, maximum, min_length, max_length


def _java_expr_to_field(expr: str, known_fields: set[str]) -> str | None:
    clean = expr.strip()
    m_get = re.fullmatch(r"(?:this\.)?(?:get|is)([A-Z]\w*)\s*\(\s*\)", clean)
    if m_get:
        cand = m_get.group(1)[0].lower() + m_get.group(1)[1:]
        return cand if cand in known_fields else None
    m_var = re.fullmatch(r"(?:this\.)?([A-Za-z_]\w*)", clean)
    if m_var and m_var.group(1) in known_fields:
        return m_var.group(1)
    return None


def _parse_assert_true_rules(
    own_body: str,
    own_raw: str,
    known_fields: set[str],
) -> tuple[frozenset[str], tuple[ValidationRuleSpec, ...]]:
    """Extract synthetic Swagger `@AssertTrue` property names and declarative validation rules."""
    assert_props: set[str] = set()
    rules: list[ValidationRuleSpec] = []
    seen_sigs: set[tuple[str, tuple[str, ...], str]] = set()
    raw_msgs: dict[str, str] = {}
    for m_raw in re.finditer(
        r"@AssertTrue\s*(?:\([^)]*?\bmessage\s*=\s*\"([^\"]+)\"[^)]*\))?[\s\S]{0,160}?\bpublic\s+boolean\s+(is[A-Z]\w*|assert[A-Z]\w*)\s*\(\s*\)",
        own_raw,
    ):
        if m_raw.group(1):
            raw_msgs[m_raw.group(2)] = m_raw.group(1).strip()

    for m_at in _ASSERT_TRUE_RE.finditer(own_body):
        tail = own_body[m_at.end():m_at.end() + 700]
        m_sig = re.match(r"(?:\s*\([^)]*\))?\s*public\s+boolean\s+(is[A-Z]\w*|assert[A-Z]\w*)\s*\(\s*\)\s*\{", tail)
        if not m_sig:
            continue
        mname = m_sig.group(1)
        if mname.startswith("is") and len(mname) > 2:
            prop_name = mname[2].lower() + mname[3:]
            if prop_name not in known_fields:
                assert_props.add(prop_name)
        b_open = m_at.end() + m_sig.end() - 1
        b_close = _balanced_brace(own_body, b_open)
        if b_close is None:
            continue
        body = " ".join(own_body[b_open + 1:b_close].split())
        msg = raw_msgs.get(mname) or f"字段校验未通过（{mname}）"

        def _add_rule(rule: ValidationRuleSpec) -> None:
            sig = (rule.kind, rule.fields, rule.condition_field)
            if sig not in seen_sigs:
                seen_sigs.add(sig)
                rules.append(rule)

        # 1. Date order: !start.isAfter(end) | !end.isBefore(start) | end.isAfter(start) | start.isBefore(end) | isAfterOrEqual(end, start) | isBeforeOrEqual(start, end)
        m_d_not_after = re.search(r"!\s*([A-Za-z_]\w*(?:\s*\(\s*\))?)\s*\.isAfter\s*\(\s*([A-Za-z_]\w*(?:\s*\(\s*\))?)\s*\)", body)
        m_d1 = re.search(r"!\s*([A-Za-z_]\w*(?:\s*\(\s*\))?)\s*\.isBefore\s*\(\s*([A-Za-z_]\w*(?:\s*\(\s*\))?)\s*\)", body)
        m_d2 = None if m_d_not_after else re.search(r"(?<![!\w])([A-Za-z_]\w*(?:\s*\(\s*\))?)\s*\.isAfter\s*\(\s*([A-Za-z_]\w*(?:\s*\(\s*\))?)\s*\)", body)
        m_d_before = None if m_d1 else re.search(r"(?<![!\w])([A-Za-z_]\w*(?:\s*\(\s*\))?)\s*\.isBefore\s*\(\s*([A-Za-z_]\w*(?:\s*\(\s*\))?)\s*\)", body)
        m_d3 = re.search(r"\bisAfterOrEqual\s*\(\s*([^,]+),\s*([^)]+)\)", body)
        m_d4 = re.search(r"\bisBeforeOrEqual\s*\(\s*([^,]+),\s*([^)]+)\)", body)
        if m_d_not_after:
            start_f = _java_expr_to_field(m_d_not_after.group(1), known_fields)
            end_f = _java_expr_to_field(m_d_not_after.group(2), known_fields)
            if start_f and end_f and start_f != end_f:
                _add_rule(ValidationRuleSpec("date_order", (start_f, end_f), msg))
                continue
        if m_d1 or m_d2 or m_d3:
            m_use = m_d1 or m_d2 or m_d3
            end_f = _java_expr_to_field(m_use.group(1), known_fields)
            start_f = _java_expr_to_field(m_use.group(2), known_fields)
            if start_f and end_f and start_f != end_f:
                _add_rule(ValidationRuleSpec("date_order", (start_f, end_f), msg))
                continue
        if m_d_before or m_d4:
            m_use = m_d_before or m_d4
            start_f = _java_expr_to_field(m_use.group(1), known_fields)
            end_f = _java_expr_to_field(m_use.group(2), known_fields)
            if start_f and end_f and start_f != end_f:
                _add_rule(ValidationRuleSpec("date_order", (start_f, end_f), msg))
                continue

        # 2. Not equal: ObjectUtil.notEqual(a, b) / !Objects.equals(a, b)
        m_ne = re.search(r"(?:ObjectUtil|ObjUtil)\.notEqual\s*\(\s*([^,]+),\s*([^)]+)\)|!\s*Objects\.equals\s*\(\s*([^,]+),\s*([^)]+)\)", body)
        if m_ne:
            e1 = m_ne.group(1) or m_ne.group(3)
            e2 = m_ne.group(2) or m_ne.group(4)
            f1 = _java_expr_to_field(e1, known_fields)
            f2 = _java_expr_to_field(e2, known_fields)
            if f1 and f2 and f1 != f2:
                _add_rule(ValidationRuleSpec("not_equal", (f1, f2), msg))
                continue

        # 3. Conditional required on boolean flag
        m_c1 = re.search(
            r"if\s*\(\s*!\s*(?:BooleanUtil\.isTrue|Boolean\.TRUE\.equals)\s*\(\s*([^)]+)\s*\)\s*\)\s*\{\s*return\s+true\s*;\s*\}\s*return\s+(?:Objects\.nonNull|StrUtil\.isNotBlank|CollUtil\.isNotEmpty)\s*\(\s*([^)]+)\s*\)",
            body,
        )
        m_c2 = re.search(
            r"return\s+!\s*(?:Boolean\.TRUE\.equals|BooleanUtil\.isTrue)\s*\(\s*([^)]+)\s*\)\s*\|\|\s*(?:Objects\.nonNull|StrUtil\.isNotBlank|CollUtil\.isNotEmpty)\s*\(\s*([^)]+)\s*\)",
            body,
        )
        m_cu = m_c1 or m_c2
        if m_cu:
            cond_f = _java_expr_to_field(m_cu.group(1), known_fields)
            req_f = _java_expr_to_field(m_cu.group(2), known_fields)
            if cond_f and req_f and cond_f != req_f:
                _add_rule(ValidationRuleSpec("conditional_required", (req_f,), msg, condition_field=cond_f, condition_values=(True,)))
                continue

        # 4. At least one non-empty (require all OR-terms to resolve so collection-aware checks aren't truncated)
        m_or_ret = re.fullmatch(r"return\s+(.+?)\s*;", body)
        if m_or_ret and "||" in m_or_ret.group(1) and "&&" not in m_or_ret.group(1) and "?" not in m_or_ret.group(1):
            or_fields: list[str] = []
            all_resolved = True
            for raw_term in m_or_ret.group(1).split("||"):
                t_clean = raw_term.strip()
                while t_clean.startswith("(") and t_clean.endswith(")"):
                    t_clean = t_clean[1:-1].strip()
                m_wrap = re.fullmatch(
                    r"(?:CollUtil\.isNotEmpty|StrUtil\.isNotBlank|Objects\.nonNull|ObjectUtil\.isNotNull|ObjUtil\.isNotNull|BooleanUtil\.isTrue|Boolean\.TRUE\.equals)\s*\(\s*(.+?)\s*\)",
                    t_clean,
                )
                inner_expr = m_wrap.group(1) if m_wrap else t_clean
                f_hit = _java_expr_to_field(inner_expr, known_fields)
                if not f_hit:
                    all_resolved = False
                    break
                or_fields.append(f_hit)
            uniq_or = tuple(dict.fromkeys(or_fields))
            if all_resolved and len(uniq_or) >= 2:
                _add_rule(ValidationRuleSpec("at_least_one", uniq_or, msg))
                continue

    return frozenset(assert_props), tuple(rules)


def _index_java_tree_locked(
    vo_do_texts: list[tuple[str, str]],
    ctrl_texts: list[tuple[str, str]],
) -> tuple[dict[str, JavaVOAST], dict[str, ControllerEndpointAST]]:
    raw_class_spans: dict[str, tuple[str, dict[str, str], tuple[str, ...], str, str, tuple[str, ...], str]] = {}
    for _rel, raw in vo_do_texts:
        masked = _mask(raw)
        m_pkg = _PACKAGE_RE.search(masked)
        pkg = m_pkg.group(1) if m_pkg else ""
        all_imports = _IMPORT_RE.findall(masked)
        imports = {imp.rsplit(".", 1)[-1]: imp for imp in all_imports if not imp.endswith(".*")}
        wildcard_pkgs = tuple(imp[:-2] for imp in all_imports if imp.endswith(".*"))
        _parse_vo_classes_in_text(masked, raw, pkg, imports, wildcard_pkgs, raw_class_spans)

    known_vos = set(raw_class_spans)
    top_counts: dict[str, list[str]] = {}
    for full_key in known_vos:
        if "$" in full_key:
            continue
        simple = full_key.rsplit(".", 1)[-1]
        top_counts.setdefault(simple, []).append(full_key)
    unique_top = {simple: keys[0] for simple, keys in top_counts.items() if len(keys) == 1}

    vo_map: dict[str, JavaVOAST] = {}
    vo_parents: dict[str, str] = {}
    for full_key, (pkg, imports, wildcard_pkgs, own_body, own_raw, chain, parent_raw) in raw_class_spans.items():
        fields: list[JavaFieldAST] = []
        for start, decl_end, raw_type, fname in _iter_vo_field_decls(own_body):
            sep = max(own_body.rfind(";", 0, start), own_body.rfind("{", 0, start), own_body.rfind("}", 0, start))
            ctx_start = max(sep + 1, start - 500)
            ctx = own_body[ctx_start:start]
            # Strictly bound @Schema description to this field declaration (never crossing ;, {, }, or comments)
            raw_ctx = own_raw[ctx_start:min(len(own_raw), decl_end)]
            m_schema = re.search(r"@Schema\s*\(", own_body[ctx_start:decl_end])
            ann_ctx = raw_ctx[m_schema.start():] if m_schema else ctx
            required = bool(_NOT_REQ_ANN_RE.search(ctx))
            m_enum = _IN_ENUM_RE.search(ctx)
            enum_cls = m_enum.group(1) if m_enum else ""
            f_min, f_max, f_min_len, f_max_len = _extract_field_bounds(ctx)
            base_type = raw_type.split("<", 1)[0].strip()
            date_kind = "epoch_ms" if base_type == "LocalDateTime" else ("date" if base_type == "LocalDate" else "")
            list_elem = ""
            m_list = _LIST_ELEM_RE.search(raw_type)
            if m_list:
                list_elem = _resolve_java_type(
                    m_list.group(1), pkg, imports, wildcard_pkgs, chain, known_vos, unique_top
                )
            non_empty = bool(re.search(r"@NotEmpty\b", ctx)) or (f_min_len is not None and f_min_len >= 1)
            fields.append(JavaFieldAST(
                name=fname,
                java_type=raw_type,
                required=required,
                enum_class=enum_cls,
                date_kind=date_kind,
                list_element_class=list_elem,
                raw_annotations=ann_ctx,
                minimum=f_min,
                maximum=f_max,
                min_length=f_min_len,
                max_length=f_max_len,
                non_empty=non_empty,
            ))
        if parent_raw and not parent_raw.endswith("BaseDO"):
            resolved_parent = _resolve_java_type(
                parent_raw, pkg, imports, wildcard_pkgs, chain[:-1], known_vos, unique_top
            )
            if resolved_parent in known_vos and resolved_parent != full_key:
                vo_parents[full_key] = resolved_parent
        has_pwd_assert = bool(
            _ASSERT_TRUE_RE.search(own_body) and re.search(r"\bpassword\b|isPasswordValid", own_body, re.I)
        )
        pwd_required_field = any(f.name == "password" and f.required for f in fields)
        pwd_present = any(f.name == "password" for f in fields)
        own_field_names = {f.name for f in fields}
        assert_props, val_rules = _parse_assert_true_rules(own_body, own_raw, own_field_names)
        vo_map[full_key] = JavaVOAST(
            full_name=full_key,
            package=pkg,
            imports=imports,
            fields=tuple(fields),
            password_create_required=bool(pwd_present and (has_pwd_assert or pwd_required_field)),
            password_optional_present=bool(pwd_present and not pwd_required_field),
            assert_true_props=assert_props,
            validation_rules=val_rules,
        )

    for full_key, p_key in list(vo_parents.items()):
        chain_fields: list[JavaFieldAST] = []
        cur = p_key
        visited_p = {full_key}
        depth = 0
        ancestors: list[JavaVOAST] = []
        while cur and cur in vo_map and cur not in visited_p and depth < 4:
            visited_p.add(cur)
            ancestors.append(vo_map[cur])
            cur = vo_parents.get(cur, "")
            depth += 1
        if ancestors:
            own_vo = vo_map[full_key]
            seen_names = {f.name for f in own_vo.fields}
            merged_assert = set(own_vo.assert_true_props)
            merged_rules: list[ValidationRuleSpec] = []
            for anc in reversed(ancestors):
                merged_assert |= anc.assert_true_props
                merged_rules.extend(anc.validation_rules)
                for pf in anc.fields:
                    if pf.name not in seen_names:
                        chain_fields.append(pf)
                        seen_names.add(pf.name)
            merged_rules.extend(own_vo.validation_rules)
            merged_fields = (*chain_fields, *own_vo.fields)
            pwd_req = own_vo.password_create_required or any(a.password_create_required for a in ancestors)
            pwd_opt = own_vo.password_optional_present or any(a.password_optional_present for a in ancestors)
            vo_map[full_key] = replace(
                own_vo,
                fields=merged_fields,
                password_create_required=pwd_req,
                password_optional_present=bool(pwd_opt and not pwd_req),
                assert_true_props=frozenset(merged_assert),
                validation_rules=tuple(merged_rules),
            )

    endpoints: dict[str, ControllerEndpointAST] = {}
    for rel, raw_text in ctrl_texts:
        if "/controller/app/" in rel.replace("\\", "/"):
            continue
        m_pkg = _PACKAGE_RE.search(raw_text)
        pkg = m_pkg.group(1) if m_pkg else ""
        all_imports = _IMPORT_RE.findall(raw_text)
        imports = {imp.rsplit(".", 1)[-1]: imp for imp in all_imports if not imp.endswith(".*")}
        wildcard_pkgs = tuple(imp[:-2] for imp in all_imports if imp.endswith(".*"))
        m_base = _CTRL_CLASS_MAPPING_RE.search(raw_text)
        if m_base is None:
            continue
        base_url = m_base.group(1).strip("/")
        svc_fields = {name: kind for kind, name in _SERVICE_FIELD.findall(raw_text)}
        for _mname, start, bs, be in _methods(_mask(raw_text)):
            head = raw_text[max(0, start - 700):bs]
            head = head[head.rfind(";") + 1:] if ";" in head else head
            head = head[head.rfind("}") + 1:] if "}" in head else head
            m_map = _METHOD_MAPPING.search(head)
            if m_map is None:
                continue
            verb, sub = m_map.group(1), m_map.group(2).strip("/")
            url = (base_url + "/" + sub).strip("/")
            sig = raw_text[start:bs]
            m_req = _REQ_BODY_TYPE_RE.search(sig)
            req_vo = ""
            if m_req:
                req_vo = _resolve_java_type(
                    m_req.group(1), pkg, imports, wildcard_pkgs, (), known_vos, unique_top
                )
            m_resp = _RESPONSE_INNER_RE.search(sig)
            resp_type = ""
            if m_resp:
                raw_resp = m_resp.group(1).strip()
                resolved_resp = _resolve_java_type(
                    raw_resp, pkg, imports, wildcard_pkgs, (), known_vos, unique_top
                )
                resp_type = resolved_resp
            qparams = tuple(_REQ_PARAM_RE.findall(sig))
            m_call = _SERVICE_CALL.search(raw_text[bs:be])
            svc_iface = svc_fields.get(m_call.group(1), "") if m_call else ""
            svc_method = m_call.group(2) if m_call else ""
            endpoints[f"{verb}:{url}"] = ControllerEndpointAST(
                path=url,
                verb=verb,
                service_iface=svc_iface,
                service_method=svc_method,
                request_vo=req_vo,
                response_type=resp_type,
                query_params=qparams,
            )

    return vo_map, endpoints


def _load_ui_constants(ui_src: Path) -> dict[str, object]:
    """Load exported scalar & object constants from release UI ``.ts`` files."""
    consts: dict[str, object] = {}
    for folder in ("views", "utils", "components"):
        base = ui_src / folder
        if not base.is_dir():
            continue
        for ts_path in sorted(base.rglob("*.ts")):
            raw = ts_path.read_text(encoding="utf-8", errors="ignore")
            for obj_name, block in _TS_CONST_OBJ_RE.findall(raw):
                mapping = {}
                for k, val in re.findall(r"^\s*([A-Za-z_]\w*)\s*:\s*(['\"][^'\"]*['\"]|-?\d+(?:\.\d+)?|true|false)", block, re.M):
                    mapping[k] = _eval_ts_literal(val, consts)
                if mapping:
                    consts[obj_name] = mapping
            for enum_name, block in _TS_ENUM_RE.findall(raw):
                mapping = {}
                for k, val in re.findall(r"^\s*([A-Za-z_]\w*)\s*=\s*(['\"][^'\"]*['\"]|-?\d+(?:\.\d+)?|true|false)", block, re.M):
                    mapping[k] = _eval_ts_literal(val, consts)
                if mapping:
                    consts[enum_name] = mapping
            for cname, val in _TS_SCALAR_CONST_RE.findall(raw):
                consts.setdefault(cname, _eval_ts_literal(val, consts))
    return consts


def _eval_ts_literal(expr: str, consts: dict[str, object]) -> object:
    tok = expr.strip().rstrip(",")
    if not tok or tok in {"undefined", "null", "NaN"}:
        return None
    if re.fullmatch(r"\[\s*\](?:\s+as\s+[A-Za-z_][\w.<>\[\]\s]*)?", tok):
        return []
    if tok == "true":
        return True
    if tok == "false":
        return False
    if (tok.startswith("'") and tok.endswith("'")) or (tok.startswith('"') and tok.endswith('"')):
        return tok[1:-1]
    if re.fullmatch(r"-?\d+", tok):
        return int(tok)
    if re.fullmatch(r"-?\d+\.\d+", tok):
        return float(tok)
    if "." in tok:
        left, right = tok.split(".", 1)
        obj = consts.get(left.strip())
        if isinstance(obj, dict) and right.strip() in obj:
            return obj[right.strip()]
    if tok in consts and not isinstance(consts[tok], dict):
        return consts[tok]
    return None


def _extract_brace_object_literal(text: str, marker_pos: int) -> str | None:
    idx = text.find("{", marker_pos)
    if idx < 0:
        return None
    end = _balanced_brace(text, idx)
    if end is None:
        return None
    return text[idx + 1:end]


def _extract_vue_child_defaults(vue_path: Path, text: str, ts_consts: dict) -> tuple[CompiledFieldDefault, ...]:
    """Scan local child sub-form Vue components imported by a form for handleAdd/addRow defaults."""
    blocks_text = [text]
    for _alias, _named, mod in _API_IMPORT_RE.findall(text):
        pass
    for imp in re.findall(r"""import\s+\w+\s+from\s+['"](\.[^'"]+\.vue)['"]""", text):
        cand = (vue_path.parent / imp).resolve()
        if cand.is_file():
            blocks_text.append(cand.read_text(encoding="utf-8", errors="ignore"))
    out: dict[str, CompiledFieldDefault] = {}
    row_triggers = (
        re.compile(r"function\s+(?:handleAdd\w*|addRow\w*)\b[^{]*\{[\s\S]{0,200}?\bconst\s+row\s*=\s*(?=\{)"),
        re.compile(r"const\s+(?:handleAdd\w*|addRow\w*)\s*=\s*\([^)]*\)\s*=>\s*\{[\s\S]{0,200}?\bconst\s+row\s*=\s*(?=\{)"),
        re.compile(r"\bpush\s*\(\s*(?=\{)"),
    )
    for src_txt in blocks_text:
        for pat in row_triggers:
            for m in pat.finditer(src_txt):
                block = _extract_brace_object_literal(src_txt, m.end())
                if not block:
                    continue
                for k, expr in re.findall(r"^\s*([A-Za-z_]\w*)\s*:\s*([^,\n/]+)", block, re.M):
                    if k == "id" or _SECRET.search(k):
                        continue
                    val = _eval_ts_literal(expr, ts_consts)
                    if val is not None and val != "":
                        disp = "[]（空列表）" if val == [] else str(val)
                        out.setdefault(k, CompiledFieldDefault(field=k, kind="literal", value=val, display=disp))
    return tuple(out.values())


_MES_AUTO_CODE_ASSIGN_RE = re.compile(
    r"formData(?:\.value)?\.([A-Za-z_]\w*)\s*=\s*(?:await\s+)?AutoCodeRecordApi\.generateAutoCode\(\s*"
    r"(?:MesAutoCodeRuleCode\.([A-Z][A-Z0-9_]*)|['\"]([A-Z][A-Z0-9_]*)['\"])\s*\)"
)


def _compile_vue_create_defaults(
    source, ui=None,
) -> tuple[
    dict[str, tuple[CompiledFieldDefault, ...]],
    dict[str, tuple[CompiledFieldDefault, ...]],
    dict[str, frozenset[str]],
    frozenset[str],
]:
    """Extract D1/D2 create defaults, formRules required fields, and standalone view entities from ``*.vue`` forms."""
    ui_src: Path | None = None
    if source is not None and getattr(source, "root", None):
        cand = Path(source.root) / "ui" / "src"
        if (cand / "views").is_dir():
            ui_src = cand
    if ui_src is None and ui is not None and getattr(ui, "root", None):
        cand = Path(ui.root) / "src"
        if (cand / "views").is_dir():
            ui_src = cand
    if ui_src is None:
        return {}, {}, {}, frozenset()

    ui_api = ui_src / "api"
    api_creates: dict[str, dict[str, str]] = {}
    api_lists: dict[str, dict[str, str]] = {}
    if ui_api.is_dir():
        for ts_path in sorted(ui_api.rglob("*.ts")):
            rel = ts_path.relative_to(ui_api).as_posix()
            mod = "api/" + (rel[:-len("/index.ts")] if rel.endswith("/index.ts") else rel[:-len(".ts")])
            txt = ts_path.read_text(encoding="utf-8", errors="ignore")
            fn_urls: dict[str, str] = {}
            fn_list_urls: dict[str, str] = {}
            for pat in (_POST_URL_ARROW_RE, _POST_URL_FN_RE):
                for fn_name, url in pat.findall(txt):
                    cleaned = url.strip().removeprefix("/admin-api").strip("/")
                    if cleaned.endswith("/create"):
                        fn_urls[fn_name] = cleaned[:-len("/create")]
                        fn_list_urls[fn_name] = cleaned[:-len("/create")]
            for pat in (_GET_URL_ARROW_RE, _GET_URL_FN_RE):
                for fn_name, url in pat.findall(txt):
                    cleaned = url.strip().removeprefix("/admin-api").strip("/")
                    for tail in ("/page", "/list"):
                        if cleaned.endswith(tail):
                            fn_list_urls[fn_name] = cleaned[:-len(tail)]
                            break
            if fn_urls:
                api_creates[mod] = fn_urls
            if fn_list_urls:
                api_lists[mod] = fn_list_urls

    ts_consts = _load_ui_constants(ui_src)
    defaults_out: dict[str, tuple[CompiledFieldDefault, ...]] = {}
    child_defaults_out: dict[str, tuple[CompiledFieldDefault, ...]] = {}
    vue_form_required: dict[str, frozenset[str]] = {}
    standalone_views: set[str] = set()
    for vue_path in sorted((ui_src / "views").rglob("*.vue")):
        text = vue_path.read_text(encoding="utf-8", errors="ignore")
        if vue_path.name == "index.vue":
            idx_aliases: dict[str, str] = {}
            idx_directs: dict[str, str] = {}
            for alias, named, mod in _API_IMPORT_RE.findall(text):
                if alias and mod in api_lists:
                    idx_aliases[alias] = mod
                elif named and mod in api_lists:
                    for tok in named.split(","):
                        parts = tok.strip().split(" as ")
                        orig, local = parts[0].strip(), parts[-1].strip()
                        if orig in api_lists[mod] and local:
                            idx_directs[local] = api_lists[mod][orig]
                        elif local:
                            idx_aliases.setdefault(local, mod)
            for obj, fn in re.findall(r"\b(\w+)\.(\w+)\(", text):
                mod = idx_aliases.get(obj)
                if mod and fn in api_lists[mod]:
                    standalone_views.add(api_lists[mod][fn])
            for local, ent in idx_directs.items():
                if re.search(r"\b" + re.escape(local) + r"\s*\(", text):
                    standalone_views.add(ent)
        if "create" not in text and "Create" not in text:
            continue
        aliases: dict[str, str] = {}
        directs: dict[str, str] = {}
        for alias, named, mod in _API_IMPORT_RE.findall(text):
            if alias and mod in api_creates:
                aliases[alias] = mod
            elif named and mod in api_creates:
                for tok in named.split(","):
                    parts = tok.strip().split(" as ")
                    orig = parts[0].strip()
                    local = parts[-1].strip()
                    if orig in api_creates[mod] and local:
                        directs[local] = api_creates[mod][orig]
                    elif local:
                        aliases.setdefault(local, mod)
        matched_entities: set[str] = set()
        for obj, fn in re.findall(r"\b(\w+)\.(\w+)\(", text):
            mod = aliases.get(obj)
            if mod and fn in api_creates[mod]:
                matched_entities.add(api_creates[mod][fn])
        for local, ent in directs.items():
            if re.search(r"\b" + re.escape(local) + r"\s*\(", text):
                matched_entities.add(ent)
        if len(matched_entities) != 1:
            continue
        entity = next(iter(matched_entities))

        field_defaults: dict[str, CompiledFieldDefault] = {}
        # Check createDefaultFormData() return literals, ref<{...}> / untyped ref({...}) and resetForm() literals
        default_pat_triggers = (
            re.compile(r"function\s+createDefaultFormData\b[^{]*\{[\s\S]{0,120}?\breturn\s*(?=\{)"),
            re.compile(r"\bresetForm\b[^{]*\{[\s\S]{0,120}?formData(?:\.value)?\s*=\s*(?=\{)"),
            re.compile(r"const\s+formData\s*=\s*ref(?:<[^>]+>)?\s*\(\s*(?=\{)"),
        )
        for pat in default_pat_triggers:
            m = pat.search(text)
            if m:
                block = _extract_brace_object_literal(text, m.end())
                if block:
                    for k, expr in re.findall(r"^\s*([A-Za-z_]\w*)\s*:\s*([^,\n/]+)", block, re.M):
                        if k == "id" or _SECRET.search(k):
                            continue
                        val = _eval_ts_literal(expr, ts_consts)
                        if val is not None and val != "":
                            disp = "[]（空列表）" if val == [] else str(val)
                            field_defaults[k] = CompiledFieldDefault(field=k, kind="literal", value=val, display=disp)
        # Scan D1 actor defaults (ownerUserId = getCurrentUserId() / store user id)
        for m_act in _OWNER_ACTOR_ASSIGN_RE.finditer(text):
            f_name = m_act.group(1)
            field_defaults[f_name] = CompiledFieldDefault(field=f_name, kind="actor", display="当前登录账号")
        # Scan MES AutoCodeRecordApi.generateAutoCode(MesAutoCodeRuleCode.<RULE>) assignments
        for m_ac in _MES_AUTO_CODE_ASSIGN_RE.finditer(text):
            f_name = m_ac.group(1)
            rule_code = m_ac.group(2) or m_ac.group(3)
            if rule_code and f_name not in field_defaults and f_name != "id" and not _SECRET.search(f_name):
                field_defaults[f_name] = CompiledFieldDefault(
                    field=f_name,
                    kind="literal",
                    value=f"__MES_AUTO_CODE__:{rule_code}",
                    display=f"自动生成（编码规则 {rule_code}）",
                )

        if field_defaults:
            defaults_out[entity] = tuple(field_defaults.values())
        cdefs = _extract_vue_child_defaults(vue_path, text, ts_consts)
        if cdefs:
            child_defaults_out[entity] = cdefs
        m_rules = re.search(
            r"\b(?:formRules|rules)\s*(?::[^=]+)?=\s*(?:(?:reactive|ref)(?:<[^>]+>)?\s*\(\s*)?(?=\{)",
            text,
        )
        if m_rules:
            rblk = _extract_brace_object_literal(text, m_rules.end())
            if rblk is not None:
                rblk_clean = re.sub(r"//[^\n]*|/\*[\s\S]*?\*/", "", rblk)
                req_fields: set[str] = set()
                for fm in re.finditer(r"^\s*([A-Za-z_]\w*)\s*:\s*\[", rblk_clean, re.M):
                    fname = fm.group(1)
                    depth, idx, qchar = 0, fm.end() - 1, ""
                    while idx < len(rblk_clean):
                        ch = rblk_clean[idx]
                        if qchar:
                            if ch == "\\" and idx + 1 < len(rblk_clean):
                                idx += 2
                                continue
                            if ch == qchar:
                                qchar = ""
                        else:
                            if ch in ("'", '"', "`"):
                                qchar = ch
                            elif ch == "[":
                                depth += 1
                            elif ch == "]":
                                depth -= 1
                                if depth == 0:
                                    break
                        idx += 1
                    if depth == 0 and re.search(r"\brequired\s*:\s*true\b", rblk_clean[fm.end() - 1:idx + 1]):
                        req_fields.add(fname)
                vue_form_required[entity] = vue_form_required.get(entity, frozenset()) | frozenset(req_fields)
    return defaults_out, child_defaults_out, vue_form_required, frozenset(standalone_views)


_DO_FIELD_RE = re.compile(r"(?:(?<=^)|(?<=[;{}\s]))private\s+(?!static\b|final\b)[\w<>\[\], ?]+\s+(\w+)\s*(?:=|;)", re.M)
_DO_CLASS_RE = re.compile(r"(?:public\s+)?(?:abstract\s+)?class\s+(\w+)(?:\s+extends\s+(\w+))?")
_BASE_DO_FIELDS = frozenset({"id", "createTime", "updateTime", "creator", "updater", "deleted", "tenantId"})


def _collect_do_fields(
    source,
    *,
    do_texts: list[tuple[str, str]] | None = None,
) -> dict[str, set[str]]:
    """Index declared entity DO fields (including superclass DO chains) for BeanUtils drop detection."""
    if do_texts is None:
        if source is None or not getattr(source, "root", None):
            return {}
        lock = getattr(source, "_instance_lock", None) or nullcontext()
        with lock:
            do_texts = [
                (rel, source._read(rel))
                for path in source._java_files("DO.java")
                for rel in (source._relative(path),)
            ]
    raw_fields: dict[str, set[str]] = {}
    parents: dict[str, str] = {}
    for _rel, raw in do_texts:
        text = _mask(raw)
        m_cls = _DO_CLASS_RE.search(text)
        if not m_cls:
            continue
        cname = m_cls.group(1)
        parents[cname] = m_cls.group(2) or ""
        raw_fields[cname] = {m.group(1) for m in _DO_FIELD_RE.finditer(text)} | set(_BASE_DO_FIELDS)
    resolved: dict[str, set[str]] = {}
    for cname, fields in raw_fields.items():
        merged = set(fields)
        cur = parents.get(cname, "")
        seen: set[str] = {cname}
        while cur and cur in raw_fields and cur not in seen:
            seen.add(cur)
            merged |= raw_fields[cur]
            cur = parents.get(cur, "")
        resolved[cname] = merged
    return resolved


_AUTH_PERMISSION_MAPPER_RE = re.compile(
    r"^(?:RoleMenu|UserRole|(?:Sys|System|Admin)?Role|(?:Sys|System|Admin)?Menu|Tenant\w*|OAuth2\w*|Social\w*|\w*(?:File|Content)Permission\w*)Mapper$"
)
_CAMEL_TO_KEBAB_RE = re.compile(r"(?<!^)(?=[A-Z])")
_POLYMORPHIC_REF_STEMS = frozenset({"biz", "object", "target", "source", "sourceDoc", "sourceLine", "ref", "orderItem", "parent"})


def _collect_table_mappings(source, *, do_texts: list[tuple[str, str]] | None = None) -> tuple[dict[str, str], dict[str, str]]:
    """Return ``(do_to_table, mapper_to_table)`` from ``DO.java`` ``@TableName`` and ``Mapper.java``."""
    do_to_table: dict[str, str] = {}
    mapper_to_table: dict[str, str] = {}
    if do_texts is None and source is not None and getattr(source, "root", None):
        lock = getattr(source, "_instance_lock", None) or nullcontext()
        with lock:
            do_texts = [
                (source._relative(path), source._read(source._relative(path)))
                for path in source._java_files("DO.java")
            ]
    for _rel, raw in do_texts or ():
        m_cls = re.search(r"\bclass\s+(\w+DO)\b", raw)
        m_tbl = re.search(r'@TableName\s*\(\s*(?:value\s*=\s*)?"([^"]+)"', raw)
        if m_cls and m_tbl:
            do_cls = m_cls.group(1)
            tbl = m_tbl.group(1).strip()
            do_to_table[do_cls] = tbl
            mapper_to_table[do_cls[:-2] + "Mapper"] = tbl
    if source is not None and getattr(source, "root", None):
        lock = getattr(source, "_instance_lock", None) or nullcontext()
        with lock:
            for mp in source._java_files("Mapper.java"):
                mraw = source._read(source._relative(mp))
                m_base = re.search(r"BaseMapperX<\s*(\w+DO)\s*>", mraw)
                if m_base and m_base.group(1) in do_to_table:
                    mapper_to_table.setdefault(mp.stem, do_to_table[m_base.group(1)])
    return do_to_table, mapper_to_table


def _balanced_paren(text: str, open_idx: int) -> int | None:
    if open_idx < 0 or open_idx >= len(text) or text[open_idx] != "(":
        return None
    depth = 0
    for idx in range(open_idx, len(text)):
        ch = text[idx]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return idx
    return None


def _split_top_args(arg_text: str) -> list[str]:
    args: list[str] = []
    depth = 0
    start = 0
    for idx, ch in enumerate(arg_text):
        if ch in "([<":
            depth += 1
        elif ch in ")]>":
            depth = max(0, depth - 1)
        elif ch == "," and depth == 0:
            args.append(arg_text[start:idx].strip())
            start = idx + 1
    tail = arg_text[start:].strip()
    if tail:
        args.append(tail)
    return args


def _extract_local_var_defs(chunk: str, limit_pos: int) -> dict[str, str]:
    """Collect bounded local variable initializer expressions declared before ``limit_pos``."""
    defs: dict[str, str] = {}
    prefix = chunk[:limit_pos]
    for stmt in prefix.split(";"):
        st = stmt.strip()
        if not st or len(st) > 400 or "{" in st or st.startswith(("if", "for", "while", "return", "throw")):
            continue
        m_as = re.match(
            r"(?:final\s+)?(?:[A-Za-z_]\w*(?:<[^=;{}()]*>)?\s+)?([a-z_]\w*)\s*=\s*([\s\S]+)$",
            st,
        )
        if m_as:
            var_name, rhs = m_as.group(1), m_as.group(2).strip()
            if (
                var_name not in {"if", "else", "return", "id"}
                and len(rhs) <= 280
                and not re.search(rf"\b{re.escape(var_name)}\b", rhs)
            ):
                defs[var_name] = rhs
    return defs


def _expand_expr_vars(expr: str, var_defs: dict[str, str], depth: int = 3) -> str:
    cur = expr
    seen: set[str] = set()
    for _ in range(depth):
        if len(cur) > 1200:
            break
        changed = False
        newly_seen: set[str] = set()

        def _rep(m: re.Match[str]) -> str:
            nonlocal changed
            name = m.group(0)
            if name in seen:
                return name
            start, end = m.start(), m.end()
            if start > 0 and cur[start - 1] == ".":
                return name
            if end < len(cur) and cur[end:].lstrip().startswith("("):
                return name
            if name in var_defs:
                changed = True
                newly_seen.add(name)
                return f"({var_defs[name]})"
            return name

        nxt = re.sub(r"\b[a-z_]\w*\b", _rep, cur)
        cur = nxt
        seen.update(newly_seen)
        if not changed:
            break
    return cur


def _extract_getter_fields(expr: str) -> tuple[str, ...]:
    fields: list[str] = []
    for g in re.findall(r"\.get([A-Z]\w*)\s*\(\s*\)", expr):
        fname = g[0].lower() + g[1:]
        if fname != "id" and fname not in fields:
            fields.append(fname)
    return tuple(fields)


def _extract_diff_remove_fields(expanded_expr: str) -> tuple[str, ...]:
    if not re.search(r"\bdiff\w*\s*\.\s*get\s*\(\s*2\s*\)|\.get\s*\(\s*2\s*\)", expanded_expr):
        return ()
    for m_diff in re.finditer(r"\bdiffList\s*\(", expanded_expr):
        close_idx = _balanced_paren(expanded_expr, m_diff.end() - 1)
        if close_idx is None:
            continue
        args = _split_top_args(expanded_expr[m_diff.end():close_idx])
        if len(args) >= 2:
            flds = _extract_getter_fields(args[1])
            if flds:
                return flds
    return ()


def _analyze_guard_at(
    chunk: str,
    call_pos: int,
    *,
    var_defs: dict[str, str] | None = None,
    param_bools: dict[str, bool] | None = None,
) -> tuple[bool, str, tuple[str, ...], str]:
    """Return ``(dead_branch, trigger_mode, trigger_fields, cond_text)`` at ``call_pos``."""
    vdefs = var_defs if var_defs is not None else _extract_local_var_defs(chunk, call_pos)
    enclosing_exprs: list[str] = []
    for m_if in re.finditer(r"\bif\s*\(", chunk[:call_pos]):
        open_p = m_if.end() - 1
        close_p = _balanced_paren(chunk, open_p)
        if close_p is None:
            continue
        after = chunk[close_p + 1:].lstrip()
        if not after.startswith("{"):
            continue
        brace_open = close_p + 1 + (len(chunk[close_p + 1:]) - len(after))
        brace_close = _balanced_brace(chunk, brace_open)
        if brace_close is not None and brace_open <= call_pos <= brace_close:
            enclosing_exprs.append(" ".join(chunk[open_p + 1:close_p].split()))

    active_exprs: list[str] = []
    for expr in enclosing_exprs:
        stripped = expr.strip()
        if param_bools:
            m_pos = re.fullmatch(r"([A-Za-z_]\w*)", stripped)
            m_neg = re.fullmatch(r"!\s*([A-Za-z_]\w*)", stripped)
            if m_pos and m_pos.group(1) in param_bools:
                if not param_bools[m_pos.group(1)]:
                    return True, "always", (), ""
                continue
            if m_neg and m_neg.group(1) in param_bools:
                if param_bools[m_neg.group(1)]:
                    return True, "always", (), ""
                continue
        active_exprs.append(expr)

    # Walk from innermost to outermost enclosing condition to determine trigger mode/fields
    for expr in reversed(active_exprs):
        expanded = _expand_expr_vars(expr, vdefs)
        diff_fields = _extract_diff_remove_fields(expanded)
        if not diff_fields:
            diff_fields = _extract_diff_remove_fields(
                _expand_expr_vars(expr.replace(".get(2)", "").strip(), vdefs)
            )
        if diff_fields:
            return (
                False,
                "on_remove",
                diff_fields,
                f"条件成立（涉及 {'/'.join(diff_fields[:3])}）",
            )
        if re.search(r"\bObj(?:ect)?Util\.notEqual\b|!\s*Obj(?:ect)?s?\.equals\b|\.compareTo\s*\(", expanded):
            flds = _extract_getter_fields(expanded)
            if flds:
                return (
                    False,
                    "on_field_change",
                    flds,
                    f"条件成立（涉及 {'/'.join(flds[:3])}）",
                )
        flds = _extract_getter_fields(expanded)
        if flds:
            return (
                False,
                "on_field_present",
                flds,
                f"条件成立（涉及 {'/'.join(flds[:3])}）",
            )

    if active_exprs or re.search(r"\breturn\s*;", chunk[:call_pos]):
        return False, "always", (), "按条件触发"
    return False, "always", (), ""


def _extract_conditional_trigger_fields(chunk: str, call_pos: int) -> set[str]:
    """Identify VO/DO getter fields referenced in the enclosing ``if (...)`` guard around ``call_pos``."""
    _dead, _mode, fields, _text = _analyze_guard_at(chunk, call_pos)
    return set(fields)


def _load_parsed_service(
    iface: str,
    source,
    svc_by_iface: dict[str, str] | None,
    parsed_svc_cache: dict[str, tuple[str, dict[str, str], dict[str, list[tuple[int, int, int]]]]] | None,
) -> tuple[str, dict[str, str], dict[str, list[tuple[int, int, int]]]] | None:
    if parsed_svc_cache is not None and iface in parsed_svc_cache:
        return parsed_svc_cache[iface]
    raw_svc = svc_by_iface.get(iface) if svc_by_iface is not None else None
    if raw_svc is None:
        if svc_by_iface is not None or source is None or not getattr(source, "root", None):
            return None
        target_file = None
        for suffix in ("ServiceImpl.java", "ApiImpl.java"):
            for path in source._java_files(suffix):
                if path.stem.endswith("Impl") and path.stem[:-len("Impl")] == iface:
                    target_file = path
                    break
            if target_file is not None:
                break
        if target_file is None:
            return None
        raw_svc = source._read(source._relative(target_file))
    masked = _mask(raw_svc)
    svc_fields = {name: kind for kind, name in _SVC_OR_API_FIELD_RE.findall(masked)}
    sigs: dict[str, list[tuple[int, int, int]]] = {}
    for name, start, bs, be in _methods(masked):
        sigs.setdefault(name, []).append((start, bs, be))
    entry = (masked, svc_fields, sigs)
    if parsed_svc_cache is not None:
        parsed_svc_cache[iface] = entry
    return entry


def _collect_reachable_bodies(
    masked: str,
    sigs: dict[str, list[tuple[int, int, int]]],
    method: str,
    entry_indices: list[int] | None = None,
) -> list[tuple[str, int, int, int]]:
    spans = sigs.get(method) or []
    indices = entry_indices if entry_indices is not None else list(range(len(spans)))
    visited: set[tuple[str, int]] = set()
    work = [(method, i) for i in reversed(indices)]
    bodies: list[tuple[str, int, int, int]] = []
    while work:
        mname, idx = work.pop()
        if (mname, idx) in visited:
            continue
        visited.add((mname, idx))
        s, bs, be = sigs[mname][idx]
        bodies.append((mname, s, bs, be))
        for cm in _CALL.finditer(masked[bs:be]):
            callee = cm.group(1)
            for ci in range(len(sigs.get(callee, ()))):
                if (callee, ci) not in visited:
                    work.append((callee, ci))
    return bodies


def _mapper_target_table(mapper_type: str, mapper_to_table: dict[str, str] | None) -> str:
    if mapper_to_table and mapper_type in mapper_to_table:
        return mapper_to_table[mapper_type]
    stem = mapper_type[:-len("Mapper")] if mapper_type.endswith("Mapper") else mapper_type
    return _CAMEL_TO_KEBAB_RE.sub("_", stem).lower()


def _mapper_action_label(mapper_verb: str) -> str:
    if mapper_verb.startswith("insert"):
        return f"新增伴生记录（{mapper_verb}）"
    if mapper_verb.startswith("delete"):
        return f"清理伴生记录（{mapper_verb}）"
    return f"更新伴生记录（{mapper_verb}）"


def _analyze_service_method(
    source,
    ep: ControllerEndpointAST | None,
    *,
    allow_child_mappers: bool = False,
    allow_1n_child_sync: bool = False,
    do_fields: dict[str, set[str]] | None = None,
    vo_field_names: tuple[str, ...] = (),
    svc_by_iface: dict[str, str] | None = None,
    parsed_svc_cache: dict[str, tuple[str, dict[str, str], dict[str, list[tuple[int, int, int]]]]] | None = None,
    mode: str = "create_or_update",
    mapper_to_table: dict[str, str] | None = None,
    child_mapper_names: frozenset[str] = frozenset(),
    companion_readback_fn=None,
    analysis_ctx: dict | None = None,
) -> tuple[bool, set[str], set[str], set[str], tuple[object, ...]]:
    """Return ``(safe, unconditional_null_fields, dropped_fields, cond_side_effect_fields, side_effects)``."""
    if ep is None or not ep.service_iface or not ep.service_method:
        return False, set(), set(), set(), ()
    if svc_by_iface is None and (source is None or not getattr(source, "root", None)):
        return False, set(), set(), set(), ()
    if _DANGEROUS_SERVICE_TYPES.search(ep.service_iface) or _AUTH_CONFIG_ENTRY_SERVICE_RE.fullmatch(ep.service_iface):
        return False, set(), set(), set(), ()

    loaded = _load_parsed_service(ep.service_iface, source, svc_by_iface, parsed_svc_cache)
    if loaded is None:
        return False, set(), set(), set(), ()
    masked, svc_fields, sigs = loaded
    spans = sigs.get(ep.service_method)
    if not spans:
        return False, set(), set(), set(), ()

    entry_indices = list(range(len(spans)))
    if len(spans) > 1 and ep.request_vo:
        req_simple = ep.request_vo.rsplit(".", 1)[-1].rsplit("$", 1)[-1]
        matched_idx = [i for i, (s_i, bs_i, _be_i) in enumerate(spans) if re.search(rf"\b{re.escape(req_simple)}\b", masked[s_i:bs_i])]
        if matched_idx:
            entry_indices = matched_idx

    bodies = _collect_reachable_bodies(masked, sigs, ep.service_method, entry_indices)
    allow_employee_station_notice = (
        ep.service_iface == "HrmEmployeeService" and ep.service_method == "createEmployee"
    )
    if ep.verb.casefold() == "put" and bodies and mode != "status":
        # Version-forking pseudo-updates disable old record and insert a new ID so GET(old_id) never updates.
        entry_chunk = masked[bodies[0][2]:bodies[0][3]]
        if ".setId(null)" in entry_chunk and re.search(r"\b\w*Mapper\.insert\s*\(", entry_chunk):
            return False, set(), set(), set(), ()

    entry_body_top = masked[bodies[0][2]:bodies[0][3]] if bodies else ""
    do_hits_top = re.findall(r"BeanUtils\.toBean\s*\(\s*\w+\s*,\s*(\w+DO)\.class\s*\)", entry_body_top)
    if not do_hits_top:
        do_hits_top = re.findall(r"\b(\w+DO)\s+\w+\s*=\s*\w+Convert\.INSTANCE\.convert\s*\(", entry_body_top)
    primary_mapper = (
        f"{do_hits_top[0][:-2]}Mapper"
        if len(set(do_hits_top)) == 1 and do_hits_top[0].endswith("DO")
        else (f"{ep.service_iface[:-7]}Mapper" if ep.service_iface.endswith("Service") else "")
    )
    injected_mappers = {t for t in svc_fields.values() if t.endswith("Mapper")}
    if len(injected_mappers) == 1:
        primary_mapper = next(iter(injected_mappers))

    cond_side_effect_fields: set[str] = set()
    status_side_effects: list[str] = []
    companion_specs: list[CompanionWriteSpec] = []
    seen_companions: set[tuple[str, str, str]] = set()
    is_put_update = (mode == "create_or_update" and ep.verb.casefold() == "put")
    is_write_mode = mode != "status"

    def _record_companion(
        mapper_type: str,
        mapper_verb: str,
        caller_iface: str,
        caller_method: str,
        cond_text: str = "",
        *,
        destructive_delete: bool = False,
        trigger_mode: str = "always",
        trigger_fields: tuple[str, ...] = (),
        payload_fk_field: str = "",
        expect_field: str = "",
    ) -> None:
        if mode == "status":
            return
        tbl = _mapper_target_table(mapper_type, mapper_to_table)
        act = _mapper_action_label(mapper_verb)
        src_meth = f"{caller_iface}.{caller_method} -> {mapper_type}.{mapper_verb}"
        sig = (tbl, act, src_meth)
        if sig in seen_companions:
            return
        seen_companions.add(sig)
        rb_entity, rb_qfield, rb_expect = ("", "", "")
        if callable(companion_readback_fn):
            hint = companion_readback_fn(
                mapper_type,
                tbl,
                ep.path,
                payload_fk_field=payload_fk_field,
                expect_field=expect_field,
            )
            if isinstance(hint, tuple) and len(hint) >= 3:
                rb_entity, rb_qfield, rb_expect = hint[0], hint[1], hint[2]
            elif isinstance(hint, tuple) and len(hint) >= 2:
                rb_entity, rb_qfield = hint[0], hint[1]
        companion_specs.append(
            CompanionWriteSpec(
                target=tbl,
                action=act,
                source_method=src_meth,
                condition=cond_text,
                readback_entity=rb_entity,
                readback_query_field=rb_qfield,
                destructive_delete=bool(destructive_delete),
                trigger_mode=trigger_mode if trigger_mode in {"always", "on_field_change", "on_field_present", "on_remove"} else "always",
                trigger_fields=tuple(trigger_fields),
                readback_expect_field=rb_expect,
            )
        )

    def _call_literal_bool_args(call_chunk: str, call_pos: int, c_masked: str, c_spans: list[tuple[int, int, int]]) -> dict[str, bool]:
        """Bind formal boolean parameter names to literal ``true``/``false`` call arguments when present."""
        open_p = call_chunk.find("(", call_pos)
        close_p = _balanced_paren(call_chunk, open_p) if open_p >= 0 else None
        if close_p is None or not c_spans:
            return {}
        call_args = _split_top_args(call_chunk[open_p + 1:close_p])
        for s_i, bs_i, _be_i in c_spans:
            params = _signature_params(c_masked, s_i, bs_i)
            if len(params) != len(call_args):
                continue
            out: dict[str, bool] = {}
            for pname, aval in zip(params, call_args):
                if aval == "true":
                    out[pname] = True
                elif aval == "false":
                    out[pname] = False
            if out:
                return out
        return {}

    def _merge_guard(
        outer: tuple[str, tuple[str, ...], str],
        inner: tuple[str, tuple[str, ...], str],
    ) -> tuple[str, tuple[str, ...], str]:
        o_mode, o_fields, o_cond = outer
        i_mode, i_fields, i_cond = inner
        if o_fields and o_mode != "always":
            return o_mode, o_fields, o_cond
        if i_fields and i_mode != "always":
            return i_mode, i_fields, i_cond
        return o_mode, (o_fields or i_fields), (o_cond or i_cond)

    def _trace_callee_2hop(
        callee_iface: str,
        callee_method: str,
        *,
        depth: int,
        visiting: frozenset[tuple[str, str]],
        enclosing_cond: str,
        enclosing_trigger_mode: str = "always",
        enclosing_trigger_fields: tuple[str, ...] = (),
        param_bools: dict[str, bool] | None = None,
    ) -> bool:
        if depth > 2 or _DANGEROUS_SERVICE_TYPES.search(callee_iface):
            return False
        if _AUTH_CONFIG_CALL_SERVICE_RE.fullmatch(callee_iface) and not _READ_ONLY_SERVICE_METHOD.fullmatch(callee_method):
            return False
        if (callee_iface, callee_method) in visiting:
            return True
        callee_loaded = _load_parsed_service(callee_iface, source, svc_by_iface, parsed_svc_cache)
        if callee_loaded is None:
            if callee_method in _SAFE_EXTRA_SERVICE_METHODS and callee_method != "parsePeriod":
                tbl = _CAMEL_TO_KEBAB_RE.sub("_", callee_iface.removesuffix("Service").removesuffix("Api")).lower()
                sig = (tbl, f"伴生调用（{callee_method}）", f"{callee_iface}.{callee_method}")
                if sig not in seen_companions:
                    seen_companions.add(sig)
                    companion_specs.append(
                        CompanionWriteSpec(
                            target=tbl,
                            action=f"伴生调用（{callee_method}）",
                            source_method=f"{callee_iface}.{callee_method}",
                            condition=enclosing_cond,
                            trigger_mode=enclosing_trigger_mode,
                            trigger_fields=enclosing_trigger_fields,
                        )
                    )
                return True
            return False
        c_masked, c_fields, c_sigs = callee_loaded
        if callee_method not in c_sigs:
            return False
        next_vis = visiting | {(callee_iface, callee_method)}
        c_bodies = _collect_reachable_bodies(c_masked, c_sigs, callee_method)
        for _cm, cs, cbs, cbe in c_bodies:
            if re.search(r"@Async\b", c_masked[max(0, cs - 200):cbs]):
                return False
            c_chunk = c_masked[cbs:cbe]
            for _kind, pat in getattr(source, "_UNTRACEABLE", ()):
                if pat.search(c_chunk):
                    return False
            c_vdefs = _extract_local_var_defs(c_chunk, len(c_chunk))
            for m_call in re.finditer(r"\b(\w+)\s*\.\s*(\w+)\s*\(", c_chunk):
                d_var, d_meth = m_call.group(1), m_call.group(2)
                if d_var not in c_fields:
                    continue
                d_type = c_fields[d_var]
                dead, in_mode, in_fields, in_cond = _analyze_guard_at(
                    c_chunk, m_call.start(), var_defs=c_vdefs, param_bools=param_bools if depth == 1 else None
                )
                if dead:
                    continue
                eff_mode, eff_fields, eff_cond = _merge_guard(
                    (enclosing_trigger_mode, enclosing_trigger_fields, enclosing_cond),
                    (in_mode, in_fields, in_cond),
                )
                if d_type.endswith("Mapper"):
                    is_r = bool(_READ_ONLY_SERVICE_METHOD.fullmatch(d_meth)) or d_meth.startswith(("select", "count", "exists"))
                    if not is_r:
                        if _AUTH_PERMISSION_MAPPER_RE.search(d_type):
                            return False
                        expect_f = ""
                        payload_fk = ""
                        if d_meth == "updateById":
                            stmt_end = c_chunk.find(";", m_call.start())
                            stmt_txt = c_chunk[m_call.start():stmt_end] if stmt_end > m_call.start() else ""
                            setters = [
                                sname[0].lower() + sname[1:]
                                for sname in re.findall(r"\.set([A-Z]\w*)\s*\(", stmt_txt)
                                if sname != "Id"
                            ]
                            if len(setters) == 1:
                                expect_f = setters[0]
                            if eff_mode == "on_field_present" and len(eff_fields) == 1:
                                payload_fk = eff_fields[0]
                        is_destr_del = bool(
                            is_put_update
                            and not allow_child_mappers
                            and d_meth.startswith("delete")
                            and d_type not in child_mapper_names
                        )
                        _record_companion(
                            d_type,
                            d_meth,
                            callee_iface,
                            callee_method,
                            eff_cond,
                            destructive_delete=is_destr_del,
                            trigger_mode=eff_mode,
                            trigger_fields=eff_fields,
                            payload_fk_field=payload_fk,
                            expect_field=expect_f,
                        )
                    continue
                if _DANGEROUS_SERVICE_TYPES.search(d_type):
                    return False
                if _AUTH_CONFIG_CALL_SERVICE_RE.fullmatch(d_type) and not _READ_ONLY_SERVICE_METHOD.fullmatch(d_meth):
                    return False
                if _READ_ONLY_SERVICE_METHOD.fullmatch(d_meth) or d_meth == "parsePeriod":
                    continue
                if depth >= 2:
                    return False
                if not _trace_callee_2hop(
                    d_type,
                    d_meth,
                    depth=depth + 1,
                    visiting=next_vis,
                    enclosing_cond=eff_cond,
                    enclosing_trigger_mode=eff_mode,
                    enclosing_trigger_fields=eff_fields,
                ):
                    return False
        return True

    for mname, s, bs, be in bodies:
        if re.search(r"@Async\b", masked[max(0, s - 200):bs]):
            return False, set(), set(), set(), ()
        if allow_employee_station_notice and mname in {
            "executeAfterCommit",
            "sendEmployeeOpenedMessage",
            "sendEmployeeMessage",
        }:
            continue
        chunk = masked[bs:be]
        chunk_vdefs = _extract_local_var_defs(chunk, len(chunk))
        for _kind, pat in getattr(source, "_UNTRACEABLE", ()):
            if pat.search(chunk):
                return False, set(), set(), set(), ()
        # Own-mapper updates, inserts, deletes
        mapper_calls = list(re.finditer(r"\b(\w+)\.(insert\w*|update\w*|delete\w*)\s*\(", chunk))
        for mc in mapper_calls:
            m_var, m_verb = mc.group(1), mc.group(2)
            m_name = svc_fields.get(m_var, "")
            if not m_name.endswith("Mapper"):
                if m_var.endswith("Mapper"):
                    m_name = m_var[0].upper() + m_var[1:]
                else:
                    continue
            if _AUTH_PERMISSION_MAPPER_RE.search(m_name):
                return False, set(), set(), set(), ()
            _dead_mc, g_mode, g_fields, g_cond = _analyze_guard_at(chunk, mc.start(), var_defs=chunk_vdefs)
            if m_verb.startswith("update"):
                if m_verb in {"updateById", "updateForEdit", "updateForSave"} and (not primary_mapper or m_name == primary_mapper):
                    continue
                if mode == "status":
                    if "DefaultStatus" in m_verb or (m_verb == "update" and "defaultStatus" in chunk):
                        note = "设为默认时同步取消同范围原有默认记录"
                        if note not in status_side_effects:
                            status_side_effects.append(note)
                        continue
                    if m_verb in {"update", "updateStatus"}:
                        continue
                if allow_child_mappers or allow_1n_child_sync or (is_write_mode and not is_put_update):
                    if m_name != primary_mapper and m_name not in child_mapper_names:
                        _record_companion(
                            m_name, m_verb, ep.service_iface, mname, g_cond,
                            trigger_mode=g_mode, trigger_fields=g_fields,
                        )
                    elif is_put_update and m_name != primary_mapper and allow_1n_child_sync:
                        _record_companion(
                            m_name, m_verb, ep.service_iface, mname, g_cond,
                            trigger_mode=g_mode, trigger_fields=g_fields,
                        )
                    continue
                return False, set(), set(), set(), ()
            elif is_put_update and m_name != primary_mapper:
                if allow_child_mappers or (allow_1n_child_sync and not is_child_delete_unsafe(m_name, m_verb)):
                    if m_name not in child_mapper_names:
                        is_destr_del = bool(not allow_child_mappers and m_verb.startswith("delete"))
                        _record_companion(
                            m_name, m_verb, ep.service_iface, mname, g_cond,
                            destructive_delete=is_destr_del,
                            trigger_mode=g_mode, trigger_fields=g_fields,
                        )
                    continue
                return False, set(), set(), set(), ()
            elif not is_put_update and m_name != primary_mapper and m_name not in child_mapper_names:
                _record_companion(
                    m_name, m_verb, ep.service_iface, mname, g_cond,
                    trigger_mode=g_mode, trigger_fields=g_fields,
                )

        # Check sibling Service / Api / Producer / Client / Template field calls
        for call_m in _SVC_OR_API_CALL_RE.finditer(chunk):
            sc_var, sc_method = call_m.group(1), call_m.group(2)
            if sc_var not in svc_fields:
                continue
            sc_type = svc_fields[sc_var]
            if sc_type.endswith("Mapper"):
                continue
            if _DANGEROUS_SERVICE_TYPES.search(sc_type):
                return False, set(), set(), set(), ()
            if _AUTH_CONFIG_CALL_SERVICE_RE.fullmatch(sc_type) and not _READ_ONLY_SERVICE_METHOD.fullmatch(sc_method):
                return False, set(), set(), set(), ()
            if _READ_ONLY_SERVICE_METHOD.fullmatch(sc_method) or sc_method == "parsePeriod":
                continue
            if _TOKEN_REVOKE_METHOD_RE.search(sc_method) and _TOKEN_REVOKE_TYPE_RE.search(sc_type):
                if mode == "status":
                    note = "停用/禁用时同步吊销该账号已签发的登录令牌"
                    if note not in status_side_effects:
                        status_side_effects.append(note)
                    continue
                if is_put_update:
                    trig = _extract_conditional_trigger_fields(chunk, call_m.start())
                    if len(trig) == 1:
                        cond_side_effect_fields |= trig
                        continue
            if allow_child_mappers and (
                "ItemService" in sc_type
                or "DetailService" in sc_type
                or "EntryService" in sc_type
                or "SkuService" in sc_type
            ):
                continue
            if not is_write_mode and sc_method not in _SAFE_EXTRA_SERVICE_METHODS:
                return False, set(), set(), set(), ()
            _dead_sc, sc_mode, sc_fields, guard_txt = _analyze_guard_at(chunk, call_m.start(), var_defs=chunk_vdefs)
            callee_pre = _load_parsed_service(sc_type, source, svc_by_iface, parsed_svc_cache)
            p_bools = (
                _call_literal_bool_args(chunk, call_m.start(), callee_pre[0], callee_pre[2].get(sc_method, []))
                if callee_pre is not None
                else {}
            )
            if not _trace_callee_2hop(
                sc_type,
                sc_method,
                depth=1,
                visiting=frozenset({(ep.service_iface, ep.service_method)}),
                enclosing_cond=guard_txt,
                enclosing_trigger_mode=sc_mode,
                enclosing_trigger_fields=sc_fields,
                param_bools=p_bools,
            ):
                return False, set(), set(), set(), ()

    uncond_nulls: set[str] = set()
    if is_put_update:
        s0, bs0, be0 = spans[entry_indices[0]]
        params = _signature_params(masked, s0, bs0)
        if params:
            req_var = params[0]
            req_pat = re.compile(r"\b" + re.escape(req_var) + r"\s*\.set[A-Z]\w*\(")
            brace_depth = 0
            pending = False
            for raw_ln in masked[bs0:be0].splitlines():
                ln = raw_ln.strip()
                if not ln:
                    continue
                is_branch = bool(re.match(r"^(?:if|else)\b", ln))
                ends = ln.endswith((";", "{", "}"))
                if req_pat.search(ln):
                    nprops = [p[0].lower() + p[1:] for p in _SET_NULL_RE.findall(ln)]
                    if "?" in ln and "null" in ln:
                        return False, set(), set(), set(), ()
                    if nprops:
                        if brace_depth == 0 and not pending and not is_branch and ln.startswith(req_var + "."):
                            uncond_nulls.update(p for p in nprops if p != "id")
                        else:
                            return False, set(), set(), set(), ()
                brace_depth += ln.count("{") - ln.count("}")
                if is_branch and not ln.endswith("{") and ";" not in ln:
                    pending = True
                elif ends:
                    pending = False
        for mname, _s, bs, be in bodies[1:]:
            if mname == ep.service_method:
                continue
            if any(p != "Id" for p in _SET_NULL_RE.findall(masked[bs:be])):
                return False, set(), set(), set(), ()

    dropped: set[str] = set()
    now_volatiles: set[str] = set()
    transformed_fields: set[str] = set()
    if vo_field_names and bodies and mode != "status" and not is_put_update:
        entry_body_post = masked[bodies[0][2]:bodies[0][3]]
        for tm in re.finditer(r"\.set([A-Z]\w*)\s*\(\s*[a-z]\w*\s*\(", entry_body_post):
            t_name = tm.group(1)[0].lower() + tm.group(1)[1:]
            if t_name != "id" and t_name in vo_field_names:
                transformed_fields.add(t_name)
    if do_fields and vo_field_names and bodies and mode != "status":
        all_body_text = "\n".join(masked[bs:be] for _m, _s, bs, be in bodies)
        entry_body = masked[bodies[0][2]:bodies[0][3]]
        do_hits = re.findall(r"BeanUtils\.toBean\s*\(\s*\w+\s*,\s*(\w+DO)\.class\s*\)", entry_body)
        if not do_hits:
            do_hits = re.findall(r"\b(\w+DO)\s+\w+\s*=\s*\w+Convert\.INSTANCE\.convert\s*\(", entry_body)
        if is_put_update:
            for nm in re.finditer(r"\.set([A-Z]\w*)\s*\(\s*(?:LocalDateTime\.now|new\s+Date)\b", all_body_text):
                p_name = nm.group(1)[0].lower() + nm.group(1)[1:]
                if p_name != "id":
                    now_volatiles.add(p_name)
        if len(set(do_hits)) == 1 and do_hits[0] in do_fields:
            target_do = do_fields[do_hits[0]]
            if (
                is_put_update
                and "name" not in vo_field_names
                and "name" in target_do
                and re.search(
                    r"(?:BeanUtils\.toBean\s*\([^;]*\)\s*(?:\.\s*set[A-Z]\w*\s*\([^;]*\)\s*)*|[uU]pdate\w*\s*)\.\s*setName\s*\(",
                    entry_body,
                )
            ):
                return False, set(), set(), set(), ()
            for fname in vo_field_names:
                if fname == "id" or fname in target_do:
                    continue
                cap = fname[0].upper() + fname[1:] if fname else ""
                if not re.search(rf"\.(?:get|is){re.escape(cap)}\s*\(", all_body_text):
                    dropped.add(fname)
    if analysis_ctx is not None:
        analysis_ctx["volatiles"] = frozenset(now_volatiles)
        analysis_ctx["transformed"] = frozenset(transformed_fields)

    if mode == "create_or_update" and ep.verb.casefold() == "post" and bodies:
        all_body_text_create = "\n".join(masked[bs:be] for _m, _s, bs, be in bodies)
        if re.search(r"\bvalidate\w*NotExists\s*\(\s*\)", all_body_text_create):
            return False, set(), set(), set(), ()
        _m0, s0, bs0, _be0 = bodies[0]
        has_tx = bool(re.search(r"@Transactional\b", masked[max(0, s0 - 250):bs0]))
        if (
            not has_tx
            and companion_specs
            and re.search(r"\bvalidate\w*Confirmed\s*\(", all_body_text_create)
            and re.search(
                r"Obj(?:ect)?Util\.notEqual\s*\([^;\n]*\.get[A-Z]\w*Id\s*\(\s*\)\s*,\s*[^;\n]*\.get[A-Z]\w*Id\s*\(\s*\)",
                all_body_text_create,
            )
        ):
            return False, set(), set(), set(), ()

    if is_put_update and not allow_child_mappers:
        for se in companion_specs:
            if not se.destructive_delete:
                continue
            has_live_readback = bool(
                se.readback_entity
                and se.readback_query_field
                and not se.readback_query_field.startswith("payload:")
            )
            has_on_remove_readback = bool(
                se.trigger_mode == "on_remove"
                and se.trigger_fields
                and all(tf in vo_field_names for tf in se.trigger_fields)
            )
            if not (has_live_readback or has_on_remove_readback):
                return False, set(), set(), set(), ()

    out_effects: tuple[object, ...] = (
        tuple(status_side_effects) if mode == "status" else tuple(companion_specs)
    )
    return True, uncond_nulls, dropped, cond_side_effect_fields, out_effects


def is_child_delete_unsafe(mapper_name: str, verb: str) -> bool:
    return bool(_AUTH_PERMISSION_MAPPER_RE.search(mapper_name))


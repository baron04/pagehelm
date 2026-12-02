"""Validation rules, companion readback, and provenance checks for convention_writes."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation
import re
from typing import Callable
import unicodedata

from ..execution.submit_contract import same_value, scalar_text
from ..execution.value_source import (
    Entry,
    SourceLedger,
    check_entries,
    cn_number,
)
from ..goal.skill_literals import _existing_append_supplied, literal_supplied
from .errors import (
    BusinessMutationIndeterminate,
    BusinessMutationRefusedError,
    BusinessToolRequestError,
)
from .write_pipeline import (
    non_volatile_snapshot,
    require_append_preservation,
    restricted_snapshot_digests,
    verify_entry_provenance,
    verify_preservation_snapshot,
)
from .convention_write_specs import (
    _MISSING,
    _SECRET_FIELD,
    _STRIP_LABEL_UNIT_RE,
    CompanionWriteSpec,
    ConventionFieldSpec,
    ConventionUpdateSpec,
    ConventionWritePort,
    ValidationRuleSpec,
    effect_value,
    resolve_spec_field,
    write_capabilities_of,
)

def _is_empty_rule_val(val: object) -> bool:
    if val is None or val == "":
        return True
    if isinstance(val, (list, tuple, dict, set)) and not val:
        return True
    return False


def _sortable_date_value(val: object) -> tuple[int, int | str] | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return (0, int(val))
    if isinstance(val, str):
        cleaned = re.sub(r"\.0+$", "", re.sub(r"^(\d{4}-\d{2}-\d{2})[Tt](\d{2}:\d{2})", r"\1 \2", val.strip()))
        if not cleaned:
            return None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                return (0, int(datetime.strptime(cleaned, fmt).timestamp() * 1000))
            except ValueError:
                continue
        return (1, cleaned)
    return None


def _cond_value_matches(actual: object, expected: object) -> bool:
    if isinstance(actual, bool) or isinstance(expected, bool):
        return type(actual) is type(expected) and actual == expected
    if actual is None or expected is None:
        return actual is expected
    return same_value(actual, expected) or str(actual).strip() == str(expected).strip()


def evaluate_validation_rules(
    rules: tuple[ValidationRuleSpec, ...],
    payload: dict[str, object],
    field_lookup: Callable[[str], "ConventionFieldSpec | None"] | None = None,
) -> list[str]:
    """Evaluate pre-card declarative rules against assembled payload and return human errors."""
    if not rules:
        return []

    def _lbl(fname: str) -> str:
        f_sp = field_lookup(fname) if callable(field_lookup) else None
        if f_sp is not None and f_sp.label:
            return f"{f_sp.label}（{f_sp.name}）"
        return fname

    errors: list[str] = []
    for rule in rules:
        if rule.kind == "paired_required":
            present = [f for f in rule.fields if not _is_empty_rule_val(payload.get(f))]
            if 0 < len(present) < len(rule.fields):
                missing = "、".join(_lbl(f) for f in rule.fields if _is_empty_rule_val(payload.get(f)))
                errors.append(f"{rule.message}（请补充：{missing}）")
        elif rule.kind == "date_order":
            s_val = _sortable_date_value(payload.get(rule.fields[0]))
            e_val = _sortable_date_value(payload.get(rule.fields[1]))
            if s_val is not None and e_val is not None and s_val[0] == e_val[0] and e_val[1] < s_val[1]:
                errors.append(rule.message)
        elif rule.kind == "not_equal":
            v1, v2 = payload.get(rule.fields[0]), payload.get(rule.fields[1])
            if not _is_empty_rule_val(v1) and not _is_empty_rule_val(v2) and _cond_value_matches(v1, v2):
                errors.append(rule.message)
        elif rule.kind == "conditional_required":
            cval = payload.get(rule.condition_field)
            if rule.condition_values:
                triggered = any(_cond_value_matches(cval, cv) for cv in rule.condition_values)
            else:
                triggered = bool(cval) and not _is_empty_rule_val(cval)
            if triggered:
                missing_list = [_lbl(f) for f in rule.fields if _is_empty_rule_val(payload.get(f))]
                if missing_list:
                    errors.append(f"{rule.message}（缺少：{'、'.join(missing_list)}）")
        elif rule.kind == "at_least_one":
            if all(_is_empty_rule_val(payload.get(f)) for f in rule.fields):
                labels = "、".join(_lbl(f) for f in rule.fields)
                errors.append(f"{rule.message}（至少填写一项：{labels}）")
    return list(dict.fromkeys(errors))


def _companion_is_triggered(
    item: CompanionWriteSpec,
    port: object,
    spec: "ConventionUpdateSpec",
    payload: dict,
    *,
    before_record: dict,
    changed: dict,
) -> bool:
    mode = item.trigger_mode or "always"
    if mode == "always":
        return True
    if not item.trigger_fields:
        return True
    if mode == "on_field_change":
        return any(tf in changed for tf in item.trigger_fields)
    if mode == "on_field_present":
        return any(not _is_empty_rule_val(payload.get(tf)) for tf in item.trigger_fields)
    if mode == "on_remove":
        for tf in item.trigger_fields:
            f_sp = spec.resolve_field(tf)
            b_val = (
                extract_projected_field_value(port, spec, f_sp, before_record)
                if f_sp is not None
                else before_record.get(tf)
            )
            if b_val is _MISSING or b_val is None:
                b_list: list[object] = []
            elif isinstance(b_val, (list, tuple, set)):
                b_list = list(b_val)
            else:
                b_list = [b_val]
            a_val = payload.get(tf)
            a_list = (
                list(a_val)
                if isinstance(a_val, (list, tuple, set))
                else ([] if a_val is None else [a_val])
            )
            if {str(x) for x in b_list} - {str(x) for x in a_list}:
                return True
        return False
    return True


def evaluate_update_companions(
    port: object,
    spec: "ConventionUpdateSpec",
    record_id: object,
    payload: dict,
    *,
    before_record: dict,
    changed: dict,
) -> list[tuple[CompanionWriteSpec | str, bool, int | None]]:
    """Evaluate companion write triggers and enforce pre-dispatch child row count reads on destructive deletes."""
    evaluated: list[tuple[CompanionWriteSpec | str, bool, int | None]] = []
    has_cap = "companion_readback" in write_capabilities_of(port)
    count_fn = getattr(port, "count_companion_rows", None) if has_cap else None
    for item in spec.side_effects or ():
        if not isinstance(item, CompanionWriteSpec):
            if isinstance(item, str) and item.strip():
                evaluated.append((item, True, None))
            continue
        triggered = _companion_is_triggered(
            item,
            port,
            spec,
            payload,
            before_record=before_record,
            changed=changed,
        )
        delete_count: int | None = None
        if triggered and item.destructive_delete:
            if not callable(count_fn):
                raise BusinessToolRequestError(
                    f"修改「{spec.label}」会触发对「{item.target}」的删除并重建，"
                    "但当前端口未声明同账号写前子表行数读取能力（companion_readback），"
                    "无法核验受影响记录数；请改用页面表单确认或仅修改不触发重建的字段。"
                )
            delete_count = count_fn(
                spec,
                record_id,
                payload,
                before_record=before_record,
                side_effect=item.to_dict(),
                changed=changed,
            )
            if delete_count is None or isinstance(delete_count, bool) or not isinstance(delete_count, int) or delete_count < 0:
                raise BusinessToolRequestError(
                    f"修改「{spec.label}」会触发对「{item.target}」的删除并重建，"
                    f"但当前账号无法写前读取受影响子表记录数（{item.readback_entity or '无只读子表接口'}），"
                    "已按 fail-closed 拦截；请改用页面表单确认或仅修改不触发重建的字段。"
                )
        evaluated.append((item, triggered, delete_count))
    return evaluated


def run_companion_readback(
    port: object,
    spec: object,
    record_id: object,
    payload: dict,
    *,
    before_record: dict | None,
    after_record: dict,
    side_effects: list[dict] | tuple,
) -> list[dict]:
    """Verify declared companion writes via capability-gated port readback or mark as unverified."""
    if not side_effects:
        return []
    pending: list[object] = []
    results: list[dict] = []
    for se in side_effects:
        if isinstance(se, dict) and se.get("triggered") is False:
            results.append({
                "effect": "companion_write",
                "target": se.get("target", ""),
                "verified": True,
                "not_triggered": True,
                "note": "本次修改未触及触发字段，未执行伴生写入",
            })
        else:
            pending.append(se)
    if not pending:
        return results
    verify_companion_fn = (
        getattr(port, "verify_companion_readback", None)
        if "companion_readback" in write_capabilities_of(port)
        else None
    )
    if callable(verify_companion_fn):
        results.extend(
            verify_companion_fn(
                spec,
                record_id,
                payload,
                before_record=before_record,
                after_record=after_record,
                side_effects=pending,
            )
            or ()
        )
        return results
    results.extend(
        {
            "effect": "companion_write",
            "target": se.get("target", "") if isinstance(se, dict) else str(se),
            "verified": False,
            "note": "写后未核验（未声明或无同账号回读接口）",
        }
        for se in pending
    )
    return results


def _record_display_name(record: dict, name_fields: tuple[str, ...], id_field: str) -> str:
    for key in name_fields:
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return str(record.get(id_field, ""))


def _non_volatile_snapshot(record: dict, volatile: frozenset[str]) -> dict:
    return non_volatile_snapshot(record, volatile, secret_pattern=_SECRET_FIELD)


def _restricted_snapshot_digests(record: dict, volatile: frozenset[str]) -> dict[str, str]:
    """Digest excluded sensitive/config fields by hashed field name without exposing keys or values."""
    return restricted_snapshot_digests(record, volatile, secret_pattern=_SECRET_FIELD)


def _values_equal(left, right, *, kind: str = "") -> bool:
    if kind in {"id_array", "string_array"}:
        if not isinstance(left, list) or not isinstance(right, list):
            return False
        return len(left) == len(right) and [str(x) for x in left] == [str(x) for x in right]
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    return same_value(left, right)


def extract_projected_field_value(port, spec, f_spec: ConventionFieldSpec, record: dict):
    """Read a flat or 1:N-projected field value from a target record, returning ``_MISSING`` if absent."""
    if not isinstance(record, dict):
        return _MISSING
    if f_spec.name in record:
        val = record[f_spec.name]
        if val is not None or not f_spec.readback_projection:
            return val
    extract_fn = (
        getattr(port, "extract_preserved_field", None)
        if "preserved_field_extraction" in write_capabilities_of(port)
        else None
    )
    if callable(extract_fn):
        custom = extract_fn(spec, f_spec, record)
        if custom is not _MISSING and custom is not None:
            return custom
    if f_spec.readback_projection:
        col_name, item_key = f_spec.readback_projection
        if col_name in record and isinstance(record[col_name], list):
            return [
                row[item_key]
                for row in record[col_name]
                if isinstance(row, dict) and row.get(item_key) is not None
            ]
    return _MISSING


def _snapshot_preserved(before: dict, after: dict, *, ignore: frozenset[str]) -> list[str]:
    return verify_preservation_snapshot(before, after, ignore=ignore, values_equal=_values_equal)


def _violates_optional_bounds(f_spec: ConventionFieldSpec, val: object) -> bool:
    if val is None or isinstance(val, bool):
        return False
    if isinstance(val, (int, float)):
        if f_spec.minimum is not None and val < f_spec.minimum:
            return True
        if f_spec.maximum is not None and val > f_spec.maximum:
            return True
    if isinstance(val, str):
        if f_spec.min_length is not None and len(val) < f_spec.min_length:
            return True
        if f_spec.max_length is not None and len(val) > f_spec.max_length:
            return True
    return False


def _entry_provenance_ok(
    entry: Entry,
    scoped_cands: list[tuple[str, str]],
    texts: tuple[str, ...] | list[str],
    *,
    receipts: tuple[str, ...] = (),
) -> bool:
    """Validate one field entry against user texts, scoped candidates, and turn receipts."""
    return verify_entry_provenance(entry, scoped_cands, texts, receipts=receipts)


def collect_provenance_context(
    existing_values: dict[str, tuple[str, ...]] | None,
) -> tuple[SourceLedger, tuple[str, ...]]:
    """Populate a ``SourceLedger`` and receipt strings from ``existing_values``."""
    ledger = SourceLedger()
    receipt_vals: tuple[str, ...] = ()
    if existing_values:
        receipt_vals = tuple(
            str(v).strip() for v in existing_values.get("__receipt__", ())
            if isinstance(v, str) and v.strip()
        )
        for binding, vals in existing_values.items():
            if binding == "__receipt__":
                continue
            for v in vals:
                ledger.add_candidates([(binding, v)])
    return ledger, receipt_vals


_PAREN_REF_RE = re.compile(r"^(.+?)\s*[（(]([^()（）]+)[）)]\s*$")
_ORDINAL_STAGE_RE = re.compile(r"^第?\s*([0-9]+|[零〇一二两三四五六七八九十百千万]+)\s*([期批轮次])$")
_TEXT_ORDINAL_RE = re.compile(r"第\s*([0-9]+|[零〇一二两三四五六七八九十百千万]+)\s*([期批轮次])")


def _parse_ordinal_int(token: str) -> int | None:
    raw = str(token or "").strip()
    if not raw:
        return None
    if raw.isdigit():
        return int(raw)
    return cn_number(raw)


def _reference_token_variants(token: str) -> set[str]:
    """Expand safe ID/label, parenthesized display, and ordinal period forms for FK matching."""
    out: set[str] = set()
    queue: list[str] = [str(token or "").strip()]
    while queue:
        cur = queue.pop().strip()
        if not cur or cur in out:
            continue
        out.add(cur)
        if "/" in cur:
            leaf = cur.rsplit("/", 1)[-1].strip()
            if leaf and leaf not in out:
                queue.append(leaf)
        m_paren = _PAREN_REF_RE.match(cur)
        if m_paren is not None:
            for part in (m_paren.group(1).strip(), m_paren.group(2).strip()):
                if part and part not in out:
                    queue.append(part)
        m_ord = _ORDINAL_STAGE_RE.match(cur)
        if m_ord is not None:
            num = _parse_ordinal_int(m_ord.group(1))
            unit = m_ord.group(2)
            if num is not None and num > 0:
                out.add(str(num))
                out.add(f"第{num}{unit}")
                out.add(f"{num}{unit}")
    return out


def _boolean_field_stems(f_spec: ConventionFieldSpec) -> tuple[str, ...]:
    """Derive clean semantic stems from a boolean field label/name without matching bare 是否 prefixes."""
    raw_candidates: list[str] = []
    if f_spec.label:
        raw_candidates.extend(re.split(r"[（(\[/\s,，;；:：]+", f_spec.label))
    if f_spec.name:
        raw_candidates.append(f_spec.name)
    stems: list[str] = []
    skip_generic = {"true", "false", "boolean", "bool", "status", "flag", "state", "状态", "开关", "标识", "标志"}
    for raw in raw_candidates:
        cleaned = str(raw or "").strip()
        if not cleaned:
            continue
        stripped = re.sub(r"^(?:是否|能否|可否|有无)", "", cleaned)
        stripped = re.sub(r"(?:状态|开关|标识|标志)$", "", stripped).strip()
        cands = (stripped,) if (cleaned != stripped and stripped) else (cleaned,)
        for cand in cands:
            if not cand or cand.lower() in skip_generic:
                continue
            has_cjk = bool(re.search(r"[\u4e00-\u9fff]", cand))
            if (has_cjk and len(cand) >= 2) or (re.fullmatch(r"[A-Za-z0-9_-]{3,}", cand)):
                if cand not in stems:
                    stems.append(cand)
    stems.sort(key=len, reverse=True)
    return tuple(stems)


def _infer_boolean_intent(raw_val: object, stems: tuple[str, ...]) -> bool | None:
    if isinstance(raw_val, bool):
        return raw_val
    s = str(raw_val or "").strip()
    sl = s.lower()
    if sl in {"true", "是", "开启", "启用", "打开", "允许", "设为默认"}:
        return True
    if sl in {"false", "否", "关闭", "停用", "禁用", "取消", "不启用", "不允许"}:
        return False
    if not stems:
        return None
    norm = re.sub(r"^(?:设为|改为|置为|变成|选为)\s*", "", s)
    neg_head = re.compile(
        r"^(?:不允许|不可|不能|不要|不得|不用|不准|不予|禁止|严禁|拒绝|取消|关闭|停用|禁用|未|免|非|别|勿|不|not\s+|no\s+|non-?)(?:启用|开启|设为|做)?\s*",
        re.I,
    )
    m_neg = neg_head.match(norm)
    if m_neg:
        rest = norm[m_neg.end():].strip()
        if any(rest.casefold() == st.casefold() for st in stems):
            return False
    pos_head = re.sub(r"^(?:允许|启用|开启|要)\s*", "", norm).strip()
    if any(pos_head.casefold() == st.casefold() for st in stems):
        return True
    return None


def _stem_pattern(stem: str) -> str:
    esc = re.escape(stem)
    if re.fullmatch(r"[A-Za-z0-9_-]+", stem):
        return rf"(?<![A-Za-z0-9_]){esc}(?![A-Za-z0-9_])"
    return esc


def validate_single_field_provenance(
    f_spec: ConventionFieldSpec,
    raw_val: object,
    *,
    old_val: object = None,
    texts: tuple[str, ...],
    prompt: str,
    joined_words: str,
    ledger: SourceLedger,
    receipt_vals: tuple[str, ...],
    existing_values: dict[str, tuple[str, ...]] | None,
    allow_append: bool = True,
    allow_existing_candidates: bool = True,
    allow_fk_candidates: bool = True,
    enum_tokens_fn=None,
    reference_variants_fn=None,
) -> None:
    """Validate provenance for one field input against user texts, scoped candidates, and receipts."""
    label = f_spec.label or f_spec.name

    # 1. Check append overwrite protection on strings (including clearing to None)
    if allow_append and (isinstance(raw_val, str) or raw_val is None):
        val_for_append = raw_val if isinstance(raw_val, str) else ""
        require_append_preservation(
            prompt,
            (((label, f_spec.name), old_val, val_for_append),),
            error_factory=lambda _overwritten, _lbl=label: BusinessToolRequestError(
                f"用户要求在「{_lbl}」中追加或补充内容，当前修改覆盖或清空了原有内容；"
                "请先读取并保留目标记录该字段原值，再在其后追加本次内容。"
            ),
        )

    field_cands = (
        {
            *existing_values.get(label, ()),
            *existing_values.get(f_spec.name, ()),
        }
        if allow_existing_candidates and existing_values else set()
    )
    scoped_cands = [
        (cand.binding, cand.value) for cand in ledger.candidates
        if (
            (allow_existing_candidates and cand.binding in {label, f_spec.name})
            or (f_spec.reference_entity and (allow_fk_candidates or allow_existing_candidates) and cand.binding == f_spec.reference_entity)
            or (allow_existing_candidates and cand.binding and cand.binding.endswith("." + f_spec.name))
        )
    ]

    # 2. Boolean fields
    if f_spec.kind == "boolean":
        if raw_val is not None:
            if str(raw_val) in field_cands:
                return
            stems = _boolean_field_stems(f_spec)
            bool_intent = _infer_boolean_intent(raw_val, stems)
            if bool_intent is not None:
                neg_prefix = re.compile(
                    r"(?:不允许|不可|不能|不要|不得|不用|不准|不予|禁止|严禁|拒绝|取消|别|勿)|"
                    r"(?:关闭|停用|禁用|未|免|非|不|\bnot|\bno|\bnon-?)\s*$",
                    re.I,
                )
                pos_pat = re.compile(
                    r"(?<![A-Za-z0-9_])true(?![A-Za-z0-9_])|开启|启用|打开|允许|设为默认|"
                    r"(?:设为|改为|置为|变成|选为|[：:=]\s*)是(?=$|[\s）)])",
                    re.I,
                )
                neg_pat = re.compile(
                    r"(?<![A-Za-z0-9_])false(?![A-Za-z0-9_])|关闭|停用|禁用|取消默认|取消启用|"
                    r"(?:设为|改为|置为|变成|选为|[：:=]\s*)否(?=$|[\s）)])",
                    re.I,
                )
                stem_pat = (
                    re.compile("|".join(_stem_pattern(st) for st in stems), re.I)
                    if stems
                    else None
                )
                positive_bool = False
                negative_bool = False
                for clause in re.split(r"[，,。；;！!\n]+", joined_words):
                    for m in pos_pat.finditer(clause):
                        if neg_prefix.search(clause[:m.start()]):
                            negative_bool = True
                        else:
                            positive_bool = True
                    for m in neg_pat.finditer(clause):
                        if not neg_prefix.search(clause[:m.start()]):
                            negative_bool = True
                    if stem_pat is not None:
                        for m in stem_pat.finditer(clause):
                            prefix = clause[:m.start()].rstrip()
                            if prefix.endswith(("是否", "能否", "可否", "有无")):
                                continue
                            if neg_prefix.search(prefix):
                                negative_bool = True
                            else:
                                positive_bool = True
                if (bool_intent is True and positive_bool) or (bool_intent is False and negative_bool):
                    return
            raise BusinessToolRequestError(
                f"布尔字段「{label}」的值「{raw_val}」未在用户原话中找到依据。"
            )
        return

    # 3. Reference fields (single FK or ID array)
    if f_spec.reference_entity and raw_val is not None:
        tokens = raw_val if isinstance(raw_val, list) else [raw_val]
        text_ordinals: set[str] = set()
        for t in texts:
            for m_ord in _TEXT_ORDINAL_RE.finditer(str(t or "")):
                num = _parse_ordinal_int(m_ord.group(1))
                unit = m_ord.group(2)
                if num is not None and num > 0:
                    text_ordinals.add(str(num))
                    text_ordinals.add(f"第{num}{unit}")
                    text_ordinals.add(f"{num}{unit}")
        cand_variants: set[str] = set()
        cand_exact: set[str] = set()
        for _, c_val in scoped_cands:
            s_cand = str(c_val or "").strip()
            if not s_cand:
                continue
            cand_exact.add(s_cand)
            cand_variants.update(_reference_token_variants(s_cand))
            if callable(reference_variants_fn):
                cand_variants.update(str(v).strip() for v in (reference_variants_fn(f_spec, s_cand) or ()) if str(v).strip())
        for tok in tokens:
            s_tok = str(tok).strip()
            leaf = s_tok.rsplit("/", 1)[-1].strip()
            if s_tok == "根节点" and re.search(r"根|顶层|顶级|一级", joined_words):
                continue
            if (literal_supplied(s_tok, texts)
                    or (leaf and literal_supplied(leaf, texts))
                    or any(c_val in {s_tok, leaf} for _, c_val in scoped_cands)):
                continue
            tok_variants = _reference_token_variants(s_tok)
            if callable(reference_variants_fn):
                tok_variants.update(str(v).strip() for v in (reference_variants_fn(f_spec, s_tok) or ()) if str(v).strip())
            if tok_variants & cand_variants:
                continue
            if any(variant in cand_exact or literal_supplied(variant, texts) for variant in tok_variants):
                continue
            if tok_variants & text_ordinals and (cand_variants or _ORDINAL_STAGE_RE.match(s_tok)):
                continue
            raise BusinessToolRequestError(
                f"关联字段「{label}」的目标「{s_tok[:60]}」未在用户原话或已读候选中找到依据。"
            )
        return

    # 4. Non-reference ID / string arrays
    if f_spec.kind in {"id_array", "string_array"} and raw_val is not None:
        if not isinstance(raw_val, list):
            raise BusinessToolRequestError(f"数组字段「{label}」须传数组。")
        for elem in raw_val:
            s_elem = scalar_text(elem).strip()
            if not s_elem:
                continue
            if literal_supplied(s_elem, texts):
                continue
            if not _entry_provenance_ok(Entry(label, s_elem, kind="text"), scoped_cands, texts):
                raise BusinessToolRequestError(
                    f"字段「{label}」的元素「{s_elem[:60]}」未在用户原话或已读候选中找到依据。"
                )
        return

    # 5. Dictionary enum fields
    if f_spec.enum_type and raw_val is not None:
        s_tok = str(raw_val).strip()
        synonyms = {
            "开启": ("开启", "启用", "正常", "有效"),
            "关闭": ("关闭", "停用", "禁用"),
        }
        accepted_list: list[str] = [s_tok, *synonyms.get(s_tok, ())]
        if callable(enum_tokens_fn):
            for tok in enum_tokens_fn(f_spec, raw_val) or ():
                tok_s = str(tok).strip()
                if tok_s:
                    accepted_list.append(tok_s)
                    accepted_list.extend(synonyms.get(tok_s, ()))
        accepted = tuple(dict.fromkeys(accepted_list))
        if any(literal_supplied(w, texts) for w in accepted) or any(w in field_cands for w in accepted):
            return
        ortho_table = str.maketrans({"劵": "券", "帐": "账"})
        elide_re = re.compile(r"之([前后内中外])")

        def _variants(val_text: str) -> tuple[str, ...]:
            folded = unicodedata.normalize("NFKC", val_text).translate(ortho_table)
            elided = elide_re.sub(r"\1", folded)
            return tuple(dict.fromkeys(v for v in (val_text, folded, elided) if v))

        folded_texts = tuple(
            var
            for t in texts
            if isinstance(t, str) and t
            for var in _variants(t)
        )
        folded_cands = {var for c in field_cands if isinstance(c, str) and c for var in _variants(c)}
        if any(
            literal_supplied(w_var, folded_texts) or w_var in folded_cands
            for w in accepted
            for w_var in _variants(w)
        ):
            return
        raise BusinessToolRequestError(
            f"枚举字段「{label}」的选项「{s_tok[:60]}」未在用户原话中找到依据。"
        )

    # 6. Scaled integer fields (e.g. unit_scale=100 fen, unit_scale=10 zhe)
    if f_spec.unit_scale > 1 and raw_val is not None:
        _verify_scaled_number_provenance(f_spec, raw_val, texts, receipts=receipt_vals)
        return

    # 7. Date / datetime inputs (both string dates and integer epoch-ms timestamps)
    if f_spec.date_kind and raw_val is not None and not isinstance(raw_val, bool):
        val_str = raw_val.strip() if isinstance(raw_val, str) else scalar_text(raw_val).strip()
        if val_str:
            if not _entry_provenance_ok(Entry(label, val_str, kind="text"), scoped_cands, texts, receipts=receipt_vals):
                raise BusinessToolRequestError(
                    f"字段「{label}」的日期时间值「{val_str}」未在用户原话或本轮时间换算中找到依据，请向用户确认。"
                )
            return

    # 8. Plain strings: literal in user text, safe append over old_val, or scoped candidate
    if f_spec.kind == "string" and isinstance(raw_val, str) and raw_val:
        if literal_supplied(raw_val, texts):
            return
        if allow_append:
            allowed_old = (old_val,) if isinstance(old_val, str) and old_val else ()
            unquoted_prompt = re.sub(
                r"「[^」]*」|『[^』]*』|“[^”]*”|‘[^’]*’|\"[^\"]*\"|'[^']*'",
                " ",
                str(prompt or ""),
            )
            if isinstance(old_val, str) and old_val:
                unquoted_prompt = unquoted_prompt.replace(old_val, " ")
            has_overwrite_verb = bool(
                re.search(r"改成|改为|设为|设置为|替换为?|覆盖为?|重设为|更新为|\breplace\b", unquoted_prompt, re.I)
            )
            has_append_verb = bool(
                re.search(r"追加|补充|附上|加上|续写|后面加|末尾加|在原.*基础上|\bappend\b", unquoted_prompt, re.I)
            )
            if has_overwrite_verb and not has_append_verb:
                if _existing_append_supplied(raw_val, texts, allowed_old):
                    raise BusinessToolRequestError(
                        f"用户本轮要求将字段「{label}」直接改为指定新内容，请只传本次要求的新值，不要拼接原有旧值前缀。"
                    )
            elif _existing_append_supplied(raw_val, texts, allowed_old):
                return
        if allow_existing_candidates and raw_val in field_cands and re.search(r"同上|一样|相同|沿用|复制|照旧", joined_words):
            return
        raise BusinessToolRequestError(
            f"字段「{label}」的值「{raw_val[:60]}」不是用户原话提供的内容（若为追加请保留原值前缀），不能自行编造或改写。"
        )

    # 9. Numbers / integers (unit_scale == 1)
    if f_spec.kind in {"integer", "number"} and raw_val is not None and not isinstance(raw_val, bool):
        if not _entry_provenance_ok(Entry(label, scalar_text(raw_val), kind="text"), scoped_cands, texts, receipts=receipt_vals):
            raise BusinessToolRequestError(
                f"字段「{label}」的数值「{raw_val}」未在用户原话或本轮 SQL 计算回执中找到依据"
                "（若该数值由本轮已读原值与用户给定的增减额/比例计算得出，请先调用 sql 执行算式如 "
                "SELECT 原值 + 变动值 留存计算回执后再重新调用写工具；若确系用户未提供的数值，请用 need_input 向用户确认）。"
            )


def _verify_scaled_number_provenance(
    f_spec: ConventionFieldSpec,
    raw_val,
    texts: tuple[str, ...],
    *,
    receipts: tuple[str, ...] = (),
) -> None:
    joined = "\n".join(texts)
    label = f_spec.label or f_spec.name
    s_raw = str(raw_val).strip()
    receipt_set = {str(r).strip() for r in receipts if isinstance(r, str) and r.strip()}
    if f_spec.unit_scale == 100:
        if s_raw in {"0", "0.0", "0.00", "0元", "0块", "0分"} and re.search(r"无门槛|不限|免费|零|(?<![\d.])0(?![\d.])", joined):
            return
        m_unit = re.fullmatch(r"(-?\d+(?:\.\d{1,2})?)\s*(元|块|分)", s_raw)
        if m_unit:
            num_str, unit = m_unit.group(1), m_unit.group(2)
            dec = Decimal(num_str)
            if dec == 0 and re.search(r"无门槛|不限|免费|零|(?<![\d.])0(?![\d.])", joined):
                return
            if unit in ("元", "块"):
                fen_str = scalar_text(int((dec * Decimal(100)).to_integral_value()))
                yuan_clean = scalar_text(dec)
                if yuan_clean in receipt_set or num_str in receipt_set or fen_str in receipt_set:
                    return
                if (re.search(r"(?<![\d.])" + re.escape(fen_str) + r"\s*分", joined)
                        or re.search(r"(?<![\d.])" + re.escape(num_str) + r"\s*(?:元|块)", joined)
                        or re.search(r"(?<![\d.])" + re.escape(yuan_clean) + r"\s*(?:元|块)", joined)):
                    return
                if (check_entries(SourceLedger(entries=[Entry(label, yuan_clean, kind="text")]), texts)[0].ok
                        and not re.search(r"(?<![\d.])" + re.escape(yuan_clean) + r"\s*分", joined)):
                    return
                raise BusinessToolRequestError(
                    f"字段「{label}」的金额「{s_raw}」未在用户原话或本轮 SQL 计算回执中找到同单位依据"
                    "（若由原值按增减额算得，请先调 sql 执行算式留存计算回执后再提交）。"
                )
            # unit == "分"
            fen_clean = scalar_text(int(dec))
            yuan_clean = scalar_text(dec / Decimal(100))
            if fen_clean in receipt_set or yuan_clean in receipt_set:
                return
            if (re.search(r"(?<![\d.])" + re.escape(fen_clean) + r"\s*分", joined)
                    or re.search(r"(?<![\d.])" + re.escape(yuan_clean) + r"\s*(?:元|块)", joined)):
                return
            raise BusinessToolRequestError(
                f"字段「{label}」的金额「{s_raw}」未在用户原话或本轮 SQL 计算回执中找到依据"
                "（若由原值按增减额算得，请先调 sql 执行算式留存计算回执后再提交）。"
            )
        raise BusinessToolRequestError(
            f"字段「{label}」在接口中按分存储，请传带明确单位的字符串（如 '25元' 或 '2500分'），并确保数值来自用户原话。"
        )
    if f_spec.unit_scale == 10:
        m_zhe = re.fullmatch(r"(\d+(?:\.\d)?)\s*折", s_raw)
        m_pct = re.fullmatch(r"(\d+)\s*%", s_raw)
        if m_zhe:
            num = Decimal(m_zhe.group(1))
            zhe_clean = scalar_text(num)
            pct_clean = scalar_text(num * Decimal(10))
            if (re.search(r"(?<![\d.])" + re.escape(zhe_clean) + r"\s*折", joined)
                    or re.search(r"(?<![\d.])" + re.escape(pct_clean) + r"\s*%", joined)):
                return
            if (check_entries(SourceLedger(entries=[Entry(label, zhe_clean, kind="text")]), texts)[0].ok
                    and not re.search(r"(?<![\d.])" + re.escape(zhe_clean) + r"\s*%", joined)):
                return
            raise BusinessToolRequestError(f"字段「{label}」的折扣值「{s_raw}」未在用户原话中找到依据。")
        if m_pct:
            num = Decimal(m_pct.group(1))
            pct_clean = scalar_text(num)
            zhe_clean = scalar_text(num / Decimal(10))
            if (re.search(r"(?<![\d.])" + re.escape(pct_clean) + r"\s*%", joined)
                    or re.search(r"(?<![\d.])" + re.escape(zhe_clean) + r"\s*折", joined)):
                return
            raise BusinessToolRequestError(f"字段「{label}」的折扣百分比「{s_raw}」未在用户原话中找到依据。")
        raise BusinessToolRequestError(
            f"字段「{label}」请传带明确单位的折扣字符串（如 '8.5折' 或 '85%'），并确保数值来自用户原话。"
        )


__all__ = [
    "collect_provenance_context",
    "evaluate_update_companions",
    "evaluate_validation_rules",
    "extract_projected_field_value",
    "run_companion_readback",
    "validate_single_field_provenance",
]

"""Application-neutral pure write-operation selection and on-demand lookup."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import math
import re
from urllib.parse import urlsplit

from .operation_spec import OperationExclusionSpec, OperationRegistry, OperationSpec

_GENERIC_LABEL_NOISE = frozenset({
    "管理后台", "管理", "维护", "信息", "列表", "记录", "操作", "数据", "全量", "合并", "更新",
    "新增", "新建", "创建", "修改", "编辑", "变更", "状态", "设置", "配置", "系统", "业务",
})
_STOP_BIGRAMS = frozenset({
    "管理", "后台", "记录", "信息", "操作", "全量", "合并", "更新", "修改", "新建", "新增",
    "创建", "业务", "数据", "列表", "系统", "进行", "需要", "可以", "帮我", "一下", "一个",
    "一条", "这个", "那个", "当前", "已经", "如果", "没有", "不要", "请把", "给我",
})
_CREATE_CUES = ("新建", "创建", "新增", "登记", "添加", "录入", "建立", "发布", "发起", "create", "add", "new")
_UPDATE_CUES = ("修改", "更新", "编辑", "调整", "改成", "改为", "设为", "追加", "补充", "update", "edit", "modify")
_STATUS_CUES = ("审批", "反审批", "审核", "反审", "开启", "关闭", "启用", "停用", "锁定", "解锁", "status", "approve", "toggle", "close", "lock")
_RELATION_CUES = ("分配", "绑定", "解绑", "授权", "关联", "assign", "bind")


@dataclass(frozen=True, slots=True)
class OperationSelection:
    """Deterministic per-turn slotted selection of write operations and negative boundaries."""

    dedicated: tuple[OperationSpec, ...]
    direct_entities: tuple[tuple[str, tuple[OperationSpec, ...]], ...]
    exclusions: tuple[OperationExclusionSpec, ...]
    selected_entities: tuple[str, ...]
    all_shown: bool = False

    def operation_names(self) -> tuple[str, ...]:
        seen: list[str] = []
        for s in self.dedicated:
            if s.name not in seen:
                seen.append(s.name)
        for _ent, specs in self.direct_entities:
            for s in specs:
                if s.name not in seen:
                    seen.append(s.name)
        return tuple(seen)

    def direct_entity_names(self) -> tuple[str, ...]:
        return tuple(ent for ent, _ in self.direct_entities)


def _normalize_route(page_route: str) -> str:
    raw = str(page_route or "").strip()
    if not raw:
        return ""
    parsed = urlsplit(raw)
    frag = parsed.fragment or ""
    path = frag.split("?", 1)[0] if frag.startswith("/") else (parsed.path or raw.split("?", 1)[0])
    cleaned = path.strip().rstrip("/").casefold()
    if not cleaned:
        return "/"
    return cleaned if cleaned.startswith("/") else "/" + cleaned


def _route_segments(route: str) -> tuple[str, ...]:
    norm = _normalize_route(route)
    if norm in {"", "/"}:
        return ()
    return tuple(seg for seg in norm.strip("/").split("/") if seg and not seg.isdigit())


def _cjk_bigrams(text: str) -> list[str]:
    runs = re.findall(r"[\u4e00-\u9fff]{2,}", text)
    out: list[str] = []
    seen: set[str] = set()
    for run in runs:
        if len(run) == 2:
            if run not in _STOP_BIGRAMS and run not in seen:
                seen.add(run)
                out.append(run)
            continue
        for i in range(len(run) - 1):
            bg = run[i : i + 2]
            if bg not in _STOP_BIGRAMS and bg not in seen:
                seen.add(bg)
                out.append(bg)
    return out


def _ascii_tokens(text: str) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for tok in re.findall(r"[a-z0-9][a-z0-9_-]{1,}", text.casefold()):
        if tok not in seen:
            seen.add(tok)
            out.append(tok)
    return out


_ACTION_SUFFIX_RE = re.compile(r"(?:新建|新增|创建|修改|更新|编辑|维护|启停|关闭|审批)$")


def _label_phrases(raw_texts: tuple[str, ...]) -> tuple[str, ...]:
    phrases: list[str] = []
    seen: set[str] = set()
    for raw in raw_texts:
        cleaned = str(raw or "").strip().casefold()
        if not cleaned:
            continue
        for part in re.split(r"[\s/（()）|、,，:：—\-_]+", cleaned):
            p = part.strip()
            if len(p) >= 2 and p not in _GENERIC_LABEL_NOISE and p not in seen:
                seen.add(p)
                phrases.append(p)
            stem = _ACTION_SUFFIX_RE.sub("", p).strip()
            if len(stem) >= 2 and stem != p and stem not in _GENERIC_LABEL_NOISE and stem not in seen:
                seen.add(stem)
                phrases.append(stem)
    return tuple(phrases)


def _detect_intents(text: str) -> set[str]:
    low = str(text or "").casefold()
    intents: set[str] = set()
    if any(w in low for w in _CREATE_CUES):
        intents.add("create")
    if any(w in low for w in _UPDATE_CUES):
        intents.add("update")
    if any(w in low for w in _STATUS_CUES):
        intents.add("status")
    if any(w in low for w in _RELATION_CUES):
        intents.add("relation")
    return intents


def _intent_bonus(kind: str, intents: set[str]) -> float:
    if not intents:
        return 0.0
    k = kind.casefold()
    bonus = 0.0
    if "create" in intents and "create" in k:
        bonus += 3.5
    if "update" in intents and "update" in k:
        bonus += 3.5
    if "status" in intents and ("status" in k or k == "dedicated_special"):
        bonus += 2.0
    if "relation" in intents and "relation" in k:
        bonus += 3.5
    return bonus


def _route_entity_score(route: str, entity: str, route_entities: set[str]) -> float:
    ent_norm = str(entity or "").strip().strip("/").casefold()
    if not ent_norm:
        return 0.0
    if ent_norm in route_entities:
        return 22.0
    r_segs = _route_segments(route)
    if not r_segs:
        return 0.0
    e_segs = tuple(s for s in ent_norm.split("/") if s)
    if not e_segs:
        return 0.0
    if len(e_segs) >= 2 and r_segs[: len(e_segs)] == e_segs:
        return 20.0
    # Match leaf entity segment within the same module prefix (e.g. /mod/item/index vs mod/item)
    if r_segs[0] == e_segs[0]:
        if len(e_segs) >= 2 and e_segs[-1] in r_segs[1:]:
            return 16.0
        return 1.5
    # Single-segment entity name matching route segment (e.g. /items vs items)
    if len(e_segs) == 1 and e_segs[0] in r_segs:
        return 20.0
    return 0.0


def _normalize_aliases(entity_aliases: Mapping[str, tuple[str, ...]] | None) -> dict[str, tuple[str, ...]]:
    if not entity_aliases:
        return {}
    merged: dict[str, list[str]] = {}
    for key, vals in entity_aliases.items():
        norm_k = str(key or "").strip().strip("/").casefold()
        if not norm_k:
            continue
        bucket = merged.setdefault(norm_k, [])
        for v in vals:
            s = str(v or "").strip()
            if s and s not in bucket:
                bucket.append(s)
    return {k: tuple(v) for k, v in merged.items()}


def _build_corpus_df(
    specs: tuple[OperationSpec, ...],
    aliases_norm: Mapping[str, tuple[str, ...]],
) -> dict[str, int]:
    df: dict[str, int] = {}
    for spec in specs:
        aliases = tuple(
            a
            for ent in spec.all_entities()
            for a in aliases_norm.get(ent.casefold(), ())
        )
        blob = " ".join((spec.label, spec.tag, spec.use_when, *aliases)).casefold()
        for bg in set(_cjk_bigrams(blob)):
            df[bg] = df.get(bg, 0) + 1
    return df


def _score_text_against_spec(
    text: str,
    spec: OperationSpec,
    *,
    aliases_norm: Mapping[str, tuple[str, ...]],
    bigram_df: Mapping[str, int],
    weight: float,
) -> float:
    low = str(text or "").strip().casefold()
    if not low:
        return 0.0
    score = 0.0
    ents = tuple(e.casefold() for e in spec.all_entities())
    for ent in ents:
        if len(ent) >= 3 and ent in low:
            score += 24.0
    if len(spec.name) >= 4 and spec.name.casefold() in low:
        score += 28.0

    aliases = tuple(
        a
        for ent in spec.all_entities()
        for a in aliases_norm.get(ent.casefold(), ())
    )
    phrases = _label_phrases((spec.label, spec.tag, *aliases))
    for phrase in phrases:
        if phrase in low:
            score += 10.0 + min(len(phrase), 8) * 1.5

    # Match entity/label slug words in ASCII prompts (e.g., "contacts", "invoices") in deterministic order
    prompt_ascii = _ascii_tokens(low)
    if prompt_ascii:
        spec_ascii = set(_ascii_tokens(" ".join((*ents, spec.name, spec.label, *aliases))))
        for tok in prompt_ascii:
            if len(tok) >= 3 and tok in spec_ascii:
                score += 6.0 + min(len(tok), 8) * 0.5

    # IDF-weighted CJK bigram overlap on label/tag/aliases/use_when
    spec_blob = " ".join((spec.label, spec.tag, spec.use_when, *aliases)).casefold()
    spec_bigrams = set(_cjk_bigrams(spec_blob))
    prompt_bigrams = _cjk_bigrams(low)
    matched_bgs = 0
    for bg in prompt_bigrams:
        if bg in spec_bigrams:
            df = max(1, int(bigram_df.get(bg, 1)))
            score += 6.0 / math.sqrt(df)
            matched_bgs += 1
            if matched_bgs >= 6:
                break

    # Field labels give a general signal when user mentions concrete entity fields
    if spec.field_labels:
        fl_phrases = _label_phrases(spec.field_labels[:20])
        fl_hits = sum(1 for p in fl_phrases if len(p) >= 3 and p in low)
        if fl_hits:
            score += min(fl_hits, 3) * 4.5

    return score * weight


def _select_operations_impl(
    registry: OperationRegistry,
    *,
    page_route: str = "",
    prompt: str = "",
    earlier_requests: tuple[str, ...] = (),
    prior_operations: tuple[str, ...] = (),
    discovered_entities: tuple[str, ...] = (),
    entity_aliases: Mapping[str, tuple[str, ...]] | None = None,
    route_to_entities: Mapping[str, tuple[str, ...]] | None = None,
    max_dedicated: int = 12,
    max_direct_entities: int = 8,
    allow_all_shortcut: bool = True,
    allow_empty_fallback: bool = True,
) -> OperationSelection:
    ded_limit = max(1, int(max_dedicated))
    dir_limit = max(1, int(max_direct_entities))
    dedicated_all = registry.dedicated_specs()
    direct_all = registry.direct_specs()

    # Group direct specs by normalized entity key while preserving canonical first-seen display key
    direct_by_norm: dict[str, tuple[str, list[OperationSpec]]] = {}
    for spec in direct_all:
        norm_e = spec.entity.strip("/").casefold()
        if norm_e not in direct_by_norm:
            direct_by_norm[norm_e] = (spec.entity, [spec])
        else:
            direct_by_norm[norm_e][1].append(spec)

    # Small applications fit entirely inside the turn budget -> show everything without pruning.
    if allow_all_shortcut and len(dedicated_all) <= ded_limit and len(direct_by_norm) <= dir_limit:
        sel_ents_list: list[str] = []
        for s in dedicated_all:
            for ent in s.all_entities():
                if ent not in sel_ents_list:
                    sel_ents_list.append(ent)
        for display_ent, _lst in direct_by_norm.values():
            if display_ent not in sel_ents_list:
                sel_ents_list.append(display_ent)
        for e in registry.exclusions:
            if e.entity not in sel_ents_list:
                sel_ents_list.append(e.entity)
        return OperationSelection(
            dedicated=dedicated_all,
            direct_entities=tuple((display_ent, tuple(lst)) for display_ent, lst in direct_by_norm.values()),
            exclusions=registry.exclusions,
            selected_entities=tuple(sel_ents_list),
            all_shown=True,
        )

    aliases_norm = _normalize_aliases(entity_aliases)
    norm_route = _normalize_route(page_route)
    route_entities: set[str] = set()
    if route_to_entities and norm_route:
        for r_key, ents in route_to_entities.items():
            rk = _normalize_route(r_key)
            if rk and rk != "/" and (norm_route == rk or norm_route.startswith(rk + "/")):
                for ent in ents:
                    route_entities.add(str(ent).strip().strip("/").casefold())

    # Restrict prior_operations matching to dedicated ops (prior direct targets use discovered_entities)
    dedicated_by_name = {s.name: s for s in dedicated_all}
    prior_dedicated_set = {
        str(op).strip()
        for op in prior_operations
        if str(op or "").strip() in dedicated_by_name
    }
    prior_entities: set[str] = set()
    for op_name in prior_dedicated_set:
        sp = dedicated_by_name[op_name]
        for ent in sp.all_entities():
            prior_entities.add(ent.casefold())

    discovered_set = {str(ent).strip().strip("/").casefold() for ent in discovered_entities if str(ent or "").strip()}
    clean_earlier = tuple(str(t).strip() for t in earlier_requests if str(t or "").strip())
    combined_text = "\n".join(t for t in (*clean_earlier, prompt) if t)
    intents = _detect_intents(combined_text)
    bigram_df = _build_corpus_df(registry.specs, aliases_norm)

    def _score_spec(spec: OperationSpec) -> float:
        score = 0.0
        if spec.mode == "propose_operation" and spec.name in prior_dedicated_set:
            score += 60.0
        spec_ents = {e.casefold() for e in spec.all_entities()}
        if spec_ents & prior_entities:
            score += 18.0
        if spec_ents & discovered_set:
            score += 40.0
        best_route = max((_route_entity_score(norm_route, ent, route_entities) for ent in spec_ents), default=0.0)
        score += best_route

        cur_lex = _score_text_against_spec(prompt, spec, aliases_norm=aliases_norm, bigram_df=bigram_df, weight=1.0)
        prev_lex = 0.0
        if clean_earlier:
            for idx, prev_text in enumerate(reversed(clean_earlier[-3:])):
                decay = 0.90 if idx == 0 else (0.55 if idx == 1 else 0.35)
                prev_lex = max(
                    prev_lex,
                    _score_text_against_spec(prev_text, spec, aliases_norm=aliases_norm, bigram_df=bigram_df, weight=decay),
                )
        lex_score = max(cur_lex, prev_lex) + 0.25 * min(cur_lex, prev_lex)
        score += lex_score
        if score > 0.0:
            score += _intent_bonus(spec.kind, intents)
        return score

    # 1. Rank dedicated operations (slot budget: ded_limit)
    scored_dedicated = [(_score_spec(spec), idx, spec) for idx, spec in enumerate(dedicated_all)]
    scored_dedicated.sort(key=lambda item: (-item[0], item[1]))
    chosen_dedicated = tuple(spec for sc, _idx, spec in scored_dedicated[:ded_limit] if sc > 0.0)

    # 2. Rank direct entities (slot budget: dir_limit entities)
    scored_direct_entities: list[tuple[float, int, str, tuple[OperationSpec, ...]]] = []
    for idx, (display_ent, ent_specs) in enumerate(direct_by_norm.values()):
        best_sc = max(_score_spec(s) for s in ent_specs)
        if best_sc > 0.0:
            scored_direct_entities.append((best_sc, idx, display_ent, tuple(ent_specs)))
    scored_direct_entities.sort(key=lambda item: (-item[0], item[1]))
    chosen_direct = tuple((ent, specs) for _sc, _idx, ent, specs in scored_direct_entities[:dir_limit])

    selected_entities_list: list[str] = []
    for sp in chosen_dedicated:
        for ent in sp.all_entities():
            if ent not in selected_entities_list:
                selected_entities_list.append(ent)
    for ent, _specs in chosen_direct:
        if ent not in selected_entities_list:
            selected_entities_list.append(ent)
    selected_ent_cf = {e.casefold() for e in selected_entities_list}

    # 3. Exclusions: all exclusions for selected entities OR matching prompt/route (free of slot budget)
    chosen_exclusions: list[OperationExclusionSpec] = []
    prompt_bgs = set(_cjk_bigrams(combined_text.casefold())) if combined_text else set()
    low_all = combined_text.casefold()
    for excl in registry.exclusions:
        ent_cf = excl.entity.strip("/").casefold()
        matched = ent_cf in selected_ent_cf or ent_cf in discovered_set or ent_cf in route_entities
        if not matched and norm_route:
            matched = _route_entity_score(norm_route, excl.entity, route_entities) >= 16.0
        if not matched and low_all:
            excl_aliases = aliases_norm.get(ent_cf, ())
            phrases = _label_phrases((excl.label, excl.tag, *excl_aliases))
            matched = (len(ent_cf) >= 3 and ent_cf in low_all) or any(p in low_all for p in phrases)
            if not matched and prompt_bgs:
                excl_bgs = set(_cjk_bigrams(" ".join((excl.label, excl.tag, *excl_aliases)).casefold()))
                matched = len(prompt_bgs & excl_bgs) >= 2
        if matched:
            chosen_exclusions.append(excl)
            if excl.entity not in selected_entities_list:
                selected_entities_list.append(excl.entity)

    # 4. Fallback only when ALL three buckets are empty (e.g., ambiguous hub greeting)
    if allow_empty_fallback and not chosen_dedicated and not chosen_direct and not chosen_exclusions and dedicated_all:
        chosen_dedicated = dedicated_all[: min(ded_limit, len(dedicated_all))]
        for sp in chosen_dedicated:
            for ent in sp.all_entities():
                if ent not in selected_entities_list:
                    selected_entities_list.append(ent)

    return OperationSelection(
        dedicated=chosen_dedicated,
        direct_entities=chosen_direct,
        exclusions=tuple(chosen_exclusions),
        selected_entities=tuple(selected_entities_list),
        all_shown=False,
    )


def select_operations(
    registry: OperationRegistry,
    *,
    page_route: str = "",
    prompt: str = "",
    earlier_requests: tuple[str, ...] = (),
    prior_operations: tuple[str, ...] = (),
    discovered_entities: tuple[str, ...] = (),
    entity_aliases: Mapping[str, tuple[str, ...]] | None = None,
    route_to_entities: Mapping[str, tuple[str, ...]] | None = None,
    max_dedicated: int = 12,
    max_direct_entities: int = 8,
) -> OperationSelection:
    """Pure, zero-network per-turn selection of relevant write operations and exclusions."""
    return _select_operations_impl(
        registry,
        page_route=page_route,
        prompt=prompt,
        earlier_requests=earlier_requests,
        prior_operations=prior_operations,
        discovered_entities=discovered_entities,
        entity_aliases=entity_aliases,
        route_to_entities=route_to_entities,
        max_dedicated=max_dedicated,
        max_direct_entities=max_direct_entities,
        allow_all_shortcut=True,
        allow_empty_fallback=True,
    )


def find_operations(
    registry: OperationRegistry,
    query: str,
    *,
    page_route: str = "",
    entity_aliases: Mapping[str, tuple[str, ...]] | None = None,
    route_to_entities: Mapping[str, tuple[str, ...]] | None = None,
    max_dedicated: int = 8,
    max_direct_entities: int = 6,
) -> OperationSelection:
    """On-demand write-operation lookup backing the ``find_operations(query)`` model tool."""
    clean_query = str(query or "").strip()
    if not clean_query:
        return OperationSelection((), (), (), (), all_shown=False)
    return _select_operations_impl(
        registry,
        page_route=page_route,
        prompt=clean_query,
        entity_aliases=entity_aliases,
        route_to_entities=route_to_entities,
        max_dedicated=max_dedicated,
        max_direct_entities=max_direct_entities,
        allow_all_shortcut=False,
        allow_empty_fallback=False,
    )


def format_operation_selection(
    selection: OperationSelection,
    *,
    domain_write_notes: str = "",
    for_search: bool = False,
    definitions: Mapping[str, object] | None = None,
) -> str:
    """Render selected write operations, exclusions, and optional domain notes concisely."""
    lines: list[str] = []
    if selection.dedicated or selection.direct_entities or selection.exclusions or domain_write_notes:
        if for_search:
            lines.append("【写入操作检索结果】")
        elif selection.all_shown:
            lines.append("【当前账号已注册写入操作（已全量列出，* 为必填参数）】")
        else:
            lines.append("【当前回合写入候选（按页面与请求挑选，* 为必填参数；未命中可调用 find_operations 检索）】")
    def_map = definitions or {}
    for spec in selection.dedicated:
        lines.append("- " + spec.format_contract_line(definition=def_map.get(spec.name)))
    for _ent, specs in selection.direct_entities:
        for spec in specs:
            lines.append("- " + spec.format_contract_line(definition=def_map.get(spec.name)))
    for excl in selection.exclusions:
        lines.append("- " + excl.format_exclusion_line())
    notes = str(domain_write_notes or "").strip()
    if notes:
        lines.append(notes)
    return "\n".join(lines)


__all__ = [
    "OperationSelection",
    "find_operations",
    "format_operation_selection",
    "select_operations",
]

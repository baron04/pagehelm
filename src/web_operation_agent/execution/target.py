"""A declared page state that completes the request, and the server's check of it.

A read-only page operation -- open a screen, switch a tab, arrive at a record -- had no
definition of "done" that the server could check. Questions end on an evidence-backed
answer and writes end on a settled receipt, but a navigation ended only when the model
decided to call ``finish``; a model that kept investigating after it had already reached
the page spent the whole step budget on the page it wanted (Phase 8, section 16).

The model declares a page state before acting: an exact same-application path,
selected controls and application-reported facets. A fresh observation can verify
that declared state, but only a pure navigation request may then be settled. A question
or multi-part request may still need another read or action. Declaring a target grants
nothing: every click and navigation is routed, confirmed and settled as before.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from ..schemas import PageObservation
import hashlib
import json
from ..privacy import SENSITIVE_CREDENTIAL_NAME
from ..schemas.browser import MAX_QUERY_KEY_CHARS, MAX_QUERY_VALUE_CHARS

#: How often one turn may restate its target. New evidence can change a goal once or twice;
#: a turn that keeps redefining "done" is flailing, and the ordinary budgets end it.
MAX_TARGET_DECLARATIONS = 3
MAX_SELECTED_CONTROLS = 4
MAX_PATH_CHARS = 500
MAX_CONTROL_NAME_CHARS = 120

#: `selected` is the Runtime's own derived fact for a tab the page marks current only by
#: class (Bootstrap's `.active`, which Odoo 18 notebooks use); see `hydrateSelectionFacts`.
_SELECTED_ATTRS = ("aria-selected", "aria-checked", "aria-pressed", "checked", "selected")
# A bounded guard for conventional named views, not a general intent parser. Unknown
# views and compound page goals still need an application-provided PageState/GoalSpec.
_VIEW_REQUESTS = (
    ("Kanban", re.compile(r"看板|(?<![a-z])kanban(?![a-z])", re.I)),
    ("List", re.compile(r"列表|(?<![a-z])(?:list|table)\s+view(?![a-z])", re.I)),
    ("Calendar", re.compile(r"日历|(?<![a-z])calendar\s+view(?![a-z])", re.I)),
    ("Pivot", re.compile(r"透视表?|(?<![a-z])pivot(?:\s+(?:table|view))?(?![a-z])", re.I)),
    ("Graph", re.compile(r"图表|(?<![a-z])(?:graph|chart)\s+view(?![a-z])", re.I)),
)
_LIST_VIEW_PREFIX = re.compile(
    r"(?:用|以|按|采用|切(?:换)?(?:到|为|成)|换(?:到|为|成)|转(?:到|为)|"
    r"改(?:成|为)|显示(?:为|成))\s*$")
_LIST_VIEW_SUFFIX = re.compile(r"\s*(?:的\s*)?(?:视图|模式|形式)")
_VIEW_ALIASES = {
    "看板": "kanban", "列表": "list", "表格": "list", "table": "list",
    "日历": "calendar", "透视": "pivot", "透视表": "pivot",
    "图表": "graph", "chart": "graph",
}

# This is deliberately a small structural guard, not a semantic intent parser. It
# recognizes explicit presentation verbs, independent of any application's field names.
# Colloquial requests such as "按销售员看看" still need a separately validated goal spec.
_EXPLICIT_FILTER = re.compile(r"筛选|过滤|只(?:看|显示)|仅(?:看|显示)|"
                              r"(?<![a-z])filter(?:ed)?\s+by(?![a-z])", re.I)
_EXPLICIT_GROUP = re.compile(r"分组|归类|(?<![a-z])group(?:ed)?\s+by(?![a-z])", re.I)
_CLEAR_FILTER = re.compile(r"取消(?:[^，。]{0,12})?筛选|清除(?:[^，。]{0,12})?筛选|"
                           r"不只是|不止是|不限于|"
                           r"(?<![a-z])(?:remove|clear)\s+(?:the\s+)?filter|"
                           r"(?<![a-z])not\s+(?:just|only)(?![a-z])", re.I)
_EXPLICIT_HIGHLIGHT = re.compile(
    r"(?:标出|标记|高亮|圈出|找到|highlight|mark|point\s+out)"
    r"[^。；\n]{0,60}?[「“\"]([^」”\"]{1,120})[」”\"]", re.I)


def required_page_controls(prompt: str) -> tuple[str, ...]:
    found = sorted((match.start(), name)
                   for name, pattern in _VIEW_REQUESTS
                   for match in pattern.finditer(prompt)
                   # A Chinese page name such as "销售订单列表" describes the
                   # destination, not an additional selected List control. Explicit
                   # display/switch wording still requires verified view state.
                   if not (name == "List" and match.group() == "列表"
                           and not (_LIST_VIEW_PREFIX.search(prompt[:match.start()])
                                    or _LIST_VIEW_SUFFIX.match(prompt[match.end():]))))
    # "从列表切换到看板" names the origin and the destination. The
    # destination alone is the page state that must be visible at completion.
    transition = re.search(r"(?:切换?|换|转)(?:到|为)\s*", prompt)
    if transition:
        destination = [name for start, name in found if start >= transition.end()]
        if destination:
            return (destination[-1],)
    return tuple(dict.fromkeys(name for _, name in found))


def required_page_effects(prompt: str) -> frozenset[str]:
    """A lower bound for explicit filter/group requests, never an inferred field name."""
    effects = set()
    clear_matches_removed = _CLEAR_FILTER.sub("", prompt)
    if _EXPLICIT_FILTER.search(clear_matches_removed):
        effects.add("filter")
    if _EXPLICIT_GROUP.search(prompt):
        effects.add("group")
    if _CLEAR_FILTER.search(prompt):
        effects.add("clear_filter")
    return frozenset(effects)


def required_highlight_control(prompt: str) -> str:
    """Only an explicitly quoted control name limits a highlight handoff.

    This is a lower bound, not a guess from a business noun: an assistant may not mark
    an earlier opener as if it were the named final control inside a requested dialog.
    """
    matches = list(_EXPLICIT_HIGHLIGHT.finditer(prompt))
    return re.sub(r"\s+", " ", matches[-1].group(1)).strip() if matches else ""


@dataclass(frozen=True)
class TargetState:
    """What a fresh observation must show for the request to be complete."""

    #: Exact same-application path, optionally with a query; "" when the path is not part
    #: of the request (a tab switch on the current page, say).
    path: str = ""
    #: Accessible names of controls that must be selected or checked, as the observation
    #: names them. Empty when arriving at the path is the whole request.
    selected: tuple[str, ...] = ()
    #: Active application-reported facets, never inferred from menu candidates or body text.
    filters: tuple[str, ...] = ()
    groups: tuple[str, ...] = ()
    #: A filter to remove must first have been observed active in this turn.
    filters_absent: tuple[str, ...] = ()
    query: tuple[QueryCondition, ...] = ()

    def to_json(self) -> dict:
        return {"path": self.path, "selected": list(self.selected),
                **({"filters": list(self.filters)} if self.filters else {}),
                **({"groups": list(self.groups)} if self.groups else {}),
                **({"filters_absent": list(self.filters_absent)}
                   if self.filters_absent else {}),
                **({"query": [{"ref": c.ref, "value": c.value} for c in self.query]}
                   if self.query else {})}

    def audit_projection(self) -> dict:
        data = self.to_json()
        if self.query:
            data["query"] = [{"ref": c.ref, "field": c.field, "value_digest": c.value_digest}
                             for c in self.query]
        return data


def _normalise_name(name: str) -> str:
    normalised = re.sub(r"\s+", " ", name).strip().casefold()
    return _VIEW_ALIASES.get(normalised, normalised)


def _normalise_path(path: str) -> str:
    return path.rstrip("/") or "/"


def parse_target(args: object, observation: PageObservation | None = None) -> TargetState:
    """Validate the model's declaration, refusing anything the server could not check.

    The check is exact by construction: a path either equals the page's or it does not,
    and a control either shows as selected or it does not. There is no "contains", so a
    weak target that would be satisfied by an unrelated page cannot be expressed.
    """
    if (not isinstance(args, dict)
            or set(args) - {"path", "selected", "filters", "groups", "filters_absent", "query"}):
        raise ValueError("set_target accepts only path, selected, facet and query conditions")
    path = args.get("path", "")
    if not isinstance(path, str):
        raise ValueError("path must be a string")
    path = path.strip()
    if path:
        if len(path) > MAX_PATH_CHARS:
            raise ValueError("path is too long")
        parts = urlsplit(path)
        if (not path.startswith("/") or path.startswith("//") or parts.scheme
                or parts.netloc or parts.fragment or "%" in parts.path
                or ".." in parts.path.split("/") or re.search(r"\s", path)):
            raise ValueError(
                "path must be an exact same-application path such as /orders/42")
    raw_selected = args.get("selected", ())
    if raw_selected is None:
        raw_selected = ()
    if not isinstance(raw_selected, list | tuple):
        raise ValueError("selected must be a list of control names")
    if len(raw_selected) > MAX_SELECTED_CONTROLS:
        raise ValueError(f"selected may name at most {MAX_SELECTED_CONTROLS} controls")
    selected = []
    for name in raw_selected:
        if (not isinstance(name, str) or not name.strip()
                or len(name) > MAX_CONTROL_NAME_CHARS):
            raise ValueError("each selected control name must be a short non-empty string")
        cleaned = re.sub(r"\s+", " ", name).strip()
        if _normalise_name(cleaned) not in {_normalise_name(item) for item in selected}:
            selected.append(cleaned)
    def names(key: str) -> tuple[str, ...]:
        raw = args.get(key, ())
        if not isinstance(raw, list | tuple) or len(raw) > MAX_SELECTED_CONTROLS:
            raise ValueError(f"{key} must list at most {MAX_SELECTED_CONTROLS} names")
        values = []
        for value in raw:
            if (not isinstance(value, str) or not value.strip()
                    or len(value) > MAX_CONTROL_NAME_CHARS):
                raise ValueError(f"each {key} name must be a short non-empty string")
            clean = re.sub(r"\s+", " ", value).strip()
            if _normalise_name(clean) not in {_normalise_name(v) for v in values}:
                values.append(clean)
        return tuple(values)

    filters, groups = names("filters"), names("groups")
    filters_absent = names("filters_absent")
    if {_normalise_name(name) for name in filters} & {
            _normalise_name(name) for name in filters_absent}:
        raise ValueError("a filter cannot be both present and absent")
    query = bind_query(args.get("query", ()), observation, MAX_SELECTED_CONTROLS)
    if not path and not selected and not filters and not groups and not filters_absent and not query:
        raise ValueError("a target needs a path, selected controls or facet conditions")
    return TargetState(path=path, selected=tuple(selected), filters=filters, groups=groups,
                       filters_absent=filters_absent, query=query)


def _is_selected(element) -> bool:
    attrs = element.attrs if isinstance(element.attrs, dict) else {}
    for key in _SELECTED_ATTRS:
        value = attrs.get(key)
        if value is True or (isinstance(value, str) and value.strip().lower() == "true"):
            return True
    return False


def unmet_conditions(target: TargetState, obs: PageObservation, *,
                     required_selected: tuple[str, ...] = (),
                     required_effects: frozenset[str] = frozenset(),
                     seen_active_filters: dict[str, set[str]] | None = None,
                     require_page_route: bool = False,
                     verified_query: bool = False
                     ) -> tuple[str, ...]:
    """Which parts of the target the observation does not show, in the order declared.

    Only what the observation carries counts. A control below the viewport is not in it,
    so a target naming that control is unmet until a scroll brings it into a fresh
    observation; nothing here reaches into the page beyond what the browser reported.
    """
    unmet: list[str] = []
    if obs.render_state == "pending":
        unmet.append("page rendering pending")
    elif obs.render_state == "blocked":
        unmet.append("application reports a blocking page error")
    if require_page_route and (not obs.page_route or
            _normalise_path(obs.page_route) != _normalise_path(urlsplit(obs.url).path)):
        unmet.append("rendered page identity not verified")
    if target.path:
        wanted = urlsplit(target.path)
        current = urlsplit(obs.url)
        if (_normalise_path(wanted.path) != _normalise_path(current.path)
                or (wanted.query and wanted.query != current.query)):
            unmet.append(f"path {target.path} (current page: "
                         f"{current.path or '/'}"
                         f"{'?' + current.query if current.query else ''})")
    if target.selected or required_selected:
        selected_names = ({_normalise_name(element.name or "")
                           for element in obs.elements if _is_selected(element)}
                          | {_normalise_name(name) for name in obs.selected_controls})
        # A view can be rendered without a switcher (for example a list-only action).
        # Only conventional view names may be satisfied by this separate fact;
        # application-reported view state must not satisfy an arbitrary tab target.
        view_names = {_normalise_name(name) for name, _ in _VIEW_REQUESTS}
        if obs.active_view and _normalise_name(obs.active_view) in view_names:
            selected_names.add(_normalise_name(obs.active_view))
        for name in dict.fromkeys((*target.selected, *required_selected)):
            if _normalise_name(name) not in selected_names:
                unmet.append(f"selected control \"{name}\"")
    if target.filters or target.groups:
        facets = {(_normalise_name(item["name"]), item["kind"])
                  for item in obs.page_facets or []}
        for kind, names in (("filter", target.filters), ("group", target.groups)):
            for name in names:
                if (_normalise_name(name), kind) not in facets:
                    unmet.append(f"active {kind} \"{name}\""
                                 + (" (application state unavailable)"
                                    if obs.page_facets is None else ""))
    active_filters = ({_normalise_name(item["name"])
                       for item in obs.page_facets or [] if item["kind"] == "filter"}
                      if obs.page_facets is not None else set())
    current_path = _normalise_path(urlsplit(obs.url).path)
    seen_filters = {(_normalise_name(name), path)
                    for name, paths in (seen_active_filters or {}).items()
                    for path in paths}
    for name in target.filters_absent:
        normalised = _normalise_name(name)
        if (normalised, current_path) not in seen_filters:
            unmet.append(f'filter removal "{name}" not grounded in an active filter '
                         'on this page')
        elif obs.page_facets is None:
            unmet.append(f'filter removal "{name}" (application state unavailable)')
        elif normalised in active_filters:
            unmet.append(f'filter "{name}" is still active')
    unmet.extend(query_unmet(target.query, obs, verified=verified_query))
    for effect, declared in (("filter", target.filters or target.query), ("group", target.groups),
                             ("clear_filter", target.filters_absent)):
        if effect in required_effects and not declared:
            unmet.append(f"{effect} condition not declared")
    return tuple(unmet)


def describe_target(target: TargetState) -> str:
    """One line for the model: what it declared, in the words it used."""
    parts = []
    if target.path:
        parts.append(f"path {target.path}")
    if target.selected:
        parts.append("selected: " + ", ".join(f'"{name}"' for name in target.selected))
    if target.filters:
        parts.append("filters: " + ", ".join(f'"{name}"' for name in target.filters))
    if target.groups:
        parts.append("groups: " + ", ".join(f'"{name}"' for name in target.groups))
    if target.filters_absent:
        parts.append("filters absent: " + ", ".join(
            f'"{name}"' for name in target.filters_absent))
    if target.query:
        parts.append("applied query: " + ", ".join(f'"{c.label}"' for c in target.query))
    return "; ".join(parts)


@dataclass(frozen=True)
class QueryCondition:
    ref: str
    value: str
    label: str
    field: str
    route: str
    read_path: str
    choice: bool = False
    scope: str = ""
    instance: str = ""

    @property
    def value_digest(self):
        encoded = json.dumps([self.value], ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(encoded.encode()).hexdigest()


def bind_query(raw, observation: PageObservation | None, maximum: int):
    if not isinstance(raw, list | tuple) or len(raw) > maximum:
        raise ValueError(f"query must list at most {maximum} control/value conditions")
    if not raw:
        return ()
    if (observation is None or observation.render_state != "ready"
            or not observation.page_route or observation.page_read is None):
        raise ValueError("query requires a ready rendered list and applied read")
    conditions = []
    for item in raw:
        if (not isinstance(item, dict) or set(item) != {"ref", "value"}
                or not isinstance(item["ref"], str) or not isinstance(item["value"], str)
                or not item["value"] or len(item["value"]) > MAX_QUERY_VALUE_CHARS):
            raise ValueError("each query needs one observed ref and bounded nonempty text value")
        elements = [e for e in observation.elements if e.ref == item["ref"]]
        if len(elements) != 1:
            raise ValueError("query control is not uniquely observed")
        element = elements[0]
        field = element.attrs.get("query_field")
        label = element.attrs.get("field_label", element.name)
        scope, instance = element.attrs.get("form_scope"), element.attrs.get("form_instance")
        if (element.epoch != observation.epoch or element.role not in {"textbox", "searchbox", "combobox"}
                or element.attrs.get("page_control") != "query"
                or (scope is not None or instance is not None) and (not scope or not instance)
                or str(scope or "").startswith("dialog")
                or element.attrs.get("disabled") == "true" or element.attrs.get("readonly") == "true"
                or not isinstance(field, str) or len(field) > MAX_QUERY_KEY_CHARS
                or re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", field) is None
                or SENSITIVE_CREDENTIAL_NAME.search(field)
                or not isinstance(label, str) or not label.strip()):
            raise ValueError("query control has no application-owned list field binding")
        if element.role == "combobox" and (not scope or not instance
                or element.attrs.get("aria-multiselectable") == "true"):
            raise ValueError("query choice requires one bound single-choice control")
        if any(c.field == field for c in conditions):
            raise ValueError("query field is repeated")
        conditions.append(QueryCondition(item["ref"], item["value"], label, field,
            observation.page_route, observation.page_read["path"],
            element.role == "combobox", str(scope or ""), str(instance or "")))
    return tuple(conditions)


def query_unmet(conditions, observation, *, verified: bool):
    if not conditions:
        return ()
    if not verified or observation.page_read is None:
        return ("query result not application-verified",)
    proof = observation.page_read
    def matches(condition):
        if not condition.choice:
            return proof["query_fields"].get(condition.field) == condition.value_digest
        # Application verification binds this selection to the successful read, and
        # ActionAdmission stamps the same query controls. A draft label alone proves nothing.
        controls = [e for e in observation.elements if e.role == "combobox"
            and e.attrs.get("page_control") == "query"
            and e.attrs.get("query_field") == condition.field
            and e.attrs.get("form_scope") == condition.scope
            and e.attrs.get("form_instance") == condition.instance]
        return (len(controls) == 1 and controls[0].epoch == observation.epoch
            and controls[0].attrs.get("selected_option") == condition.value
            and condition.field in proof["query_fields"])
    return tuple(f'query condition "{c.label}" not applied' for c in conditions
        if observation.page_route != c.route or proof["path"] != c.read_path or not matches(c))

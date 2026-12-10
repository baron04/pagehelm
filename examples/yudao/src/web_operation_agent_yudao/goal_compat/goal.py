"""yudao's goal data: the schema and reads a goal port resolves against.

The schema is compiled under the acting account from three things the application
itself serves: the account's menus and button permissions (which pages it reaches and
what it may do there), the API documentation (each list endpoint's fields, their Chinese
descriptions and its query parameters), and the dictionaries (coded values' names). A
page becomes an entity only when the account may query it and the documentation has its
list endpoint.

yudao's list endpoints filter only by the parameters each page defines. A read pushes
down the conditions a parameter can narrow by without losing a match, reads every page
of the result up to a bound, and filters the rows with the core's `matches`. CRM lists
apply the account's record permissions only for the scene they are asked for, so they
are read for each scene (owned, involved, subordinates') and merged; a scene is never
left out.
"""
from __future__ import annotations

from collections import Counter, OrderedDict
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
import re
import math
import json
import uuid
import threading
import time
from dataclasses import dataclass, field, replace
from decimal import Decimal
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from typing import Callable

from web_operation_agent.business.convention_writes import WriteRouteCapability
from web_operation_agent.business.page_entries import PageEntry
from web_operation_agent.goal.data import (EVERYTHING, ID, NAME, All, Native, Choice, Compare, Cond,
                                            DataRefused, EntitySchema, FieldSchema, Group,
                                            LinkValue, PageSchema, Ref, Row, Schema, as_bool,
                                            matches, parts, is_native)
from web_operation_agent.goal.index import ApplicationIndex
from web_operation_agent.goal.resolve.indexing import index_from_schema
from web_operation_agent.goal.tabular import table_rows

from ..reads.client import YudaoClient, YudaoReadRefused
from ..rules.ui_source import UiSource

#: Modules whose pages are offered by default.
#: The modules offered. Empty: every module whose menus the account reaches -- a person
#: asks about whatever their admin UI shows them, not only the modules tested first.
MODULES: tuple[str, ...] = ()
#: Fields that hold credentials or a channel's secret configuration (a payment channel's
#: keys, a storage's access secret, a mail account's password): never read, even where
#: the account may read the record.
_SECRET = re.compile(r"(?i)secret|password|passwd|private_?key|api_?key|aes_?key|token|credential|"
                     r"sign_?key|mch_?key|^config$|config$")
#: Scenes a CRM list is read under: the account's own records, the ones it takes part
#: in, and its subordinates'.
_SCENES = (1, 2, 3)
_PAGE_SIZE = 200
_PAGE_SIZE_FALLBACKS = (100, 50, 20)
#: The most records one read filters in memory; beyond it the read is refused rather
#: than answered from part of the records.
_MAX_ROWS = 20000
#: Built-in entities every account may list: the people and departments links name.
_USERS, _DEPTS = "system/user", "system/dept"

#: How long a linked entity's names are kept for rows that carry only its numbers.
_SHOWN_FOR_S = 30.0
#: How long a list read is reused: within one turn, never across a person's pause.
_READ_FOR_S = 15.0
_READ_CACHE_SIZE = 128
#: The link a line carries to the record whose detail holds it.
_OWNER = "__owner"
_TABLE_REF = "__table_reference"
#: The most records whose details are read for a question about all their lines.
_MAX_LINE_OWNERS = 400

_MONEY = re.compile(r"金额|价格|单价|总价|费用|工资|薪|price|amount", re.I)


@dataclass(frozen=True)
class _QueryScope:
    entity: str
    endpoint: str
    parameters: tuple[tuple[str, object], ...]
    binding: str
    generation: int
    expires: float


class YudaoGoalData:
    def __init__(self, client: YudaoClient, api_docs: dict | Callable[[], dict], *, ui: UiSource | None = None,
                 modules: tuple[str, ...] = MODULES, time_zone: str = "Asia/Shanghai",
                 max_rows: int = _MAX_ROWS, native_sections: bool = False, read_workers: int = 1,
                 writing_gets: frozenset[str] = frozenset()):
        if not isinstance(native_sections, bool):
            raise TypeError("native sections must be explicitly enabled")
        self._native_sections = native_sections
        self._writing_gets = frozenset(writing_gets)
        if isinstance(read_workers, bool) or not isinstance(read_workers, int) or not 1 <= read_workers <= 8:
            raise ValueError("read_workers must be an integer between 1 and 8")
        #: How many of the metadata's own reads may be under way at once. They are the
        #: same actor-bound GETs a lookup by name already sends side by side.
        self._read_workers = read_workers
        if not isinstance(api_docs, dict) and not callable(api_docs):
            raise TypeError("API documents require a snapshot or a loader")
        self._client, self._documents = client, api_docs
        self._ui = ui or UiSource.none()
        self._modules, self._zone_name, self._max_rows = tuple(modules), time_zone, max_rows
        self._lock = threading.Lock()
        #: Held while one record's detail per entity is read for the line tables: the
        #: reads that are most of compiling, made without holding `_lock`.
        self._lines_lock = threading.Lock()
        self._schema: Schema | None = None
        #: The schema without the line tables, and its index, until the schema is complete.
        self._outline: Schema | None = None
        self._outline_index: ApplicationIndex | None = None
        self._rules_index: ApplicationIndex | None = None
        self._rules_outline: Schema | None = None
        self._outline_entities: dict = {}
        self._index: ApplicationIndex | None = None
        self._conventions: tuple = ()
        self._source = None
        self._actor = ""
        self._menu_entries: tuple[PageEntry, ...] = ()
        self._menu_complete = False
        self._page_components: dict[str, str] = {}
        self._page_words_cache: dict[tuple[str, str], tuple[str, ...]] = {}
        #: line entity key -> its line table.
        self._lines: dict[str, _Lines] = {}
        #: entity key -> its endpoints, query parameters and field bookkeeping.
        self._entities: dict[str, _Entity] = {}
        self._dicts: dict[str, list[tuple[str, str]]] = {}
        self._dict_names: dict[str, str] = {}
        #: entity -> (when read, id -> name), for links whose rows carry only the number.
        self._shown: dict[str, tuple[float, dict]] = {}
        #: (generation, entity) -> whether unfiltered paged table fits in a single bounded page.
        self._small_table: dict[tuple[int, str], bool] = {}
        #: (generation, entity) -> runtime-discovered safe page size without mutating shared specs.
        self._page_sizes: dict[tuple[int, str], int] = {}
        #: (entity, pushed-down parameters) -> (when read, rows): one answer reads the same
        #: list several times (a count, its rows, a total).
        self._read: OrderedDict[tuple, tuple] = OrderedDict()
        self._read_generation = getattr(client, "read_generation", 0)
        self._schema_generation = self._read_generation
        self._query_binding = uuid.uuid4().hex

    # -- index and schema ---------------------------------------------------------------------
    def invalidate_reads(self, entities: frozenset[str]) -> None:
        """Keep schema knowledge; discard record caches after verified native effects."""
        with self._lock:
            self._read.clear()
            self._shown.clear()
            self._small_table.clear()
            self._page_sizes.clear()

    @property
    def _docs(self) -> dict:
        # Schema compilation owns _lock. Load only when the schema actually needs it;
        # a failed loader is not cached as an empty or incomplete catalog.
        if callable(self._documents):
            documents = self._documents()
            if not isinstance(documents, dict):
                raise DataRefused("the application API documents are invalid", read_failed=True)
            self._documents = documents
        return self._documents

    def attach_conventions(self, conventions) -> None:
        with self._lock:
            self._conventions = tuple(conventions)
            self._index = self._outline_index = self._rules_index = None

    def attach_source(self, source) -> None:
        """Compile the deployment's source rules (`YudaoSource`) into the index."""
        with self._lock:
            self._source = source
            self._index = self._rules_index = None

    def capabilities(self) -> frozenset[str]:
        return frozenset({"lines"} | ({"sections"} if self._native_sections else set())
                         | ({"source"} if self._source is not None else set()))

    def index(self, *, context=None) -> ApplicationIndex:
        schema = self.schema()
        with self._lock:
            if self._index is None:
                rules, digest = {}, ""
                if self._source is not None:
                    # The rules only: each names its control, and they are shown only for a
                    # question about how the application behaves. Listing every control on
                    # every entity would lengthen what a question about data is read with.
                    rules, _controls = self._source.rules(self._entity_sources(schema))
                    digest = self._source.release
                self._index = index_from_schema(
                    schema, breadcrumbs=self._breadcrumbs, aliases=self._aliases,
                    conventions=self._conventions, rules=rules, source_digest=digest,
                    actor=self._actor)
                self._index = replace(self._index, complete=self._menu_complete)
            return self._index

    def page_entries(self) -> tuple[tuple[PageEntry, ...], bool]:
        """The current actor's menu catalog, independent of readable list endpoints.

        Menu groups and unqualified paths remain information. Source-derived labels
        and detail templates never contribute navigation authority to this catalog.
        """
        self.schema()
        with self._lock:
            if self._schema_generation != getattr(self._client, "read_generation", 0):
                raise DataRefused("credentials changed while reading the actor menu catalog")
            return self._menu_entries, self._menu_complete

    def _entity_sources(self, schema: Schema):
        from ..rules.source import EntitySource
        out = []
        for key, spec in self._entities.items():
            entity = schema.entity(key)
            if entity is None:
                continue
            out.append(EntitySource(
                key=key, component_dir=spec.component.rsplit("/", 1)[0] if spec.component else "",
                api_base=spec.list_path.rsplit("/", 1)[0],
                labels={f.key: f.label for f in entity.fields},
                choices={f.key: {c.key: c.label for c in f.choices} for f in entity.fields if f.choices}))
        return tuple(out)

    def schema(self) -> Schema:
        """Everything this adapter knows of the application for the actor, line tables
        included. The line tables are what compiling mostly costs; they are read without
        holding `_lock`, so that a lookup by name (`outline_view`) need not wait for them."""
        outline = self.outline()
        with self._lock:
            if self._schema is not None:
                return self._schema
        with self._lines_lock:
            with self._lock:
                if self._schema is not None:
                    return self._schema
                generation, entities = self._schema_generation, dict(self._outline_entities)
            schema, lines = self._with_lines(outline, entities)
            with self._lock:
                if self._outline is not outline or generation != getattr(self._client, "read_generation", 0):
                    raise DataRefused("credentials changed while reading application metadata")
                self._schema, self._lines = schema, lines
                self._outline, self._outline_index = None, None
                return schema

    def outline(self) -> Schema:
        """The schema without the line tables: what compiling reads except one record's
        detail per entity. The complete schema once there is one."""
        with self._lock:
            generation = getattr(self._client, "read_generation", 0)
            if generation != self._schema_generation:
                # A renewed credential can carry changed menus and permissions. Rebuild
                # metadata as well as data, so old opaque entity IDs cannot survive it.
                self._schema, self._index = None, None
                self._outline, self._outline_index = None, None
                self._rules_index, self._rules_outline = None, None
                self._entities.clear()
                self._lines.clear()
                self._read.clear()
                self._shown.clear()
                self._small_table.clear()
                self._page_sizes.clear()
                self._menu_entries, self._menu_complete = (), False
                self._page_components.clear()
                self._page_words_cache.clear()
                self._read_generation = generation
                self._schema_generation = generation
            if self._schema is not None:
                return self._schema
            if self._outline is None:
                outline = self._compile()
                if generation != getattr(self._client, "read_generation", 0):
                    self._menu_entries, self._menu_complete = (), False
                    raise DataRefused("credentials changed while reading application metadata")
                self._outline = outline
            return self._outline

    def outline_view(self, *, context=None) -> tuple[ApplicationIndex, Schema]:
        """An index and schema to look records up by name with, without waiting for the
        line tables: the complete ones once there are, the outline's until then. A line
        table is no page's entity, so a lookup by name never needs one."""
        outline = self.outline()
        with self._lock:
            if self._schema is not None and outline is self._schema and self._index is not None:
                return self._index, self._schema
            if outline is self._schema:
                schema = self._schema
            else:
                schema = outline
                if self._outline_index is None or self._outline is not outline:
                    self._outline_index = replace(index_from_schema(
                        outline, breadcrumbs=self._breadcrumbs, aliases=self._aliases,
                        conventions=self._conventions, actor=self._actor), complete=self._menu_complete)
                return self._outline_index, schema
        return self.index(context=context), schema

    def rules_index(self, *, context=None) -> ApplicationIndex:
        """An index with compiled source rules over the outline schema, avoiding per-entity
        line-table sample GETs when answering `entity_rules` queries."""
        outline = self.outline()
        with self._lock:
            if self._index is not None and outline is self._schema:
                return self._index
            if self._rules_index is None or self._rules_outline is not outline:
                rules, digest = {}, ""
                if self._source is not None:
                    rules, _controls = self._source.rules(self._entity_sources(outline))
                    digest = self._source.release
                self._rules_index = replace(index_from_schema(
                    outline, breadcrumbs=self._breadcrumbs, aliases=self._aliases,
                    conventions=self._conventions, rules=rules, source_digest=digest,
                    actor=self._actor), complete=self._menu_complete)
                self._rules_outline = outline
            return self._rules_index

    def _known(self) -> Schema:
        """The complete schema when there is one, else the outline: for reading entities
        that are not line tables, which both describe alike."""
        with self._lock:
            schema = self._schema
        return schema if schema is not None else self.outline()

    def _compile(self) -> Schema:
        from ..reads.client import cached_permission_info
        info = cached_permission_info(self._client)
        permissions = set(info.get("permissions") or ())
        user = info.get("user") or {}
        # Records name a person by their nickname (负责人: 评测员).
        self._actor = str(user.get("nickname") or user.get("username") or "")
        self._dicts = {}
        for item in self._client.get("system/dict-data/simple-list") or ():
            self._dicts.setdefault(str(item["dictType"]), []).append((str(item["value"]), str(item["label"])))
        # What each dictionary is called ("CRM 商机结束状态类型"): the name of a coded field
        # the API leaves undescribed. An account that may not read it goes without.
        self._dict_names = {}
        try:
            for item in self._client.get("system/dict-type/simple-list") or ():
                self._dict_names[str(item.get("type") or "")] = str(item.get("name") or "")
        except DataRefused:
            pass
        self._breadcrumbs, self._aliases = {}, {}
        self._page_components = {}
        self._page_words_cache = {}
        menus = info.get("menus")
        if not isinstance(menus, (list, tuple)):
            raise DataRefused("the application did not return its actor menu catalog")
        if not _valid_menus(menus):
            raise DataRefused("the application returned an invalid actor menu catalog")
        found, entries = [], []
        complete = True
        paths = set()
        for position, (menu, trail) in enumerate(_menu_nodes(menus)):
            path = "/" + "/".join(trail[1])
            module = trail[1][0] if trail[1] else ""
            if self._modules and module not in self._modules:
                complete = False
                continue
            label = str(menu.get("name") or "").strip()
            component = str(menu.get("component") or "")
            standalone = bool(component and component not in {"Layout", "ParentView", "BaseLayout"})
            qualified = (standalone and not str(menu.get("path") or "").startswith("//")
                         and bool(re.fullmatch(r"/[a-z0-9][a-z0-9/_-]*", path)))
            if qualified and path in paths:
                raise DataRefused("the actor menu catalog contains duplicate page paths")
            if qualified:
                paths.add(path)
            listing = (self._listing(module, trail[1][1:], component, permissions)
                       if qualified else None)
            entries.append(PageEntry(
                reference=path if qualified else f"menu:{position}:{path}", label=label,
                search_text=" ".join((*trail[0], path)), breadcrumbs=tuple(trail[0]),
                subject_reference=listing[0] if listing else "",
                views=("list",) if listing else (), route=path if qualified else "",
                unavailable_reason="" if qualified else "not_standalone_page"))
            if qualified:
                found.append((menu, path, listing, trail[0]))
        self._menu_entries, self._menu_complete = tuple(entries), complete
        entities, pages = {}, []
        labels = {}
        for menu, path, listing, names in found:
            self._breadcrumbs[path] = " / ".join(names)
            self._aliases[path] = ()
            comp = str(menu.get("component") or "")
            if comp:
                self._page_components[path] = comp
            if listing is None:
                pages.append(PageSchema(key=path, entity="", label=str(menu["name"]),
                                        opens_records=False))
                continue
            key, list_path = listing
            if key not in self._entities:
                self._entities[key] = self._entity(key, list_path, str(menu.get("component") or ""),
                                                   permissions, str(menu["name"]))
            labels.setdefault(key, []).append(str(menu["name"]))
            ops = (("create",) if f"{key.replace('/', ':')}:create" in permissions else ())
            table = "id" not in self._entities[key].props
            pages.append(PageSchema(key=path, entity=key, label=str(menu["name"]),
                                    operations=() if table else ops, opens_records=not table))
        # A label shared by entities of several modules ("客户" in CRM and ERP) keeps its
        # module's name so that it names one of them.
        plain = {k: e.label for k, e in self._entities.items()}
        counts: dict[str, int] = {}
        for label in plain.values():
            counts[label] = counts.get(label, 0) + 1
        for key, entity in self._entities.items():
            label = entity.label if counts[entity.label] == 1 else entity.full_label
            self._aliases[key] = tuple(dict.fromkeys(n for n in labels.get(key, ()) if n != label))
            page = next((p.key for p in pages if p.entity == key), "")
            sections = self._ui.record_sections.get(self._ui.records.get(page, ""), ()) if self._native_sections else ()
            entities[key] = self._entity_schema(key, label, sections)
        for key, label in ((_USERS, "用户"), (_DEPTS, "部门")):
            entities[key] = EntitySchema(key=key, label=label, fields=(
                FieldSchema("name", "名称", "text", listed=True),
                FieldSchema("id", "编号", "number", listed=True),), operations=frozenset({"read"}),
                name_field="name")
        self._outline_entities = entities
        return Schema(entities=tuple(entities.values()), pages=tuple(pages))

    def _with_lines(self, outline: Schema, entities: dict) -> tuple[Schema, dict]:
        """The schema with the line tables, and those tables by their keys."""
        lines = {}
        owners = list(entities)
        # One record's detail per entity is most of what compiling costs: two reads each,
        # for every entity whose page labels line columns. They do not depend on each
        # other, so they are sent side by side and used in the entities' order.
        if self._read_workers > 1 and len(owners) > 1:
            with ThreadPoolExecutor(max_workers=self._read_workers) as pool:
                futures = [pool.submit(copy_context().run, self._line_sample, key) for key in owners]
                samples = [future.result() for future in futures]
        else:
            samples = [self._line_sample(key) for key in owners]
        for key, sample in zip(owners, samples):
            for line in self._discover_lines(key, entities[key], sample):
                lines[line.key] = line
                entities[line.key] = line.schema
                owner = entities[key]
                entities[key] = replace(owner, fields=owner.fields + (FieldSchema(
                    key=line.list_key, label=line.schema.label, kind="lines", relation=line.key,
                    on_form=True, inverse=_OWNER, columns=line.columns),))
        return Schema(entities=tuple(entities.values()), pages=outline.pages), lines

    def _line_sample(self, key: str) -> dict | None:
        """One record's detail of an entity whose page labels line columns, or None: the
        reads `_discover_lines` works from, and nothing but reads."""
        spec = self._entities.get(key)
        if spec is None or not spec.has_get or not spec.component:
            return None
        if not self._ui.line_labels(spec.component.rsplit("/", 1)[0]):
            return None
        for candidate in (spec.list_path, spec.get_path):
            if candidate:
                full = "/admin-api/" + candidate.lstrip("/")
                if full in self._writing_gets or candidate in self._writing_gets:
                    return None
        try:
            listed = self._client.get(spec.list_path, pageNo=1, pageSize=1,
                                      **{**({"sceneType": 1} if "sceneType" in spec.params else {}),
                                         **spec.fixed_params}) or {}
            first = listed if isinstance(listed, list) else (listed.get("list") or [])
            detail = self._client.get(spec.get_path, id=first[0]["id"]) if first else None
        except (DataRefused, KeyError, TypeError):
            return None
        return detail if isinstance(detail, dict) else None

    def _discover_lines(self, key: str, owner: EntitySchema, detail: dict | None) -> list["_Lines"]:
        """The line tables a record's detail carries (an order's items, a contract's
        products), named as the page's own tables label their columns. Found in one
        record's detail (`_line_sample`): yudao's documentation gives every nested item the
        same schema."""
        spec = self._entities.get(key)
        if spec is None or detail is None:
            return []
        labels = self._ui.line_labels(spec.component.rsplit("/", 1)[0])
        dictionaries = self._ui.line_dicts(spec.component.rsplit("/", 1)[0])
        out = []
        for list_key, items in (detail or {}).items():
            if not (isinstance(items, list) and items and isinstance(items[0], dict)):
                continue
            sample = items[0]
            api_units = self._line_units(spec, list_key)
            fields = [FieldSchema(_OWNER, owner.label, "link", relation=key, listed=True, on_form=True)]
            columns, money = [], {}
            for field_key, value in sample.items():
                label = labels.get(field_key)
                if not label or field_key == "id" or isinstance(value, (list, dict)):
                    continue
                unit = api_units.get(field_key) or _money_unit(label)
                label = re.sub(r"（[^）]*）$", "", label).strip()
                if field_key.endswith("Id"):
                    relation = self._relation(spec, field_key[:-2])
                    if not relation:
                        continue
                    fields.append(FieldSchema(field_key, re.sub(r"(名称|名字)$", "", label) or label,
                                              "link", relation=relation, listed=True, on_form=True))
                    continue
                kind = ("money" if _MONEY.search(field_key) or _MONEY.search(label) or unit in ("元", "分")
                        else "number" if isinstance(value, (int, float)) and not isinstance(value, bool)
                        else "text")
                choices = tuple(Choice(key=v, label=l) for v, l in
                                self._dicts.get(dictionaries.get(field_key, ""), ()))
                if choices:
                    kind = "choice"
                fields.append(FieldSchema(field_key, label, kind, choices=choices,
                                          listed=True, on_form=True))
                if kind == "money":
                    money[field_key] = unit
                if kind in ("money", "number"):
                    columns.append(field_key)
            if len(fields) < 3:
                continue
            line_key = f"{key}/{list_key}"
            label = f"{owner.label}明细"
            out.append(_Lines(key=line_key, owner=key, list_key=list_key, columns=tuple(columns),
                              money=money, schema=EntitySchema(key=line_key, label=label, fields=tuple(fields),
                                                  operations=frozenset({"read"}), lines_of=key)))
        return out

    def _line_units(self, spec, list_key: str) -> dict[str, str]:
        """Raw API units take precedence over a column's formatted display units."""
        from web_operation_agent.declarative.openapi import resolve_schema_ref
        schemas = self._docs.get("components", {}).get("schemas", {})

        def dereference(node):
            return resolve_schema_ref(node, schemas)

        operation = self._docs.get("paths", {}).get("/admin-api/" + spec.get_path, {}).get("get", {})
        content = operation.get("responses", {}).get("200", {}).get("content", {})
        node = dereference(next(iter(content.values()), {}).get("schema", {}))
        detail = dereference(node.get("properties", {}).get("data", {}))
        lines = dereference(detail.get("properties", {}).get(list_key, {}))
        item = dereference(lines.get("items", {}))
        return {key: _money_unit(str(dereference(prop).get("description") or ""))
                for key, prop in item.get("properties", {}).items()}

    def _listing(self, module: str, tail: list[str], component: str,
                 permissions: set) -> tuple[str, str] | None:
        """(entity key, list endpoint) of a page: the endpoint its source reads its records
        from, else the one its path's words, or fewer of them, or its component's name --
        whichever the documentation lists and the account may query."""
        paths = self._docs.get("paths", {})
        view = self._ui.views.get(component) if component else None
        endpoint = view.endpoint if view is not None else ""
        if (endpoint and re.search(r"[/-](page|list|tree)$", endpoint) and f"/admin-api{endpoint}" in paths
                and _page_item(paths[f"/admin-api{endpoint}"].get("get", {}),
                               self._docs.get("components", {}).get("schemas", {}))):
            # The page is in the account's menu, so the account may open it; what the
            # endpoint then returns is the application's to decide, as for the page. Its
            # module is the endpoint's own (the mall's pages read `product/...`).
            key = re.sub(r"([/-]page|[/-]list|[/-]tree)$", "", endpoint.strip("/"))
            if "/" in key:
                return key, endpoint.strip("/")
        words = [w for w in component.split("/")[1:-1]] if component.endswith("/index") else []
        candidates = ["-".join(tail), "-".join(tail[-2:]), tail[-1] if tail else "",
                      "-".join(words), words[-1] if words else ""]
        for resource in dict.fromkeys(c for c in candidates if c):
            if (f"{module}:{resource}:query" in permissions
                    and f"/admin-api/{module}/{resource}/page" in paths):
                return f"{module}/{resource}", f"{module}/{resource}/page"
        # The page's own address names a list the documentation describes the items of,
        # from its last word back to its first: a resource several words deep (an
        # accounting ledger, a shift calendar) whose endpoint is a `/list` rather than a
        # `/page`, and whose endpoint's permission is not its path's words. The menu is
        # the evidence the account may open the page, as it is for a page whose own
        # source reads its list.
        for start in range(len(tail)):
            resource = "/".join(tail[start:])
            for suffix in ("page", "list"):
                endpoint = f"{module}/{resource}/{suffix}"
                if (f"/admin-api/{endpoint}" in paths
                        and _page_item(paths[f"/admin-api/{endpoint}"].get("get", {}),
                                       self._docs.get("components", {}).get("schemas", {}))):
                    return f"{module}/{resource}", endpoint
        return None

    def _entity(self, key: str, list_path: str, component: str, permissions: set,
                menu_name: str) -> "_Entity":
        module, resource = key.split("/", 1)
        page = self._docs["paths"][f"/admin-api/{list_path}"]["get"]
        schemas = self._docs.get("components", {}).get("schemas", {})
        item = _page_item(page, schemas)
        props = schemas.get(item, {}).get("properties", {})
        tag = str((page.get("tags") or [""])[0]).replace("管理后台 - ", "").strip()
        # A resource's own list is named as its documentation names it; a view of it
        # ("my-page", "todo-page") is named as its menu is.
        label = (re.sub(r"^[A-Z]+\s+", "", tag) or resource) if list_path.endswith(("/page", "/list")) \
            else menu_name
        params = {q["name"]: q.get("schema", {}) for q in page.get("parameters", ())
                  if q.get("in") == "query" and q["name"] not in ("pageNo", "pageSize")}
        # The parameters the endpoint itself requires: a list read under a parent
        # (an account set, a folder) refuses without them.
        required = tuple(str(q["name"]) for q in page.get("parameters", ())
                         if q.get("in") == "query" and q.get("required") is True
                         and q["name"] not in ("pageNo", "pageSize"))
        #: What the documentation calls each of them ("部门 id", "时间范围"), for a read
        #: that has to say which conditions the page is still waiting for.
        required_labels = {str(q["name"]): str(q.get("description") or q["name"])
                           for q in page.get("parameters", ())
                           if q.get("in") == "query" and q.get("required") is True
                           and q["name"] not in ("pageNo", "pageSize")}
        base = list_path.rsplit("/", 1)[0]
        get_path = f"/admin-api/{base}/get"
        get = self._docs.get("paths", {}).get(get_path, {}).get("get", {})
        # Some endpoints named /get take a userId and create the resource as a
        # side effect when it does not exist (pay/wallet/get). A list record's id
        # is safe to pass only to a documented id-based detail endpoint.
        has_get = any(q.get("in") == "query" and q.get("name") == "id"
                      for q in get.get("parameters", ()))
        view = self._ui.views.get(component.rsplit("/", 1)[0] + "/index") if component else None
        ops = {"read"}
        for suffix, op in (("create", "create"), ("update", "write"), ("delete", "delete")):
            if f"{module}:{resource.replace('/', '-')}:{suffix}" in permissions:
                ops.add(op)
        max_page_size = _PAGE_SIZE
        for q in page.get("parameters", ()):
            if q.get("in") == "query" and q.get("name") == "pageSize":
                schema_max = (q.get("schema") or {}).get("maximum")
                if isinstance(schema_max, int) and 1 <= schema_max < max_page_size:
                    max_page_size = schema_max
                desc_m = re.search(r"(?:最大值为|最大不能超过|maximum)\s*(\d+)", str(q.get("description") or ""), re.I)
                if desc_m and 1 <= int(desc_m.group(1)) < max_page_size:
                    max_page_size = int(desc_m.group(1))
        return _Entity(key=key, module=module, resource=resource, label=label,
                       full_label=(tag or label) if list_path.endswith(("/page", "/list")) else label,
                       props=props, params=params, required=required,
                       required_labels=required_labels, has_get=has_get,
                       get_path=get_path.removeprefix("/admin-api/"), list_path=list_path,
                       view=view, operations=frozenset({"read"} if "id" not in props else ops), component=component,
                       max_page_size=max_page_size,
                       fixed_params={name: value for name, value in view.fixed_params if name in params}
                       if view and view.endpoint.lstrip("/") == list_path
                       else {})

    def _entity_schema(self, key: str, label: str, sections: tuple[str, ...] = ()) -> EntitySchema:
        entity = self._entities[key]
        props = entity.props
        columns = list(entity.view.columns) if entity.view else []
        fields, links = [], {}
        # A `<x>Id` whose `<x>` is a record this account lists is a link, displayed by
        # its `<x>Name`; one whose record it does not list (a status, a unit) is shown by
        # its name alone, and the number is left out.
        related = {name[:-2]: self._relation(entity, name[:-2]) for name in props
                   if name.endswith("Id") and len(name) > 2 and _kind(props[name]) in ("number", "text")}
        for name, prop in props.items():
            kind = _kind(prop)
            items = prop.get("items") or {}
            if (kind is None and prop.get("type") == "array" and isinstance(items, dict)
                    and items.get("type") in ("string", "integer") and not _SECRET.search(name)):
                # Several codes in one field ("已配置的支付渠道编码"): read as their names, one
                # after another, and matched as text.
                kind = "text"
                entity.lists[name] = ""
                entity.lists[name] = self._dict_type(entity, name)
                said = _plain_label(str(prop.get("description") or name))
                fields.append(FieldSchema(key=name, label=re.sub(r"编码$", "", said) or said,
                                          kind=kind, searchable=True,
                                          listed=(name in columns) if columns else True, on_form=True))
                continue
            if kind is None or name == "id" or _SECRET.search(name):
                continue
            base = name[:-4] if name.endswith("Name") else ""
            if base and f"{base}Id" in props and related.get(base):
                continue  # the display of a link, carried on the link's value
            if (name.endswith("Id") and not related.get(name[:-2], "~")
                    and f"{name[:-2]}Name" in props):
                continue  # a number whose name is its own field
            if not name.endswith("Id") and f"{name}Name" in props:
                continue  # a code ("oa") whose name ("办公审批") is its own field
            desc = _plain_label(str(prop.get("description") or name))
            coded = f"{base}Id" if base and f"{base}Id" in props else (base if base in props else "")
            if coded:
                # Named as its number or code is ("商机状态编号" -> 商机状态, "流程分类");
                # the name field's own description is the fallback.
                desc = _link_label(_plain_label(str(props[coded].get("description") or "")), desc)
                entity.derived.add(name)
            relation, choices = "", ()
            if kind in ("number", "text") and name.endswith("Id") and len(name) > 2:
                relation = related.get(name[:-2], "")
                if relation:
                    kind = "link"
                    sibling = props.get(f"{name[:-2]}Name", {})
                    desc = _link_label(str(sibling.get("description") or ""), desc)
                    links[name] = f"{name[:-2]}Name" if f"{name[:-2]}Name" in props else ""
            if kind == "number":
                dict_type = self._dict_type(entity, name)
                if dict_type:
                    kind = "choice"
                    choices = tuple(Choice(key=v, label=l) for v, l in self._dicts[dict_type])
                    if desc == name and self._dict_names.get(dict_type):
                        desc = _dict_label(self._dict_names[dict_type])
                elif (_MONEY.search(name) or _MONEY.search(desc)
                      or _money_unit(str(prop.get("description") or "")) in ("元", "分")):
                    kind = "money"
            shown = name in columns or links.get(name, "~") in columns
            if kind == "money":
                entity.money[name] = (_money_unit(str(prop.get("description") or ""))
                                      or self._whole_amount_unit(prop))
            fields.append(FieldSchema(key=name, label=desc, kind=kind, relation=relation,
                                      choices=choices, searchable=True,
                                      listed=shown if columns else True, on_form=True))
        # The list's column order first, then the rest as the API lists them.
        order = {c: i for i, c in enumerate(columns)}
        fields.sort(key=lambda f: order.get(f.key, order.get(links.get(f.key, ""), len(order))))
        if entity.view and entity.view.endpoint.lstrip("/") == entity.list_path.lstrip("/"):
            labels = dict(entity.view.column_labels)
            # Labels are optional vocabulary for existing readable keys, not new fields
            # or units. Do not shadow another API field's exact label.
            fields = [replace(f, aliases=(labels[f.key],)) if f.key in labels
                and labels[f.key] != f.label
                and not any(other.key != f.key and other.label == labels[f.key] for other in fields)
                else f for f in fields]
            # The page shows this value as it was read and says its unit. Where the API's
            # description of the field states another unit, the page is right: it is
            # what the person sees. A field the API states no unit for is left as it is.
            for shown_key, shown_unit in entity.view.column_units:
                if entity.money.get(shown_key) not in (None, "", shown_unit):
                    entity.money[shown_key] = shown_unit
        entity.links = links
        # A record is called by its name or number; without either, by the first text
        # its list shows (a leave request by its reason).
        name_field = next((n for n in ("name", "no", "nickname") if n in props), "") or next(
            (c for c in columns if c in props and _kind(props[c]) == "text"
             and not (re.search(r"(Name|No)$", c) and re.sub(r"(Name|No)$", "Id", c) in props)), "")
        entity.name_field = name_field
        if "id" not in props:
            fields = [replace(f, on_form=False, tab="") for f in fields]
        return EntitySchema(key=key, label=label, fields=tuple(fields), operations=entity.operations,
                            name_field=name_field if name_field == "name" else "",
                            total="totalPrice" if "totalPrice" in props else "",
                            sections=sections)

    def _relation(self, entity: "_Entity", base: str) -> str:
        """The entity a `<base>Id` field links to: a person or a department, or the entity
        of the same module the base's last words name ("signContact" -> contact)."""
        if base.endswith("User") or base in ("user", "creator"):
            return _USERS
        if base.endswith("Dept") or base == "dept":
            return _DEPTS
        words = re.findall(r"[A-Z]?[a-z0-9]+", base)
        for i in range(len(words)):
            resource = "-".join(w.lower() for w in words[i:])
            modules = self._modules or tuple(dict.fromkeys(k.split("/")[0] for k in self._entities))
            for module in (entity.module,) + tuple(m for m in modules if m != entity.module):
                if f"{module}/{resource}" in self._entities:
                    return f"{module}/{resource}"
                # A resource listed only through views of it ("my", "manager", "copy"):
                # the account's own records are the ones its links name.
                views = sorted(k for k in self._entities if k.startswith(f"{module}/{resource}/"))
                if views:
                    return next((k for k in views if k.endswith("/my")), views[0])
        return ""

    def _dict_type(self, entity: "_Entity", field: str) -> str:
        """The dictionary a coded field's values are named by: the one the list page
        renders the column through, else the one the module's naming gives."""
        if entity.view is not None and field in entity.view.dicts:
            return entity.view.dicts[field] if entity.view.dicts[field] in self._dicts else ""
        snake = re.sub(r"(?<=[a-z0-9])([A-Z])", r"_\1", field).lower()
        snake = snake[:-3] if snake.endswith("_id") else snake
        last = entity.resource.split("-")[-1].replace("-", "_")
        # A field of several ("channel_codes") is named by the dictionary of one.
        words = (snake, snake[:-1]) if field in entity.lists and snake.endswith("s") else (snake,)
        for word in words:
            for name in (f"{entity.module}_{last}_{word}", f"{entity.module}_{word}",
                         f"{entity.module}_{last}_{word}_type", f"{entity.module}_{word}_type"):
                if name in self._dicts:
                    return name
        if self._source is None and snake == "status" and "common_status" in self._dicts:
            raw_desc = str((entity.props.get(field) or {}).get("description") or "")
            if (
                "CommonStatusEnum" in raw_desc
                or ("开启" in raw_desc and "关闭" in raw_desc)
                or ("启用" in raw_desc and "停用" in raw_desc)
            ):
                return "common_status"
        return ""

    # -- reads ------------------------------------------------------------------------------
    def time_zone(self) -> str:
        return self._zone_name

    def name_of(self, display: str) -> str:
        return display

    def find(self, entity: str, text: str, *, limit: int = 8) -> tuple[Ref, ...]:
        wanted = text.strip().casefold()
        if not wanted:
            return ()
        exact = re.fullmatch(r"(.+)（ID=([0-9]+)）", text.strip())
        if exact is not None:
            # An exact reference carries both the actor-read name and ID. Re-read
            # the exact record rather than searching a possibly truncated list or
            # choosing one of several records with the same name. Neither part of
            # the reference is authority; both must agree with this actor's read.
            row = self.read(entity, exact.group(2), ())
            if row.id != exact.group(2) or row.display != exact.group(1):
                return ()
            return (Ref(entity=entity, id=row.id, display=text.strip(), name=row.display),)
        if entity not in (_USERS, _DEPTS):
            self._known()
        told = re.fullmatch(r"(.+?)（(.+)）", text.strip())
        if told is not None:
            # A name as it was offered to choose from, with whose it is ("张伟（温州天成食品
            # 有限公司）"): that person at that customer.
            name = told.group(1)
            rows = self._fetch(entity, self._narrowing(entity, name))
            displays = self._candidate_displays(entity, rows)
            picked = [r for r in rows if displays[_row_id(r)] == text.strip()]
            if picked:
                return tuple(Ref(entity=entity, id=_row_id(r), display=text.strip(),
                                 name=self._display(entity, r))
                             for r in picked[:limit])
        narrow = None if entity in (_USERS, _DEPTS) else self._narrowing(entity, text)
        rows = self._people(entity) if entity in (_USERS, _DEPTS) else self._fetch(entity, narrow)
        hits = [(self._display(entity, r), r) for r in rows]
        narrow_key = narrow.field if isinstance(narrow, Compare) and narrow.field in self._CODE_KEYS else ""
        hits = [
            (d, r)
            for d, r in hits
            if wanted in d.casefold()
            or (narrow_key and wanted in str(r.get(narrow_key) or "").casefold())
        ]
        if entity in ("crm/contact", "crm/customer"):
            # The customer list and customer detail's contact list can expose an
            # actor-readable record absent from mine/participant/subordinate scenes.
            # Search the same actor's ordinary list even when a scene has matches:
            # otherwise a same-named record outside those scenes disappears from
            # the candidates and an ambiguous name looks unique. Require exact
            # detail GET for each new candidate before offering its address.
            spec = self._entities[entity]
            if "sceneType" in spec.params and spec.name_field in spec.params:
                params = self._with_parent(spec, self._pushdown(spec, narrow))
                unscoped_key = (entity, "__unscoped_scene__", tuple(sorted((k, str(v)) for k, v in params.items())))
                generation = getattr(self._client, "read_generation", 0)
                held_unscoped = self._cached_read(unscoped_key, generation)
                if held_unscoped is not None:
                    listed = list(held_unscoped)
                else:
                    listed = self._fetch_pages(entity, spec, params, scenes=(None,))
                    self._keep_read(unscoped_key, tuple(listed), generation)
                seen = {_row_id(row) for _display, row in hits}
                for row in listed:
                    display = self._display(entity, row)
                    row_id = _row_id(row)
                    if wanted not in display.casefold() or row_id in seen:
                        continue
                    detail = self._detail(spec, row_id)
                    if (str(detail.get("id")) == row_id
                            and self._display(entity, detail) == display):
                        hits.append((display, row))
                        seen.add(row_id)
        hits.sort(key=lambda h: (h[0].casefold() != wanted, not h[0].casefold().startswith(wanted), len(h[0])))
        # Two records shown alike ("张伟" at two customers) are told apart by whose they
        # are, so a person asked which can answer; the name itself stays what it is.
        displays = self._candidate_displays(entity, [r for _d, r in hits])
        return tuple(Ref(entity=entity, id=_row_id(r), name=d,
                         display=displays[_row_id(r)])
                     for d, r in hits[:limit])

    def _candidate_displays(self, entity: str, rows: list[dict]) -> dict[str, str]:
        """Actor-readable row names with their existing owner labels, then exact IDs.

        Both condition searches and name searches expose the same selectable names;
        duplicate names never collapse into one choice. No extra detail lookup.
        """
        names = [self._display(entity, row) for row in rows]
        if rows and all(_TABLE_REF in row for row in rows):
            # Keep the complete read reference selectable even when the table's
            # natural label is long. Truncating only the human-readable prefix
            # cannot merge identical rows or turn a handle into a record ID.
            return {_row_id(row): f"{name[:32]}{'…' if len(name) > 32 else ''}（行引用={_row_id(row)}）"
                    for row, name in zip(rows, names)}
        counts = Counter(names)
        labels = []
        for row, name in zip(rows, names):
            owner = self._whose(entity, row)
            labels.append(f"{name}（{owner}）" if counts[name] > 1 and owner else name)
        counts = Counter(labels)
        return {_row_id(row): (f"{self._display(entity, row)}（"
                + ((self._whose(entity, row) + "；") if self._whose(entity, row) else "")
                + f"{'行引用' if _TABLE_REF in row else 'ID'}={_row_id(row)}）" if counts[label] > 1 else label)
                for row, label in zip(rows, labels)}

    def _whose(self, entity: str, row: dict) -> str:
        """The record a row belongs to, by name: its customer, else its first other link
        that is not a person or a department."""
        spec = self._entities.get(entity)
        links = spec.links if spec is not None else {}
        if row.get("customerName"):
            return str(row["customerName"])
        for key, name_field in links.items():
            if name_field and row.get(name_field) and not key.endswith(("UserId", "DeptId")):
                return str(row[name_field])
        return ""

    def read(self, entity: str, id: str, fields: tuple[str, ...]) -> Row:
        if entity in self._lines:
            owner_id = id.split(":", 1)[0]
            row = next((r for r in self._line_rows(self._lines[entity], Compare(_OWNER, "eq", owner_id))
                        if r["id"] == id), None)
            if row is None:
                raise DataRefused(f"{entity} {id} is not readable")
            return self._row(entity, row, fields)
        spec = self._entities.get(entity)
        if spec is not None and spec.has_get:
            try:
                row = self._client.get(spec.get_path, id=id)
            except DataRefused as exc:
                if exc.read_failed:
                    raise
                # A detail endpoint may check the record more strictly than the list the
                # account reads it from; the record as that list shows it is still its own.
                row = next((r for r in self._all(entity) if str(r.get("id")) == str(id)), None)
                if row is None:
                    raise
            if row is None:
                raise DataRefused(f"{entity} {id} is not readable")
            if any(row.get(f) is None for f in fields if f in spec.derived or f in spec.lists):
                # A detail endpoint may leave a number's name unfilled that its list fills.
                listed = next((r for r in self._all(entity) if str(r.get("id")) == str(id)), None)
                if listed is not None:
                    row = {**row, **{f: listed.get(f) for f in (*spec.derived, *spec.lists)
                                     if row.get(f) is None}}
        else:
            row = next((r for r in self._all(entity) if _row_id(r) == str(id)), None)
            if row is None:
                raise DataRefused(f"{entity} {id} is not readable")
        return self._row(entity, row, fields)

    def count(self, entity: str, where: Cond) -> int:
        return len(self._matching(entity, where))

    def rows(self, entity: str, where: Cond, *, fields: tuple[str, ...] = (),
             order: tuple[tuple[str, bool], ...] = (), limit: int = 80) -> tuple[Row, ...]:
        generation = getattr(self._client, "read_generation", 0)
        # Local to this one read: repeated linked people never issue one GET per cell.
        # The next rows call reads its own current actor's people again.
        people_names: dict[str, dict[str, str]] = {}
        matched = self._matching(entity, where, people_names=people_names)
        displays = self._candidate_displays(entity, matched)
        rows = [self._row(entity, r, tuple(fields) + tuple(f for f, _d in order),
                          people_names=people_names) for r in matched]
        for field, descending in reversed(order):
            rows.sort(key=lambda r: _sortable(r.id if field == ID else r.display if field == NAME
                                              else r.values.get(field)), reverse=descending)
        result = tuple(Row(r.id, displays[r.id], {k: v for k, v in r.values.items() if k in fields},
                           {k: v for k, v in r.shown.items() if k in fields},
                           {k: v for k, v in r.units.items() if k in fields}) for r in rows[:limit])
        if generation != getattr(self._client, "read_generation", 0):
            raise DataRefused("credentials changed while reading linked row displays", read_failed=True)
        return result

    def total(self, entity: str, where: Cond, field: str) -> tuple[float, str]:
        amount = Decimal(0)
        for row in self._matching(entity, where):
            value = self._row(entity, row, (field,)).values.get(field)
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value)):
                raise DataRefused("求和字段存在缺失或无效值，无法计算完整合计。",
                                  reason="求和字段存在缺失或无效值，无法计算完整合计。")
            amount += Decimal(str(value))
        unit = self._money_for(entity, field)
        return float(amount), "元" if unit in ("元", "分") else unit

    def groups(self, entity: str, where: Cond, field: str, *, limit: int = 12,
               by_month: bool = False) -> tuple[Group, ...]:
        counts: dict[tuple[str, str], int] = {}
        for raw in self._matching(entity, where):
            row = self._row(entity, raw, (field,))
            value = row.values.get(field)
            if by_month and isinstance(value, datetime):
                key = label = value.strftime("%Y-%m")
            elif isinstance(value, LinkValue):
                key, label = value.id, value.display
            else:
                key, label = str(value), str(row.shown.get(field, value))
            counts[(key, label)] = counts.get((key, label), 0) + 1
        ordered = sorted(counts.items(), key=lambda kv: -kv[1])[:limit]
        return tuple(Group(key=k, label=l, count=n) for (k, l), n in ordered)

    def page_address(self, page: str, *, view: str = "") -> str:
        if self.schema().page(page) is None:
            raise DataRefused("the page is not in the actor's current menu catalog")
        return page

    def record_address(self, entity: str, id: str) -> str:
        spec = self._entities.get(entity)
        if spec is not None and "id" not in spec.props:
            raise DataRefused("this read-only table has no record form")
        page = next((p.key for p in self._known().pages if p.entity == entity), "")
        template = self._ui.records.get(page)
        return template.format(id=id) if template else page

    def write_route_capability(self) -> WriteRouteCapability:
        from ..writes.convention_writes import get_yudao_write_route_capability

        return get_yudao_write_route_capability()

    def code_names(self, list_path: str) -> dict[str, dict[str, str]]:
        """Coded values of the exact entity's list or detail API, by field.

        Priority: response VO > exact same-module stem DO (stripped of Page/Detail/Simple/Export
        and intersected with response fields; non-empty maps only) > save/update VO > frontend
        view & query-bar dictionaries. Unknown paths never inherit another entity's dictionary.
        """
        if not list_path.strip("/"):
            return {}
        rel = list_path.strip("/")
        schema = self._known()
        with self._lock:
            keys = [k for k, spec in self._entities.items()
                    if rel in {spec.list_path.strip("/"),
                               spec.get_path.strip("/") if spec.get_path else ""}]
            entity_spec = self._entities.get(keys[0]) if len(keys) == 1 else None
            dicts_copy = dict(self._dicts)
            docs = self._docs
            source = self._source
        entity = schema.entity(keys[0]) if len(keys) == 1 else None
        op = (docs.get("paths") or {}).get(f"/admin-api/{rel}", {}).get("get", {})
        schemas = (docs.get("components") or {}).get("schemas") or {}
        vo_name = _endpoint_resp_vo(op, schemas)
        resp_schema_props = dict((schemas.get(vo_name) or {}).get("properties") or {}) if vo_name else {}
        if entity_spec is not None and entity_spec.props:
            for pk, pv in entity_spec.props.items():
                resp_schema_props.setdefault(pk, pv)
        resp_field_set = set(resp_schema_props)

        out: dict[str, dict[str, str]] = {}
        if source is not None:
            enum_labels = source.enum_value_labels() if hasattr(source, "enum_value_labels") else {}
            enum_by_snake = {
                re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", cls_name.removesuffix("Enum")).lower(): vals
                for cls_name, vals in enum_labels.items()
            }

            def _resolve_binding(kind: str, ref_name: str) -> dict[str, str]:
                if kind == "enum" and ref_name in enum_labels:
                    vals = enum_labels[ref_name]
                    return {str(k): str(v) for k, v in vals.items()} if vals else {}
                if kind == "dict":
                    pairs = dicts_copy.get(ref_name)
                    if pairs:
                        return {str(k): str(v) for k, v in pairs}
                    if ref_name in enum_by_snake and enum_by_snake[ref_name]:
                        return {str(k): str(v) for k, v in enum_by_snake[ref_name].items()}
                return {}

            def _apply_tier(bindings: dict[str, tuple[str, str]], *, intersect_resp: bool) -> None:
                for field, (kind, ref_name) in bindings.items():
                    if field in out:
                        continue
                    if intersect_resp and resp_field_set and field not in resp_field_set:
                        continue
                    resolved = _resolve_binding(kind, ref_name)
                    if resolved:
                        out[field] = resolved

            if hasattr(source, "code_binding_tables"):
                tables = source.code_binding_tables()
                ep_mod, ep_vo = tables["endpoint_mod_vo"].get(rel, ("", ""))
                mod = ep_mod or (entity_spec.module if entity_spec is not None else rel.split("/", 1)[0])
                eff_vo = ep_vo or vo_name
                # Tier 1: Response VO (module-scoped first to defeat OpenAPI simple-name collisions)
                if eff_vo:
                    resp_b = tables["resp_by_mod"].get((mod, eff_vo)) or (
                        tables["resp_by_name"].get(eff_vo) if not ep_mod else None
                    )
                    if resp_b:
                        _apply_tier(resp_b, intersect_resp=False)
                # Tier 2 & 3: Exact same-module stem DO, then Save/Update/Create VO
                if eff_vo and eff_vo.endswith("RespVO") and mod:
                    raw_stem = eff_vo[:-len("RespVO")]
                    clean_stem = re.sub(r"(?:Page|Detail|Simple|Export)$", "", raw_stem) or raw_stem
                    cap_mod = mod[0].upper() + mod[1:]
                    stems = tuple(dict.fromkeys((raw_stem, clean_stem, cap_mod + clean_stem)))
                    for s_cand in stems:
                        do_b = tables["do_by_mod"].get((mod, s_cand))
                        if do_b:
                            _apply_tier(do_b, intersect_resp=True)
                            break
                    for s_cand in stems:
                        save_b = tables["save_by_mod"].get((mod, s_cand))
                        if save_b:
                            _apply_tier(save_b, intersect_resp=True)
                            break
            elif vo_name and hasattr(source, "resp_vo_code_bindings"):
                resp_b = (source.resp_vo_code_bindings() or {}).get(vo_name) or {}
                _apply_tier(resp_b, intersect_resp=False)

        # Tier 4: Frontend view dictionaries & query-bar dictionaries
        if entity is not None:
            for f in entity.fields:
                if f.choices and f.key not in out:
                    mapped = {str(c.key): str(c.label) for c in f.choices}
                    if mapped:
                        out[f.key] = mapped
        for qfield, qmap in self.query_choices(rel).items():
            if qfield not in out and qmap and (not resp_field_set or qfield in resp_field_set):
                out[qfield] = {str(k): str(v) for k, v in qmap.items()}
        return out

    def query_choices(self, read_path: str) -> dict[str, dict[str, str]]:
        """Choices of this actor's exact list search form; optional source facts only."""
        self._known()
        found = {}
        with self._lock:
            for spec in self._entities.values():
                view = spec.view
                if (view is None or spec.list_path.strip("/") != read_path.strip("/")
                        or view.endpoint.strip("/") != spec.list_path.strip("/")):
                    continue
                pairs = list(view.query_choices)
                bool_fields = frozenset(getattr(view, "query_bool_fields", ()))
                for key, dictionary in view.query_dicts:
                    entries = tuple(self._dicts.get(dictionary, ()))
                    if key in bool_fields and not ({str(k) for k, _ in entries} <= {"true", "false"}):
                        continue
                    pairs.append((key, entries))
                for key, values in pairs:
                    found.setdefault(key, set()).add(tuple(sorted(values)))
        return {key: dict(next(iter(values))) for key, values in found.items()
                if len(values) == 1 and next(iter(values))}

    def column_names(self, read_path: str) -> dict[str, str]:
        """Installed list labels for this actor's exact entity read, never page readiness.

        A detail and its list describe the same entity fields. Conflicting labels
        across list components are omitted rather than choosing one arbitrarily.
        The optional UI source may be absent; ordinary API reads still work.
        """
        if not read_path.strip("/"):
            return {}
        self._known()
        labels: dict[str, set[str]] = {}
        with self._lock:
            for spec in self._entities.values():
                if read_path.strip("/") not in {spec.list_path.strip("/"),
                                               spec.get_path.strip("/") if spec.get_path else ""}:
                    continue
                if (spec.view is not None
                        and spec.view.endpoint.strip("/") == spec.list_path.strip("/")):
                    for key, label in spec.view.column_labels:
                        if key in spec.props:
                            labels.setdefault(key, set()).add(label)
        return {key: next(iter(names)) for key, names in labels.items() if len(names) == 1}

    def derived_columns(self, read_path: str) -> dict[str, str]:
        if not read_path.strip("/"):
            return {}
        self._known()
        derived: dict[str, set[str]] = {}
        with self._lock:
            for spec in self._entities.values():
                if read_path.strip("/") not in {spec.list_path.strip("/"),
                                               spec.get_path.strip("/") if spec.get_path else ""}:
                    continue
                if (spec.view is not None
                        and spec.view.endpoint.strip("/") == spec.list_path.strip("/")):
                    for label, expr in getattr(spec.view, "derived_columns", ()):
                        fields_in_expr = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", expr))
                        if fields_in_expr and fields_in_expr <= set(spec.props):
                            derived.setdefault(label, set()).add(expr)
        return {label: next(iter(exprs)) for label, exprs in derived.items() if len(exprs) == 1}

    def page_list_path(self, route: str) -> str | None:
        """The admin API path this actor's menu page reads its own list from, or None.

        A runtime list read or applied query names this page's list only when its path
        is this one, the same path `scope_from_page` requires. None when the route is
        not one menu page with a list entity (a record page, a report).
        """
        schema = self._known()
        pages = [page for page in schema.pages if page.key == route and page.entity]
        if len(pages) != 1:
            return None
        with self._lock:
            spec = self._entities.get(pages[0].entity)
        return "/admin-api/" + spec.list_path if spec is not None else None

    def choice_label(self, route: str, label: str, value: str) -> str:
        """Resolve bracket spacing only in this actor's native enum, never record names.

        This supplies a label, not permission or proof that the current widget offers
        it. The fixed browser tool must still select one exact live option.
        """
        schema = self._known()
        pages = [page for page in schema.pages if page.key == route and page.entity]
        if len(pages) != 1:
            return value
        entity = schema.entity(pages[0].entity)
        with self._lock:
            spec = self._entities.get(pages[0].entity)
        if entity is None or spec is None:
            return value
        labels = self.column_names(spec.list_path)
        fields = [field for field in entity.fields if field.kind == "choice"
                  and label in {field.label, labels.get(field.key)}]
        if len(fields) != 1:
            return value
        def typography(text):
            text = str(text).replace("（", "(").replace("）", ")")
            return re.sub(r"\s*([()])\s*", r"\1", text).strip()
        matches = [choice.label for choice in fields[0].choices
                   if typography(choice.label) == typography(value)]
        return matches[0] if len(matches) == 1 else value

    def route_entity(self, route: str) -> str:
        """Resolve an actor UI route (list or mapped detail/config route) to its entity key."""
        clean = str(route or "").split("#", 1)[0].split("?", 1)[0].rstrip("/")
        if not clean:
            return ""
        schema = self._known()
        pages = [page for page in schema.pages if page.key == clean and page.entity]
        if len(pages) == 1:
            return pages[0].entity

        def _matches_template(template: str) -> bool:
            norm = template.rstrip("/")
            if not norm:
                return False
            if "{" not in norm:
                return norm == clean
            pattern = re.sub(r"\\\{[A-Za-z_]\w*\\\}", r"[^/]+", re.escape(norm))
            return bool(re.fullmatch(pattern, clean))

        for list_route, template in getattr(self._ui, "records", {}).items():
            if _matches_template(template):
                matched = [page for page in schema.pages if page.key == list_route and page.entity]
                if len(matched) == 1:
                    return matched[0].entity

        route_views = getattr(self._ui, "route_views", {})
        comp = route_views.get(clean, "")
        if not comp:
            for template, cand_comp in route_views.items():
                if _matches_template(template):
                    comp = cand_comp
                    break
        if comp:
            for menu_route, comps in getattr(self._ui, "active_menu_views", {}).items():
                if comp in comps:
                    matched = [page for page in schema.pages if page.key == menu_route and page.entity]
                    if len(matched) == 1:
                        return matched[0].entity
            comp_dir = comp.rsplit("/", 1)[0]
            with self._lock:
                dir_matches = {
                    key
                    for key, spec in self._entities.items()
                    if spec.component and comp_dir.startswith(spec.component.rsplit("/", 1)[0] + "/")
                }
            if len(dir_matches) == 1:
                return next(iter(dir_matches))
        return ""

    def page_catalog(self) -> tuple[tuple[str, str, str, tuple[str, ...]], ...]:
        """Read-only `(entity_key, route, label, aliases_and_breadcrumbs)` entries for this actor."""
        schema = self._known()
        with self._lock:
            breadcrumbs = dict(self._breadcrumbs)
            aliases = dict(self._aliases)
            entity_labels = {
                key: tuple(dict.fromkeys(
                    s for s in (spec.label, spec.full_label, *(aliases.get(key) or ())) if s
                ))
                for key, spec in self._entities.items()
            }
        entries: list[tuple[str, str, str, tuple[str, ...]]] = []
        seen_pages: set[tuple[str, str]] = set()
        for page in schema.pages:
            ent = schema.entity(page.entity) if page.entity else None
            spec = self._entities.get(page.entity) if page.entity else None
            extras = [
                page.label,
                *(aliases.get(page.key) or ()),
                breadcrumbs.get(page.key, ""),
            ]
            if ent is not None and ent.label:
                extras.append(ent.label)
            if spec is not None:
                if spec.label:
                    extras.append(spec.label)
                if spec.full_label:
                    extras.append(spec.full_label)
            label = (ent.label if ent is not None and ent.label else page.label) or page.label
            uniq = tuple(dict.fromkeys(s for s in extras if s))
            entries.append((page.entity, page.key, label, uniq))
            seen_pages.add((page.entity, page.key))
        for ent in schema.entities:
            if any(ek == ent.key for ek, _ in seen_pages):
                continue
            entries.append((ent.key, "", ent.label, entity_labels.get(ent.key, ())))
        return tuple(entries)

    def page_words(self, *, entity: str = "", route: str = "") -> tuple[str, ...]:
        """Page vocabulary (columns, filters, options, dictionaries, tabs) for entity/route."""
        schema = self._known()
        clean_route = str(route or "").split("#", 1)[0].split("?", 1)[0].rstrip("/")
        resolved_entity = entity or (self.route_entity(clean_route) if clean_route else "")
        cache_key = (resolved_entity, clean_route)
        with self._lock:
            cached = self._page_words_cache.get(cache_key)
            if cached is not None:
                return cached
            spec = self._entities.get(resolved_entity) if resolved_entity else None
            dicts_copy = {k: tuple(v) for k, v in self._dicts.items()}
            dict_names_copy = dict(self._dict_names)
            route_comp = self._page_components.get(clean_route, "") if clean_route else ""

        comp = route_comp or (spec.component if spec is not None else "")
        effective_route = clean_route
        if not effective_route and resolved_entity:
            matching_pages = [page.key for page in schema.pages if page.entity == resolved_entity]
            if len(matching_pages) == 1:
                effective_route = matching_pages[0]

        ui_vocab: tuple[str, ...] = ()
        if hasattr(self._ui, "page_vocabulary"):
            ui_vocab = self._ui.page_vocabulary(
                component=comp,
                route=effective_route,
                dict_labels=dicts_copy,
                dict_names=dict_names_copy,
            )

        words: list[str] = []
        seen: set[str] = set()

        def _add(raw: object) -> None:
            cleaned = " ".join(str(raw or "").split()).strip().rstrip(":：").strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                words.append(cleaned)

        for word in ui_vocab:
            _add(word)

        ent = schema.entity(resolved_entity) if resolved_entity else None
        if ent is not None:
            for section in getattr(ent, "sections", ()) or ():
                _add(section)
            listed_keys = {f.key for f in ent.fields if f.listed}
            include_unlisted = not ui_vocab
            for f in ent.fields:
                if include_unlisted or f.listed:
                    _add(f.label)
                    for choice in f.choices:
                        _add(choice.label)
            if spec is not None and spec.list_path:
                code_map = self.code_names(spec.list_path)
                for field_key, mapping in code_map.items():
                    if include_unlisted or field_key in listed_keys:
                        for lbl in mapping.values():
                            _add(lbl)

        result = tuple(words)
        with self._lock:
            self._page_words_cache[cache_key] = result
        return result

    def query_scope(self, entity: str, parameters: dict, *, label: str, ttl_s: float = 60) -> Native:
        """Server-side query binding, not a model tool or proof of current page state.

        A caller must separately establish the actual actor/page/lease and applied
        parameters. The same actor's API still decides authorization on the read.
        """
        self.schema()
        spec = self._entities.get(entity)
        if spec is None or not isinstance(parameters, dict):
            raise DataRefused("query scope is not in this actor's schema")
        if not isinstance(ttl_s, (int, float)) or isinstance(ttl_s, bool) or not 0 < ttl_s <= 180:
            raise ValueError("query scope ttl must be in (0, 180]")
        for name, value in parameters.items():
            kind = spec.params.get(name, {}).get("type")
            valid = (kind == "integer" and isinstance(value, int) and not isinstance(value, bool)
                     or kind == "number" and isinstance(value, (int, float))
                     and not isinstance(value, bool) and math.isfinite(value)
                     or kind == "boolean" and isinstance(value, bool)
                     or kind == "string" and isinstance(value, str) and len(value) <= 512)
            if not valid or _SECRET.search(name):
                raise DataRefused("query scope has an undeclared or invalid parameter")
            if name in spec.fixed_params and value != spec.fixed_params[name]:
                raise DataRefused("query scope conflicts with the page's fixed parameters")
        if any(name not in parameters and name not in spec.fixed_params for name in spec.required):
            raise DataRefused("query scope does not supply all required parameters")
        return Native(_QueryScope(entity, spec.list_path, tuple(sorted(parameters.items())),
            self._query_binding, getattr(self._client, "read_generation", 0),
            time.monotonic()+ttl_s), label=label)

    def scope_from_page(self, entity: str, observation, *, current_path: str) -> Native:
        """Translate an authenticated fresh runtime fact, then recheck API authority.

        The channel establishes actor/session/lease/turn. Runtime facts remain
        untrusted: routes, endpoint and declared parameter types must agree here.
        """
        self.schema()
        spec = self._entities.get(entity)
        query = observation.page_query
        page = self.schema().page(current_path)
        if (not spec or not page or page.entity != entity or observation.page_route != current_path
                or observation.render_state != "ready" or not isinstance(query, dict)
                or query.get("path") != "/admin-api/" + spec.list_path
                or not isinstance(query.get("parameters"), dict)):
            raise DataRefused("当前页面尚未提供成功应用的查询范围。", read_failed=True)
        parameters = {}
        for name, value in query["parameters"].items():
            kind = spec.params.get(name, {}).get("type")
            if kind == "integer" and isinstance(value, str) and re.fullmatch(r"-?[0-9]+", value):
                parameters[name] = int(value)
            elif kind == "number" and isinstance(value, str):
                try:
                    parameters[name] = float(value)
                except ValueError:
                    raise DataRefused("页面查询参数类型不一致。", read_failed=True) from None
            elif kind == "boolean" and value in ("true", "false"):
                parameters[name] = value == "true"
            else:
                parameters[name] = value
        try:
            scope = self.query_scope(entity, parameters, label="已应用的页面查询")
        except DataRefused as exc:
            raise DataRefused("页面查询参数未通过当前应用合同校验。", read_failed=True) from exc
        # Distribution-owned verification for the measured ledger prototype.
        # This is not a core schema, a model tool or a global 'last account'.
        if entity == "fms/ledger/general":
            accounts = self._client.get("fms/config/account-set/list")
            if (not isinstance(accounts, list) or not all(isinstance(a, dict) for a in accounts)
                    or sum(a.get("id") == parameters.get("accountSetId") for a in accounts) != 1):
                raise DataRefused("当前账号无法唯一读取页面所选账套。", read_failed=True)
        return scope

    def _validated_query(self, entity: str, payload) -> dict:
        spec = self._entities.get(entity)
        if (not isinstance(payload, _QueryScope) or payload.entity != entity or spec is None
                or payload.endpoint != spec.list_path or payload.binding != self._query_binding
                or payload.generation != getattr(self._client, "read_generation", 0)
                or payload.expires <= time.monotonic()):
            raise DataRefused("query scope is stale or belongs to another actor/query", read_failed=True)
        return dict(payload.parameters)

    def _local_conditions(self, entity: str, where: Cond) -> Cond:
        if isinstance(where, Native):
            self._validated_query(entity, where.payload)
            return EVERYTHING
        if isinstance(where, All):
            return All(tuple(self._local_conditions(entity, c) for c in where.items))
        if is_native(where):
            raise DataRefused("query scopes cannot be negated or used as alternatives")
        return where

    def _query_parameters(self, entity: str, where: Cond) -> dict:
        self._local_conditions(entity, where)
        out = {}
        def collect(c):
            if isinstance(c, Native):
                for key, value in self._validated_query(entity, c.payload).items():
                    if key in out and out[key] != value:
                        raise DataRefused("query scopes conflict")
                    out[key] = value
            elif isinstance(c, All):
                for child in c.items:
                    collect(child)
        collect(where)
        return out

    # -- helpers ---------------------------------------------------------------------------
    def _matching(self, entity: str, where: Cond, *,
                  people_names: dict[str, dict[str, str]] | None = None) -> list[dict]:
        local = self._local_conditions(entity, where)
        return [r for r in self._fetch(entity, where)
                if matches(local, self._row(entity, r, _fields_in(local), people_names=people_names))]

    def _fetch(self, entity: str, where: Cond) -> list[dict]:
        """Every record the account may read that the pushed-down parameters admit."""
        if entity in (_USERS, _DEPTS):
            return self._people(entity)
        self._known()
        if entity not in self._entities and entity not in self._lines:
            # A line table is in the complete schema only.
            self.schema()
        if entity in self._lines:
            return self._line_rows(self._lines[entity], where)
        spec = self._entities.get(entity)
        if spec is None:
            raise DataRefused(f"{entity} is not an entity of this account")
        params = self._pushdown(spec, where)
        params = self._with_parent(spec, params)
        key = (entity, tuple(sorted((k, str(v)) for k, v in params.items())))
        generation = getattr(self._client, "read_generation", 0)
        # Only complete lists are cached. A broader read with the SAME required
        # parent scope can serve a narrower condition; _matching still applies every
        # condition locally. Never borrow a list from another required parent.
        broad = (entity, tuple(sorted((k, str(v)) for k, v in params.items()
                                      if k in spec.required)))
        if is_native(where):
            broad = key  # A query scope cannot borrow a wider cached table.
        held = self._cached_read(key, generation)
        if held is None and broad != key:
            held = self._cached_read(broad, generation)
        if held is not None:
            return list(held)
        try:
            rows = self._fetch_pages(entity, spec, params)
        except DataRefused as exc:
            raise self._unmet_conditions(spec, params, exc) from None
        self._keep_read(key, tuple(rows), generation)
        return rows

    def _fetch_pages(self, entity: str, spec: "_Entity", params: dict,
                     *, scenes: tuple[int | None, ...] | None = None) -> list[dict]:
        full_path = "/admin-api/" + spec.list_path.lstrip("/")
        if full_path in self._writing_gets or spec.list_path in self._writing_gets:
            raise DataRefused("writing GET refused in goal lookup")
        if "id" not in spec.props:
            if spec.has_get or not _unpaged(self._docs, spec.list_path):
                raise DataRefused("identifier-free tables require a complete unpaged read", read_failed=True)
            query = {**params, **spec.fixed_params}
            generation = getattr(self._client, "read_generation", 0)
            data = self._client.get(spec.list_path, **query)
            binding = json.dumps([self._query_binding, generation, entity, query],
                                 sort_keys=True, separators=(",", ":"))
            converted = table_rows(data, binding=binding, max_rows=self._max_rows)
            if generation != getattr(self._client, "read_generation", 0):
                raise DataRefused("credentials changed while reading the table", read_failed=True)
            if any(_TABLE_REF in r.values or "id" in r.values for r in converted):
                raise DataRefused("read-only table changed its declared identity shape", read_failed=True)
            if spec.list_path.endswith("/tree") or any(r.values.get("children") for r in converted):
                raise DataRefused("identifier-free hierarchical tables require a reviewed row projection", read_failed=True)
            return [{**r.values, _TABLE_REF:r.reference} for r in converted]
        if scenes is None:
            scenes = (_SCENES if "sceneType" in spec.params and "sceneType" not in spec.fixed_params
                      and "sceneType" not in params else (None,))
        partition = self._partition_sweep(entity, spec, params)
        partition_values = partition[1] if partition is not None else (None,)
        rows: dict[str, dict] = {}
        page_size = self._effective_page_size(spec)
        for part_val in partition_values:
            for scene in scenes:
                page = 1
                on_page = getattr(self, "_on_page_callback", None)
                while True:
                    if page >= 2 and callable(on_page):
                        on_page(page)
                    query = {**params, **spec.fixed_params}
                    if partition is not None:
                        query[partition[0]] = part_val
                    if scene is not None:
                        query["sceneType"] = scene
                    data, page_size = self._get_list_page(spec, page, page_size, query)
                    if isinstance(data, list):
                        # An unpaged list: every record at once.
                        pending = list(reversed(data))
                        while pending:
                            row = pending.pop()
                            if isinstance(row, dict):
                                if row.get("id") is not None:
                                    rows.setdefault(str(row["id"]), row)
                                # A tree endpoint returns its nested records under children.
                                if spec.list_path.endswith("/tree") and isinstance(row.get("children"), list):
                                    pending.extend(reversed(row["children"]))
                            if len(rows) > self._max_rows:
                                raise DataRefused(f"{entity}: more than {self._max_rows} records to filter")
                        break
                    batch = data.get("list") or []
                    for row in batch:
                        rows.setdefault(str(row.get("id")), row)
                    if len(rows) > self._max_rows:
                        raise DataRefused(f"{entity}: more than {self._max_rows} records to filter")
                    if len(batch) < page_size or page * page_size >= int(data.get("total") or 0):
                        break
                    page += 1
        return list(rows.values())

    def _effective_page_size(self, spec: "_Entity") -> int:
        generation = getattr(self._client, "read_generation", 0)
        with self._lock:
            cached = self._page_sizes.get((generation, spec.key))
        if cached is not None:
            return cached
        return getattr(spec, "max_page_size", _PAGE_SIZE)

    def _get_list_page(self, spec: "_Entity", page: int, page_size: int, query: dict):
        try:
            data = self._client.get(spec.list_path, pageNo=page, pageSize=page_size, **query) or {}
            return data, page_size
        except YudaoReadRefused as exc:
            if (
                page != 1
                or exc.code != 400
                or exc.permission_denied
                or exc.read_failed
                or any(name not in query for name in spec.required)
            ):
                raise
            generation = getattr(self._client, "read_generation", 0)
            for fallback in _PAGE_SIZE_FALLBACKS:
                if fallback >= page_size:
                    continue
                try:
                    data = self._client.get(spec.list_path, pageNo=page, pageSize=fallback, **query) or {}
                except YudaoReadRefused as retry_exc:
                    if retry_exc.code == 400 and not retry_exc.permission_denied and not retry_exc.read_failed:
                        continue
                    raise
                with self._lock:
                    if generation == getattr(self._client, "read_generation", 0):
                        self._page_sizes[(generation, spec.key)] = fallback
                return data, fallback
            raise exc

    def _small_paged_table(self, entity: str, spec: "_Entity") -> bool:
        """Whether an entity without a name/code filter fits in one bounded page."""
        generation = getattr(self._client, "read_generation", 0)
        now = time.monotonic()
        with self._lock:
            held = self._small_table.get((generation, entity))
        if held is not None and now - held[0] < _SHOWN_FOR_S:
            return held[1]
        full_path = "/admin-api/" + spec.list_path.lstrip("/")
        if full_path in self._writing_gets or spec.list_path in self._writing_gets:
            return False
        if "sceneType" in spec.params and "sceneType" not in spec.fixed_params:
            return False
        params = self._with_parent(spec, {})
        partition = self._partition_sweep(entity, spec, params)
        if any(
            name not in params and name not in spec.fixed_params
            and (partition is None or name != partition[0])
            for name in spec.required
        ):
            return False
        query = {**params, **spec.fixed_params}
        if partition is not None:
            query[partition[0]] = partition[1][0]
        page_size = self._effective_page_size(spec)
        try:
            data, page_size = self._get_list_page(spec, 1, page_size, query)
        except DataRefused:
            return False
        if isinstance(data, list):
            is_small = len(data) <= self._max_rows
        elif isinstance(data, dict):
            batch = data.get("list") or []
            total = int(data.get("total") or len(batch))
            is_small = total <= page_size and len(batch) == total
        else:
            is_small = False
        with self._lock:
            if generation == getattr(self._client, "read_generation", 0):
                self._small_table[(generation, entity)] = (now, is_small)
        if is_small and isinstance(data, dict) and (partition is None or len(partition[1]) == 1):
            cache_key = (entity, tuple(sorted((k, str(v)) for k, v in params.items())))
            self._keep_read(cache_key, tuple(data.get("list") or ()), generation)
        return is_small

    def _line_rows(self, lines: "_Lines", where: Cond) -> list[dict]:
        """The lines of the owners a condition names, or of every owner the account may
        read, each carrying its owner as a link."""
        owners = [str(c.value if not isinstance(c.value, tuple) else v)
                  for c in parts(where) if isinstance(c, Compare) and c.field == _OWNER
                  and c.op in ("eq", "in")
                  for v in ((c.value,) if not isinstance(c.value, tuple) else c.value)]
        if not owners:
            owners = [str(r.get("id")) for r in self._fetch(lines.owner, EVERYTHING)]
        if len(owners) > _MAX_LINE_OWNERS:
            raise DataRefused(f"{lines.key}: the lines of more than {_MAX_LINE_OWNERS} records")
        spec = self._entities[lines.owner]
        out = []
        for owner_id in dict.fromkeys(owners):
            detail = self._detail(spec, owner_id)
            if lines.list_key not in detail or (detail[lines.list_key] is not None
                                               and not isinstance(detail[lines.list_key], list)):
                raise DataRefused(f"{lines.key} {owner_id}: line table is unavailable", read_failed=True)
            for item in (detail or {}).get(lines.list_key) or ():
                out.append({**item, "id": f"{owner_id}:{item.get('id')}", _OWNER: owner_id})
        return out

    def _detail(self, spec: "_Entity", id: str) -> dict | None:
        """A record's detail, kept as briefly as list reads are."""
        key = (spec.get_path, id)
        generation = getattr(self._client, "read_generation", 0)
        held = self._cached_read(key, generation)
        if held is not None:
            return held
        # A failure is not an empty table, and is not cached for a later request.
        detail = self._client.get(spec.get_path, id=id)
        if not isinstance(detail, dict):
            raise DataRefused(f"{spec.key} {id}: detail is unavailable", read_failed=True)
        self._keep_read(key, detail, generation)
        return detail

    def _cached_read(self, key, generation):
        with self._lock:
            if generation != getattr(self._client, "read_generation", 0):
                return None
            if generation != self._read_generation:
                self._read.clear()
                self._shown.clear()
                self._read_generation = generation
            held = self._read.get(key)
            if held is None:
                return None
            if time.monotonic() - held[0] >= _READ_FOR_S:
                del self._read[key]
                return None
            self._read.move_to_end(key)
            return held[1]

    def _keep_read(self, key, value, generation):
        with self._lock:
            if generation != getattr(self._client, "read_generation", 0):
                return  # An in-flight old credential read must not seed the new cache.
            self._read[key] = (time.monotonic(), value)
            self._read.move_to_end(key)
            while len(self._read) > _READ_CACHE_SIZE:
                self._read.popitem(last=False)

    def _all(self, entity: str) -> list[dict]:
        return self._fetch(entity, EVERYTHING)

    def _people(self, entity: str) -> list[dict]:
        path = "system/user/simple-list" if entity == _USERS else "system/dept/simple-list"
        rows = self._client.get(path) or []
        return [{"id": r["id"], "name": r.get("nickname") or r.get("name") or str(r["id"])} for r in rows]

    _SERIAL_CODE = re.compile(r"^[A-Za-z]{1,10}\d{6,32}$")
    _CODE_KEYS = ("no", "code", "orderNo", "sn", "bizNo", "sourceNo", "trackNo", "username")
    #: Declarative partition enum/boolean sweeps for list endpoints whose sole non-*Id required
    #: parameter partitions records across tabs/scopes (full-catalog OpenAPI scan).
    _PARTITION_ENUM_PARAMS: dict[tuple[str, str], tuple[object, ...]] = {
        ("product/spu", "tabType"): (0, 1, 2, 3, 4),
        ("wms/inventory", "type"): ("item",),
        ("oa/file-node", "scope"): ("my", "shared", "favorite", "recycle"),
        ("hrm/portal/performance/assessment", "archived"): (False, True),
        ("product/property", "status"): (0, 1),
        ("product/property/value", "status"): (0, 1),
    }

    def _partition_sweep(self, entity: str, spec: "_Entity", params: dict) -> tuple[str, tuple[object, ...]] | None:
        missing = [r for r in spec.required if r not in params and r not in spec.fixed_params]
        if len(missing) != 1:
            return None
        key = (entity, missing[0])
        values = self._PARTITION_ENUM_PARAMS.get(key)
        if not values:
            return None
        return missing[0], values

    def unsearchable_required_entities(self, entities: Iterable[str]) -> tuple[tuple[str, tuple[str, ...]], ...]:
        """Entities skipped by unscoped name search due to unresolved required context parameters."""
        out: list[tuple[str, tuple[str, ...]]] = []
        for entity in entities:
            spec = self._entities.get(entity)
            if spec is None:
                continue
            missing_req = [
                r for r in spec.required
                if r not in spec.fixed_params
                and (entity, r) not in self._PARTITION_ENUM_PARAMS
                and (not r.endswith("Id") or self._sole_parent(spec, r[:-2]) == "")
            ]
            if missing_req:
                out.append((entity, tuple(missing_req)))
        return tuple(out)

    def name_searchable(self, entity: str, text: str) -> bool:
        """Whether an unscoped lookup across every entity can check `entity` without
        unbounded full-table pagination or writing GET side effects."""
        token = text.strip()
        is_serial = bool(self._SERIAL_CODE.fullmatch(token))
        if entity in (_USERS, _DEPTS):
            return not is_serial
        spec = self._entities.get(entity)
        if spec is None:
            return False
        full_path = "/admin-api/" + spec.list_path.lstrip("/")
        if full_path in self._writing_gets or spec.list_path in self._writing_gets:
            return False
        paths = self._docs.get("paths") or {}
        if "id" not in spec.props and (spec.has_get or full_path not in paths or not _unpaged(self._docs, spec.list_path)):
            return False
        missing_req = [r for r in spec.required if r not in spec.fixed_params]
        if any(
            (entity, r) not in self._PARTITION_ENUM_PARAMS
            and (not r.endswith("Id") or self._sole_parent(spec, r[:-2]) == "")
            for r in missing_req
        ):
            return False
        if self._narrowing(entity, text) is not EVERYTHING:
            return True
        if is_serial and not (set(self._CODE_KEYS) & set(spec.props)):
            return False
        if full_path not in paths:
            return False
        if _unpaged(self._docs, spec.list_path):
            return True
        if not (spec.name_field or (set(self._CODE_KEYS) & set(spec.props))):
            return False
        return self._small_paged_table(entity, spec)

    def _narrowing(self, entity: str, text: str) -> Cond:
        """A name search pushed down where the list has a name or number parameter."""
        spec = self._entities.get(entity)
        if spec is None and not self._entities:
            self._known()
            spec = self._entities.get(entity)
        if spec is None:
            return EVERYTHING
        token = text.strip()
        if self._SERIAL_CODE.fullmatch(token):
            candidates = [*self._CODE_KEYS]
            if spec.name_field in self._CODE_KEYS:
                candidates.insert(0, spec.name_field)
        else:
            candidates = [spec.name_field, "name", "title", "nickname", "subject",
                          "keyword", "search", "itemName"]
            if re.fullmatch(r"[A-Za-z0-9_-]{3,64}", token):
                candidates.extend(self._CODE_KEYS)
        for key in dict.fromkeys(c for c in candidates if c):
            if key not in spec.params:
                continue
            kind = spec.params[key].get("type")
            if key == spec.name_field or (key in ("keyword", "search") and kind in (None, "string")) or (
                key in spec.props and kind in (None, "string")
            ):
                return Compare(key, "contains", text)
        return EVERYTHING

    def _pushdown(self, spec: "_Entity", where: Cond) -> dict:
        """Query parameters that narrow the list without losing a match of `where`: an
        exact number or code, or a name the list matches by containment."""
        bound = self._query_parameters(spec.key, where)
        params = dict(bound)
        for cond in parts(where):
            if not isinstance(cond, Compare) or cond.field not in spec.params:
                continue
            if spec.money.get(cond.field) == "分":
                # Conditions use the same yuan values as facts and totals. Filter in
                # memory rather than passing yuan to an endpoint that expects cents.
                continue
            kind = spec.params[cond.field].get("type")
            value = cond.value
            if cond.op == "in" and isinstance(value, tuple) and len(value) == 1:
                value, op = value[0], "eq"
            else:
                op = cond.op
            if kind in ("integer", "number") and op == "eq" and str(value).lstrip("-").isdigit():
                if cond.field in params and str(params[cond.field]) != str(value):
                    raise DataRefused("explicit condition conflicts with the bound query scope")
                params[cond.field] = value
            elif kind == "boolean" and op == "eq":
                # Only a value that is a yes/no word is pushed down: the application
                # ignores a word it does not know, and the read that comes back
                # unfiltered is then counted as if the condition had been applied.
                flag = as_bool(value)
                if flag is not None:
                    params[cond.field] = "true" if flag else "false"
            elif kind == "string" and op in ("eq", "contains") and value:
                params[cond.field] = value
        if any(str(params.get(name)) != str(value) for name, value in bound.items()):
            raise DataRefused("explicit condition conflicts with the bound query scope")
        return params

    def _with_parent(self, spec: "_Entity", params: dict) -> dict:
        """The parent a list needs that the question did not name, when the account can
        read exactly one such record: the account set a ledger is read under, the one
        official account a page shows. The application itself would show that one -- a
        ledger page restores the account set it may use, a mall page selects the first
        account -- so the read is the account's own, not a choice made for it. Several
        candidates means the person must choose, and the list refuses as it did."""
        for name in spec.required:
            if name in params or name in spec.fixed_params or not name.endswith("Id"):
                continue
            parent = self._sole_parent(spec, name[:-2])
            if parent != "":
                params[name] = parent
        return params

    def _sole_parent(self, spec: "_Entity", base: str) -> object:
        """The id of the one record the required parameter's name points at, or "" when
        the name points at no entity of this account, at an entity whose own list needs a
        parent, or at several records."""
        key = self._parent_entity(spec, base)
        target = self._entities.get(key) if key else None
        if target is None or target.required:
            return ""
        full_target = "/admin-api/" + target.list_path.lstrip("/")
        if full_target in self._writing_gets or target.list_path in self._writing_gets:
            return ""
        generation = getattr(self._client, "read_generation", 0)
        cache_key = ("__sole_parent__", key)
        cached = self._cached_read(cache_key, generation)
        if cached is not None:
            return cached
        try:
            answer = self._client.get(target.list_path, pageNo=1, pageSize=2,
                                      **target.fixed_params) or {}
        except DataRefused:
            return ""
        rows = answer if isinstance(answer, list) else (answer.get("list") or [])
        result = rows[0]["id"] if len(rows) == 1 and rows[0].get("id") is not None else ""
        self._keep_read(cache_key, result, generation)
        return result

    def _unmet_conditions(self, spec: "_Entity", params: dict, exc: DataRefused) -> DataRefused:
        """A refused read, with the conditions it left out named as the documentation names
        them. The application reports one missing parameter at a time, and a page may need
        several before it shows anything ("部门 id" and "时间范围"); only the endpoint's own
        required parameters are named, and none of them is supplied."""
        said = exc.reason
        if not said or exc.permission_denied or exc.read_failed:
            return exc
        given = set(params) | set(spec.fixed_params)
        labels = [spec.required_labels.get(name, name) for name in spec.required
                  if name not in given]
        # A label the application's own sentence already names is not repeated: the two
        # sources word the same parameter their own way ("部门 id" and "部门 id 不能为空",
        # "文件夹标识" and "文件夹类型"), and they share their opening characters.
        rest = [label for label in labels if label and label[:2] not in said]
        if not rest:
            return exc
        more = "、".join(rest)
        return DataRefused(f"{exc}（还需要：{more}）",
                           reason=f"{said}（这项列表还需要先给出：{more}）")

    def _parent_entity(self, spec: "_Entity", base: str) -> str:
        """The entity a required parameter's words name: the one of this entity's own
        module whose resource ends with those words ("accountSet" -> the accounting
        module's account set, "account" -> the official account of the mall's pages),
        else one of another module when that alone names it."""
        resource = "-".join(w.lower() for w in re.findall(r"[A-Z]?[a-z0-9]+", base))
        if not resource:
            return ""
        same, other = [], []
        for key in self._entities:
            module, _, tail = key.partition("/")
            last = tail.rsplit("/", 1)[-1]
            if last == resource or last.endswith("-" + resource):
                (same if module == spec.module else other).append(key)
        found = same or other
        return found[0] if len(found) == 1 else ""

    def _display(self, entity: str, row: dict) -> str:
        if entity in (_USERS, _DEPTS):
            return str(row.get("name") or row.get("id"))
        if entity in self._lines:
            # A line is called by what it is of: its product.
            return str(row.get("productName") or row.get("name") or row.get("id"))
        spec = self._entities.get(entity)
        if spec is not None and "id" not in spec.props:
            schema = self._known().entity(entity)
            shown = []
            for info in schema.fields:
                value = row.get(spec.links.get(info.key) or info.key)
                if info.listed and info.kind in ("text", "link", "date", "datetime") and value not in (None, ""):
                    shown.append(f"{info.label} {value}")
            return " · ".join(shown) or _row_id(row)
        for key in ((spec.name_field,) if spec and spec.name_field else ()) + ("name", "no", "nickname"):
            if row.get(key):
                return str(row[key])
        # Neither name nor number: the first values its list shows of its own (a
        # receivable plan: "期数 2 · 计划回款金额 21,650.00"), not of the records it names.
        schema = self._known().entity(entity) if spec is not None else None
        shown = []
        for info in (schema.fields if schema is not None else ()):
            if len(shown) == 2:
                break
            if (not info.listed or info.kind in ("link", "text") or info.key in spec.derived
                    or row.get(info.key) in (None, "")):
                continue
            shown.append(f"{info.label} {self._value(info, row.get(info.key), row, spec)[1]}")
        return " · ".join(shown) or str(row.get("id"))

    def _row(self, entity: str, row: dict, fields, *,
             people_names: dict[str, dict[str, str]] | None = None) -> Row:
        schema = self._known().entity(entity)
        spec = self._entities.get(entity)
        values, shown, units = {}, {}, {}
        for key in fields:
            if key in (NAME, ID):
                continue
            info = schema.field(key) if schema is not None else None
            raw = row.get(key)
            if info is None:
                values[key] = raw
                continue
            value, text = self._value(info, raw, row, spec,
                                      money_unit=self._money_for(entity, key), people_names=people_names)
            values[key], shown[key] = value, text
            if info.kind == "money":
                unit = self._money_for(entity, key)
                units[key] = "元" if unit in ("元", "分") else unit
        return Row(id=_row_id(row), display=self._display(entity, row),
                   values=values, shown=shown, units=units)

    def _whole_amount_unit(self, prop: dict) -> str:
        """The unit of a whole-number amount whose description states none.

        This API writes an amount either as a decimal or as a whole number of a smaller
        unit, and says the unit on some fields only (应付金额（总） beside 退款金额，单位：分).
        When every whole-number field of the API that does state a unit states the same
        one, an unstated whole-number amount is in that unit too; shown as it is stored
        it would read a hundred times too large. Where they disagree, or none says,
        nothing is assumed."""
        if prop.get("type") != "integer":
            return ""
        if not hasattr(self, "_whole_unit"):
            stated = {unit[0] for schema in self._docs.get("components", {}).get("schemas", {}).values()
                      for field in (schema.get("properties") or {}).values()
                      if isinstance(field, dict) and field.get("type") == "integer"
                      for unit in [_money_unit(str(field.get("description") or ""))]
                      if unit[:1] in ("元", "分")}
            self._whole_unit = next(iter(stated)) if len(stated) == 1 else ""
        return self._whole_unit

    def _money_for(self, entity: str, key: str) -> str:
        spec = self._entities.get(entity) or self._lines.get(entity)
        return spec.money.get(key, "") if spec is not None else ""

    def _value(self, info: FieldSchema, raw, row: dict, spec, *, money_unit: str = "",
               people_names: dict[str, dict[str, str]] | None = None):
        if raw is None or raw == "":
            return None, ("否" if info.kind == "bool" else "(empty)")
        if info.kind == "link":
            name_key = (spec.links.get(info.key) if spec is not None else "") or ""
            display = str(row.get(name_key) or "") if name_key else ""
            if not display and info.relation in (_USERS, _DEPTS):
                if people_names is None:
                    display = next((p["name"] for p in self._people(info.relation)
                                    if str(p["id"]) == str(raw)), "")
                else:
                    if info.relation not in people_names:
                        names = {}
                        for person in self._people(info.relation):
                            names.setdefault(str(person["id"]), person["name"])
                        people_names[info.relation] = names
                    display = people_names[info.relation].get(str(raw), "")
            elif not display and info.relation in self._entities:
                display = self._display_of(info.relation, str(raw))
            return LinkValue(str(raw), display or str(raw)), display or str(raw)
        if info.kind in ("date", "datetime") and isinstance(raw, (int, float)):
            moment = datetime.fromtimestamp(raw / 1000, self._zone()).replace(tzinfo=None)
            return moment, (moment.strftime("%Y-%m-%d") if moment.hour == moment.minute == 0
                            else moment.strftime("%Y-%m-%d %H:%M"))
        if spec is not None and info.key in spec.lists and isinstance(raw, (list, tuple)):
            names = dict(self._dicts.get(spec.lists[info.key], ()))
            text = "、".join(names.get(str(v), str(v)) for v in raw)
            return (text, text) if text else (None, "(empty)")
        if info.kind == "choice":
            key = str(raw)
            return key, next((c.label for c in info.choices if c.key == key), key)
        if info.kind == "money" and isinstance(raw, (int, float)) and not isinstance(raw, bool):
            unit = money_unit or (spec.money.get(info.key, "") if spec is not None else "")
            amount = Decimal(str(raw)) / (100 if unit == "分" else 1)
            suffix = " 元" if unit in ("元", "分") else (" " + unit if unit else "")
            return float(amount), f"{amount:,.2f}{suffix}"
        if info.kind == "bool":
            return bool(raw), "是" if raw else "否"
        return raw, str(raw)

    def _display_of(self, entity: str, id: str) -> str:
        """A linked record's name when the row carries only its number, from the list the
        account reads it from (kept briefly: one answer reads many rows)."""
        generation = getattr(self._client, "read_generation", 0)
        self._cached_read(("generation_check",), generation)
        now = time.monotonic()
        with self._lock:
            held = self._shown.get(entity)
        if held is None or now - held[0] > _SHOWN_FOR_S:
            try:
                rows = self._all(entity)
            except DataRefused:
                rows = []
            held = (now, {str(r.get("id")): self._display(entity, r) for r in rows})
            with self._lock:
                if generation == getattr(self._client, "read_generation", 0):
                    self._shown[entity] = held
        return held[1].get(id, "")

    def _zone(self):
        try:
            return ZoneInfo(self._zone_name)
        except ZoneInfoNotFoundError:
            return None


@dataclass(frozen=True)
class _Lines:
    """A line table of a record's detail, as an entity of its own."""
    key: str
    owner: str
    list_key: str
    columns: tuple[str, ...]
    schema: EntitySchema
    money: dict[str, str] = field(default_factory=dict)


class _Entity:
    __slots__ = ("key", "module", "resource", "label", "full_label", "props", "params", "required",
                 "required_labels", "has_get", "view", "operations", "links", "name_field",
                 "derived", "get_path", "list_path", "component", "lists", "fixed_params", "money",
                 "max_page_size")

    def __init__(self, **kw):
        self.links, self.name_field, self.derived = {}, "", set()
        #: The parameters the endpoint requires of every read, and what the
        #: documentation calls them.
        self.required: tuple[str, ...] = ()
        self.required_labels: dict[str, str] = {}
        #: Fields holding several codes or words (a payment app's channels) -> the
        #: dictionary naming each, or "" when they are shown as they are.
        self.lists = {}
        self.money: dict[str, str] = {}
        self.max_page_size: int = _PAGE_SIZE
        for k, v in kw.items():
            setattr(self, k, v)


def _menu_nodes(menus, names=(), path=()):
    """Actor-visible menu entries, including informational wrappers and non-list pages."""
    for menu in menus:
        if not isinstance(menu, dict) or menu.get("visible") is False:
            continue
        words = tuple(w for w in str(menu.get("path") or "").strip("/").split("/") if w)
        route = str(menu.get("path") or "")
        here = (names + (str(menu.get("name") or ""),),
                words if route.startswith("/") else path + words)
        yield menu, here
        children = menu.get("children") or []
        if children:
            yield from _menu_nodes(children, *here)


def _valid_menus(menus) -> bool:
    """A malformed or omitted entry cannot prove a complete actor menu directory."""
    return isinstance(menus, (list, tuple)) and all(
        isinstance(menu, dict) and isinstance(menu.get("name"), str) and bool(menu["name"].strip())
        and isinstance(menu.get("path"), str)
        and (menu.get("component") is None or isinstance(menu.get("component"), str))
        and _valid_menus(menu.get("children") or ()) for menu in menus)


def _dict_label(name: str) -> str:
    """A dictionary's name as a field's: without the module's tag and the word for a kind
    ("CRM 商机结束状态类型" -> "商机结束状态")."""
    name = re.sub(r"^[A-Za-z]+\s+", "", name.strip())
    return re.sub(r"类型$", "", name) or name


def _page_item(operation: dict, schemas: dict) -> str:
    """The item schema of a list endpoint's `CommonResult<PageResult<Item>>`, or of an
    unpaged one's `CommonResult<List<Item>>` (a tree's nodes, a short list of levels)."""
    try:
        content = next(iter((operation.get("responses") or {}).get("200", {}).get("content", {}).values()))
        ref = content["schema"]["$ref"].split("/")[-1]
        data = schemas[ref]["properties"]["data"]
        if data.get("type") == "array":
            return data["items"]["$ref"].split("/")[-1]
        page = data["$ref"].split("/")[-1]
        return schemas[page]["properties"]["list"]["items"]["$ref"].split("/")[-1]
    except (KeyError, StopIteration, TypeError):
        return ""


def _endpoint_resp_vo(operation: dict, schemas: dict) -> str:
    """Resolve item or detail VO schema name for any GET operation."""
    item = _page_item(operation, schemas)
    if item:
        return item
    try:
        content = next(iter((operation.get("responses") or {}).get("200", {}).get("content", {}).values()))
        ref = content["schema"]["$ref"].split("/")[-1]
        data = schemas[ref]["properties"]["data"]
        return data.get("$ref", "").split("/")[-1]
    except (KeyError, StopIteration, TypeError, AttributeError):
        return ""


def _unpaged(docs: dict, path: str) -> bool:
    operation = docs["paths"]["/admin-api/"+path]["get"]
    schemas = docs.get("components", {}).get("schemas", {})
    try:
        ref = operation["responses"]["200"]["content"]["*/*"]["schema"]["$ref"].split("/")[-1]
        return schemas[ref]["properties"]["data"].get("type") == "array"
    except (KeyError, TypeError):
        return False


def _row_id(row: dict) -> str:
    return str(row[_TABLE_REF] if _TABLE_REF in row else row.get("id"))


def _kind(prop: dict) -> str | None:
    kind, fmt = prop.get("type"), prop.get("format")
    if fmt == "date-time":
        return "datetime"
    if fmt == "date":
        return "date"
    return {"string": "text", "integer": "number", "number": "number", "boolean": "bool"}.get(kind)


def _link_label(name_desc: str, id_desc: str) -> str:
    """What a link is called: its display field's name without 名称/名字, else its id
    field's without 编号 ("客户名称" -> 客户, "负责人的用户编号" -> 负责人)."""
    for text in (name_desc, id_desc):
        label = re.sub(r"(的)?(用户)?(名称|名字|昵称|编号|ID|Id)$", "", _plain_label(text))
        if label:
            return label
    return id_desc


def _money_unit(text: str) -> str:
    """Keep the API or column's declared monetary unit; never infer a currency."""
    found = re.search(r"单位\s*[:：]?\s*([^，,；;（）()\s]+)|[（(]\s*(元|分)\s*[）)]", text)
    return (found.group(1) or found.group(2)) if found else ""


def _plain_label(text: str) -> str:
    """A field description as a label: without the unit or format note after a comma
    ("合计产品价格，单位：元" -> 合计产品价格)."""
    return re.split(r"[，,]\s*(?:单位|百分比|格式|例如|参见)", text.strip(), maxsplit=1)[0].strip() or text.strip()


def _fields_in(cond) -> tuple[str, ...]:
    out: list[str] = []

    def walk(c):
        if isinstance(c, Compare):
            out.append(c.field)
        for child in getattr(c, "items", ()) or ():
            walk(child)
        if hasattr(c, "item"):
            walk(c.item)
    walk(cond)
    return tuple(dict.fromkeys(out))


def _sortable(value):
    if value is None:
        return (0, "")
    if isinstance(value, LinkValue):
        return (1, value.display)
    if isinstance(value, (int, float)):
        return (1, float(value))
    return (1, str(value))


__all__ = ["MODULES", "YudaoGoalData"]

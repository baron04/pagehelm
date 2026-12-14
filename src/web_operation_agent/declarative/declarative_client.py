"""Reusable same-actor JSON HTTP client with write transport fault classification."""
from __future__ import annotations

from dataclasses import dataclass
import http.cookiejar
import httpx
import json
import re
import time
from typing import Any, Callable, Mapping
import urllib.parse

from web_operation_agent.business.dispatch_evidence import mutation_transport
from web_operation_agent.business.errors import (
    BusinessMutationIndeterminate,
    BusinessToolAuthenticationError,
    BusinessToolError,
    BusinessToolPermissionError,
)
from web_operation_agent.business.write_pipeline import DEFAULT_SECRET_FIELD_PATTERN


_PAGINATION_STYLES = frozenset({"none", "page", "offset", "cursor"})


@dataclass(frozen=True, slots=True)
class PaginationSpec:
    """Declarative collection pagination, envelope, truncation, and multi-scene merge config."""

    style: str = "none"
    page_param: str = "pageNo"
    size_param: str = "pageSize"
    offset_param: str = "offset"
    limit_param: str = "limit"
    cursor_param: str = "cursor"
    next_cursor_path: str = "next_cursor"
    total_path: str = ""
    page_size: int = 200
    max_pages: int = 100
    max_rows: int = 20_000
    total_timeout_s: float = 30.0
    scene_param: str = ""
    scene_values: tuple[Any, ...] = ()

    def __post_init__(self) -> None:
        if self.style not in _PAGINATION_STYLES:
            raise ValueError(f"unsupported pagination style: {self.style!r}")
        if isinstance(self.page_size, bool) or not isinstance(self.page_size, int) or self.page_size < 1:
            raise ValueError("page_size must be a positive integer")
        if isinstance(self.max_pages, bool) or not isinstance(self.max_pages, int) or self.max_pages < 1:
            raise ValueError("max_pages must be a positive integer")
        if isinstance(self.max_rows, bool) or not isinstance(self.max_rows, int) or self.max_rows < 1:
            raise ValueError("max_rows must be a positive integer")
        if isinstance(self.total_timeout_s, bool) or float(self.total_timeout_s) <= 0:
            raise ValueError("total_timeout_s must be positive")


@dataclass(frozen=True, slots=True)
class CollectionReadResult:
    """Explicit collection read outcome including truncation metadata."""

    rows: list[dict]
    truncated: bool = False
    truncated_reason: str = ""
    fetched_rows: int = 0
    total_rows: int | None = None


_ENVELOPE_TOTAL_KEYS = ("total", "totalCount", "total_count", "count")


def extract_dotted_path(payload: Any, path: str) -> Any:
    """Resolve a dotted key path (e.g. ``data.list``) without executing expressions."""
    if not path:
        return payload
    cur = payload
    for part in path.split("."):
        if not isinstance(cur, Mapping) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _infer_envelope_total(payload: Any, collection_key: str) -> int | None:
    """Extract an integer total from an envelope mapping when ``total_path`` was omitted."""
    if not isinstance(payload, Mapping):
        return None
    containers: list[Mapping[str, Any]] = []
    if collection_key and "." in collection_key:
        parent_path, _, _ = collection_key.rpartition(".")
        parent = extract_dotted_path(payload, parent_path)
        if isinstance(parent, Mapping):
            containers.append(parent)
    containers.append(payload)
    collection_leaf = collection_key.rsplit(".", 1)[-1] if collection_key else ""
    for key in _ENVELOPE_TOTAL_KEYS:
        if key == collection_leaf:
            continue
        for container in containers:
            val = container.get(key)
            if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                return int(val)
    return None


def _reject_all_cookies() -> httpx.Cookies:
    return httpx.Cookies(
        http.cookiejar.CookieJar(policy=http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))
    )


def valid_record_id(rid: Any) -> bool:
    if isinstance(rid, int) and not isinstance(rid, bool):
        return rid >= 0
    return isinstance(rid, str) and bool(re.fullmatch(r"[A-Za-z0-9_.:-]{1,120}", rid))


def strip_secret_fields(value: Any, *, extra_secret_keys: frozenset[str] | set[str] = frozenset()) -> Any:
    extra_cf = frozenset(str(k).casefold() for k in extra_secret_keys) if extra_secret_keys else frozenset()
    if isinstance(value, dict):
        return {
            k: strip_secret_fields(v, extra_secret_keys=extra_cf)
            for k, v in value.items()
            if not DEFAULT_SECRET_FIELD_PATTERN.search(str(k)) and str(k).casefold() not in extra_cf
        }
    if isinstance(value, list):
        return [strip_secret_fields(item, extra_secret_keys=extra_cf) for item in value]
    return value


class DeclarativeRestClient:
    """Reusable same-actor JSON HTTP client backed by ``httpx`` with write fault classification.

    Read requests optionally reuse a bounded ``httpx.Client`` keep-alive connection pool
    (never persisting cookies, never following redirects, and never auto-retrying). Write
    requests always dispatch over a fresh, non-redirecting ``httpx`` transport with explicit
    indeterminate fault reporting.
    """

    def __init__(
        self,
        origin: str,
        *,
        api_token: str = "",
        headers_factory: Callable[[], Mapping[str, str]] | None = None,
        timeout_s: float = 3.0,
        keep_alive: bool = False,
    ):
        self.origin = origin.rstrip("/")
        self._api_token = api_token
        self._headers_factory = headers_factory
        self.timeout_s = timeout_s
        self.keep_alive = bool(keep_alive)
        self._read_client = httpx.Client(
            timeout=self.timeout_s,
            follow_redirects=False,
            trust_env=False,
            cookies=_reject_all_cookies(),
            limits=httpx.Limits(
                max_keepalive_connections=8 if self.keep_alive else 0,
                max_connections=16,
            ),
        )

    def _headers(self) -> dict[str, str]:
        if self._headers_factory is not None:
            return dict(self._headers_factory())
        return {"Authorization": f"Bearer {self._api_token}"} if self._api_token else {}

    def close(self) -> None:
        """Close the pooled ``httpx`` read client."""
        self._read_client.close()

    def __enter__(self) -> "DeclarativeRestClient":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def get_json(self, path: str, **params) -> dict:
        if params:
            sep = "&" if "?" in path else "?"
            path += sep + urllib.parse.urlencode(params, doseq=True)
        try:
            response = self._read_client.get(
                self.origin + path,
                headers=self._headers(),
                timeout=self.timeout_s,
            )
        except httpx.HTTPError as exc:
            raise BusinessToolError("the application API is unavailable") from exc
        if response.status_code == 401:
            raise BusinessToolAuthenticationError("the delegated credential was refused")
        if response.status_code == 403:
            raise BusinessToolPermissionError("the application denied this actor read access")
        if not (200 <= response.status_code < 300):
            raise BusinessToolError("the application API is unavailable")
        try:
            payload = response.json()
        except ValueError as exc:
            raise BusinessToolError("the application API is unavailable") from exc
        if not isinstance(payload, dict):
            raise BusinessToolError("the application API returned an invalid document")
        return payload

    def _validate_and_append_rows(
        self,
        source: Any,
        *,
        rows: list[dict],
        seen: set[str],
        id_field: str,
        expected: set[str],
        max_rows: int,
        raise_on_overflow: bool,
        extra_secret_keys: frozenset[str] = frozenset(),
    ) -> tuple[int, bool]:
        if not isinstance(source, list):
            raise BusinessToolError("the application API returned an invalid collection")
        if raise_on_overflow and len(rows) + len(source) > max_rows:
            raise BusinessToolError("the application API returned too many records")
        added = 0
        for raw in source:
            if not isinstance(raw, dict):
                raise BusinessToolError("the application API returned an invalid record")
            if not (expected <= set(raw)):
                raise BusinessToolError("the application API returned an incomplete record")
            rid = raw.get(id_field)
            if not valid_record_id(rid):
                raise BusinessToolError("the application API returned an invalid record identity")
            rid_key = str(rid)
            if rid_key in seen:
                if raise_on_overflow:
                    raise BusinessToolError("the application API returned an invalid record identity")
                continue
            if len(rows) >= max_rows:
                return added, True
            seen.add(rid_key)
            rows.append(strip_secret_fields(raw, extra_secret_keys=extra_secret_keys))
            added += 1
        return added, False

    def get_collection_result(
        self,
        path: str,
        *,
        collection_key: str = "",
        id_field: str = "id",
        required_keys: tuple[str, ...] = (),
        max_rows: int = 10_000,
        params: Mapping[str, Any] | None = None,
        pagination: PaginationSpec | None = None,
        extra_secret_keys: frozenset[str] = frozenset(),
    ) -> CollectionReadResult:
        """Read a collection with optional dotted envelope, pagination, truncation, and same-actor scenes."""
        base_params = dict(params or {})
        expected = set(required_keys) | {id_field} if required_keys else {id_field}
        if pagination is None or (pagination.style == "none" and not pagination.scene_values):
            payload = self.get_json(path, **base_params)
            source = extract_dotted_path(payload, collection_key) if collection_key else payload
            rows: list[dict] = []
            seen: set[str] = set()
            self._validate_and_append_rows(
                source,
                rows=rows,
                seen=seen,
                id_field=id_field,
                expected=expected,
                max_rows=max_rows,
                raise_on_overflow=True,
                extra_secret_keys=extra_secret_keys,
            )
            total_raw = (
                extract_dotted_path(payload, pagination.total_path)
                if (pagination and pagination.total_path)
                else _infer_envelope_total(payload, collection_key)
            )
            total_rows = (
                int(total_raw)
                if isinstance(total_raw, int) and not isinstance(total_raw, bool) and total_raw >= len(rows)
                else len(rows)
            )
            truncated = total_rows > len(rows)
            return CollectionReadResult(
                rows=rows,
                truncated=truncated,
                truncated_reason="partial_page" if truncated else "",
                fetched_rows=len(rows),
                total_rows=total_rows,
            )

        row_cap = min(max_rows, pagination.max_rows)
        deadline = time.monotonic() + float(pagination.total_timeout_s)
        scenes = tuple(pagination.scene_values) if (pagination.scene_param and pagination.scene_values) else (None,)
        rows = []
        seen = set()
        truncated = False
        truncated_reason = ""
        reported_total: int | None = None

        for scene in scenes:
            page_num = 1
            offset = 0
            cursor: Any = ""
            pages_fetched = 0
            scene_fetched = 0
            scene_total: int | None = None
            while True:
                if time.monotonic() > deadline:
                    truncated, truncated_reason = True, "timeout"
                    break
                if pages_fetched >= pagination.max_pages:
                    truncated, truncated_reason = True, "max_pages"
                    break
                req_params = dict(base_params)
                if scene is not None:
                    req_params[pagination.scene_param] = scene
                if pagination.style == "page":
                    req_params[pagination.page_param] = page_num
                    req_params[pagination.size_param] = pagination.page_size
                elif pagination.style == "offset":
                    req_params[pagination.offset_param] = offset
                    req_params[pagination.limit_param] = pagination.page_size
                elif pagination.style == "cursor":
                    req_params[pagination.limit_param] = pagination.page_size
                    if cursor:
                        req_params[pagination.cursor_param] = cursor

                payload = self.get_json(path, **req_params)
                pages_fetched += 1
                source = extract_dotted_path(payload, collection_key) if collection_key else payload
                page_len = len(source) if isinstance(source, list) else 0
                raw_total = (
                    extract_dotted_path(payload, pagination.total_path)
                    if pagination.total_path
                    else _infer_envelope_total(payload, collection_key)
                )
                if isinstance(raw_total, int) and not isinstance(raw_total, bool) and raw_total >= 0:
                    scene_total = raw_total
                    if len(scenes) == 1:
                        reported_total = raw_total

                _added, hit_cap = self._validate_and_append_rows(
                    source,
                    rows=rows,
                    seen=seen,
                    id_field=id_field,
                    expected=expected,
                    max_rows=row_cap,
                    raise_on_overflow=False,
                    extra_secret_keys=extra_secret_keys,
                )
                scene_fetched += page_len
                if hit_cap:
                    truncated, truncated_reason = True, "max_rows"
                    break
                if pagination.style == "none":
                    break
                if page_len == 0:
                    break
                if pagination.style == "cursor":
                    next_cursor = extract_dotted_path(payload, pagination.next_cursor_path)
                    if not next_cursor or next_cursor == cursor:
                        break
                    cursor = next_cursor
                elif pagination.style == "page":
                    if pagination.total_path and scene_total is not None and scene_total > 0 and scene_fetched >= scene_total:
                        break
                    if page_len < pagination.page_size:
                        break
                    page_num += 1
                elif pagination.style == "offset":
                    offset += page_len
                    if pagination.total_path and scene_total is not None and scene_total > 0 and offset >= scene_total:
                        break
                    if page_len < pagination.page_size:
                        break
            if not truncated and scene_total is not None and scene_total > scene_fetched:
                truncated, truncated_reason = True, "partial_page"
            if truncated:
                break

        return CollectionReadResult(
            rows=rows,
            truncated=truncated,
            truncated_reason=truncated_reason,
            fetched_rows=len(rows),
            total_rows=reported_total if (reported_total is not None and reported_total >= len(rows)) else (None if truncated else len(rows)),
        )

    def get_collection(
        self,
        path: str,
        *,
        collection_key: str = "",
        id_field: str = "id",
        required_keys: tuple[str, ...] = (),
        max_rows: int = 10_000,
        params: Mapping[str, Any] | None = None,
        pagination: PaginationSpec | None = None,
        extra_secret_keys: frozenset[str] = frozenset(),
    ) -> list[dict]:
        return self.get_collection_result(
            path,
            collection_key=collection_key,
            id_field=id_field,
            required_keys=required_keys,
            max_rows=max_rows,
            params=params,
            pagination=pagination,
            extra_secret_keys=extra_secret_keys,
        ).rows

    def get_record(
        self,
        path: str,
        *,
        detail_key: str = "",
        extra_secret_keys: frozenset[str] = frozenset(),
    ) -> dict | None:
        try:
            resp = self._read_client.get(
                self.origin + path,
                headers=self._headers(),
                timeout=self.timeout_s,
            )
        except httpx.HTTPError as exc:
            raise BusinessToolError("the application API is unavailable") from exc
        if resp.status_code == 404:
            return None
        if resp.status_code in (401, 403):
            raise BusinessToolPermissionError("readback denied")
        if not (200 <= resp.status_code < 300):
            raise BusinessToolError(f"read failed: HTTP {resp.status_code}")
        try:
            payload = resp.json()
        except ValueError as exc:
            raise BusinessToolError("the application API is unavailable") from exc
        doc = payload.get(detail_key) if (detail_key and isinstance(payload, dict)) else payload
        return strip_secret_fields(doc, extra_secret_keys=extra_secret_keys) if isinstance(doc, dict) else None

    @staticmethod
    def _fresh_write_client(timeout_s: float) -> httpx.Client:
        return httpx.Client(
            timeout=timeout_s,
            follow_redirects=False,
            trust_env=False,
            cookies=_reject_all_cookies(),
            limits=httpx.Limits(max_keepalive_connections=0, max_connections=1),
        )

    def put_once(self, path: str, payload: dict) -> dict:
        body = json.dumps(payload).encode("utf-8")
        headers = {**self._headers(), "Content-Type": "application/json"}
        with mutation_transport() as transport:
            try:
                with self._fresh_write_client(max(self.timeout_s, 5.0)) as client:
                    resp = client.put(self.origin + path, content=body, headers=headers)
            except httpx.HTTPError as exc:
                raise BusinessMutationIndeterminate("transport error during PUT", phase="dispatch") from exc
            if resp.status_code == 401:
                transport.rejected()
                raise BusinessToolAuthenticationError("the delegated credential was refused")
            if resp.status_code == 403:
                transport.rejected()
                raise BusinessToolPermissionError("application denied write")
            if resp.status_code != 200:
                raise BusinessMutationIndeterminate("HTTP error during PUT", phase="dispatch")
            try:
                parsed = resp.json()
            except ValueError as exc:
                raise BusinessMutationIndeterminate("transport error during PUT", phase="dispatch") from exc
            transport.applied()
            return parsed

    def post_mutation(
        self,
        path: str,
        payload: dict,
        *,
        record_key: str = "",
        id_field: str = "id",
        conflict_message: str = "a conflicting record already exists",
        forbidden_message: str = "the application does not allow this actor to create records",
    ) -> dict:
        body = json.dumps(payload).encode("utf-8")
        headers = {**self._headers(), "Content-Type": "application/json"}
        with mutation_transport() as transport:
            try:
                with self._fresh_write_client(max(self.timeout_s, 10.0)) as client:
                    response = client.post(self.origin + path, content=body, headers=headers)
            except httpx.HTTPError as exc:
                raise BusinessMutationIndeterminate("the application API did not report an outcome", phase="dispatch") from exc
            if response.status_code == 409:
                transport.rejected()
                raise BusinessToolError(conflict_message)
            if response.status_code == 401:
                transport.rejected()
                raise BusinessToolAuthenticationError("the delegated credential was refused")
            if response.status_code == 403:
                transport.rejected()
                raise BusinessToolPermissionError(forbidden_message)
            if not (200 <= response.status_code < 300):
                raise BusinessMutationIndeterminate("mutation returned no safe outcome", phase="dispatch")
            try:
                result = response.json()
            except ValueError as exc:
                raise BusinessMutationIndeterminate("the application API did not report an outcome", phase="dispatch") from exc
            record = result.get(record_key) if (record_key and isinstance(result, dict)) else result
            if not isinstance(record, dict) or not valid_record_id(record.get(id_field)):
                raise BusinessMutationIndeterminate(
                    "mutation returned no acknowledgement", phase="acknowledgement"
                )
            transport.applied()
            return result


__all__ = [
    "CollectionReadResult",
    "DeclarativeRestClient",
    "PaginationSpec",
    "extract_dotted_path",
    "strip_secret_fields",
    "valid_record_id",
]

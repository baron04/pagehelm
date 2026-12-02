"""Post-handoff and collection-save readback verification helpers for native submit."""
from __future__ import annotations

import inspect
import re
import time
from urllib.parse import urlsplit

from .submit_contract import is_empty, same_value, strip_volatile
from ..goal.data import DataRefused
from ..privacy import redact_sensitive_assignments, redact_session_handoffs


def _obs_read_source(s) -> str:
    obs = getattr(s, "obs", None)
    if obs is None:
        return ""
    for attr in ("page_read", "page_query"):
        meta = getattr(obs, attr, None)
        if isinstance(meta, dict):
            path = str(meta.get("path") or "").strip()
            if path:
                return path
    return ""


_ACTION_ROUTE_RE = re.compile(r"/(?:create|add|new|edit|update)(?:/\d+)?/?$")
_ISO_DATE_RE = re.compile(r"\b(?:19|20)\d{2}-\d{2}-\d{2}\b")
_EPOCH_ZERO_DATE_RE = re.compile(
    r"^1970-01-01(?:[ T]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?$"
)
_DATE_KEY_RE = re.compile(r"(?:date|time)$", re.IGNORECASE)
_AUDIT_TIME_KEYS = frozenset({"createtime", "updatetime", "deletetime", "deletedtime"})


def _infer_handoff_prefixes(port, s, record_id: str) -> tuple[str, ...]:
    modes = ("update",) if record_id else ("create", "any")
    route_prefixes_fn = getattr(port, "route_prefixes", None)
    obs = getattr(s, "obs", None)
    route = (getattr(obs, "page_route", "") or urlsplit(getattr(obs, "url", "") or "").path or "").strip()

    def _try_route_prefixes() -> tuple[str, ...]:
        if not callable(route_prefixes_fn) or not route:
            return ()
        for mode in modes:
            try:
                found = tuple(route_prefixes_fn(route, mode=mode) or ())
            except (TypeError, ValueError):
                found = ()
            if len(found) == 1:
                return found
        return ()

    def _call_prefix_resolver(fn, reads, *, mode: str, source: str) -> tuple[str, ...]:
        attempts: list[dict] = [{"mode": mode, "record_id": record_id}]
        if source:
            attempts = [
                {"mode": mode, "record_id": record_id, "source": source, "page_route": route},
                {"mode": mode, "record_id": record_id, "source": source},
                {"mode": mode, "record_id": record_id, "page_route": route},
                *attempts,
            ]
        elif route:
            attempts = [
                {"mode": mode, "record_id": record_id, "page_route": route},
                *attempts,
            ]
        for kw in attempts:
            try:
                return tuple(fn(reads, **kw) or ())
            except TypeError:
                continue
            except ValueError:
                return ()
        return ()

    if route and _ACTION_ROUTE_RE.search(route):
        route_found = _try_route_prefixes()
        if route_found:
            return route_found
    recent_fn = getattr(port, "recent_reads", None)
    prefixes_fn = getattr(port, "prefixes", None)
    reads = recent_fn() or () if callable(recent_fn) else ()
    if reads and callable(prefixes_fn):
        source = _obs_read_source(s)
        src_attempts = [source, ""] if source else [""]
        for mode in modes:
            for src in src_attempts:
                found = _call_prefix_resolver(prefixes_fn, reads, mode=mode, source=src)
                if len(found) == 1:
                    return found
    route_found = _try_route_prefixes()
    if route_found:
        return route_found
    handoff_fn = getattr(port, "handoff_prefixes", None)
    if callable(handoff_fn):
        source = _obs_read_source(s)
        src_attempts = [source, ""] if source else [""]
        for mode in modes:
            for src in src_attempts:
                found = _call_prefix_resolver(handoff_fn, reads, mode=mode, source=src)
                if 1 <= len(found) <= 4:
                    return found
    return ()


def _date_value_matches_record(record: dict, iso_value: str, *, volatile_cf, zone=None) -> bool:
    """True when an expected ISO date value is persisted in a non-zero non-audit field of `record`."""
    m = _ISO_DATE_RE.search(iso_value)
    ymd: list[int] | None = None
    if m:
        parts = m.group(0).split("-")
        ymd = [int(parts[0]), int(parts[1]), int(parts[2])]
    for rk, rv in record.items():
        if not isinstance(rk, str) or rk.startswith("_"):
            continue
        rcf = rk.casefold()
        if rcf in volatile_cf or rcf in _AUDIT_TIME_KEYS or rv is None or rv in (0, "0"):
            continue
        if isinstance(rv, str) and _EPOCH_ZERO_DATE_RE.match(rv.strip()):
            continue
        if isinstance(rv, (list, tuple)) and list(rv)[:3] == [1970, 1, 1]:
            continue
        if ymd is not None and isinstance(rv, (list, tuple)) and len(rv) >= 3 and list(rv)[:3] == ymd:
            return True
        if isinstance(rv, (dict, list, tuple)):
            continue
        if same_value(rv, iso_value, zone=zone):
            return True
    return False


def _detect_readback_anomalies(
    record: dict, expected_fields: dict | None, *, volatile_keys=(), zone=None, baseline: dict | None = None
) -> list[str]:
    """Detect mismatched persisted values or epoch-zero date corruption after save."""
    if not isinstance(record, dict):
        return []
    volatile = frozenset(volatile_keys or ())
    volatile_cf = frozenset(k.casefold() for k in volatile)
    expected = expected_fields if isinstance(expected_fields, dict) else {}
    anomalies: list[str] = []
    expected_iso_dates = [
        v for v in expected.values()
        if isinstance(v, str) and _ISO_DATE_RE.search(v)
    ]
    explicit_epoch_zero = any(
        isinstance(v, str) and bool(_EPOCH_ZERO_DATE_RE.match(v.strip()))
        for v in expected.values()
    )
    all_expected_dates_matched = bool(expected_iso_dates) and all(
        _date_value_matches_record(record, dv, volatile_cf=volatile_cf, zone=zone)
        for dv in expected_iso_dates
    )
    if expected_iso_dates and not explicit_epoch_zero:
        for key, val in record.items():
            if not isinstance(key, str) or key.startswith("_"):
                continue
            key_cf = key.casefold()
            if key_cf in volatile_cf or key_cf in _AUDIT_TIME_KEYS:
                continue
            if not _DATE_KEY_RE.search(key) or val is None:
                continue
            if isinstance(baseline, dict) and key in baseline:
                bval = baseline.get(key)
                if (
                    same_value(val, bval, zone=zone)
                    or (isinstance(val, (list, tuple)) and isinstance(bval, (list, tuple)) and list(val) == list(bval))
                    or (val in (0, "0") and bval in (0, "0"))
                ):
                    continue
            is_explicit_epoch = (
                (isinstance(val, (list, tuple)) and len(val) >= 3 and list(val)[:3] == [1970, 1, 1])
                or (isinstance(val, str) and bool(_EPOCH_ZERO_DATE_RE.match(val.strip())))
            )
            is_numeric_zero = (
                (val == 0 and not isinstance(val, bool))
                or (isinstance(val, str) and val.strip() == "0")
            )
            if is_explicit_epoch or (is_numeric_zero and not all_expected_dates_matched):
                anomalies.append(f"{key} 回读为 {val}（预期非空日期）")
    for k, v in expected.items():
        if (not isinstance(k, str) or k.startswith("_") or k in volatile
                or k not in record or is_empty(v)
                or isinstance(v, (dict, list)) or isinstance(record.get(k), (dict, list))):
            continue
        if not same_value(record.get(k), v, zone=zone):
            anomalies.append(f"{k} 预期 {v}，回读为 {record.get(k)}")
    return anomalies


def _call_read_record(port, prefixes, record_id: str, context_params: dict | None = None):
    read_fn = getattr(port, "read_record", None)
    if not callable(read_fn):
        return None
    if isinstance(context_params, dict) and context_params:
        try:
            params = inspect.signature(read_fn).parameters
            if "context_params" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            ):
                return read_fn(prefixes, record_id, context_params=context_params)
        except (TypeError, ValueError):
            pass
    return read_fn(prefixes, record_id)


def _sanitize_refusal_reason(raw) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return ""
    redacted = str(redact_session_handoffs(redact_sensitive_assignments(raw)))
    cleaned = "".join(" " if ch in "\r\n\t" else ch for ch in redacted if ch in "\r\n\t" or ord(ch) >= 32)
    cleaned = " ".join(cleaned.split())
    return cleaned[:200]


def _handoff_expected_fields(turn: dict) -> dict:
    for container_key in ("form_field_outcomes", "field_outcomes"):
        container = turn.get(container_key)
        if isinstance(container, dict) and isinstance(container.get("applied_fields"), dict) and container["applied_fields"]:
            return dict(container["applied_fields"])
    applied = turn.get("applied_fields")
    if isinstance(applied, dict) and applied:
        return dict(applied)
    touched = turn.get("touched")
    out: dict = {}
    if isinstance(touched, (list, tuple)):
        for item in touched:
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                label, val = str(item[0] or "").strip(), item[1]
                if not is_empty(val):
                    out[label or f"field_{len(out) + 1}"] = val
    return out


def _verify_collection_save_readback(port, prefixes: tuple[str, ...], event: dict, expected_fields, *, zone=None) -> tuple[bool, list[str], str]:
    """Read back list rows after a collection `/save` handoff and verify every expected value persisted."""
    read_list_fn = getattr(port, "read_list", None)
    if not callable(read_list_fn):
        return False, [], ""
    try:
        params = inspect.signature(read_list_fn).parameters
        if "context_params" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            rows = read_list_fn(prefixes, context_params=event.get("context"))
        else:
            rows = read_list_fn(prefixes)
    except Exception as exc:  # noqa: BLE001 -- readback failure is recorded and surfaced honestly
        return False, [], type(exc).__name__
    if not isinstance(rows, list):
        return False, [], ""
    expected_pairs: list[tuple[str, object]] = []
    if isinstance(expected_fields, dict):
        for k, v in expected_fields.items():
            if isinstance(v, (dict, list)) or is_empty(v):
                continue
            expected_pairs.append((str(k or ""), v))
    if not expected_pairs:
        return False, [], ""
    matched_changes: list[str] = []
    for k, val in expected_pairs:
        found = False
        for row in rows:
            if isinstance(row, (str, int, float, bool)) and not is_empty(row):
                if same_value(row, val, zone=zone):
                    entry = f"{k}：{row}" if k else str(row)
                    if entry not in matched_changes:
                        matched_changes.append(entry)
                    found = True
                    break
                continue
            if not isinstance(row, dict):
                continue
            for rk, rv in row.items():
                if not isinstance(rk, str) or rk.startswith("_") or isinstance(rv, (dict, list)) or is_empty(rv):
                    continue
                if same_value(rv, val, zone=zone):
                    label = k or rk
                    entry = f"{label}：{rv}"
                    if entry not in matched_changes:
                        matched_changes.append(entry)
                    found = True
                    break
            if found:
                break
        if not found:
            return False, [], ""
    return True, matched_changes[:8], ""


def _summarize_record_field_items(
    record: dict, *, expected_fields=None, volatile_keys=(), zone=None
) -> list[str]:
    if not isinstance(record, dict):
        return []
    volatile = frozenset(volatile_keys or ())
    parts: list[str] = []
    used_keys: set[str] = set()
    if isinstance(expected_fields, dict) and expected_fields:
        unmatched: list = []
        for k, filled_val in expected_fields.items():
            if len(parts) >= 6:
                break
            if (isinstance(k, str) and k in record and k not in volatile and not k.startswith("_")
                    and not isinstance(record.get(k), (dict, list)) and not is_empty(record.get(k))):
                parts.append(f"{k}：{record.get(k)}")
                used_keys.add(k)
            else:
                unmatched.append(filled_val)
        for filled_val in unmatched:
            if len(parts) >= 6:
                break
            if isinstance(filled_val, (bool, dict, list)) or is_empty(filled_val):
                continue
            for rk, rv in record.items():
                if (not isinstance(rk, str) or rk.startswith("_") or rk in volatile
                        or rk == "id" or rk in used_keys or isinstance(rv, (dict, list)) or is_empty(rv)):
                    continue
                if same_value(rv, filled_val, zone=zone):
                    parts.append(f"{rk}：{rv}")
                    used_keys.add(rk)
                    break
    if not parts:
        for k, v in record.items():
            if (not isinstance(k, str) or k.startswith("_") or k in volatile
                    or k == "id" or isinstance(v, (dict, list)) or is_empty(v)):
                continue
            parts.append(f"{k}：{v}")
            if len(parts) >= 4:
                break
    return parts


def _summarize_record_fields(record: dict, *, expected_fields=None, volatile_keys=(), zone=None) -> str:
    return "、".join(
        _summarize_record_field_items(record, expected_fields=expected_fields, volatile_keys=volatile_keys, zone=zone)
    )


def _readback_changes(baseline, record, *, zone=None, volatile_keys=()) -> list:
    """"label：before→after" pairs between the baseline and the same-actor readback."""
    if not isinstance(baseline, dict) or not isinstance(record, dict):
        return []
    volatile = frozenset(volatile_keys or ())
    out = []
    for key, after in record.items():
        if not isinstance(key, str) or key.startswith("_") or key in volatile:
            continue
        before = baseline.get(key)
        if same_value(before, after, zone=zone) or (is_empty(before) and is_empty(after)):
            continue
        out.append(f"{key}：{before}→{after}")
        if len(out) >= 8:
            break
    return out


def _poll_post_handoff_readback(ctx: dict) -> dict | None:
    """Check once whether the user saved a handed-off form and read back under the same actor."""
    port = ctx["port"]
    event_fn = getattr(port, "user_write_event", None)
    if not callable(event_fn):
        return None
    try:
        params = inspect.signature(event_fn).parameters
        if "create" in params:
            event = event_fn(ctx["prefixes"], ctx["record_id"], ctx["mark"], create=ctx["create"])
        else:
            event = event_fn(ctx["prefixes"], ctx["record_id"], ctx["mark"])
    except Exception:
        return None
    if event is None:
        return None
    marked = ctx["marked"]
    ledger = ctx["ledger"]
    step = ctx["step"]
    if event.get("accepted") is False:
        reason = _sanitize_refusal_reason(event.get("error_msg"))
        status = int(event.get("status") or 0)
        app_code = event.get("app_code")
        ledger.append(
            "handoff_wait_result",
            step=step,
            result="rejected",
            method=str(event.get("method") or ""),
            path=str(event.get("path") or "")[:200],
            status=status,
            **({"app_code": app_code} if isinstance(app_code, int) else {}),
            dispatched=False,
            side_effect_possible=False,
        )
        detail = reason or (f"错误码 {app_code}" if isinstance(app_code, int) else f"状态码 {status}")
        return {
            "record_id": str(event.get("record_id") or ctx.get("record_id") or ""),
            "verified": False,
            "rejected": True,
            "changes": [],
            "note": f"已看到你点击「{marked}」，但应用拒绝了这次保存，记录未保存落库，请调整后重试。拒绝原因：{detail}",
            "marked": marked,
        }
    ledger.append(
        "handoff_wait_result",
        step=step,
        result="pressed",
        method=str(event.get("method") or ""),
        path=str(event.get("path") or "")[:200],
        status=int(event.get("status") or 0),
        dispatched=False,
        side_effect_possible=False,
    )
    eff_prefixes = (event["prefix"],) if event.get("prefix") else ctx["prefixes"]
    new_id = str(event.get("record_id") or ctx["record_id"] or "")
    event_leaf = str(event.get("path") or "").split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
    record = None
    readback_error = ""
    if new_id and callable(getattr(port, "read_record", None)):
        try:
            record = _call_read_record(port, eff_prefixes, new_id, event.get("context"))
        except Exception as exc:  # noqa: BLE001 -- readback failure is recorded and surfaced honestly
            readback_error = type(exc).__name__
            ledger.append(
                "handoff_readback_failed",
                step=step,
                error_type=readback_error,
                dispatched=False,
                side_effect_possible=False,
            )
    if not new_id and event_leaf == "save":
        list_verified, list_changes, list_error = _verify_collection_save_readback(
            port, eff_prefixes, event, ctx.get("expected_fields"), zone=ctx.get("zone")
        )
        if list_error and not readback_error:
            readback_error = list_error
            ledger.append(
                "handoff_readback_failed",
                step=step,
                error_type=readback_error,
                dispatched=False,
                side_effect_possible=False,
            )
        if list_verified:
            ledger.append(
                "handoff_post_save_readback",
                step=step,
                record_id="",
                readback_verified=True,
                changes=list_changes[:10],
                dispatched=False,
                side_effect_possible=False,
            )
            return {
                "record_id": "",
                "verified": True,
                "changes": list_changes,
                "note": (
                    f"已看到你点击「{marked}」，应用已接受写入；同一账号列表回读已核对到保存结果："
                    + "、".join(list_changes)
                    + "。"
                ),
                "marked": marked,
            }
    volatile_keys = ctx.get("volatile_keys") or ()
    changes = (
        _readback_changes(ctx.get("baseline"), record, zone=ctx.get("zone"), volatile_keys=volatile_keys)
        if record is not None
        else []
    )
    anomalies = (
        _detect_readback_anomalies(
            record,
            ctx.get("expected_fields"),
            volatile_keys=volatile_keys,
            zone=ctx.get("zone"),
            baseline=ctx.get("baseline"),
        )
        if record is not None
        else []
    )
    verified = isinstance(record, dict) and bool(new_id) and not anomalies
    summary_items: list[str] = []
    if verified and new_id and isinstance(record, dict) and not changes:
        summary_items = _summarize_record_field_items(
            record,
            expected_fields=ctx.get("expected_fields"),
            volatile_keys=volatile_keys,
            zone=ctx.get("zone"),
        )
        if summary_items and not bool(str(ctx.get("record_id") or "").strip()) and (
            ctx.get("create") or not ctx.get("baseline")
        ):
            changes = summary_items
    ledger.append(
        "handoff_post_save_readback",
        step=step,
        record_id=new_id,
        readback_verified=verified,
        changes=changes[:10],
        **({"anomalies": anomalies[:6]} if anomalies else {}),
        **({"error_type": readback_error} if readback_error else {}),
        dispatched=False,
        side_effect_possible=False,
    )
    if anomalies:
        detail = "；".join(anomalies[:4])
        note = (
            f"已看到你点击「{marked}」，应用返回保存成功（编号 {new_id}），"
            f"但同一账号回读发现落库值异常：{detail}，与预期填写不一致，请到应用里核对修正。"
        )
    elif not verified:
        note = (
            f"已看到你点击「{marked}」，应用已接受写入；但写后同账号回读记录未成功，请到应用里核对结果。"
        )
    elif changes:
        note = (
            f"已看到你点击「{marked}」，应用已接受写入；同一账号回读核对到变化："
            + "、".join(changes)
            + f"（记录编号 {new_id}）。"
        )
    elif summary_items and new_id:
        note = (
            f"已看到你点击「{marked}」，应用已接受写入；同一账号回读确认记录（编号 {new_id}）："
            + "、".join(summary_items)
            + "。"
        )
    elif new_id:
        note = f"已看到你点击「{marked}」，应用已接受写入，同一账号回读到记录（编号 {new_id}）。"
    else:
        note = f"已看到你点击「{marked}」，应用已接受写入；同一账号回读完成。"
    return {
        "record_id": new_id,
        "verified": verified,
        "changes": changes,
        "note": note,
        "marked": marked,
    }

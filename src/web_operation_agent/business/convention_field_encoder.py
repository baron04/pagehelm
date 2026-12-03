"""Application-neutral default field encoder for convention and declarative writes."""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import math
from typing import Any
from zoneinfo import ZoneInfo

from .convention_write_specs import ConventionFieldSpec, ConventionUpdateSpec
from .errors import BusinessToolReferenceError, BusinessToolRequestError

DEFAULT_SELF_ACTOR_ALIASES: frozenset[str] = frozenset({
    "self",
    "me",
    "current user",
    "myself",
    "我自己",
    "本人",
    "当前用户",
    "当前登录用户",
    "当前账号",
})


def _format_scaled(raw_value: Any, scale: int, unit: str) -> str:
    if raw_value is None or raw_value == "":
        return ""
    try:
        dec = (Decimal(str(raw_value)) / Decimal(scale)).normalize()
        text = format(dec, "f")
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        return f"{text}{unit}" if unit else text
    except (InvalidOperation, ValueError):
        return str(raw_value)


def _parse_datetime(raw_value: Any, *, date_kind: str, zone: ZoneInfo) -> tuple[Any, str]:
    if date_kind == "epoch_ms":
        if isinstance(raw_value, int) and not isinstance(raw_value, bool):
            dt = datetime.fromtimestamp(raw_value / 1000.0, tz=zone)
            return raw_value, dt.strftime("%Y-%m-%d %H:%M:%S")
        text = str(raw_value or "").strip()
        if not text:
            raise BusinessToolRequestError("timestamp value must be non-empty")
        dt = _parse_iso_or_local(text, zone)
        ms = int(dt.timestamp() * 1000)
        return ms, dt.strftime("%Y-%m-%d %H:%M:%S")
    text = str(raw_value or "").strip()
    if not text:
        raise BusinessToolRequestError("date value must be non-empty")
    dt = _parse_iso_or_local(text, zone)
    if date_kind == "date":
        formatted = dt.strftime("%Y-%m-%d")
        return formatted, formatted
    formatted = dt.strftime("%Y-%m-%d %H:%M:%S")
    return formatted, formatted


def _parse_iso_or_local(text: str, zone: ZoneInfo) -> datetime:
    cleaned = text.replace("Z", "+00:00") if text.endswith("Z") else text
    for candidate in (cleaned, cleaned.replace(" ", "T")):
        try:
            dt = datetime.fromisoformat(candidate)
            if dt.tzinfo is None:
                return dt.replace(tzinfo=zone)
            return dt.astimezone(zone)
        except ValueError:
            continue
    raise BusinessToolRequestError(f"invalid {text!r} date/time format; expected ISO YYYY-MM-DD[ HH:MM:SS]")


class DefaultConventionFieldEncoder:
    """Encode flat convention fields (enum, reference, self-actor, unit_scale, date_kind, scalars)."""

    def __init__(
        self,
        *,
        enum_resolver: Callable[[str], Mapping[Any, str] | Sequence[tuple[Any, str]]] | None = None,
        reference_resolver: Callable[[str, Any], tuple[Any, str, dict | None]] | None = None,
        current_actor_resolver: Callable[[], tuple[Any, str]] | None = None,
        self_actor_aliases: frozenset[str] = DEFAULT_SELF_ACTOR_ALIASES,
        time_zone: str = "UTC",
    ) -> None:
        self._enum_resolver = enum_resolver
        self._reference_resolver = reference_resolver
        self._current_actor_resolver = current_actor_resolver
        self._self_aliases = frozenset(a.casefold() for a in self_actor_aliases)
        self._zone = ZoneInfo(time_zone)

    def _enum_pairs(self, enum_type: str, static_choices: Sequence[tuple[Any, str]]) -> list[tuple[Any, str]]:
        if enum_type and self._enum_resolver is not None:
            resolved = self._enum_resolver(enum_type)
            if isinstance(resolved, Mapping):
                return list(resolved.items())
            if resolved:
                return list(resolved)
        return list(static_choices)

    def encode(
        self,
        spec: ConventionUpdateSpec,
        field: ConventionFieldSpec,
        raw_value: Any,
        current_record: Mapping[str, Any],
        *,
        static_choices: Sequence[tuple[Any, str]] = (),
        custom_normalizer: Callable[[Any], Any] | None = None,
    ) -> tuple[Any, str, str, dict | None]:
        del spec
        old_raw = current_record.get(field.name)
        old_display = "" if old_raw is None else str(old_raw)

        # 1. Enum / dictionary bidirectional mapping
        if field.enum_type or static_choices:
            pairs = self._enum_pairs(field.enum_type, static_choices)
            if pairs:
                code_to_label = {str(code): str(label) for code, label in pairs}
                if old_raw is not None and str(old_raw) in code_to_label:
                    old_display = code_to_label[str(old_raw)]
                wanted = str(raw_value).strip()
                matched_pair = None
                for code, label in pairs:
                    if str(code) == wanted or str(label).casefold() == wanted.casefold():
                        matched_pair = (code, str(label))
                        break
                if matched_pair is None:
                    allowed = ", ".join(f"{label}({code})" for code, label in pairs[:12])
                    raise BusinessToolRequestError(
                        f"{field.name} value {raw_value!r} is not an allowed option ({allowed})"
                    )
                val: Any = matched_pair[0]
                if custom_normalizer is not None:
                    val = custom_normalizer(val)
                return val, old_display, matched_pair[1], None

        # 2. Foreign-key reference & optional self-actor binding
        if field.reference_entity:
            text_val = str(raw_value).strip() if isinstance(raw_value, str) else ""
            if field.allow_self_actor and text_val and text_val.casefold() in self._self_aliases:
                if self._current_actor_resolver is None:
                    raise BusinessToolRequestError(f"{field.name} cannot resolve current actor")
                actor_id, actor_label = self._current_actor_resolver()
                if actor_id in (None, ""):
                    raise BusinessToolRequestError(f"{field.name} cannot resolve current actor")
                val = actor_id
                if custom_normalizer is not None:
                    val = custom_normalizer(val)
                return val, old_display, actor_label or str(val), {
                    "field": field.name,
                    "entity": field.reference_entity,
                    "record_id": str(val),
                    "self_actor": True,
                }
            if self._reference_resolver is not None:
                ref_id, ref_label, binding = self._reference_resolver(field.reference_entity, raw_value)
                val = ref_id
                if custom_normalizer is not None:
                    val = custom_normalizer(val)
                return val, old_display, ref_label or str(val), binding

        # 3. Date / timestamp normalization
        if field.date_kind:
            if old_raw is not None and field.date_kind == "epoch_ms" and isinstance(old_raw, int) and not isinstance(old_raw, bool):
                old_display = datetime.fromtimestamp(old_raw / 1000.0, tz=self._zone).strftime("%Y-%m-%d %H:%M:%S")
            val, new_display = _parse_datetime(raw_value, date_kind=field.date_kind, zone=self._zone)
            if custom_normalizer is not None:
                val = custom_normalizer(val)
            return val, old_display, new_display, None

        # 4. Scaled numeric / monetary unit conversion (Decimal-exact)
        if field.unit_scale > 1:
            old_display = _format_scaled(old_raw, field.unit_scale, field.display_unit)
            if isinstance(raw_value, bool):
                raise BusinessToolRequestError(f"{field.name} must be a numeric value")
            cleaned = str(raw_value).strip()
            if field.display_unit and cleaned.endswith(field.display_unit):
                cleaned = cleaned[:-len(field.display_unit)].strip()
            try:
                human_dec = Decimal(cleaned)
            except (InvalidOperation, ValueError) as exc:
                raise BusinessToolRequestError(f"{field.name} must be a valid decimal number") from exc
            if not human_dec.is_finite():
                raise BusinessToolRequestError(f"{field.name} must be a finite number")
            scaled_dec = human_dec * Decimal(field.unit_scale)
            val = int(scaled_dec.to_integral_value()) if field.kind == "integer" else float(scaled_dec)
            if (field.minimum is not None and val < field.minimum) or (field.maximum is not None and val > field.maximum):
                raise BusinessToolRequestError(f"{field.name} is outside allowed bounds")
            if custom_normalizer is not None:
                val = custom_normalizer(val)
            return val, old_display, _format_scaled(val, field.unit_scale, field.display_unit), None

        # 5. Plain scalar validation
        if field.kind == "string":
            if not isinstance(raw_value, str) or not raw_value.strip():
                raise BusinessToolRequestError(f"{field.name} must be a non-empty string")
            val = raw_value.strip()
            if field.min_length is not None and len(val) < field.min_length:
                raise BusinessToolRequestError(f"{field.name} is shorter than min length {field.min_length}")
            if field.max_length is not None and len(val) > field.max_length:
                raise BusinessToolRequestError(f"{field.name} exceeds max length {field.max_length}")
        elif field.kind == "integer":
            if isinstance(raw_value, bool) or not isinstance(raw_value, int):
                raise BusinessToolRequestError(f"{field.name} must be an integer")
            val = raw_value
            if (field.minimum is not None and val < field.minimum) or (field.maximum is not None and val > field.maximum):
                raise BusinessToolRequestError(f"{field.name} is outside allowed bounds")
        elif field.kind == "number":
            if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)) or not math.isfinite(float(raw_value)):
                raise BusinessToolRequestError(f"{field.name} must be a finite number")
            val = raw_value
            if (field.minimum is not None and val < field.minimum) or (field.maximum is not None and val > field.maximum):
                raise BusinessToolRequestError(f"{field.name} is outside allowed bounds")
        elif field.kind == "boolean":
            if not isinstance(raw_value, bool):
                raise BusinessToolRequestError(f"{field.name} must be a boolean")
            val = raw_value
        else:
            val = raw_value
        if custom_normalizer is not None:
            val = custom_normalizer(val)
        return val, old_display, str(val), None


__all__ = ["DEFAULT_SELF_ACTOR_ALIASES", "DefaultConventionFieldEncoder"]

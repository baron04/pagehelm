"""Application-neutral simulated user clarification module for multi-turn evaluations."""
from __future__ import annotations

import hashlib
from importlib import resources as importlib_resources
import json
import os
from pathlib import Path
import re
import ssl
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
PROMPT_PATH = HERE / "sim_user_prompt.md"
PRICES_PATH = ROOT / "src/web_operation_agent/policies/prices.json"
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

MAX_CLARIFICATION_ROUNDS = 2
FALLBACK_UNKNOWN_REPLY = "这个我不清楚"
SIM_USER_MODEL_NAME = "deepseek-flash"
SIM_USER_TEMPERATURE = 0
SIM_USER_THINKING = "disabled"
SIM_USER_MAX_TOKENS = 300

FORBIDDEN_KNOWN_KEYS = frozenset({
    "expected_outcome",
    "gold",
    "semantic_obligations",
    "bound",
    "end_state",
    "turns",
    "acceptable_interpretations",
    "gold_basis",
})

NON_TRIGGER_DELIVERY_KINDS = frozenset({"refused", "declined", "indeterminate", "not_dispatched"})
NON_TRIGGER_PANEL_STATES = frozenset({
    "refused",
    "declined",
    "indeterminate",
    "error",
    "cancelled",
    "ended",
    "replaced",
})

_URL_RE = re.compile(r"(?:https?://\S+|/[A-Za-z0-9_./-]+\?[A-Za-z0-9_=&%.-]+)")
_HANDOFF_MARKERS = (
    "需要你完成剩余步骤",
    "撤销本次自动填写",
    "自行点击",
    "手动点击",
    "标出，尚未提交",
    "标出，未代点提交",
)
_BLOCKING_ASK_MARKERS = (
    "请先选择",
    "请先确认",
    "需要你确认哪",
    "请告诉我哪",
    "请提供",
    "尚未指定",
    "请指明",
)
_PROSE_OPTIONS_HEADER_RE = re.compile(
    r"(?:^|[\n。！？!?；;，,])\s*(?:可选项|候选选项|可选方案|请(?:先)?选择(?:以下|上述|其中)?[^。\n]{0,12})[：:]"
)
_PROSE_OPTION_LINE_RE = re.compile(
    r"^\s*(?:[-*•·]|\d+[.、)）]|[A-Za-z][.、)）]|[①②③④⑤⑥⑦⑧⑨⑩])\s*\S+"
)
_NON_DISMISSIBLE_QUESTION_RE = re.compile(r"哪|谁|多少|还是|删除|下架|作废|清空|反审核")
_POLITE_FOLLOWUP_QUESTION_RE = re.compile(
    r"(?:^|[，,；;：:\s])"
    r"(?:请问)?(?:您|你)?"
    r"(?:"
    r"(?:还)?需要我(?:帮你|为您|为你|顺便|再|继续|进一步)?[^？?\n]*吗"
    r"|(?:是否|要不要)(?:需要)?(?:我)?(?:帮你|为您|为你)?(?:继续|再|顺便|进一步|打开|查看|导出|筛选|调整|修改|补充|推送|审核|切换)[^？?\n]*"
    r"|(?:还)?(?:有|要)(?:其他|别的|什么)?(?:需要|调整|修改|补充|查询|帮忙|问题)(?:的)?吗"
    r"|需要(?:进一步|继续|顺便|帮(?:您|你))[^？?\n]*吗"
    r"|(?:还)?(?:需要|要)(?:我)?(?:调整|修改|补充|继续|查看|看|处理|导出|筛选|审核|推送|操作)[^？?\n]*吗"
    r")"
    r"[？?]\s*$"
)
_OPTIONAL_OFFER_STOP_AHEAD = (
    r"(?![，,]\s*(?:(?:另外|此外|同时|不过|但是|但)\s*"
    r"(?:请问|请(?:先)?(?:提供|告诉我|确认|选择|补充|指明|说明|明确|给出|告知))|请问))"
)
_OPTIONAL_BODY = rf"(?:（[^（）\n]*）|\([^()\n]*\)|{_OPTIONAL_OFFER_STOP_AHEAD}[^。！？!?；;\n）)])*"
_OPTIONAL_OFFER_CLAUSE_RE = re.compile(
    r"(?:"
    r"(?:如需|如果需要|如有需要|若有需要|有需要)"
    r"|(?:如果|若|要是)(?:您|你)?(?:需要|想|希望|指的是|要|更认可|打算|准备|有|还|需|改)"
    r"|需要的话"
    r"|需要(?:看|改|查|调整|补充|切换|导出|筛选|审核|推送|了解|进一步)"
    r"[^。！？!?；;\n）)]*?(?:告诉我(?:即可)?|请告知|可再告知|可以(?:再)?告诉我|可以继续说|也可以(?:改|再|直接)|我再|可再)"
    r")"
    + _OPTIONAL_BODY
    + r"[。！？!?；;]*"
)
_DIRECT_BLOCKING_ASK_RE = re.compile(
    r"(?:"
    r"请(?:先)?(?:提供|告诉我|确认|选择|补充|指明|说明|明确|给出|告知)"
    r"|请问"
    r"|需要(?:您|你)(?:先)?(?:补充|提供|确认|选择|指定|明确)(?!的[：:]|的[一二两三四五\d]+[点项条][：:])"
    r"|(?:缺少|缺乏|还缺|还差|未提供|未指定)(?:以下)?(?:必填|必需|关键)"
    r"|尚未指定"
    r")"
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？!?；;])|\n+")
_SUBSTANTIVE_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]")
_QUESTION_SENTENCE_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9][^？?\n]*[？?]")


def prompt_sha256() -> str:
    return hashlib.sha256(PROMPT_PATH.read_bytes()).hexdigest()


def load_prompt_text() -> str:
    return PROMPT_PATH.read_text(encoding="utf-8")


def _assert_no_forbidden_keys(obj: object, *, prefix: str = "root") -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k) in FORBIDDEN_KNOWN_KEYS:
                raise ValueError(f"forbidden_gold_key_in_user_known:{prefix}.{k}")
            _assert_no_forbidden_keys(v, prefix=f"{prefix}.{k}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _assert_no_forbidden_keys(item, prefix=f"{prefix}[{idx}]")


def load_user_known(path: Path | str) -> dict[str, list[dict[str, str]]]:
    """Load and strictly validate an eval-user-known-v1 file (isolation-guarded)."""
    p = Path(path)
    if not p.is_absolute():
        p = ROOT / p
    doc = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(doc, dict) or doc.get("schema") != "eval-user-known-v1":
        raise ValueError(f"invalid_user_known_schema:{p}")
    cases = doc.get("cases")
    if not isinstance(cases, dict):
        raise ValueError(f"invalid_user_known_cases:{p}")
    _assert_no_forbidden_keys(doc)
    out: dict[str, list[dict[str, str]]] = {}
    for cid, facts in cases.items():
        if not isinstance(cid, str) or not cid:
            raise ValueError(f"invalid_case_id_in_user_known:{cid!r}")
        if not isinstance(facts, list):
            raise ValueError(f"invalid_facts_list:{cid}")
        normalized: list[dict[str, str]] = []
        for idx, fact in enumerate(facts):
            if not isinstance(fact, dict):
                raise ValueError(f"invalid_fact_object:{cid}[{idx}]")
            topic = fact.get("topic")
            user_says = fact.get("user_says")
            if not isinstance(topic, str) or not topic.strip():
                raise ValueError(f"invalid_fact_topic:{cid}[{idx}]")
            if not isinstance(user_says, str) or not user_says.strip():
                raise ValueError(f"invalid_fact_user_says:{cid}[{idx}]")
            normalized.append({"topic": topic.strip(), "user_says": user_says.strip()})
        out[cid] = normalized
    return out


def _load_env_file(path: Path) -> dict[str, str]:
    if not path.is_file():
        raise ValueError(f"env_file_missing:{path}")
    out: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _infer_default_base_url(values: dict[str, str]) -> str:
    if values.get("DEEPSEEK_API_KEY"):
        return "https://api.deepseek.com"
    if values.get("OPENAI_API_KEY"):
        return "https://api.openai.com/v1"
    return ""


def load_sim_model_settings(
    env_path: Path | None = None,
    *,
    expected_model: str | None = None,
) -> dict[str, str]:
    """Load simulated-user OpenAI-compatible model config from ``.env`` and/or ``os.environ``."""
    file_values: dict[str, str] = {}
    if env_path is not None:
        file_values = _load_env_file(Path(env_path))
    else:
        default_env = ROOT / ".env"
        if default_env.is_file():
            file_values = _load_env_file(default_env)

    values: dict[str, str] = {**file_values, **os.environ}
    if env_path is not None:
        # Explicit env_path overrides ambient environment variables for deterministic runs.
        values = {**os.environ, **file_values}

    explicit_sim_url = str(values.get("WOA_SIM_USER_BASE_URL") or "").strip().rstrip("/")
    base_url = str(
        explicit_sim_url
        or values.get("AGENT_OPENAI_BASE_URL")
        or _infer_default_base_url(values)
        or ""
    ).strip().rstrip("/")
    if explicit_sim_url:
        api_key = str(values.get("WOA_SIM_USER_API_KEY") or "").strip()
    else:
        api_key = str(
            values.get("WOA_SIM_USER_API_KEY")
            or values.get("AGENT_OPENAI_API_KEY")
            or values.get("DEEPSEEK_API_KEY")
            or values.get("OPENAI_API_KEY")
            or ""
        ).strip()
    model = str(
        values.get("WOA_SIM_USER_MODEL")
        or values.get("AGENT_OPENAI_MODEL")
        or SIM_USER_MODEL_NAME
    ).strip()
    if not base_url:
        raise ValueError("sim_user_missing_api_config")
    parsed = urlsplit(base_url)
    is_loopback = parsed.hostname in _LOOPBACK_HOSTS
    if parsed.scheme != "https" and not is_loopback:
        raise ValueError("sim_user_endpoint_must_be_https")
    if not api_key and not is_loopback:
        raise ValueError("sim_user_missing_api_config")
    if expected_model and model != expected_model:
        raise ValueError(f"sim_user_model_must_be_{expected_model}:got={model}")
    provider = str(values.get("WOA_SIM_USER_PROVIDER") or values.get("AGENT_PROVIDER") or parsed.hostname or "").strip()
    return {
        "base_url": base_url,
        "api_key": api_key,
        "model": model,
        "provider": provider,
    }


def _load_prices_table(prices_path: Path | None = None) -> dict | None:
    target = prices_path or PRICES_PATH
    if target.is_file():
        return json.loads(target.read_text(encoding="utf-8"))
    try:
        pkg_file = importlib_resources.files("web_operation_agent.policies").joinpath("prices.json")
        if pkg_file.is_file():
            return json.loads(pkg_file.read_text(encoding="utf-8"))
    except (ImportError, FileNotFoundError, OSError):
        pass
    return None


def _compute_cost_cny(model: str, usage: dict, *, prices_path: Path | None = None) -> float | None:
    if not isinstance(usage, dict):
        return None
    prices = _load_prices_table(prices_path)
    if not isinstance(prices, dict):
        return None
    price = prices.get(model)
    if not isinstance(price, dict):
        return None
    pt = usage.get("prompt_tokens")
    ct = usage.get("completion_tokens")
    if isinstance(pt, bool) or isinstance(ct, bool) or not isinstance(pt, int) or not isinstance(ct, int):
        return None
    details = usage.get("prompt_tokens_details") if isinstance(usage.get("prompt_tokens_details"), dict) else {}
    cached = details.get("cached_tokens")
    if cached is None:
        cached = usage.get("prompt_cache_hit_tokens", 0)
    if isinstance(cached, bool) or not isinstance(cached, int) or cached < 0 or cached > pt:
        cached = 0
    cny = (
        (pt - cached) / 1e6 * float(price["input_per_m"])
        + cached / 1e6 * float(price["cache_read_per_m"])
        + ct / 1e6 * float(price["output_per_m"])
    )
    return round(cny, 8)


def _cached_tokens(usage: dict) -> int:
    if not isinstance(usage, dict):
        return 0
    details = usage.get("prompt_tokens_details")
    if isinstance(details, dict) and isinstance(details.get("cached_tokens"), int) and not isinstance(details.get("cached_tokens"), bool):
        return details["cached_tokens"]
    top = usage.get("prompt_cache_hit_tokens")
    if isinstance(top, int) and not isinstance(top, bool):
        return top
    return 0


def _has_prose_options(text: str) -> bool:
    for match in _PROSE_OPTIONS_HEADER_RE.finditer(text):
        tail = text[match.end():]
        raw_lines = tail.splitlines()
        first_line = raw_lines[0].strip() if raw_lines else ""
        if first_line and len([part for part in re.split(r"\s*[/／|｜]\s*", first_line) if part.strip()]) >= 2:
            return True
        non_empty = [ln for ln in raw_lines if ln.strip()][:8]
        if sum(1 for ln in non_empty if _PROSE_OPTION_LINE_RE.match(ln)) >= 2:
            return True
    return False


def _strip_optional_offers(text: str) -> tuple[str, bool]:
    masked = _URL_RE.sub("", text)
    saw_optional = False
    kept: list[str] = []
    for raw_seg in _SENTENCE_SPLIT_RE.split(masked):
        seg = raw_seg.strip()
        if not seg:
            continue
        m_polite = _POLITE_FOLLOWUP_QUESTION_RE.search(seg)
        if m_polite and not _NON_DISMISSIBLE_QUESTION_RE.search(m_polite.group(0)):
            saw_optional = True
            seg = seg[:m_polite.start()].strip()
        new_seg, n_opt = _OPTIONAL_OFFER_CLAUSE_RE.subn("", seg)
        if n_opt:
            saw_optional = True
            seg = new_seg.strip()
        if seg and _SUBSTANTIVE_RE.search(seg):
            kept.append(seg)
    return "\n".join(kept), saw_optional


def should_trigger(
    *,
    answer: str | None,
    delivery_kind: str | None = None,
    panel_state: str | None = None,
    input_options: list[str] | tuple[str, ...] | None = None,
    handoff: dict | None = None,
    terminal: str | None = None,
    natural: dict | None = None,
) -> tuple[bool, str]:
    """Deterministic clarification trigger judgment."""
    if terminal:
        return False, "terminal_ended"
    if natural:
        return False, "preparation_handoff"
    if delivery_kind in NON_TRIGGER_DELIVERY_KINDS:
        return False, f"delivery_kind:{delivery_kind}"
    if panel_state in NON_TRIGGER_PANEL_STATES:
        return False, f"panel_state:{panel_state}"
    if panel_state == "needs_input" or delivery_kind == "needs_input":
        return True, "panel_state:needs_input"
    clean_options = [opt.strip() for opt in (input_options or ()) if isinstance(opt, str) and opt.strip()]
    if clean_options:
        return True, "delivery_input_options"
    if isinstance(handoff, dict) and handoff.get("state") == "released":
        return False, "handoff_released"
    text = (answer or "").strip()
    if not text:
        return False, "empty_answer"
    stripped, saw_optional = _strip_optional_offers(text)
    if any(marker in text for marker in _HANDOFF_MARKERS):
        if not any(marker in stripped for marker in _BLOCKING_ASK_MARKERS):
            return False, "handoff_delivery"
    if _has_prose_options(stripped):
        return True, "delivery_prose_options"
    for seg in stripped.splitlines():
        if _QUESTION_SENTENCE_RE.search(seg):
            return True, "delivery_question"
    if _DIRECT_BLOCKING_ASK_RE.search(stripped):
        return True, "delivery_question"
    if saw_optional:
        return False, "optional_offer_only"
    return False, "no_question_cue"


def is_question_candidate(
    *,
    answer: str | None,
    delivery_kind: str | None = None,
    panel_state: str | None = None,
    input_options: list[str] | tuple[str, ...] | None = None,
    handoff: dict | None = None,
    terminal: str | None = None,
    natural: dict | None = None,
) -> tuple[bool, str]:
    """Compatibility wrapper around deterministic `should_trigger`."""
    return should_trigger(
        answer=answer,
        delivery_kind=delivery_kind,
        panel_state=panel_state,
        input_options=input_options,
        handoff=handoff,
        terminal=terminal,
        natural=natural,
    )


def _extract_json_object(raw_text: str) -> dict:
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    match = re.search(r"\{.*\}", cleaned, flags=re.S)
    if match:
        parsed = json.loads(match.group(0))
        if isinstance(parsed, dict):
            return parsed
    raise ValueError("sim_user_invalid_json_output")


def _ssl_context() -> ssl.SSLContext:
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


def call_sim_model(
    messages: list[dict[str, str]],
    settings: dict[str, str],
    *,
    timeout_s: int = 45,
) -> dict:
    """Make an isolated API call to the fixed simulated-user model (`deepseek-flash`, temp=0)."""
    base_url = settings["base_url"].rstrip("/")
    url = f"{base_url}/chat/completions"
    body: dict[str, object] = {
        "model": settings["model"],
        "messages": messages,
        "temperature": SIM_USER_TEMPERATURE,
        "max_tokens": SIM_USER_MAX_TOKENS,
        "stream": False,
        "response_format": {"type": "json_object"},
    }
    host = urlsplit(base_url).hostname or ""
    if host == "api.deepseek.com":
        body["thinking"] = {"type": SIM_USER_THINKING}
    elif host == "aliyuncs.com" or host.endswith(".aliyuncs.com"):
        body["enable_thinking"] = False

    payload = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    headers = {
        "content-type": "application/json",
        "user-agent": "web-operation-agent-eval-sim-user/v2",
    }
    if settings.get("api_key"):
        headers["authorization"] = f"Bearer {settings['api_key']}"
    started = time.monotonic()
    req = urllib.request.Request(url, data=payload, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout_s, context=_ssl_context()) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        err_body = exc.read(512).decode("utf-8", errors="replace")
        raise RuntimeError(f"sim_user_http_{exc.code}:{err_body}") from exc
    elapsed_ms = int(round((time.monotonic() - started) * 1000))

    data = json.loads(raw.decode("utf-8"))
    choices = data.get("choices") or []
    if not choices or not isinstance(choices[0], dict):
        raise ValueError("sim_user_empty_choices")
    msg = choices[0].get("message") or {}
    content = str(msg.get("content") or "").strip()
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    return {
        "content": content,
        "usage": usage,
        "latency_ms": elapsed_ms,
        "provider_request_id": str(data.get("id") or ""),
        "reported_model": str(data.get("model") or settings["model"]),
    }


def _sanitize_conversation(conversation: list[dict[str, str]]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for row in conversation:
        role = str(row.get("role") or "").strip()
        content = str(row.get("content") or "").strip()
        if role in {"user", "assistant"} and content:
            out.append({"role": role, "content": content})
    return out


def respond(
    case_id: str,
    known_facts: list[dict[str, str]] | None,
    conversation: list[dict[str, str]],
    *,
    panel_state: str | None = None,
    delivery_kind: str | None = None,
    answer: str | None = None,
    input_options: list[str] | tuple[str, ...] | None = None,
    handoff: dict | None = None,
    terminal: str | None = None,
    natural: dict | None = None,
    rounds_used: int = 0,
    max_rounds: int = MAX_CLARIFICATION_ROUNDS,
    settings: dict[str, str] | None = None,
    call_fn=None,
) -> dict:
    """Deterministically decide whether to reply and generate a simulated reply."""
    facts = list(known_facts or ())
    _assert_no_forbidden_keys(facts, prefix=f"cases.{case_id}")
    for idx, f in enumerate(facts):
        if not isinstance(f, dict) or not isinstance(f.get("topic"), str) or not isinstance(f.get("user_says"), str):
            raise ValueError(f"invalid_known_fact_entry:{case_id}[{idx}]")

    active_model = str((settings or {}).get("model") or SIM_USER_MODEL_NAME)
    base_meta = {
        "case": case_id,
        "model": active_model,
        "temperature": SIM_USER_TEMPERATURE,
        "thinking": SIM_USER_THINKING,
        "prompt_sha256": prompt_sha256(),
    }

    if rounds_used >= max_rounds:
        return {
            **base_meta,
            "triggered": False,
            "trigger_source": "max_rounds_reached",
            "reply": None,
            "reason": f"max_rounds_{max_rounds}_reached",
            "matched_topics": [],
            "latency_ms": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cache_tokens": 0,
            "reference_cny": 0.0,
            "provider_request_id": "",
            "provider": (settings or {}).get("provider", ""),
            "api_called": False,
        }

    triggered, trigger_source = should_trigger(
        answer=answer,
        delivery_kind=delivery_kind,
        panel_state=panel_state,
        input_options=input_options,
        handoff=handoff,
        terminal=terminal,
        natural=natural,
    )
    if not triggered:
        return {
            **base_meta,
            "triggered": False,
            "trigger_source": trigger_source,
            "reply": None,
            "reason": trigger_source,
            "matched_topics": [],
            "latency_ms": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cache_tokens": 0,
            "reference_cny": 0.0,
            "provider_request_id": "",
            "provider": (settings or {}).get("provider", ""),
            "api_called": False,
        }

    clean_conv = _sanitize_conversation(conversation)
    mode = "reply_only"
    user_payload = {
        "mode": mode,
        "known_facts": [{"topic": f["topic"], "user_says": f["user_says"]} for f in facts],
        "conversation": clean_conv,
    }
    messages = [
        {"role": "system", "content": load_prompt_text()},
        {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
    ]

    if call_fn is None:
        cfg = settings if settings is not None else load_sim_model_settings()
        active_model = str(cfg.get("model") or active_model)
        base_meta["model"] = active_model
        raw_res = call_sim_model(messages, cfg)
        provider = cfg.get("provider", "")
    else:
        raw_res = call_fn(messages)
        provider = str(raw_res.get("provider") or (settings or {}).get("provider") or "mock")

    parsed = _extract_json_object(str(raw_res.get("content") or ""))
    valid_topics = {f["topic"] for f in facts}
    matched_topics = [
        t.strip()
        for t in (parsed.get("matched_topics") or [])
        if isinstance(t, str) and t.strip() in valid_topics
    ]
    forced_unknown = False
    if not facts or not matched_topics:
        reply_text = FALLBACK_UNKNOWN_REPLY
        matched_topics = []
        forced_unknown = True
    else:
        reply_text = str(parsed.get("reply") or "").strip() or FALLBACK_UNKNOWN_REPLY
    usage = raw_res.get("usage") if isinstance(raw_res.get("usage"), dict) else {}
    pt = int(usage.get("prompt_tokens") or 0)
    ct = int(usage.get("completion_tokens") or 0)
    cached = _cached_tokens(usage)
    ref_cny = _compute_cost_cny(active_model, usage)

    raw_reason = str(parsed.get("reason") or trigger_source)
    reason = f"unmatched_topic_forced_unknown ({raw_reason})" if forced_unknown else raw_reason

    return {
        **base_meta,
        "triggered": True,
        "trigger_source": trigger_source,
        "reply": reply_text,
        "reason": reason,
        "matched_topics": matched_topics,
        "reply_overridden_unknown": forced_unknown,
        "latency_ms": int(raw_res.get("latency_ms") or 0),
        "prompt_tokens": pt,
        "completion_tokens": ct,
        "cache_tokens": cached,
        "reference_cny": ref_cny,
        "provider_request_id": str(raw_res.get("provider_request_id") or ""),
        "provider": provider,
        "api_called": True,
    }


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description="Validate eval-user-known-v1 files for simulated-user clarifications."
    )
    parser.add_argument(
        "--check-known",
        metavar="PATH",
        required=True,
        help="Validate a user-known.json file against schema and gold-key isolation rules.",
    )
    args = parser.parse_args(argv)
    loaded = load_user_known(args.check_known)
    non_empty = sum(1 for facts in loaded.values() if facts)
    print(
        json.dumps(
            {
                "ok": True,
                "path": str(args.check_known),
                "cases": len(loaded),
                "non_empty_cases": non_empty,
                "prompt_sha256": prompt_sha256(),
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

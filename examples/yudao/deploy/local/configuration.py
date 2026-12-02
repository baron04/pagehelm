"""Local-only deployment settings, shared by its launcher and HTTP front."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[4]
HERE = Path(__file__).resolve().parent
CACHE = ROOT / ".q0-cache/yudao"
STATE_ROOT = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "web-operation-agent/yudao"
PORTS = (48163, 48164, 48165, 48166)  # Same inside both assistant containers.
POLICIES = ROOT / "examples/yudao/deploy/cloud/native-policy"
RUNTIME = ROOT / "src/web_operation_agent/web_runtime/assistant.js"
RELEASE = "v2026.09"


class LocalError(RuntimeError):
    pass


DEFAULT_PORT_BASE = 40000
VALID_RESOURCE_MODES = ("auto", "cgroup")


@dataclass(frozen=True)
class Configuration:
    number: int = 1
    test_clock: str | None = None
    test_clock_library: str | None = None
    port_override: int | None = None
    resource_mode: str = "auto"

    def __post_init__(self):
        if type(self.number) is not int or self.number < 1:
            raise LocalError("环境编号必须是正整数（如 1、2、3）。")
        if self.port_override is not None and (
            type(self.port_override) is not int or not (1 <= self.port_override <= 65535)
        ):
            raise LocalError("端口必须是 1 到 65535 之间的整数。")
        if self.resource_mode not in VALID_RESOURCE_MODES:
            raise LocalError(f"不支持的资源模式：{self.resource_mode}（仅支持 auto 或 cgroup）。")
        _ = self.port

    @property
    def project(self) -> str:
        return f"woa-yudao-env{self.number}"

    @property
    def port(self) -> int:
        if self.port_override is not None:
            return self.port_override
        raw_base = os.environ.get("WOA_LOCAL_PORT_BASE", "").strip()
        base = DEFAULT_PORT_BASE
        if raw_base:
            try:
                base = int(raw_base)
            except ValueError as exc:
                raise LocalError(f"WOA_LOCAL_PORT_BASE 必须是整数：{raw_base}") from exc
        resolved = base + self.number
        if not (1 <= resolved <= 65535):
            raise LocalError(f"计算出的宿主机端口越界：{resolved}；请用 --port 指定有效端口。")
        return resolved

    @property
    def origin(self) -> str:
        return f"http://localhost:{self.port}"

    @property
    def state(self) -> Path:
        return STATE_ROOT / f"env{self.number}"

    @property
    def command(self) -> str:
        parts = ["./local", "--env", str(self.number)]
        if self.port_override is not None:
            parts.extend(("--port", str(self.port_override)))
        if self.resource_mode != "auto":
            parts.extend(("--resource-mode", self.resource_mode))
        return " ".join(parts)


def dependency_digest() -> str:
    digest = hashlib.sha256()
    for path in (ROOT / "requirements.lock", HERE / "agent.Dockerfile", HERE / "agent.Dockerfile.dockerignore"):
        digest.update(path.name.encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()[:20]


def image_name() -> str:
    return "woa-yudao-agent-dev:" + dependency_digest()


def process_environment(config: Configuration | None = None) -> dict[str, str]:
    config = config or Configuration()
    env = dict(os.environ, YUDAO_CACHE=str(CACHE), LOCAL_CHECKOUT=str(ROOT),
               LOCAL_PUBLIC_PORT=str(config.port), LOCAL_PUBLIC_ORIGIN=config.origin, LOCAL_AGENT_IMAGE=image_name(),
               LOCAL_AGENT_ENV_FILE=str(config.state / "agent.env"),
               LOCAL_ENVIRONMENT=str(config.number), LOCAL_CHECKOUT_ID=checkout_id(),
               LOCAL_CGROUP_PARENT=cgroup_parent(config),
               LOCAL_UID=str(os.getuid()), LOCAL_GID=str(os.getgid()),
               PYTHONPATH=os.pathsep.join((str(ROOT / "src"), str(ROOT / "examples/yudao/src"))),
               NO_PROXY="localhost,127.0.0.1,::1", no_proxy="localhost,127.0.0.1,::1")
    env.pop("COMPOSE_PROFILES", None)
    return env


#: One parent cgroup per environment holds every container of it, including a
#: measurement host. The services share these totals instead of fixed per-service
#: caps; the two environments have equal CPU weight.
ENVIRONMENT_CPUS = 7
ENVIRONMENT_MEMORY_BYTES = 4 * 1024 ** 3
_CGROUP_HELPER = "redis:latest"  # an image the deployment already pulls; only its shell is used


def cgroup_parent(config: Configuration) -> str:
    return config.project


def _cgroup(script: str) -> str:
    result = subprocess.run(["docker", "run", "--rm", "--privileged", "--cgroupns=host", "--network", "none",
                             "-v", "/sys/fs/cgroup:/sys/fs/cgroup", "--entrypoint", "sh", _CGROUP_HELPER,
                             "-c", script], capture_output=True, text=True, timeout=120)
    if result.returncode:
        raise LocalError("无法在 Docker 虚拟机中设置该环境的资源组。")
    return result.stdout


def environment_resources(config: Configuration) -> dict:
    """The effective totals of this environment's parent group, read from the Linux VM."""
    group = "/sys/fs/cgroup/" + cgroup_parent(config)
    out = _cgroup(f'cd {group} && cat cpu.max memory.max cpu.weight && '
                  f'(cat memory.swap.max 2>/dev/null || echo none)').split("\n")
    quota, period = out[0].split()
    return {"group": cgroup_parent(config), "cpus": int(quota) / int(period), "memory_bytes": int(out[1]),
            "cpu_weight": int(out[2]), "swap": out[3]}


def configured_cpus() -> float:
    raw = os.environ.get("WOA_LOCAL_CPUS", "").strip()
    if not raw:
        return ENVIRONMENT_CPUS
    try:
        value = float(raw)
    except ValueError as exc:
        raise LocalError(f"WOA_LOCAL_CPUS 必须是正数：{raw}") from exc
    if not math.isfinite(value) or value <= 0:
        raise LocalError(f"WOA_LOCAL_CPUS 必须是正数：{raw}")
    return value


def configured_memory_bytes() -> int:
    raw = os.environ.get("WOA_LOCAL_MEMORY_GIB", "").strip()
    if not raw:
        return ENVIRONMENT_MEMORY_BYTES
    try:
        gib = float(raw)
    except ValueError as exc:
        raise LocalError(f"WOA_LOCAL_MEMORY_GIB 必须是正数：{raw}") from exc
    if not math.isfinite(gib) or gib <= 0:
        raise LocalError(f"WOA_LOCAL_MEMORY_GIB 必须是正数：{raw}")
    raw_bytes = int(gib * (1024 ** 3))
    # Linux cgroup v2 aligns memory.max to 4096-byte page boundaries.
    return max(4096, (raw_bytes // 4096) * 4096)


_configured_cpus = configured_cpus
_configured_memory_bytes = configured_memory_bytes


def ensure_resources(config: Configuration) -> dict:
    """Apply resource isolation according to ``config.resource_mode``.

    In default ``auto`` mode, no privileged Docker VM cgroup manipulation is performed so
    any host (macOS Docker Desktop/OrbStack/Colima, Linux rootless, CI runners) works out of
    the box. Pass ``--resource-mode cgroup`` for strict equal-quota benchmark runs.
    """
    if config.resource_mode == "auto":
        return {"mode": "auto", "group": None}
    cpus = _configured_cpus()
    expected_quota = max(1, int(round(cpus * 100000)))
    expected_cpus = expected_quota / 100000.0
    memory_bytes = _configured_memory_bytes()
    group = "/sys/fs/cgroup/" + cgroup_parent(config)
    try:
        _cgroup(f'set -e; mkdir -p {group}; '
                f'echo "+cpu +memory +pids" > {group}/cgroup.subtree_control; '
                f'echo "{expected_quota} 100000" > {group}/cpu.max; '
                f'echo {memory_bytes} > {group}/memory.max; '
                f'echo 100 > {group}/cpu.weight; '
                f'if [ -f {group}/memory.swap.max ]; then echo 0 > {group}/memory.swap.max; fi')
    except LocalError as exc:
        raise LocalError(
            "无法在 Docker 虚拟机中设置 cgroup 资源组；如当前环境不支持特权 cgroup v2，请改用默认 --resource-mode auto。"
        ) from exc
    actual = environment_resources(config)
    if (abs(actual["cpus"] - expected_cpus) > 1e-6 or actual["memory_bytes"] != memory_bytes
            or actual["cpu_weight"] != 100 or actual["swap"] not in {"0", "none"}):
        raise LocalError("该环境资源组的实际配额与配置不一致。")
    return {"mode": "cgroup", **actual}


def compose(config: Configuration, *args: str, capture: bool = False, quiet: bool = False) -> str:
    envfile = config.state / "application.env"
    files = ["-f", str(ROOT / "examples/yudao/deploy/compose.yaml"), "-f", str(HERE / "compose.yaml")]
    source = config.state / "source.compose.json"
    if source.is_file():
        files += ["-f", str(source)]
    result = subprocess.run(["docker", "compose", "-p", config.project,
                             "--env-file", str(envfile) if envfile.is_file() else os.devnull,
                             *files, *args], cwd=ROOT,
                            env=process_environment(config), check=True, text=True,
                            stdout=subprocess.PIPE if capture else None,
                            stderr=subprocess.PIPE if quiet else None, timeout=300)
    return result.stdout.strip() if capture else ""


def checkout_id() -> str:
    return hashlib.sha256(str(ROOT).encode()).hexdigest()[:16]


def source_mounts(config: Configuration) -> list[dict]:
    """Mount code and reviewed assets, excluding credentials, caches and browser state."""
    paths = [ROOT / part for part in (
        "src", "examples/yudao/src", "examples/yudao/deploy/local",
        "examples/yudao/deploy/cloud/native-policy", "examples/yudao/deploy/cloud/yudao-loader.js",
        "frontend/src", "frontend/scripts", "frontend/trace", "frontend/dist/integrations/yudao",
        "scripts/build_panel.py", "scripts/build_runtime.py", "requirements.lock")]
    paths += sorted(p for p in (ROOT / "frontend").iterdir() if p.is_file() and p.suffix in {".json", ".ts"})
    paths += [CACHE / "ui/src", CACHE / "woa"]
    if (CACHE / "server").is_dir():
        paths += sorted(
            p / "src/main/java" for p in (CACHE / "server").rglob("yudao-module-*")
            if p.is_dir() and (p / "src/main/java").is_dir()
        )
    mounts = [{"type": "bind", "source": str(path), "target": "/workspace/" + str(path.relative_to(ROOT)),
               "read_only": True, "bind": {"create_host_path": False}} for path in paths]
    mounts.append({"type": "bind", "source": str(config.state / "state"), "target": "/var/lib/woa-yudao",
                   "bind": {"create_host_path": False}})
    return mounts


def source_composition(config: Configuration) -> str:
    deployment = hashlib.sha256()
    for path in (ROOT / "examples/yudao/deploy/compose.yaml", HERE / "compose.yaml"):
        deployment.update(path.read_bytes() + b"\0")
    deployment.update(json.dumps({"port": config.port, "origin": config.origin, "image": image_name(),
                                 "resource_mode": config.resource_mode,
                                 "uid": os.getuid(), "gid": os.getgid()}, sort_keys=True).encode())
    # This digest stays in the private Compose metadata, never the public health
    # response. It identifies what was applied even after a failed update attempt.
    deployment.update((config.state / "agent.env").read_bytes())
    agent = {"volumes": source_mounts(config),
             "labels": {"org.web-operation-agent.deployment": deployment.hexdigest()}}
    from test_clock import composition
    clockfile = config.state / "test-clock.json"
    clock = json.loads(clockfile.read_text()) if clockfile.is_file() else None
    services: dict[str, dict] = {"agent": agent, **composition(clock)}
    if config.resource_mode == "cgroup":
        parent = cgroup_parent(config)
        for svc in ("mysql", "redis", "server", "web", "agent"):
            services.setdefault(svc, {})["cgroup_parent"] = parent
    return json.dumps({"services": services}, sort_keys=True, indent=2) + "\n"


def source_digest(*, frontend_only: bool = False) -> str:
    """Hash maintained inputs only; no credentials, caches, user content or evaluators."""
    digest = hashlib.sha256()
    areas = [(ROOT / "frontend/src", {".ts", ".tsx", ".js", ".json", ".scss", ".css"}),
             (ROOT / "frontend/scripts", {".mjs"}), (ROOT / "frontend/trace", {".html", ".js", ".css"}),
             (ROOT / "src/web_operation_agent/web_runtime", {".json"})]
    if not frontend_only:
        areas.extend(((ROOT / "src/web_operation_agent", {".py", ".json", ".md", ".toml"}),
                      (ROOT / "examples/yudao/src/web_operation_agent_yudao", {".py", ".json", ".md", ".toml"}),
                      (HERE, {".py", ".yaml"}), (POLICIES, {".json"})))
    files = []
    for directory, suffixes in areas:
        files.extend(p for p in directory.rglob("*") if p.is_file() and p.suffix in suffixes
                     and not {"tests", "__pycache__"}.intersection(p.relative_to(directory).parts)
                     and not p.name.endswith((".test.ts", ".test.tsx", ".generated.ts", ".generated.scss")))
    files.extend(p for p in (ROOT / "frontend").glob("*")
                 if p.is_file() and p.suffix in {".json", ".ts"})
    files.extend(ROOT / "scripts" / name for name in ("build_panel.py", "build_runtime.py"))
    files.append(ROOT / "examples/yudao/deploy/cloud/yudao-loader.js")
    if not frontend_only:
        files.extend((ROOT / "requirements.lock", HERE / "agent.Dockerfile", HERE / "agent.Dockerfile.dockerignore"))
    for path in sorted(set(files)):
        digest.update(str(path.relative_to(ROOT)).encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


def load_model_environment() -> dict:
    sys.path[:0] = [str(ROOT / "src"), str(ROOT / "examples/yudao/src")]
    from web_operation_agent.modeling.client import resolve_pagehelm_environment
    from web_operation_agent.modeling.spend import UnpricedModel, price_for
    try:
        resolved = resolve_pagehelm_environment(ROOT)
    except Exception as exc:
        raise LocalError(f"模型或配置文件无效：{exc}") from exc
    try:
        price_for(
            resolved["AGENT_OPENAI_MODEL"],
            self_hosted=(resolved.get("AGENT_MODEL_SELF_HOSTED") == "true"),
        )
    except UnpricedModel as exc:
        raise LocalError(
            "本机模型没有登记价格，无法启动费用核算；请使用已登记价格的模型，或在 .env 中设置 AGENT_MODEL_SELF_HOSTED=true（仅限私有/本地模型）。"
        ) from exc
    keys = (
        "AGENT_OPENAI_BASE_URL", "AGENT_OPENAI_API_KEY", "AGENT_OPENAI_MODEL",
        "AGENT_PROVIDER", "AGENT_MODEL_SELF_HOSTED", "WOA_READ_ONLY", "WOA_NATIVE_WRITES",
    )
    out = {key: str(resolved[key]) for key in keys if resolved.get(key)}
    raw_dot_env = {}
    env_file = ROOT / ".env"
    if env_file.is_file():
        from web_operation_agent.modeling.client import load_env
        raw_dot_env = load_env(env_file)
    for opt_key in (
        "WOA_COMPILED_WRITES_MODE",
        "WOA_REASONING_SCENARIO",
        "WOA_SELECTIVE_THINKING",
        "WOA_SELECTIVE_THINKING_EFFORT",
        "WOA_SELECTIVE_THINKING_MAX_CALLS",
        "WOA_SELECTIVE_THINKING_MAX_TOKENS",
    ):
        val = os.environ.get(opt_key) or raw_dot_env.get(opt_key)
        if val:
            out[opt_key] = str(val).strip()
    numeric = {
        "daily_allowance_cny": "WOA_DAILY_ALLOWANCE_CNY",
        "daily_total_cap_cny": "WOA_DAILY_TOTAL_CAP_CNY",
        "monthly_total_cap_cny": "WOA_MONTHLY_TOTAL_CAP_CNY",
        "max_sessions": "WOA_MAX_SESSIONS",
        "turn_timeout_s": "WOA_TURN_TIMEOUT_S",
        "write_limit_per_hour": "WOA_WRITE_LIMIT_PER_HOUR",
    }
    for src_key, env_key in numeric.items():
        if src_key in resolved:
            out[env_key] = str(resolved[src_key])
    if "write_actors" in resolved:
        out["WOA_WRITE_ACTORS"] = str(resolved["write_actors"])
    return out

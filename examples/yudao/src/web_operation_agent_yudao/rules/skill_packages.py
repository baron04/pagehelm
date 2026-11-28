"""Packaged task knowledge, loaded independently of native-write enablement.

Each package is one independently judgeable business goal. Reference material that
several goals genuinely share is maintained once under ``skill_references`` and
assembled here into each package's controlled ``references``; packages never keep
their own copies, and completion conditions always stay in the body text.
"""
from importlib import resources
from web_operation_agent.skills import SkillArtifact, SkillRegistry

#: Reviewed shared reference material, keyed by the file every listed package
#: reuses. Assembled read-only; bodies must not depend on a read to know how the
#: goal finishes.
_SHARED_REFERENCES = {
    "disambiguation.md": (
        "crm-contact-creation", "crm-customer-update", "crm-contact-update",
        "crm-customer-pool-release", "crm-customer-receive", "crm-customer-lock",
        "crm-customer-deal-status", "crm-clue-maintenance", "crm-follow-up",
        "crm-receivable-planning", "erp-supplier-maintenance",
        "erp-warehouse-maintenance", "erp-customer-maintenance",
        "erp-product-maintenance", "product-brand-maintenance"),
    "hierarchy-paths.md": (
        "crm-customer-creation", "crm-contact-creation", "crm-customer-update",
        "crm-contact-update", "crm-clue-maintenance", "erp-product-maintenance",
        "system-dept-creation", "product-category-creation"),
    "erp-units.md": (
        "erp-supplier-maintenance", "erp-warehouse-maintenance",
        "erp-customer-maintenance", "erp-product-maintenance"),
    "crm-erp-identity.md": (
        "crm-customer-creation", "crm-contact-creation", "crm-customer-update",
        "crm-contact-update", "crm-clue-maintenance", "erp-customer-maintenance",
        "erp-supplier-maintenance"),
    "mall-erp-identity.md": (
        "erp-product-maintenance", "product-brand-maintenance",
        "product-category-creation"),
    "notice-announcement-identity.md": (
        "system-notice-maintenance", "oa-announcement-publication"),
    "org-records-identity.md": (
        "crm-contact-creation", "crm-contact-update", "system-post-creation",
        "system-dept-creation"),
    "member-definition-identity.md": (
        "member-tag-creation", "member-group-creation"),
}


def packaged_skills(*, include_convention_mutation: bool | None = None):
    from ..writes.convention_writes import get_compiled_writes_mode

    mode = get_compiled_writes_mode()
    if include_convention_mutation is None:
        include_convention_mutation = mode != "skills_only"
    root = resources.files("web_operation_agent_yudao").joinpath("skills")
    shared_root = resources.files("web_operation_agent_yudao").joinpath("skill_references")
    shared = {name: shared_root.joinpath(name).read_bytes() for name in _SHARED_REFERENCES}
    injections = {}
    for name, packages in _SHARED_REFERENCES.items():
        for package in packages:
            injections.setdefault(package, []).append(f"references/{name}")
    artifacts = []
    for package in sorted(root.iterdir(), key=lambda p: p.name):
        if not package.is_dir(): continue
        if not include_convention_mutation and package.name == "convention-record-mutation":
            continue
        files = {}
        def collect(directory, prefix=""):
            for entry in directory.iterdir():
                relative = prefix + entry.name
                if entry.is_dir(): collect(entry, relative + "/")
                else: files[relative] = entry.read_bytes()
        collect(package)
        if package.name == "convention-record-mutation" and mode == "skills_plus_light":
            files["agents/woa.toml"] = (
                b'schema_version = 1\nwrite_operations = ["toggle_record_status", "assign_record_relations"]\n'
            )
            files["SKILL.md"] = (
                "---\n"
                "name: convention-record-mutation\n"
                "description: >-\n"
                "  切换两态互逆启停/上下架开关（toggle_record_status）或维护多对多关联集合（assign_record_relations）；\n"
                "  其余非专用 Skill 覆盖的新建与修改统一转交原生页面表单预填并高亮保存按钮。\n"
                "---\n\n"
                "# 通用两态开关与多对多关联维护\n\n"
                "**适用目标**：仅覆盖两态互逆启停/上下架切换（`toggle_record_status`）与角色/菜单等多对多关联集合分配（`assign_record_relations`）；"
                "其余非 39 个专用 Skill 覆盖的新建与修改需求统一走目标业务页原生表单预填并标出保存按钮交接（不代点提交）。\n"
            ).encode("utf-8")
        for path in sorted(injections.get(package.name, ())):
            if path in files:
                raise ValueError("shared reference collides with a package file")
            files[path] = shared[path.split("/", 1)[1]]
        artifacts.append(SkillArtifact.from_files("yudao", files))
    return SkillRegistry(tuple(artifacts))


def domain_playbooks() -> dict[str, str]:
    """Read-only domain playbooks available across read, navigation and write turns."""
    root = resources.files("web_operation_agent_yudao").joinpath("domain_playbooks")
    try:
        if not root.is_dir():
            return {}
        entries = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError:
        return {}
    out = {}
    for entry in entries:
        if entry.is_file() and entry.name.endswith(".md"):
            out[entry.name.removesuffix(".md")] = entry.read_text(encoding="utf-8")
    return out

---
title: Operations, Skills & Typed Writes
description: Declare OperationSpec registries, two-phase prepare/execute mutations, ConventionWritePort updates, SubmitPort form handovers, and legacy SKILL.md packages.
---

In PageHelm, write declarations describe scope, parameter contracts, rules, and safety conditions; **declarations and Skills grant no execution or write permission on their own**. Every persistent change binds to a typed adapter write contract enforced by `WritePipeline` (see [Write Safety & Privacy](../security/verified-writes.md)).

## 1. Declarative Write Operations (`OperationSpec` / `OperationRegistry`)

For `ModelDrivenTurnExecutor` and the declarative SDK (`require_skill_for_writes=False`), adapters declare all dedicated and resident write operations in a single-source `OperationRegistry` (`src/web_operation_agent/business/operation_spec.py`) instead of duplicating markdown procedures:

- **`OperationSpec`:** Immutable declaration carrying `name`, `entity`, `label`, `kind` (e.g. `"dedicated"`, `"compiled_create"`, `"compiled_update"`, `"compiled_status"`), `mode` (`"propose_operation"` or `"direct"`), `domain_id`, `entities`/`related_entities`, `required`/`relations`/`defaults`, concise `preconditions`/`validation_rules`/`side_effects`/`use_when`/`not_for` notes, an optional `dangerous_when` callable predicate (checked generically by core's `dangerous_unconfirmed` gate before proposal creation), and a deterministic `spec_sha256` digest.
- **`OperationExclusionSpec`:** Explicitly documents entities excluded from direct create/update APIs (for example, master-detail or upload forms that must fall back to prefill handover).
- **Per-turn selection and discovery:** At turn start, core's `select_operations()` (`src/web_operation_agent/business/operation_selector.py`) selects relevant `OperationSpec` entries for the user's request and active entities and injects compact full parameter signatures (`format_contract_line()`). When a turn switches targets mid-flight, the model calls `find_operations(query)` to look up additional same-actor write specs on demand, and invokes dedicated writes via `propose_operation(operation, inputs)` (resident compiled writes such as `update_record`, `create_record`, and `toggle_record_status` remain direct tools).
- **Fail-closed digest binding:** `BusinessToolRuntime` binds `OperationSpec.spec_sha256` into `BusinessMutationProposal.operation_spec_digest` (included in `content_digest`) during `prepare_mutation` and re-verifies the live registry spec before `execute_mutation` dispatches.

### Legacy Skill Packages (`SKILL.md` / `agents/woa.toml`)

Legacy `AgentTurnExecutor` hosts (`require_skill_for_writes=True`) continue to load immutable content-addressed `SkillArtifact` snapshots (`src/web_operation_agent/skills/artifacts.py`) so files cannot be modified or escaped via symlinks at runtime:

```text
skills/<kebab-case-name>/
├── SKILL.md          # Required: YAML frontmatter + 5-section procedure
├── agents/
│   └── woa.toml      # Optional: scope & write_operations (schema_version = 1)
├── references/       # Optional: UTF-8 references loaded via context.read_resource()
└── assets/           # Optional: small static assets
```

`SkillArtifact.from_files` enforces:

- **Size and file bounds:** `MAX_FILE_BYTES = 65536` (`64 KiB`), `MAX_PACKAGE_BYTES = 524288` (`512 KiB`), `MAX_FILES = 64`; only safe extensions (`.md`, `.txt`, `.csv`, `.json`, `.toml`, `.yaml`, `.yml`, `.png`, `.jpg`, `.jpeg`, `.webp`, `.svg`); no symlinks, backslashes, or path traversal.
- **`SKILL.md` frontmatter:** `<= 8 KiB`, no YAML anchors, aliases, or custom tags; only keys `name`, `description`, `license`, `compatibility`, `metadata`, and `allowed-tools`. `name` must match `[a-z0-9]+(?:-[a-z0-9]+)*` and equal the directory name (`allowed-tools` is advisory only and grants no permission).
- **Five-section body convention:**
  1. **Target scope:** Entities and creation/maintenance flows covered by this Skill.
  2. **Adjacent non-targets:** Easily confused entities that this Skill does not handle.
  3. **Required user input:** Mandatory fields, when to ask before proceeding, and verbatim preservation rules.
  4. **Procedure using live facts:** How to resolve people, enums, and hierarchies and preserve default fields.
  5. **Completion criteria:** Single dispatch after approval, same-actor readback, and cross-owner visibility rules.
- **`agents/woa.toml` scope declaration:**
  ```toml
  schema_version = 1
  scope_entities = ["crm_clue"]
  scope_pages = ["crm/clue"]
  write_operations = ["create_clue", "update_clue"]
  ```
  When a write tool prepares a proposal, `SkillContext.support(skill_id, operation)` verifies that the Skill is loaded in the current turn and lists `operation` in `write_operations`, then emits `artifact_sha256`.

## 2. Two-Phase Typed Writes (`prepare_mutation` / `execute_mutation`)

Typed write tools separate proposal construction from irreversible execution:

1. **`prepare_mutation(args, context)`:** Verifies the active actor, reads the current record state, validates value provenance and append-preservation rules, and returns a `BusinessMutationProposal` with structured diffs, target identifiers, and `content_digest`.
2. **Approval and single-flight gate:** Handled by `WritePipeline` (see [Write Safety & Privacy](../security/verified-writes.md)).
3. **`execute_mutation(proposal, approval, context, claimed=...)`:** Invokes `claimed()` to record journal intent immediately before the external write call; raises `BusinessMutationIndeterminate` without retrying if a timeout or disconnect occurs after `claimed`; verifies postconditions via `ResultPostconditionVerifier` under the same actor.

Reference implementations live in `testapps/contacts/adapter.py` (`TypedWriteSpec`), `src/web_operation_agent/declarative/declarative_writes.py`, `src/web_operation_agent/business/compiled_writes.py`, and `src/web_operation_agent/business/write_pipeline.py` (which provides `change_detail`, `create_detail`, `preserved_detail`, `side_effect_detail`, `derived_detail`, `target_rule_detail`, and `body_detail`).

## 3. Compiled Flat Writes & Convention Updates (`CompiledWrites` / `ConventionWritePort`)

Writing a bespoke tool for every simple entity does not scale across large admin apps. When an adapter declares `"updates"` in `GoalPort.capabilities()`, PageHelm supports statically vetted flat writes (`clean_flat`) via `CompiledWrites` (`src/web_operation_agent/business/compiled_writes.py`) and `ConventionWritePort` (`src/web_operation_agent/business/convention_writes.py`):

- **Static vetting (`clean_flat`):** Automatically filters out endpoints with password/secret/upload controls, destructive companion deletes, non-symmetric nested payloads, or unverifiable readbacks—exposing only symmetric top-level scalar writes.
- **Field contract (`ConventionFieldSpec`):** Supports `string`, `integer`, `number`, `boolean`, and `id_array` with fixed-point scaling (`unit_scale`, e.g. `100` for cents), timestamp formats (`epoch_ms`, `datetime`, `date`), and automatic exclusion of `DEFAULT_SECRET_FIELD_PATTERN` fields.
- **Foreign-key provenance:** Only fields declaring `reference_entity` may resolve display names to IDs from same-turn same-actor reads; ambiguous names prompt the user via `need_input` instead of guessing.
- **Derived operations:** Generates `update_record`, flat creates, and two-state reversible `toggle_record_status`, all executing through `WritePipeline` (`verify_actor` -> `resolve_target` -> `read_record` -> approval card -> `recheck_bindings` -> single-flight dispatch -> same-actor readback).

## 4. Page Form Prefill Handover & Inline Row Actions (`SubmitPort`)

When a mutation falls outside vetted Skill/API routes (such as complex master-detail forms, password/upload forms, or deletions), PageHelm separates **page forms** from **inline table row actions**:

1. **Page forms — undoable prefill handover + post-handover readback (`allow_form_submit=False`):** Page forms never auto-submit or emit form approval cards (`request_submit` on a page form downgrades cleanly to prefill handover). The assistant fills known fields via `fill_fields(then_highlight=...)`, skips password and upload controls (`restricted_fields`), keeps `undoFormFill(turnId)` available, highlights the native save button for the operator to click, and reads back the saved record under the same actor to verify the result.
2. **Reviewed inline table row actions (`SubmitPort` / `SubmitConventions`):** For reviewed inline row status actions (`row_id`) declared in `src/web_operation_agent/execution/submit_contract.py`, `request_submit` checks value provenance and `volatile_keys`, renders a visible approval card, rereads live state after confirmation, clicks once under a single-use `SubmitPermit`, and verifies same-actor readback.

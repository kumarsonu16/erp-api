# Roles & Permissions Management Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A Roles section listing all roles and a role detail page with an editable permission matrix (section × action), plus create/rename/delete for custom roles.

**Architecture:** Extend `app/rbac` (router, service, schemas) with role CRUD and a permission catalog; replace the read-only CRM `/roles` page with a list + `/roles/$id` matrix editor.

**Tech Stack:** FastAPI, SQLAlchemy 2, pytest + testcontainers; React 19 + TS, TanStack Router/Query, Vitest.

**Spec:** `docs/superpowers/specs/2026-12-04-roles-permissions-design.md`

## Global Constraints
- Super Admin read-only; system roles: permissions editable, name locked, not deletable; custom roles deletable only when unassigned (409 "This role is assigned to N users — remove it from them first").
- Escalation guard on create and permission edits (reuse `check_can_edit_role`).
- Catalog labels and `in_use`/`coming_soon` groups exactly as in the spec; actions labels View, Create, Edit, Delete, Approve, Export, Download.
- Exact messages: "A role named <name> already exists"; "System role names can't be changed"; "System roles can't be deleted"; CRM "New role", "Save permissions", "Unsaved changes", "Delete role <name>?", "Discard unsaved changes?", "In use", "Coming soon".
- Audit `role.created`, `role.updated`, `role.deleted`.
- Regenerate `openapi.json` (`STORAGE_BACKEND=local uv run python scripts/export_openapi.py openapi.json`) and `pnpm gen:api`. Commits on `feat/invoice-intake` with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Never stage `erp-crm/.env.example`; don't edit `erp-api/.env`.

## Review Focus
1. **Admin creates a role with permissions they don't have** → 403, nothing created. Test: Task 1 `test_create_role_escalation_blocked`.
2. **Deleting a role still assigned** → 409 with the user count. Test: Task 1 `test_delete_assigned_role_409`.
3. **Row "All" then unticking one cell** → row toggle shows partial state, Save sends the exact set. Test: Task 2 `row_all_then_untick_one`.
4. **Editing your own role's permissions** → sidebar updates without re-login. Test: Task 2 `saving_own_role_refreshes_permissions`.

---

### Task 1: API — role CRUD + catalog
**Files:** modify `app/rbac/{router,service,schemas}.py` (create `schemas.py` if needed), `app/rbac/permissions.py` (labels/groups), `openapi.json`; test `tests/test_roles_manage.py`.
- [x] Tests: `test_list_roles_has_user_count_and_flags`; `test_get_role`; `test_create_role` (201, audit); `test_create_role_duplicate_name_409_case_insensitive`; `test_create_role_escalation_blocked`; `test_rename_custom_role`; `test_rename_system_role_400`; `test_super_admin_patch_400`; `test_delete_custom_role`; `test_delete_system_role_400`; `test_delete_assigned_role_409`; `test_catalog_shape_labels_groups` (27 sections, exact labels, in_use set); permissions 403 (Employee) for each route.
- [x] RED → implement → `STORAGE_BACKEND=local uv run pytest -q`, ruff GREEN; regenerate openapi.
- [x] Commit `feat(api): role CRUD and permission catalog`.

### Task 2: CRM — roles list + permission matrix
**Files:** replace `src/routes/roles.tsx` with `src/routes/roles/{index,detail,PermissionMatrix}.tsx` (+ tests); modify `src/router.tsx`; `pnpm gen:api`.
- [x] Tests: `list_shows_roles_with_counts_and_system_badge`; `new_role_dialog_creates_and_opens_detail`; `matrix_cell_toggle`; `row_all_toggle`; `column_header_toggle`; `row_all_then_untick_one`; `save_sends_full_code_set`; `save_disabled_until_changed`; `super_admin_read_only`; `read_only_without_roles_edit`; `rename_custom_role`; `system_role_name_locked`; `delete_custom_role_with_confirmation`; `delete_assigned_409_toast`; `escalation_403_toast`; `unsaved_changes_guard`; `coming_soon_group_collapsed`; `saving_own_role_refreshes_permissions`.
- [x] RED → implement → `pnpm test`, `pnpm build`, `pnpm lint` GREEN.
- [x] Commit `feat(crm): roles list and permission matrix`.

---

## Execution notes (2026-12-04)
- Done: erp-api 52dd5da..44edcb1, erp-crm 6ca1c42..6482827 (545 API / 274 CRM tests). Live check: catalog 27 sections (10 in use); create/put/delete a custom role OK.
- Rulings: permission edits check only the change (added ∪ removed must be held by the actor; superadmin bypass; create checks the full set); RoleOut.held_by_me; delete locks the role row; CRM greys out cells the user can't grant and roles they hold; useBlocker guards every navigation; refresh /auth/me after save; clearing a description sends "" (API treats null as unchanged); 409 says "1 user"/"N users".

### Follow-ups (can wait)
- Unique index on lower(name); PATCH null should clear description (exclude_unset).
- Seed could adopt a future default role whose name matches a custom role.
- Role rows lack link semantics; New role dialog uses hand-rolled submit state.

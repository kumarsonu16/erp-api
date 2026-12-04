# Design: Roles & Permissions management

Owner's request: "create the roles based crud so that we can give permissions to roles — one section where we can see all roles, and once we click on a role we should have a permission section in which we can provide the access for a section." Same branches (`feat/invoice-intake`). Built in auto mode; decisions not stated by the owner are marked **(Claude's call)**.

## What exists
- API: `GET /api/crm/roles` (roles.view) returns roles with permission codes; `PUT /api/crm/roles/{id}/permissions` (roles.edit) replaces a role's codes, blocks editing Super Admin, rejects unknown codes, and runs `check_can_edit_role` (an actor cannot grant permissions they don't hold); audited `role.permissions_update`.
- Permission codes are `<module>.<action>` for 27 modules × 7 actions (`app/rbac/permissions.py`). Default system roles are seeded (`app/rbac/seed.py`, `is_system=True`).
- CRM: `/roles` shows a read-only table (name, permission count).

## Goals
1. **Roles list**: all roles with description, System badge, number of users, number of permissions; **New role**.
2. **Role detail** (click a role): edit name/description, and a **permission matrix** — one row per section (module), one column per action (View, Create, Edit, Delete, Approve, Export, Download), a checkbox per cell, a per-row "All" toggle and per-column header toggles. **Save** replaces the role's permissions.
3. **Create / rename / delete** custom roles.

## Rules (Claude's calls unless noted)
- **Super Admin**: read-only everywhere (existing API rule) — matrix shown fully checked and disabled, no rename/delete.
- **System roles** (seeded): permissions editable; **name not editable and cannot be deleted** (seed sync relies on names).
- **Custom roles**: name unique (case-insensitive) 2–100 chars, description ≤ 500; deletable only when no user has the role → else 409 "This role is assigned to N users — remove it from them first".
- **Escalation guard** applies to create as well as edit: the codes requested must be a subset of the actor's own permissions unless the actor is a superadmin (reuse `check_can_edit_role` logic).
- **Section catalog**: `GET /api/crm/permissions/catalog` (roles.view) → `{actions: [{code, label}], sections: [{module, label, group, actions: [codes available]}]}`. Labels: users "Users", roles "Roles & Permissions", audit "Audit Log", settings "Settings", vendors "Vendors", customers "Customers", brands "Brands", categories "Categories", hsn "HSN / SAC", products "Products", warehouses "Warehouses", inventory "Inventory", purchases "Purchases", invoice_ai "Invoice Upload & AI", sales "Sales", quotations "Quotations", invoices "Sales Invoices", payments "Payments", accounts "Accounts", journals "Journals", expenses "Expenses", gst "GST", tds "TDS", shipping "Shipping", leads "Leads", reports "Reports", files "Files". **Group**: `in_use` for sections with screens today (users, roles, audit, vendors, customers, products, inventory, purchases, invoice_ai, files) and `coming_soon` for the rest; the CRM shows "In use" first and "Coming soon" collapsed under a disclosure. All 7 actions are listed for every section (the code set is uniform).
- **Users count**: number of users holding the role (any status).
- Audit: `role.created`, `role.updated` (name/description before/after), `role.deleted`, existing `role.permissions_update`.

## API additions (erp-api, `app/rbac/router.py` + service)
- `GET /api/crm/roles` gains `user_count` and `is_system`, `description` (keep existing fields).
- `GET /api/crm/roles/{id}` (roles.view) → RoleOut.
- `POST /api/crm/roles` (roles.create) body `{name, description?, codes?: []}` → 201 RoleOut; duplicate name 409 "A role named <name> already exists".
- `PATCH /api/crm/roles/{id}` (roles.edit) body `{name?, description?}`; Super Admin 400; system role name change 400 "System role names can't be changed".
- `DELETE /api/crm/roles/{id}` (roles.delete) → 204; system role 400 "System roles can't be deleted"; assigned 409 as above.
- `GET /api/crm/permissions/catalog` (roles.view).
- Existing `PUT /roles/{id}/permissions` unchanged.

## CRM (erp-crm)
- `/roles` list: columns Role, Description, Users, Permissions, badge "System"; row → `/roles/$id`; **New role** button (roles.create) → dialog (Name, Description) → creates with no permissions and opens the detail.
- `/roles/$id` detail: header with name (editable inline for custom roles with roles.edit), description, Delete… (custom roles, roles.delete, ConfirmDialog "Delete role <name>?"). Permission matrix as above; **Save permissions** (roles.edit) enabled only when changed; "Unsaved changes" hint; leaving with unsaved changes asks "Discard unsaved changes?". 403 escalation error from the API shown as a toast. Read-only (disabled checkboxes, no Save) without roles.edit or for Super Admin.
- Nav label stays "Roles" (perm roles.view).
- After saving, invalidate `['roles']`, `['role', id]` and the current user's permissions query if the user holds that role (re-fetch `/auth/me` or the existing permissions source) so the sidebar reflects changes.

## Non-goals
Per-record permissions, permission inheritance, custom modules/actions, user management redesign.

## Verification
pytest: create/rename/delete rules (system, Super Admin, duplicate, assigned 409), escalation guard on create and edit, catalog shape/labels/groups, user_count, audit rows, permissions 403s. Vitest: list + New role dialog; matrix toggles (cell, row All, column header), Save sends full code set, read-only modes (Super Admin, no roles.edit), delete flow, unsaved-changes guard, 403 toast.

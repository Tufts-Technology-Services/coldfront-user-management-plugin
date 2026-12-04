# Plan: an admin group for a project's PI and Managers

Status: 2026-12-04. Change 1 (user_management) built on branch `admin-group`, not yet merged.
Change 2 (storage) built on storage branch `admin-group`, not yet merged. Change 3 (tufts_local) not started.

## Goal

A project can have an **Admin Group** as well as its **Group**. When it does, the PI and every
Active Manager are kept in both groups, and every other Active member only in the Group. Courses
need this: their folders give the instructors (the admin group) control of the course directory
and of each student's folder, while students only reach their own. Any project with the attribute
gets the behaviour, not just courses.

## Decided (2026-12-04)

- **Who is an admin:** the project's PI and its Active Managers. No other roles. At Tufts the PI
  also has a Manager row, but the PI is included either way.
- **Any project with an `Admin Group` attribute**, not only courses. A project without one behaves
  exactly as today.
- **Sync from Grouper is report-only for the admin group.**
  `sync_project_users_from_external` keeps turning people found in the Group into project users,
  as now. Someone found in the Admin Group who isn't a PI or Manager is reported, never made a
  Manager: that role gives approver rights.
- **The project creation form sets the attribute** (tufts_local `RequiredProjectAttributeForm`).

## How it works today

With `MANAGE_GROUPS_AT_PROJECT_LEVEL` on and `UNIX_GROUP_ATTRIBUTE_NAME = "Group"`:

- `project_activate_user` queues `add_project_user_to_group`, which adds the user to every value
  of the project's Group attribute. `_add_user_to_group` creates a missing group in Grouper, with
  a lowercase name.
- `project_remove_user` queues `remove_project_user_from_group`, which removes them from those
  groups unless another Active project of theirs uses the same group.
- Roles aren't looked at anywhere. ColdFront sends no signal when a project user's role changes,
  or when the PI changes.
- storage's course layout names the admin group `f"{group}admin"`
  (`storage/directory_structure/tasks.py`, in `create_course_member_folder` and
  `create_course_folders`), whether or not that group exists.

## Changes

### 1. user_management: the attribute and the membership rules

- **Setting** `ADMIN_GROUP_ATTRIBUTE_NAME`, default `"Admin Group"`. A project without that
  attribute is left exactly as today.
- **Migration** creating the `Admin Group` project attribute type (text, not private). It's the
  first migration in this app, so check the hosts have no stray `django_migrations` row for it,
  as allocation_blueprint's did.
- **One function deciding membership:** `is_project_admin(project_user)` is true for the PI and
  for an Active Manager.
- **Adding:** `add_project_user_to_group` also adds an admin to the Admin Group.
- **Removing:** `remove_project_user_from_group` also removes them from the Admin Group, unless
  another Active project in which they're an admin has the same Admin Group. That needs a
  role-aware version of `collect_other_project_user_groups`.
- **Role changes:** a `pre_save`/`post_save` pair on `ProjectUser` notes the old role and, after
  the save commits, queues `sync_project_user_admin_group(project_user_pk)`. It adds or removes
  that one user so their Admin Group membership matches `is_project_admin`. tufts_local's Starfish
  Approver-tag receivers (`tufts_local/signals.py`) are the pattern to follow, and should be
  checked so the two don't interfere.
- **PI changes:** the same task, queued for the old and the new PI when `Project.pi` changes
  (`pre_save`/`post_save` on `Project`). The old PI keeps admin membership only if they're still
  an Active Manager.
- **Backfill:** `sync_project_admin_group(project_pk)` brings a project's Admin Group in line with
  its current PI and Managers: adds who's missing, reports (doesn't remove) members who aren't
  admins. Queue it when the attribute is first set on a project, and run it once by hand for
  existing projects that get the attribute.
- **Sync from Grouper:** `sync_project_users_from_external` adds an `admin_group_extras` list to
  its result, naming Admin Group members who aren't the PI or an Active Manager. Nothing else
  changes there.
- Every task takes pks, queues through `async_task` with a name and group, and is safe to run
  twice.

### 2. storage: read the attribute

- `create_course_member_folder` and `create_course_folders` take the admin group from the
  project's `Admin Group` attribute, read by its name from the same setting
  (`ADMIN_GROUP_ATTRIBUTE_NAME`). No import of user_management.
- If a course project has no `Admin Group`, keep today's `f"{group}admin"` for now, so existing
  courses don't change. Removing the fallback is a later decision.
- `lookup_ad_entries` waits for the admin group's GID as well as the Group's before making course
  folders, like it waits for the Group's.

### 3. tufts_local: the project creation form

- `RequiredProjectAttributeForm` gets an optional **"Admin group"** checkbox. Ticked, the
  project's Admin Group is `{project_key}admin`, checked the way the Group is: not already a
  project's Group or Admin Group, and not an existing AD entry.
- The view sets the `Admin Group` project attribute when the box is ticked. If the attribute type
  doesn't exist (user_management not migrated), the form refuses rather than creating the
  project without it.
- Also fix the known bug in this form: an empty project key with an owner given is an
  `AttributeError` (500), not a form error.

### 4. The group's GID

Grouper creates the Admin Group, but folders need it as a POSIX group, so it has to reach AD with
a `gidNumber`. That can take a while, like a new user's UID. Storage's wait (change 2) covers
it. Nothing else to build, but the first course made this way is worth watching.

## Order and deploy

| Step | Repo | Depends on |
|---|---|---|
| Attribute type, membership rules, role/PI receivers, backfill, sync report | coldfront-user-management-plugin | nothing |
| Read `Admin Group` in the course layout, wait for its GID | coldfront-storage-plugin | the attribute's name only |
| Checkbox on the project creation form | tufts-coldfront-plugins | user_management's migration deployed |

Deploy user_management first, or all three together. No coldfront-ansible change is needed unless
the attribute is given a name other than `Admin Group`. Then backfill existing course projects
that should have an admin group (set the attribute, run `sync_project_admin_group`).

## Open questions

1. **Existing courses:** which existing course projects get an `Admin Group`, and named
   `{key}admin`? Some, like 2330's, have hand-made folders that don't use one.
2. **The `{group}admin` fallback in storage:** keep it, or require the attribute for course
   layouts once existing courses are backfilled?
3. **Removal from the Admin Group of members who aren't admins** (found by the backfill or the
   Grouper sync): report only, as decided for the sync, or remove them in the backfill?

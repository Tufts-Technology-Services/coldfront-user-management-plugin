# coldfront-user-management-plugin
Coldfront plugin for managing group membership

The User Management Plugin provides an interface for managing user group membership within the ColdFront system. It allows for the integration of external user management systems, such as Grouper, to handle group membership and access control.

## Installation
1. Install the plugin using uv:
   ```bash
   uv add coldfront-user-management-plugin@git+https://github.com/Tufts-Technology-Services/coldfront-user-management-plugin.git
   ```
2. Copy `user_management.py` to the `coldfront/config/plugins/` directory in your ColdFront project.
3. Update `coldfront/config/settings.py` with the following:
```python
plugin_configs["PLUGIN_USER_MANAGEMENT"] = "plugins/user_management.py"
```
4. Add the following to your environment variables (e.g., in `/etc/coldfront/coldfront.env`):
```
# User Management Plugin Settings
PLUGIN_USER_MANAGEMENT=True
UNIX_GROUP_ATTRIBUTE_NAME=ad_group  # name of the group attribute that holds your unix group name
USER_MANAGEMENT_CLIENT_PATH=    # defaults to the included Grouper client; set to your custom client path if you implement your own
USER_MANAGEMENT_ENABLE_SIGNALS=True  # plugin won't listen to Coldfront signals unless this is True
MANAGE_GROUPS_AT_PROJECT_LEVEL=False  # if True, groups are managed at the project level; if False, at the allocation level
USER_MANAGEMENT_REMOVE_USERS_ON_PROJECT_ARCHIVE=False
```
5. Optionally, allow new groups with mixed-case names, in `local_settings.py`:
```python
USER_MANAGEMENT_REQUIRE_LOWERCASE_GROUP_NAMES = False  # default True
```
When a user is added to a group that doesn't exist yet, the plugin creates it. By default it won't create
one whose name isn't lowercase: adding the user fails, as any other failure to add them does. Groups that
already exist keep whatever case they have, and users are added to them as before.

## Adding Members From a Project's Group

`user_management.tasks.sync_project_users_from_external(project_pk)`, and
`sync_all_project_users_from_external()` for every project, make the members of a project's group
current members of the project, so that ColdFront matches who has access. So does the superuser view
`add_group_members_from_external`.

- **Someone with no membership** is added, as a User (`added`).
- **Someone marked Removed** is brought back: their membership is made Active again, as a User,
  whatever role it had (`readded`). Approver rights are never given by the sync.
- **A membership in any other status**, such as Pending - Remove, is left as it is.
- **Each member added or brought back** becomes an Active user of the project's Active allocations
  (`add_project_user_to_allocations`, which signals `allocation_activate_user`).

A group member is skipped, and listed in the result, when:

- the directory (`LDAP_USER_SEARCH_*`) has no account for them (`skipped`), such as a username read
  wrongly from the group;
- their Active Directory account is disabled, as it is for most people no longer at the institution:
  under `disabled_removed` if their membership is marked Removed, otherwise under `disabled`. Most of the
  Removed ones were removed by `remove_disabled_project_users` (below), which leaves Grouper groups alone,
  so they're listed every night while they're still in the group. On a directory with no
  `userAccountControl` attribute, nobody counts as disabled.

The nightly sync remembers what the directory said about each username for an hour, in Django's cache,
so someone in many groups is looked up once a night, and each batch asks over one LDAP connection
(`utils.DirectoryLookup`). The add-from-group view always asks the directory afresh.

`sync_all_project_users_from_external()` doesn't sync the projects itself. It queues the projects that
have a group, apart from Archived ones, in batches, as a django-q chain: one batch task at a time, each
with its own 300-second time limit, so the queue isn't flooded and a slow batch fails only its own
projects. A project whose sync fails is listed under `failed`, and the others carry on. The chain ends
with `summarise_project_user_sync`, whose result has the run's `added`, `readded`, `skipped`, `disabled`,
`disabled_removed` and `failed`, per project as `<title> (#<pk>)`; `not_synced`, the projects a batch was
given but didn't sync, with the reason (deleted, or no group any more); and `batches_not_reported`. All of the run's tasks
share a group: a random id for that run, 32 hex digits like a django-q task id, which the scheduled task's
result gives as `group`. When the summary has to wait
for a batch's result to be saved, it runs again a minute later, leaving a `scheduled:` result in the
group, so the run's summary is the latest `summarise_project_user_sync` task there.

Set the number of projects in each batch in `local_settings.py`; it must be a whole number of at least 1:

```python
USER_MANAGEMENT_SYNC_BATCH_SIZE = 25  # the default
```

## Removing Members With Disabled Accounts

`user_management.tasks.remove_disabled_project_users(apply=False, max_removals=25, project_attribute=None,
project_attribute_value=None)` marks Removed
the project memberships of people whose Active Directory accounts are disabled: Active members of
projects that aren't Archived, with their memberships of that project's allocations. It also marks
Removed a disabled person's allocation memberships on projects they were never a member of, or were
removed from. It sends no signal, so their Grouper groups are left alone and no ticket is filed. The
sync above won't add them back while their accounts are disabled; if an account is enabled again and
its owner is still in the group, the sync brings them back. The plan is `docs/disabled-accounts-plan.md`.

- **PIs are never removed**, only listed with their projects' enabled Managers.
- **A removed Manager** is listed with the project's remaining enabled approvers (its PI, if
  enabled, and other Managers), and a project left with none is listed too.
- **`apply=False`**, the default, changes nothing and reports what it would do.
- **`project_attribute`, `project_attribute_value`** limit all of it, PIs and stray allocation
  memberships included, to projects whose attribute of that name has that value (ignoring case and
  surrounding spaces). Without them, every project that isn't Archived is covered. An attribute no
  project has covers nothing.
- **`max_removals`**: a run that would remove more memberships than this removes none, and reports
  them as held. It guards against a bad directory read making many accounts look disabled.

Run it daily from a django-q Schedule, with kwargs such as `apply=True, max_removals=25,
project_attribute="users_managed", project_attribute_value="Yes", _acting_user="<service account>"`; `_acting_user` (coldfront-utils' task context) names the account
history records the changes as, and must exist in ColdFront.

The result's keys are read by tufts_local's alerts, so they're kept stable:

| Key | What it holds |
|---|---|
| `message` | `dry run:...`, `held:...` or `removed:...`, with counts |
| `applied`, `held` | whether changes were made; whether the cap stopped them |
| `scope` | `{project_attribute, project_attribute_value}` the run was limited by, or null for every project |
| `removal_count`, `max_removals` | memberships to remove (members, Managers and stray allocation memberships), and the cap |
| `members_removed` | `{project_pk, project, username}` per member who isn't a Manager |
| `managers_removed` | the same, plus `remaining_approvers` |
| `projects_without_approver` | `{project_pk, project}` |
| `disabled_pis` | `{project_pk, project, username, enabled_managers}`, one per project |
| `allocation_memberships_removed` | `{project_pk, project, username, allocations}` |

In a dry run or a held run, the lists say what would be removed.

## Admin Groups

With `MANAGE_GROUPS_AT_PROJECT_LEVEL=True`, a project can also have an **Admin Group** project
attribute. Its PI and its Active Managers are kept in that group, as well as in the project's group;
other members are only in the project's group. A project without the attribute is unaffected. The
attribute type is created by this plugin's migration, named by `ADMIN_GROUP_ATTRIBUTE_NAME`
(default `Admin Group`).

- **Adding someone, changing their role or status, or changing the PI** queues
  `user_management.tasks.sync_project_user_admin_group(project_pk, username)`, which adds an admin
  and removes anyone else. Someone who's an admin of another Active project with the same Admin
  Group stays in it.
- **Setting a project's Admin Group** queues `user_management.tasks.sync_project_admin_group(project_pk)`,
  which adds the PI and Managers. Members who aren't admins are listed in its result, not removed.
- **`sync_project_users_from_external`** lists Admin Group members who aren't admins as
  `admin_group_extras`. It never makes anyone a Manager, since that role gives approver rights.

ColdFront sends no signal when a role or the PI changes, so these follow saves of `ProjectUser`,
`Project` and `ProjectAttribute`. The plan is `docs/admin-group-plan.md`.

## Implementing a New Client

To implement a new user management client, follow these steps:

1. Create a new Python module for your client that implements the `UserManagementClient` protocol in your module, 
providing methods for managing user groups and permissions.
2. Update the `USER_MANAGEMENT_CLIENT_PATH` setting in your ColdFront configuration to point to your new client module.

## Running the Tests

The tests run under pytest with ColdFront's settings plus this plugin's
(`user_management/tests/settings.py`), and use an in-memory stand-in for the group service
(`user_management/tests/helpers.py`), so they need no Grouper or LDAP server. The `ldap` extra
is needed because the plugin imports ColdFront's LDAP user search.

```
uv sync --extra ldap
uv run pytest
```

## Additional Information
## Relevant Signals
Coldfront uses emits signals to notify plugins of certain events. The User Management Plugin connects to several signals to manage user group membership based on project and allocation events. These include:
- `project_activate_user`
- `allocation_activate_user`
- `project_remove_user`
- `allocation_remove_user`
- `project_archive` (if configured to remove users on project archive)
These signals trigger tasks to add or remove users from groups as needed.

### ProjectAddUsersView#POST
the `project_activate_user` signal. 
The ProjectAddUsersView in the core project sends the signal when users are added to 
a project ("Active" or "New" state). Also sends `allocation_activate_user` for each selected active allocation in the project.

### ProjectRemoveUsersView#POST
sends the `project_remove_user` signal for each user removed from an "Active" or "New" project.
also sends `allocation_remove_user` for each "Active" user in  "Active", "New", or "Renewal Requested" allocations in the project.
You cannot remove the PI from a project.

### AllocationDetailView#POST
sends `allocation_activate`, then `allocation_activate_user` signal for all allocation users when the allocation moves from any state that is not
"Active" ("Removed", "Error", "PendingEULA", "DeclinedEula") to "Active".
sends the `allocation_disable`, then `allocation_remove_user` signal for all allocation users when the allocation moves to "Denied" or "Revoked"

### AllocationEULAView#POST
sends the `allocation_activate_user` signal for the allocation user when they accept the EULA

## AllocationAddUsersView#POST
sends the `allocation_activate_user` signal for each user added to an allocation in the "
"Active" state.

## AllocationRemoveUsersView#POST
remove "Removed" and "Error" users from "Active", "New", or "Renewal Requested" allocations
`allocation_remove_user` signal is sent for each user removed from the allocation.

## AllocationRenewView#POST
on the form, the user can choose to remove users from the allocation only, or from the project and all allocations.
in both cases, the `allocation_remove_user` signal is sent for each user removed from the allocation.

### ProjectArchiveProjectView
ProjectArchiveProjectView is a view that archives a project and sends the `project_archive` signal.


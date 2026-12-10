# Plan: a scheduled task that removes disabled accounts from projects

Status: 2026-12-10. Change 1 (the task) built on branch `remove-disabled-accounts`, not merged; the
tufts_local alert source not started.

## Goal

People whose directory (Active Directory) accounts are disabled, which at Tufts mostly means they're
no longer at the university, stop being members of ColdFront projects. Today they stay until someone
removes them by hand. On 2026-12-10, p01 had about 360 such people on storage projects alone, most of
them also still in the projects' Grouper groups.

The Grouper sync (`sync_project_users_from_external`) already skips disabled accounts, and never
re-adds anyone with a membership of any status, so a removal made by this task lasts.

## Decided (2026-12-10)

- **ColdFront only.** The task marks memberships Removed and sends no ColdFront signal: no
  `project_remove_user` or `allocation_remove_user`, so no removal from the project's Grouper group
  and no ticketing notice to the project. People stay in Grouper groups; a disabled account can't
  sign in, and the sync won't bring them back.
- **Immediately.** Anyone disabled when the task runs is removed. No grace period, and so no record
  of when an account was first seen disabled.
- **Every project that isn't Archived.** Active and New projects, whatever their allocations.
- **Managers (approvers) are removed, and reported**, more visibly than in a task result (see
  "Reporting"). At Tufts the PI also has a Manager row; that row is the PI's, and is left alone.
- **PIs are reported only**, never removed. Their projects need a new PI or archiving, which is a
  person's decision.
- **Reported through the alerts page only**, no email.
- **Active members only** are candidates. Other statuses, such as Pending Remove, are left alone.
- **History names a service account**, passed by the Schedule as `_acting_user` (coldfront-utils' task context); it must exist in ColdFront.
- **Stray allocation memberships are cleared too**: a disabled person's AllocationUsers (not
  Removed) on allocations of projects they were never a member of, or were removed from, are set
  to Removed, as `fix_removed_members_on_allocations.py` did by hand.
  Only for disabled accounts; enabled people's strays are left to that script.

## What the task does

`user_management.tasks.remove_disabled_project_users(apply=False, max_removals=25)`:

1. **Candidates.** ProjectUsers with status Active on projects whose status isn't Archived. The PI is never a candidate, nor is the PI's own Manager row.
2. **Look them up in batches.** One directory search per batch of about 100 distinct usernames:
   `(&(|(sAMAccountName=a)(sAMAccountName=b)...)(userAccountControl:1.2.840.113556.1.4.803:=2))`,
   escaped with `escape_filter_chars`, which returns only the disabled ones. Thousands of members
   take a few dozen searches, not thousands. On a directory without `userAccountControl`, nobody is
   disabled, as in `directory_account_disabled`. Built beside `directory_account_disabled` in
   `utils.py`, using the same `LDAPUserSearch` connection and username attribute.
3. **Remove.** For each disabled candidate, in one transaction per membership: the ProjectUser and
   their AllocationUsers on that project's allocations (any status but Removed) set to Removed,
   saved, so history names the acting user (a Schedule passes `_acting_user`).
4. **Stray allocation memberships.** AllocationUsers (not Removed) of disabled people, on
   allocations of non-Archived projects they were never a member of or were removed from, set to
   Removed, and listed under `allocation_memberships_removed`. They're found with the same batch
   lookup: the usernames of all such AllocationUsers join the candidates' usernames. They count
   towards `max_removals`.
5. **Report.** A `build_task_result` result (see "Reporting") that names, per project, who was
   removed (or would be), with Managers apart from other members, and lists disabled PIs.

Running it twice is harmless: the second run finds nothing to remove.

### Side effects of the saves

Each removal is a `save()`, so that simple_history records it, and so the existing save receivers
run, as they did for the removals made by hand on 2026-12-10:

- tufts_local's `queue_approver_tags` updates Starfish's Approver tags when a Manager is removed;
- user_management's Admin Group sync takes a removed Manager out of the project's Admin Group, for
  projects that have one. This is the one Grouper change the task can cause.

Avoiding them would take a queryset `update()`, which also skips history; not worth it.

## Managers and PIs

- **A disabled Manager** is removed like any other member, and listed under `managers_removed`,
  per project, with the project's remaining enabled approvers: its PI, if enabled, and any other
  Active Managers. A project left with **no enabled approver** (its PI disabled too, and no other
  Manager) is listed under `projects_without_approver`, since nobody can approve its requests.
- **A disabled PI** stays, and is listed under `disabled_pis` with each of their projects and the
  project's enabled Active Managers, the likeliest new PIs. Listed every run until someone acts.
- Finding "enabled approvers" needs the directory state of the PI and the other Managers too, so
  they go into the same batch lookup as the candidates.

## Reporting

The task's result is stored by django-q, but nobody reads task results unprompted. So:

- **An alert source in tufts_local** (`tufts_local/alerts.py`, like the review alerts) reads the
  latest successful run of `user_management.tasks.remove_disabled_project_users` from django-q's
  task table, by name, so neither plugin imports the other. Its alerts, for staff:
  - **Warning, one per disabled PI**: "PI's account is disabled: <project>", linking to the
    project. It stays while the latest run still lists them.
  - **Warning, one per project without an enabled approver**, linking to the project.
  - **Info, Managers removed by the last run**, acknowledgeable, linking to the projects.
- The result's shape is fixed (keys above), and documented in the README, since another plugin
  reads it.

## Guards

- **`apply=False` by default**: a dry run reports what it would do and changes nothing.
- **`max_removals`**: if a run would remove more memberships than this, it removes none and reports
  them all. Protects against a bad directory read making many accounts look disabled. The first
  real run sets it high once (see Rollout).
- **Accounts the directory doesn't know** aren't touched; the search only returns disabled accounts
  it finds.

## Settings and schedule

No new settings. The schedule is added by hand in the Django admin on each host, like the others
(django-q `Schedule`, daily), with its kwargs, e.g. `apply=True, max_removals=25,
_acting_user="..."`. A Schedule added by hand isn't in the playbook, so `restore-db.yml` copies it
to s01 with the data, and disables it there.

## Changes

1. **Dependency** (own commit): `coldfront-utils` from git, for `acting_as` and `build_task_result`.
   The fork pins it for all plugins (v0.5.0 today, which has both).
2. **Tests first** (`user_management/tests/test_remove_disabled_accounts.py`), with a fake directory:
   - a disabled member of an Active project is removed, with their allocation memberships on it;
   - an enabled member, a member of an Archived project, and a disabled PI are left alone; the PI is
     reported;
   - the dry run changes nothing and reports the same;
   - more than `max_removals` removes nothing and says why;
   - a second run does nothing;
   - the batch search: usernames escaped, batches of the right size, no search without the
     attribute in the schema;
   - history records the Schedule's `_acting_user`;
   - a disabled person's AllocationUser on a project they were never a member of, or were removed
     from, is set to Removed; an enabled person's is left alone;
   - a Pending Remove member is left alone.
   - a disabled Manager is removed and listed with the project's remaining enabled approvers; the
     PI's own Manager row isn't touched;
   - a project whose PI is disabled and whose only Manager is removed is listed without an approver;
   - a disabled PI is listed with their projects' enabled Managers.
3. **The task and the batch lookup**, then README.
4. **tufts_local alert source** (tufts-coldfront-plugins, its own branch and tests), reading the
   result.
5. **Deploy**: merge both, relock the fork (`--upgrade-package coldfront-user-management-plugin
   --upgrade-package tufts-coldfront-plugins`). The alert source shows nothing until the task has
   run, so either can deploy first.

## Rollout

1. s01: run once by hand as a dry run (`async_task` with `apply=False`) and compare with
   coldfront-ansible's `storage_users_ad_report.py` output.
2. p01: dry run; review the list, especially Managers and anyone on a project with few members.
3. p01: one real run with `max_removals` raised to cover it.
4. p01: add the daily schedule at the normal cap.

## Still to settle

- The service account's username, for the Schedule's `_acting_user`.

## Follow-up: don't add disabled accounts in the first place

After this task, stop disabled accounts being added at all, so the task has less to clean up. The
Grouper sync and the superuser "add group members" view already refuse them (2026-12-10). Still to
look at, each a separate change:

- ColdFront's project add-users search (`ProjectAddUsersView`), whose LDAP search results include
  disabled accounts;
- allocation add-users, which offers the project's members, so it follows from the above;
- account_signup's requests, and tufts_local's legacy import.

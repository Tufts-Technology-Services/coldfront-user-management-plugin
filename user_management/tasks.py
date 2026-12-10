import logging

from coldfront_utils.tasks import build_task_result
from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Exists, OuterRef, Q

from coldfront.core.allocation.models import Allocation, AllocationUser, AllocationUserStatusChoice
from coldfront.core.allocation.utils import set_allocation_user_status_to_error
from coldfront.core.project.models import Project, ProjectAttribute, ProjectUser, ProjectUserStatusChoice

from user_management import utils
from user_management.constants import ADMIN_GROUP_ATTRIBUTE_NAME, UNIX_GROUP_ATTRIBUTE_NAME

logger = logging.getLogger(__name__)


def add_allocation_user_to_group(user_pk):
    """
    Adds the user to all groups defined in the allocation's attributes. The name of the attribute
    that contains the groups is defined in the settings as 'UNIX_GROUP_ATTRIBUTE_NAME', defaulting to 'ad_group'.
    If the allocation is not active or the user status is not active, the function will log a warning and return.
    If the allocation does not have any groups defined, the function will log an info message and return.
    On error, the allocation user's status will be set to 'Error'.
    """

    allocation_user = AllocationUser.objects.get(pk=user_pk)
    if allocation_user.allocation.status.name != "Active":
        logger.warning("Allocation is not active. Will not add user")
        return {"message": f"Allocation is not active. {allocation_user.user.username} not added."}

    if allocation_user.status.name != "Active":
        logger.warning("Allocation user status is not 'Active'. Will not add user.")
        return {}

    groups = set(allocation_user.allocation.get_attribute_list(UNIX_GROUP_ATTRIBUTE_NAME))
    logger.debug("DEBUG: groups from allocation attribute '%s': %s", UNIX_GROUP_ATTRIBUTE_NAME, groups)
    if len(groups) == 0:
        logger.info("Allocation does not have any groups. Nothing to add")
        return {"message": f"Allocation does not have any groups. {allocation_user.user.username} not added."}
    logger.debug(
        "DEBUG: calling add_user_to_group_set for user %s and groups %s", allocation_user.user.username, groups
    )
    return utils.add_user_to_group_set(
        allocation_user.user.username,
        groups,
        error_callback=set_allocation_user_status_to_error,
        callback_args=(allocation_user.pk,),
    )  # for allocation: set_allocation_user_status_to_error(user_pk) on error


def add_project_user_to_group(user_pk):
    """
    Adds the user to all groups defined in the project's attributes. The name of the attribute
    that contains the groups is defined in the settings as 'UNIX_GROUP_ATTRIBUTE_NAME', defaulting to 'ad_group'.
    If the project is not active or the user status is not active, the function will log a warning and return.
    If the project does not have any groups defined, the function will log an info message and return.
    On error, the project user's status will be set to 'Error'.
    """
    project_user = ProjectUser.objects.get(pk=user_pk)
    if project_user.project.status.name != "Active":
        logger.warning("Project is not active. Will not add user")
        return {"message": f"Project is not active. {project_user.user.username} not added."}

    if project_user.status.name != "Active":
        logger.warning("Project user status is not 'Active'. Will not add user.")
        return {"message": f"Project user status is not 'Active'. {project_user.user.username} not added."}

    groups = utils.get_project_attribute_values_set(project_user.project, UNIX_GROUP_ATTRIBUTE_NAME)
    if len(groups) == 0:
        logger.info("Project does not have any groups. Nothing to add")
        return {"message": f"Project does not have any groups. {project_user.user.username} not added."}

    return utils.add_user_to_group_set(
        project_user.user.username,
        groups,
        error_callback=utils.set_project_user_status_to_pending,
        callback_args=(project_user.pk,),
    )


def add_project_user_to_allocations(user_pk, allocation_pks=None):
    """
    Adds the project user to the project's active allocations: all of them, or those in
    `allocation_pks`. This is necessary when group membership is managed at the project level.

    Allocations the user is already Active on are skipped. ColdFront signalled
    allocation_activate_user when they were activated there, and Allocation.add_user() signals
    again even when nothing changes, so adding them again would repeat everything that signal
    triggers, such as the storage plugin's folder creation.
    """
    project_user = ProjectUser.objects.get(pk=user_pk)
    username = project_user.user.username
    logger.info("Adding user %s to active allocations in project %s", username, project_user.project.title)
    allocations = Allocation.objects.filter(project=project_user.project, status__name="Active")
    if allocation_pks is not None:
        allocations = allocations.filter(pk__in=allocation_pks)
    already_active = set(
        AllocationUser.objects.filter(
            user=project_user.user, allocation__in=allocations, status__name="Active"
        ).values_list("allocation_id", flat=True)
    )
    added = []
    for alloc in allocations.exclude(pk__in=already_active).iterator():
        logger.debug("Adding user %s to allocation %s", username, alloc.pk)
        alloc.add_user(project_user.user)
        added.append(alloc.pk)
    return {
        "message": f"Added {username} to allocations {added or 'none'}; "
        f"already active on {sorted(already_active) or 'none'}."
    }


def remove_allocation_user_from_group(user_pk):
    """
    Removes the user from all groups defined in the allocation's attributes. The name of the attribute
    that contains the groups is defined in the settings as 'UNIX_GROUP_ATTRIBUTE_NAME', defaulting to 'ad_group'.
    If the allocation is not active or pending, or if the user status is not 'Removed', the function will log a warning and return.
    If the allocation does not have any groups defined, the function will log an info message and return.
    The user will only be removed from groups they do not belong to in other active allocations.
    On error, the allocation user's status will be set to 'Error'.
    """
    allocation_user = AllocationUser.objects.get(pk=user_pk)
    # check allocation status
    if allocation_user.allocation.status.name not in [
        "Active",
        "Pending",
        "Inactive (Renewed)",
    ]:
        logger.warning("Allocation is not active or pending. Will not remove user from group")
        return {"message": f"Allocation is not active or pending. {allocation_user.user.username} not removed."}
    # check allocation user status
    if allocation_user.status.name != "Removed":
        logger.warning("Allocation user status is not 'Removed'. Will not remove user from group.")
        return {"message": f"Allocation user status is not 'Removed'. {allocation_user.user.username} not removed."}

    groups = allocation_user.allocation.get_attribute_list(UNIX_GROUP_ATTRIBUTE_NAME)
    if len(groups) == 0:
        logger.info("Allocation does not have any groups. Nothing to remove")
        return {"message": f"Allocation does not have any groups. {allocation_user.user.username} not removed."}

    # Ensure we don't remove the user from groups they belong to in other active allocations.
    other_groups = utils.collect_other_allocation_user_groups(
        allocation_user.user, UNIX_GROUP_ATTRIBUTE_NAME, allocation_user.allocation.pk
    )

    group_diff = set(groups).difference(other_groups)

    if len(group_diff) == 0:
        logger.info(
            "No groups to remove. User may belong to these groups in other active allocations: %s",
            set(groups).intersection(other_groups),
        )
        return {
            "message": f"No groups to remove user from. {allocation_user.user.username} may belong to these groups in other active allocations: {set(groups).intersection(other_groups)}"
        }

    return utils.remove_user_from_group_set(
        allocation_user.user.username,
        group_diff,
        error_callback=set_allocation_user_status_to_error,
        callback_args=(allocation_user.pk,),
    )  # for allocation: set_allocation_user_status_to_error(user_pk) on error


def remove_project_user_from_group(user_pk):
    """
    Removes the user from all groups defined in the project's attributes. The name of the attribute
    that contains the groups is defined in the settings as 'UNIX_GROUP_ATTRIBUTE_NAME', defaulting to 'ad_group'.
    If the project is archived, the function will log a warning and return.
    If the user status is not 'Removed', the function will log a warning and return.
    If the project does not have any groups defined, the function will log an info message and return.
    The user will only be removed from groups they do not belong to in other active projects.
    On error, the project user's status will be set to 'Error'.
    """
    project_user = ProjectUser.objects.get(pk=user_pk)
    if project_user.project.status.name in [
        "Archived",
    ]:
        logger.warning("Project is archived. Will not remove user from group")
        return {"message": f"Project is archived. {project_user.user.username} not removed."}

    if project_user.status.name != "Removed":
        logger.warning("Project user status is not 'Removed'. Will not remove user from group.")
        return {"message": f"Project user status is not 'Removed'. {project_user.user.username} not removed."}
    groups = utils.get_project_attribute_values_set(project_user.project, UNIX_GROUP_ATTRIBUTE_NAME)
    if len(groups) == 0:
        logger.info("Project does not have any groups. Nothing to remove")
        return {"message": f"Project does not have any groups. {project_user.user.username} not removed."}

    # Ensure we don't remove the user from groups they belong to in other active projects.
    other_groups = utils.collect_other_project_user_groups(
        project_user.user, UNIX_GROUP_ATTRIBUTE_NAME, project_user.project.pk
    )
    group_diff = groups.difference(other_groups)

    if len(group_diff) == 0:
        logger.info(
            "No groups to remove. User may belong to these groups in other active or new projects: %s", other_groups
        )
        return {
            "message": f"No groups to remove for user {project_user.user.username}. User may belong to these groups in other active or new projects: {other_groups}"
        }

    return utils.remove_user_from_group_set(
        project_user.user.username,
        group_diff,
        error_callback=utils.set_project_user_status_to_pending,
        callback_args=(project_user.pk,),
    )


def remove_all_project_users_from_groups(project_pk):
    """
    Removes all users from all groups defined in the project's attributes. The name of the attribute
    that contains the groups is defined in the settings as 'UNIX_GROUP_ATTRIBUTE_NAME', defaulting to 'ad_group'.
    This function is typically called when a project is archived.
    The user will only be removed from groups they do not belong to in other active projects.
    On error, the project user's status will be set to 'Error'.
    """
    project = Project.objects.get(pk=project_pk)
    if project.status.name != "Archived":
        logger.warning("Project is not archived. Will not remove users from groups")
        return {"message": "Project is not archived. Users not removed from groups."}

    groups = utils.get_project_attribute_values_set(project, UNIX_GROUP_ATTRIBUTE_NAME)
    if len(groups) == 0:
        logger.info("Project does not have any groups. Nothing to remove")
        return {"message": "Project does not have any groups. Users not removed from groups."}

    project_users = ProjectUser.objects.filter(project__pk=project_pk)
    for project_user in project_users:
        # Ensure we don't remove the user from groups they belong to in other active projects.
        other_groups = utils.collect_other_project_user_groups(project_user.user, UNIX_GROUP_ATTRIBUTE_NAME, project_pk)
        group_diff = set(groups).difference(other_groups)

        if len(group_diff) == 0:
            logger.info(
                "No groups to remove for user %s. User may belong to these groups in other active or new projects: %s",
                project_user.user.username,
                other_groups,
            )
            continue
        utils.remove_user_from_group_set(
            project_user.user.username,
            group_diff,
            error_callback=utils.set_project_user_status_to_pending,
            callback_args=(project_user.pk,),
        )

    # remove PI from project groups as well
    pi_user = project.pi
    other_groups = utils.collect_other_project_user_groups(pi_user, UNIX_GROUP_ATTRIBUTE_NAME, project_pk)
    group_diff = set(groups).difference(other_groups)
    if len(group_diff) == 0:
        logger.info(
            "No groups to remove for PI %s. User may belong to these groups in other active or new projects: %s",
            pi_user.username,
            other_groups,
        )
        return
    utils.remove_user_from_group_set(pi_user.username, group_diff)


def sync_project_users_from_external(project_pk):
    """
    Sync all users and groups with the external system. This is a potentially long-running task that should be run asynchronously.
    """
    project = Project.objects.get(pk=project_pk)
    groups = utils.get_project_attribute_values_set(project, UNIX_GROUP_ATTRIBUTE_NAME)
    if len(groups) == 0:
        logger.info("Project does not have any groups. Nothing to sync")
        return
    if len(groups) > 1:
        logger.warning(
            "Project has multiple groups defined. This is not supported. Will sync users from the first group only: %s",
            groups,
        )
    group = list(groups)[0]
    usernames = set()
    client = utils.get_client()
    if not client.group_exists(group):
        logger.warning("Group %s does not exist in external system. Skipping group.", group)
    else:
        group_members = client.get_group_members(group)
        usernames.update(group_members)

    if None in usernames:
        # the client gives None for a member whose username it couldn't read
        logger.warning("Group %s has members whose username couldn't be read. Skipping them.", group)
        usernames.discard(None)

    memberships = ProjectUser.objects.filter(project__pk=project_pk).values_list("user__username", "status__name")
    # a Removed member who's still in the group, and whose account is enabled, is brought back: ColdFront
    # should match who has access. Any other membership, such as one pending removal, is left alone.
    removed_members = {username for username, status in memberships if status == "Removed"}
    present = {username for username, status in memberships if status != "Removed"}
    present.add(project.pi.username)  # ensure PI is included in project users
    missing_users = usernames - present
    added, readded, skipped, disabled = [], [], [], []
    for username in sorted(missing_users):
        logger.info(
            "User %s is a member of project group(s) but not a current project member. Making them one.",
            username,
        )
        try:
            project_user = utils.create_project_user_from_username(username, project)
        except utils.UserNotInDirectoryError:
            # e.g. a username parsed wrongly from Grouper, or someone who has left: not a ColdFront user to make
            logger.warning("Group %s lists %s, whom the directory doesn't know. Not adding them.", group, username)
            skipped.append(username)
        except utils.UserAccountDisabledError:
            # someone no longer at the institution, still in the group: report them, don't make them a member
            logger.warning("Group %s lists %s, whose account is disabled. Not adding them.", group, username)
            disabled.append(username)
        else:
            (readded if username in removed_members else added).append(username)
            # every Active member is a user of the project's Active allocations
            add_project_user_to_allocations(project_user.pk)
    # reported, never acted on: making someone a Manager gives them approver rights
    admin_group_extras = admin_group_members_who_arent_admins(project, client)
    return {
        "message": (
            f"Added {len(added)} and brought back {len(readded)} of group {group}'s members to {project.title}; "
            f"skipped {len(skipped)} the directory doesn't know and {len(disabled)} with disabled accounts."
        ),
        "added": added,
        "readded": readded,
        "skipped": skipped,
        "disabled": disabled,
        "admin_group_extras": admin_group_extras,
    }


def sync_all_project_users_from_external():
    """
    Sync all users and groups for all projects with the external system.

    The result names, per project title, the members added, those brought back, those skipped because
    the directory doesn't know them, and those skipped because their accounts are disabled. Projects
    with none are left out.
    """
    added, readded, skipped, disabled = {}, {}, {}, {}
    for project in Project.objects.all():
        result = sync_project_users_from_external(project.pk)
        if not result:
            continue
        if result["added"]:
            added[project.title] = result["added"]
        if result["readded"]:
            readded[project.title] = result["readded"]
        if result["skipped"]:
            skipped[project.title] = result["skipped"]
        if result["disabled"]:
            disabled[project.title] = result["disabled"]
    added_count = sum(len(usernames) for usernames in added.values())
    readded_count = sum(len(usernames) for usernames in readded.values())
    skipped_count = sum(len(usernames) for usernames in skipped.values())
    disabled_count = sum(len(usernames) for usernames in disabled.values())
    return {
        "message": (
            f"Added {added_count} and brought back {readded_count} external group members across all projects; "
            f"skipped {skipped_count} the directory doesn't know and {disabled_count} with disabled accounts."
        ),
        "added": added,
        "readded": readded,
        "skipped": skipped,
        "disabled": disabled,
    }


def sync_project_users_to_allocations(allocation_id):
    """
    Adds the project's active users to a newly activated allocation. Only to that allocation:
    the project's other allocations already have their users.
    """
    allocation = Allocation.objects.get(id=allocation_id)
    pusers = ProjectUser.objects.filter(
        project=allocation.project, status=ProjectUserStatusChoice.objects.get(name="Active")
    )
    for u in pusers:
        add_project_user_to_allocations(u.id, allocation_pks=[allocation_id])


def admin_group_skip_reason(project) -> str | None:
    """Why the project's Admin Group is left alone, or None: it has none, or the project isn't Active."""
    if not utils.get_admin_groups(project):
        return f"Project {project.pk} has no {ADMIN_GROUP_ATTRIBUTE_NAME}. Nothing to do."
    if project.status.name != "Active":
        return f"Project {project.pk} is {project.status.name}, not Active. Its {ADMIN_GROUP_ATTRIBUTE_NAME} is left as it is."
    return None


def sync_project_user_admin_group(project_pk, username):
    """Make one user's membership of the project's Admin Group match whether they're an admin of it.

    An admin (the PI or an Active Manager, utils.is_project_admin) is added; anyone else is removed,
    unless they're an admin of another Active project with the same Admin Group. A project with no
    Admin Group, or one that isn't Active, is left alone. Safe to run twice. A failure in Grouper
    raises, so the task shows among the failed tasks.
    """
    project = Project.objects.get(pk=project_pk)
    skipped = admin_group_skip_reason(project)
    if skipped:
        return {"message": skipped, "added": [], "removed": []}

    admin_groups = utils.get_admin_groups(project)
    user = User.objects.get(username=username)
    client = utils.get_client()
    added, removed = [], []
    if utils.is_project_admin(project, user):
        for group in sorted(admin_groups):
            if client.group_exists(group) and client.user_in_group(username, group):
                continue
            # creates the group in Grouper if it isn't there yet
            utils._add_user_to_group(username, group, client)
            added.append(group)
    else:
        kept = utils.collect_other_project_admin_groups(user, project.pk)
        for group in sorted(admin_groups - kept):
            if client.group_exists(group) and client.user_in_group(username, group):
                utils._remove_user_from_group(username, group, client)
                removed.append(group)

    message = f"{username}: added to [{', '.join(added)}], removed from [{', '.join(removed)}]."
    logger.info(message)
    return {"message": message, "added": added, "removed": removed}


def project_admin_usernames(project) -> set[str]:
    """The usernames that belong in the project's Admin Group: its PI and Active Managers."""
    managers = ProjectUser.objects.filter(project=project, role__name="Manager", status__name="Active")
    return {project.pi.username} | set(managers.values_list("user__username", flat=True))


def admin_group_members_who_arent_admins(project, client) -> list[str]:
    """Members of the project's Admin Group who aren't its PI or an Active Manager, sorted."""
    members = set()
    for group in utils.get_admin_groups(project):
        if client.group_exists(group):
            members |= set(client.get_group_members(group))
    members.discard(None)  # the client gives None for a member whose username it couldn't read
    return sorted(members - project_admin_usernames(project))


def sync_project_admin_group(project_pk):
    """Add the project's PI and Active Managers to its Admin Group, and report members who aren't admins.

    Queued when a project's Admin Group attribute is set. Members who aren't admins are only reported,
    in "not_admins": removing them is someone's decision.
    """
    project = Project.objects.get(pk=project_pk)
    skipped = admin_group_skip_reason(project)
    if skipped:
        return {"message": skipped, "added": [], "not_admins": []}

    added = []
    for username in sorted(project_admin_usernames(project)):
        if sync_project_user_admin_group(project_pk, username)["added"]:
            added.append(username)
    not_admins = admin_group_members_who_arent_admins(project, utils.get_client())
    message = f"Added {len(added)} admins to project {project_pk}'s {ADMIN_GROUP_ATTRIBUTE_NAME}"
    if not_admins:
        message += f"; {len(not_admins)} members aren't admins and were left in it: {', '.join(not_admins)}"
    return {"message": message + ".", "added": added, "not_admins": not_admins}


def remove_disabled_project_users(apply=False, max_removals=25, project_attribute=None, project_attribute_value=None):
    """Mark Removed the project memberships of people whose directory accounts are disabled.

    Covers Active members of projects that aren't Archived, and with each, their memberships of that
    project's allocations. Also clears a disabled person's allocation memberships on projects they
    were never a member of, or were removed from. Sends no signal, so Grouper groups and tickets are
    left alone; each change is saved, so history records it, as the user acting (a schedule passes
    `_acting_user`).

    PIs are never removed, only listed with their projects' enabled Managers. A removed Manager is
    listed with the project's remaining enabled approvers, and a project left with none is listed
    too. `apply=False` changes nothing and reports what would change. A run that would remove more
    than `max_removals` memberships removes none and reports them, as held.

    `project_attribute` limits all of it to projects whose attribute of that name has the value
    `project_attribute_value` (compared ignoring case and surrounding spaces); without it, every
    project that isn't Archived is covered. An attribute no project has covers nothing.

    The result's keys are read by other plugins (tufts_local's alerts), so keep them: see the README.
    """
    live_projects = Project.objects.exclude(status__name="Archived")
    scope = None
    if project_attribute is not None:
        scope = {"project_attribute": project_attribute, "project_attribute_value": project_attribute_value}
        wanted = str(project_attribute_value).strip().lower()
        covered = {
            project_pk
            for project_pk, value in ProjectAttribute.objects.filter(
                proj_attr_type__name=project_attribute, project__in=live_projects
            ).values_list("project_id", "value")
            if str(value).strip().lower() == wanted
        }
        live_projects = live_projects.filter(pk__in=covered)
    members = list(
        ProjectUser.objects.filter(status__name="Active", project__in=live_projects)
        .select_related("user", "role", "project")
        .order_by("project_id", "user__username")
    )
    projects = list(live_projects.select_related("pi").order_by("pk"))
    # allocation memberships, not Removed, of people never a member of the allocation's project or removed from it
    membership = ProjectUser.objects.filter(project=OuterRef("allocation__project"), user=OuterRef("user"))
    strays = list(
        AllocationUser.objects.exclude(status__name="Removed")
        .filter(allocation__project__in=live_projects)
        .annotate(is_member=Exists(membership), removed_from_project=Exists(membership.filter(status__name="Removed")))
        .filter(Q(is_member=False) | Q(removed_from_project=True))
        .select_related("user", "allocation__project")
        .order_by("allocation__project_id", "user__username", "allocation_id")
    )

    usernames = {member.user.username for member in members}
    usernames |= {project.pi.username for project in projects}
    usernames |= {stray.user.username for stray in strays}
    disabled = utils.disabled_directory_accounts(usernames)

    managers = {}  # project pk -> its Active Managers' usernames, the PI's own row aside
    for member in members:
        if member.role.name == "Manager" and member.user_id != member.project.pi_id:
            managers.setdefault(member.project_id, []).append(member.user.username)

    def enabled_managers(project):
        return sorted(username for username in managers.get(project.pk, []) if username not in disabled)

    def described(project, username):
        return {"project_pk": project.pk, "project": project.title, "username": username}

    leaving = [
        member for member in members if member.user.username in disabled and member.user_id != member.project.pi_id
    ]
    members_removed, managers_removed, projects_without_approver = [], [], []
    for member in leaving:
        project = member.project
        if member.role.name != "Manager":
            members_removed.append(described(project, member.user.username))
            continue
        remaining = enabled_managers(project)
        if project.pi.username not in disabled:
            remaining = sorted(set(remaining) | {project.pi.username})
        managers_removed.append({**described(project, member.user.username), "remaining_approvers": remaining})
        without = {"project_pk": project.pk, "project": project.title}
        if not remaining and without not in projects_without_approver:
            projects_without_approver.append(without)

    disabled_pis = [
        {**described(project, project.pi.username), "enabled_managers": enabled_managers(project)}
        for project in projects
        if project.pi.username in disabled
    ]

    stray_groups = {}  # (project, username) -> [AllocationUser]
    for stray in strays:
        if stray.user.username in disabled:
            stray_groups.setdefault((stray.allocation.project, stray.user.username), []).append(stray)
    allocation_memberships_removed = [
        {**described(project, username), "allocations": [stray.allocation_id for stray in group]}
        for (project, username), group in stray_groups.items()
    ]

    removal_count = len(leaving) + len(stray_groups)
    held = removal_count > max_removals
    applied = apply and not held
    if applied:
        removed = ProjectUserStatusChoice.objects.get_or_create(name="Removed")[0]
        allocation_removed = AllocationUserStatusChoice.objects.get_or_create(name="Removed")[0]
        for member in leaving:
            with transaction.atomic():
                member.status = removed
                member.save()
                for allocation_user in AllocationUser.objects.filter(
                    allocation__project=member.project, user=member.user
                ).exclude(status__name="Removed"):
                    allocation_user.status = allocation_removed
                    allocation_user.save()
        for group in stray_groups.values():
            with transaction.atomic():
                for allocation_user in group:
                    allocation_user.status = allocation_removed
                    allocation_user.save()

    reason = (
        f"{len(members_removed)} members and {len(managers_removed)} Managers with disabled accounts, and "
        f"{len(allocation_memberships_removed)} stray allocation memberships; {len(disabled_pis)} projects with "
        f"disabled PIs, {len(projects_without_approver)} left without an enabled approver"
    )
    if not apply:
        state = "dry run"
    elif held:
        state = "held"
        reason = f"{removal_count} removals is more than max_removals ({max_removals}), so none made: {reason}"
    else:
        state = "removed"
    logger.info(f"remove_disabled_project_users {state}: {reason}")
    return build_task_result(
        state,
        reason,
        {
            "applied": applied,
            "scope": scope,
            "held": held,
            "removal_count": removal_count,
            "max_removals": max_removals,
            "members_removed": members_removed,
            "managers_removed": managers_removed,
            "projects_without_approver": projects_without_approver,
            "disabled_pis": disabled_pis,
            "allocation_memberships_removed": allocation_memberships_removed,
        },
    )

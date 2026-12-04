import logging

from django.db import transaction
from django.db.models.signals import post_save, pre_save
from django_q.tasks import async_chain, async_task

from coldfront.core.allocation.signals import allocation_activate, allocation_activate_user, allocation_remove_user
from coldfront.core.project.models import Project, ProjectAttribute, ProjectUser
from coldfront.core.project.signals import project_activate_user, project_archive, project_remove_user

from user_management.constants import ADMIN_GROUP_ATTRIBUTE_NAME

logger = logging.getLogger(__name__)


def init_signal_receivers(project_level=False, remove_on_archive=False):
    """
    Initialize signal receivers for user management.
    :param project_level: Boolean flag to determine if group management at the project or allocation level.
    :param remove_on_archive: Boolean flag to determine if users should be removed from groups on project archive.
    """

    # determines whether user groups are set at the 'Project' level or the 'Allocation' level.
    if project_level:  # project level
        logger.debug("Initializing project-level signal receivers for User Management...")
        # connect signals to project user management views
        project_activate_user.connect(
            activate_project_user, dispatch_uid="ump_activate_project_user_1"
        )  # dispatch_uid to avoid duplicate connections
        project_remove_user.connect(remove_project_user, dispatch_uid="ump_remove_project_user_1")
        # PIs and Managers in a project's Admin Group, for projects that have one
        connect_admin_group_receivers()

        allocation_activate.connect(sync_project_users, dispatch_uid="ump_sync_project_users_to_allocations_1")
        if remove_on_archive:
            logger.warning(
                "User Management is configured to remove users on project archive. This will remove all users from their groups when a project is archived."
            )
            project_archive.connect(remove_all_project_users, dispatch_uid="ump_archive_project_1")

    else:  # allocation level
        logger.debug("Initializing allocation-level signal receivers for User Management...")
        # connect signals to allocation user management views
        # once each: a dispatch_uid only stops the same uid connecting twice, so a receiver
        # connected under two uids runs twice, and queued its group task twice
        allocation_activate_user.connect(activate_allocation_user, dispatch_uid="ump_activate_allocation_user_1")
        allocation_remove_user.connect(remove_allocation_user, dispatch_uid="ump_remove_allocation_user_1")

        if remove_on_archive:
            logger.warning(
                "User Management is configured to remove users on project archive. This will remove all users from their groups when a project is archived."
            )
            project_archive.connect(remove_all_project_users, dispatch_uid="ump_archive_project")


def activate_allocation_user(sender, **kwargs):
    user_pk = kwargs.get("allocation_user_pk")
    async_task("user_management.tasks.add_allocation_user_to_group", user_pk)


def remove_allocation_user(sender, **kwargs):
    user_pk = kwargs.get("allocation_user_pk")
    async_task("user_management.tasks.remove_allocation_user_from_group", user_pk)


def activate_project_user(sender, **kwargs):
    user_pk = kwargs.get("project_user_pk")
    async_chain(
        [
            ("user_management.tasks.add_project_user_to_group", [user_pk]),
            ("user_management.tasks.add_project_user_to_allocations", [user_pk]),
        ]
    )


def remove_project_user(sender, **kwargs):
    user_pk = kwargs.get("project_user_pk")
    async_task("user_management.tasks.remove_project_user_from_group", user_pk)


def remove_all_project_users(sender, **kwargs):
    project_pk = kwargs.get("project_pk")
    async_task("user_management.tasks.remove_all_project_users_from_groups", project_pk)


def sync_project_users(sender, **kwargs):
    allocation_pk = kwargs.get("allocation_pk")
    async_task("user_management.tasks.sync_project_users_to_allocations", allocation_pk)


# --- the Admin Group (docs/admin-group-plan.md) ------------------------------------------------------
#
# ColdFront sends no signal when a project user's role changes or when a project's PI changes, so the
# Admin Group follows the models' saves. Each receiver queues a task once the save has committed, and
# only for a project with an Admin Group; the task decides what to change.


def project_has_admin_group(project_pk) -> bool:
    return ProjectAttribute.objects.filter(
        project_id=project_pk, proj_attr_type__name=ADMIN_GROUP_ATTRIBUTE_NAME
    ).exists()


def queue_project_user_admin_group_sync(project_pk, username):
    async_task(
        "user_management.tasks.sync_project_user_admin_group",
        project_pk,
        username,
        q_options={"task_name": f"sync_admin_group_{project_pk}_{username}", "group": "admin_group"},
    )


def note_project_user_before_save(sender, instance, raw=False, **kwargs):
    """Remember the role and status the row had, so the save after it can tell whether they changed."""
    if raw or instance.pk is None:
        instance._admin_group_before = None
        return
    instance._admin_group_before = sender.objects.filter(pk=instance.pk).values_list("role_id", "status_id").first()


def queue_admin_group_sync_for_project_user(sender, instance, created, raw=False, **kwargs):
    """A project user added, or their role or status changed: sync their Admin Group membership."""
    if raw:
        return
    if not created and getattr(instance, "_admin_group_before", None) == (instance.role_id, instance.status_id):
        return
    if not project_has_admin_group(instance.project_id):
        return
    project_pk, username = instance.project_id, instance.user.username
    transaction.on_commit(lambda: queue_project_user_admin_group_sync(project_pk, username))


def note_project_pi_before_save(sender, instance, raw=False, **kwargs):
    if raw or instance.pk is None:
        instance._admin_group_old_pi = None
        return
    instance._admin_group_old_pi = sender.objects.filter(pk=instance.pk).values_list("pi__username", flat=True).first()


def queue_admin_group_sync_for_new_pi(sender, instance, created, raw=False, **kwargs):
    """The PI changed: sync the old PI's membership (they may still be a Manager) and the new PI's."""
    old_pi = getattr(instance, "_admin_group_old_pi", None)
    if raw or created or old_pi is None or old_pi == instance.pi.username:
        return
    if not project_has_admin_group(instance.pk):
        return
    project_pk, new_pi = instance.pk, instance.pi.username
    for username in (old_pi, new_pi):
        transaction.on_commit(lambda username=username: queue_project_user_admin_group_sync(project_pk, username))


def queue_admin_group_backfill(sender, instance, raw=False, **kwargs):
    """A project's Admin Group set or changed: add its PI and Managers, and report anyone else in it."""
    if raw or instance.proj_attr_type.name != ADMIN_GROUP_ATTRIBUTE_NAME:
        return
    project_pk = instance.project_id
    transaction.on_commit(
        lambda: async_task(
            "user_management.tasks.sync_project_admin_group",
            project_pk,
            q_options={"task_name": f"sync_admin_group_{project_pk}", "group": "admin_group"},
        )
    )


ADMIN_GROUP_RECEIVERS = [
    (pre_save, note_project_user_before_save, ProjectUser, "ump_admin_group_project_user_before"),
    (post_save, queue_admin_group_sync_for_project_user, ProjectUser, "ump_admin_group_project_user"),
    (pre_save, note_project_pi_before_save, Project, "ump_admin_group_project_pi_before"),
    (post_save, queue_admin_group_sync_for_new_pi, Project, "ump_admin_group_project_pi"),
    (post_save, queue_admin_group_backfill, ProjectAttribute, "ump_admin_group_attribute"),
]


def connect_admin_group_receivers():
    """Connect the receivers that keep Admin Group membership in step with roles, the PI and the attribute."""
    for signal, receiver, sender, uid in ADMIN_GROUP_RECEIVERS:
        signal.connect(receiver, sender=sender, dispatch_uid=uid)


def disconnect_admin_group_receivers():
    """Undo connect_admin_group_receivers (for tests)."""
    for signal, receiver, sender, uid in ADMIN_GROUP_RECEIVERS:
        signal.disconnect(receiver, sender=sender, dispatch_uid=uid)

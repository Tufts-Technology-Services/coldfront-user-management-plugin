"""A project's Admin Group: its PI and Active Managers are kept in it, as well as in its Group.

The plan is docs/admin-group-plan.md. A project without an Admin Group attribute is left exactly as
before.
"""

from unittest.mock import patch

import pytest

from coldfront.core.project.models import (
    ProjectAttributeType,
    ProjectUser,
    ProjectUserRoleChoice,
    ProjectUserStatusChoice,
)
from coldfront.core.test_helpers.factories import UserFactory

from user_management import signals as admin_signals
from user_management.constants import ADMIN_GROUP_ATTRIBUTE_NAME
from user_management.tasks import (
    sync_project_admin_group,
    sync_project_user_admin_group,
    sync_project_users_from_external,
)
from user_management.tests.conftest import set_project_attribute
from user_management.utils import is_project_admin

# --- who is an admin ------------------------------------------------------------------------------


def test_the_pi_is_an_admin_even_without_a_project_user_row(make_project):
    project = make_project()

    assert is_project_admin(project, project.pi)


def test_an_active_manager_is_an_admin(make_project, make_member):
    project = make_project()
    manager = make_member(project, "mgr01", role="Manager")

    assert is_project_admin(project, manager.user)


@pytest.mark.parametrize("role, status", [("User", "Active"), ("Manager", "Removed"), ("Manager", "Pending")])
def test_others_are_not_admins(role, status, make_project, make_member):
    project = make_project()
    member = make_member(project, "stu01", role=role, status=status)

    assert not is_project_admin(project, member.user)


# --- one user's membership --------------------------------------------------------------------------


def test_a_manager_is_added_to_the_admin_group(grouper, make_project, make_member):
    project = make_project()
    make_member(project, "mgr01", role="Manager")

    result = sync_project_user_admin_group(project.pk, "mgr01")

    assert grouper.user_in_group("mgr01", "coursegroupadmin")
    # the Group is add_project_user_to_group's business, not this task's
    assert not grouper.group_exists("coursegroup")
    assert result["added"] == ["coursegroupadmin"]


def test_the_pi_is_added_to_the_admin_group(grouper, make_project):
    project = make_project()

    sync_project_user_admin_group(project.pk, project.pi.username)

    assert grouper.user_in_group(project.pi.username, "coursegroupadmin")


def test_an_ordinary_member_is_not_added(grouper, make_project, make_member):
    project = make_project()
    make_member(project, "stu01")

    result = sync_project_user_admin_group(project.pk, "stu01")

    assert not grouper.user_in_group("stu01", "coursegroupadmin")
    assert result["added"] == []


def test_a_demoted_manager_is_removed(grouper, make_project, make_member):
    project = make_project()
    member = make_member(project, "mgr01", role="Manager")
    grouper.add_user_to_group("mgr01", "coursegroupadmin")
    member.role = ProjectUserRoleChoice.objects.get_or_create(name="User")[0]
    member.save()

    result = sync_project_user_admin_group(project.pk, "mgr01")

    assert not grouper.user_in_group("mgr01", "coursegroupadmin")
    assert result["removed"] == ["coursegroupadmin"]


def test_a_removed_manager_is_removed(grouper, make_project, make_member):
    project = make_project()
    member = make_member(project, "mgr01", role="Manager")
    grouper.add_user_to_group("mgr01", "coursegroupadmin")
    member.status = ProjectUserStatusChoice.objects.get_or_create(name="Removed")[0]
    member.save()

    sync_project_user_admin_group(project.pk, "mgr01")

    assert not grouper.user_in_group("mgr01", "coursegroupadmin")


def test_someone_still_an_admin_of_another_project_with_the_same_admin_group_stays(grouper, make_project, make_member):
    project = make_project()
    other = make_project(group="othergroup", admin_group="coursegroupadmin")
    member = make_member(project, "mgr01", role="User")
    ProjectUser.objects.create(
        project=other,
        user=member.user,
        role=ProjectUserRoleChoice.objects.get_or_create(name="Manager")[0],
        status=ProjectUserStatusChoice.objects.get(name="Active"),
    )
    grouper.add_user_to_group("mgr01", "coursegroupadmin")

    result = sync_project_user_admin_group(project.pk, "mgr01")

    assert grouper.user_in_group("mgr01", "coursegroupadmin")
    assert result["removed"] == []


def test_running_it_again_changes_nothing(grouper, make_project, make_member):
    project = make_project()
    make_member(project, "mgr01", role="Manager")
    sync_project_user_admin_group(project.pk, "mgr01")

    result = sync_project_user_admin_group(project.pk, "mgr01")

    assert grouper.user_in_group("mgr01", "coursegroupadmin")
    assert result["added"] == [] and result["removed"] == []


def test_a_project_without_an_admin_group_is_left_alone(grouper, make_project, make_member):
    project = make_project(admin_group=None)
    make_member(project, "mgr01", role="Manager")

    result = sync_project_user_admin_group(project.pk, "mgr01")

    assert grouper.groups == {}
    assert result["message"] == f"Project {project.pk} has no {ADMIN_GROUP_ATTRIBUTE_NAME}. Nothing to do."


def test_a_project_that_isnt_active_is_left_alone(grouper, make_project, make_member):
    project = make_project(status="Archived")
    make_member(project, "mgr01", role="Manager")

    result = sync_project_user_admin_group(project.pk, "mgr01")

    assert grouper.groups == {}
    assert (
        result["message"]
        == f"Project {project.pk} is Archived, not Active. Its {ADMIN_GROUP_ATTRIBUTE_NAME} is left as it is."
    )


# --- the whole project --------------------------------------------------------------------------------


def test_the_backfill_adds_the_pi_and_managers_and_only_reports_others(grouper, make_project, make_member):
    """Report-only for members who aren't admins (decided 2026-12-04): removing them is someone's decision."""
    project = make_project()
    make_member(project, "mgr01", role="Manager")
    make_member(project, "stu01")
    grouper.add_user_to_group("stranger01", "coursegroupadmin")

    result = sync_project_admin_group(project.pk)

    assert set(grouper.get_group_members("coursegroupadmin")) == {project.pi.username, "mgr01", "stranger01"}
    assert sorted(result["added"]) == sorted([project.pi.username, "mgr01"])
    assert result["not_admins"] == ["stranger01"]


def test_the_sync_from_grouper_reports_admin_group_members_who_arent_admins(grouper, make_project, make_member):
    """It never makes anyone a Manager: that role gives approver rights."""
    project = make_project()
    make_member(project, "stu01")
    grouper.add_user_to_group("stu01", "coursegroup")
    grouper.add_user_to_group("stu01", "coursegroupadmin")

    result = sync_project_users_from_external(project.pk)

    assert result["admin_group_extras"] == ["stu01"]
    assert ProjectUserRoleChoice.objects.get(name="User") == project.projectuser_set.get(user__username="stu01").role


# --- the attribute type -----------------------------------------------------------------------------------


def test_the_migration_creates_the_admin_group_attribute_type(db):
    attribute_type = ProjectAttributeType.objects.get(name=ADMIN_GROUP_ATTRIBUTE_NAME)

    assert attribute_type.attribute_type.name == "Text"
    assert not attribute_type.is_private


# --- what queues the sync ------------------------------------------------------------------------------------


@pytest.fixture
def receivers_connected():
    """The receivers init_signal_receivers connects for project-level groups (signals are off in tests)."""
    admin_signals.connect_admin_group_receivers()
    yield
    admin_signals.disconnect_admin_group_receivers()


@pytest.fixture
def queued(receivers_connected):
    with patch("user_management.signals.async_task") as mock_async:
        yield mock_async


def queued_calls(mock_async):
    return [call.args for call in mock_async.call_args_list]


def test_promoting_a_member_queues_their_sync(queued, make_project, make_member, django_capture_on_commit_callbacks):
    project = make_project()
    member = make_member(project, "stu01")
    queued.reset_mock()

    with django_capture_on_commit_callbacks(execute=True):
        member.role = ProjectUserRoleChoice.objects.get_or_create(name="Manager")[0]
        member.save()

    assert queued_calls(queued) == [("user_management.tasks.sync_project_user_admin_group", project.pk, "stu01")]


def test_adding_a_member_queues_their_sync(queued, make_project, make_member, django_capture_on_commit_callbacks):
    project = make_project()
    queued.reset_mock()

    with django_capture_on_commit_callbacks(execute=True):
        make_member(project, "mgr01", role="Manager")

    assert queued_calls(queued) == [("user_management.tasks.sync_project_user_admin_group", project.pk, "mgr01")]


def test_a_save_that_changes_neither_role_nor_status_queues_nothing(
    queued, make_project, make_member, django_capture_on_commit_callbacks
):
    project = make_project()
    member = make_member(project, "stu01")
    queued.reset_mock()

    with django_capture_on_commit_callbacks(execute=True):
        member.save()

    queued.assert_not_called()


def test_a_project_without_an_admin_group_queues_nothing(
    queued, make_project, make_member, django_capture_on_commit_callbacks
):
    project = make_project(admin_group=None)
    member = make_member(project, "stu01")
    queued.reset_mock()

    with django_capture_on_commit_callbacks(execute=True):
        member.role = ProjectUserRoleChoice.objects.get_or_create(name="Manager")[0]
        member.save()

    queued.assert_not_called()


def test_changing_the_pi_queues_a_sync_for_the_old_and_the_new_pi(
    queued, make_project, django_capture_on_commit_callbacks
):
    project = make_project()
    old_pi = project.pi.username
    queued.reset_mock()

    with django_capture_on_commit_callbacks(execute=True):
        project.pi = UserFactory(username="newpi01")
        project.save()

    assert sorted(queued_calls(queued)) == sorted(
        [
            ("user_management.tasks.sync_project_user_admin_group", project.pk, old_pi),
            ("user_management.tasks.sync_project_user_admin_group", project.pk, "newpi01"),
        ]
    )


def test_setting_the_admin_group_queues_the_backfill(queued, make_project, django_capture_on_commit_callbacks):
    project = make_project(admin_group=None)
    queued.reset_mock()

    with django_capture_on_commit_callbacks(execute=True):
        set_project_attribute(project, ADMIN_GROUP_ATTRIBUTE_NAME, "coursegroupadmin")

    assert queued_calls(queued) == [("user_management.tasks.sync_project_admin_group", project.pk)]


def test_the_syncs_are_named_and_have_no_group(queued, make_project, make_member, django_capture_on_commit_callbacks):
    """No category group: one queued in a task goes beneath it on the task report, one queued in a request
    heads a run of its own. The names stay, for the report's ignore rules."""
    project = make_project(admin_group=None)
    queued.reset_mock()

    with django_capture_on_commit_callbacks(execute=True):
        set_project_attribute(project, ADMIN_GROUP_ATTRIBUTE_NAME, "coursegroupadmin")
        make_member(project, "mgr01", role="Manager")

    assert [call.kwargs["q_options"] for call in queued.call_args_list] == [
        {"task_name": f"sync_admin_group_{project.pk}"},
        {"task_name": f"sync_admin_group_{project.pk}_mgr01"},
    ]

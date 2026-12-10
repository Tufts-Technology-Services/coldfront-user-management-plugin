"""Only people the directory (LDAP) knows, with accounts that aren't disabled, are added to a project
from an external group.

A Grouper group can list a username that isn't a real account: one parsed wrongly from a display
name ("Leah(Chanyoung) Lee" gave "Chanyoung"), or someone who has left and has no account any
more. Adding them created a ColdFront user with no name or email and made them an Active member.

Groups also keep people who are no longer at Tufts, whose AD accounts are disabled but still there: the
sync on 2026-11-09 made eight of them Active members. So a disabled account isn't added either.

ColdFront should match who has access: an enabled group member marked Removed in ColdFront is made an
Active member again, as a User, and new and returning members join the project's Active allocations.
"""

import json
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import RequestFactory, TestCase

from coldfront.core.allocation.models import AllocationStatusChoice, AllocationUser, AllocationUserStatusChoice
from coldfront.core.project.models import ProjectUser, ProjectUserRoleChoice, ProjectUserStatusChoice
from coldfront.core.test_helpers.factories import (
    AllocationFactory,
    PAttributeTypeFactory,
    ProjectAttributeFactory,
    ProjectAttributeTypeFactory,
    ProjectFactory,
    ProjectUserRoleChoiceFactory,
    ProjectUserStatusChoiceFactory,
    UserFactory,
)

from user_management.constants import UNIX_GROUP_ATTRIBUTE_NAME
from user_management.tasks import sync_all_project_users_from_external, sync_project_users_from_external
from user_management.tests.helpers import UserManagementClient
from user_management.utils import (
    UserAccountDisabledError,
    UserNotInDirectoryError,
    create_project_user_from_username,
    directory_account_disabled,
)
from user_management.views import add_group_members_from_external

DIRECTORY = {
    "jdoe01": {"username": "jdoe01", "first_name": "Jane", "last_name": "Doe", "email": "jane.doe@example.edu"},
    "asmith02": {"username": "asmith02", "first_name": "Ann", "last_name": "Smith", "email": "ann.smith@example.edu"},
    "gone01": {"username": "gone01", "first_name": "Gil", "last_name": "Gone", "email": "gil.gone@example.edu"},
}
# In DIRECTORY, but with a disabled account
DISABLED = {"gone01"}


def fake_directory_account_disabled(search, username):
    return username in DISABLED


class FakeLDAPUserSearch:
    """Stands in for ColdFront's LDAPUserSearch, answering from DIRECTORY."""

    def __init__(self, user_search_string, search_by):
        pass

    def search_a_user(self, user_search_string=None, search_by="all_fields"):
        entry = DIRECTORY.get(user_search_string)
        return [entry] if entry else []


def make_choices():
    ProjectUserRoleChoiceFactory(name="User")
    ProjectUserStatusChoiceFactory(name="Active")
    ProjectUserStatusChoiceFactory(name="Removed")
    # Allocation.add_user looks its status up
    AllocationUserStatusChoice.objects.get_or_create(name="Active")


def make_member(project, username, role="User", status="Removed"):
    return ProjectUser.objects.create(
        project=project,
        user=UserFactory(username=username),
        role=ProjectUserRoleChoice.objects.get_or_create(name=role)[0],
        status=ProjectUserStatusChoice.objects.get_or_create(name=status)[0],
    )


def make_allocation(project, status="Active", members=()):
    allocation = AllocationFactory(project=project, status=AllocationStatusChoice.objects.get_or_create(name=status)[0])
    for user, member_status in members:
        AllocationUser.objects.create(
            allocation=allocation,
            user=user,
            status=AllocationUserStatusChoice.objects.get_or_create(name=member_status)[0],
        )
    return allocation


def allocation_status(allocation, username):
    found = AllocationUser.objects.filter(allocation=allocation, user__username=username).first()
    return found.status.name if found else None


def make_project_with_group(group):
    project = ProjectFactory()
    group_type = ProjectAttributeTypeFactory(
        name=UNIX_GROUP_ATTRIBUTE_NAME, attribute_type=PAttributeTypeFactory(name="Text")
    )
    ProjectAttributeFactory(project=project, proj_attr_type=group_type, value=group)
    return project


@patch("user_management.utils.LDAPUserSearch", FakeLDAPUserSearch)
@patch("user_management.utils.directory_account_disabled", fake_directory_account_disabled)
class CreateProjectUserFromUsernameTests(TestCase):
    def setUp(self):
        make_choices()
        self.project = ProjectFactory()

    def test_a_username_the_directory_does_not_know_is_refused(self):
        with self.assertRaises(UserNotInDirectoryError):
            create_project_user_from_username("Chanyoung", self.project)

        self.assertFalse(User.objects.filter(username="Chanyoung").exists())
        self.assertFalse(ProjectUser.objects.filter(project=self.project).exists())

    def test_an_existing_user_the_directory_no_longer_knows_is_refused(self):
        UserFactory(username="clondo01")

        with self.assertRaises(UserNotInDirectoryError):
            create_project_user_from_username("clondo01", self.project)

        self.assertFalse(ProjectUser.objects.filter(project=self.project).exists())

    def test_a_disabled_account_is_refused(self):
        with self.assertRaises(UserAccountDisabledError):
            create_project_user_from_username("gone01", self.project)

        self.assertFalse(User.objects.filter(username="gone01").exists())
        self.assertFalse(ProjectUser.objects.filter(project=self.project).exists())

    def test_an_existing_user_whose_account_is_now_disabled_is_refused(self):
        UserFactory(username="gone01")

        with self.assertRaises(UserAccountDisabledError):
            create_project_user_from_username("gone01", self.project)

        self.assertFalse(ProjectUser.objects.filter(project=self.project).exists())

    def test_a_removed_member_is_made_active_again_as_a_user(self):
        removed = make_member(self.project, "jdoe01", role="Manager", status="Removed")

        project_user = create_project_user_from_username("jdoe01", self.project)

        self.assertEqual(project_user.pk, removed.pk)
        self.assertEqual((project_user.status.name, project_user.role.name), ("Active", "User"))
        self.assertEqual(ProjectUser.objects.filter(project=self.project).count(), 1)

    def test_a_removed_member_whose_account_is_disabled_stays_removed(self):
        removed = make_member(self.project, "gone01", status="Removed")

        with self.assertRaises(UserAccountDisabledError):
            create_project_user_from_username("gone01", self.project)

        removed.refresh_from_db()
        self.assertEqual(removed.status.name, "Removed")

    def test_a_member_who_isnt_removed_is_left_as_they_are(self):
        manager = make_member(self.project, "jdoe01", role="Manager", status="Active")

        project_user = create_project_user_from_username("jdoe01", self.project)

        self.assertEqual(project_user.pk, manager.pk)
        self.assertEqual((project_user.status.name, project_user.role.name), ("Active", "Manager"))

    def test_a_new_user_the_directory_knows_is_created_with_their_details(self):
        project_user = create_project_user_from_username("jdoe01", self.project)

        self.assertEqual(project_user.status.name, "Active")
        self.assertEqual(project_user.role.name, "User")
        user = User.objects.get(username="jdoe01")
        self.assertEqual((user.first_name, user.last_name, user.email), ("Jane", "Doe", "jane.doe@example.edu"))


@patch("user_management.utils.LDAPUserSearch", FakeLDAPUserSearch)
@patch("user_management.utils.directory_account_disabled", fake_directory_account_disabled)
class SyncProjectUsersFromExternalTests(TestCase):
    def setUp(self):
        make_choices()
        self.client_stub = UserManagementClient()
        patcher = patch("user_management.utils.get_client", return_value=self.client_stub)
        patcher.start()
        self.addCleanup(patcher.stop)

    def put_in_group(self, group, *usernames):
        for username in usernames:
            self.client_stub.add_user_to_group(username, group)

    def test_skips_members_the_directory_does_not_know_and_adds_the_rest(self):
        project = make_project_with_group("lab_grp")
        self.put_in_group("lab_grp", "jdoe01", "Chanyoung")

        result = sync_project_users_from_external(project.pk)

        self.assertEqual(result["added"], ["jdoe01"])
        self.assertEqual(result["skipped"], ["Chanyoung"])
        self.assertTrue(ProjectUser.objects.filter(project=project, user__username="jdoe01").exists())
        self.assertFalse(User.objects.filter(username="Chanyoung").exists())

    def test_reports_members_with_disabled_accounts_without_adding_them(self):
        project = make_project_with_group("lab_grp")
        self.put_in_group("lab_grp", "jdoe01", "gone01", "Chanyoung")

        result = sync_project_users_from_external(project.pk)

        self.assertEqual(result["added"], ["jdoe01"])
        self.assertEqual(result["skipped"], ["Chanyoung"])
        self.assertEqual(result["disabled"], ["gone01"])
        self.assertIn("1 with disabled accounts", result["message"])
        self.assertFalse(ProjectUser.objects.filter(project=project, user__username="gone01").exists())
        self.assertFalse(User.objects.filter(username="gone01").exists())

    def test_ignores_a_member_whose_username_could_not_be_read(self):
        """The Grouper client gives None for a member whose username it can't parse."""
        project = make_project_with_group("lab_grp")
        self.put_in_group("lab_grp", "jdoe01", None)

        result = sync_project_users_from_external(project.pk)

        self.assertEqual(result["added"], ["jdoe01"])
        self.assertEqual(result["skipped"], [])
        self.assertEqual(ProjectUser.objects.filter(project=project).count(), 1)

    def test_the_add_from_group_view_skips_members_the_directory_does_not_know(self):
        project = make_project_with_group("lab_grp")
        self.put_in_group("lab_grp", "jdoe01", "Chanyoung")
        request = RequestFactory().post(f"/add-group-members-from-external/{project.pk}/")
        request.user = UserFactory(username="rdms_admin", is_superuser=True)
        request._dont_enforce_csrf_checks = True

        response = add_group_members_from_external(request, project.pk)

        body = json.loads(response.content)
        self.assertEqual(body["members_added"], [{"username": "jdoe01"}])
        self.assertEqual(body["skipped"], [{"username": "Chanyoung", "reason": "not in the directory"}])
        self.assertFalse(User.objects.filter(username="Chanyoung").exists())

    def test_the_add_from_group_view_skips_members_with_disabled_accounts(self):
        project = make_project_with_group("lab_grp")
        self.put_in_group("lab_grp", "jdoe01", "gone01")
        request = RequestFactory().post(f"/add-group-members-from-external/{project.pk}/")
        request.user = UserFactory(username="rdms_admin", is_superuser=True)
        request._dont_enforce_csrf_checks = True

        response = add_group_members_from_external(request, project.pk)

        body = json.loads(response.content)
        self.assertEqual(body["members_added"], [{"username": "jdoe01"}])
        self.assertEqual(body["skipped"], [{"username": "gone01", "reason": "account disabled"}])
        self.assertFalse(User.objects.filter(username="gone01").exists())

    def test_brings_back_an_enabled_group_member_marked_removed(self):
        project = make_project_with_group("lab_grp")
        removed = make_member(project, "jdoe01", role="Manager", status="Removed")
        self.put_in_group("lab_grp", "jdoe01")

        result = sync_project_users_from_external(project.pk)

        removed.refresh_from_db()
        self.assertEqual((removed.status.name, removed.role.name), ("Active", "User"))
        self.assertEqual(result["readded"], ["jdoe01"])
        self.assertEqual(result["added"], [])
        self.assertIn("brought back 1", result["message"])

    def test_a_disabled_group_member_marked_removed_stays_removed(self):
        project = make_project_with_group("lab_grp")
        removed = make_member(project, "gone01", status="Removed")
        self.put_in_group("lab_grp", "gone01")

        result = sync_project_users_from_external(project.pk)

        removed.refresh_from_db()
        self.assertEqual(removed.status.name, "Removed")
        self.assertEqual(result["disabled"], ["gone01"])
        self.assertEqual(result["readded"], [])

    def test_a_member_pending_removal_is_left_alone(self):
        project = make_project_with_group("lab_grp")
        pending = make_member(project, "jdoe01", status="Pending - Remove")
        self.put_in_group("lab_grp", "jdoe01")

        result = sync_project_users_from_external(project.pk)

        pending.refresh_from_db()
        self.assertEqual(pending.status.name, "Pending - Remove")
        self.assertEqual((result["added"], result["readded"]), ([], []))

    def test_new_and_returning_members_join_the_projects_active_allocations(self):
        project = make_project_with_group("lab_grp")
        removed = make_member(project, "jdoe01", status="Removed")
        active = make_allocation(project, members=[(removed.user, "Removed")])
        expired = make_allocation(project, status="Expired", members=[(removed.user, "Removed")])
        self.put_in_group("lab_grp", "jdoe01", "asmith02")

        sync_project_users_from_external(project.pk)

        self.assertEqual(allocation_status(active, "jdoe01"), "Active")
        self.assertEqual(allocation_status(active, "asmith02"), "Active")
        self.assertEqual(allocation_status(expired, "jdoe01"), "Removed")
        self.assertIsNone(allocation_status(expired, "asmith02"))
        self.assertEqual(AllocationUser.objects.filter(allocation=active, user__username="jdoe01").count(), 1)

    def test_the_add_from_group_view_brings_back_a_removed_member(self):
        project = make_project_with_group("lab_grp")
        removed = make_member(project, "jdoe01", status="Removed")
        active = make_allocation(project, members=[(removed.user, "Removed")])
        self.put_in_group("lab_grp", "jdoe01")
        request = RequestFactory().post(f"/add-group-members-from-external/{project.pk}/")
        request.user = UserFactory(username="rdms_admin", is_superuser=True)
        request._dont_enforce_csrf_checks = True

        response = add_group_members_from_external(request, project.pk)

        body = json.loads(response.content)
        self.assertEqual(body["members_added"], [{"username": "jdoe01"}])
        removed.refresh_from_db()
        self.assertEqual(removed.status.name, "Active")
        self.assertEqual(allocation_status(active, "jdoe01"), "Active")

    def test_sync_all_reports_each_projects_returning_members(self):
        first = make_project_with_group("first_grp")
        make_member(first, "jdoe01", status="Removed")
        self.put_in_group("first_grp", "jdoe01")

        result = sync_all_project_users_from_external()

        self.assertEqual(result["readded"], {first.title: ["jdoe01"]})
        self.assertIn("brought back 1", result["message"])

    def test_sync_all_reports_each_projects_additions_and_skips(self):
        first = make_project_with_group("first_grp")
        second = make_project_with_group("second_grp")
        self.put_in_group("first_grp", "jdoe01", "Chanyoung")
        self.put_in_group("second_grp", "asmith02", "clondo01")

        result = sync_all_project_users_from_external()

        self.assertEqual(result["added"], {first.title: ["jdoe01"], second.title: ["asmith02"]})
        self.assertEqual(result["skipped"], {first.title: ["Chanyoung"], second.title: ["clondo01"]})
        self.assertIn("skipped 2", result["message"])

    def test_sync_all_reports_each_projects_disabled_accounts(self):
        first = make_project_with_group("first_grp")
        second = make_project_with_group("second_grp")
        self.put_in_group("first_grp", "jdoe01", "gone01")
        self.put_in_group("second_grp", "asmith02")

        result = sync_all_project_users_from_external()

        self.assertEqual(result["added"], {first.title: ["jdoe01"], second.title: ["asmith02"]})
        self.assertEqual(result["disabled"], {first.title: ["gone01"]})
        self.assertIn("1 with disabled accounts", result["message"])


class FakeConnection:
    """Stands in for an ldap3 Connection: every search finds `entries`, and is recorded."""

    def __init__(self, entries, attribute_types=("sAMAccountName", "userAccountControl")):
        schema = None if attribute_types is None else SimpleNamespace(attribute_types=list(attribute_types))
        self.server = SimpleNamespace(schema=schema)
        self.found = [SimpleNamespace(entry_attributes_as_dict=attributes) for attributes in entries]
        self.entries = []
        self.searches = []

    def search(self, search_base, search_filter, attributes, size_limit):
        self.searches.append(
            {
                "search_base": search_base,
                "search_filter": search_filter,
                "attributes": attributes,
                "size_limit": size_limit,
            }
        )
        self.entries = self.found


def fake_search(connection):
    """A bound LDAPUserSearch as directory_account_disabled uses it."""
    return SimpleNamespace(
        conn=connection,
        LDAP_USER_SEARCH_BASE="dc=example,dc=edu",
        ATTRIBUTE_MAP={"username": "sAMAccountName", "email": "mail"},
        USERNAME_ONLY_ATTR="username",
    )


class DirectoryAccountDisabledTests(TestCase):
    def test_true_when_the_disabled_flag_is_set(self):
        # 514 = 512 (a normal account) + 2 (ACCOUNTDISABLE)
        connection = FakeConnection([{"userAccountControl": [514]}])

        self.assertTrue(directory_account_disabled(fake_search(connection), "gone01"))
        self.assertEqual(
            connection.searches,
            [
                {
                    "search_base": "dc=example,dc=edu",
                    "search_filter": "(sAMAccountName=gone01)",
                    "attributes": ["userAccountControl"],
                    "size_limit": 1,
                }
            ],
        )

    def test_false_for_an_account_without_the_flag(self):
        connection = FakeConnection([{"userAccountControl": [512]}])

        self.assertFalse(directory_account_disabled(fake_search(connection), "jdoe01"))

    def test_false_when_the_directory_has_no_entry(self):
        self.assertFalse(directory_account_disabled(fake_search(FakeConnection([])), "nobody01"))

    def test_false_when_the_entry_has_no_value(self):
        connection = FakeConnection([{"userAccountControl": []}])

        self.assertFalse(directory_account_disabled(fake_search(connection), "jdoe01"))

    def test_a_directory_without_the_attribute_is_not_asked(self):
        """An LDAP server that isn't AD has no userAccountControl; ldap3 would refuse a search naming it."""
        connection = FakeConnection([{"userAccountControl": [514]}], attribute_types=("uid", "mail"))

        self.assertFalse(directory_account_disabled(fake_search(connection), "gone01"))
        self.assertEqual(connection.searches, [])

    def test_asks_even_when_no_schema_was_loaded(self):
        connection = FakeConnection([{"userAccountControl": [514]}], attribute_types=None)

        self.assertTrue(directory_account_disabled(fake_search(connection), "gone01"))

    def test_the_username_is_escaped_in_the_filter(self):
        connection = FakeConnection([])

        directory_account_disabled(fake_search(connection), "a*b)(x")

        self.assertEqual(connection.searches[0]["search_filter"], r"(sAMAccountName=a\2ab\29\28x)")

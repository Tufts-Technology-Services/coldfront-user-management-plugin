"""remove_disabled_project_users, and the batch directory lookup it uses (docs/disabled-accounts-plan.md)."""

import re
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django_q.tasks import async_task

from coldfront.core.allocation.models import AllocationStatusChoice, AllocationUser, AllocationUserStatusChoice
from coldfront.core.project.models import ProjectUser, ProjectUserRoleChoice, ProjectUserStatusChoice
from coldfront.core.test_helpers.factories import AllocationFactory, UserFactory

from user_management.tasks import remove_disabled_project_users
from user_management.tests.conftest import set_project_attribute
from user_management.utils import disabled_directory_accounts

# --- the task, against a directory that's a set of disabled usernames -------------------------------

DISABLED = {"gone01", "gone02", "gonemgr", "gonemgr2", "gonepi", "stray01"}


@pytest.fixture(autouse=True)
def directory():
    """Every lookup answers from DISABLED, and records the usernames it was asked about."""
    asked = []

    def lookup(usernames, search=None, batch_size=100):
        usernames = set(usernames)
        asked.append(usernames)
        return usernames & DISABLED

    with patch("user_management.utils.disabled_directory_accounts", side_effect=lookup):
        yield asked


@pytest.fixture
def make_allocation(db):
    def _make(project, members=(), status="Active"):
        allocation = AllocationFactory(
            project=project, status=AllocationStatusChoice.objects.get_or_create(name=status)[0]
        )
        for user, member_status in members:
            AllocationUser.objects.create(
                allocation=allocation,
                user=user,
                status=AllocationUserStatusChoice.objects.get_or_create(name=member_status)[0],
            )
        return allocation

    return _make


def member_role(name):
    return ProjectUserRoleChoice.objects.get_or_create(name=name)[0]


def member_status(name):
    return ProjectUserStatusChoice.objects.get_or_create(name=name)[0]


def status_of(project_user):
    project_user.refresh_from_db()
    return project_user.status.name


def allocation_statuses(user):
    return sorted((au.allocation_id, au.status.name) for au in AllocationUser.objects.filter(user=user))


def test_a_disabled_member_is_removed_with_their_allocation_memberships(make_project, make_member, make_allocation):
    project = make_project()
    member = make_member(project, "gone01")
    allocation = make_allocation(project, [(member.user, "Active")])
    other = make_allocation(project, [(member.user, "Error")])

    result = remove_disabled_project_users(apply=True)

    assert status_of(member) == "Removed"
    assert allocation_statuses(member.user) == [(allocation.pk, "Removed"), (other.pk, "Removed")]
    assert result["members_removed"] == [{"project_pk": project.pk, "project": project.title, "username": "gone01"}]
    assert result["managers_removed"] == []
    assert result["message"].startswith("removed:")
    assert result["applied"] is True
    assert result["held"] is False


def test_enabled_archived_and_pending_remove_members_are_left_alone(make_project, make_member, make_allocation):
    project = make_project()
    enabled = make_member(project, "jdoe01")
    pending = make_member(project, "gone02", status="Pending - Remove")
    allocation = make_allocation(project, [(enabled.user, "Active"), (pending.user, "Active")])
    archived_member = make_member(make_project(status="Archived"), "gone01")

    result = remove_disabled_project_users(apply=True)

    assert status_of(enabled) == "Active"
    assert status_of(pending) == "Pending - Remove"
    assert status_of(archived_member) == "Active"
    assert allocation_statuses(pending.user) == [(allocation.pk, "Active")]
    assert result["members_removed"] == []
    assert result["allocation_memberships_removed"] == []


def test_a_disabled_pi_is_reported_with_their_projects_enabled_managers_not_removed(make_project, make_member):
    pi = UserFactory(username="gonepi")
    project = make_project(pi=pi)
    # at Tufts the PI also has a Manager row
    pi_row = ProjectUser.objects.create(
        project=project, user=pi, role=member_role("Manager"), status=member_status("Active")
    )
    make_member(project, "mgr01", role="Manager")
    make_member(project, "gonemgr", role="Manager")

    result = remove_disabled_project_users(apply=True)

    assert status_of(pi_row) == "Active"
    assert result["disabled_pis"] == [
        {"username": "gonepi", "project_pk": project.pk, "project": project.title, "enabled_managers": ["mgr01"]}
    ]
    assert [removed["username"] for removed in result["managers_removed"]] == ["gonemgr"]


def test_a_disabled_manager_is_removed_and_listed_with_the_remaining_approvers(make_project, make_member):
    project = make_project(pi=UserFactory(username="pi01"))
    manager = make_member(project, "gonemgr", role="Manager")
    make_member(project, "mgr01", role="Manager")
    make_member(project, "gonemgr2", role="Manager")
    make_member(project, "user01")

    result = remove_disabled_project_users(apply=True)

    assert status_of(manager) == "Removed"
    assert result["managers_removed"] == [
        {
            "project_pk": project.pk,
            "project": project.title,
            "username": "gonemgr",
            "remaining_approvers": ["mgr01", "pi01"],
        },
        {
            "project_pk": project.pk,
            "project": project.title,
            "username": "gonemgr2",
            "remaining_approvers": ["mgr01", "pi01"],
        },
    ]
    assert result["members_removed"] == []
    assert result["projects_without_approver"] == []


def test_a_project_left_without_an_enabled_approver_is_listed(make_project, make_member):
    project = make_project(pi=UserFactory(username="gonepi"))
    make_member(project, "gonemgr", role="Manager")

    result = remove_disabled_project_users(apply=True)

    assert result["managers_removed"][0]["remaining_approvers"] == []
    assert result["projects_without_approver"] == [{"project_pk": project.pk, "project": project.title}]


def test_a_dry_run_changes_nothing_and_reports_the_same(make_project, make_member, make_allocation):
    project = make_project()
    member = make_member(project, "gone01")
    allocation = make_allocation(project, [(member.user, "Active")])

    result = remove_disabled_project_users()

    assert status_of(member) == "Active"
    assert allocation_statuses(member.user) == [(allocation.pk, "Active")]
    assert result["members_removed"] == [{"project_pk": project.pk, "project": project.title, "username": "gone01"}]
    assert result["message"].startswith("dry run:")
    assert result["applied"] is False


def test_more_than_max_removals_removes_nothing(make_project, make_member):
    project = make_project()
    first = make_member(project, "gone01")
    second = make_member(project, "gone02")

    result = remove_disabled_project_users(apply=True, max_removals=1)

    assert status_of(first) == "Active"
    assert status_of(second) == "Active"
    assert result["held"] is True
    assert result["applied"] is False
    assert result["removal_count"] == 2
    assert result["max_removals"] == 1
    assert result["message"].startswith("held:")
    assert len(result["members_removed"]) == 2


def test_a_second_run_does_nothing(make_project, make_member):
    make_member(make_project(), "gone01")
    remove_disabled_project_users(apply=True)

    result = remove_disabled_project_users(apply=True)

    assert result["members_removed"] == []
    assert result["removal_count"] == 0


def test_a_disabled_persons_stray_allocation_memberships_are_removed(make_project, make_member, make_allocation):
    stray = UserFactory(username="stray01")
    never_member = make_project()
    never = make_allocation(never_member, [(stray, "Active")])
    removed_from = make_project()
    ProjectUser.objects.create(
        project=removed_from, user=stray, role=member_role("User"), status=member_status("Removed")
    )
    still = make_allocation(removed_from, [(stray, "Active")])
    enabled_stray = UserFactory(username="jdoe02")
    enabled_allocation = make_allocation(never_member, [(enabled_stray, "Active")])

    result = remove_disabled_project_users(apply=True)

    assert allocation_statuses(stray) == [(never.pk, "Removed"), (still.pk, "Removed")]
    assert allocation_statuses(enabled_stray) == [(enabled_allocation.pk, "Active")]
    assert result["allocation_memberships_removed"] == [
        {
            "project_pk": never_member.pk,
            "project": never_member.title,
            "username": "stray01",
            "allocations": [never.pk],
        },
        {
            "project_pk": removed_from.pk,
            "project": removed_from.title,
            "username": "stray01",
            "allocations": [still.pk],
        },
    ]
    assert result["removal_count"] == 2


def test_stray_allocation_memberships_count_towards_max_removals(make_project, make_allocation):
    make_allocation(make_project(), [(UserFactory(username="stray01"), "Active")])

    result = remove_disabled_project_users(apply=True, max_removals=0)

    assert result["held"] is True
    assert allocation_statuses(AllocationUser.objects.get().user)[0][1] == "Active"


def test_history_records_the_user_a_schedule_names(make_project, make_member):
    UserFactory(username="svc-coldfront")
    member = make_member(make_project(), "gone01")

    # as a Schedule runs it, with its kwargs; sync=True runs it here, through django-q's worker code
    async_task(
        "user_management.tasks.remove_disabled_project_users", apply=True, _acting_user="svc-coldfront", sync=True
    )

    assert status_of(member) == "Removed"
    assert member.history.latest().history_user.username == "svc-coldfront"


def managed_project(make_project, value="Yes", **kwargs):
    project = make_project(**kwargs)
    if value is not None:
        set_project_attribute(project, "users_managed", value)
    return project


SCOPE = {"project_attribute": "users_managed", "project_attribute_value": "Yes"}


def test_with_a_project_attribute_only_projects_with_its_value_are_covered(make_project, make_member, make_allocation):
    managed = managed_project(make_project)
    unmanaged = managed_project(make_project, value="No")
    unset = managed_project(make_project, value=None)
    removed = make_member(managed, "gone01")
    kept_no = make_member(unmanaged, "gone02")
    kept_unset = make_member(unset, "gonemgr")

    result = remove_disabled_project_users(apply=True, **SCOPE)

    assert status_of(removed) == "Removed"
    assert status_of(kept_no) == "Active"
    assert status_of(kept_unset) == "Active"
    assert [entry["project_pk"] for entry in result["members_removed"]] == [managed.pk]
    assert result["scope"] == {"project_attribute": "users_managed", "project_attribute_value": "Yes"}


def test_the_attributes_value_is_matched_ignoring_case_and_spaces(make_project, make_member):
    member = make_member(managed_project(make_project, value=" yes "), "gone01")

    remove_disabled_project_users(apply=True, **SCOPE)

    assert status_of(member) == "Removed"


def test_with_a_project_attribute_pis_and_strays_of_other_projects_are_left_out(make_project, make_allocation):
    managed_project(make_project, pi=UserFactory(username="gonepi"))
    unmanaged = managed_project(make_project, value="No", pi=UserFactory(username="gonepi2"))
    allocation = make_allocation(unmanaged, [(UserFactory(username="stray01"), "Active")])

    result = remove_disabled_project_users(apply=True, **SCOPE)

    assert [entry["username"] for entry in result["disabled_pis"]] == ["gonepi"]
    assert result["allocation_memberships_removed"] == []
    assert allocation_statuses(AllocationUser.objects.get(allocation=allocation).user) == [(allocation.pk, "Active")]


def test_an_attribute_no_project_has_covers_nothing(make_project, make_member):
    member = make_member(managed_project(make_project), "gone01")

    result = remove_disabled_project_users(apply=True, project_attribute="user_managed", project_attribute_value="Yes")

    assert status_of(member) == "Active"
    assert result["removal_count"] == 0


def test_without_a_project_attribute_every_project_is_covered_and_the_scope_says_so(make_project, make_member):
    member = make_member(managed_project(make_project, value="No"), "gone01")

    result = remove_disabled_project_users(apply=True)

    assert status_of(member) == "Removed"
    assert result["scope"] is None


# --- the batch lookup, against a fake directory ------------------------------------------------------


class FakeDirectory:
    """Stands in for an ldap3 Connection over `accounts`, username -> userAccountControl.

    A search finds the accounts its filter names, case-insensitively, and is recorded.
    """

    def __init__(self, accounts, attribute_types=("sAMAccountName", "userAccountControl")):
        schema = None if attribute_types is None else SimpleNamespace(attribute_types=list(attribute_types))
        self.server = SimpleNamespace(schema=schema)
        self.accounts = accounts
        self.entries = []
        self.searches = []

    def search(self, search_base, search_filter, attributes, size_limit=0):
        self.searches.append({"search_base": search_base, "search_filter": search_filter, "attributes": attributes})
        named = {name.lower() for name in re.findall(r"\(sAMAccountName=([^)]*)\)", search_filter)}
        self.entries = [
            SimpleNamespace(entry_attributes_as_dict={"sAMAccountName": [username], "userAccountControl": [flags]})
            for username, flags in self.accounts.items()
            if username.lower() in named
        ]


def bound_search(connection):
    return SimpleNamespace(
        conn=connection,
        LDAP_USER_SEARCH_BASE="dc=example,dc=edu",
        ATTRIBUTE_MAP={"username": "sAMAccountName", "email": "mail"},
        USERNAME_ONLY_ATTR="username",
    )


def test_lookup_returns_only_the_disabled_accounts():
    # 514 = 512 (a normal account) + 2 (ACCOUNTDISABLE)
    directory = FakeDirectory({"gone01": 514, "jdoe01": 512, "gone02": 66050})

    found = disabled_directory_accounts(["gone01", "jdoe01", "gone02", "nobody01"], search=bound_search(directory))

    assert found == {"gone01", "gone02"}
    assert len(directory.searches) == 1
    assert directory.searches[0]["search_base"] == "dc=example,dc=edu"
    assert set(directory.searches[0]["attributes"]) == {"sAMAccountName", "userAccountControl"}


def test_lookup_searches_a_batch_at_a_time_with_each_name_once():
    directory = FakeDirectory({})

    disabled_directory_accounts(["a", "b", "c", "a", "d", "e"], search=bound_search(directory), batch_size=2)

    filters = [search["search_filter"] for search in directory.searches]
    assert filters == [
        "(|(sAMAccountName=a)(sAMAccountName=b))",
        "(|(sAMAccountName=c)(sAMAccountName=d))",
        "(|(sAMAccountName=e))",
    ]


def test_lookup_escapes_usernames():
    directory = FakeDirectory({})

    disabled_directory_accounts(["a*b)(x"], search=bound_search(directory))

    assert directory.searches[0]["search_filter"] == r"(|(sAMAccountName=a\2ab\29\28x))"


def test_lookup_matches_case_insensitively_and_returns_the_names_given():
    directory = FakeDirectory({"GONE01": 514})

    assert disabled_directory_accounts(["gone01"], search=bound_search(directory)) == {"gone01"}


def test_lookup_without_user_account_control_in_the_schema_finds_nobody_and_doesnt_search():
    directory = FakeDirectory({"gone01": 514}, attribute_types=("sAMAccountName",))

    assert disabled_directory_accounts(["gone01"], search=bound_search(directory)) == set()
    assert directory.searches == []


def test_lookup_of_nobody_doesnt_search():
    directory = FakeDirectory({"gone01": 514})

    assert disabled_directory_accounts([], search=bound_search(directory)) == set()
    assert directory.searches == []

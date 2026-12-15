"""The nightly sync asks the directory about each group member who isn't a current member: about 600
person-project pairs a night on p01 (2026-12-15), mostly disabled accounts of people still in Grouper
groups after they were Removed. Each pair opened its own LDAP connection (a TLS handshake, a bind and a
schema read) for two searches, and the same person was asked again for every group they're in.

utils.DirectoryLookup keeps each answer in Django's cache for an hour, shared by every batch and worker,
and asks over one connection per lookup object, which each batch makes once. Anywhere else, such as the
add-from-group view, the directory is asked afresh, since someone may just have had an account enabled.
"""

import time
from unittest.mock import patch

import pytest

from coldfront.core.project.models import ProjectUserRoleChoice, ProjectUserStatusChoice

from user_management.tasks import project_label, sync_project_users_batch
from user_management.utils import (
    ACCOUNT_DISABLED,
    ACCOUNT_ENABLED,
    ACCOUNT_MISSING,
    DIRECTORY_STATUS_CACHE_SECONDS,
    DirectoryLookup,
    UserAccountDisabledError,
    create_project_user_from_username,
    directory_account_status,
)

DIRECTORY = {
    "jdoe01": {"username": "jdoe01", "first_name": "Jane", "last_name": "Doe", "email": "jane.doe@example.edu"},
    "gone01": {"username": "gone01", "first_name": "Gil", "last_name": "Gone", "email": "gil.gone@example.edu"},
}
DISABLED = {"gone01"}


class CountingDirectory:
    """Stands in for LDAPUserSearch and directory_account_disabled, answering from DIRECTORY and counting
    the connections opened and the usernames asked about. `disabled` starts as DISABLED."""

    def __init__(self):
        self.disabled = set(DISABLED)
        self.connections = 0
        self.asked = []
        directory = self

        class Search:
            def __init__(self, user_search_string, search_by):
                directory.connections += 1

            def search_a_user(self, user_search_string=None, search_by="all_fields"):
                directory.asked.append(user_search_string)
                entry = DIRECTORY.get(user_search_string)
                return [entry] if entry else []

        self.search_class = Search

    def account_disabled(self, search, username):
        return username in self.disabled


@pytest.fixture
def directory():
    stand_in = CountingDirectory()
    with (
        patch("user_management.utils.LDAPUserSearch", stand_in.search_class),
        patch("user_management.utils.directory_account_disabled", stand_in.account_disabled),
    ):
        yield stand_in


@pytest.fixture
def choices(db):
    ProjectUserRoleChoice.objects.get_or_create(name="User")
    for name in ("Active", "Removed"):
        ProjectUserStatusChoice.objects.get_or_create(name=name)


def test_status_of_an_account_the_directory_does_not_have(directory):
    assert directory_account_status("nobody01") == {"state": ACCOUNT_MISSING}


def test_status_of_a_disabled_account(directory):
    assert directory_account_status("gone01") == {"state": ACCOUNT_DISABLED}


def test_status_of_an_enabled_account_carries_its_details(directory):
    assert directory_account_status("jdoe01") == {
        "state": ACCOUNT_ENABLED,
        "entry": {"first_name": "Jane", "last_name": "Doe", "email": "jane.doe@example.edu"},
    }


def test_status_asks_over_the_search_it_is_given(directory):
    search = directory.search_class("", "")

    directory_account_status("jdoe01", search=search)
    directory_account_status("gone01", search=search)

    assert directory.connections == 1


def test_lookup_asks_the_directory_once_for_a_username(directory):
    lookup = DirectoryLookup()

    first = lookup.account_status("jdoe01")
    second = lookup.account_status("jdoe01")

    assert first == second
    assert first["state"] == ACCOUNT_ENABLED
    assert directory.asked == ["jdoe01"]


def test_lookup_answers_are_shared_between_lookups(directory):
    # each batch makes its own lookup; the cache is shared, so a later batch doesn't ask again
    DirectoryLookup().account_status("gone01")

    assert DirectoryLookup().account_status("gone01") == {"state": ACCOUNT_DISABLED}
    assert directory.asked == ["gone01"]


def test_lookup_remembers_an_account_the_directory_does_not_have(directory):
    lookup = DirectoryLookup()

    lookup.account_status("nobody01")
    lookup.account_status("nobody01")

    assert directory.asked == ["nobody01"]


def test_lookup_opens_one_connection_for_all_it_asks(directory):
    lookup = DirectoryLookup()

    for username in ("jdoe01", "gone01", "nobody01"):
        lookup.account_status(username)

    assert directory.connections == 1


def test_lookup_opens_no_connection_when_the_cache_has_every_answer(directory):
    DirectoryLookup().account_status("jdoe01")
    directory.connections = 0

    DirectoryLookup().account_status("jdoe01")

    assert directory.connections == 0


def test_lookup_asks_again_once_the_answer_expires(directory):
    DirectoryLookup().account_status("gone01")

    later = time.time() + DIRECTORY_STATUS_CACHE_SECONDS + 1
    with patch("django.core.cache.backends.locmem.time.time", return_value=later):
        DirectoryLookup().account_status("gone01")

    assert directory.asked == ["gone01", "gone01"]


def test_create_through_a_lookup_uses_its_answers(directory, choices, make_project):
    project = make_project()
    lookup = DirectoryLookup()
    lookup.account_status("jdoe01")
    directory.asked.clear()

    project_user = create_project_user_from_username("jdoe01", project, lookup=lookup)

    assert directory.asked == []
    assert (project_user.user.first_name, project_user.user.email) == ("Jane", "jane.doe@example.edu")


def test_create_without_a_lookup_asks_the_directory_even_when_the_cache_has_an_answer(directory, choices, make_project):
    # the add-from-group view: someone whose account was just enabled is added at once
    project = make_project()
    DirectoryLookup().account_status("gone01")
    directory.disabled.discard("gone01")  # enabled again since

    project_user = create_project_user_from_username("gone01", project)

    assert project_user.status.name == "Active"


def test_create_through_a_lookup_refuses_a_disabled_account(directory, choices, make_project):
    project = make_project()

    with pytest.raises(UserAccountDisabledError):
        create_project_user_from_username("gone01", project, lookup=DirectoryLookup())


def test_a_batch_opens_one_connection_and_asks_once_for_someone_in_several_groups(
    directory, choices, make_project, make_member, grouper
):
    first = make_project(group="first_grp", admin_group="first_grp_admin")
    second = make_project(group="second_grp", admin_group="second_grp_admin")
    for group in ("first_grp", "second_grp"):
        grouper.add_user_to_group("gone01", group)
    make_member(second, "gone01", status="Removed")

    result = sync_project_users_batch([first.pk, second.pk])

    assert directory.asked == ["gone01"]
    assert directory.connections == 1
    assert result["projects"][project_label(first)]["disabled"] == ["gone01"]
    assert result["projects"][project_label(second)]["disabled_removed"] == ["gone01"]

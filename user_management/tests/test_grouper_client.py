import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from user_management.grouper_user_management_client import UserManagementClient


class GrouperError(Exception):
    """Stands in for grouper_client's own, which isn't an OSError. grouper_client isn't a dependency."""


@pytest.fixture
def adapter(monkeypatch):
    """The Grouper adapter around a mock grouper_client, whose adds and removals succeed."""
    client = MagicMock()
    client.add_members_to_group.return_value = {"in_group": ["alice"], "not_found": []}
    client.remove_members_from_group.return_value = {
        "not_in_group": ["alice"],
        "in_nested_group": [],
        "not_found": [],
    }
    library = SimpleNamespace(GrouperClient=lambda *config: client, GrouperError=GrouperError)
    monkeypatch.setitem(sys.modules, "grouper_client", library)
    return UserManagementClient()


def test_user_in_group_passes_the_library_its_own_argument_order(adapter):
    """The plugin's interface is (user, group); grouper_client's is_user_in_group is (group_name, username)."""
    adapter.user_in_group("alice", "hpc-group")

    adapter.client.is_user_in_group.assert_called_once_with("hpc-group", "alice")


def test_add_and_remove_pass_the_group_first(adapter):
    assert adapter.add_user_to_group("alice", "hpc-group") is True
    assert adapter.remove_user_from_group("alice", "hpc-group") is True

    adapter.client.add_members_to_group.assert_called_once_with("hpc-group", ["alice"])
    adapter.client.remove_members_from_group.assert_called_once_with("hpc-group", ["alice"])


def test_adding_someone_grouper_does_not_know_fails(adapter, caplog):
    adapter.client.add_members_to_group.return_value = {"in_group": [], "not_found": ["alice"]}

    assert adapter.add_user_to_group("alice", "hpc-group") is False
    assert "alice" in caplog.text


def test_removing_someone_still_in_a_nested_group_fails(adapter, caplog):
    adapter.client.remove_members_from_group.return_value = {
        "not_in_group": [],
        "in_nested_group": ["alice"],
        "not_found": [],
    }

    assert adapter.remove_user_from_group("alice", "hpc-group") is False
    assert "nested" in caplog.text


def test_get_group_members_gives_the_usernames(adapter):
    adapter.client.get_group_members.return_value = ["alice", "bob"]

    assert adapter.get_group_members("hpc-group") == ["alice", "bob"]


@pytest.mark.parametrize("error", [GrouperError("no such group"), OSError("connection refused")])
@pytest.mark.parametrize(
    "library_method, call, expected",
    [
        ("add_members_to_group", lambda adapter: adapter.add_user_to_group("alice", "hpc-group"), False),
        ("remove_members_from_group", lambda adapter: adapter.remove_user_from_group("alice", "hpc-group"), False),
        ("is_user_in_group", lambda adapter: adapter.user_in_group("alice", "hpc-group"), False),
        ("group_exists", lambda adapter: adapter.group_exists("hpc-group"), False),
        ("get_group_members", lambda adapter: adapter.get_group_members("hpc-group"), []),
        ("create_group", lambda adapter: adapter.create_group("hpc-group"), False),
    ],
)
def test_groupers_errors_are_logged_not_raised(adapter, caplog, library_method, call, expected, error):
    getattr(adapter.client, library_method).side_effect = error

    assert call(adapter) == expected
    assert str(error) in caplog.text

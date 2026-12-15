"""Fixtures for the pytest-style tests. The older tests are Django TestCase classes and don't use these, apart from
empty_cache, which applies to every test."""

from unittest.mock import patch

import pytest
from django.core.cache import cache

from coldfront.core.project.models import (
    AttributeType,
    Project,
    ProjectAttribute,
    ProjectAttributeType,
    ProjectStatusChoice,
    ProjectUser,
    ProjectUserRoleChoice,
    ProjectUserStatusChoice,
)
from coldfront.core.test_helpers.factories import FieldOfScienceFactory, UserFactory

from user_management.constants import ADMIN_GROUP_ATTRIBUTE_NAME, UNIX_GROUP_ATTRIBUTE_NAME
from user_management.tests.helpers import UserManagementClient as InMemoryGrouper


@pytest.fixture
def grouper():
    """One in-memory Grouper that every get_client() call returns, so membership persists between calls."""
    stand_in = InMemoryGrouper()
    with patch("user_management.utils.get_client", return_value=stand_in):
        yield stand_in


def project_attribute_type(name):
    text = AttributeType.objects.get_or_create(name="Text")[0]
    return ProjectAttributeType.objects.get_or_create(name=name, defaults={"attribute_type": text})[0]


@pytest.fixture
def make_project(db):
    """An Active project with the given Group and, optionally, Admin Group attributes."""

    def _make(group="coursegroup", admin_group="coursegroupadmin", status="Active", pi=None):
        project = Project.objects.create(
            title=f"project-{Project.objects.count() + 1}",
            pi=pi or UserFactory(),
            description="a project",
            field_of_science=FieldOfScienceFactory(),
            status=ProjectStatusChoice.objects.get_or_create(name=status)[0],
        )
        if group:
            set_project_attribute(project, UNIX_GROUP_ATTRIBUTE_NAME, group)
        if admin_group:
            set_project_attribute(project, ADMIN_GROUP_ATTRIBUTE_NAME, admin_group)
        return project

    return _make


def set_project_attribute(project, name, value):
    return ProjectAttribute.objects.create(project=project, proj_attr_type=project_attribute_type(name), value=value)


@pytest.fixture
def make_member(db):
    """Put a user on a project with the given role and status, as ColdFront's views do."""

    def _make(project, username, role="User", status="Active"):
        user = UserFactory(username=username)
        return ProjectUser.objects.create(
            project=project,
            user=user,
            role=ProjectUserRoleChoice.objects.get_or_create(name=role)[0],
            status=ProjectUserStatusChoice.objects.get_or_create(name=status)[0],
        )

    return _make


@pytest.fixture(autouse=True)
def empty_cache():
    """Django's cache emptied around each test: the nightly sync remembers directory answers in it
    (utils.DirectoryLookup), and one test's answers mustn't reach the next."""
    cache.clear()
    yield
    cache.clear()

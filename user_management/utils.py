import hashlib
import importlib.util
import inspect
import logging
import sys
from pathlib import Path

from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from django.db.models import Q
from ldap3.utils.conv import escape_filter_chars

from coldfront.core.allocation.models import Allocation
from coldfront.core.project.models import Project, ProjectUser, ProjectUserRoleChoice, ProjectUserStatusChoice
from coldfront.plugins.ldap_user_search.utils import LDAPUserSearch

from .constants import ADMIN_GROUP_ATTRIBUTE_NAME, UNIX_GROUP_ATTRIBUTE_NAME
from .user_management_client import UserManagementClient

logger = logging.getLogger(__name__)


class AlreadyMemberError(Exception):
    pass


class NotMemberError(Exception):
    pass


class GroupDoesNotExistError(Exception):
    pass


class GroupNameNotLowercaseError(Exception):
    """A new group's name isn't lowercase, and USER_MANAGEMENT_REQUIRE_LOWERCASE_GROUP_NAMES requires it."""


def lowercase_group_names_required() -> bool:
    """Whether a new group's name must be lowercase: the USER_MANAGEMENT_REQUIRE_LOWERCASE_GROUP_NAMES setting,
    on by default. Only creating a group is checked; existing groups keep their case."""
    return getattr(settings, "USER_MANAGEMENT_REQUIRE_LOWERCASE_GROUP_NAMES", True)


def set_project_user_status_to_pending(project_user_pk):
    """Sets the status of the project user to 'Pending'.
    This is used when there is an error adding the user to a group. We want to
    set the status to 'Pending' so that we can retry adding the user to the group
    and to ensure that the user is not considered 'Active' in Coldfront, where
    additional actions may have unexpected error conditions.
    """
    user_obj = ProjectUser.objects.get(pk=project_user_pk)
    pending_status = ProjectUserStatusChoice.objects.get(name="Pending")
    user_obj.status = pending_status
    user_obj.save()


def sync_batch_size() -> int:
    """How many projects each task of the nightly sync handles: USER_MANAGEMENT_SYNC_BATCH_SIZE, 25 by default.

    Raises ImproperlyConfigured for anything but a whole number of at least 1, so a bad setting fails the
    nightly task visibly rather than syncing nothing.
    """
    size = getattr(settings, "USER_MANAGEMENT_SYNC_BATCH_SIZE", 25)
    if type(size) is not int or size < 1:
        raise ImproperlyConfigured(
            f"USER_MANAGEMENT_SYNC_BATCH_SIZE must be a whole number of at least 1, not {size!r}"
        )
    return size


def get_project_attribute_values_set(project, attribute_name):
    attr = project.projectattribute_set.filter(proj_attr_type__name=attribute_name).all()
    return set(a.value for a in attr)


def _add_user_to_group(user: str, group: str, client: UserManagementClient) -> None:
    group_exists = client.group_exists(group)
    if not group_exists:
        if lowercase_group_names_required() and group != group.lower():
            raise GroupNameNotLowercaseError(
                f"group {group} doesn't exist and its name isn't lowercase, so it wasn't created. Make the name "
                "lowercase, or set USER_MANAGEMENT_REQUIRE_LOWERCASE_GROUP_NAMES = False to allow mixed case."
            )
        logger.info("Creating group %s...", group)
        client.create_group(group)
    if client.user_in_group(user, group):
        raise AlreadyMemberError(f"user {user} is already a member of group {group}")
    else:
        client.add_user_to_group(user, group)


def _remove_user_from_group(user: str, group: str, client: UserManagementClient) -> None:
    group_exists = client.group_exists(group)
    if not group_exists:
        raise GroupDoesNotExistError(f"group {group} does not exist in grouper")
    if not client.user_in_group(user, group):
        raise NotMemberError(f"user {user} is not a member of group {group}")
    client.remove_user_from_group(user, group)


def add_user_to_group_set(user: str, groups: set[str], error_callback=None, callback_args=None) -> None:  # noqa: C901 - to split: two ifs for the message, not four
    client = get_client()
    # validate that groups is a set
    if not isinstance(groups, set):
        raise ValueError("groups must be a set of group names")
    successful_additions = []
    failed_additions = []
    for group in groups:
        try:
            _add_user_to_group(user, group, client)
        except AlreadyMemberError:
            failed_additions.append(group)
            logger.warning("User %s is already a member of group %s", user, group)
        # pylint: disable=broad-except
        except Exception as e:  # Catch all other exceptions
            failed_additions.append(group)
            logger.error("Failed adding user %s to group %s: %s", user, group, e)
            if error_callback:
                if callback_args:
                    error_callback(*callback_args)
                else:
                    error_callback()
        else:
            successful_additions.append(group)
            logger.info("Added user %s to group %s successfully", user, group)
    message = ""
    if not successful_additions and not failed_additions:
        message = f"No groups were provided to add user {user} to."
    if not successful_additions and failed_additions:
        message = f"Failed to add user {user} to groups [{', '.join(failed_additions)}]."
    if successful_additions and not failed_additions:
        message = f"User {user} added to groups [{', '.join(successful_additions)}] successfully."
    if successful_additions and failed_additions:
        message = f"User {user} added to groups [{', '.join(successful_additions)}] successfully. Failed to add user {user} to groups [{', '.join(failed_additions)}]."
    return {"message": message, "successful_additions": successful_additions, "failed_additions": failed_additions}


def remove_user_from_group_set(user: str, groups: set[str], error_callback=None, callback_args=None) -> None:
    client = get_client()
    # validate that groups is a set
    if not isinstance(groups, set):
        raise ValueError("groups must be a set of group names")
    for group in groups:
        try:
            _remove_user_from_group(user, group, client)
        except NotMemberError:
            logger.warning("User %s is not a member of group %s", user, group)
        except GroupDoesNotExistError:
            logger.warning("Group %s does not exist in grouper", group)
        # pylint: disable=broad-except
        except Exception as e:  # Catch all other exceptions
            logger.error("Failed removing user %s from group %s: %s", user, group, e)
            if error_callback:
                if callback_args:
                    error_callback(*callback_args)
                else:
                    error_callback()
        else:
            logger.info("Removed user %s from group %s successfully", user, group)


def collect_other_allocation_user_groups(user, group_attribute_name, current_allocation_id) -> list[str]:
    other_user_allocations = (
        Allocation.objects.filter(
            allocationuser__user=user,
            allocationuser__status__name="Active",
            status__name="Active",
            allocationattribute__allocation_attribute_type__name=group_attribute_name,
        )
        .exclude(pk=current_allocation_id)
        .distinct()
    )

    other_groups = []
    for a in other_user_allocations:
        other_groups.extend(a.get_attribute_list(group_attribute_name))
    return set(other_groups)


def collect_other_project_user_groups(user, group_attribute_name, current_project_id) -> set[str]:
    other_user_projects = (
        Project.objects.filter(
            projectuser__user=user,
            projectuser__status__name="Active",
            status__name="Active",
            projectattribute__proj_attr_type__name=group_attribute_name,
        )
        .exclude(pk=current_project_id)
        .distinct()
    )

    other_groups = []
    for p in other_user_projects:
        other_groups.extend(get_project_attribute_values_set(p, group_attribute_name))
    return set(other_groups)


class UserNotInDirectoryError(Exception):
    """The directory (LDAP) has no account for a username, so it isn't added to a project."""


class UserAccountDisabledError(Exception):
    """The directory has the username's account but it's disabled, so it isn't added to a project."""


#: Active Directory's userAccountControl flag for a disabled account (ACCOUNTDISABLE)
ACCOUNT_DISABLED_FLAG = 0x2


def directory_account_disabled(search, username) -> bool:
    """Whether the directory marks `username`'s account disabled, over `search`'s connection.

    `search` is a bound LDAPUserSearch. Reads Active Directory's userAccountControl and tests its
    ACCOUNTDISABLE flag. False when the directory has no userAccountControl attribute (an LDAP server
    that isn't AD), no entry for the username, or no value: then nothing says the account is disabled.
    """
    connection = search.conn
    schema = connection.server.schema
    # ldap3 refuses a search naming an attribute the loaded schema doesn't have
    if schema is not None and "useraccountcontrol" not in {name.lower() for name in schema.attribute_types}:
        return False
    username_attribute = search.ATTRIBUTE_MAP[search.USERNAME_ONLY_ATTR]
    connection.search(
        search_base=search.LDAP_USER_SEARCH_BASE,
        search_filter=f"({username_attribute}={escape_filter_chars(username)})",
        attributes=["userAccountControl"],
        size_limit=1,
    )
    if not connection.entries:
        return False
    values = connection.entries[0].entry_attributes_as_dict.get("userAccountControl") or []
    if not values:
        return False
    return bool(int(values[0]) & ACCOUNT_DISABLED_FLAG)


def disabled_directory_accounts(usernames, search=None, batch_size=100) -> set[str]:
    """Which of `usernames` the directory marks disabled, looked up a batch at a time.

    One search per `batch_size` distinct usernames, matched case-insensitively, reading each found
    account's userAccountControl as directory_account_disabled does. Returns the usernames as
    given. A username the directory doesn't have isn't disabled; nor is anyone, when the directory
    has no userAccountControl attribute. `search` is a bound LDAPUserSearch, by default a new one.
    """
    # first spelling of each, by its lowercase form, in the order given
    given = {}
    for username in usernames:
        given.setdefault(username.lower(), username)
    if not given:
        return set()
    search = search or LDAPUserSearch("", "")
    connection = search.conn
    schema = connection.server.schema
    # ldap3 refuses a search naming an attribute the loaded schema doesn't have
    if schema is not None and "useraccountcontrol" not in {name.lower() for name in schema.attribute_types}:
        return set()
    username_attribute = search.ATTRIBUTE_MAP[search.USERNAME_ONLY_ATTR]
    names = list(given.values())
    disabled = set()
    for start in range(0, len(names), batch_size):
        batch = names[start : start + batch_size]
        terms = "".join(f"({username_attribute}={escape_filter_chars(name)})" for name in batch)
        connection.search(
            search_base=search.LDAP_USER_SEARCH_BASE,
            search_filter=f"(|{terms})",
            attributes=[username_attribute, "userAccountControl"],
            size_limit=0,
        )
        for entry in connection.entries:
            attributes = entry.entry_attributes_as_dict
            found = (attributes.get(username_attribute) or [None])[0]
            flags = (attributes.get("userAccountControl") or [None])[0]
            if found is None or flags is None or not int(flags) & ACCOUNT_DISABLED_FLAG:
                continue
            if str(found).lower() in given:
                disabled.add(given[str(found).lower()])
    return disabled


#: directory_account_status's states: the directory has no account, has a disabled one, or an enabled one
ACCOUNT_MISSING = "missing"
ACCOUNT_DISABLED = "disabled"
ACCOUNT_ENABLED = "enabled"

#: How long DirectoryLookup remembers the directory's answer for a username. An hour covers a nightly run, so each
#: person is looked up once a night however many groups they're in, and the next night asks again.
DIRECTORY_STATUS_CACHE_SECONDS = 60 * 60


def directory_account_status(username, search=None) -> dict:
    """What the directory says about `username`'s account, asked now.

    `{"state": ACCOUNT_MISSING}` when the directory has no account, `{"state": ACCOUNT_DISABLED}` when
    directory_account_disabled says it's disabled, otherwise `{"state": ACCOUNT_ENABLED, "entry": {...}}`
    with the account's `first_name`, `last_name` and `email` as strings. `search` is a bound
    LDAPUserSearch to ask over, by default a new one.
    """
    search = search or LDAPUserSearch("", "")
    results = search.search_a_user(username, "username_only")
    if not results:
        return {"state": ACCOUNT_MISSING}
    if directory_account_disabled(search, username):
        return {"state": ACCOUNT_DISABLED}
    # plain strings, so the answer can be cached whatever the directory's values are
    entry = {field: str(results[0].get(field) or "") for field in ("first_name", "last_name", "email")}
    return {"state": ACCOUNT_ENABLED, "entry": entry}


class DirectoryLookup:
    """directory_account_status for the nightly sync: remembered in Django's cache, and over one connection.

    Answers are kept for DIRECTORY_STATUS_CACHE_SECONDS in Django's cache, which on the hosts is Redis, so
    every batch and worker of a run shares them. A username the cache doesn't have is asked over one
    LDAPUserSearch, opened when first needed and kept for this object's life, so a batch binds once.

    Not ttl_cache: its key is built from every argument, and the connection would have to be one.

    Only for the nightly sync. Anywhere someone may have just had an account enabled, such as the
    add-from-group view, ask directory_account_status, which never answers from the cache.
    """

    def __init__(self):
        self._search = None

    def account_status(self, username) -> dict:
        """directory_account_status for `username`, from the cache when it has it."""
        # hashed: Django warns about keys with spaces, and a username read wrongly from a group can have them
        cache_key = "user_management:directory_account_status:" + hashlib.sha256(username.encode()).hexdigest()
        status = cache.get(cache_key)
        if status is None:
            if self._search is None:
                self._search = LDAPUserSearch("", "")
            status = directory_account_status(username, search=self._search)
            cache.set(cache_key, status, timeout=DIRECTORY_STATUS_CACHE_SECONDS)
        return status


def create_project_user_from_username(username, project, role="User", status="Active", lookup=None):
    """
    Make `username` a member of `project`, creating their ColdFront user if there isn't one yet.

    Only for people the directory (LDAP) knows: for any other username it raises
    UserNotInDirectoryError and creates nothing, whether or not ColdFront already has a user by that
    name. An external group can list usernames that aren't real accounts, such as one parsed
    wrongly from a display name, or someone who has left.

    Nor for an account the directory marks disabled (directory_account_disabled): it raises
    UserAccountDisabledError and creates nothing. Groups keep people who are no longer at the
    institution, whose disabled accounts are still in the directory.

    Someone with a Removed membership of the project gets it back, with `role` and `status`: a
    project has one row per person. A membership in any other status is returned as it is.

    `lookup` is a DirectoryLookup to ask the directory through, for the nightly sync; by default the
    directory is asked now (directory_account_status).
    """
    account = lookup.account_status(username) if lookup else directory_account_status(username)
    if account["state"] == ACCOUNT_MISSING:
        raise UserNotInDirectoryError(f"The directory has no account for {username}.")
    if account["state"] == ACCOUNT_DISABLED:
        raise UserAccountDisabledError(f"The directory has {username}'s account, but it's disabled.")

    user_obj, created = User.objects.get_or_create(username=username)
    if created:
        user_obj.first_name = account["entry"]["first_name"]
        user_obj.last_name = account["entry"]["last_name"]
        user_obj.email = account["entry"]["email"]
        user_obj.save()

    pu_role = ProjectUserRoleChoice.objects.get(name=role)
    pu_status = ProjectUserStatusChoice.objects.get(name=status)
    # one row per person and project: a Removed one is made current again, any other left as it is
    project_user = ProjectUser.objects.filter(user=user_obj, project=project).select_related("status").first()
    # Race: checked, then created, without a lock. A sync of the same project running at the same moment
    # can create the row in between; ProjectUser's unique (user, project) makes this create raise an
    # IntegrityError then, rather than add a second row.
    if project_user is None:
        return ProjectUser.objects.create(user=user_obj, project=project, role=pu_role, status=pu_status)
    if project_user.status.name == "Removed":
        project_user.role = pu_role
        project_user.status = pu_status
        project_user.save()
    return project_user


def _get_client_module():
    default_path = Path(sys.modules["user_management"].__file__).parent / "grouper_user_management_client.py"
    path = (
        Path(settings.USER_MANAGEMENT_CLIENT_PATH)
        if hasattr(settings, "USER_MANAGEMENT_CLIENT_PATH") and len(settings.USER_MANAGEMENT_CLIENT_PATH) > 0
        else default_path
    )
    module_name = path.stem

    if module_name in sys.modules:
        return sys.modules[module_name]

    spec = importlib.util.spec_from_file_location(module_name, path.as_posix())
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def get_client_class():
    """Returns an instance of the UserManagementClient subclass as specified in settings."""
    client_module = _get_client_module()
    classes = []
    for _, obj in inspect.getmembers(client_module, inspect.isclass):
        # Filter out imported classes and only include classes defined in this module
        if obj.__module__ == client_module.__name__ and issubclass(obj, UserManagementClient):
            classes.append(obj)
    if len(classes) != 1:
        raise ImportError(
            f"Expected exactly one UserManagementClient subclass in {client_module.__name__}, found {len(classes)}"
        )
    return classes[0]


def get_client() -> UserManagementClient:
    """Returns an instance of the UserManagementClient subclass as specified in settings."""
    client_class = get_client_class()
    return client_class()


def get_project_group_members_from_external(project_pk):
    """
    Get all members of the project's groups from the external system. This is a potentially long-running task that should be run asynchronously.
    """
    project = Project.objects.get(pk=project_pk)
    groups = get_project_attribute_values_set(project, UNIX_GROUP_ATTRIBUTE_NAME)
    if len(groups) == 0:
        logger.info("Project does not have any groups. Nothing to sync")
        raise ValueError("Project does not have any groups.")
    if len(groups) > 1:
        logger.warning(
            "Project has multiple groups defined. This is not supported. Will sync users from the first group only: %s",
            groups,
        )
    usernames = set()
    client = get_client()
    group = list(groups)[0]
    if not client.group_exists(group):
        logger.warning("Group %s does not exist in external system. Skipping group.", group)
        raise GroupDoesNotExistError(f"group {group} does not exist in external system")
    group_members = client.get_group_members(group)
    usernames.update(group_members)
    return group, usernames


def get_admin_groups(project) -> set[str]:
    """The project's Admin Group attribute values: none for a project without the attribute."""
    return get_project_attribute_values_set(project, ADMIN_GROUP_ATTRIBUTE_NAME)


def is_project_admin(project, user) -> bool:
    """Whether `user` belongs in `project`'s Admin Group: they're its PI, or an Active Manager of it."""
    if user.pk == project.pi_id:
        return True
    return ProjectUser.objects.filter(project=project, user=user, role__name="Manager", status__name="Active").exists()


def collect_other_project_admin_groups(user, current_project_id) -> set[str]:
    """The Admin Groups of the user's other Active projects in which they're an admin (PI or Active Manager).

    Removing someone from a project's Admin Group leaves them in it when one of these is the same group.
    """
    admin_of = Q(pi=user) | Q(
        projectuser__user=user, projectuser__role__name="Manager", projectuser__status__name="Active"
    )
    projects = (
        Project.objects.filter(
            admin_of, status__name="Active", projectattribute__proj_attr_type__name=ADMIN_GROUP_ATTRIBUTE_NAME
        )
        .exclude(pk=current_project_id)
        .distinct()
    )
    groups = set()
    for project in projects:
        groups |= get_admin_groups(project)
    return groups

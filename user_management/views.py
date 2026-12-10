from django.contrib.auth.decorators import user_passes_test
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_GET, require_POST

from coldfront.core.project.models import Project, ProjectUser

from user_management.tasks import add_project_user_to_allocations
from user_management.utils import (
    UserAccountDisabledError,
    UserNotInDirectoryError,
    create_project_user_from_username,
    get_project_group_members_from_external,
)


@require_GET
@csrf_protect
@user_passes_test(lambda u: u.is_superuser)
def get_group_members(request, project_id) -> list[str]:
    members = []
    group, ext_members = get_project_group_members_from_external(project_id)
    project_users = ProjectUser.objects.filter(project_id=project_id, status__name="Active").distinct()
    if project_users.exists():
        for pu in project_users:
            members.append(
                {
                    "user": {
                        "username": pu.user.username,
                        "first_name": pu.user.first_name,
                        "last_name": pu.user.last_name,
                        "email": pu.user.email,
                    },
                    "source_match": pu.user.username in ext_members,
                }
            )
    missing_members = ext_members - set(project_users.values_list("user__username", flat=True))
    return JsonResponse({"members": members, "group": group, "missing_users": list(missing_members)}, status=200)


@require_POST
@csrf_protect
@user_passes_test(lambda u: u.is_superuser)
def add_group_members_from_external(request, project_id) -> list[str]:
    members = []
    group, ext_members = get_project_group_members_from_external(project_id)
    # as the sync: anyone without a current membership, including a Removed member, who is brought back
    current = ProjectUser.objects.filter(project_id=project_id).exclude(status__name="Removed")
    missing_members = ext_members - set(current.values_list("user__username", flat=True))
    project = Project.objects.get(pk=project_id)
    skipped = []
    for username in sorted(member for member in missing_members if member):
        try:
            project_user = create_project_user_from_username(username, project, role="User", status="Active")
        except UserNotInDirectoryError:
            skipped.append({"username": username, "reason": "not in the directory"})
        except UserAccountDisabledError:
            skipped.append({"username": username, "reason": "account disabled"})
        else:
            add_project_user_to_allocations(project_user.pk)
            members.append({"username": username})
    return JsonResponse({"members_added": members, "skipped": skipped, "group": group}, status=200)

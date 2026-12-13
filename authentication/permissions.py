
from rest_framework.permissions import BasePermission


class BaseRolePermission(BasePermission):
    allowed_roles = []

    def has_permission(self, request, view):
        if not request.user.is_authenticated:
            return False

        if not request.user.is_active:
            return False

        if request.user.is_superuser:
            return True

        if not request.user.school_id:
            return False

        if not request.user.school.active_status:
            return False

        return request.user.role in self.allowed_roles


class IsSchoolAdmin(BaseRolePermission):
    allowed_roles = ['school_admin']


class IsPrincipal(BaseRolePermission):
    allowed_roles = ['principal']


class IsTeacher(BaseRolePermission):
    allowed_roles = ['teacher']


class IsStudent(BaseRolePermission):
    allowed_roles = ['student']


class IsParent(BaseRolePermission):
    allowed_roles = ['parent']


class IsAccountant(BaseRolePermission):
    allowed_roles = ['accountant']

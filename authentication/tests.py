from django.conf import settings
from django.test import SimpleTestCase, override_settings
from types import SimpleNamespace

from authentication.models import RoleChoices
from authentication.permissions import IsStudent
from authentication.serializers import RegisterSerializer, UserSerializer
from authentication.views import LoginView
from utilities.serializers import SchoolProfileSerializer

# Create your tests here.


class RegistrationSecurityTests(SimpleTestCase):
    @override_settings(AUTH_PASSWORD_VALIDATORS=[
        {
            'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
            'OPTIONS': {'min_length': 12},
        },
    ])
    def test_registration_rejects_password_below_configured_minimum(self):
        serializer = RegisterSerializer(data={
            'username': 'new_student',
            'email': 'student@example.com',
            'password': 'short',
            'role': RoleChoices.STUDENT,
        })
        serializer.fields['username'].validators = []
        serializer.fields['email'].validators = []

        self.assertFalse(serializer.is_valid())
        self.assertIn('password', serializer.errors)

    def test_school_admin_role_cannot_be_assigned(self):
        for serializer_class in (RegisterSerializer, UserSerializer):
            with self.subTest(serializer=serializer_class.__name__):
                serializer = serializer_class(data={'role': RoleChoices.SCHOOL_ADMIN})
                self.assertFalse(serializer.is_valid())
                self.assertIn('role', serializer.errors)

    def test_login_uses_anonymous_throttle(self):
        from rest_framework.throttling import AnonRateThrottle

        self.assertEqual(LoginView.throttle_classes, [AnonRateThrottle])
        self.assertEqual(settings.REST_FRAMEWORK['DEFAULT_THROTTLE_RATES']['anon'], '5/minute')


class SchoolProfileSecurityTests(SimpleTestCase):
    def test_active_status_is_read_only(self):
        serializer = SchoolProfileSerializer(
            data={'active_status': False},
            partial=True,
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertNotIn('active_status', serializer.validated_data)


class RolePermissionSecurityTests(SimpleTestCase):
    def test_inactive_user_is_rejected(self):
        user = SimpleNamespace(
            is_authenticated=True,
            is_active=False,
            is_superuser=False,
            school_id=1,
        )

        self.assertFalse(IsStudent().has_permission(SimpleNamespace(user=user), None))

    def test_user_with_inactive_school_is_rejected(self):
        user = SimpleNamespace(
            is_authenticated=True,
            is_active=True,
            is_superuser=False,
            school_id=1,
            school=SimpleNamespace(active_status=False),
            role=RoleChoices.STUDENT,
        )

        self.assertFalse(IsStudent().has_permission(SimpleNamespace(user=user), None))


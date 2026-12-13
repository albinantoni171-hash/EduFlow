from rest_framework import serializers
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from .models import User


SCHOOL_ADMIN_ASSIGNABLE_ROLES = {
    'principal',
    'teacher',
    'student',
    'parent',
    'accountant',
}

class UserSerializer(serializers.ModelSerializer):

    class Meta:
        model = User
        fields = ['id', 'first_name', 'last_name', 'username', 'email', 'role']

    def validate_role(self, value):
        if value not in SCHOOL_ADMIN_ASSIGNABLE_ROLES:
            raise serializers.ValidationError('This role cannot be assigned through this endpoint.')

        return value

class RegisterSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True)
    last_name = serializers.CharField(required=False, allow_blank=True)

    class Meta:
        model = User
        fields = [
            'first_name',
            'last_name',
            'username',
            'email',
            'password',
            'role'
        ]

    def validate_role(self, value):
        if value not in SCHOOL_ADMIN_ASSIGNABLE_ROLES:
            raise serializers.ValidationError(
                'This role cannot be assigned through this endpoint.'
            )

        return value

    def validate(self, attrs):
        candidate_user = User(
            username=attrs.get('username', ''),
            email=attrs.get('email', ''),
            first_name=attrs.get('first_name', ''),
            last_name=attrs.get('last_name', ''),
        )
        try:
            validate_password(attrs['password'], user=candidate_user)
        except DjangoValidationError as exc:
            raise serializers.ValidationError({'password': list(exc.messages)})
        return attrs

    def create(self, validated_data):
        user = User.objects.create_user(**validated_data)
        return user

from django.contrib.auth.models import AbstractUser
from django.db import models

class RoleChoices(models.TextChoices):
    SCHOOL_ADMIN = 'school_admin', 'School Admin'
    PRINCIPAL = 'principal', 'Principal'
    TEACHER = 'teacher', 'Teacher'
    STUDENT = 'student', 'Student'
    PARENT = 'parent', 'Parent'
    ACCOUNTANT = 'accountant', 'Accountant'

class User(AbstractUser):
    role = models.CharField(max_length=20,choices=RoleChoices.choices,default='student')
    email = models.EmailField(unique=True)
    school = models.ForeignKey('utilities.SchoolProfile',on_delete=models.PROTECT,related_name='users')

    class Meta:
        verbose_name = 'User'
        verbose_name_plural = 'Users'

    def __str__(self):
        return self.username
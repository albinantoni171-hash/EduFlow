from django.urls import path
from .views import LoginView,RegisterView,ProtectedView
from .views import SchoolAdminView,PrincipalView,TeacherView,StudentView,ParentView,AccountantView
from rest_framework_simplejwt.views import TokenRefreshView
from rest_framework_simplejwt.views import TokenVerifyView
from .views import SchoolUserListView,SchoolUserDetailView

urlpatterns = [
    path('login/', LoginView.as_view(),name='login'),
    path('register/', RegisterView.as_view(),name='register'),
    path('token/refresh/', TokenRefreshView.as_view(),name='token_refresh'),
    path('token/verify/', TokenVerifyView.as_view(),name='token_verify'),
    path('protected/',ProtectedView.as_view(),name='protected'),
    path('school-admin/',SchoolAdminView.as_view(),name='school-admin'),
    path('principal/',PrincipalView.as_view(),name='principal'),
    path('teacher/',TeacherView.as_view(),name='teacher'),
    path('student/',StudentView.as_view(),name='student'),
    path('parent/',ParentView.as_view(),name='parent'),
    path('accountant/',AccountantView.as_view(),name='accountant'),
    path('users/', SchoolUserListView.as_view(), name='school-users'),
    path('users/<int:pk>/', SchoolUserDetailView.as_view(), name='school-user-detail'),
]
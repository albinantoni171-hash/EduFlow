from django.contrib.auth import authenticate
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from rest_framework_simplejwt.tokens import RefreshToken
from .serializers import UserSerializer,RegisterSerializer
from rest_framework.permissions import AllowAny
from rest_framework.permissions import IsAuthenticated
from rest_framework.throttling import AnonRateThrottle
from django.db import transaction
from .models import User
from .permissions import IsSchoolAdmin,IsPrincipal,IsTeacher,IsStudent,IsParent,IsAccountant
from utilities.models import TimetableEntry, _lock_school_for_scheduling

class LoginView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [AnonRateThrottle]

    def post(self, request, *args, **kwargs):
        username = request.data.get('username')
        password = request.data.get('password')
        user = authenticate(username=username, password=password)

        if user:
            refresh_token = RefreshToken.for_user(user)
            access_token = refresh_token.access_token
            data = {'refresh': str(refresh_token),'access': str(access_token),'user': UserSerializer(user).data}
            return Response(data, status=200)

        data = {'msg': 'incorrect username or password'}
        return Response(data, status=400)


class RegisterView(APIView):
    permission_classes = [IsSchoolAdmin]
    serializer_class = RegisterSerializer

    def post(self, request, *args, **kwargs):
        serializer = self.serializer_class(data=request.data)

        if serializer.is_valid():
            user = serializer.save(school=request.user.school)

            data = {
                'msg': 'account successfully created',
                'user': UserSerializer(user).data
            }

            return Response(data, status=201)

        return Response(serializer.errors, status=400)


class ProtectedView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, *args, **kwargs):
        data = {'msg': 'You are authenticated successfully','username': request.user.username,'role': request.user.role}

        return Response(data, status=200)

class SchoolAdminView(APIView):
    permission_classes = [IsSchoolAdmin]

    def get(self,request,*args,**kwargs):
        data = {'msg':'Welcome School Admin','username':request.user.username,'role':request.user.role}

        return(Response(data,status=200))

class PrincipalView(APIView):
    permission_classes = [IsPrincipal]

    def get(self,request,*args,**kwargs):
        data = {'msg':'Welcome Principal','username':request.user.username,'role':request.user.role}

        return(Response(data, status=200))

class TeacherView(APIView):
    permission_classes = [IsTeacher]

    def get(self,request,*args,**kwargs):
        data = {'msg':'Welcome Teacher','username':request.user.username,'role':request.user.role}

        return(Response(data,status=200))

class StudentView(APIView):
    permission_classes = [IsStudent]

    def get(self,request,*args,**kwargs):
        data = {'msg':'Welcome Student','username':request.user.username,'role':request.user.role}

        return(Response(data,status=200))

class ParentView(APIView):
    permission_classes = [IsParent]

    def get(self,request,*args,**kwargs):
        data = {'msg':'Welcome Parent','username':request.user.username,'role':request.user.role}

        return(Response(data,status=200))

class AccountantView(APIView):
    permission_classes = [IsAccountant]

    def get(self,request,*args,**kwargs):
        data = {'msg':'Welcome Accountant','username':request.user.username,'role':request.user.role}

        return(Response(data,status=200))


class SchoolUserListView(APIView):
    permission_classes = [IsSchoolAdmin]
    serializer_class = UserSerializer

    def get(self, request, *args, **kwargs):
        users = User.objects.filter(school_id=request.user.school_id).order_by('id')

        serializer = self.serializer_class(users, many=True)

        return Response(serializer.data, status=200)


class SchoolUserDetailView(APIView):
    permission_classes = [IsSchoolAdmin]
    serializer_class = UserSerializer

    def get(self, request, pk, *args, **kwargs):
        try:
            user = User.objects.get(id=pk,school_id=request.user.school_id)

        except User.DoesNotExist:
            return Response({'msg': 'User not found'},status=404)

        serializer = self.serializer_class(user)

        return Response(serializer.data, status=200)

    def patch(self, request, pk, *args, **kwargs):
        try:
            user = User.objects.get(id=pk,school_id=request.user.school_id)

        except User.DoesNotExist:
            return Response({'msg': 'User not found'},status=404)

        if user.id == request.user.id:
            return Response({'msg': 'You cannot update your own account through this endpoint.'},status=400)

        serializer = self.serializer_class(user,data=request.data,partial=True)

        if serializer.is_valid():
            serializer.save()
            return Response({'msg': 'User updated successfully','user': serializer.data},status=200)
        return Response(serializer.errors, status=400)

    def delete(self,request,pk,*args,**kwargs):
        try:
            user=User.objects.get(id=pk,school_id=request.user.school_id)

        except User.DoesNotExist:
            return Response({'msg':'User not found'},status=404)

        if user.id==request.user.id:
            return Response({'msg':'You cannot deactivate your own account'},status=400)

        with transaction.atomic():
            _lock_school_for_scheduling(request.user.school_id)
            # Reload after acquiring the lock so dependency checks use current state.
            try:
                user = User.objects.get(id=pk, school_id=request.user.school_id)
            except User.DoesNotExist:
                return Response({'msg': 'User not found'}, status=404)
            if user.role == 'teacher' and TimetableEntry.objects.filter(
                teacher=user,
                active_status=True,
            ).exists():
                return Response({
                    'is_active': ['Cannot deactivate a teacher with active timetable assignments.']
                }, status=400)

            user.is_active=False
            user.save(update_fields=['is_active'])

        return Response({'msg':'User account deactivated'},status=200)


from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from rest_framework.permissions import BasePermission
from rest_framework.pagination import PageNumberPagination
from django.db import IntegrityError, transaction
from django.db.models import Count, Exists, F, OuterRef, Q, Sum, Window
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework.exceptions import ValidationError as DRFValidationError
from django.db.models.functions import RowNumber
from django.utils import timezone
from calendar import monthrange
from datetime import date
from decimal import Decimal
from authentication.permissions import IsSchoolAdmin
from authentication.models import User
from .serializers import (
    AcademicYearSerializer,
    AttendanceClassReportQuerySerializer,
    AttendanceDailyReportQuerySerializer,
    AttendanceMonthlyReportQuerySerializer,
    AttendanceRecordSerializer,
    BulkAttendanceSerializer,
    ClassRoomSerializer,
    ClassSectionSerializer,
    EnrollmentSerializer,
    ExaminationSerializer,
    ExaminationScheduleSerializer,
    GradingSchemeSerializer,
    GradeBandSerializer,
    PeriodTimingSerializer,
    ParentSerializer,
    SchoolProfileSerializer,
    StudentSerializer,
    StudentParentSerializer,
    SubjectSerializer,
    TimetableEntryFilterSerializer,
    TimetableEntryReadSerializer,
    TimetableReadFilterSerializer,
    TimetableEntrySerializer,
    teacher_has_active_attendance_assignment,
    StudentMarkSerializer,
    BulkStudentMarkSerializer,
    MarkCorrectionSerializer,
    ExaminationResultSerializer,
    FeeCategorySerializer,
    FeePaymentCreateSerializer,
    FeePaymentSerializer,
    FeeStructureSerializer,
    OutstandingFeeFilterSerializer,
    PaymentReceiptSerializer,
    StudentFeeSerializer,
)
from .models import (
    AcademicYear,
    AttendanceAudit,
    AttendanceRecord,
    ClassRoom,
    ClassSection,
    Enrollment,
    ExamResult,
    Examination,
    ExaminationSchedule,
    FeeCategory,
    FeePayment,
    FeeStructure,
    GradeBand,
    GradingScheme,
    Parent,
    PaymentReceipt,
    PeriodTiming,
    SchoolProfile,
    Student,
    StudentFee,
    StudentParent,
    Subject,
    TimetableEntry,
    StudentMark,
    ExaminationSchedule,
    _lock_school_for_scheduling,
)
from .services import (
    FeePaymentError,
    StudentFeeAssignmentError,
    StudentMarkCorrectionError,
    assign_student_fee,
    correct_student_mark,
    record_fee_payment,
)
from .services import ExaminationPublicationError, publish_examination


class IsAcademicYearSchoolAdmin(IsSchoolAdmin):
    def has_permission(self, request, view):
        if not super().has_permission(request, view):
            return False

        user = request.user
        return (
            user.is_active
            and user.role == 'school_admin'
            and bool(user.school_id)
            and user.school.active_status
        )


class IsAttendanceManager(BasePermission):
    """Active school admins and teachers may work with assigned attendance."""

    def has_permission(self, request, view):
        user = request.user
        return bool(
            user.is_authenticated and user.is_active and user.school_id
            and user.school.active_status and user.role in {'school_admin', 'teacher'}
        )


class IsTimetableReadUser(BasePermission):
    allowed_roles = {'school_admin', 'teacher', 'student', 'parent'}

    def has_permission(self, request, view):
        user = request.user
        if not user.is_authenticated or not user.is_active or user.role not in self.allowed_roles:
            return False
        if not user.school_id:
            return False
        return user.school.active_status


class IsExaminationScheduleReaderOrAdmin(BasePermission):
    """Admins manage school schedules; teachers can read their own assignments."""

    def has_permission(self, request, view):
        user = request.user
        if not user.is_authenticated or not user.is_active or not user.school_id:
            return False
        if not user.school.active_status:
            return False
        if user.role == 'school_admin':
            return True
        return user.role == 'teacher' and request.method in {'GET', 'HEAD', 'OPTIONS'}


class IsMarkEntryUser(BasePermission):
    """Active school admins and teachers may use marks endpoints."""

    def has_permission(self, request, view):
        user = request.user
        return bool(
            user.is_authenticated and user.is_active and user.school_id
            and user.school.active_status and user.role in {'school_admin', 'teacher'}
        )


class IsExaminationResultStaff(BasePermission):
    """School staff who may read published examination results."""

    def has_permission(self, request, view):
        user = request.user
        return bool(
            user.is_authenticated and user.is_active and user.school_id
            and user.school.active_status and user.role in {'school_admin', 'principal', 'teacher'}
        )


class IsMyResultsUser(BasePermission):
    """Only student and parent accounts can use their own-results endpoint."""

    def has_permission(self, request, view):
        user = request.user
        return bool(
            user.is_authenticated and user.is_active and user.school_id
            and user.school.active_status and user.role in {'student', 'parent'}
        )


class ExaminationResultPagination(PageNumberPagination):
    page_size = 50
    page_size_query_param = 'page_size'
    max_page_size = 100


class FeePagination(PageNumberPagination):
    page_size = 50
    page_size_query_param = 'page_size'
    max_page_size = 100


def _fee_user_active(user):
    return bool(
        user.is_authenticated and user.is_active and user.school_id
        and user.school.active_status
    )


class FeeStaffReadPermission(BasePermission):
    def has_permission(self, request, view):
        return _fee_user_active(request.user) and request.user.role in {
            'school_admin', 'accountant', 'principal',
        }


class FeeStaffWritePermission(BasePermission):
    def has_permission(self, request, view):
        return _fee_user_active(request.user) and request.user.role in {
            'school_admin', 'accountant',
        }


class FeeRecordPermission(BasePermission):
    def has_permission(self, request, view):
        user = request.user
        if not _fee_user_active(user):
            return False
        if request.method in {'GET', 'HEAD', 'OPTIONS'}:
            return user.role in {'school_admin', 'accountant', 'principal', 'student', 'parent'}
        return user.role in {'school_admin', 'accountant'}


class MyFeePermission(BasePermission):
    def has_permission(self, request, view):
        user = request.user
        return _fee_user_active(user) and user.role in {'student', 'parent'}


def _accessible_student_fees(user):
    queryset = StudentFee.objects.filter(school_id=user.school_id).select_related(
        'student', 'enrollment', 'enrollment__classroom', 'fee_structure',
        'fee_structure__category', 'fee_structure__academic_year',
    )
    if user.role in {'school_admin', 'accountant', 'principal'}:
        return queryset
    if user.role == 'student':
        return queryset.filter(student__user_id=user.pk, student__active_status=True)
    if user.role == 'parent':
        return queryset.filter(
            student__parent_relationships__parent__user_id=user.pk,
            student__parent_relationships__parent__active_status=True,
            student__parent_relationships__active_status=True,
            student__active_status=True,
        ).distinct()
    return queryset.none()


def _published_result_queryset(school):
    return ExamResult.objects.filter(
        examination__school_id=school.pk,
        examination__status=Examination.StatusChoices.PUBLISHED,
    ).select_related(
        'examination', 'examination__academic_year', 'student', 'enrollment',
        'enrollment__classroom', 'enrollment__class_section',
    ).order_by('-published_at', 'examination_id', 'student_id')


def _teacher_result_scope(queryset, teacher):
    assigned = ExaminationSchedule.objects.filter(
        examination_id=OuterRef('examination_id'),
        class_section_id=OuterRef('enrollment__class_section_id'),
        marks_teacher_id=teacher.pk,
        active_status=True,
    )
    unassigned = ExaminationSchedule.objects.filter(
        examination_id=OuterRef('examination_id'),
        class_section_id=OuterRef('enrollment__class_section_id'),
        active_status=True,
    ).exclude(marks_teacher_id=teacher.pk)
    # ExamResult is an aggregate across all scheduled subjects. A teacher can
    # read it only when assigned to every active schedule in that section.
    return queryset.filter(Exists(assigned)).filter(~Exists(unassigned))


def _django_validation_error_data(exc):
    if hasattr(exc, 'message_dict'):
        return exc.message_dict
    return {'non_field_errors': exc.messages}


def _attendance_report_queryset(school, student_date_deduplication=False, **filters):
    queryset = AttendanceRecord.objects.filter(
        enrollment__student__school=school,
        active_status=True,
        **filters,
    )
    partition_by = [F('enrollment__student_id')]
    if student_date_deduplication:
        partition_by.append(F('attendance_date'))
    return queryset.annotate(
        _report_row=Window(
            expression=RowNumber(),
            partition_by=partition_by,
            order_by=[
                F('enrollment__start_date').desc(),
                F('enrollment_id').desc(),
                F('id').desc(),
            ],
        ),
    ).filter(_report_row=1).order_by()


def _teacher_attendance_queryset(queryset, teacher):
    assignment = TimetableEntry.objects.filter(
        teacher_id=teacher.pk,
        active_status=True,
        academic_year_id=OuterRef('enrollment__academic_year_id'),
        academic_year__school_id=teacher.school_id,
        academic_year__active_status=True,
        class_section_id=OuterRef('enrollment__class_section_id'),
        class_section__active_status=True,
        class_section__classroom__active_status=True,
        class_section__classroom__school_id=teacher.school_id,
    )
    return queryset.annotate(_has_active_section_assignment=Exists(assignment)).filter(
        _has_active_section_assignment=True,
    )


def _attendance_report_statistics(queryset):
    result = queryset.aggregate(
        total_marked=Count('pk'),
        present=Count('pk', filter=Q(status=AttendanceRecord.StatusChoices.PRESENT)),
        absent=Count('pk', filter=Q(status=AttendanceRecord.StatusChoices.ABSENT)),
        late=Count('pk', filter=Q(status=AttendanceRecord.StatusChoices.LATE)),
        half_day=Count('pk', filter=Q(status=AttendanceRecord.StatusChoices.HALF_DAY)),
    )
    total = result['total_marked']
    attended_equivalent = result['present'] + result['late'] + (result['half_day'] * 0.5)
    result['attendance_percentage'] = round(attended_equivalent * 100 / total, 2) if total else 0.0
    return result


class SchoolProfileView(APIView):
    permission_classes = [IsSchoolAdmin]
    serializer_class = SchoolProfileSerializer

    def get(self, request, *args, **kwargs):
        school = request.user.school

        serializer = self.serializer_class(school)

        return Response(serializer.data, status=200)

    def post(self, request, *args, **kwargs):
        return Response({'msg': 'School profile already exists'},status=status.HTTP_405_METHOD_NOT_ALLOWED)

    def put(self, request, *args, **kwargs):
        school = request.user.school

        serializer = self.serializer_class(school,data=request.data)

        if serializer.is_valid():
            serializer.save()

            data = {'msg': 'School profile updated successfully','school': serializer.data}

            return Response(data, status=200)

        return Response(serializer.errors, status=400)

    def patch(self, request, *args, **kwargs):
        school = request.user.school

        serializer = self.serializer_class(school,data=request.data,partial=True)

        if serializer.is_valid():
            serializer.save()

            data = {'msg': 'School profile updated successfully','school': serializer.data}

            return Response(data, status=200)

        return Response(serializer.errors, status=400)


class AcademicYearListCreateView(APIView):
    permission_classes = [IsAcademicYearSchoolAdmin]
    serializer_class = AcademicYearSerializer

    def get(self, request, *args, **kwargs):
        academic_years = AcademicYear.objects.filter(
            school=request.user.school,
            active_status=True,
        ).order_by('start_year')
        serializer = self.serializer_class(academic_years, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def post(self, request, *args, **kwargs):
        serializer = self.serializer_class(
            data=request.data,
            context={'request': request},
        )
        if serializer.is_valid():
            academic_year = serializer.save(school=request.user.school)
            return Response(
                self.serializer_class(academic_year).data,
                status=status.HTTP_201_CREATED,
            )
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class AcademicYearDetailView(APIView):
    permission_classes = [IsAcademicYearSchoolAdmin]
    serializer_class = AcademicYearSerializer

    def get_object(self, request, pk):
        try:
            return AcademicYear.objects.get(pk=pk, school=request.user.school)
        except AcademicYear.DoesNotExist:
            return None

    def get(self, request, pk, *args, **kwargs):
        academic_year = self.get_object(request, pk)
        if academic_year is None:
            return Response({'msg': 'Academic year not found'}, status=status.HTTP_404_NOT_FOUND)
        serializer = self.serializer_class(academic_year)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def put(self, request, pk, *args, **kwargs):
        return self._update(request, pk, partial=False)

    def patch(self, request, pk, *args, **kwargs):
        return self._update(request, pk, partial=True)

    def _update(self, request, pk, partial):
        academic_year = self.get_object(request, pk)
        if academic_year is None:
            return Response({'msg': 'Academic year not found'}, status=status.HTTP_404_NOT_FOUND)

        serializer = self.serializer_class(
            academic_year,
            data=request.data,
            partial=partial,
            context={'request': request},
        )
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_200_OK)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def delete(self, request, pk, *args, **kwargs):
        with transaction.atomic():
            _lock_school_for_scheduling(request.user.school_id)
            academic_year = self.get_object(request, pk)
            if academic_year is None:
                return Response({'msg': 'Academic year not found'}, status=status.HTTP_404_NOT_FOUND)
            if TimetableEntry.objects.filter(
                academic_year=academic_year,
                active_status=True,
            ).exists():
                return Response({
                    'active_status': ['Cannot deactivate an academic year with active timetable entries.']
                }, status=status.HTTP_400_BAD_REQUEST)

            academic_year.active_status = False
            academic_year.save(update_fields=['active_status', 'updated_at'])
        return Response({'msg': 'Academic year deactivated'}, status=status.HTTP_200_OK)


class SetCurrentAcademicYearView(APIView):
    permission_classes = [IsAcademicYearSchoolAdmin]
    serializer_class = AcademicYearSerializer

    def post(self, request, pk, *args, **kwargs):
        try:
            with transaction.atomic():
                _lock_school_for_scheduling(request.user.school_id)
                academic_year = AcademicYear.objects.filter(
                    pk=pk,
                    school_id=request.user.school_id,
                    active_status=True,
                ).first()
                if academic_year is None:
                    return Response(
                        {'msg': 'Active academic year not found'},
                        status=status.HTTP_404_NOT_FOUND,
                    )

                AcademicYear.objects.filter(
                    school_id=request.user.school_id,
                    is_current=True,
                ).exclude(pk=academic_year.pk).update(is_current=False)
                AcademicYear.objects.filter(pk=academic_year.pk).update(is_current=True)
                academic_year.refresh_from_db()
        except IntegrityError:
            return Response(
                {'is_current': ['Unable to set the current academic year. Please retry.']},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return Response(self.serializer_class(academic_year).data, status=status.HTTP_200_OK)


class ClassRoomListCreateView(APIView):
    permission_classes = [IsAcademicYearSchoolAdmin]
    serializer_class = ClassRoomSerializer

    def get(self, request, *args, **kwargs):
        classrooms = ClassRoom.objects.filter(
            school=request.user.school,
            active_status=True,
        ).order_by('class_number')
        serializer = self.serializer_class(classrooms, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def post(self, request, *args, **kwargs):
        serializer = self.serializer_class(
            data=request.data,
            context={'request': request},
        )
        if serializer.is_valid():
            classroom = serializer.save(school=request.user.school)
            return Response(
                self.serializer_class(classroom).data,
                status=status.HTTP_201_CREATED,
            )
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class ClassRoomDetailView(APIView):
    permission_classes = [IsAcademicYearSchoolAdmin]
    serializer_class = ClassRoomSerializer

    def get_object(self, request, pk):
        try:
            return ClassRoom.objects.get(pk=pk, school=request.user.school)
        except ClassRoom.DoesNotExist:
            return None

    def get(self, request, pk, *args, **kwargs):
        classroom = self.get_object(request, pk)
        if classroom is None:
            return Response({'msg': 'Classroom not found'}, status=status.HTTP_404_NOT_FOUND)
        serializer = self.serializer_class(classroom)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def put(self, request, pk, *args, **kwargs):
        return self._update(request, pk, partial=False)

    def patch(self, request, pk, *args, **kwargs):
        return self._update(request, pk, partial=True)

    def _update(self, request, pk, partial):
        classroom = self.get_object(request, pk)
        if classroom is None:
            return Response({'msg': 'Classroom not found'}, status=status.HTTP_404_NOT_FOUND)

        serializer = self.serializer_class(
            classroom,
            data=request.data,
            partial=partial,
            context={'request': request},
        )
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_200_OK)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def delete(self, request, pk, *args, **kwargs):
        with transaction.atomic():
            _lock_school_for_scheduling(request.user.school_id)
            classroom = self.get_object(request, pk)
            if classroom is None:
                return Response({'msg': 'Classroom not found'}, status=status.HTTP_404_NOT_FOUND)
            has_active_sections = ClassSection.objects.filter(
                classroom=classroom,
                active_status=True,
            ).exists()
            has_active_entries = TimetableEntry.objects.filter(
                class_section__classroom=classroom,
                active_status=True,
            ).exists()
            if has_active_sections or has_active_entries:
                return Response({
                    'active_status': [
                        'Cannot deactivate a classroom with active sections or timetable entries.'
                    ]
                }, status=status.HTTP_400_BAD_REQUEST)

            classroom.active_status = False
            classroom.save(update_fields=['active_status', 'updated_at'])
        return Response({'msg': 'Classroom deactivated'}, status=status.HTTP_200_OK)


class ClassSectionListCreateView(APIView):
    permission_classes = [IsAcademicYearSchoolAdmin]
    serializer_class = ClassSectionSerializer

    def get(self, request, *args, **kwargs):
        class_sections = ClassSection.objects.filter(
            classroom__school=request.user.school,
            classroom__active_status=True,
            active_status=True,
        ).order_by('classroom__class_number', 'name')
        serializer = self.serializer_class(class_sections, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def post(self, request, *args, **kwargs):
        try:
            with transaction.atomic():
                _lock_school_for_scheduling(request.user.school_id)
                serializer = self.serializer_class(
                    data=request.data,
                    context={'request': request},
                )
                if not serializer.is_valid():
                    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
                class_section = serializer.save()
        except IntegrityError:
            return Response({'name': ['This section already exists in this classroom.']},
                            status=status.HTTP_400_BAD_REQUEST)
        return Response(
            self.serializer_class(class_section).data,
            status=status.HTTP_201_CREATED,
        )


class ClassSectionDetailView(APIView):
    permission_classes = [IsAcademicYearSchoolAdmin]
    serializer_class = ClassSectionSerializer

    def get_object(self, request, pk):
        try:
            return ClassSection.objects.get(
                pk=pk,
                classroom__school=request.user.school,
            )
        except ClassSection.DoesNotExist:
            return None

    def get(self, request, pk, *args, **kwargs):
        class_section = self.get_object(request, pk)
        if class_section is None:
            return Response({'msg': 'Class section not found'}, status=status.HTTP_404_NOT_FOUND)
        serializer = self.serializer_class(class_section)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def put(self, request, pk, *args, **kwargs):
        return self._update(request, pk, partial=False)

    def patch(self, request, pk, *args, **kwargs):
        return self._update(request, pk, partial=True)

    def _update(self, request, pk, partial):
        try:
            with transaction.atomic():
                _lock_school_for_scheduling(request.user.school_id)
                class_section = self.get_object(request, pk)
                if class_section is None:
                    return Response({'msg': 'Class section not found'}, status=status.HTTP_404_NOT_FOUND)

                serializer = self.serializer_class(
                    class_section,
                    data=request.data,
                    partial=partial,
                    context={'request': request},
                )
                if not serializer.is_valid():
                    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
                class_section = serializer.save()
        except IntegrityError:
            return Response({'name': ['This section already exists in this classroom.']},
                            status=status.HTTP_400_BAD_REQUEST)
        return Response(self.serializer_class(class_section).data, status=status.HTTP_200_OK)

    def delete(self, request, pk, *args, **kwargs):
        with transaction.atomic():
            _lock_school_for_scheduling(request.user.school_id)
            class_section = self.get_object(request, pk)
            if class_section is None:
                return Response({'msg': 'Class section not found'}, status=status.HTTP_404_NOT_FOUND)
            if TimetableEntry.objects.filter(
                class_section=class_section,
                active_status=True,
            ).exists():
                return Response({
                    'active_status': ['Cannot deactivate a class section with active timetable entries.']
                }, status=status.HTTP_400_BAD_REQUEST)

            class_section.active_status = False
            class_section.save(update_fields=['active_status', 'updated_at'])
        return Response({'msg': 'Class section deactivated'}, status=status.HTTP_200_OK)


class SubjectListCreateView(APIView):
    permission_classes = [IsAcademicYearSchoolAdmin]
    serializer_class = SubjectSerializer

    def get(self, request, *args, **kwargs):
        subjects = Subject.objects.filter(
            school=request.user.school,
            active_status=True,
        ).select_related('school').order_by('name', 'code')
        serializer = self.serializer_class(subjects, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def post(self, request, *args, **kwargs):
        serializer = self.serializer_class(
            data=request.data,
            context={'request': request},
        )
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        try:
            with transaction.atomic():
                subject = serializer.save(school=request.user.school)
        except DjangoValidationError as exc:
            return Response(_django_validation_error_data(exc), status=status.HTTP_400_BAD_REQUEST)
        except IntegrityError:
            return Response({
                'code': ['A subject with this code already exists for this school.']
            }, status=status.HTTP_400_BAD_REQUEST)

        return Response(self.serializer_class(subject).data, status=status.HTTP_201_CREATED)


class SubjectDetailView(APIView):
    permission_classes = [IsAcademicYearSchoolAdmin]
    serializer_class = SubjectSerializer

    def get_object(self, request, pk):
        return Subject.objects.filter(
            pk=pk,
            school=request.user.school,
        ).select_related('school').first()

    def get(self, request, pk, *args, **kwargs):
        subject = self.get_object(request, pk)
        if subject is None:
            return Response({'msg': 'Subject not found'}, status=status.HTTP_404_NOT_FOUND)
        return Response(self.serializer_class(subject).data, status=status.HTTP_200_OK)

    def patch(self, request, pk, *args, **kwargs):
        try:
            with transaction.atomic():
                _lock_school_for_scheduling(request.user.school_id)
                subject = self.get_object(request, pk)
                if subject is None:
                    return Response({'msg': 'Subject not found'}, status=status.HTTP_404_NOT_FOUND)

                serializer = self.serializer_class(
                    subject,
                    data=request.data,
                    partial=True,
                    context={'request': request},
                )
                if not serializer.is_valid():
                    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
                if subject.active_status and serializer.validated_data.get('active_status') is False and TimetableEntry.objects.filter(
                    subject=subject,
                    active_status=True,
                ).exists():
                    return Response({
                        'active_status': ['Cannot deactivate a subject with active timetable entries.']
                    }, status=status.HTTP_400_BAD_REQUEST)
                subject = serializer.save()
        except DjangoValidationError as exc:
            return Response(_django_validation_error_data(exc), status=status.HTTP_400_BAD_REQUEST)
        except IntegrityError:
            return Response({
                'code': ['A subject with this code already exists for this school.']
            }, status=status.HTTP_400_BAD_REQUEST)

        return Response(self.serializer_class(subject).data, status=status.HTTP_200_OK)


class PeriodTimingListCreateView(APIView):
    permission_classes = [IsAcademicYearSchoolAdmin]
    serializer_class = PeriodTimingSerializer

    def get(self, request, *args, **kwargs):
        period_timings = PeriodTiming.objects.filter(
            school=request.user.school,
            active_status=True,
        ).select_related('school').order_by('period_number')
        serializer = self.serializer_class(period_timings, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def post(self, request, *args, **kwargs):
        try:
            with transaction.atomic():
                school = _lock_school_for_scheduling(request.user.school_id)
                serializer = self.serializer_class(
                    data=request.data,
                    context={'request': request},
                )
                if not serializer.is_valid():
                    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
                period_timing = serializer.save(school=school)
        except DjangoValidationError as exc:
            return Response(_django_validation_error_data(exc), status=status.HTTP_400_BAD_REQUEST)
        except IntegrityError:
            return Response({
                'period_number': ['A period with this number already exists for this school.']
            }, status=status.HTTP_400_BAD_REQUEST)

        return Response(self.serializer_class(period_timing).data, status=status.HTTP_201_CREATED)


class PeriodTimingDetailView(APIView):
    permission_classes = [IsAcademicYearSchoolAdmin]
    serializer_class = PeriodTimingSerializer

    def get_object(self, request, pk):
        return PeriodTiming.objects.filter(
            pk=pk,
            school=request.user.school,
        ).select_related('school').first()

    def get(self, request, pk, *args, **kwargs):
        period_timing = self.get_object(request, pk)
        if period_timing is None:
            return Response({'msg': 'Period timing not found'}, status=status.HTTP_404_NOT_FOUND)
        return Response(self.serializer_class(period_timing).data, status=status.HTTP_200_OK)

    def patch(self, request, pk, *args, **kwargs):
        try:
            with transaction.atomic():
                _lock_school_for_scheduling(request.user.school_id)
                period_timing = self.get_object(request, pk)
                if period_timing is None:
                    return Response({'msg': 'Period timing not found'}, status=status.HTTP_404_NOT_FOUND)

                serializer = self.serializer_class(
                    period_timing,
                    data=request.data,
                    partial=True,
                    context={'request': request},
                )
                if not serializer.is_valid():
                    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
                period_timing = serializer.save()
        except DjangoValidationError as exc:
            return Response(_django_validation_error_data(exc), status=status.HTTP_400_BAD_REQUEST)
        except IntegrityError:
            return Response({
                'period_number': ['A period with this number already exists for this school.']
            }, status=status.HTTP_400_BAD_REQUEST)

        return Response(self.serializer_class(period_timing).data, status=status.HTTP_200_OK)


def _timetable_entry_queryset(school):
    return TimetableEntry.objects.select_related(
        'academic_year',
        'class_section',
        'class_section__classroom',
        'subject',
        'teacher',
        'period',
    ).filter(
        academic_year__school=school,
        class_section__classroom__school=school,
        subject__school=school,
        teacher__school=school,
        period__school=school,
    )


def _timetable_integrity_error_response():
    return Response({
        'detail': 'This timetable assignment conflicts with an existing active section or teacher slot.'
    }, status=status.HTTP_409_CONFLICT)


class TimetableEntryListCreateView(APIView):
    permission_classes = [IsAcademicYearSchoolAdmin]
    serializer_class = TimetableEntrySerializer
    filter_serializer_class = TimetableEntryFilterSerializer

    def get(self, request, *args, **kwargs):
        filters_serializer = self.filter_serializer_class(
            data=request.query_params,
            context={'request': request},
        )
        if not filters_serializer.is_valid():
            return Response(filters_serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        queryset = _timetable_entry_queryset(request.user.school).filter(
            active_status=True,
        )
        filter_fields = {
            'academic_year': 'academic_year',
            'class_section': 'class_section',
            'classroom': 'class_section__classroom',
            'day_of_week': 'day_of_week',
            'teacher': 'teacher',
            'subject': 'subject',
        }
        for request_field, model_field in filter_fields.items():
            if request_field in filters_serializer.validated_data:
                queryset = queryset.filter(**{
                    model_field: filters_serializer.validated_data[request_field]
                })

        queryset = queryset.order_by(
            'academic_year__start_year',
            'class_section__classroom__class_number',
            'class_section__name',
            'day_of_week',
            'period__period_number',
        )
        serializer = self.serializer_class(queryset, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def post(self, request, *args, **kwargs):
        try:
            with transaction.atomic():
                _lock_school_for_scheduling(request.user.school_id)
                serializer = self.serializer_class(
                    data=request.data,
                    context={'request': request},
                )
                if not serializer.is_valid():
                    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
                timetable_entry = serializer.save()
        except DjangoValidationError as exc:
            return Response(_django_validation_error_data(exc), status=status.HTTP_400_BAD_REQUEST)
        except IntegrityError:
            return _timetable_integrity_error_response()

        response_serializer = self.serializer_class(timetable_entry)
        return Response(response_serializer.data, status=status.HTTP_201_CREATED)


class TimetableEntryDetailView(APIView):
    permission_classes = [IsAcademicYearSchoolAdmin]
    serializer_class = TimetableEntrySerializer

    def get_object(self, request, pk):
        return _timetable_entry_queryset(request.user.school).filter(
            pk=pk,
        ).first()

    def get(self, request, pk, *args, **kwargs):
        timetable_entry = self.get_object(request, pk)
        if timetable_entry is None:
            return Response({'msg': 'Timetable entry not found'}, status=status.HTTP_404_NOT_FOUND)
        return Response(self.serializer_class(timetable_entry).data, status=status.HTTP_200_OK)

    def patch(self, request, pk, *args, **kwargs):
        try:
            with transaction.atomic():
                _lock_school_for_scheduling(request.user.school_id)
                timetable_entry = self.get_object(request, pk)
                if timetable_entry is None:
                    return Response({'msg': 'Timetable entry not found'}, status=status.HTTP_404_NOT_FOUND)

                serializer = self.serializer_class(
                    timetable_entry,
                    data=request.data,
                    partial=True,
                    context={'request': request},
                )
                if not serializer.is_valid():
                    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
                timetable_entry = serializer.save()
        except DjangoValidationError as exc:
            return Response(_django_validation_error_data(exc), status=status.HTTP_400_BAD_REQUEST)
        except IntegrityError:
            return _timetable_integrity_error_response()

        return Response(self.serializer_class(timetable_entry).data, status=status.HTTP_200_OK)


def _active_read_timetable_queryset(school):
    return TimetableEntry.objects.filter(
        active_status=True,
        academic_year__school=school,
        class_section__classroom__school=school,
        subject__school=school,
        teacher__school=school,
        period__school=school,
    ).select_related(
        'academic_year',
        'class_section',
        'class_section__classroom',
        'subject',
        'teacher',
        'period',
    )


def _current_enrollment_queryset(school):
    return Enrollment.objects.filter(
        active_status=True,
        status=Enrollment.StatusChoices.ACTIVE,
        student__school=school,
        student__active_status=True,
        academic_year__school=school,
        academic_year__active_status=True,
        academic_year__is_current=True,
        classroom__school=school,
        classroom__active_status=True,
        class_section__classroom__school=school,
        class_section__active_status=True,
        class_section__classroom_id=F('classroom_id'),
    )


def _enrollments_for_timetable_entry(school, student_user=None, parent_user=None):
    enrollments = _current_enrollment_queryset(school).filter(
        academic_year_id=OuterRef('academic_year_id'),
        class_section_id=OuterRef('class_section_id'),
    )
    if student_user is not None:
        enrollments = enrollments.filter(student__user=student_user)
    if parent_user is not None:
        enrollments = enrollments.filter(
            student__parent_relationships__active_status=True,
            student__parent_relationships__parent__school=school,
            student__parent_relationships__parent__active_status=True,
            student__parent_relationships__parent__user=parent_user,
        )
    return enrollments


def _apply_timetable_read_filters(request, queryset):
    serializer = TimetableReadFilterSerializer(
        data=request.query_params,
        context={'request': request},
    )
    if not serializer.is_valid():
        return None, Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    filters = serializer.validated_data
    if 'academic_year' in filters:
        queryset = queryset.filter(academic_year=filters['academic_year'])
    if 'day_of_week' in filters:
        queryset = queryset.filter(day_of_week=filters['day_of_week'])
    return queryset, None


def _ordered_timetable_response(queryset):
    queryset = queryset.order_by(
        'day_of_week',
        'period__start_time',
        'class_section__classroom__class_number',
        'class_section__name',
    )
    return TimetableEntryReadSerializer(queryset, many=True).data


class MyTimetableView(APIView):
    permission_classes = [IsTimetableReadUser]

    def get(self, request, *args, **kwargs):
        queryset = _active_read_timetable_queryset(request.user.school)
        if request.user.role == 'teacher':
            queryset = queryset.filter(teacher=request.user)
        elif request.user.role == 'student':
            queryset = queryset.annotate(
                _has_current_enrollment=Exists(_enrollments_for_timetable_entry(
                    request.user.school,
                    student_user=request.user,
                )),
            ).filter(_has_current_enrollment=True)
        elif request.user.role == 'parent':
            queryset = queryset.annotate(
                _has_current_enrollment=Exists(_enrollments_for_timetable_entry(
                    request.user.school,
                    parent_user=request.user,
                )),
            ).filter(_has_current_enrollment=True)

        queryset, error_response = _apply_timetable_read_filters(request, queryset)
        if error_response is not None:
            return error_response
        return Response(_ordered_timetable_response(queryset), status=status.HTTP_200_OK)


class TeacherTimetableView(APIView):
    permission_classes = [IsTimetableReadUser]

    def get(self, request, teacher_id, *args, **kwargs):
        if request.user.role == 'teacher':
            if teacher_id != request.user.pk:
                return Response({'msg': 'You may only view your own timetable.'},
                                status=status.HTTP_403_FORBIDDEN)
            teacher = request.user
        elif request.user.role == 'school_admin':
            teacher = User.objects.filter(
                pk=teacher_id,
                school=request.user.school,
                role='teacher',
            ).first()
            if teacher is None:
                return Response({'msg': 'Teacher not found'}, status=status.HTTP_404_NOT_FOUND)
        else:
            return Response({'msg': 'Permission denied'}, status=status.HTTP_403_FORBIDDEN)

        queryset = _active_read_timetable_queryset(request.user.school).filter(teacher=teacher)
        queryset, error_response = _apply_timetable_read_filters(request, queryset)
        if error_response is not None:
            return error_response
        return Response(_ordered_timetable_response(queryset), status=status.HTTP_200_OK)


class SectionTimetableView(APIView):
    permission_classes = [IsTimetableReadUser]

    def get(self, request, section_id, *args, **kwargs):
        section = ClassSection.objects.filter(
            pk=section_id,
            classroom__school=request.user.school,
        ).select_related('classroom').first()
        if section is None:
            return Response({'msg': 'Class section not found'}, status=status.HTTP_404_NOT_FOUND)

        authorized_enrollment_years = None
        if request.user.role in {'student', 'parent'}:
            enrollments = _current_enrollment_queryset(request.user.school).filter(
                class_section=section,
            )
            if request.user.role == 'student':
                enrollments = enrollments.filter(student__user=request.user)
            else:
                enrollments = enrollments.filter(
                    student__parent_relationships__active_status=True,
                    student__parent_relationships__parent__school=request.user.school,
                    student__parent_relationships__parent__active_status=True,
                    student__parent_relationships__parent__user=request.user,
                )
            if not enrollments.exists():
                return Response({'msg': 'Class section not found'}, status=status.HTTP_404_NOT_FOUND)
            authorized_enrollment_years = enrollments.values('academic_year_id')
        elif request.user.role != 'school_admin':
            return Response({'msg': 'Permission denied'}, status=status.HTTP_403_FORBIDDEN)

        queryset = _active_read_timetable_queryset(request.user.school).filter(
            class_section=section,
        )
        if authorized_enrollment_years is not None:
            queryset = queryset.filter(academic_year_id__in=authorized_enrollment_years)
        queryset, error_response = _apply_timetable_read_filters(request, queryset)
        if error_response is not None:
            return error_response
        return Response(_ordered_timetable_response(queryset), status=status.HTTP_200_OK)


class StudentListCreateView(APIView):
    permission_classes = [IsAcademicYearSchoolAdmin]
    serializer_class = StudentSerializer

    def get(self, request, *args, **kwargs):
        students = Student.objects.filter(
            school=request.user.school,
            active_status=True,
        ).order_by('admission_number')
        serializer = self.serializer_class(students, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def post(self, request, *args, **kwargs):
        serializer = self.serializer_class(
            data=request.data,
            context={'request': request},
        )
        if serializer.is_valid():
            student = serializer.save(school=request.user.school)
            return Response(
                self.serializer_class(student).data,
                status=status.HTTP_201_CREATED,
            )
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class StudentDetailView(APIView):
    permission_classes = [IsAcademicYearSchoolAdmin]
    serializer_class = StudentSerializer

    def get_object(self, request, pk):
        try:
            return Student.objects.get(pk=pk, school=request.user.school)
        except Student.DoesNotExist:
            return None

    def get(self, request, pk, *args, **kwargs):
        student = self.get_object(request, pk)
        if student is None:
            return Response({'msg': 'Student not found'}, status=status.HTTP_404_NOT_FOUND)
        serializer = self.serializer_class(student)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def put(self, request, pk, *args, **kwargs):
        return self._update(request, pk, partial=False)

    def patch(self, request, pk, *args, **kwargs):
        return self._update(request, pk, partial=True)

    def _update(self, request, pk, partial):
        student = self.get_object(request, pk)
        if student is None:
            return Response({'msg': 'Student not found'}, status=status.HTTP_404_NOT_FOUND)

        serializer = self.serializer_class(
            student,
            data=request.data,
            partial=partial,
            context={'request': request},
        )
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_200_OK)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def delete(self, request, pk, *args, **kwargs):
        student = self.get_object(request, pk)
        if student is None:
            return Response({'msg': 'Student not found'}, status=status.HTTP_404_NOT_FOUND)

        student.active_status = False
        student.save(update_fields=['active_status', 'updated_at'])
        return Response({'msg': 'Student deactivated'}, status=status.HTTP_200_OK)


class ParentListCreateView(APIView):
    permission_classes = [IsAcademicYearSchoolAdmin]
    serializer_class = ParentSerializer

    def get(self, request, *args, **kwargs):
        parents = Parent.objects.filter(
            school=request.user.school,
            active_status=True,
        ).order_by('last_name', 'first_name')
        serializer = self.serializer_class(parents, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def post(self, request, *args, **kwargs):
        serializer = self.serializer_class(
            data=request.data,
            context={'request': request},
        )
        if serializer.is_valid():
            parent = serializer.save(school=request.user.school)
            return Response(
                self.serializer_class(parent).data,
                status=status.HTTP_201_CREATED,
            )
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class ParentDetailView(APIView):
    permission_classes = [IsAcademicYearSchoolAdmin]
    serializer_class = ParentSerializer

    def get_object(self, request, pk):
        try:
            return Parent.objects.get(pk=pk, school=request.user.school)
        except Parent.DoesNotExist:
            return None

    def get(self, request, pk, *args, **kwargs):
        parent = self.get_object(request, pk)
        if parent is None:
            return Response({'msg': 'Parent not found'}, status=status.HTTP_404_NOT_FOUND)
        serializer = self.serializer_class(parent)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def put(self, request, pk, *args, **kwargs):
        return self._update(request, pk, partial=False)

    def patch(self, request, pk, *args, **kwargs):
        return self._update(request, pk, partial=True)

    def _update(self, request, pk, partial):
        parent = self.get_object(request, pk)
        if parent is None:
            return Response({'msg': 'Parent not found'}, status=status.HTTP_404_NOT_FOUND)

        serializer = self.serializer_class(
            parent,
            data=request.data,
            partial=partial,
            context={'request': request},
        )
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_200_OK)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def delete(self, request, pk, *args, **kwargs):
        parent = self.get_object(request, pk)
        if parent is None:
            return Response({'msg': 'Parent not found'}, status=status.HTTP_404_NOT_FOUND)

        parent.active_status = False
        parent.save(update_fields=['active_status', 'updated_at'])
        return Response({'msg': 'Parent deactivated'}, status=status.HTTP_200_OK)


class StudentParentListCreateView(APIView):
    permission_classes = [IsAcademicYearSchoolAdmin]
    serializer_class = StudentParentSerializer

    def get(self, request, *args, **kwargs):
        relationships = StudentParent.objects.filter(
            student__school=request.user.school,
            parent__school=request.user.school,
            active_status=True,
        ).order_by('student_id', 'parent_id')
        serializer = self.serializer_class(relationships, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def post(self, request, *args, **kwargs):
        serializer = self.serializer_class(
            data=request.data,
            context={'request': request},
        )
        if serializer.is_valid():
            relationship = serializer.save()
            return Response(
                self.serializer_class(relationship).data,
                status=status.HTTP_201_CREATED,
            )
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class StudentParentDetailView(APIView):
    permission_classes = [IsAcademicYearSchoolAdmin]
    serializer_class = StudentParentSerializer

    def get_object(self, request, pk):
        try:
            return StudentParent.objects.get(
                pk=pk,
                student__school=request.user.school,
                parent__school=request.user.school,
            )
        except StudentParent.DoesNotExist:
            return None

    def get(self, request, pk, *args, **kwargs):
        relationship = self.get_object(request, pk)
        if relationship is None:
            return Response(
                {'msg': 'Student-parent relationship not found'},
                status=status.HTTP_404_NOT_FOUND,
            )
        serializer = self.serializer_class(relationship)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def put(self, request, pk, *args, **kwargs):
        return self._update(request, pk, partial=False)

    def patch(self, request, pk, *args, **kwargs):
        return self._update(request, pk, partial=True)

    def _update(self, request, pk, partial):
        relationship = self.get_object(request, pk)
        if relationship is None:
            return Response(
                {'msg': 'Student-parent relationship not found'},
                status=status.HTTP_404_NOT_FOUND,
            )

        serializer = self.serializer_class(
            relationship,
            data=request.data,
            partial=partial,
            context={'request': request},
        )
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_200_OK)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def delete(self, request, pk, *args, **kwargs):
        relationship = self.get_object(request, pk)
        if relationship is None:
            return Response(
                {'msg': 'Student-parent relationship not found'},
                status=status.HTTP_404_NOT_FOUND,
            )

        relationship.active_status = False
        relationship.save(update_fields=['active_status', 'updated_at'])
        return Response(
            {'msg': 'Student-parent relationship deactivated'},
            status=status.HTTP_200_OK,
        )


class EnrollmentListCreateView(APIView):
    permission_classes = [IsAcademicYearSchoolAdmin]
    serializer_class = EnrollmentSerializer

    def get(self, request, *args, **kwargs):
        enrollments = Enrollment.objects.filter(
            student__school=request.user.school,
            active_status=True,
        ).select_related(
            'student',
            'academic_year',
            'classroom',
            'class_section',
        ).order_by('-start_date', '-id')
        serializer = self.serializer_class(enrollments, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def post(self, request, *args, **kwargs):
        serializer = self.serializer_class(
            data=request.data,
            context={'request': request},
        )
        if serializer.is_valid():
            enrollment = serializer.save()
            return Response(
                self.serializer_class(enrollment).data,
                status=status.HTTP_201_CREATED,
            )
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class EnrollmentDetailView(APIView):
    permission_classes = [IsAcademicYearSchoolAdmin]
    serializer_class = EnrollmentSerializer

    def get_object(self, request, pk):
        try:
            return Enrollment.objects.select_related(
                'student',
                'academic_year',
                'classroom',
                'class_section',
            ).get(
                pk=pk,
                student__school=request.user.school,
            )
        except Enrollment.DoesNotExist:
            return None

    def get(self, request, pk, *args, **kwargs):
        enrollment = self.get_object(request, pk)
        if enrollment is None:
            return Response({'msg': 'Enrollment not found'}, status=status.HTTP_404_NOT_FOUND)
        serializer = self.serializer_class(enrollment)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def put(self, request, pk, *args, **kwargs):
        return self._update(request, pk, partial=False)

    def patch(self, request, pk, *args, **kwargs):
        return self._update(request, pk, partial=True)

    def _update(self, request, pk, partial):
        enrollment = self.get_object(request, pk)
        if enrollment is None:
            return Response({'msg': 'Enrollment not found'}, status=status.HTTP_404_NOT_FOUND)

        serializer = self.serializer_class(
            enrollment,
            data=request.data,
            partial=partial,
            context={'request': request},
        )
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_200_OK)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def delete(self, request, pk, *args, **kwargs):
        enrollment = self.get_object(request, pk)
        if enrollment is None:
            return Response({'msg': 'Enrollment not found'}, status=status.HTTP_404_NOT_FOUND)

        update_fields = ['active_status', 'updated_at']
        if enrollment.status == Enrollment.StatusChoices.ACTIVE:
            enrollment.status = Enrollment.StatusChoices.WITHDRAWN
            if enrollment.end_date is None:
                enrollment.end_date = timezone.localdate()
            update_fields.extend(['status', 'end_date'])

        enrollment.active_status = False
        enrollment.save(update_fields=update_fields)
        return Response({'msg': 'Enrollment deactivated'}, status=status.HTTP_200_OK)


class AttendanceListCreateView(APIView):
    permission_classes = [IsAttendanceManager]
    serializer_class = AttendanceRecordSerializer

    def get(self, request, *args, **kwargs):
        attendance_records = AttendanceRecord.objects.filter(
            enrollment__student__school=request.user.school,
            active_status=True,
        ).select_related(
            'enrollment',
            'enrollment__student',
            'enrollment__academic_year',
            'enrollment__classroom',
            'enrollment__class_section',
            'marked_by',
        ).order_by('-attendance_date', 'enrollment_id')
        if request.user.role == 'teacher':
            attendance_records = _teacher_attendance_queryset(attendance_records, request.user)
        serializer = self.serializer_class(attendance_records, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def post(self, request, *args, **kwargs):
        try:
            with transaction.atomic():
                _lock_school_for_scheduling(request.user.school_id)
                serializer = self.serializer_class(
                    data=request.data,
                    context={'request': request},
                )
                if not serializer.is_valid():
                    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
                enrollment = serializer.validated_data['enrollment']
                if request.user.role == 'teacher' and not teacher_has_active_attendance_assignment(
                    request.user, enrollment.academic_year_id, enrollment.class_section_id,
                ):
                    return Response(
                        {'detail': 'You may only mark attendance for your assigned sections.'},
                        status=status.HTTP_403_FORBIDDEN,
                    )
                reason = serializer.validated_data.get('reason', '').strip()
                attendance = serializer.save(marked_by=request.user)
                AttendanceAudit.objects.create(
                    attendance=attendance,
                    old_status=None,
                    new_status=attendance.status,
                    changed_by=request.user,
                    reason=reason,
                )
        except IntegrityError:
            return Response(
                {'attendance_date': 'Attendance already exists for this enrollment and date.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return Response(serializer.data, status=status.HTTP_201_CREATED)


class AttendanceDetailView(APIView):
    permission_classes = [IsAttendanceManager]
    serializer_class = AttendanceRecordSerializer

    def get_object(self, request, pk, *, for_update=False):
        queryset = AttendanceRecord.objects.select_related(
            'enrollment', 'enrollment__academic_year',
            'enrollment__class_section__classroom', 'enrollment__student', 'marked_by',
        ).filter(pk=pk, enrollment__student__school=request.user.school)
        if for_update:
            queryset = queryset.select_for_update()
        if request.user.role == 'teacher':
            queryset = _teacher_attendance_queryset(queryset, request.user)
        return queryset.first()

    def get(self, request, pk, *args, **kwargs):
        attendance = self.get_object(request, pk)
        if attendance is None:
            return Response({'msg': 'Attendance record not found'}, status=status.HTTP_404_NOT_FOUND)
        return Response(self.serializer_class(attendance).data, status=status.HTTP_200_OK)

    def patch(self, request, pk, *args, **kwargs):
        try:
            with transaction.atomic():
                _lock_school_for_scheduling(request.user.school_id)
                attendance = self.get_object(request, pk, for_update=True)
                if attendance is None:
                    return Response({'msg': 'Attendance record not found'}, status=status.HTTP_404_NOT_FOUND)
                serializer = self.serializer_class(
                    attendance,
                    data=request.data,
                    partial=True,
                    context={'request': request},
                )
                if not serializer.is_valid():
                    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
                old_status = attendance.status
                new_status = serializer.validated_data.get('status', old_status)
                reason = serializer.validated_data.get('reason', '').strip()
                attendance = serializer.save()
                if new_status != old_status:
                    AttendanceAudit.objects.create(
                        attendance=attendance,
                        old_status=old_status,
                        new_status=new_status,
                        changed_by=request.user,
                        reason=reason,
                    )
        except IntegrityError:
            return Response(
                {'attendance_date': 'Attendance already exists for this enrollment and date.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return Response(serializer.data, status=status.HTTP_200_OK)


class AttendanceBulkCreateView(APIView):
    permission_classes = [IsAttendanceManager]
    serializer_class = BulkAttendanceSerializer

    def post(self, request, *args, **kwargs):
        try:
            with transaction.atomic():
                _lock_school_for_scheduling(request.user.school_id)
                serializer = self.serializer_class(
                    data=request.data,
                    context={'request': request},
                )
                if not serializer.is_valid():
                    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
                data = serializer.validated_data
                requested_items = data['attendance_records']
                enrollment_ids = [item['enrollment'].pk for item in requested_items]
                locked_enrollments = Enrollment.objects.select_for_update().filter(
                    pk__in=enrollment_ids,
                    student__school=request.user.school,
                    active_status=True,
                    status=Enrollment.StatusChoices.ACTIVE,
                ).select_related('student', 'academic_year', 'classroom', 'class_section')
                enrollments_by_id = {
                    enrollment.pk: enrollment for enrollment in locked_enrollments
                }
                if len(enrollments_by_id) != len(enrollment_ids):
                    raise DRFValidationError({
                        'attendance_records': 'One or more enrollments are no longer active in this school.'
                    })

                attendance_records = []
                for item in requested_items:
                    enrollment = enrollments_by_id[item['enrollment'].pk]
                    attendance = AttendanceRecord(
                        enrollment=enrollment,
                        attendance_date=data['attendance_date'],
                        status=item['status'],
                        remarks=item.get('remarks', ''),
                        marked_by=request.user,
                    )
                    try:
                        attendance.full_clean(
                            validate_unique=False,
                            validate_constraints=False,
                        )
                    except DjangoValidationError as exc:
                        raise DRFValidationError({
                            'attendance_records': exc.message_dict,
                        })
                    attendance_records.append(attendance)

                AttendanceRecord.objects.bulk_create(attendance_records)
                saved_records = {
                    record.enrollment_id: record
                    for record in AttendanceRecord.objects.filter(
                        enrollment_id__in=enrollment_ids,
                        attendance_date=data['attendance_date'],
                    )
                }
                if len(saved_records) != len(attendance_records):
                    raise DRFValidationError({
                        'attendance_records': 'Could not confirm all attendance rows were saved.'
                    })
                audit_entries = [
                    AttendanceAudit(
                        attendance=saved_records[record.enrollment_id],
                        old_status=None,
                        new_status=record.status,
                        changed_by=request.user,
                    )
                    for record in attendance_records
                ]
                AttendanceAudit.objects.bulk_create(audit_entries)
        except DRFValidationError as exc:
            return Response(exc.detail, status=status.HTTP_400_BAD_REQUEST)
        except IntegrityError:
            return Response(
                {'attendance_records': 'Bulk attendance conflicts with an existing record; no records were saved.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        marked_records = AttendanceRecord.objects.filter(
            enrollment_id__in=enrollment_ids,
            attendance_date=data['attendance_date'],
            enrollment__student__school=request.user.school,
        ).select_related('enrollment', 'marked_by').order_by('enrollment_id')
        return Response({
            'attendance_date': data['attendance_date'],
            'classroom': data['classroom'].pk,
            'class_section': data['class_section'].pk,
            'academic_year': data['academic_year'].pk,
            'marked_count': len(attendance_records),
            'attendance_records': AttendanceRecordSerializer(marked_records, many=True).data,
        }, status=status.HTTP_201_CREATED)


class AttendanceDailyReportView(APIView):
    permission_classes = [IsAcademicYearSchoolAdmin]
    serializer_class = AttendanceDailyReportQuerySerializer

    def get(self, request, *args, **kwargs):
        serializer = self.serializer_class(
            data=request.query_params,
            context={'request': request},
        )
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        attendance_date = serializer.validated_data['attendance_date']
        queryset = _attendance_report_queryset(
            request.user.school,
            attendance_date=attendance_date,
        )
        return Response({
            'attendance_date': attendance_date,
            **_attendance_report_statistics(queryset),
        }, status=status.HTTP_200_OK)


class AttendanceClassReportView(APIView):
    permission_classes = [IsAcademicYearSchoolAdmin]
    serializer_class = AttendanceClassReportQuerySerializer

    def get(self, request, *args, **kwargs):
        serializer = self.serializer_class(
            data=request.query_params,
            context={'request': request},
        )
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        filters = serializer.validated_data
        queryset = _attendance_report_queryset(
            request.user.school,
            attendance_date=filters['attendance_date'],
            enrollment__academic_year=filters['academic_year'],
            enrollment__classroom=filters['classroom'],
            enrollment__class_section=filters['class_section'],
        ).select_related(
            'enrollment',
            'enrollment__student',
        ).order_by('enrollment__student__admission_number')

        students = [
            {
                'attendance_id': record.pk,
                'enrollment_id': record.enrollment_id,
                'attendance_date': record.attendance_date,
                'status': record.status,
                'remarks': record.remarks,
                'student': {
                    'id': record.enrollment.student_id,
                    'uuid': record.enrollment.student.uuid,
                    'admission_number': record.enrollment.student.admission_number,
                    'first_name': record.enrollment.student.first_name,
                    'last_name': record.enrollment.student.last_name,
                },
            }
            for record in queryset
        ]
        return Response({
            'academic_year': filters['academic_year'].pk,
            'classroom': filters['classroom'].pk,
            'class_section': filters['class_section'].pk,
            'attendance_date': filters['attendance_date'],
            'statistics': _attendance_report_statistics(queryset),
            'students': students,
        }, status=status.HTTP_200_OK)


class AttendanceStudentHistoryReportView(APIView):
    permission_classes = [IsAcademicYearSchoolAdmin]

    def get(self, request, student_id, *args, **kwargs):
        student = Student.objects.filter(
            pk=student_id,
            school=request.user.school,
        ).first()
        if student is None:
            return Response({'msg': 'Student not found'}, status=status.HTTP_404_NOT_FOUND)

        queryset = _attendance_report_queryset(
            request.user.school,
            student_date_deduplication=True,
            enrollment__student_id=student.pk,
        )
        records = queryset.select_related(
            'enrollment',
            'enrollment__academic_year',
            'enrollment__classroom',
            'enrollment__class_section',
        ).order_by('-attendance_date')
        history = [
            {
                'attendance_id': record.pk,
                'attendance_date': record.attendance_date,
                'status': record.status,
                'remarks': record.remarks,
                'enrollment_id': record.enrollment_id,
                'academic_year': record.enrollment.academic_year.name,
                'classroom': record.enrollment.classroom.name,
                'class_section': record.enrollment.class_section.name,
            }
            for record in records
        ]
        return Response({
            'student': {
                'id': student.pk,
                'uuid': student.uuid,
                'admission_number': student.admission_number,
                'first_name': student.first_name,
                'last_name': student.last_name,
            },
            'statistics': _attendance_report_statistics(queryset),
            'attendance_records': history,
        }, status=status.HTTP_200_OK)


class AttendanceMonthlyReportView(APIView):
    permission_classes = [IsAcademicYearSchoolAdmin]
    serializer_class = AttendanceMonthlyReportQuerySerializer

    def get(self, request, *args, **kwargs):
        serializer = self.serializer_class(
            data=request.query_params,
            context={'request': request},
        )
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        filters = serializer.validated_data
        start_date = date(filters['year'], filters['month'], 1)
        end_date = date(filters['year'], filters['month'], monthrange(
            filters['year'],
            filters['month'],
        )[1])
        queryset_filters = {
            'attendance_date__gte': start_date,
            'attendance_date__lte': end_date,
        }
        if 'classroom' in filters:
            queryset_filters['enrollment__classroom'] = filters['classroom']
        if 'class_section' in filters:
            queryset_filters['enrollment__class_section'] = filters['class_section']

        queryset = _attendance_report_queryset(
            request.user.school,
            student_date_deduplication=True,
            **queryset_filters,
        )
        return Response({
            'month': filters['month'],
            'year': filters['year'],
            'classroom': filters.get('classroom').pk if filters.get('classroom') else None,
            'class_section': filters.get('class_section').pk if filters.get('class_section') else None,
            **_attendance_report_statistics(queryset),
        }, status=status.HTTP_200_OK)


class ExaminationListCreateView(APIView):
    permission_classes = [IsAcademicYearSchoolAdmin]
    serializer_class = ExaminationSerializer

    def get(self, request, *args, **kwargs):
        examinations = Examination.objects.filter(
            school_id=request.user.school_id,
        ).select_related('school', 'academic_year', 'grading_scheme').order_by(
            '-start_date', 'name',
        )
        return Response(self.serializer_class(examinations, many=True).data, status=status.HTTP_200_OK)

    def post(self, request, *args, **kwargs):
        try:
            with transaction.atomic():
                school = _lock_school_for_scheduling(request.user.school_id)
                serializer = self.serializer_class(data=request.data, context={'request': request})
                if not serializer.is_valid():
                    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
                examination = serializer.save(school=school)
        except DjangoValidationError as exc:
            return Response(_django_validation_error_data(exc), status=status.HTTP_400_BAD_REQUEST)
        except IntegrityError:
            return Response({
                'name': ['An examination with this name already exists for this school and academic year.']
            }, status=status.HTTP_409_CONFLICT)
        return Response(self.serializer_class(examination).data, status=status.HTTP_201_CREATED)


class ExaminationDetailView(APIView):
    permission_classes = [IsAcademicYearSchoolAdmin]
    serializer_class = ExaminationSerializer

    def get_object(self, request, pk):
        return Examination.objects.filter(
            pk=pk,
            school_id=request.user.school_id,
        ).select_related('school', 'academic_year', 'grading_scheme').first()

    def get(self, request, pk, *args, **kwargs):
        examination = self.get_object(request, pk)
        if examination is None:
            return Response({'msg': 'Examination not found'}, status=status.HTTP_404_NOT_FOUND)
        return Response(self.serializer_class(examination).data, status=status.HTTP_200_OK)

    def patch(self, request, pk, *args, **kwargs):
        try:
            with transaction.atomic():
                _lock_school_for_scheduling(request.user.school_id)
                examination = self.get_object(request, pk)
                if examination is None:
                    return Response({'msg': 'Examination not found'}, status=status.HTTP_404_NOT_FOUND)
                if examination.status == Examination.StatusChoices.PUBLISHED:
                    return Response({'detail': 'Published examinations are read-only.'}, status=status.HTTP_400_BAD_REQUEST)
                serializer = self.serializer_class(
                    examination, data=request.data, partial=True, context={'request': request},
                )
                if not serializer.is_valid():
                    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
                examination = serializer.save()
        except DjangoValidationError as exc:
            return Response(_django_validation_error_data(exc), status=status.HTTP_400_BAD_REQUEST)
        except IntegrityError:
            return Response({'detail': 'Examination conflicts with an existing school/year record.'},
                            status=status.HTTP_409_CONFLICT)
        return Response(self.serializer_class(examination).data, status=status.HTTP_200_OK)


class ExaminationScheduleListCreateView(APIView):
    permission_classes = [IsExaminationScheduleReaderOrAdmin]
    serializer_class = ExaminationScheduleSerializer

    def get_queryset(self, request):
        queryset = ExaminationSchedule.objects.filter(
            examination__school_id=request.user.school_id,
        ).select_related(
            'examination', 'examination__academic_year', 'examination__school',
            'class_section', 'class_section__classroom', 'subject', 'marks_teacher',
        )
        if request.user.role == 'teacher':
            queryset = queryset.filter(
                marks_teacher=request.user,
                active_status=True,
                examination__active_status=True,
            )
        return queryset.order_by('exam_date', 'start_time', 'class_section_id', 'subject_id')

    def get(self, request, *args, **kwargs):
        return Response(self.serializer_class(self.get_queryset(request), many=True).data,
                        status=status.HTTP_200_OK)

    def post(self, request, *args, **kwargs):
        try:
            with transaction.atomic():
                _lock_school_for_scheduling(request.user.school_id)
                serializer = self.serializer_class(data=request.data, context={'request': request})
                if not serializer.is_valid():
                    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
                schedule = serializer.save()
        except DjangoValidationError as exc:
            return Response(_django_validation_error_data(exc), status=status.HTTP_400_BAD_REQUEST)
        except IntegrityError:
            return Response({
                'detail': 'This schedule conflicts with an existing examination, section, subject, or paper assignment.'
            }, status=status.HTTP_409_CONFLICT)
        return Response(self.serializer_class(schedule).data, status=status.HTTP_201_CREATED)


class ExaminationScheduleDetailView(APIView):
    permission_classes = [IsExaminationScheduleReaderOrAdmin]
    serializer_class = ExaminationScheduleSerializer

    def get_object(self, request, pk):
        queryset = ExaminationSchedule.objects.filter(
            pk=pk,
            examination__school_id=request.user.school_id,
        ).select_related(
            'examination', 'examination__academic_year', 'examination__school',
            'class_section', 'class_section__classroom', 'subject', 'marks_teacher',
        )
        if request.user.role == 'teacher':
            queryset = queryset.filter(
                marks_teacher=request.user,
                active_status=True,
                examination__active_status=True,
            )
        return queryset.first()

    def get(self, request, pk, *args, **kwargs):
        schedule = self.get_object(request, pk)
        if schedule is None:
            return Response({'msg': 'Examination schedule not found'}, status=status.HTTP_404_NOT_FOUND)
        return Response(self.serializer_class(schedule).data, status=status.HTTP_200_OK)

    def patch(self, request, pk, *args, **kwargs):
        if request.user.role != 'school_admin':
            return Response({'detail': 'Only school administrators may modify schedules.'}, status=status.HTTP_403_FORBIDDEN)
        try:
            with transaction.atomic():
                _lock_school_for_scheduling(request.user.school_id)
                schedule = self.get_object(request, pk)
                if schedule is None:
                    return Response({'msg': 'Examination schedule not found'}, status=status.HTTP_404_NOT_FOUND)
                if schedule.examination.status == Examination.StatusChoices.PUBLISHED:
                    return Response({'detail': 'Schedules for published examinations are read-only.'}, status=status.HTTP_400_BAD_REQUEST)
                serializer = self.serializer_class(
                    schedule, data=request.data, partial=True, context={'request': request},
                )
                if not serializer.is_valid():
                    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
                schedule = serializer.save()
        except DjangoValidationError as exc:
            return Response(_django_validation_error_data(exc), status=status.HTTP_400_BAD_REQUEST)
        except IntegrityError:
            return Response({
                'detail': 'This schedule conflicts with an existing examination, section, subject, or paper assignment.'
            }, status=status.HTTP_409_CONFLICT)
        return Response(self.serializer_class(schedule).data, status=status.HTTP_200_OK)


class GradingSchemeListCreateView(APIView):
    permission_classes = [IsAcademicYearSchoolAdmin]
    serializer_class = GradingSchemeSerializer

    def get(self, request, *args, **kwargs):
        schemes = GradingScheme.objects.filter(
            school_id=request.user.school_id,
        ).select_related('school', 'academic_year').order_by('academic_year__start_year', 'name')
        return Response(self.serializer_class(schemes, many=True).data, status=status.HTTP_200_OK)

    def post(self, request, *args, **kwargs):
        try:
            with transaction.atomic():
                school = _lock_school_for_scheduling(request.user.school_id)
                serializer = self.serializer_class(data=request.data, context={'request': request})
                if not serializer.is_valid():
                    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
                scheme = serializer.save(school=school)
        except DjangoValidationError as exc:
            return Response(_django_validation_error_data(exc), status=status.HTTP_400_BAD_REQUEST)
        except IntegrityError:
            return Response({
                'name': ['A grading scheme with this name already exists for this school and academic year.']
            }, status=status.HTTP_409_CONFLICT)
        return Response(self.serializer_class(scheme).data, status=status.HTTP_201_CREATED)


class GradingSchemeDetailView(APIView):
    permission_classes = [IsAcademicYearSchoolAdmin]
    serializer_class = GradingSchemeSerializer

    def get_object(self, request, pk):
        return GradingScheme.objects.filter(
            pk=pk, school_id=request.user.school_id,
        ).select_related('school', 'academic_year').first()

    def get(self, request, pk, *args, **kwargs):
        scheme = self.get_object(request, pk)
        if scheme is None:
            return Response({'msg': 'Grading scheme not found'}, status=status.HTTP_404_NOT_FOUND)
        return Response(self.serializer_class(scheme).data, status=status.HTTP_200_OK)

    def patch(self, request, pk, *args, **kwargs):
        try:
            with transaction.atomic():
                _lock_school_for_scheduling(request.user.school_id)
                scheme = self.get_object(request, pk)
                if scheme is None:
                    return Response({'msg': 'Grading scheme not found'}, status=status.HTTP_404_NOT_FOUND)
                serializer = self.serializer_class(
                    scheme, data=request.data, partial=True, context={'request': request},
                )
                if not serializer.is_valid():
                    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
                scheme = serializer.save()
        except DjangoValidationError as exc:
            return Response(_django_validation_error_data(exc), status=status.HTTP_400_BAD_REQUEST)
        except IntegrityError:
            return Response({'detail': 'Grading scheme conflicts with an existing school/year name.'},
                            status=status.HTTP_409_CONFLICT)
        return Response(self.serializer_class(scheme).data, status=status.HTTP_200_OK)


class GradeBandListCreateView(APIView):
    permission_classes = [IsAcademicYearSchoolAdmin]
    serializer_class = GradeBandSerializer

    def get_scheme(self, request, pk):
        return GradingScheme.objects.filter(
            pk=pk, school_id=request.user.school_id,
        ).select_related('school', 'academic_year').first()

    def get(self, request, pk, *args, **kwargs):
        scheme = self.get_scheme(request, pk)
        if scheme is None:
            return Response({'msg': 'Grading scheme not found'}, status=status.HTTP_404_NOT_FOUND)
        bands = GradeBand.objects.filter(grading_scheme=scheme).select_related(
            'grading_scheme',
        ).order_by(
            'minimum_percentage', 'maximum_percentage', 'grade',
        )
        serializer = self.serializer_class(bands, many=True, context={'grading_scheme': scheme})
        return Response(serializer.data, status=status.HTTP_200_OK)

    def post(self, request, pk, *args, **kwargs):
        try:
            with transaction.atomic():
                _lock_school_for_scheduling(request.user.school_id)
                scheme = self.get_scheme(request, pk)
                if scheme is None:
                    return Response({'msg': 'Grading scheme not found'}, status=status.HTTP_404_NOT_FOUND)
                serializer = self.serializer_class(
                    data=request.data,
                    context={'request': request, 'grading_scheme': scheme},
                )
                if not serializer.is_valid():
                    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
                band = serializer.save(grading_scheme=scheme)
        except DjangoValidationError as exc:
            return Response(_django_validation_error_data(exc), status=status.HTTP_400_BAD_REQUEST)
        except IntegrityError:
            return Response({'detail': 'Grade label or percentage range conflicts with this grading scheme.'},
                            status=status.HTTP_409_CONFLICT)
        return Response(self.serializer_class(band, context={'grading_scheme': scheme}).data,
                        status=status.HTTP_201_CREATED)


class GradeBandDetailView(APIView):
    permission_classes = [IsAcademicYearSchoolAdmin]
    serializer_class = GradeBandSerializer

    def get_object(self, request, pk):
        return GradeBand.objects.filter(
            pk=pk,
            grading_scheme__school_id=request.user.school_id,
        ).select_related('grading_scheme', 'grading_scheme__school', 'grading_scheme__academic_year').first()

    def get(self, request, pk, *args, **kwargs):
        band = self.get_object(request, pk)
        if band is None:
            return Response({'msg': 'Grade band not found'}, status=status.HTTP_404_NOT_FOUND)
        return Response(self.serializer_class(band).data, status=status.HTTP_200_OK)

    def patch(self, request, pk, *args, **kwargs):
        try:
            with transaction.atomic():
                _lock_school_for_scheduling(request.user.school_id)
                band = self.get_object(request, pk)
                if band is None:
                    return Response({'msg': 'Grade band not found'}, status=status.HTTP_404_NOT_FOUND)
                serializer = self.serializer_class(
                    band,
                    data=request.data,
                    partial=True,
                    context={'request': request, 'grading_scheme': band.grading_scheme},
                )
                if not serializer.is_valid():
                    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
                band = serializer.save()
        except DjangoValidationError as exc:
            return Response(_django_validation_error_data(exc), status=status.HTTP_400_BAD_REQUEST)
        except IntegrityError:
            return Response({'detail': 'Grade label or percentage range conflicts with this grading scheme.'},
                            status=status.HTTP_409_CONFLICT)
        return Response(self.serializer_class(band, context={'grading_scheme': band.grading_scheme}).data,
                        status=status.HTTP_200_OK)


class ScheduleMarksListCreateView(APIView):
    permission_classes = [IsMarkEntryUser]

    def _schedule(self, request, schedule_id):
        qs = ExaminationSchedule.objects.filter(
            pk=schedule_id, examination__school_id=request.user.school_id,
        ).select_related('examination', 'examination__school', 'class_section__classroom',
                         'subject', 'marks_teacher')
        if request.user.role == 'teacher':
            qs = qs.filter(marks_teacher=request.user)
        return qs.first()

    def get(self, request, schedule_id, *args, **kwargs):
        schedule = self._schedule(request, schedule_id)
        if schedule is None:
            return Response({'detail': 'Examination schedule not found.'}, status=status.HTTP_404_NOT_FOUND)
        marks = StudentMark.objects.filter(schedule=schedule, active_status=True).select_related(
            'schedule__examination', 'student', 'enrollment', 'entered_by',
        ).order_by('student__admission_number')
        return Response(StudentMarkSerializer(marks, many=True).data, status=status.HTTP_200_OK)

    def post(self, request, schedule_id, *args, **kwargs):
        try:
            with transaction.atomic():
                _lock_school_for_scheduling(request.user.school_id)
                schedule = self._schedule(request, schedule_id)
                if schedule is None:
                    return Response({'detail': 'Examination schedule not found.'}, status=status.HTTP_404_NOT_FOUND)
                if not schedule.active_status or not schedule.examination.active_status or schedule.examination.status == Examination.StatusChoices.PUBLISHED:
                    return Response({'detail': 'Marks cannot be entered for this examination schedule.'}, status=status.HTTP_400_BAD_REQUEST)
                serializer = StudentMarkSerializer(data=request.data, context={'request': request, 'schedule': schedule})
                if not serializer.is_valid():
                    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
                mark = serializer.save()
        except DjangoValidationError as exc:
            return Response(_django_validation_error_data(exc), status=status.HTTP_400_BAD_REQUEST)
        except IntegrityError:
            return Response({'detail': 'A mark already exists for this student and schedule.'}, status=status.HTTP_409_CONFLICT)
        return Response(StudentMarkSerializer(mark).data, status=status.HTTP_201_CREATED)


class ScheduleMarksBulkCreateView(APIView):
    permission_classes = [IsMarkEntryUser]

    def post(self, request, schedule_id, *args, **kwargs):
        try:
            with transaction.atomic():
                _lock_school_for_scheduling(request.user.school_id)
                schedule = ExaminationSchedule.objects.filter(
                    pk=schedule_id, examination__school_id=request.user.school_id,
                ).select_related('examination', 'class_section__classroom', 'subject', 'marks_teacher').first()
                if schedule is None or (request.user.role == 'teacher' and schedule.marks_teacher_id != request.user.pk):
                    return Response({'detail': 'Examination schedule not found.'}, status=status.HTTP_404_NOT_FOUND)
                if not schedule.active_status or not schedule.examination.active_status or schedule.examination.status == Examination.StatusChoices.PUBLISHED:
                    return Response({'detail': 'Marks cannot be entered for this examination schedule.'}, status=status.HTTP_400_BAD_REQUEST)
                serializer = BulkStudentMarkSerializer(data=request.data, context={'request': request, 'schedule': schedule})
                if not serializer.is_valid():
                    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
                marks = [StudentMark(
                    schedule=schedule, student=item['student'], enrollment=item['enrollment'],
                    marks_obtained=item['marks_obtained'], is_absent=item['is_absent'],
                    entered_by=request.user,
                ) for item in serializer.validated_data['marks']]
                for mark in marks:
                    mark.full_clean(validate_unique=False, validate_constraints=False)
                StudentMark.objects.bulk_create(marks)
        except DjangoValidationError as exc:
            return Response(_django_validation_error_data(exc), status=status.HTTP_400_BAD_REQUEST)
        except IntegrityError:
            return Response({'detail': 'One or more marks conflict with existing records.'}, status=status.HTTP_409_CONFLICT)
        saved = StudentMark.objects.filter(schedule=schedule, student_id__in=[m.student_id for m in marks]).select_related(
            'schedule__examination', 'student', 'enrollment', 'entered_by',
        ).order_by('student_id')
        return Response(StudentMarkSerializer(saved, many=True).data, status=status.HTTP_201_CREATED)


class StudentMarkCorrectionView(APIView):
    permission_classes = [IsMarkEntryUser]

    def patch(self, request, mark_id, *args, **kwargs):
        mark = StudentMark.objects.filter(
            pk=mark_id, schedule__examination__school_id=request.user.school_id,
        ).select_related('schedule__examination', 'schedule__marks_teacher').first()
        if mark is None:
            return Response({'detail': 'Student mark not found.'}, status=status.HTTP_404_NOT_FOUND)
        if request.user.role == 'teacher' and mark.schedule.marks_teacher_id != request.user.pk:
            return Response({'detail': 'Student mark not found.'}, status=status.HTTP_404_NOT_FOUND)
        serializer = MarkCorrectionSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        values = serializer.validated_data
        try:
            updated, _audit = correct_student_mark(
                mark.pk,
                marks_obtained=values.get('marks_obtained'),
                is_absent=values.get('is_absent'),
                reason=values['reason'], changed_by=request.user,
            )
        except StudentMarkCorrectionError as exc:
            detail = exc.args[0] if exc.args else 'Mark correction could not be completed.'
            return Response({'detail': detail}, status=status.HTTP_400_BAD_REQUEST)
        except DjangoValidationError as exc:
            return Response(_django_validation_error_data(exc), status=status.HTTP_400_BAD_REQUEST)
        return Response(StudentMarkSerializer(updated).data, status=status.HTTP_200_OK)


class ExaminationPublishView(APIView):
    permission_classes = [IsAcademicYearSchoolAdmin]

    def post(self, request, pk, *args, **kwargs):
        examination = Examination.objects.filter(
            pk=pk, school_id=request.user.school_id,
        ).only('pk', 'status').first()
        if examination is None:
            return Response({'detail': 'Examination not found.'}, status=status.HTTP_404_NOT_FOUND)
        try:
            results = publish_examination(examination.pk)
        except ExaminationPublicationError as exc:
            detail = str(exc)
            response_status = (
                status.HTTP_409_CONFLICT if 'already published' in detail.lower()
                else status.HTTP_400_BAD_REQUEST
            )
            return Response({'detail': detail}, status=response_status)
        published = Examination.objects.filter(
            pk=pk, school_id=request.user.school_id,
        ).values('status', 'published_at').first()
        return Response({
            'examination': pk,
            'status': published['status'],
            'published_at': published['published_at'],
            'result_count': len(results),
        }, status=status.HTTP_200_OK)


class ExaminationResultsView(APIView):
    permission_classes = [IsExaminationResultStaff]
    pagination_class = ExaminationResultPagination

    def get(self, request, pk, *args, **kwargs):
        examination = Examination.objects.filter(
            pk=pk, school_id=request.user.school_id,
            status=Examination.StatusChoices.PUBLISHED,
        ).select_related('academic_year').first()
        if examination is None:
            return Response({'detail': 'Published examination results not found.'}, status=status.HTTP_404_NOT_FOUND)
        queryset = _published_result_queryset(request.user.school).filter(examination=examination)
        section_filter = request.query_params.get('class_section')
        if section_filter:
            try:
                section_id = int(section_filter)
            except (TypeError, ValueError):
                return Response({'class_section': ['A valid section ID is required.']}, status=status.HTTP_400_BAD_REQUEST)
            section = ClassSection.objects.filter(
                pk=section_id, classroom__school_id=request.user.school_id,
            ).first()
            if section is None:
                return Response({'detail': 'Class section not found.'}, status=status.HTTP_404_NOT_FOUND)
            queryset = queryset.filter(enrollment__class_section=section, enrollment__academic_year_id=examination.academic_year_id)
        if request.user.role == 'teacher':
            queryset = _teacher_result_scope(queryset, request.user)
        paginator = self.pagination_class()
        page = paginator.paginate_queryset(queryset, request, view=self)
        return paginator.get_paginated_response(ExaminationResultSerializer(page, many=True).data)


class ExaminationSectionResultsView(APIView):
    permission_classes = [IsExaminationResultStaff]
    pagination_class = ExaminationResultPagination

    def get(self, request, pk, section_id, *args, **kwargs):
        examination = Examination.objects.filter(
            pk=pk, school_id=request.user.school_id,
            status=Examination.StatusChoices.PUBLISHED,
        ).first()
        section = ClassSection.objects.filter(
            pk=section_id, classroom__school_id=request.user.school_id,
        ).select_related('classroom').first()
        if examination is None or section is None:
            return Response({'detail': 'Published examination results not found.'}, status=status.HTTP_404_NOT_FOUND)
        queryset = _published_result_queryset(request.user.school).filter(
            examination=examination,
            enrollment__class_section=section,
            enrollment__academic_year_id=examination.academic_year_id,
        )
        if request.user.role == 'teacher':
            assigned = ExaminationSchedule.objects.filter(
                examination=examination, class_section=section,
                marks_teacher=request.user, active_status=True,
            ).exists()
            other_assignments = ExaminationSchedule.objects.filter(
                examination=examination, class_section=section, active_status=True,
            ).exclude(marks_teacher=request.user).exists()
            if not assigned or other_assignments:
                return Response({'detail': 'Published examination results not found.'}, status=status.HTTP_404_NOT_FOUND)
            queryset = _teacher_result_scope(queryset, request.user)
        paginator = self.pagination_class()
        page = paginator.paginate_queryset(queryset, request, view=self)
        return paginator.get_paginated_response(ExaminationResultSerializer(page, many=True).data)


class MyExaminationResultsView(APIView):
    permission_classes = [IsMyResultsUser]
    pagination_class = ExaminationResultPagination

    def get(self, request, *args, **kwargs):
        queryset = _published_result_queryset(request.user.school)
        if request.user.role == 'student':
            if not Student.objects.filter(
                user=request.user, school_id=request.user.school_id, active_status=True,
            ).exists():
                queryset = queryset.none()
            else:
                queryset = queryset.filter(student__user=request.user, student__active_status=True)
        else:
            parent = Parent.objects.filter(
                user=request.user, school_id=request.user.school_id, active_status=True,
            ).only('pk').first()
            if parent is None:
                queryset = queryset.none()
            else:
                queryset = queryset.filter(
                    student__school_id=request.user.school_id,
                    student__parent_relationships__parent_id=parent.pk,
                    student__parent_relationships__parent__school_id=request.user.school_id,
                    student__parent_relationships__active_status=True,
                ).distinct()
        paginator = self.pagination_class()
        page = paginator.paginate_queryset(queryset, request, view=self)
        return paginator.get_paginated_response(ExaminationResultSerializer(page, many=True).data)


class StaffStudentResultsView(APIView):
    permission_classes = [IsExaminationResultStaff]
    pagination_class = ExaminationResultPagination

    def get(self, request, student_id, *args, **kwargs):
        student = Student.objects.filter(
            pk=student_id, school_id=request.user.school_id,
        ).only('pk').first()
        if student is None:
            return Response({'detail': 'Student not found.'}, status=status.HTTP_404_NOT_FOUND)
        queryset = _published_result_queryset(request.user.school).filter(student_id=student.pk)
        if request.user.role == 'teacher':
            queryset = _teacher_result_scope(queryset, request.user)
        paginator = self.pagination_class()
        page = paginator.paginate_queryset(queryset, request, view=self)
        return paginator.get_paginated_response(ExaminationResultSerializer(page, many=True).data)


class FeeCategoryListCreateView(APIView):
    def get_permissions(self):
        return [FeeStaffReadPermission() if self.request.method == 'GET' else FeeStaffWritePermission()]

    def get(self, request):
        queryset = FeeCategory.objects.filter(school_id=request.user.school_id)
        if request.query_params.get('active') in {'true', 'false'}:
            queryset = queryset.filter(active_status=request.query_params['active'] == 'true')
        paginator = FeePagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        return paginator.get_paginated_response(FeeCategorySerializer(page, many=True).data)

    def post(self, request):
        serializer = FeeCategorySerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        try:
            with transaction.atomic():
                _lock_school_for_scheduling(request.user.school_id)
                category = FeeCategory(school=request.user.school, **serializer.validated_data)
                category.save()
        except (IntegrityError, DjangoValidationError) as exc:
            return Response({'detail': 'Fee category conflicts with an existing record.'}, status=status.HTTP_409_CONFLICT)
        return Response(FeeCategorySerializer(category).data, status=status.HTTP_201_CREATED)


class FeeCategoryDetailView(APIView):
    def get_permissions(self):
        return [FeeStaffReadPermission() if self.request.method == 'GET' else FeeStaffWritePermission()]

    def _get(self, request, pk):
        return FeeCategory.objects.filter(pk=pk, school_id=request.user.school_id).first()

    def get(self, request, pk):
        obj = self._get(request, pk)
        return Response(FeeCategorySerializer(obj).data) if obj else Response({'detail': 'Fee category not found.'}, status=404)

    def patch(self, request, pk):
        obj = self._get(request, pk)
        if obj is None:
            return Response({'detail': 'Fee category not found.'}, status=404)
        serializer = FeeCategorySerializer(obj, data=request.data, partial=True, context={'request': request})
        serializer.is_valid(raise_exception=True)
        try:
            with transaction.atomic():
                _lock_school_for_scheduling(request.user.school_id)
                obj = FeeCategory.objects.select_for_update().get(pk=pk, school_id=request.user.school_id)
                for field, value in serializer.validated_data.items():
                    setattr(obj, field, value)
                obj.save()
        except (IntegrityError, DjangoValidationError):
            return Response({'detail': 'Fee category conflicts with an existing record.'}, status=409)
        return Response(FeeCategorySerializer(obj).data)

    def delete(self, request, pk):
        with transaction.atomic():
            _lock_school_for_scheduling(request.user.school_id)
            obj = FeeCategory.objects.select_for_update().filter(pk=pk, school_id=request.user.school_id).first()
            if obj is None:
                return Response({'detail': 'Fee category not found.'}, status=404)
            obj.active_status = False
            obj.save(update_fields=['active_status', 'updated_at'])
        return Response(status=status.HTTP_204_NO_CONTENT)


class FeeStructureListCreateView(APIView):
    def get_permissions(self):
        return [FeeStaffReadPermission() if self.request.method == 'GET' else FeeStaffWritePermission()]

    def get(self, request):
        queryset = FeeStructure.objects.filter(school_id=request.user.school_id).select_related('academic_year', 'category', 'classroom')
        if request.query_params.get('active') in {'true', 'false'}:
            queryset = queryset.filter(active_status=request.query_params['active'] == 'true')
        paginator = FeePagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        return paginator.get_paginated_response(FeeStructureSerializer(page, many=True).data)

    def post(self, request):
        serializer = FeeStructureSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        try:
            with transaction.atomic():
                _lock_school_for_scheduling(request.user.school_id)
                obj = FeeStructure(school=request.user.school, **serializer.validated_data)
                obj.save()
        except (IntegrityError, DjangoValidationError):
            return Response({'detail': 'Fee structure conflicts with an existing record.'}, status=409)
        return Response(FeeStructureSerializer(obj).data, status=201)


class FeeStructureDetailView(APIView):
    def get_permissions(self):
        return [FeeStaffReadPermission() if self.request.method == 'GET' else FeeStaffWritePermission()]

    def _get(self, request, pk):
        return FeeStructure.objects.select_related('academic_year', 'category', 'classroom').filter(pk=pk, school_id=request.user.school_id).first()

    def get(self, request, pk):
        obj = self._get(request, pk)
        return Response(FeeStructureSerializer(obj).data) if obj else Response({'detail': 'Fee structure not found.'}, status=404)

    def patch(self, request, pk):
        obj = self._get(request, pk)
        if obj is None:
            return Response({'detail': 'Fee structure not found.'}, status=404)
        serializer = FeeStructureSerializer(obj, data=request.data, partial=True, context={'request': request})
        serializer.is_valid(raise_exception=True)
        try:
            with transaction.atomic():
                _lock_school_for_scheduling(request.user.school_id)
                obj = FeeStructure.objects.select_for_update().get(pk=pk, school_id=request.user.school_id)
                for field, value in serializer.validated_data.items():
                    setattr(obj, field, value)
                obj.save()
        except (IntegrityError, DjangoValidationError):
            return Response({'detail': 'Fee structure conflicts with an existing record.'}, status=409)
        return Response(FeeStructureSerializer(obj).data)

    def delete(self, request, pk):
        with transaction.atomic():
            _lock_school_for_scheduling(request.user.school_id)
            obj = FeeStructure.objects.select_for_update().filter(pk=pk, school_id=request.user.school_id).first()
            if obj is None:
                return Response({'detail': 'Fee structure not found.'}, status=404)
            obj.active_status = False
            obj.save(update_fields=['active_status', 'updated_at'])
        return Response(status=status.HTTP_204_NO_CONTENT)


class StudentFeeListCreateView(APIView):
    permission_classes = [FeeRecordPermission]

    def get(self, request):
        queryset = _accessible_student_fees(request.user).order_by('due_date', 'pk')
        paginator = FeePagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        return paginator.get_paginated_response(StudentFeeSerializer(page, many=True).data)

    def post(self, request):
        if request.user.role not in {'school_admin', 'accountant'}:
            return Response({'detail': 'You do not have permission to perform this action.'}, status=403)
        serializer = StudentFeeSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        try:
            obj = assign_student_fee(
                school_id=request.user.school_id,
                enrollment_id=serializer.validated_data['enrollment'].pk,
                fee_structure_id=serializer.validated_data['fee_structure'].pk,
            )
        except StudentFeeAssignmentError as exc:
            return Response({'detail': str(exc)}, status=409)
        return Response(StudentFeeSerializer(obj).data, status=201)


class StudentFeeDetailView(APIView):
    permission_classes = [FeeRecordPermission]

    def get(self, request, pk):
        obj = _accessible_student_fees(request.user).filter(pk=pk).first()
        if obj is None:
            return Response({'detail': 'Student fee assignment not found.'}, status=404)
        return Response(StudentFeeSerializer(obj).data)


class StudentFeePaymentsView(APIView):
    permission_classes = [FeeRecordPermission]

    def get(self, request, student_fee_id):
        fee = _accessible_student_fees(request.user).filter(pk=student_fee_id).first()
        if fee is None:
            return Response({'detail': 'Student fee assignment not found.'}, status=404)
        queryset = FeePayment.objects.filter(student_fee_id=fee.pk, school_id=request.user.school_id).select_related('receipt')
        paginator = FeePagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        return paginator.get_paginated_response(FeePaymentSerializer(page, many=True).data)

    def post(self, request, student_fee_id):
        if request.user.role not in {'school_admin', 'accountant'}:
            return Response({'detail': 'You do not have permission to perform this action.'}, status=403)
        fee = StudentFee.objects.filter(pk=student_fee_id, school_id=request.user.school_id).only('pk').first()
        if fee is None:
            return Response({'detail': 'Student fee assignment not found.'}, status=404)
        serializer = FeePaymentCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            payment = record_fee_payment(
                school_id=request.user.school_id, student_fee_id=fee.pk,
                recorded_by=request.user, **serializer.validated_data,
            )
        except FeePaymentError as exc:
            return Response({'detail': str(exc)}, status=400)
        return Response(FeePaymentSerializer(payment).data, status=201)


class FeeReceiptDetailView(APIView):
    permission_classes = [FeeRecordPermission]

    def get(self, request, receipt_id):
        fee_ids = _accessible_student_fees(request.user).values('pk')
        receipt = PaymentReceipt.objects.select_related('payment').filter(
            pk=receipt_id, school_id=request.user.school_id,
            payment__student_fee_id__in=fee_ids,
        ).first()
        if receipt is None:
            return Response({'detail': 'Receipt not found.'}, status=404)
        return Response(PaymentReceiptSerializer(receipt).data)


class MyFeeSummaryView(APIView):
    permission_classes = [MyFeePermission]

    def get(self, request):
        fees = _accessible_student_fees(request.user).filter(active_status=True).order_by('student_id', 'due_date', 'pk')
        rows = list(fees)
        by_student = {}
        for fee in rows:
            entry = by_student.setdefault(fee.student_id, {
                'student_id': fee.student_id,
                'student_name': f'{fee.student.first_name} {fee.student.last_name}'.strip(),
                'assigned_amount': Decimal('0.00'), 'amount_paid': Decimal('0.00'),
                'outstanding_balance': Decimal('0.00'), 'fees': [],
            })
            entry['assigned_amount'] += fee.assigned_amount
            entry['amount_paid'] += fee.amount_paid
            entry['outstanding_balance'] += fee.outstanding_balance
            entry['fees'].append(StudentFeeSerializer(fee).data)
        result = list(by_student.values())
        return Response({
            'students': result,
            'assigned_amount': sum((row['assigned_amount'] for row in result), Decimal('0.00')),
            'amount_paid': sum((row['amount_paid'] for row in result), Decimal('0.00')),
            'outstanding_balance': sum((row['outstanding_balance'] for row in result), Decimal('0.00')),
        })


class OutstandingFeeReportView(APIView):
    permission_classes = [FeeStaffReadPermission]

    def get(self, request):
        query = OutstandingFeeFilterSerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        filters = query.validated_data
        queryset = _accessible_student_fees(request.user).filter(
            active_status=True, fee_structure__active_status=True,
            fee_structure__academic_year__active_status=True,
        ).exclude(payment_status=StudentFee.PaymentStatusChoices.PAID)
        if 'academic_year' in filters:
            queryset = queryset.filter(fee_structure__academic_year_id=filters['academic_year'])
        if 'classroom' in filters:
            queryset = queryset.filter(enrollment__classroom_id=filters['classroom'])
        if 'due_before' in filters:
            queryset = queryset.filter(due_date__lte=filters['due_before'])
        queryset = queryset.order_by('due_date', 'student_id', 'pk')
        paginator = FeePagination()
        if 'page_size' in filters:
            paginator.page_size = filters['page_size']
        page = paginator.paginate_queryset(queryset, request, view=self)
        return paginator.get_paginated_response(StudentFeeSerializer(page, many=True).data)


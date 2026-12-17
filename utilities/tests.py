from django.urls import reverse
from django.core.exceptions import ValidationError
from django.db import IntegrityError, OperationalError, connection, connections, transaction
from django.db.models.deletion import ProtectedError
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient, APITestCase
from unittest import skipUnless
from unittest.mock import patch
import threading
from decimal import Decimal

from authentication.models import RoleChoices, User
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
    PaymentReceipt,
    StudentFee,
    GradeBand,
    GradingScheme,
    MarkAudit,
    Parent,
    SchoolProfile,
    Student,
    StudentMark,
    StudentParent,
    Subject,
    PeriodTiming,
    TimetableEntry,
    _lock_school_for_scheduling,
)
from .serializers import (
    ClassSectionSerializer,
    ExaminationScheduleSerializer,
    ExaminationSerializer,
    GradeBandSerializer,
    GradingSchemeSerializer,
    PeriodTimingSerializer,
    TimetableEntrySerializer,
)
from .services import (
    ExaminationPublicationError,
    StudentMarkCorrectionError,
    calculate_examination_results,
    correct_student_mark,
    publish_examination,
    assign_student_fee,
    record_fee_payment,
    FeePaymentError,
)


class AcademicYearAPITests(APITestCase):
    def setUp(self):
        self.school_one = SchoolProfile.objects.create(
            name='School One',
            address='Address One',
            phone='1111111111',
            email='one@example.com',
        )
        self.school_two = SchoolProfile.objects.create(
            name='School Two',
            address='Address Two',
            phone='2222222222',
            email='two@example.com',
        )
        self.admin_one = User.objects.create_user(
            username='school_admin_one',
            email='admin1@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.SCHOOL_ADMIN,
            school=self.school_one,
        )
        self.admin_two = User.objects.create_user(
            username='school_admin_two',
            email='admin2@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.SCHOOL_ADMIN,
            school=self.school_two,
        )
        self.student = User.objects.create_user(
            username='student_one',
            email='student@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.STUDENT,
            school=self.school_one,
        )
        self.list_url = reverse('academic-year-list-create')

    def create_academic_year(self, school, start_year=2026, end_year=2027):
        return AcademicYear.objects.create(
            school=school,
            start_year=start_year,
            end_year=end_year,
        )

    def test_only_authenticated_school_admins_can_manage_academic_years(self):
        response = self.client.get(self.list_url)
        self.assertIn(response.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))

        self.client.force_authenticate(user=self.student)
        response = self.client.get(self.list_url)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

        superuser = User.objects.create_superuser(
            username='superuser_student_role',
            email='superuser@example.com',
            password='StrongTestPassword123!',
            school=self.school_one,
        )
        self.client.force_authenticate(user=superuser)
        response = self.client.get(self.list_url)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_school_admin_can_create_list_retrieve_update_and_deactivate(self):
        self.client.force_authenticate(user=self.admin_one)
        response = self.client.post(self.list_url, {
            'start_year': 2026,
            'end_year': 2027,
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        academic_year_id = response.data['id']
        self.assertEqual(response.data['school'], self.school_one.id)
        self.assertEqual(response.data['name'], '2026-2027')

        response = self.client.get(self.list_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)

        detail_url = reverse('academic-year-detail', args=[academic_year_id])
        response = self.client.get(detail_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response = self.client.patch(detail_url, {
            'start_year': 2027,
            'end_year': 2028,
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['name'], '2027-2028')

        response = self.client.delete(detail_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(AcademicYear.objects.get(pk=academic_year_id).active_status)

        response = self.client.get(self.list_url)
        self.assertEqual(response.data, [])

    def test_school_is_assigned_from_request_and_cannot_be_changed(self):
        self.client.force_authenticate(user=self.admin_one)
        response = self.client.post(self.list_url, {
            'start_year': 2026,
            'end_year': 2027,
            'school': self.school_two.id,
        }, format='json')

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        academic_year = AcademicYear.objects.get(pk=response.data['id'])
        self.assertEqual(academic_year.school_id, self.school_one.id)

        response = self.client.patch(
            reverse('academic-year-detail', args=[academic_year.pk]),
            {'school': self.school_two.id},
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        academic_year.refresh_from_db()
        self.assertEqual(academic_year.school_id, self.school_one.id)

    def test_other_school_academic_year_is_not_visible_or_mutable(self):
        academic_year = self.create_academic_year(self.school_two)
        self.client.force_authenticate(user=self.admin_one)
        detail_url = reverse('academic-year-detail', args=[academic_year.pk])

        self.assertEqual(self.client.get(self.list_url).data, [])
        self.assertEqual(self.client.get(detail_url).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(
            self.client.patch(detail_url, {'start_year': 2027}, format='json').status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(self.client.delete(detail_url).status_code, status.HTTP_404_NOT_FOUND)
        academic_year.refresh_from_db()
        self.assertTrue(academic_year.active_status)

    def test_year_validation_and_duplicate_prevention_are_school_scoped(self):
        self.client.force_authenticate(user=self.admin_one)
        invalid_response = self.client.post(self.list_url, {
            'start_year': 2026,
            'end_year': 2028,
        }, format='json')
        self.assertEqual(invalid_response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('end_year', invalid_response.data)

        valid_data = {'start_year': 2026, 'end_year': 2027}
        self.assertEqual(
            self.client.post(self.list_url, valid_data, format='json').status_code,
            status.HTTP_201_CREATED,
        )
        duplicate_response = self.client.post(self.list_url, valid_data, format='json')
        self.assertEqual(duplicate_response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('start_year', duplicate_response.data)

        self.client.force_authenticate(user=self.admin_two)
        other_school_response = self.client.post(self.list_url, valid_data, format='json')
        self.assertEqual(other_school_response.status_code, status.HTTP_201_CREATED)

    def test_current_year_defaults_false_and_switch_is_school_scoped(self):
        self.client.force_authenticate(user=self.admin_one)
        response = self.client.post(self.list_url, {
            'start_year': 2026, 'end_year': 2027, 'is_current': True,
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        first = AcademicYear.objects.get(pk=response.data['id'])
        self.assertFalse(first.is_current)

        second = self.create_academic_year(self.school_one, 2027, 2028)
        third = self.create_academic_year(self.school_one, 2028, 2029)
        first_url = reverse('academic-year-set-current', args=[first.pk])
        second_url = reverse('academic-year-set-current', args=[second.pk])
        self.assertEqual(self.client.post(first_url).status_code, status.HTTP_200_OK)
        self.assertEqual(self.client.post(second_url).status_code, status.HTTP_200_OK)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertFalse(first.is_current)
        self.assertTrue(second.is_current)

        self.client.force_authenticate(user=self.admin_two)
        other_school_year = self.create_academic_year(self.school_two)
        self.assertEqual(
            self.client.post(reverse('academic-year-set-current', args=[third.pk])).status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(
            self.client.post(reverse('academic-year-set-current', args=[other_school_year.pk])).status_code,
            status.HTTP_200_OK,
        )
        self.assertEqual(
            AcademicYear.objects.filter(school=self.school_two, is_current=True).count(), 1,
        )

    def test_inactive_year_cannot_become_current_and_unauthorized_user_is_denied(self):
        inactive_year = AcademicYear.objects.create(
            school=self.school_one, start_year=2040, end_year=2041, active_status=False,
        )
        self.client.force_authenticate(user=self.admin_one)
        response = self.client.post(reverse('academic-year-set-current', args=[inactive_year.pk]))
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

        self.client.force_authenticate(user=self.student)
        self.assertEqual(
            self.client.post(reverse('academic-year-set-current', args=[inactive_year.pk])).status_code,
            status.HTTP_403_FORBIDDEN,
        )


class ClassRoomAPITests(APITestCase):
    def setUp(self):
        self.school_one = SchoolProfile.objects.create(
            name='Classroom School One',
            address='Address One',
            phone='3333333333',
            email='classroom-one@example.com',
        )
        self.school_two = SchoolProfile.objects.create(
            name='Classroom School Two',
            address='Address Two',
            phone='4444444444',
            email='classroom-two@example.com',
        )
        self.admin_one = User.objects.create_user(
            username='classroom_admin_one',
            email='classroom-admin1@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.SCHOOL_ADMIN,
            school=self.school_one,
        )
        self.admin_two = User.objects.create_user(
            username='classroom_admin_two',
            email='classroom-admin2@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.SCHOOL_ADMIN,
            school=self.school_two,
        )
        self.student = User.objects.create_user(
            username='classroom_student',
            email='classroom-student@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.STUDENT,
            school=self.school_one,
        )
        self.list_url = reverse('classroom-list-create')

    def create_classroom(self, school, class_number=1):
        return ClassRoom.objects.create(school=school, class_number=class_number)

    def test_only_authenticated_school_admins_can_manage_classrooms(self):
        response = self.client.get(self.list_url)
        self.assertIn(response.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))

        self.client.force_authenticate(user=self.student)
        response = self.client.get(self.list_url)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

        inactive_school = SchoolProfile.objects.create(
            name='Inactive Classroom School',
            address='Address',
            phone='5555555555',
            email='inactive-classroom@example.com',
            active_status=False,
        )
        inactive_school_admin = User.objects.create_user(
            username='inactive_school_admin',
            email='inactive-admin@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.SCHOOL_ADMIN,
            school=inactive_school,
        )
        self.client.force_authenticate(user=inactive_school_admin)
        response = self.client.get(self.list_url)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_school_admin_can_create_list_retrieve_update_and_deactivate(self):
        self.client.force_authenticate(user=self.admin_one)
        response = self.client.post(self.list_url, {'class_number': 1}, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        classroom_id = response.data['id']
        self.assertEqual(response.data['school'], self.school_one.id)
        self.assertEqual(response.data['name'], 'Class 1')

        response = self.client.get(self.list_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)

        detail_url = reverse('classroom-detail', args=[classroom_id])
        self.assertEqual(self.client.get(detail_url).status_code, status.HTTP_200_OK)

        response = self.client.patch(detail_url, {'class_number': 2}, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['name'], 'Class 2')

        response = self.client.delete(detail_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(ClassRoom.objects.get(pk=classroom_id).active_status)
        self.assertEqual(self.client.get(self.list_url).data, [])

    def test_school_is_assigned_from_request_and_cannot_be_changed(self):
        self.client.force_authenticate(user=self.admin_one)
        response = self.client.post(self.list_url, {
            'class_number': 1,
            'school': self.school_two.id,
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        classroom = ClassRoom.objects.get(pk=response.data['id'])
        self.assertEqual(classroom.school_id, self.school_one.id)
        response = self.client.patch(
            reverse('classroom-detail', args=[classroom.pk]),
            {'school': self.school_two.id},
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        classroom.refresh_from_db()
        self.assertEqual(classroom.school_id, self.school_one.id)

    def test_class_number_validation_and_duplicate_prevention_are_school_scoped(self):
        self.client.force_authenticate(user=self.admin_one)
        for class_number in (0, 13):
            with self.subTest(class_number=class_number):
                response = self.client.post(
                    self.list_url,
                    {'class_number': class_number},
                    format='json',
                )
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn('class_number', response.data)

        valid_data = {'class_number': 1}
        self.assertEqual(
            self.client.post(self.list_url, valid_data, format='json').status_code,
            status.HTTP_201_CREATED,
        )
        duplicate_response = self.client.post(self.list_url, valid_data, format='json')
        self.assertEqual(duplicate_response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('class_number', duplicate_response.data)

        self.client.force_authenticate(user=self.admin_two)
        other_school_response = self.client.post(self.list_url, valid_data, format='json')
        self.assertEqual(other_school_response.status_code, status.HTTP_201_CREATED)

    def test_other_school_classroom_is_not_visible_or_mutable(self):
        classroom = self.create_classroom(self.school_two)
        self.client.force_authenticate(user=self.admin_one)
        detail_url = reverse('classroom-detail', args=[classroom.pk])

        self.assertEqual(self.client.get(self.list_url).data, [])
        self.assertEqual(self.client.get(detail_url).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(
            self.client.patch(detail_url, {'class_number': 2}, format='json').status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(self.client.delete(detail_url).status_code, status.HTTP_404_NOT_FOUND)
        classroom.refresh_from_db()
        self.assertTrue(classroom.active_status)


class ClassSectionAPITests(APITestCase):
    def setUp(self):
        self.school_one = SchoolProfile.objects.create(
            name='Section School One',
            address='Address One',
            phone='6666666666',
            email='section-one@example.com',
        )
        self.school_two = SchoolProfile.objects.create(
            name='Section School Two',
            address='Address Two',
            phone='7777777777',
            email='section-two@example.com',
        )
        self.admin_one = User.objects.create_user(
            username='section_admin_one',
            email='section-admin1@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.SCHOOL_ADMIN,
            school=self.school_one,
        )
        self.admin_two = User.objects.create_user(
            username='section_admin_two',
            email='section-admin2@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.SCHOOL_ADMIN,
            school=self.school_two,
        )
        self.student = User.objects.create_user(
            username='section_student',
            email='section-student@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.STUDENT,
            school=self.school_one,
        )
        self.classroom_one = ClassRoom.objects.create(school=self.school_one, class_number=1)
        self.classroom_two = ClassRoom.objects.create(school=self.school_one, class_number=2)
        self.other_school_classroom = ClassRoom.objects.create(
            school=self.school_two,
            class_number=1,
        )
        self.list_url = reverse('class-section-list-create')

    def create_section(self, classroom, name='A'):
        return ClassSection.objects.create(classroom=classroom, name=name)

    def test_only_authenticated_school_admins_with_active_school_can_manage_sections(self):
        response = self.client.get(self.list_url)
        self.assertIn(response.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))

        self.client.force_authenticate(user=self.student)
        response = self.client.get(self.list_url)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

        inactive_school = SchoolProfile.objects.create(
            name='Inactive Section School',
            address='Address',
            phone='8888888888',
            email='inactive-section@example.com',
            active_status=False,
        )
        inactive_admin = User.objects.create_user(
            username='inactive_section_admin',
            email='inactive-section-admin@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.SCHOOL_ADMIN,
            school=inactive_school,
        )
        self.client.force_authenticate(user=inactive_admin)
        response = self.client.get(self.list_url)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_school_admin_can_create_list_retrieve_update_and_deactivate_sections(self):
        self.client.force_authenticate(user=self.admin_one)
        response = self.client.post(self.list_url, {
            'classroom': self.classroom_one.id,
            'name': '  b  ',
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        section_id = response.data['id']
        self.assertEqual(response.data['name'], 'B')
        self.assertEqual(response.data['classroom'], self.classroom_one.id)
        self.assertEqual(response.data['school'], self.school_one.id)

        response = self.client.get(self.list_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)

        detail_url = reverse('class-section-detail', args=[section_id])
        self.assertEqual(self.client.get(detail_url).status_code, status.HTTP_200_OK)

        response = self.client.patch(detail_url, {'name': ' c '}, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['name'], 'C')

        response = self.client.delete(detail_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(ClassSection.objects.get(pk=section_id).active_status)
        self.assertEqual(self.client.get(self.list_url).data, [])

    def test_classroom_must_be_active_and_belong_to_requesting_school(self):
        self.client.force_authenticate(user=self.admin_one)
        for classroom_id in (self.other_school_classroom.id,):
            with self.subTest(classroom_id=classroom_id):
                response = self.client.post(self.list_url, {
                    'classroom': classroom_id,
                    'name': 'A',
                }, format='json')
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn('classroom', response.data)

        inactive_classroom = ClassRoom.objects.create(
            school=self.school_one,
            class_number=3,
            active_status=False,
        )
        response = self.client.post(self.list_url, {
            'classroom': inactive_classroom.id,
            'name': 'A',
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('classroom', response.data)

        section = self.create_section(self.classroom_one)
        response = self.client.patch(
            reverse('class-section-detail', args=[section.pk]),
            {'classroom': self.other_school_classroom.id},
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        section.refresh_from_db()
        self.assertEqual(section.classroom_id, self.classroom_one.id)

    def test_section_creation_and_update_lock_school_before_validation(self):
        self.client.force_authenticate(user=self.admin_one)
        events = []
        lock_school = _lock_school_for_scheduling
        validate = ClassSectionSerializer.validate

        def track_lock(school_id):
            events.append('lock')
            return lock_school(school_id)

        def track_validate(serializer, attrs):
            events.append('validate')
            return validate(serializer, attrs)

        with patch('utilities.views._lock_school_for_scheduling', side_effect=track_lock):
            with patch.object(ClassSectionSerializer, 'validate', track_validate):
                created = self.client.post(self.list_url, {
                    'classroom': self.classroom_one.pk, 'name': 'LOCK',
                }, format='json')
                self.assertEqual(created.status_code, status.HTTP_201_CREATED)
                self.assertLess(events.index('lock'), events.index('validate'))
                events.clear()
                updated = self.client.patch(
                    reverse('class-section-detail', args=[created.data['id']]),
                    {'name': 'LOCKED'}, format='json',
                )
                self.assertEqual(updated.status_code, status.HTTP_200_OK)
                self.assertLess(events.index('lock'), events.index('validate'))

    def test_duplicate_names_are_blocked_per_classroom_but_allowed_across_classrooms(self):
        self.client.force_authenticate(user=self.admin_one)
        response = self.client.post(self.list_url, {
            'classroom': self.classroom_one.id,
            'name': 'a',
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data['name'], 'A')

        duplicate_response = self.client.post(self.list_url, {
            'classroom': self.classroom_one.id,
            'name': ' A ',
        }, format='json')
        self.assertEqual(duplicate_response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('name', duplicate_response.data)

        other_class_response = self.client.post(self.list_url, {
            'classroom': self.classroom_two.id,
            'name': 'a',
        }, format='json')
        self.assertEqual(other_class_response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(other_class_response.data['name'], 'A')

    def test_other_school_sections_are_not_visible_or_mutable(self):
        section = self.create_section(self.other_school_classroom)
        self.client.force_authenticate(user=self.admin_one)
        detail_url = reverse('class-section-detail', args=[section.pk])

        self.assertEqual(self.client.get(self.list_url).data, [])
        self.assertEqual(self.client.get(detail_url).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(
            self.client.patch(detail_url, {'name': 'B'}, format='json').status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(self.client.delete(detail_url).status_code, status.HTTP_404_NOT_FOUND)
        section.refresh_from_db()
        self.assertTrue(section.active_status)


class StudentManagementModelTests(TestCase):
    def setUp(self):
        self.school_one = SchoolProfile.objects.create(
            name='Model Test School One',
            address='Address One',
            phone='1111111000',
            email='model-school-one@example.com',
        )
        self.school_two = SchoolProfile.objects.create(
            name='Model Test School Two',
            address='Address Two',
            phone='2222222000',
            email='model-school-two@example.com',
        )
        self.student_user = User.objects.create_user(
            username='model_student_user',
            email='model-student-user@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.STUDENT,
            school=self.school_one,
        )
        self.other_school_student_user = User.objects.create_user(
            username='model_other_school_student_user',
            email='model-other-student-user@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.STUDENT,
            school=self.school_two,
        )
        self.parent_user = User.objects.create_user(
            username='model_parent_user',
            email='model-parent-user@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.PARENT,
            school=self.school_one,
        )
        self.other_school_parent_user = User.objects.create_user(
            username='model_other_school_parent_user',
            email='model-other-parent-user@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.PARENT,
            school=self.school_two,
        )
        self.academic_year = AcademicYear.objects.create(
            school=self.school_one,
            start_year=2026,
            end_year=2027,
        )
        self.other_school_academic_year = AcademicYear.objects.create(
            school=self.school_two,
            start_year=2026,
            end_year=2027,
        )
        self.classroom = ClassRoom.objects.create(school=self.school_one, class_number=1)
        self.other_classroom = ClassRoom.objects.create(school=self.school_one, class_number=2)
        self.other_school_classroom = ClassRoom.objects.create(
            school=self.school_two,
            class_number=1,
        )
        self.section = ClassSection.objects.create(classroom=self.classroom, name='A')
        self.other_class_section = ClassSection.objects.create(
            classroom=self.other_classroom,
            name='A',
        )

    def create_student(self, school=None, admission_number='ADM-001', **kwargs):
        return Student.objects.create(
            school=school or self.school_one,
            admission_number=admission_number,
            first_name='Test Student',
            **kwargs,
        )

    def create_parent(self, school=None, **kwargs):
        return Parent.objects.create(
            school=school or self.school_one,
            first_name='Test Parent',
            **kwargs,
        )

    def create_enrollment(self, student, **kwargs):
        return Enrollment.objects.create(
            student=student,
            academic_year=kwargs.pop('academic_year', self.academic_year),
            classroom=kwargs.pop('classroom', self.classroom),
            class_section=kwargs.pop('class_section', self.section),
            **kwargs,
        )

    def test_admission_number_is_unique_per_school(self):
        self.create_student()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                self.create_student()

        other_school_student = self.create_student(school=self.school_two)
        self.assertEqual(other_school_student.admission_number, 'ADM-001')

    def test_student_user_link_requires_student_role_and_same_school(self):
        wrong_role_user = User.objects.create_user(
            username='wrong_student_role',
            email='wrong-student-role@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.PARENT,
            school=self.school_one,
        )
        student = Student(
            school=self.school_one,
            admission_number='ROLE-001',
            first_name='Student',
            user=wrong_role_user,
        )
        with self.assertRaises(ValidationError):
            student.full_clean()

        student.user = self.other_school_student_user
        with self.assertRaises(ValidationError):
            student.full_clean()

    def test_parent_user_link_requires_parent_role_and_same_school(self):
        wrong_role_user = User.objects.create_user(
            username='wrong_parent_role',
            email='wrong-parent-role@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.STUDENT,
            school=self.school_one,
        )
        parent = Parent(
            school=self.school_one,
            first_name='Parent',
            user=wrong_role_user,
        )
        with self.assertRaises(ValidationError):
            parent.full_clean()

        parent.user = self.other_school_parent_user
        with self.assertRaises(ValidationError):
            parent.full_clean()

    def test_student_parent_rejects_different_schools(self):
        student = self.create_student()
        other_school_parent = self.create_parent(school=self.school_two)
        relationship = StudentParent(
            student=student,
            parent=other_school_parent,
            relationship_type=StudentParent.RelationshipChoices.GUARDIAN,
        )

        with self.assertRaises(ValidationError):
            relationship.full_clean()

    def test_student_parent_pair_is_unique_in_database(self):
        student = self.create_student()
        parent = self.create_parent()
        relationship_data = {
            'student': student,
            'parent': parent,
            'relationship_type': StudentParent.RelationshipChoices.MOTHER,
        }
        StudentParent.objects.create(**relationship_data)

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                StudentParent.objects.create(**relationship_data)

    def test_enrollment_rejects_academic_year_or_classroom_from_another_school(self):
        student = self.create_student()
        wrong_year = Enrollment(
            student=student,
            academic_year=self.other_school_academic_year,
            classroom=self.classroom,
            class_section=self.section,
        )
        with self.assertRaises(ValidationError):
            wrong_year.full_clean()

        wrong_classroom = Enrollment(
            student=student,
            academic_year=self.academic_year,
            classroom=self.other_school_classroom,
            class_section=self.section,
        )
        with self.assertRaises(ValidationError):
            wrong_classroom.full_clean()

    def test_enrollment_rejects_section_from_another_classroom(self):
        enrollment = Enrollment(
            student=self.create_student(),
            academic_year=self.academic_year,
            classroom=self.classroom,
            class_section=self.other_class_section,
        )

        with self.assertRaises(ValidationError):
            enrollment.full_clean()

    def test_enrollment_rejects_end_date_before_start_date(self):
        enrollment = Enrollment(
            student=self.create_student(),
            academic_year=self.academic_year,
            classroom=self.classroom,
            class_section=self.section,
            start_date='2026-06-01',
            end_date='2026-05-31',
        )

        with self.assertRaises(ValidationError) as error:
            enrollment.full_clean()
        self.assertIn('end_date', error.exception.message_dict)

    def test_multiple_historical_enrollments_are_allowed_for_same_year(self):
        student = self.create_student()
        transferred = self.create_enrollment(
            student,
            status=Enrollment.StatusChoices.TRANSFERRED,
        )
        completed = self.create_enrollment(
            student,
            status=Enrollment.StatusChoices.COMPLETED,
            classroom=self.other_classroom,
            class_section=self.other_class_section,
        )

        self.assertNotEqual(transferred.pk, completed.pk)
        self.assertEqual(
            Enrollment.objects.filter(student=student, academic_year=self.academic_year).count(),
            2,
        )

    def test_database_allows_only_one_active_enrollment_per_student_and_year(self):
        student = self.create_student()
        enrollment = self.create_enrollment(student)
        self.assertEqual(enrollment.active_enrollment_key, 1)

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                self.create_enrollment(student, classroom=self.other_classroom,
                                       class_section=self.other_class_section)

    def test_transferring_active_enrollment_allows_replacement_active_enrollment(self):
        student = self.create_student()
        previous_enrollment = self.create_enrollment(student)
        previous_enrollment.status = Enrollment.StatusChoices.TRANSFERRED
        previous_enrollment.save(update_fields=['status'])
        previous_enrollment.refresh_from_db()
        self.assertIsNone(previous_enrollment.active_enrollment_key)

        new_enrollment = self.create_enrollment(
            student,
            classroom=self.other_classroom,
            class_section=self.other_class_section,
        )
        self.assertEqual(new_enrollment.active_enrollment_key, 1)

    def test_different_students_can_share_the_same_class_placement(self):
        first_student = self.create_student(admission_number='ADM-101')
        second_student = self.create_student(admission_number='ADM-102')

        first_enrollment = self.create_enrollment(first_student)
        second_enrollment = self.create_enrollment(second_student)

        self.assertEqual(first_enrollment.classroom_id, second_enrollment.classroom_id)
        self.assertEqual(first_enrollment.class_section_id, second_enrollment.class_section_id)
        self.assertEqual(first_enrollment.academic_year_id, second_enrollment.academic_year_id)


class TimetableModelTests(TestCase):
    def setUp(self):
        self.school_one = SchoolProfile.objects.create(
            name='Timetable Test School One',
            address='Address One',
            phone='3131313131',
            email='timetable-one@example.com',
        )
        self.school_two = SchoolProfile.objects.create(
            name='Timetable Test School Two',
            address='Address Two',
            phone='3232323232',
            email='timetable-two@example.com',
        )
        self.teacher = self.create_user(
            'timetable_teacher',
            'timetable-teacher@example.com',
            self.school_one,
            RoleChoices.TEACHER,
        )
        self.second_teacher = self.create_user(
            'timetable_teacher_two',
            'timetable-teacher-two@example.com',
            self.school_one,
            RoleChoices.TEACHER,
        )
        self.other_school_teacher = self.create_user(
            'timetable_teacher_other_school',
            'timetable-teacher-other-school@example.com',
            self.school_two,
            RoleChoices.TEACHER,
        )
        self.non_teacher = self.create_user(
            'timetable_non_teacher',
            'timetable-non-teacher@example.com',
            self.school_one,
            RoleChoices.STUDENT,
        )
        self.inactive_teacher = self.create_user(
            'timetable_inactive_teacher',
            'timetable-inactive-teacher@example.com',
            self.school_one,
            RoleChoices.TEACHER,
            is_active=False,
        )
        self.academic_year = AcademicYear.objects.create(
            school=self.school_one,
            start_year=2026,
            end_year=2027,
        )
        self.other_school_academic_year = AcademicYear.objects.create(
            school=self.school_two,
            start_year=2026,
            end_year=2027,
        )
        self.classroom = ClassRoom.objects.create(school=self.school_one, class_number=1)
        self.second_classroom = ClassRoom.objects.create(school=self.school_one, class_number=2)
        self.other_school_classroom = ClassRoom.objects.create(
            school=self.school_two,
            class_number=1,
        )
        self.section = ClassSection.objects.create(classroom=self.classroom, name='A')
        self.second_section = ClassSection.objects.create(
            classroom=self.second_classroom,
            name='A',
        )
        self.other_school_section = ClassSection.objects.create(
            classroom=self.other_school_classroom,
            name='A',
        )
        self.subject = Subject.objects.create(
            school=self.school_one,
            code='MATH',
            name='Mathematics',
        )
        self.other_school_subject = Subject.objects.create(
            school=self.school_two,
            code='MATH',
            name='Mathematics',
        )
        self.period = PeriodTiming.objects.create(
            school=self.school_one,
            period_number=1,
            name='Period 1',
            start_time='09:00',
            end_time='09:45',
        )
        self.second_period = PeriodTiming.objects.create(
            school=self.school_one,
            period_number=2,
            name='Period 2',
            start_time='09:45',
            end_time='10:30',
        )
        self.break_period = PeriodTiming.objects.create(
            school=self.school_one,
            period_number=3,
            name='Break',
            start_time='10:30',
            end_time='10:45',
            is_instructional=False,
        )
        self.other_school_period = PeriodTiming.objects.create(
            school=self.school_two,
            period_number=1,
            name='Period 1',
            start_time='09:00',
            end_time='09:45',
        )

    def create_user(self, username, email, school, role, **kwargs):
        return User.objects.create_user(
            username=username,
            email=email,
            password='StrongTestPassword123!',
            school=school,
            role=role,
            **kwargs,
        )

    def create_entry(self, **overrides):
        values = {
            'academic_year': self.academic_year,
            'class_section': self.section,
            'subject': self.subject,
            'teacher': self.teacher,
            'day_of_week': TimetableEntry.DayChoices.MONDAY,
            'period': self.period,
        }
        values.update(overrides)
        return TimetableEntry.objects.create(**values)

    def test_subject_creation_normalizes_code_and_allows_same_code_in_another_school(self):
        subject = Subject.objects.create(
            school=self.school_one,
            code='  sci  ',
            name=' Science ',
        )

        self.assertEqual(subject.code, 'SCI')
        self.assertEqual(subject.name, 'Science')
        self.assertEqual(self.other_school_subject.code, 'MATH')

    def test_subject_code_is_unique_within_school_but_names_are_not(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Subject.objects.create(school=self.school_one, code='math', name='Math')

        same_name = Subject.objects.create(
            school=self.school_one,
            code='MATH-ALT',
            name=self.subject.name,
        )
        self.assertEqual(same_name.name, self.subject.name)

    def test_subject_rejects_blank_code_and_name(self):
        for values, field in (
            ({'code': '   ', 'name': 'Valid name'}, 'code'),
            ({'code': 'VALID', 'name': '   '}, 'name'),
        ):
            with self.subTest(field=field):
                with self.assertRaises(ValidationError) as error:
                    Subject.objects.create(school=self.school_one, **values)
                self.assertIn(field, error.exception.message_dict)

    def test_period_creation_checks_times_and_overlaps_but_allows_adjacent_slots(self):
        adjacent = PeriodTiming.objects.create(
            school=self.school_one,
            period_number=4,
            name='Period 4',
            start_time='10:45',
            end_time='11:00',
        )
        self.assertEqual(adjacent.start_time, self.break_period.end_time)

        with self.assertRaises(ValidationError):
            PeriodTiming.objects.create(
                school=self.school_one,
                period_number=5,
                name='Invalid',
                start_time='11:00',
                end_time='11:00',
            )
        with self.assertRaises(ValidationError):
            PeriodTiming.objects.create(
                school=self.school_one,
                period_number=5,
                name='Overlap',
                start_time='09:30',
                end_time='10:00',
            )

    def test_period_update_excludes_itself_and_ignores_inactive_overlaps(self):
        self.period.name = 'Updated Period 1'
        self.period.start_time = timezone.datetime.strptime('08:45', '%H:%M').time()
        self.period.end_time = timezone.datetime.strptime('09:30', '%H:%M').time()
        self.period.save()

        inactive_overlap = PeriodTiming.objects.create(
            school=self.school_one,
            period_number=5,
            name='Inactive overlap',
            start_time='10:45',
            end_time='11:30',
            active_status=False,
        )
        active_period = PeriodTiming.objects.create(
            school=self.school_one,
            period_number=6,
            name='After inactive overlap',
            start_time='10:45',
            end_time='11:30',
        )
        self.assertFalse(inactive_overlap.active_status)
        self.assertTrue(active_period.active_status)

    def test_period_interval_database_check_rejects_invalid_direct_update(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                PeriodTiming.objects.filter(pk=self.period.pk).update(end_time='08:00')

    def test_timetable_entry_accepts_monday_through_friday(self):
        entries = [
            self.create_entry(day_of_week=day)
            for day in range(5)
        ]

        self.assertEqual([entry.day_of_week for entry in entries], list(range(5)))

    def test_timetable_weekday_validation_and_database_check(self):
        with self.assertRaises(ValidationError):
            self.create_entry(day_of_week=5)

        entry = self.create_entry()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                TimetableEntry.objects.filter(pk=entry.pk).update(day_of_week=5)

    def test_timetable_entry_rejects_cross_school_relationships(self):
        bad_relationships = (
            {'academic_year': self.other_school_academic_year},
            {'class_section': self.other_school_section},
            {'subject': self.other_school_subject},
            {'teacher': self.other_school_teacher},
            {'period': self.other_school_period},
        )
        for values in bad_relationships:
            with self.subTest(values=values):
                with self.assertRaises(ValidationError):
                    self.create_entry(**values)

    def test_timetable_entry_requires_active_teacher_with_teacher_role(self):
        with self.assertRaises(ValidationError) as role_error:
            self.create_entry(teacher=self.non_teacher)
        self.assertIn('teacher', role_error.exception.message_dict)

        with self.assertRaises(ValidationError) as inactive_error:
            self.create_entry(teacher=self.inactive_teacher)
        self.assertIn('teacher', inactive_error.exception.message_dict)

    def test_timetable_entry_rejects_non_instructional_period(self):
        with self.assertRaises(ValidationError) as error:
            self.create_entry(period=self.break_period)
        self.assertIn('period', error.exception.message_dict)

    def test_timetable_entry_rejects_inactive_related_objects(self):
        inactive_year = AcademicYear.objects.create(
            school=self.school_one,
            start_year=2027,
            end_year=2028,
            active_status=False,
        )
        inactive_classroom = ClassRoom.objects.create(
            school=self.school_one,
            class_number=3,
            active_status=False,
        )
        inactive_section = ClassSection.objects.create(
            classroom=self.classroom,
            name='Inactive',
            active_status=False,
        )
        inactive_subject = Subject.objects.create(
            school=self.school_one,
            code='INACTIVE',
            name='Inactive Subject',
            active_status=False,
        )
        inactive_period = PeriodTiming.objects.create(
            school=self.school_one,
            period_number=7,
            name='Inactive Period',
            start_time='12:00',
            end_time='12:45',
            active_status=False,
        )
        cases = (
            {'academic_year': inactive_year},
            {'class_section': inactive_section},
            {'subject': inactive_subject},
            {'period': inactive_period},
        )
        for values in cases:
            with self.subTest(values=values):
                with self.assertRaises(ValidationError):
                    self.create_entry(**values)

        inactive_class_section = ClassSection.objects.create(
            classroom=inactive_classroom,
            name='A',
        )
        with self.assertRaises(ValidationError):
            self.create_entry(class_section=inactive_class_section)

    def test_timetable_entry_rejects_inactive_school(self):
        self.school_two.active_status = False
        self.school_two.save(update_fields=['active_status', 'updated_at'])
        with self.assertRaises(ValidationError):
            self.create_entry(
                academic_year=self.other_school_academic_year,
                class_section=self.other_school_section,
                subject=self.other_school_subject,
                teacher=self.other_school_teacher,
                period=self.other_school_period,
            )

    def test_database_prevents_duplicate_active_section_and_teacher_slots(self):
        self.create_entry()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                self.create_entry()

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                self.create_entry(class_section=self.second_section)

    def test_inactive_historical_entry_does_not_block_replacement(self):
        previous = self.create_entry()
        previous.active_status = False
        previous.save(update_fields=['active_status', 'updated_at'])

        replacement = self.create_entry()

        self.assertFalse(previous.active_status)
        self.assertTrue(replacement.active_status)
        self.assertNotEqual(previous.pk, replacement.pk)

    def test_teacher_and_section_reassignment_are_validated(self):
        entry = self.create_entry()
        entry.teacher = self.second_teacher
        entry.save()
        self.assertEqual(entry.teacher, self.second_teacher)

        entry.class_section = self.second_section
        entry.save()
        self.assertEqual(entry.class_section, self.second_section)

        entry.class_section = self.other_school_section
        with self.assertRaises(ValidationError):
            entry.save()

    def test_protect_relationships_reject_deletion_of_referenced_objects(self):
        entry = self.create_entry()
        protected_objects = (
            entry.academic_year,
            entry.class_section,
            entry.subject,
            entry.teacher,
            entry.period,
        )
        for protected_object in protected_objects:
            with self.subTest(model=type(protected_object).__name__):
                with self.assertRaises(ProtectedError):
                    protected_object.delete()


class ExaminationModelTests(TestCase):
    def setUp(self):
        self.school = SchoolProfile.objects.create(
            name='Examination School', address='Address', phone='1111222233',
            email='examination-school@example.com',
        )
        self.other_school = SchoolProfile.objects.create(
            name='Other Examination School', address='Address', phone='2222333344',
            email='other-examination-school@example.com',
        )
        self.year = AcademicYear.objects.create(school=self.school, start_year=2034, end_year=2035)
        self.other_year = AcademicYear.objects.create(
            school=self.other_school, start_year=2034, end_year=2035,
        )
        self.classroom = ClassRoom.objects.create(school=self.school, class_number=5)
        self.section = ClassSection.objects.create(classroom=self.classroom, name='A')
        self.other_classroom = ClassRoom.objects.create(school=self.other_school, class_number=5)
        self.other_section = ClassSection.objects.create(classroom=self.other_classroom, name='A')
        self.subject = Subject.objects.create(school=self.school, code='EXAM-MATH', name='Mathematics')
        self.other_subject = Subject.objects.create(
            school=self.other_school, code='EXAM-MATH', name='Mathematics',
        )
        self.teacher = User.objects.create_user(
            username='exam_model_teacher', email='exam-model-teacher@example.com',
            password='StrongTestPassword123!', school=self.school, role=RoleChoices.TEACHER,
        )

    def create_examination(self, **overrides):
        fields = {
            'school': self.school,
            'academic_year': self.year,
            'name': 'Term One',
            'exam_type': Examination.ExamTypeChoices.TERM,
            'start_date': '2034-09-01',
            'end_date': '2034-09-30',
        }
        fields.update(overrides)
        return Examination.objects.create(**fields)

    def create_schedule(self, examination=None, **overrides):
        fields = {
            'examination': examination or self.create_examination(),
            'class_section': self.section,
            'subject': self.subject,
            'marks_teacher': self.teacher,
            'paper_number': 1,
            'exam_date': '2034-09-10',
            'start_time': '09:00',
            'end_time': '10:00',
            'maximum_marks': '100.00',
            'pass_marks': '40.00',
        }
        fields.update(overrides)
        return ExaminationSchedule.objects.create(**fields)

    def create_scheme(self, **overrides):
        fields = {
            'school': self.school,
            'academic_year': self.year,
            'name': 'Standard Grades',
        }
        fields.update(overrides)
        return GradingScheme.objects.create(**fields)

    def create_complete_bands(self, scheme):
        return [
            GradeBand.objects.create(
                grading_scheme=scheme, grade='F', minimum_percentage='0',
                maximum_percentage='50', remark='Fail',
            ),
            GradeBand.objects.create(
                grading_scheme=scheme, grade='B', minimum_percentage='50',
                maximum_percentage='80', remark='Good',
            ),
            GradeBand.objects.create(
                grading_scheme=scheme, grade='A', minimum_percentage='80',
                maximum_percentage='100', remark='Excellent',
            ),
        ]

    def publish_exam_with_one_student(self, examination, scheme=None):
        examination.status = Examination.StatusChoices.SCHEDULED
        examination.save()
        scheme = scheme or self.create_scheme(name=f'{examination.name} Grades')
        if not scheme.grade_bands.exists():
            self.create_complete_bands(scheme)
        examination.grading_scheme = scheme
        examination.save()
        schedule = self.create_schedule(examination)
        student = Student.objects.create(
            school=self.school,
            admission_number=f'PUB-{examination.pk}',
            first_name='Publication',
        )
        enrollment = Enrollment.objects.create(
            student=student, academic_year=self.year, classroom=self.classroom,
            class_section=self.section, start_date='2034-06-01',
        )
        StudentMark.objects.create(
            schedule=schedule, student=student, enrollment=enrollment,
            marks_obtained='75.00',
        )
        result = publish_examination(examination.pk)
        examination.refresh_from_db()
        return result

    def test_valid_examination_creation_and_cross_school_year_rejection(self):
        examination = self.create_examination()
        self.assertEqual(examination.school_id, self.school.pk)
        self.assertEqual(examination.status, Examination.StatusChoices.DRAFT)
        with self.assertRaises(ValidationError):
            self.create_examination(name='Wrong School Year', academic_year=self.other_year)

    def test_examination_date_order_and_duplicate_name_are_rejected(self):
        with self.assertRaises(ValidationError):
            self.create_examination(name='Invalid Date', start_date='2034-10-01', end_date='2034-09-01')
        self.create_examination()
        with self.assertRaises(ValidationError):
            self.create_examination()

    def test_examination_unique_database_constraint(self):
        self.create_examination()
        duplicate = Examination(
            school=self.school,
            academic_year=self.year,
            name='Term One',
            exam_type=Examination.ExamTypeChoices.TERM,
            start_date='2034-09-01',
            end_date='2034-09-30',
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Examination.objects.bulk_create([duplicate])

    def test_published_examination_cannot_be_edited_deactivated_or_deleted(self):
        scheme = self.create_scheme()
        self.create_complete_bands(scheme)
        examination = self.create_examination()
        self.publish_exam_with_one_student(examination, scheme)
        examination.name = 'Changed after publication'
        with self.assertRaises(ValidationError):
            examination.save()
        examination.refresh_from_db()
        examination.active_status = False
        with self.assertRaises(ValidationError):
            examination.save()
        with self.assertRaises(ValidationError):
            examination.delete()

    def test_grading_scheme_validation_and_unique_name(self):
        scheme = self.create_scheme()
        self.assertEqual(scheme.academic_year_id, self.year.pk)
        with self.assertRaises(ValidationError):
            self.create_scheme(name='Cross School', academic_year=self.other_year)
        with self.assertRaises(ValidationError):
            self.create_scheme()

    def test_grading_scheme_unique_constraint_is_in_database(self):
        self.create_scheme()
        duplicate = GradingScheme(
            school=self.school,
            academic_year=self.year,
            name='Standard Grades',
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                GradingScheme.objects.bulk_create([duplicate])

    def test_examination_scheme_must_match_school_and_year_and_be_active(self):
        other_year_scheme = self.create_scheme(
            name='Other School Scheme', school=self.other_school, academic_year=self.other_year,
        )
        inactive_scheme = self.create_scheme(name='Inactive Scheme', active_status=False)
        with self.assertRaises(ValidationError) as raised:
            self.create_examination(name='Wrong Scheme School', grading_scheme=other_year_scheme)
        self.assertIn('grading_scheme', raised.exception.message_dict)
        with self.assertRaises(ValidationError) as raised:
            self.create_examination(name='Inactive Scheme Exam', grading_scheme=inactive_scheme)
        self.assertIn('grading_scheme', raised.exception.message_dict)
        with self.assertRaises(ValidationError) as raised:
            self.create_examination(
                name='Published Without Scheme', status=Examination.StatusChoices.PUBLISHED,
                published_at=timezone.now(),
            )
        self.assertIn('grading_scheme', raised.exception.message_dict)

    def test_grade_band_validity_uniqueness_overlap_and_adjacent_boundaries(self):
        scheme = self.create_scheme()
        low = GradeBand.objects.create(
            grading_scheme=scheme, grade='f', minimum_percentage='0', maximum_percentage='50',
        )
        high = GradeBand.objects.create(
            grading_scheme=scheme, grade='a', minimum_percentage='50', maximum_percentage='100',
        )
        self.assertEqual(low.grade, 'F')
        self.assertEqual(scheme.get_band_for_percentage('50').pk, high.pk)
        self.assertEqual(scheme.get_band_for_percentage('100').pk, high.pk)
        self.assertEqual(scheme.get_band_for_percentage('0').pk, low.pk)

        for label, minimum, maximum, expected_field in (
            ('NEG', '-1', '20', 'minimum_percentage'),
            ('OVER', '90', '101', 'maximum_percentage'),
            ('REVERSED', '70', '60', 'maximum_percentage'),
        ):
            with self.subTest(grade=label):
                with self.assertRaises(ValidationError) as raised:
                    GradeBand.objects.create(
                        grading_scheme=scheme, grade=label,
                        minimum_percentage=minimum, maximum_percentage=maximum,
                    )
                self.assertIn(expected_field, raised.exception.message_dict)

        with self.assertRaises(ValidationError):
            GradeBand.objects.create(
                grading_scheme=scheme, grade='F',
                minimum_percentage='10', maximum_percentage='20',
            )
        with self.assertRaises(ValidationError):
            GradeBand.objects.create(
                grading_scheme=scheme, grade='C',
                minimum_percentage='40', maximum_percentage='60',
            )

    def test_grade_band_unique_and_percentage_constraints_are_in_database(self):
        scheme = self.create_scheme()
        GradeBand.objects.create(
            grading_scheme=scheme, grade='A', minimum_percentage='80', maximum_percentage='100',
        )
        duplicate_label = GradeBand(
            grading_scheme=scheme, grade='A', minimum_percentage='0', maximum_percentage='50',
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                GradeBand.objects.bulk_create([duplicate_label])
        invalid_range = GradeBand(
            grading_scheme=scheme, grade='INVALID',
            minimum_percentage='80', maximum_percentage='101',
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                GradeBand.objects.bulk_create([invalid_range])

    def test_grade_coverage_requires_zero_to_one_hundred_without_gaps(self):
        lower_gap = self.create_scheme(name='Lower Gap')
        GradeBand.objects.create(
            grading_scheme=lower_gap, grade='A', minimum_percentage='1', maximum_percentage='100',
        )
        with self.assertRaises(ValidationError):
            lower_gap.validate_complete_coverage()

        upper_gap = self.create_scheme(name='Upper Gap')
        GradeBand.objects.create(
            grading_scheme=upper_gap, grade='F', minimum_percentage='0', maximum_percentage='99',
        )
        with self.assertRaises(ValidationError):
            upper_gap.validate_complete_coverage()

        internal_gap = self.create_scheme(name='Internal Gap')
        GradeBand.objects.create(
            grading_scheme=internal_gap, grade='F', minimum_percentage='0', maximum_percentage='49',
        )
        GradeBand.objects.create(
            grading_scheme=internal_gap, grade='A', minimum_percentage='50', maximum_percentage='100',
        )
        with self.assertRaises(ValidationError):
            internal_gap.validate_complete_coverage()

        complete = self.create_scheme(name='Complete Scheme')
        self.create_complete_bands(complete)
        self.assertTrue(complete.validate_complete_coverage())

    def test_published_examination_freezes_scheme_and_grade_bands(self):
        scheme = self.create_scheme()
        bands = self.create_complete_bands(scheme)
        examination = self.create_examination()
        self.publish_exam_with_one_student(examination, scheme)

        scheme.name = 'Changed Scheme'
        with self.assertRaises(ValidationError):
            scheme.save()
        bands[0].maximum_percentage = Decimal('45')
        with self.assertRaises(ValidationError):
            bands[0].save()
        with self.assertRaises(ValidationError):
            GradeBand.objects.create(
                grading_scheme=scheme, grade='X',
                minimum_percentage='0', maximum_percentage='1',
            )

        other_scheme = self.create_scheme(name='Other Scheme')
        bands[1].grading_scheme = other_scheme
        with self.assertRaises(ValidationError):
            bands[1].save()

        replacement = self.create_scheme(name='Replacement Scheme')
        examination.grading_scheme = replacement
        with self.assertRaises(ValidationError):
            examination.save()

    def test_valid_schedule_and_cross_school_relationships(self):
        examination = self.create_examination()
        schedule = self.create_schedule(examination)
        self.assertEqual(schedule.maximum_marks, Decimal('100.00'))
        for overrides, field in (
            ({'class_section': self.other_section}, 'class_section'),
            ({'subject': self.other_subject}, 'subject'),
        ):
            with self.subTest(field=field):
                with self.assertRaises(ValidationError) as raised:
                    self.create_schedule(examination, paper_number=2, **overrides)
                self.assertIn(field, raised.exception.message_dict)

    def test_schedule_rejects_invalid_teacher_and_inactive_related_objects(self):
        examination = self.create_examination()
        non_teacher = User.objects.create_user(
            username='exam_model_student', email='exam-model-student@example.com',
            password='StrongTestPassword123!', school=self.school, role=RoleChoices.STUDENT,
        )
        inactive_teacher = User.objects.create_user(
            username='exam_model_inactive_teacher', email='exam-model-inactive@example.com',
            password='StrongTestPassword123!', school=self.school,
            role=RoleChoices.TEACHER, is_active=False,
        )
        other_teacher = User.objects.create_user(
            username='exam_model_other_teacher', email='exam-model-other@example.com',
            password='StrongTestPassword123!', school=self.other_school,
            role=RoleChoices.TEACHER,
        )
        for teacher in (non_teacher, inactive_teacher, other_teacher):
            with self.subTest(teacher=teacher.username):
                with self.assertRaises(ValidationError):
                    self.create_schedule(examination, marks_teacher=teacher)

        inactive_section = ClassSection.objects.create(
            classroom=self.classroom, name='I', active_status=False,
        )
        inactive_subject = Subject.objects.create(
            school=self.school, code='INACTIVE-EXAM', name='Inactive', active_status=False,
        )
        with self.assertRaises(ValidationError):
            self.create_schedule(examination, class_section=inactive_section)
        with self.assertRaises(ValidationError):
            self.create_schedule(examination, subject=inactive_subject)
        inactive_exam = self.create_examination(name='Inactive Exam', active_status=False)
        with self.assertRaises(ValidationError):
            self.create_schedule(inactive_exam)
        published_scheme = self.create_scheme(name='Published Exam Grading')
        self.create_complete_bands(published_scheme)
        published = self.create_examination(name='Published Exam')
        self.publish_exam_with_one_student(published, published_scheme)
        with self.assertRaises(ValidationError):
            self.create_schedule(published)

    def test_schedule_date_marks_times_and_duplicate_constraints(self):
        examination = self.create_examination()
        invalid_cases = (
            ({'exam_date': '2034-10-01'}, 'exam_date'),
            ({'maximum_marks': '0'}, 'maximum_marks'),
            ({'maximum_marks': '-1'}, 'maximum_marks'),
            ({'pass_marks': '-1'}, 'pass_marks'),
            ({'pass_marks': '101'}, 'pass_marks'),
            ({'start_time': '10:00', 'end_time': '10:00'}, 'end_time'),
            ({'start_time': '11:00', 'end_time': '10:00'}, 'end_time'),
        )
        for overrides, field in invalid_cases:
            with self.subTest(overrides=overrides):
                with self.assertRaises(ValidationError) as raised:
                    self.create_schedule(examination, paper_number=2, **overrides)
                self.assertIn(field, raised.exception.message_dict)

        schedule = self.create_schedule(examination)
        with self.assertRaises(ValidationError):
            self.create_schedule(examination)
        duplicate = ExaminationSchedule(
            examination=examination,
            class_section=self.section,
            subject=self.subject,
            marks_teacher=self.teacher,
            paper_number=1,
            exam_date='2034-09-10',
            start_time='09:00',
            end_time='10:00',
            maximum_marks='100.00',
            pass_marks='40.00',
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ExaminationSchedule.objects.bulk_create([duplicate])
        self.assertEqual(ExaminationSchedule.objects.get(pk=schedule.pk).paper_number, 1)


class StudentMarkModelTests(TestCase):
    def setUp(self):
        self.school = SchoolProfile.objects.create(
            name='Marks School', address='Address', phone='3434343434',
            email='marks-school@example.com',
        )
        self.other_school = SchoolProfile.objects.create(
            name='Other Marks School', address='Address', phone='3535353535',
            email='other-marks-school@example.com',
        )
        self.year = AcademicYear.objects.create(school=self.school, start_year=2036, end_year=2037)
        self.other_year = AcademicYear.objects.create(
            school=self.other_school, start_year=2036, end_year=2037,
        )
        self.classroom = ClassRoom.objects.create(school=self.school, class_number=6)
        self.section = ClassSection.objects.create(classroom=self.classroom, name='A')
        self.other_classroom = ClassRoom.objects.create(school=self.other_school, class_number=6)
        self.other_section = ClassSection.objects.create(classroom=self.other_classroom, name='A')
        self.subject = Subject.objects.create(school=self.school, code='MARKS-MATH', name='Mathematics')
        self.teacher = User.objects.create_user(
            username='marks_teacher', email='marks-teacher@example.com',
            password='StrongTestPassword123!', school=self.school, role=RoleChoices.TEACHER,
        )
        self.student = Student.objects.create(
            school=self.school, admission_number='MARK-001', first_name='Asha', last_name='Student',
        )
        self.other_student = Student.objects.create(
            school=self.other_school, admission_number='MARK-001', first_name='Other', last_name='Student',
        )
        self.enrollment = Enrollment.objects.create(
            student=self.student, academic_year=self.year, classroom=self.classroom,
            class_section=self.section, start_date='2036-06-01',
        )
        self.examination = Examination.objects.create(
            school=self.school, academic_year=self.year, name='Marks Term One',
            exam_type=Examination.ExamTypeChoices.TERM, start_date='2036-09-01',
            end_date='2036-09-30', status=Examination.StatusChoices.SCHEDULED,
        )
        self.schedule = ExaminationSchedule.objects.create(
            examination=self.examination, class_section=self.section, subject=self.subject,
            marks_teacher=self.teacher, paper_number=1, exam_date='2036-09-10',
            start_time='09:00', end_time='10:00', maximum_marks='100.00', pass_marks='40.00',
        )

    def create_mark(self, **overrides):
        values = {
            'schedule': self.schedule,
            'student': self.student,
            'enrollment': self.enrollment,
            'marks_obtained': '75.00',
        }
        values.update(overrides)
        return StudentMark.objects.create(**values)

    def create_published_exam(self):
        scheme = GradingScheme.objects.create(
            school=self.school, academic_year=self.year, name='Marks Grading',
        )
        GradeBand.objects.create(
            grading_scheme=scheme, grade='F', minimum_percentage='0', maximum_percentage='50',
        )
        GradeBand.objects.create(
            grading_scheme=scheme, grade='A', minimum_percentage='50', maximum_percentage='100',
        )
        self.examination.grading_scheme = scheme
        self.examination.save()
        publish_examination(self.examination.pk)
        self.examination.refresh_from_db()

    def test_valid_mark_creation_and_initial_entry_has_no_audit(self):
        mark = self.create_mark(entered_by=self.teacher)
        self.assertEqual(mark.marks_obtained, Decimal('75.00'))
        self.assertEqual(mark.entered_by_id, self.teacher.pk)
        self.assertEqual(MarkAudit.objects.filter(mark=mark).count(), 0)

    def test_ordinary_save_cannot_change_marks(self):
        mark = self.create_mark()
        mark.marks_obtained = Decimal('80.00')

        with self.assertRaises(ValidationError):
            mark.save()

        mark.refresh_from_db()
        self.assertEqual(mark.marks_obtained, Decimal('75.00'))
        self.assertFalse(MarkAudit.objects.filter(mark=mark).exists())

    def test_ordinary_save_cannot_change_absence_status(self):
        mark = self.create_mark(marks_obtained='0.00', is_absent=True)
        mark.is_absent = False

        with self.assertRaises(ValidationError):
            mark.save()

        mark.refresh_from_db()
        self.assertEqual(mark.marks_obtained, Decimal('0.00'))
        self.assertTrue(mark.is_absent)
        self.assertFalse(MarkAudit.objects.filter(mark=mark).exists())

    def test_correction_service_updates_unpublished_mark_and_creates_audit(self):
        mark = self.create_mark(entered_by=self.teacher)

        updated, audit = correct_student_mark(
            mark.pk, marks_obtained=Decimal('80.00'), is_absent=None,
            reason='Verified mark correction', changed_by=self.teacher,
        )

        updated.refresh_from_db()
        self.assertEqual(updated.marks_obtained, Decimal('80.00'))
        self.assertEqual((audit.old_marks, audit.new_marks), (Decimal('75.00'), Decimal('80.00')))
        self.assertEqual(audit.reason, 'Verified mark correction')
        self.assertEqual(MarkAudit.objects.filter(mark=mark).count(), 1)

    def test_cross_school_student_and_enrollment_mismatches_are_rejected(self):
        with self.assertRaises(ValidationError) as raised:
            self.create_mark(student=self.other_student)
        self.assertTrue({'student', 'enrollment'} & set(raised.exception.message_dict))

        other_enrollment = Enrollment.objects.create(
            student=self.other_student, academic_year=self.other_year,
            classroom=self.other_classroom, class_section=self.other_section,
            start_date='2036-06-01',
        )
        with self.assertRaises(ValidationError):
            self.create_mark(enrollment=other_enrollment)

        another_student = Student.objects.create(
            school=self.school, admission_number='MARK-002', first_name='Another',
        )
        another_enrollment = Enrollment.objects.create(
            student=another_student, academic_year=self.year, classroom=self.classroom,
            class_section=self.section, start_date='2036-06-01',
        )
        with self.assertRaises(ValidationError) as raised:
            self.create_mark(enrollment=another_enrollment)
        self.assertIn('enrollment', raised.exception.message_dict)

    def test_academic_year_and_scheduled_placement_must_match(self):
        second_year = AcademicYear.objects.create(
            school=self.school, start_year=2037, end_year=2038,
        )
        other_year_enrollment = Enrollment.objects.create(
            student=self.student, academic_year=second_year, classroom=self.classroom,
            class_section=self.section, start_date='2037-06-01', status=Enrollment.StatusChoices.TRANSFERRED,
        )
        with self.assertRaises(ValidationError) as raised:
            self.create_mark(enrollment=other_year_enrollment)
        self.assertIn('enrollment', raised.exception.message_dict)

        self.enrollment.status = Enrollment.StatusChoices.TRANSFERRED
        self.enrollment.save(update_fields=['status'])
        second_section = ClassSection.objects.create(classroom=self.classroom, name='B')
        other_placement = Enrollment.objects.create(
            student=self.student, academic_year=self.year, classroom=self.classroom,
            class_section=second_section, start_date='2036-06-01',
        )
        with self.assertRaises(ValidationError) as raised:
            self.create_mark(enrollment=other_placement)
        self.assertIn('enrollment', raised.exception.message_dict)

    def test_inactive_enrollment_is_rejected_for_new_marks_but_history_is_preserved(self):
        mark = self.create_mark()
        self.enrollment.status = Enrollment.StatusChoices.TRANSFERRED
        self.enrollment.active_status = False
        self.enrollment.save(update_fields=['status', 'active_status'])
        self.assertEqual(StudentMark.objects.get(pk=mark.pk).enrollment_id, self.enrollment.pk)

        second_student = Student.objects.create(
            school=self.school, admission_number='MARK-003', first_name='New',
        )
        inactive_enrollment = Enrollment.objects.create(
            student=second_student, academic_year=self.year, classroom=self.classroom,
            class_section=self.section, start_date='2036-06-01',
            status=Enrollment.StatusChoices.WITHDRAWN,
        )
        with self.assertRaises(ValidationError) as raised:
            self.create_mark(student=second_student, enrollment=inactive_enrollment)
        self.assertIn('enrollment', raised.exception.message_dict)

    def test_marks_must_be_nonnegative_within_maximum_and_absent_means_zero(self):
        for amount, absent in (('-0.01', False), ('100.01', False), ('10', True)):
            with self.subTest(amount=amount, absent=absent):
                with self.assertRaises(ValidationError):
                    self.create_mark(marks_obtained=amount, is_absent=absent)
        absent_mark = self.create_mark(marks_obtained='0', is_absent=True)
        self.assertTrue(absent_mark.is_absent)

    def test_duplicate_schedule_student_mark_is_rejected_by_database(self):
        self.create_mark()
        duplicate = StudentMark(
            schedule=self.schedule, student=self.student, enrollment=self.enrollment,
            marks_obtained='80.00',
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                StudentMark.objects.bulk_create([duplicate])

    def test_database_mark_constraints_reject_negative_and_nonzero_absence(self):
        for amount, absent in (('-1.00', False), ('1.00', True)):
            invalid = StudentMark(
                schedule=self.schedule, student=self.student, enrollment=self.enrollment,
                marks_obtained=amount, is_absent=absent,
            )
            with self.subTest(amount=amount, absent=absent):
                with self.assertRaises(IntegrityError):
                    with transaction.atomic():
                        StudentMark.objects.bulk_create([invalid])

    def test_published_examination_marks_cannot_be_updated_or_deleted(self):
        mark = self.create_mark()
        self.create_published_exam()
        mark.marks_obtained = Decimal('80.00')
        with self.assertRaises(ValidationError):
            mark.save()
        mark.refresh_from_db()
        with self.assertRaises(ValidationError):
            mark.delete()

    def test_schedule_maximum_marks_cannot_change_after_marks_exist(self):
        self.create_mark()
        self.schedule.maximum_marks = Decimal('90.00')
        with self.assertRaises(ValidationError) as raised:
            self.schedule.save()
        self.assertIn('maximum_marks', raised.exception.message_dict)

    def test_mark_relations_cannot_be_reassigned_after_creation(self):
        mark = self.create_mark()
        mark.enrollment = Enrollment.objects.create(
            student=self.student, academic_year=self.year, classroom=self.classroom,
            class_section=self.section, start_date='2036-06-02',
            status=Enrollment.StatusChoices.TRANSFERRED,
        )
        with self.assertRaises(ValidationError):
            mark.save()

    def test_mark_audit_creation_immutability_and_reason_validation(self):
        mark = self.create_mark()
        audit = MarkAudit.objects.create(
            mark=mark, old_marks='75.00', new_marks='80.00',
            old_is_absent=False, new_is_absent=False,
            changed_by=self.teacher, reason='Corrected after paper review.',
        )
        self.assertEqual(audit.reason, 'Corrected after paper review.')
        audit.new_marks = Decimal('81.00')
        with self.assertRaises(ValidationError):
            audit.save()
        with self.assertRaises(ValidationError):
            audit.delete()
        with self.assertRaises(ValidationError) as raised:
            MarkAudit.objects.create(
                mark=mark, old_marks='75.00', new_marks='80.00', reason='   ',
            )
        self.assertIn('reason', raised.exception.message_dict)


class ExaminationPublicationServiceTests(TestCase):
    def setUp(self):
        self.school = SchoolProfile.objects.create(
            name='Results School', address='Address', phone='4444444444',
            email='results-school@example.com',
        )
        self.other_school = SchoolProfile.objects.create(
            name='Other Results School', address='Address', phone='4545454545',
            email='other-results-school@example.com',
        )
        self.year = AcademicYear.objects.create(school=self.school, start_year=2038, end_year=2039)
        self.other_year = AcademicYear.objects.create(
            school=self.other_school, start_year=2038, end_year=2039,
        )
        self.classroom = ClassRoom.objects.create(school=self.school, class_number=7)
        self.section = ClassSection.objects.create(classroom=self.classroom, name='A')
        self.other_section = ClassSection.objects.create(classroom=self.classroom, name='B')
        self.subject = Subject.objects.create(school=self.school, code='RESULT-MATH', name='Mathematics')
        self.second_subject = Subject.objects.create(
            school=self.school, code='RESULT-ENG', name='English',
        )
        self.teacher = User.objects.create_user(
            username='results_teacher', email='results-teacher@example.com',
            password='StrongTestPassword123!', school=self.school, role=RoleChoices.TEACHER,
        )
        self.examination = Examination.objects.create(
            school=self.school, academic_year=self.year, name='Results Term',
            exam_type=Examination.ExamTypeChoices.TERM, start_date='2038-09-01',
            end_date='2038-09-30', status=Examination.StatusChoices.SCHEDULED,
        )
        self.scheme = GradingScheme.objects.create(
            school=self.school, academic_year=self.year, name='Results Grades',
        )
        GradeBand.objects.create(
            grading_scheme=self.scheme, grade='F', minimum_percentage='0',
            maximum_percentage='50', remark='Fail',
        )
        GradeBand.objects.create(
            grading_scheme=self.scheme, grade='A', minimum_percentage='50',
            maximum_percentage='100', remark='Pass',
        )
        self.examination.grading_scheme = self.scheme
        self.examination.save()

    def create_schedule(self, subject=None, section=None, maximum='100', passing='40', paper=1):
        return ExaminationSchedule.objects.create(
            examination=self.examination,
            class_section=section or self.section,
            subject=subject or self.subject,
            marks_teacher=self.teacher,
            paper_number=paper,
            exam_date='2038-09-10',
            start_time='09:00',
            end_time='10:00',
            maximum_marks=maximum,
            pass_marks=passing,
        )

    def create_student(self, admission_number, section=None):
        student = Student.objects.create(
            school=self.school, admission_number=admission_number,
            first_name=f'Student {admission_number}',
        )
        enrollment = Enrollment.objects.create(
            student=student, academic_year=self.year, classroom=self.classroom,
            class_section=section or self.section, start_date='2038-06-01',
        )
        return student, enrollment

    def create_mark(self, schedule, student, enrollment, marks, is_absent=False):
        return StudentMark.objects.create(
            schedule=schedule, student=student, enrollment=enrollment,
            marks_obtained=marks, is_absent=is_absent,
        )

    def test_calculation_sums_marks_maximum_and_uses_grade_boundary(self):
        math = self.create_schedule(maximum='60', passing='30', paper=1)
        english = self.create_schedule(
            subject=self.second_subject, maximum='40', passing='20', paper=1,
        )
        student, enrollment = self.create_student('RES-001')
        self.create_mark(math, student, enrollment, '30')
        self.create_mark(english, student, enrollment, '20')

        calculation = calculate_examination_results(self.examination.pk)
        self.assertEqual(len(calculation), 1)
        result = calculation[0]
        self.assertEqual(result.total_marks, Decimal('50.00'))
        self.assertEqual(result.maximum_marks, Decimal('100.00'))
        self.assertEqual(result.percentage, Decimal('50.00'))
        self.assertEqual(result.grade, 'A')
        self.assertEqual(result.outcome, ExamResult.OutcomeChoices.PASS)
        self.assertFalse(ExamResult.objects.filter(examination=self.examination).exists())

    def test_active_academic_year_allows_examination_publication(self):
        schedule = self.create_schedule()
        student, enrollment = self.create_student('RES-ACTIVE-YEAR')
        self.create_mark(schedule, student, enrollment, '80')

        results = publish_examination(self.examination.pk)

        self.examination.refresh_from_db()
        self.assertEqual(self.examination.status, Examination.StatusChoices.PUBLISHED)
        self.assertIsNotNone(self.examination.published_at)
        self.assertEqual(len(results), 1)
        self.assertEqual(ExamResult.objects.filter(examination=self.examination).count(), 1)

    def test_inactive_academic_year_rejects_publication_without_side_effects(self):
        schedule = self.create_schedule()
        student, enrollment = self.create_student('RES-INACTIVE-YEAR')
        self.create_mark(schedule, student, enrollment, '80')
        self.year.active_status = False
        self.year.save(update_fields=['active_status'])

        with self.assertRaises(ExaminationPublicationError):
            publish_examination(self.examination.pk)

        self.examination.refresh_from_db()
        self.assertEqual(self.examination.status, Examination.StatusChoices.SCHEDULED)
        self.assertIsNone(self.examination.published_at)
        self.assertFalse(ExamResult.objects.filter(examination=self.examination).exists())

    def test_percentage_rounding_uses_decimal_half_up_before_grade_lookup(self):
        self.scheme.grade_bands.all().delete()
        GradeBand.objects.create(
            grading_scheme=self.scheme, grade='F', minimum_percentage='0', maximum_percentage='16.66',
        )
        GradeBand.objects.create(
            grading_scheme=self.scheme, grade='B', minimum_percentage='16.66', maximum_percentage='100',
        )
        schedule = self.create_schedule(maximum='6', passing='1')
        student, enrollment = self.create_student('RES-ROUND')
        self.create_mark(schedule, student, enrollment, '1')

        result = calculate_examination_results(self.examination.pk)[0]
        self.assertEqual(result.percentage, Decimal('16.67'))
        self.assertEqual(result.grade, 'B')

    def test_fail_if_any_required_subject_is_below_pass_marks_and_absence_counts_zero(self):
        math = self.create_schedule(maximum='60', passing='30')
        english = self.create_schedule(
            subject=self.second_subject, maximum='40', passing='20',
        )
        student, enrollment = self.create_student('RES-FAIL')
        self.create_mark(math, student, enrollment, '60')
        self.create_mark(english, student, enrollment, '0', is_absent=True)

        published_results = publish_examination(self.examination.pk)
        self.assertEqual(published_results[0].total_marks, Decimal('60.00'))
        self.assertEqual(published_results[0].outcome, ExamResult.OutcomeChoices.FAIL)
        self.assertEqual(self.examination.__class__.objects.get(pk=self.examination.pk).status,
                         Examination.StatusChoices.PUBLISHED)

    def test_absent_student_fails_schedule_with_zero_pass_marks_on_publication(self):
        schedule = self.create_schedule(passing='0')
        student, enrollment = self.create_student('RES-ABSENT-ZERO-PASS')
        self.create_mark(schedule, student, enrollment, '0', is_absent=True)

        result = publish_examination(self.examination.pk)[0]

        self.assertEqual(result.outcome, ExamResult.OutcomeChoices.FAIL)

    def test_present_student_with_zero_marks_passes_zero_pass_mark(self):
        schedule = self.create_schedule(passing='0')
        student, enrollment = self.create_student('RES-PRESENT-ZERO-PASS')
        self.create_mark(schedule, student, enrollment, '0', is_absent=False)

        result = publish_examination(self.examination.pk)[0]

        self.assertEqual(result.outcome, ExamResult.OutcomeChoices.PASS)

    def test_absence_still_fails_after_published_result_correction_recalculation(self):
        zero_pass_schedule = self.create_schedule(passing='0')
        other_schedule = self.create_schedule(
            subject=self.second_subject, maximum='100', passing='40',
        )
        student, enrollment = self.create_student('RES-ABSENT-CORRECTION')
        absent_mark = self.create_mark(
            zero_pass_schedule, student, enrollment, '0', is_absent=True,
        )
        other_mark = self.create_mark(other_schedule, student, enrollment, '50')
        result = publish_examination(self.examination.pk)[0]
        self.assertEqual(result.outcome, ExamResult.OutcomeChoices.FAIL)
        admin = User.objects.create_user(
            username='results_correction_admin', email='results-correction-admin@example.com',
            password='StrongTestPassword123!', school=self.school,
            role=RoleChoices.SCHOOL_ADMIN,
        )

        correct_student_mark(
            other_mark.pk, marks_obtained=Decimal('51'), is_absent=None,
            reason='Verified mark correction', changed_by=admin,
        )

        result.refresh_from_db()
        absent_mark.refresh_from_db()
        self.assertTrue(absent_mark.is_absent)
        self.assertEqual(result.outcome, ExamResult.OutcomeChoices.FAIL)

    def test_missing_marks_block_publication_without_partial_results(self):
        math = self.create_schedule(maximum='60', passing='30')
        english = self.create_schedule(subject=self.second_subject, maximum='40', passing='20')
        student, enrollment = self.create_student('RES-MISSING')
        self.create_mark(math, student, enrollment, '50')

        with self.assertRaises(ExaminationPublicationError):
            publish_examination(self.examination.pk)
        self.assertFalse(ExamResult.objects.filter(examination=self.examination).exists())
        self.examination.refresh_from_db()
        self.assertEqual(self.examination.status, Examination.StatusChoices.SCHEDULED)

    def test_empty_exam_and_incomplete_grading_scheme_cannot_be_published(self):
        with self.assertRaises(ExaminationPublicationError):
            publish_examination(self.examination.pk)

        self.create_schedule()
        student, enrollment = self.create_student('RES-NOGRADE')
        self.create_mark(ExaminationSchedule.objects.get(examination=self.examination), student, enrollment, '50')
        self.scheme.grade_bands.all().delete()
        with self.assertRaises(ExaminationPublicationError):
            publish_examination(self.examination.pk)
        self.assertFalse(ExamResult.objects.filter(examination=self.examination).exists())

    def test_ineligible_students_in_unscheduled_sections_are_not_included(self):
        schedule = self.create_schedule()
        eligible, eligible_enrollment = self.create_student('RES-ELIGIBLE')
        self.create_mark(schedule, eligible, eligible_enrollment, '90')
        self.create_student('RES-UNSCHEDULED', section=self.other_section)

        results = publish_examination(self.examination.pk)
        self.assertEqual([result.student_id for result in results], [eligible.pk])

    def test_every_scheduled_section_must_have_an_eligible_student(self):
        self.create_schedule()
        self.create_schedule(section=self.other_section, subject=self.second_subject)
        student, enrollment = self.create_student('RES-ONLY-A')
        self.create_mark(
            ExaminationSchedule.objects.get(class_section=self.section), student, enrollment, '80',
        )
        with self.assertRaises(ExaminationPublicationError):
            publish_examination(self.examination.pk)

    def test_exam_result_rejects_cross_school_and_mismatched_enrollment(self):
        schedule = self.create_schedule()
        student, enrollment = self.create_student('RES-STRUCT')
        self.create_mark(schedule, student, enrollment, '50')
        other_student, other_enrollment = self.create_student('RES-STRUCT-2')
        now = timezone.now()
        with self.assertRaises(ValidationError):
            ExamResult.objects.create(
                examination=self.examination, student=student, enrollment=other_enrollment,
                total_marks='50', maximum_marks='100', percentage='50', grade='A',
                outcome=ExamResult.OutcomeChoices.PASS, calculated_at=now, published_at=now,
            )

        foreign_student = Student.objects.create(
            school=self.other_school, admission_number='RES-FOREIGN', first_name='Foreign',
        )
        foreign_class = ClassRoom.objects.create(school=self.other_school, class_number=7)
        foreign_section = ClassSection.objects.create(classroom=foreign_class, name='A')
        foreign_enrollment = Enrollment.objects.create(
            student=foreign_student, academic_year=self.other_year, classroom=foreign_class,
            class_section=foreign_section, start_date='2038-06-01',
        )
        with self.assertRaises(ValidationError):
            ExamResult.objects.create(
                examination=self.examination, student=foreign_student, enrollment=foreign_enrollment,
                total_marks='50', maximum_marks='100', percentage='50', grade='A',
                outcome=ExamResult.OutcomeChoices.PASS, calculated_at=now, published_at=now,
            )

    def test_database_uniqueness_and_published_result_immutability(self):
        schedule = self.create_schedule()
        student, enrollment = self.create_student('RES-UNIQUE')
        self.create_mark(schedule, student, enrollment, '80')
        result = publish_examination(self.examination.pk)[0]

        duplicate = ExamResult(
            examination=self.examination, student=student, enrollment=enrollment,
            total_marks='80', maximum_marks='100', percentage='80', grade='A',
            outcome=ExamResult.OutcomeChoices.PASS,
            calculated_at=result.calculated_at, published_at=result.published_at,
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ExamResult.objects.bulk_create([duplicate])

        result.grade = 'F'
        with self.assertRaises(ValidationError):
            result.save()
        with self.assertRaises(ValidationError):
            result.delete()

    def test_publication_rolls_back_if_result_insert_fails(self):
        schedule = self.create_schedule()
        students = [self.create_student('RES-RB-1'), self.create_student('RES-RB-2')]
        for student, enrollment in students:
            self.create_mark(schedule, student, enrollment, '80')

        original_save = ExamResult.save
        save_count = {'count': 0}

        def fail_on_second_save(instance, *args, **kwargs):
            save_count['count'] += 1
            if save_count['count'] == 2:
                raise IntegrityError('simulated result uniqueness conflict')
            return original_save(instance, *args, **kwargs)

        with patch.object(ExamResult, 'save', new=fail_on_second_save):
            with self.assertRaises(ExaminationPublicationError):
                publish_examination(self.examination.pk)
        self.assertEqual(ExamResult.objects.filter(examination=self.examination).count(), 0)
        self.examination.refresh_from_db()
        self.assertEqual(self.examination.status, Examination.StatusChoices.SCHEDULED)

    def test_ordinary_model_save_cannot_publish_an_examination(self):
        self.examination.published_at = timezone.now()
        self.examination.status = Examination.StatusChoices.PUBLISHED
        with self.assertRaises(ValidationError):
            self.examination.save()


class ExaminationPublicationConcurrencyTests(TransactionTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()

    def setUp(self):
        self.school = SchoolProfile.objects.create(
            name='Concurrent Results School', address='Address', phone='4646464646',
            email='concurrent-results@example.com',
        )
        self.year = AcademicYear.objects.create(school=self.school, start_year=2040, end_year=2041)
        self.classroom = ClassRoom.objects.create(school=self.school, class_number=8)
        self.section = ClassSection.objects.create(classroom=self.classroom, name='A')
        self.subject = Subject.objects.create(
            school=self.school, code='CONCURRENT-RESULT', name='Concurrent Subject',
        )
        self.teacher = User.objects.create_user(
            username='concurrent_result_teacher', email='concurrent-result-teacher@example.com',
            password='StrongTestPassword123!', school=self.school, role=RoleChoices.TEACHER,
        )
        self.admin = User.objects.create_user(
            username='concurrent_correction_admin', email='concurrent-correction-admin@example.com',
            password='StrongTestPassword123!', school=self.school, role=RoleChoices.SCHOOL_ADMIN,
        )
        self.student = Student.objects.create(
            school=self.school, admission_number='CONCURRENT-001', first_name='Concurrent',
        )
        self.enrollment = Enrollment.objects.create(
            student=self.student, academic_year=self.year, classroom=self.classroom,
            class_section=self.section, start_date='2040-06-01',
        )
        self.examination = Examination.objects.create(
            school=self.school, academic_year=self.year, name='Concurrent Term',
            exam_type=Examination.ExamTypeChoices.TERM, start_date='2040-09-01',
            end_date='2040-09-30', status=Examination.StatusChoices.SCHEDULED,
        )
        self.scheme = GradingScheme.objects.create(
            school=self.school, academic_year=self.year, name='Concurrent Grades',
        )
        self.fail_band = GradeBand.objects.create(
            grading_scheme=self.scheme, grade='F', minimum_percentage='0', maximum_percentage='50',
        )
        self.pass_band = GradeBand.objects.create(
            grading_scheme=self.scheme, grade='A', minimum_percentage='50', maximum_percentage='100',
        )
        self.examination.grading_scheme = self.scheme
        self.examination.save()
        self.schedule = ExaminationSchedule.objects.create(
            examination=self.examination, class_section=self.section, subject=self.subject,
            marks_teacher=self.teacher, exam_date='2040-09-10', start_time='09:00', end_time='10:00',
            maximum_marks='100', pass_marks='40',
        )
        self.mark = StudentMark.objects.create(
            schedule=self.schedule, student=self.student, enrollment=self.enrollment,
            marks_obtained='80',
        )

    def _run_concurrent_mark_submissions(self, submissions):
        start = threading.Barrier(len(submissions), timeout=10)
        outcomes = {}
        errors = []

        def submit(name, url, payload):
            db_connection = connections['default']
            db_connection.close()
            try:
                user = User.objects.get(pk=self.teacher.pk)
                client = APIClient()
                client.force_authenticate(user=user)
                start.wait()
                response = client.post(url, payload, format='json')
                outcomes[name] = (response.status_code, response.data)
            except Exception as exc:
                errors.append(exc)
            finally:
                db_connection.close()

        threads = [
            threading.Thread(target=submit, args=(name, url, payload), daemon=True)
            for name, url, payload in submissions
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)

        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(errors, [])
        self.assertEqual(set(outcomes), {name for name, _, _ in submissions})
        return outcomes

    def _run_concurrent_mark_corrections(self, corrections):
        start = threading.Barrier(len(corrections), timeout=10)
        outcomes = {}
        errors = []
        url = reverse('student-mark-correction', args=[self.mark.pk])

        def correct(name, payload):
            db_connection = connections['default']
            db_connection.close()
            try:
                user = User.objects.get(pk=self.admin.pk)
                client = APIClient()
                client.force_authenticate(user=user)
                start.wait()
                response = client.patch(url, payload, format='json')
                outcomes[name] = (response.status_code, response.data)
            except Exception as exc:
                errors.append(exc)
            finally:
                db_connection.close()

        threads = [
            threading.Thread(target=correct, args=(name, payload), daemon=True)
            for name, payload in corrections
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)

        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(errors, [])
        self.assertEqual(set(outcomes), {name for name, _ in corrections})
        return outcomes

    def _run_concurrent_admin_requests(self, requests):
        start = threading.Barrier(len(requests), timeout=10)
        outcomes = {}
        errors = []

        def send(name, method, url, payload):
            db_connection = connections['default']
            db_connection.close()
            try:
                user = User.objects.get(pk=self.admin.pk)
                client = APIClient()
                client.force_authenticate(user=user)
                start.wait()
                response = getattr(client, method.lower())(url, payload, format='json')
                outcomes[name] = (response.status_code, response.data)
            except Exception as exc:
                errors.append(exc)
            finally:
                db_connection.close()

        threads = [
            threading.Thread(target=send, args=request, daemon=True)
            for request in requests
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)

        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(errors, [])
        self.assertEqual(set(outcomes), {request[0] for request in requests})
        return outcomes

    @skipUnless(connection.vendor == 'mysql', 'MySQL row locks are required for these concurrency tests.')
    def test_concurrent_individual_submissions_create_one_mark(self):
        self.mark.delete()
        url = reverse('schedule-marks-list-create', args=[self.schedule.pk])
        payloads = [
            ('individual_one', url, {
                'student': str(self.student.uuid), 'enrollment': str(self.enrollment.uuid),
                'marks_obtained': '80.00', 'is_absent': False,
            }),
            ('individual_two', url, {
                'student': str(self.student.uuid), 'enrollment': str(self.enrollment.uuid),
                'marks_obtained': '85.00', 'is_absent': False,
            }),
        ]

        responses = self._run_concurrent_mark_submissions(payloads)

        statuses = [response[0] for response in responses.values()]
        self.assertEqual(statuses.count(201), 1, responses)
        self.assertEqual(sum(code in (400, 409) for code in statuses), 1, responses)
        marks = StudentMark.objects.filter(schedule=self.schedule, student=self.student)
        self.assertEqual(marks.count(), 1)
        self.assertIn(marks.get().marks_obtained, (Decimal('80.00'), Decimal('85.00')))
        self.assertFalse(MarkAudit.objects.filter(mark__in=marks).exists())

    @skipUnless(connection.vendor == 'mysql', 'MySQL row locks are required for these concurrency tests.')
    def test_individual_submission_racing_bulk_submission_is_atomic(self):
        self.mark.delete()
        second_student = Student.objects.create(
            school=self.school, admission_number='CONCURRENT-002', first_name='Second Concurrent',
        )
        second_enrollment = Enrollment.objects.create(
            student=second_student, academic_year=self.year, classroom=self.classroom,
            class_section=self.section, start_date='2040-06-01',
        )
        individual_url = reverse('schedule-marks-list-create', args=[self.schedule.pk])
        bulk_url = reverse('schedule-marks-bulk-create', args=[self.schedule.pk])
        individual_payload = {
            'student': str(self.student.uuid), 'enrollment': str(self.enrollment.uuid),
            'marks_obtained': '80.00', 'is_absent': False,
        }
        bulk_payload = {'marks': [
            individual_payload,
            {
                'student': str(second_student.uuid), 'enrollment': str(second_enrollment.uuid),
                'marks_obtained': '75.00', 'is_absent': False,
            },
        ]}
        submissions = [
            ('individual', individual_url, individual_payload),
            ('bulk', bulk_url, bulk_payload),
        ]

        responses = self._run_concurrent_mark_submissions(submissions)

        individual_status = responses['individual'][0]
        bulk_status = responses['bulk'][0]
        self.assertIn(individual_status, (201, 400, 409), responses)
        self.assertIn(bulk_status, (201, 400, 409), responses)
        self.assertEqual(sum(code == 201 for code in (individual_status, bulk_status)), 1, responses)
        marks = StudentMark.objects.filter(schedule=self.schedule)
        self.assertEqual(marks.filter(student=self.student).count(), 1)
        self.assertEqual(marks.filter(student=second_student).count(), int(bulk_status == 201))
        self.assertEqual(marks.count(), 2 if bulk_status == 201 else 1)
        self.assertFalse(MarkAudit.objects.filter(mark__in=marks).exists())

    @skipUnless(connection.vendor == 'mysql', 'MySQL row locks are required for these concurrency tests.')
    def test_concurrent_unpublished_corrections_are_audited_in_lock_order(self):
        corrections = [
            ('correction_low', {
                'marks_obtained': '30.00', 'reason': 'First verified review',
            }),
            ('correction_high', {
                'marks_obtained': '70.00', 'reason': 'Second verified review',
            }),
        ]

        responses = self._run_concurrent_mark_corrections(corrections)

        self.assertEqual([response[0] for response in responses.values()], [200, 200], responses)
        self.mark.refresh_from_db()
        audits = list(MarkAudit.objects.filter(mark=self.mark).order_by('pk'))
        self.assertEqual(len(audits), 2)
        self.assertEqual(audits[0].old_marks, Decimal('80.00'))
        self.assertIn(audits[0].new_marks, (Decimal('30.00'), Decimal('70.00')))
        self.assertEqual(audits[1].old_marks, audits[0].new_marks)
        self.assertNotEqual(audits[1].new_marks, audits[0].new_marks)
        self.assertEqual(self.mark.marks_obtained, audits[1].new_marks)
        self.assertEqual(
            {audit.reason for audit in audits},
            {'First verified review', 'Second verified review'},
        )
        self.assertEqual(
            {Decimal(str(response[1]['marks_obtained'])) for response in responses.values()},
            {Decimal('30.00'), Decimal('70.00')},
        )

        admin_client = APIClient()
        admin_client.force_authenticate(user=self.admin)
        response_before_invalid = admin_client.patch(
            reverse('student-mark-correction', args=[self.mark.pk]),
            {'marks_obtained': '101.00', 'reason': 'Invalid over-maximum correction'},
            format='json',
        )
        self.assertEqual(response_before_invalid.status_code, 400)
        self.mark.refresh_from_db()
        self.assertEqual(self.mark.marks_obtained, audits[1].new_marks)
        self.assertEqual(MarkAudit.objects.filter(mark=self.mark).count(), 2)

    @skipUnless(connection.vendor == 'mysql', 'MySQL row locks are required for these concurrency tests.')
    def test_concurrent_published_corrections_keep_mark_result_and_audits_consistent(self):
        publish_examination(self.examination.pk)
        self.examination.refresh_from_db()
        published_at = self.examination.published_at
        result = ExamResult.objects.get(examination=self.examination, student=self.student)

        corrections = [
            ('correction_fail', {
                'marks_obtained': '30.00', 'reason': 'First published review',
            }),
            ('correction_pass', {
                'marks_obtained': '70.00', 'reason': 'Second published review',
            }),
        ]
        responses = self._run_concurrent_mark_corrections(corrections)

        self.assertEqual([response[0] for response in responses.values()], [200, 200], responses)
        self.mark.refresh_from_db()
        result.refresh_from_db()
        self.examination.refresh_from_db()
        audits = list(MarkAudit.objects.filter(mark=self.mark).order_by('pk'))
        self.assertEqual(len(audits), 2)
        self.assertEqual(audits[0].old_marks, Decimal('80.00'))
        self.assertIn(audits[0].new_marks, (Decimal('30.00'), Decimal('70.00')))
        self.assertEqual(audits[1].old_marks, audits[0].new_marks)
        self.assertNotEqual(audits[1].new_marks, audits[0].new_marks)
        self.assertEqual(self.mark.marks_obtained, audits[1].new_marks)
        self.assertEqual(
            {audit.reason for audit in audits},
            {'First published review', 'Second published review'},
        )
        self.assertEqual(result.total_marks, self.mark.marks_obtained)
        self.assertEqual(result.maximum_marks, self.schedule.maximum_marks)
        self.assertEqual(
            result.percentage,
            (self.mark.marks_obtained * Decimal('100') / self.schedule.maximum_marks).quantize(Decimal('0.01')),
        )
        expected_pass = self.mark.marks_obtained >= self.schedule.pass_marks
        self.assertEqual(
            result.outcome,
            ExamResult.OutcomeChoices.PASS if expected_pass else ExamResult.OutcomeChoices.FAIL,
        )
        self.assertEqual(result.grade, 'A' if result.percentage >= Decimal('50') else 'F')
        self.assertEqual(self.examination.published_at, published_at)
        self.assertEqual(
            {Decimal(str(response[1]['marks_obtained'])) for response in responses.values()},
            {Decimal('30.00'), Decimal('70.00')},
        )

        audit_count = len(audits)
        saved_mark_value = self.mark.marks_obtained
        saved_result = (
            result.total_marks, result.maximum_marks, result.percentage,
            result.grade, result.outcome, result.calculated_at,
        )
        admin_client = APIClient()
        admin_client.force_authenticate(user=self.admin)
        failed_response = admin_client.patch(
            reverse('student-mark-correction', args=[self.mark.pk]),
            {'marks_obtained': '101.00', 'reason': 'Invalid over-maximum correction'},
            format='json',
        )
        self.assertEqual(failed_response.status_code, 400)
        self.mark.refresh_from_db()
        result.refresh_from_db()
        self.assertEqual(self.mark.marks_obtained, saved_mark_value)
        self.assertEqual(
            (result.total_marks, result.maximum_marks, result.percentage,
             result.grade, result.outcome, result.calculated_at),
            saved_result,
        )
        self.assertEqual(MarkAudit.objects.filter(mark=self.mark).count(), audit_count)

    @skipUnless(connection.vendor == 'mysql', 'MySQL row locks are required for these concurrency tests.')
    def test_publication_racing_grading_scheme_modification_uses_consistent_scheme(self):
        requests = [
            ('publish', 'POST', reverse('examination-publish', args=[self.examination.pk]), {}),
            ('modify_scheme', 'PATCH', reverse('grading-scheme-detail', args=[self.scheme.pk]), {
                'description': 'Updated during publication',
            }),
        ]

        outcomes = self._run_concurrent_admin_requests(requests)

        publication_status = outcomes['publish'][0]
        scheme_status = outcomes['modify_scheme'][0]
        self.assertEqual(publication_status, 200, outcomes)
        self.assertIn(scheme_status, (200, 400), outcomes)
        self.scheme.refresh_from_db()
        self.examination.refresh_from_db()
        self.assertEqual(self.examination.status, Examination.StatusChoices.PUBLISHED)
        self.assertEqual(
            self.scheme.description,
            'Updated during publication' if scheme_status == 200 else '',
        )
        self.assertTrue(self.scheme.validate_complete_coverage())
        result = ExamResult.objects.get(examination=self.examination, student=self.student)
        self.assertEqual(result.grade, self.scheme.get_band_for_percentage(result.percentage).grade)

    @skipUnless(connection.vendor == 'mysql', 'MySQL row locks are required for these concurrency tests.')
    def test_publication_racing_grade_band_modification_uses_consistent_band(self):
        requests = [
            ('publish', 'POST', reverse('examination-publish', args=[self.examination.pk]), {}),
            ('modify_band', 'PATCH', reverse('grade-band-detail', args=[self.pass_band.pk]), {
                'grade': 'B',
            }),
        ]

        outcomes = self._run_concurrent_admin_requests(requests)

        publication_status = outcomes['publish'][0]
        band_status = outcomes['modify_band'][0]
        self.assertEqual(publication_status, 200, outcomes)
        self.assertIn(band_status, (200, 400), outcomes)
        self.pass_band.refresh_from_db()
        result = ExamResult.objects.get(examination=self.examination, student=self.student)
        self.assertEqual(self.pass_band.grade, 'B' if band_status == 200 else 'A')
        self.assertTrue(self.scheme.validate_complete_coverage())
        self.assertEqual(result.grade, self.pass_band.grade)

    @skipUnless(connection.vendor == 'mysql', 'MySQL row locks are required for these concurrency tests.')
    def test_publication_racing_schedule_subject_deactivation_is_serialized(self):
        requests = [
            ('publish', 'POST', reverse('examination-publish', args=[self.examination.pk]), {}),
            ('deactivate_subject', 'PATCH', reverse('subject-detail', args=[self.subject.pk]), {
                'active_status': False,
            }),
        ]

        outcomes = self._run_concurrent_admin_requests(requests)

        publication_status = outcomes['publish'][0]
        deactivation_status = outcomes['deactivate_subject'][0]
        self.assertEqual(deactivation_status, 200, outcomes)
        self.assertIn(publication_status, (200, 400), outcomes)
        self.subject.refresh_from_db()
        self.examination.refresh_from_db()
        result_count = ExamResult.objects.filter(examination=self.examination).count()
        if publication_status == 200:
            self.assertFalse(self.subject.active_status)
            self.assertEqual(self.examination.status, Examination.StatusChoices.PUBLISHED)
            self.assertEqual(result_count, 1)
            result = ExamResult.objects.get(examination=self.examination, student=self.student)
            self.assertEqual(result.total_marks, Decimal('80.00'))
            self.assertEqual(result.grade, self.scheme.get_band_for_percentage(result.percentage).grade)
        else:
            self.assertFalse(self.subject.active_status)
            self.assertEqual(self.examination.status, Examination.StatusChoices.SCHEDULED)
            self.assertEqual(result_count, 0)

    @skipUnless(connection.vendor == 'mysql', 'MySQL row locks are required for these concurrency tests.')
    def test_concurrent_publication_creates_one_result_snapshot(self):
        start = threading.Barrier(2)
        results = []
        errors = []

        def publish():
            db_connection = connections['default']
            db_connection.close()
            try:
                start.wait(timeout=5)
                results.extend(publish_examination(self.examination.pk))
            except Exception as exc:
                errors.append(exc)
            finally:
                db_connection.close()

        threads = [threading.Thread(target=publish, daemon=True) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15)

        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(len(results), 1)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ExaminationPublicationError)
        self.assertEqual(ExamResult.objects.filter(examination=self.examination).count(), 1)

    @skipUnless(connection.vendor == 'mysql', 'MySQL row locks are required for these concurrency tests.')
    def test_mark_write_waits_for_publication_then_is_rejected(self):
        result_saved = threading.Event()
        release_publication = threading.Event()
        mark_write_started = threading.Event()
        mark_write_finished = threading.Event()
        outcomes = {}
        original_save = ExamResult.save

        def pause_after_result_save(instance, *args, **kwargs):
            saved = original_save(instance, *args, **kwargs)
            result_saved.set()
            if not release_publication.wait(timeout=10):
                outcomes['publication_pause_timeout'] = True
            return saved

        def run_publication():
            db_connection = connections['default']
            db_connection.close()
            try:
                with patch.object(ExamResult, 'save', new=pause_after_result_save):
                    publish_examination(self.examination.pk)
            except Exception as exc:
                outcomes['publication_error'] = exc
            finally:
                db_connection.close()

        def run_mark_write():
            db_connection = connections['default']
            db_connection.close()
            try:
                mark = StudentMark.objects.get(pk=self.mark.pk)
                mark.marks_obtained = Decimal('90.00')
                mark_write_started.set()
                mark.save()
                outcomes['mark_write_allowed'] = True
            except ValidationError as exc:
                outcomes['mark_write_rejected'] = exc
            except Exception as exc:
                outcomes['mark_write_error'] = exc
            finally:
                mark_write_finished.set()
                db_connection.close()

        publication_thread = threading.Thread(target=run_publication, daemon=True)
        mark_thread = threading.Thread(target=run_mark_write, daemon=True)
        publication_thread.start()
        try:
            self.assertTrue(result_saved.wait(timeout=10), 'Publication did not reach result snapshot creation.')
            mark_thread.start()
            self.assertTrue(mark_write_started.wait(timeout=5), 'Concurrent mark write did not start.')
            self.assertFalse(
                mark_write_finished.wait(timeout=0.5),
                'Mark write completed while publication held the shared school lock.',
            )
        finally:
            release_publication.set()
            publication_thread.join(timeout=10)
            if mark_thread.ident is not None:
                mark_thread.join(timeout=10)

        self.assertFalse(publication_thread.is_alive())
        self.assertFalse(mark_thread.is_alive())
        self.assertNotIn('publication_error', outcomes, outcomes.get('publication_error'))
        self.assertIn('mark_write_rejected', outcomes, outcomes)
        self.mark.refresh_from_db()
        self.assertEqual(self.mark.marks_obtained, Decimal('80.00'))
        self.examination.refresh_from_db()
        self.assertEqual(self.examination.status, Examination.StatusChoices.PUBLISHED)

    @skipUnless(connection.vendor == 'mysql', 'MySQL row locks are required for these concurrency tests.')
    def test_concurrent_admin_correction_and_publication_leave_consistent_result(self):
        admin = User.objects.create_user(
            username='concurrent_result_admin', email='concurrent-result-admin@example.com',
            password='StrongTestPassword123!', school=self.school, role=RoleChoices.SCHOOL_ADMIN,
        )
        start = threading.Barrier(2)
        outcomes = []

        def publish():
            db_connection = connections['default']
            db_connection.close()
            try:
                start.wait(timeout=5)
                publish_examination(self.examination.pk)
                outcomes.append('published')
            except Exception as exc:
                outcomes.append(exc)
            finally:
                db_connection.close()

        def correct():
            db_connection = connections['default']
            db_connection.close()
            try:
                start.wait(timeout=5)
                correct_student_mark(
                    self.mark.pk, marks_obtained=Decimal('90.00'), is_absent=False,
                    reason='Concurrent verified correction', changed_by=admin,
                )
                outcomes.append('corrected')
            except Exception as exc:
                outcomes.append(exc)
            finally:
                db_connection.close()

        threads = [threading.Thread(target=publish, daemon=True), threading.Thread(target=correct, daemon=True)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)

        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(outcomes.count('published'), 1, outcomes)
        self.assertEqual(outcomes.count('corrected'), 1, outcomes)
        self.mark.refresh_from_db()
        result = ExamResult.objects.get(examination=self.examination, student=self.student)
        self.assertEqual(self.mark.marks_obtained, Decimal('90.00'))
        self.assertEqual(result.total_marks, Decimal('90.00'))
        self.assertEqual(MarkAudit.objects.filter(mark=self.mark).count(), 1)


class AttendanceAuditModelTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls._temporary_attendance_models = []
        existing_tables = set(connection.introspection.table_names())
        with connection.schema_editor() as schema_editor:
            for model in (AttendanceRecord, AttendanceAudit):
                if model._meta.db_table not in existing_tables:
                    schema_editor.create_model(model)
                    cls._temporary_attendance_models.append(model)
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        with connection.schema_editor() as schema_editor:
            for model in reversed(cls._temporary_attendance_models):
                schema_editor.delete_model(model)

    def setUp(self):
        self.school = SchoolProfile.objects.create(
            name='Attendance Audit Test School',
            address='Audit Test Address',
            phone='3333333333',
            email='attendance-audit@example.com',
        )
        self.student = Student.objects.create(
            school=self.school,
            admission_number='ATT-AUDIT-001',
            first_name='Attendance Student',
        )
        academic_year = AcademicYear.objects.create(
            school=self.school,
            start_year=2026,
            end_year=2027,
        )
        classroom = ClassRoom.objects.create(school=self.school, class_number=1)
        section = ClassSection.objects.create(classroom=classroom, name='A')
        self.enrollment = Enrollment.objects.create(
            student=self.student,
            academic_year=academic_year,
            classroom=classroom,
            class_section=section,
        )
        self.attendance = AttendanceRecord.objects.create(
            enrollment=self.enrollment,
            attendance_date=timezone.localdate(),
            status=AttendanceRecord.StatusChoices.PRESENT,
        )

    def create_audit(self):
        return AttendanceAudit.objects.create(
            attendance=self.attendance,
            old_status=None,
            new_status=AttendanceRecord.StatusChoices.PRESENT,
            reason='Initial attendance mark',
        )

    def test_new_attendance_audit_entries_can_be_created(self):
        audit = self.create_audit()

        self.assertIsNotNone(audit.pk)
        self.assertEqual(audit.attendance, self.attendance)
        self.assertEqual(audit.new_status, AttendanceRecord.StatusChoices.PRESENT)

    def test_existing_attendance_audit_entries_cannot_be_updated(self):
        audit = self.create_audit()
        audit.reason = 'Changed reason'

        with self.assertRaises(ValidationError):
            audit.save()

        audit.refresh_from_db()
        self.assertEqual(audit.reason, 'Initial attendance mark')

    def test_existing_attendance_audit_entries_cannot_be_deleted(self):
        audit = self.create_audit()

        with self.assertRaises(ValidationError):
            audit.delete()

        self.assertTrue(AttendanceAudit.objects.filter(pk=audit.pk).exists())


class StudentAPITests(APITestCase):
    def setUp(self):
        self.school_one = SchoolProfile.objects.create(
            name='Student API School One',
            address='Address One',
            phone='1010101010',
            email='student-api-one@example.com',
        )
        self.school_two = SchoolProfile.objects.create(
            name='Student API School Two',
            address='Address Two',
            phone='2020202020',
            email='student-api-two@example.com',
        )
        self.admin_one = User.objects.create_user(
            username='student_api_admin_one',
            email='student-api-admin1@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.SCHOOL_ADMIN,
            school=self.school_one,
        )
        self.admin_two = User.objects.create_user(
            username='student_api_admin_two',
            email='student-api-admin2@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.SCHOOL_ADMIN,
            school=self.school_two,
        )
        self.student_user = User.objects.create_user(
            username='student_api_student',
            email='student-api-student@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.STUDENT,
            school=self.school_one,
        )
        self.teacher_user = User.objects.create_user(
            username='student_api_teacher',
            email='student-api-teacher@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.TEACHER,
            school=self.school_one,
        )
        self.list_url = reverse('student-list-create')

    def create_student(self, school=None, admission_number='API-001', **kwargs):
        return Student.objects.create(
            school=school or self.school_one,
            admission_number=admission_number,
            first_name='API Student',
            **kwargs,
        )

    def test_school_admin_can_create_and_list_students_in_own_school(self):
        self.client.force_authenticate(user=self.admin_one)
        response = self.client.post(self.list_url, {
            'admission_number': 'API-001',
            'first_name': 'Jordan',
            'last_name': 'Student',
        }, format='json')

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data['school'], self.school_one.id)
        self.assertEqual(response.data['admission_number'], 'API-001')

        response = self.client.get(self.list_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['id'], Student.objects.get(admission_number='API-001').id)

    def test_admin_cannot_access_students_from_another_school(self):
        other_school_student = self.create_student(school=self.school_two)
        self.client.force_authenticate(user=self.admin_one)
        detail_url = reverse('student-detail', args=[other_school_student.pk])

        self.assertEqual(self.client.get(self.list_url).data, [])
        self.assertEqual(self.client.get(detail_url).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(
            self.client.patch(detail_url, {'first_name': 'Changed'}, format='json').status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(self.client.delete(detail_url).status_code, status.HTTP_404_NOT_FOUND)
        other_school_student.refresh_from_db()
        self.assertEqual(other_school_student.first_name, 'API Student')
        self.assertTrue(other_school_student.active_status)

    def test_school_is_assigned_automatically_and_read_only(self):
        self.client.force_authenticate(user=self.admin_one)
        response = self.client.post(self.list_url, {
            'admission_number': 'API-002',
            'first_name': 'Jordan',
            'school': self.school_two.id,
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        student = Student.objects.get(pk=response.data['id'])
        self.assertEqual(student.school_id, self.school_one.id)

        response = self.client.patch(
            reverse('student-detail', args=[student.pk]),
            {'school': self.school_two.id},
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        student.refresh_from_db()
        self.assertEqual(student.school_id, self.school_one.id)

    def test_admission_numbers_are_unique_within_school_but_reusable_elsewhere(self):
        self.client.force_authenticate(user=self.admin_one)
        student_data = {'admission_number': 'SHARED-001', 'first_name': 'Student'}
        self.assertEqual(
            self.client.post(self.list_url, student_data, format='json').status_code,
            status.HTTP_201_CREATED,
        )
        duplicate_response = self.client.post(self.list_url, student_data, format='json')
        self.assertEqual(duplicate_response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('admission_number', duplicate_response.data)

        self.client.force_authenticate(user=self.admin_two)
        other_school_response = self.client.post(self.list_url, student_data, format='json')
        self.assertEqual(other_school_response.status_code, status.HTTP_201_CREATED)

    def test_linked_user_must_have_student_role_and_belong_to_same_school(self):
        parent_user = User.objects.create_user(
            username='student_api_wrong_role',
            email='student-api-wrong-role@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.PARENT,
            school=self.school_one,
        )
        other_school_user = User.objects.create_user(
            username='student_api_other_school_user',
            email='student-api-other-user@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.STUDENT,
            school=self.school_two,
        )
        self.client.force_authenticate(user=self.admin_one)

        for user in (parent_user, other_school_user):
            with self.subTest(user=user.username):
                response = self.client.post(self.list_url, {
                    'admission_number': f'LINK-{user.id}',
                    'first_name': 'Linked Student',
                    'user': user.id,
                }, format='json')
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn('user', response.data)

        valid_response = self.client.post(self.list_url, {
            'admission_number': 'LINK-VALID',
            'first_name': 'Linked Student',
            'user': self.student_user.id,
        }, format='json')
        self.assertEqual(valid_response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(valid_response.data['user'], self.student_user.id)

    def test_student_can_be_updated_and_soft_deleted(self):
        student = self.create_student()
        self.client.force_authenticate(user=self.admin_one)
        detail_url = reverse('student-detail', args=[student.pk])

        response = self.client.patch(detail_url, {'first_name': 'Updated'}, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        student.refresh_from_db()
        self.assertEqual(student.first_name, 'Updated')

        response = self.client.delete(detail_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        student.refresh_from_db()
        self.assertFalse(student.active_status)
        self.assertEqual(self.client.get(self.list_url).data, [])

    def test_non_admin_roles_and_inactive_schools_are_denied(self):
        for user in (self.student_user, self.teacher_user):
            with self.subTest(user=user.username):
                self.client.force_authenticate(user=user)
                self.assertEqual(self.client.get(self.list_url).status_code, status.HTTP_403_FORBIDDEN)

        inactive_school = SchoolProfile.objects.create(
            name='Inactive Student API School',
            address='Address',
            phone='3030303030',
            email='inactive-student-api@example.com',
            active_status=False,
        )
        inactive_admin = User.objects.create_user(
            username='inactive_student_api_admin',
            email='inactive-student-api-admin@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.SCHOOL_ADMIN,
            school=inactive_school,
        )
        self.client.force_authenticate(user=inactive_admin)
        self.assertEqual(self.client.get(self.list_url).status_code, status.HTTP_403_FORBIDDEN)


class ParentAPITests(APITestCase):
    def setUp(self):
        self.school_one = SchoolProfile.objects.create(
            name='Parent API School One',
            address='Address One',
            phone='4040404040',
            email='parent-api-one@example.com',
        )
        self.school_two = SchoolProfile.objects.create(
            name='Parent API School Two',
            address='Address Two',
            phone='5050505050',
            email='parent-api-two@example.com',
        )
        self.admin_one = User.objects.create_user(
            username='parent_api_admin_one',
            email='parent-api-admin1@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.SCHOOL_ADMIN,
            school=self.school_one,
        )
        self.student_user = User.objects.create_user(
            username='parent_api_student',
            email='parent-api-student@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.STUDENT,
            school=self.school_one,
        )
        self.teacher_user = User.objects.create_user(
            username='parent_api_teacher',
            email='parent-api-teacher@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.TEACHER,
            school=self.school_one,
        )
        self.parent_user = User.objects.create_user(
            username='parent_api_parent',
            email='parent-api-parent@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.PARENT,
            school=self.school_one,
        )
        self.list_url = reverse('parent-list-create')

    def create_parent(self, school=None, first_name='API Parent', **kwargs):
        return Parent.objects.create(
            school=school or self.school_one,
            first_name=first_name,
            **kwargs,
        )

    def test_school_admin_can_create_and_list_parents(self):
        self.client.force_authenticate(user=self.admin_one)
        response = self.client.post(self.list_url, {
            'first_name': 'Casey',
            'last_name': 'Guardian',
            'phone': '1234567890',
        }, format='json')

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data['school'], self.school_one.id)
        self.assertEqual(response.data['first_name'], 'Casey')

        response = self.client.get(self.list_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)

    def test_parent_data_is_isolated_by_school(self):
        other_school_parent = self.create_parent(school=self.school_two)
        self.client.force_authenticate(user=self.admin_one)
        detail_url = reverse('parent-detail', args=[other_school_parent.pk])

        self.assertEqual(self.client.get(self.list_url).data, [])
        self.assertEqual(self.client.get(detail_url).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(
            self.client.patch(detail_url, {'first_name': 'Changed'}, format='json').status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(self.client.delete(detail_url).status_code, status.HTTP_404_NOT_FOUND)
        other_school_parent.refresh_from_db()
        self.assertEqual(other_school_parent.first_name, 'API Parent')
        self.assertTrue(other_school_parent.active_status)

    def test_school_is_assigned_automatically_and_read_only(self):
        self.client.force_authenticate(user=self.admin_one)
        response = self.client.post(self.list_url, {
            'first_name': 'Taylor',
            'school': self.school_two.id,
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        parent = Parent.objects.get(pk=response.data['id'])
        self.assertEqual(parent.school_id, self.school_one.id)

        response = self.client.patch(
            reverse('parent-detail', args=[parent.pk]),
            {'school': self.school_two.id},
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        parent.refresh_from_db()
        self.assertEqual(parent.school_id, self.school_one.id)

    def test_linked_user_must_have_parent_role_and_belong_to_same_school(self):
        other_school_parent_user = User.objects.create_user(
            username='parent_api_other_school_user',
            email='parent-api-other-school@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.PARENT,
            school=self.school_two,
        )
        self.client.force_authenticate(user=self.admin_one)

        for user in (self.student_user, other_school_parent_user):
            with self.subTest(user=user.username):
                response = self.client.post(self.list_url, {
                    'first_name': f'Linked {user.username}',
                    'user': user.id,
                }, format='json')
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn('user', response.data)

        valid_response = self.client.post(self.list_url, {
            'first_name': 'Valid Linked Parent',
            'user': self.parent_user.id,
        }, format='json')
        self.assertEqual(valid_response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(valid_response.data['user'], self.parent_user.id)

    def test_parent_can_be_updated_and_soft_deleted(self):
        parent = self.create_parent()
        self.client.force_authenticate(user=self.admin_one)
        detail_url = reverse('parent-detail', args=[parent.pk])

        response = self.client.patch(detail_url, {'first_name': 'Updated Parent'}, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        parent.refresh_from_db()
        self.assertEqual(parent.first_name, 'Updated Parent')

        response = self.client.delete(detail_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        parent.refresh_from_db()
        self.assertFalse(parent.active_status)
        self.assertEqual(self.client.get(self.list_url).data, [])

    def test_non_admin_roles_and_inactive_school_are_denied(self):
        for user in (self.student_user, self.teacher_user, self.parent_user):
            with self.subTest(user=user.username):
                self.client.force_authenticate(user=user)
                self.assertEqual(self.client.get(self.list_url).status_code, status.HTTP_403_FORBIDDEN)

        inactive_school = SchoolProfile.objects.create(
            name='Inactive Parent API School',
            address='Address',
            phone='6060606060',
            email='inactive-parent-api@example.com',
            active_status=False,
        )
        inactive_admin = User.objects.create_user(
            username='inactive_parent_api_admin',
            email='inactive-parent-api-admin@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.SCHOOL_ADMIN,
            school=inactive_school,
        )
        self.client.force_authenticate(user=inactive_admin)
        self.assertEqual(self.client.get(self.list_url).status_code, status.HTTP_403_FORBIDDEN)


class StudentParentAPITests(APITestCase):
    def setUp(self):
        self.school_one = SchoolProfile.objects.create(
            name='Student Parent API School One',
            address='Address One',
            phone='7070707070',
            email='student-parent-api-one@example.com',
        )
        self.school_two = SchoolProfile.objects.create(
            name='Student Parent API School Two',
            address='Address Two',
            phone='8080808080',
            email='student-parent-api-two@example.com',
        )
        self.admin = User.objects.create_user(
            username='student_parent_api_admin',
            email='student-parent-api-admin@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.SCHOOL_ADMIN,
            school=self.school_one,
        )
        self.student_user = User.objects.create_user(
            username='student_parent_api_student',
            email='student-parent-api-student@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.STUDENT,
            school=self.school_one,
        )
        self.teacher_user = User.objects.create_user(
            username='student_parent_api_teacher',
            email='student-parent-api-teacher@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.TEACHER,
            school=self.school_one,
        )
        self.student = Student.objects.create(
            school=self.school_one,
            admission_number='SP-001',
            first_name='Student One',
        )
        self.other_student = Student.objects.create(
            school=self.school_two,
            admission_number='SP-001',
            first_name='Other Student',
        )
        self.parent = Parent.objects.create(school=self.school_one, first_name='Parent One')
        self.other_parent = Parent.objects.create(school=self.school_two, first_name='Other Parent')
        self.list_url = reverse('student-parent-list-create')

    def create_relationship(self, student=None, parent=None, **kwargs):
        return StudentParent.objects.create(
            student=student or self.student,
            parent=parent or self.parent,
            relationship_type=StudentParent.RelationshipChoices.GUARDIAN,
            **kwargs,
        )

    def test_admin_can_create_and_list_relationships(self):
        self.client.force_authenticate(user=self.admin)
        response = self.client.post(self.list_url, {
            'student': self.student.id,
            'parent': self.parent.id,
            'relationship_type': 'mother',
            'is_primary_contact': True,
            'is_emergency_contact': True,
            'contact_phone': '9998887777',
            'contact_email': 'guardian@example.com',
        }, format='json')

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data['student'], self.student.id)
        self.assertEqual(response.data['parent'], self.parent.id)
        self.assertTrue(response.data['is_primary_contact'])
        self.assertTrue(response.data['is_emergency_contact'])
        self.assertEqual(response.data['contact_phone'], '9998887777')
        self.assertEqual(response.data['contact_email'], 'guardian@example.com')

        response = self.client.get(self.list_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)

    def test_cross_school_relationships_are_not_visible_or_mutable(self):
        other_relationship = self.create_relationship(
            student=self.other_student,
            parent=self.other_parent,
        )
        self.client.force_authenticate(user=self.admin)
        detail_url = reverse('student-parent-detail', args=[other_relationship.pk])

        self.assertEqual(self.client.get(self.list_url).data, [])
        self.assertEqual(self.client.get(detail_url).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(
            self.client.patch(detail_url, {'is_primary_contact': True}, format='json').status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(self.client.delete(detail_url).status_code, status.HTTP_404_NOT_FOUND)
        other_relationship.refresh_from_db()
        self.assertTrue(other_relationship.active_status)
        self.assertFalse(other_relationship.is_primary_contact)

    def test_creation_rejects_inactive_students_or_parents(self):
        inactive_student = Student.objects.create(
            school=self.school_one,
            admission_number='SP-INACTIVE',
            first_name='Inactive Student',
            active_status=False,
        )
        inactive_parent = Parent.objects.create(
            school=self.school_one,
            first_name='Inactive Parent',
            active_status=False,
        )
        self.client.force_authenticate(user=self.admin)

        for student, parent, field in (
            (inactive_student, self.parent, 'student'),
            (self.student, inactive_parent, 'parent'),
        ):
            with self.subTest(field=field):
                response = self.client.post(self.list_url, {
                    'student': student.id,
                    'parent': parent.id,
                    'relationship_type': 'guardian',
                }, format='json')
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn(field, response.data)

    def test_creation_rejects_student_parent_from_different_schools(self):
        self.client.force_authenticate(user=self.admin)
        response = self.client.post(self.list_url, {
            'student': self.student.id,
            'parent': self.other_parent.id,
            'relationship_type': 'guardian',
        }, format='json')

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('parent', response.data)

    def test_duplicate_student_parent_relationship_is_rejected(self):
        self.create_relationship()
        self.client.force_authenticate(user=self.admin)
        response = self.client.post(self.list_url, {
            'student': self.student.id,
            'parent': self.parent.id,
            'relationship_type': 'mother',
        }, format='json')

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('parent', response.data)
        self.assertIn('already exists', str(response.data['parent']))

    def test_post_reactivates_inactive_relationship_without_creating_a_duplicate(self):
        relationship = self.create_relationship()
        relationship.active_status = False
        relationship.save(update_fields=['active_status', 'updated_at'])
        original_uuid = relationship.uuid
        self.client.force_authenticate(user=self.admin)

        response = self.client.post(self.list_url, {
            'student': self.student.id,
            'parent': self.parent.id,
            'relationship_type': 'mother',
            'is_primary_contact': True,
            'is_emergency_contact': True,
            'contact_phone': '5551234567',
            'contact_email': 'updated-guardian@example.com',
        }, format='json')

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        relationship.refresh_from_db()
        self.assertTrue(relationship.active_status)
        self.assertEqual(relationship.uuid, original_uuid)
        self.assertEqual(relationship.relationship_type, 'mother')
        self.assertTrue(relationship.is_primary_contact)
        self.assertTrue(relationship.is_emergency_contact)
        self.assertEqual(relationship.contact_phone, '5551234567')
        self.assertEqual(relationship.contact_email, 'updated-guardian@example.com')
        self.assertEqual(
            StudentParent.objects.filter(student=self.student, parent=self.parent).count(),
            1,
        )

    def test_cross_school_inactive_relationship_cannot_be_reactivated(self):
        relationship = self.create_relationship(
            student=self.other_student,
            parent=self.other_parent,
        )
        relationship.active_status = False
        relationship.save(update_fields=['active_status', 'updated_at'])
        original_uuid = relationship.uuid
        self.client.force_authenticate(user=self.admin)

        response = self.client.post(self.list_url, {
            'student': self.other_student.id,
            'parent': self.other_parent.id,
            'relationship_type': 'guardian',
        }, format='json')

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        relationship.refresh_from_db()
        self.assertFalse(relationship.active_status)
        self.assertEqual(relationship.uuid, original_uuid)
        self.assertEqual(
            StudentParent.objects.filter(student=self.other_student, parent=self.other_parent).count(),
            1,
        )

    def test_relationship_can_be_updated_and_soft_deleted(self):
        relationship = self.create_relationship()
        self.client.force_authenticate(user=self.admin)
        detail_url = reverse('student-parent-detail', args=[relationship.pk])

        response = self.client.patch(detail_url, {
            'relationship_type': 'father',
            'is_primary_contact': True,
            'contact_phone': '1234567890',
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        relationship.refresh_from_db()
        self.assertEqual(relationship.relationship_type, 'father')
        self.assertTrue(relationship.is_primary_contact)
        self.assertEqual(relationship.contact_phone, '1234567890')

        response = self.client.delete(detail_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        relationship.refresh_from_db()
        self.assertFalse(relationship.active_status)
        self.assertEqual(self.client.get(self.list_url).data, [])

    def test_non_admin_roles_are_denied(self):
        for user in (self.student_user, self.teacher_user):
            with self.subTest(user=user.username):
                self.client.force_authenticate(user=user)
                self.assertEqual(self.client.get(self.list_url).status_code, status.HTTP_403_FORBIDDEN)


class EnrollmentAPITests(APITestCase):
    def setUp(self):
        self.school_one = SchoolProfile.objects.create(
            name='Enrollment API School One',
            address='Address One',
            phone='9090909090',
            email='enrollment-api-one@example.com',
        )
        self.school_two = SchoolProfile.objects.create(
            name='Enrollment API School Two',
            address='Address Two',
            phone='9191919191',
            email='enrollment-api-two@example.com',
        )
        self.admin = User.objects.create_user(
            username='enrollment_api_admin',
            email='enrollment-api-admin@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.SCHOOL_ADMIN,
            school=self.school_one,
        )
        self.student_user = User.objects.create_user(
            username='enrollment_api_student',
            email='enrollment-api-student@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.STUDENT,
            school=self.school_one,
        )
        self.teacher_user = User.objects.create_user(
            username='enrollment_api_teacher',
            email='enrollment-api-teacher@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.TEACHER,
            school=self.school_one,
        )
        self.student = Student.objects.create(
            school=self.school_one,
            admission_number='ENR-001',
            first_name='Student One',
        )
        self.second_student = Student.objects.create(
            school=self.school_one,
            admission_number='ENR-002',
            first_name='Student Two',
        )
        self.other_school_student = Student.objects.create(
            school=self.school_two,
            admission_number='ENR-001',
            first_name='Other Student',
        )
        self.academic_year = AcademicYear.objects.create(
            school=self.school_one,
            start_year=2026,
            end_year=2027,
        )
        self.other_school_academic_year = AcademicYear.objects.create(
            school=self.school_two,
            start_year=2026,
            end_year=2027,
        )
        self.classroom = ClassRoom.objects.create(school=self.school_one, class_number=1)
        self.other_classroom = ClassRoom.objects.create(school=self.school_one, class_number=2)
        self.other_school_classroom = ClassRoom.objects.create(
            school=self.school_two,
            class_number=1,
        )
        self.section = ClassSection.objects.create(classroom=self.classroom, name='A')
        self.other_class_section = ClassSection.objects.create(
            classroom=self.other_classroom,
            name='A',
        )
        self.other_school_section = ClassSection.objects.create(
            classroom=self.other_school_classroom,
            name='A',
        )
        self.list_url = reverse('enrollment-list-create')

    def enrollment_data(self, **overrides):
        data = {
            'student': self.student.id,
            'academic_year': self.academic_year.id,
            'classroom': self.classroom.id,
            'class_section': self.section.id,
            'start_date': '2026-06-01',
            'status': Enrollment.StatusChoices.ACTIVE,
        }
        data.update(overrides)
        return data

    def create_enrollment(self, **kwargs):
        return Enrollment.objects.create(
            student=kwargs.pop('student', self.student),
            academic_year=kwargs.pop('academic_year', self.academic_year),
            classroom=kwargs.pop('classroom', self.classroom),
            class_section=kwargs.pop('class_section', self.section),
            **kwargs,
        )

    def test_school_admin_can_create_and_list_enrollments(self):
        self.client.force_authenticate(user=self.admin)
        response = self.client.post(self.list_url, self.enrollment_data(), format='json')

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data['student'], self.student.id)
        self.assertEqual(response.data['academic_year'], self.academic_year.id)
        self.assertEqual(response.data['classroom'], self.classroom.id)
        self.assertEqual(response.data['class_section'], self.section.id)

        response = self.client.get(self.list_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)

    def test_enrollment_records_are_isolated_by_student_school(self):
        other_enrollment = self.create_enrollment(student=self.other_school_student)
        self.client.force_authenticate(user=self.admin)
        detail_url = reverse('enrollment-detail', args=[other_enrollment.pk])

        self.assertEqual(self.client.get(self.list_url).data, [])
        self.assertEqual(self.client.get(detail_url).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(
            self.client.patch(detail_url, {'status': 'completed'}, format='json').status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(self.client.delete(detail_url).status_code, status.HTTP_404_NOT_FOUND)
        other_enrollment.refresh_from_db()
        self.assertTrue(other_enrollment.active_status)

    def test_cross_school_related_records_are_rejected(self):
        self.client.force_authenticate(user=self.admin)
        cases = (
            ('student', self.other_school_student.id),
            ('academic_year', self.other_school_academic_year.id),
            ('classroom', self.other_school_classroom.id),
            ('class_section', self.other_school_section.id),
        )
        for field, value in cases:
            with self.subTest(field=field):
                response = self.client.post(
                    self.list_url,
                    self.enrollment_data(**{field: value}),
                    format='json',
                )
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn(field, response.data)

    def test_section_must_belong_to_selected_classroom(self):
        self.client.force_authenticate(user=self.admin)
        response = self.client.post(
            self.list_url,
            self.enrollment_data(class_section=self.other_class_section.id),
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('class_section', response.data)

    def test_inactive_related_records_cannot_be_selected(self):
        inactive_student = Student.objects.create(
            school=self.school_one,
            admission_number='ENR-INACTIVE',
            first_name='Inactive Student',
            active_status=False,
        )
        inactive_year = AcademicYear.objects.create(
            school=self.school_one,
            start_year=2027,
            end_year=2028,
            active_status=False,
        )
        inactive_classroom = ClassRoom.objects.create(
            school=self.school_one,
            class_number=3,
            active_status=False,
        )
        inactive_section = ClassSection.objects.create(
            classroom=self.classroom,
            name='B',
            active_status=False,
        )
        self.client.force_authenticate(user=self.admin)
        cases = (
            ('student', inactive_student.id),
            ('academic_year', inactive_year.id),
            ('classroom', inactive_classroom.id),
            ('class_section', inactive_section.id),
        )
        for field, value in cases:
            with self.subTest(field=field):
                response = self.client.post(
                    self.list_url,
                    self.enrollment_data(**{field: value}),
                    format='json',
                )
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn(field, response.data)

    def test_only_one_active_enrollment_is_allowed_but_history_is_preserved(self):
        self.client.force_authenticate(user=self.admin)
        for historical_status in (
            Enrollment.StatusChoices.TRANSFERRED,
            Enrollment.StatusChoices.COMPLETED,
            Enrollment.StatusChoices.WITHDRAWN,
        ):
            response = self.client.post(
                self.list_url,
                self.enrollment_data(status=historical_status),
                format='json',
            )
            self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

        response = self.client.post(
            self.list_url,
            self.enrollment_data(status=Enrollment.StatusChoices.ACTIVE),
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

        duplicate_response = self.client.post(
            self.list_url,
            self.enrollment_data(status=Enrollment.StatusChoices.ACTIVE),
            format='json',
        )
        self.assertEqual(duplicate_response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('student', duplicate_response.data)
        self.assertEqual(
            Enrollment.objects.filter(student=self.student, academic_year=self.academic_year).count(),
            4,
        )

    def test_transferred_enrollment_allows_a_new_active_enrollment(self):
        active_enrollment = self.create_enrollment()
        self.client.force_authenticate(user=self.admin)
        detail_url = reverse('enrollment-detail', args=[active_enrollment.pk])

        response = self.client.patch(detail_url, {'status': 'transferred'}, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        response = self.client.post(
            self.list_url,
            self.enrollment_data(classroom=self.other_classroom.id,
                                 class_section=self.other_class_section.id),
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data['status'], 'active')

    def test_start_and_end_dates_are_validated(self):
        self.client.force_authenticate(user=self.admin)
        response = self.client.post(
            self.list_url,
            self.enrollment_data(start_date='2026-06-10', end_date='2026-06-09'),
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('end_date', response.data)

        enrollment = self.create_enrollment()
        response = self.client.patch(
            reverse('enrollment-detail', args=[enrollment.pk]),
            {'end_date': '2026-05-31'},
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('end_date', response.data)

    def test_enrollment_can_be_updated_and_soft_deleted(self):
        enrollment = self.create_enrollment()
        self.client.force_authenticate(user=self.admin)
        detail_url = reverse('enrollment-detail', args=[enrollment.pk])

        response = self.client.patch(detail_url, {
            'classroom': self.other_classroom.id,
            'class_section': self.other_class_section.id,
            'end_date': '2027-01-01',
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        response = self.client.delete(detail_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        enrollment.refresh_from_db()
        self.assertFalse(enrollment.active_status)
        self.assertEqual(enrollment.status, Enrollment.StatusChoices.WITHDRAWN)
        self.assertEqual(enrollment.end_date.isoformat(), '2027-01-01')
        self.assertEqual(Enrollment.objects.filter(pk=enrollment.pk).count(), 1)
        self.assertEqual(self.client.get(self.list_url).data, [])

    def test_deleting_active_enrollment_releases_active_slot_and_preserves_history(self):
        enrollment = self.create_enrollment()
        self.client.force_authenticate(user=self.admin)

        response = self.client.delete(reverse('enrollment-detail', args=[enrollment.pk]))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        enrollment.refresh_from_db()
        self.assertFalse(enrollment.active_status)
        self.assertEqual(enrollment.status, Enrollment.StatusChoices.WITHDRAWN)
        self.assertEqual(enrollment.end_date, timezone.localdate())
        self.assertEqual(Enrollment.objects.filter(pk=enrollment.pk).count(), 1)

        response = self.client.post(self.list_url, self.enrollment_data(), format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data['status'], Enrollment.StatusChoices.ACTIVE)
        self.assertEqual(
            Enrollment.objects.filter(student=self.student, academic_year=self.academic_year).count(),
            2,
        )

    def test_deactivating_historical_enrollments_preserves_status(self):
        self.client.force_authenticate(user=self.admin)
        for enrollment_status in (
            Enrollment.StatusChoices.TRANSFERRED,
            Enrollment.StatusChoices.COMPLETED,
        ):
            enrollment = self.create_enrollment(
                status=enrollment_status,
                end_date='2026-12-01',
            )
            response = self.client.delete(reverse('enrollment-detail', args=[enrollment.pk]))

            self.assertEqual(response.status_code, status.HTTP_200_OK)
            enrollment.refresh_from_db()
            self.assertFalse(enrollment.active_status)
            self.assertEqual(enrollment.status, enrollment_status)
            self.assertEqual(enrollment.end_date.isoformat(), '2026-12-01')

    def test_non_admin_roles_and_inactive_schools_are_denied(self):
        for user in (self.student_user, self.teacher_user):
            with self.subTest(user=user.username):
                self.client.force_authenticate(user=user)
                self.assertEqual(self.client.get(self.list_url).status_code, status.HTTP_403_FORBIDDEN)

        inactive_school = SchoolProfile.objects.create(
            name='Inactive Enrollment API School',
            address='Address',
            phone='9292929292',
            email='inactive-enrollment-api@example.com',
            active_status=False,
        )
        inactive_admin = User.objects.create_user(
            username='inactive_enrollment_api_admin',
            email='inactive-enrollment-api-admin@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.SCHOOL_ADMIN,
            school=inactive_school,
        )
        self.client.force_authenticate(user=inactive_admin)
        self.assertEqual(self.client.get(self.list_url).status_code, status.HTTP_403_FORBIDDEN)


class AttendanceAPITests(APITestCase):
    def setUp(self):
        self.school_one = SchoolProfile.objects.create(
            name='Attendance API School One',
            address='Address One',
            phone='9393939393',
            email='attendance-api-one@example.com',
        )
        self.school_two = SchoolProfile.objects.create(
            name='Attendance API School Two',
            address='Address Two',
            phone='9494949494',
            email='attendance-api-two@example.com',
        )
        self.admin = User.objects.create_user(
            username='attendance_api_admin',
            email='attendance-api-admin@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.SCHOOL_ADMIN,
            school=self.school_one,
        )
        self.teacher = User.objects.create_user(
            username='attendance_api_teacher',
            email='attendance-api-teacher@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.TEACHER,
            school=self.school_one,
        )
        self.other_teacher = User.objects.create_user(
            username='attendance_api_other_teacher',
            email='attendance-api-other-teacher@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.TEACHER,
            school=self.school_one,
        )
        self.student_user = User.objects.create_user(
            username='attendance_api_student',
            email='attendance-api-student@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.STUDENT,
            school=self.school_one,
        )
        self.student = Student.objects.create(
            school=self.school_one,
            admission_number='ATT-001',
            first_name='Attendance Student',
        )
        self.other_student = Student.objects.create(
            school=self.school_one,
            admission_number='ATT-002',
            first_name='Second Student',
        )
        self.other_school_student = Student.objects.create(
            school=self.school_two,
            admission_number='ATT-001',
            first_name='Other School Student',
        )
        self.academic_year = AcademicYear.objects.create(
            school=self.school_one,
            start_year=2026,
            end_year=2027,
        )
        self.second_academic_year = AcademicYear.objects.create(
            school=self.school_one,
            start_year=2027,
            end_year=2028,
        )
        self.other_school_academic_year = AcademicYear.objects.create(
            school=self.school_two,
            start_year=2026,
            end_year=2027,
        )
        self.classroom = ClassRoom.objects.create(school=self.school_one, class_number=1)
        self.second_classroom = ClassRoom.objects.create(school=self.school_one, class_number=2)
        self.other_school_classroom = ClassRoom.objects.create(
            school=self.school_two,
            class_number=1,
        )
        self.section = ClassSection.objects.create(classroom=self.classroom, name='A')
        self.second_classroom_section = ClassSection.objects.create(
            classroom=self.second_classroom,
            name='A',
        )
        self.other_school_section = ClassSection.objects.create(
            classroom=self.other_school_classroom,
            name='A',
        )
        self.subject = Subject.objects.create(
            school=self.school_one, code='ATT-MATH', name='Attendance Mathematics',
        )
        self.period = PeriodTiming.objects.create(
            school=self.school_one, period_number=1, name='Attendance Period',
            start_time='09:00', end_time='10:00',
        )
        TimetableEntry.objects.create(
            academic_year=self.academic_year,
            class_section=self.section,
            subject=self.subject,
            teacher=self.teacher,
            day_of_week=0,
            period=self.period,
        )
        self.attendance_date = timezone.localdate()
        enrollment_start = self.attendance_date - timezone.timedelta(days=10)
        self.enrollment = Enrollment.objects.create(
            student=self.student,
            academic_year=self.academic_year,
            classroom=self.classroom,
            class_section=self.section,
            start_date=enrollment_start,
        )
        self.other_enrollment = Enrollment.objects.create(
            student=self.other_student,
            academic_year=self.academic_year,
            classroom=self.classroom,
            class_section=self.section,
            start_date=enrollment_start,
        )
        self.other_school_enrollment = Enrollment.objects.create(
            student=self.other_school_student,
            academic_year=self.other_school_academic_year,
            classroom=self.other_school_classroom,
            class_section=self.other_school_section,
            start_date=enrollment_start,
        )
        self.list_url = reverse('attendance-list-create')
        self.bulk_url = reverse('attendance-bulk-create')

    def attendance_data(self, **overrides):
        data = {
            'enrollment': self.enrollment.id,
            'attendance_date': self.attendance_date.isoformat(),
            'status': AttendanceRecord.StatusChoices.PRESENT,
            'remarks': '',
        }
        data.update(overrides)
        return data

    def post_attendance(self, **overrides):
        self.client.force_authenticate(user=self.admin)
        return self.client.post(self.list_url, self.attendance_data(**overrides), format='json')

    def test_admin_can_create_and_list_attendance_with_initial_audit(self):
        self.client.force_authenticate(user=self.admin)
        response = self.client.post(
            self.list_url,
            self.attendance_data(school=self.school_two.id, marked_by=self.student_user.id),
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        attendance = AttendanceRecord.objects.get(pk=response.data['id'])
        self.assertEqual(attendance.enrollment, self.enrollment)
        self.assertEqual(attendance.marked_by, self.admin)
        self.assertNotIn('school', response.data)

        audit = AttendanceAudit.objects.get(attendance=attendance)
        self.assertIsNone(audit.old_status)
        self.assertEqual(audit.new_status, AttendanceRecord.StatusChoices.PRESENT)
        self.assertEqual(audit.changed_by, self.admin)

        list_response = self.client.get(self.list_url)
        self.assertEqual(list_response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(list_response.data), 1)

    def test_attendance_queries_are_isolated_by_student_school(self):
        other_school_attendance = AttendanceRecord.objects.create(
            enrollment=self.other_school_enrollment,
            attendance_date=self.attendance_date,
            status=AttendanceRecord.StatusChoices.PRESENT,
        )
        self.client.force_authenticate(user=self.admin)
        detail_url = reverse('attendance-detail', args=[other_school_attendance.pk])

        self.assertEqual(self.client.get(self.list_url).data, [])
        self.assertEqual(self.client.get(detail_url).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(
            self.client.post(
                self.list_url,
                self.attendance_data(enrollment=self.other_school_enrollment.id),
                format='json',
            ).status_code,
            status.HTTP_400_BAD_REQUEST,
        )

    def test_inactive_enrollment_cannot_be_selected(self):
        self.enrollment.status = Enrollment.StatusChoices.TRANSFERRED
        self.enrollment.save(update_fields=['status'])

        response = self.post_attendance()

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('enrollment', response.data)

    def test_attendance_date_must_fit_enrollment_dates_and_not_be_future(self):
        self.client.force_authenticate(user=self.admin)
        self.enrollment.start_date = self.attendance_date + timezone.timedelta(days=1)
        self.enrollment.save(update_fields=['start_date'])
        before_start = self.client.post(self.list_url, self.attendance_data(), format='json')
        self.assertEqual(before_start.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('attendance_date', before_start.data)

        self.enrollment.start_date = self.attendance_date - timezone.timedelta(days=10)
        self.enrollment.end_date = self.attendance_date - timezone.timedelta(days=1)
        self.enrollment.save(update_fields=['start_date', 'end_date'])
        after_end = self.client.post(self.list_url, self.attendance_data(), format='json')
        self.assertEqual(after_end.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('attendance_date', after_end.data)

        self.enrollment.end_date = None
        self.enrollment.save(update_fields=['end_date'])
        future = self.client.post(
            self.list_url,
            self.attendance_data(
                attendance_date=(self.attendance_date + timezone.timedelta(days=1)).isoformat(),
            ),
            format='json',
        )
        self.assertEqual(future.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('attendance_date', future.data)

    def test_duplicate_attendance_for_same_enrollment_and_date_is_rejected(self):
        self.client.force_authenticate(user=self.admin)
        first = self.client.post(self.list_url, self.attendance_data(), format='json')
        duplicate = self.client.post(self.list_url, self.attendance_data(), format='json')

        self.assertEqual(first.status_code, status.HTTP_201_CREATED, first.data)
        self.assertEqual(duplicate.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('attendance_date', duplicate.data)
        self.assertEqual(AttendanceRecord.objects.filter(enrollment=self.enrollment).count(), 1)

    def test_status_correction_requires_reason_and_creates_audit_history(self):
        created = self.post_attendance()
        self.assertEqual(created.status_code, status.HTTP_201_CREATED, created.data)
        detail_url = reverse('attendance-detail', args=[created.data['id']])
        attendance = AttendanceRecord.objects.get(pk=created.data['id'])

        missing_reason = self.client.patch(
            detail_url,
            {'status': AttendanceRecord.StatusChoices.ABSENT},
            format='json',
        )
        self.assertEqual(missing_reason.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('reason', missing_reason.data)
        self.assertEqual(AttendanceAudit.objects.filter(attendance=attendance).count(), 1)

        corrected = self.client.patch(
            detail_url,
            {
                'status': AttendanceRecord.StatusChoices.ABSENT,
                'remarks': 'Corrected after review',
                'reason': 'Teacher submitted a correction',
            },
            format='json',
        )
        self.assertEqual(corrected.status_code, status.HTTP_200_OK, corrected.data)
        attendance.refresh_from_db()
        self.assertEqual(attendance.status, AttendanceRecord.StatusChoices.ABSENT)
        self.assertEqual(attendance.remarks, 'Corrected after review')

        audit = AttendanceAudit.objects.filter(attendance=attendance).order_by('-id').first()
        self.assertEqual(audit.old_status, AttendanceRecord.StatusChoices.PRESENT)
        self.assertEqual(audit.new_status, AttendanceRecord.StatusChoices.ABSENT)
        self.assertEqual(audit.changed_by, self.admin)
        self.assertEqual(audit.reason, 'Teacher submitted a correction')

    def test_unchanged_status_does_not_add_audit_and_enrollment_cannot_change(self):
        created = self.post_attendance()
        self.assertEqual(created.status_code, status.HTTP_201_CREATED, created.data)
        detail_url = reverse('attendance-detail', args=[created.data['id']])

        unchanged = self.client.patch(
            detail_url,
            {'status': AttendanceRecord.StatusChoices.PRESENT, 'remarks': 'Updated note'},
            format='json',
        )
        self.assertEqual(unchanged.status_code, status.HTTP_200_OK, unchanged.data)
        self.assertEqual(AttendanceAudit.objects.count(), 1)

        reassignment = self.client.patch(
            detail_url,
            {'enrollment': self.other_enrollment.id},
            format='json',
        )
        self.assertEqual(reassignment.status_code, status.HTTP_400_BAD_REQUEST)
        attendance = AttendanceRecord.objects.get(pk=created.data['id'])
        self.assertEqual(attendance.enrollment, self.enrollment)

    def test_non_admin_roles_are_denied_and_put_delete_are_not_available(self):
        self.client.force_authenticate(user=self.student_user)
        self.assertEqual(self.client.get(self.list_url).status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            self.client.post(self.list_url, self.attendance_data(), format='json').status_code,
            status.HTTP_403_FORBIDDEN,
        )

        self.client.force_authenticate(user=self.admin)
        created = self.client.post(self.list_url, self.attendance_data(), format='json')
        detail_url = reverse('attendance-detail', args=[created.data['id']])
        self.assertEqual(self.client.put(detail_url, {}, format='json').status_code, status.HTTP_405_METHOD_NOT_ALLOWED)
        self.assertEqual(self.client.delete(detail_url).status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    def test_teacher_can_view_only_attendance_for_assigned_sections(self):
        assigned = AttendanceRecord.objects.create(
            enrollment=self.enrollment,
            attendance_date=self.attendance_date,
            status=AttendanceRecord.StatusChoices.PRESENT,
        )
        unassigned = AttendanceRecord.objects.create(
            enrollment=self.other_school_enrollment,
            attendance_date=self.attendance_date,
            status=AttendanceRecord.StatusChoices.ABSENT,
        )
        self.client.force_authenticate(user=self.teacher)
        response = self.client.get(self.list_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([item['id'] for item in response.data], [assigned.pk])
        self.assertEqual(
            self.client.get(reverse('attendance-detail', args=[assigned.pk])).status_code,
            status.HTTP_200_OK,
        )
        self.assertEqual(
            self.client.get(reverse('attendance-detail', args=[unassigned.pk])).status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(
            self.client.get(reverse('attendance-report-daily'), {'attendance_date': self.attendance_date.isoformat()}).status_code,
            status.HTTP_403_FORBIDDEN,
        )

    def test_teacher_can_mark_and_correct_attendance_with_audit_records(self):
        self.client.force_authenticate(user=self.teacher)
        created = self.client.post(self.list_url, self.attendance_data(), format='json')
        self.assertEqual(created.status_code, status.HTTP_201_CREATED, created.data)
        attendance = AttendanceRecord.objects.get(pk=created.data['id'])
        self.assertEqual(attendance.marked_by, self.teacher)
        initial_audit = AttendanceAudit.objects.get(attendance=attendance)
        self.assertIsNone(initial_audit.old_status)
        self.assertEqual(initial_audit.new_status, AttendanceRecord.StatusChoices.PRESENT)
        self.assertEqual(initial_audit.changed_by, self.teacher)

        corrected = self.client.patch(
            reverse('attendance-detail', args=[attendance.pk]),
            {'status': AttendanceRecord.StatusChoices.ABSENT, 'reason': 'Teacher verified the roll.'},
            format='json',
        )
        self.assertEqual(corrected.status_code, status.HTTP_200_OK, corrected.data)
        attendance.refresh_from_db()
        self.assertEqual(attendance.status, AttendanceRecord.StatusChoices.ABSENT)
        correction_audit = AttendanceAudit.objects.filter(attendance=attendance).order_by('-id').first()
        self.assertEqual(correction_audit.old_status, AttendanceRecord.StatusChoices.PRESENT)
        self.assertEqual(correction_audit.new_status, AttendanceRecord.StatusChoices.ABSENT)
        self.assertEqual(correction_audit.changed_by, self.teacher)
        self.assertEqual(correction_audit.reason, 'Teacher verified the roll.')

    def test_teacher_cannot_mark_attendance_for_unassigned_or_other_school_sections(self):
        second_section_enrollment = Enrollment.objects.create(
            student=self.other_student,
            academic_year=self.second_academic_year,
            classroom=self.second_classroom,
            class_section=self.second_classroom_section,
            start_date=self.attendance_date - timezone.timedelta(days=10),
        )
        self.client.force_authenticate(user=self.teacher)
        unassigned = self.client.post(
            self.list_url,
            self.attendance_data(enrollment=second_section_enrollment.pk),
            format='json',
        )
        self.assertEqual(unassigned.status_code, status.HTTP_400_BAD_REQUEST)
        cross_school = self.client.post(
            self.list_url,
            self.attendance_data(enrollment=self.other_school_enrollment.pk),
            format='json',
        )
        self.assertEqual(cross_school.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(AttendanceRecord.objects.count(), 0)

        other_assignment = TimetableEntry.objects.create(
            academic_year=self.academic_year,
            class_section=self.second_classroom_section,
            subject=self.subject,
            teacher=self.other_teacher,
            day_of_week=1,
            period=self.period,
        )
        self.assertIsNotNone(other_assignment.pk)
        self.assertEqual(
            self.client.get(reverse('attendance-list-create')).data,
            [],
        )

    def test_teacher_bulk_attendance_is_atomic_and_audited(self):
        self.client.force_authenticate(user=self.teacher)
        response = self.client.post(self.bulk_url, self.bulk_data(), format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data['marked_count'], 2)
        self.assertEqual(AttendanceRecord.objects.filter(marked_by=self.teacher).count(), 2)
        self.assertEqual(AttendanceAudit.objects.filter(
            attendance__marked_by=self.teacher,
            old_status__isnull=True,
            changed_by=self.teacher,
        ).count(), 2)

        self.setUp_unassigned_bulk_enrollment()
        self.assertEqual(AttendanceRecord.objects.filter(marked_by=self.teacher).count(), 2)

    def setUp_unassigned_bulk_enrollment(self):
        payload = {
            'attendance_date': self.attendance_date.isoformat(),
            'classroom': self.other_school_classroom.pk,
            'class_section': self.other_school_section.pk,
            'academic_year': self.other_school_academic_year.pk,
            'attendance_records': [{
                'enrollment': self.other_school_enrollment.pk,
                'status': AttendanceRecord.StatusChoices.PRESENT,
            }],
        }
        rejected = self.client.post(self.bulk_url, payload, format='json')
        self.assertEqual(rejected.status_code, status.HTTP_400_BAD_REQUEST)

    def test_inactive_teacher_and_school_are_denied_attendance_access(self):
        inactive_teacher = User.objects.create_user(
            username='attendance_api_inactive_teacher',
            email='attendance-api-inactive-teacher@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.TEACHER,
            school=self.school_one,
            is_active=False,
        )
        self.client.force_authenticate(user=inactive_teacher)
        self.assertEqual(self.client.get(self.list_url).status_code, status.HTTP_403_FORBIDDEN)

        self.school_one.active_status = False
        self.school_one.save(update_fields=['active_status', 'updated_at'])
        self.client.force_authenticate(user=self.teacher)
        self.assertEqual(self.client.get(self.list_url).status_code, status.HTTP_403_FORBIDDEN)

    def bulk_data(self, **overrides):
        data = {
            'attendance_date': self.attendance_date.isoformat(),
            'classroom': self.classroom.id,
            'class_section': self.section.id,
            'academic_year': self.academic_year.id,
            'attendance_records': [
                {
                    'enrollment': self.enrollment.id,
                    'status': AttendanceRecord.StatusChoices.PRESENT,
                },
                {
                    'enrollment': self.other_enrollment.id,
                    'status': AttendanceRecord.StatusChoices.LATE,
                    'remarks': 'Arrived after the bell',
                },
            ],
        }
        data.update(overrides)
        return data

    def test_bulk_marking_creates_all_records_and_audits(self):
        self.client.force_authenticate(user=self.admin)

        response = self.client.post(self.bulk_url, self.bulk_data(), format='json')

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data['marked_count'], 2)
        self.assertEqual(len(response.data['attendance_records']), 2)
        attendance_records = list(AttendanceRecord.objects.filter(
            enrollment__in=[self.enrollment, self.other_enrollment],
            attendance_date=self.attendance_date,
        ))
        self.assertEqual(len(attendance_records), 2)
        self.assertTrue(all(record.marked_by == self.admin for record in attendance_records))
        self.assertEqual(AttendanceAudit.objects.filter(
            attendance__in=attendance_records,
            old_status__isnull=True,
            changed_by=self.admin,
        ).count(), 2)

    def test_bulk_request_rejects_enrollment_from_another_school(self):
        self.client.force_authenticate(user=self.admin)
        payload = self.bulk_data(attendance_records=[{
            'enrollment': self.other_school_enrollment.id,
            'status': AttendanceRecord.StatusChoices.PRESENT,
        }])

        response = self.client.post(self.bulk_url, payload, format='json')

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('attendance_records', response.data)
        self.assertEqual(AttendanceRecord.objects.count(), 0)

    def test_bulk_request_rejects_classroom_section_and_year_mismatches(self):
        self.client.force_authenticate(user=self.admin)
        mismatch_cases = (
            {'class_section': self.second_classroom_section.id},
            {'academic_year': self.second_academic_year.id},
        )

        for changes in mismatch_cases:
            with self.subTest(changes=changes):
                response = self.client.post(
                    self.bulk_url,
                    self.bulk_data(**changes),
                    format='json',
                )
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertEqual(AttendanceRecord.objects.count(), 0)

    def test_bulk_request_rejects_inactive_enrollments_and_duplicate_ids(self):
        self.client.force_authenticate(user=self.admin)
        self.other_enrollment.status = Enrollment.StatusChoices.TRANSFERRED
        self.other_enrollment.save(update_fields=['status'])
        inactive_response = self.client.post(self.bulk_url, self.bulk_data(), format='json')
        self.assertEqual(inactive_response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(AttendanceRecord.objects.count(), 0)

        duplicate_records = [
            {'enrollment': self.enrollment.id, 'status': AttendanceRecord.StatusChoices.PRESENT},
            {'enrollment': self.enrollment.id, 'status': AttendanceRecord.StatusChoices.ABSENT},
        ]
        duplicate_response = self.client.post(
            self.bulk_url,
            self.bulk_data(attendance_records=duplicate_records),
            format='json',
        )
        self.assertEqual(duplicate_response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('attendance_records', duplicate_response.data)
        self.assertEqual(AttendanceRecord.objects.count(), 0)

    def test_bulk_request_rejects_existing_attendance_for_date(self):
        AttendanceRecord.objects.create(
            enrollment=self.enrollment,
            attendance_date=self.attendance_date,
            status=AttendanceRecord.StatusChoices.PRESENT,
        )
        self.client.force_authenticate(user=self.admin)

        response = self.client.post(self.bulk_url, self.bulk_data(), format='json')

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(AttendanceRecord.objects.count(), 1)
        self.assertEqual(AttendanceAudit.objects.count(), 0)

    def test_bulk_request_validates_future_and_enrollment_boundary_dates(self):
        self.client.force_authenticate(user=self.admin)
        future = self.client.post(
            self.bulk_url,
            self.bulk_data(attendance_date=(self.attendance_date + timezone.timedelta(days=1)).isoformat()),
            format='json',
        )
        self.assertEqual(future.status_code, status.HTTP_400_BAD_REQUEST)

        self.enrollment.start_date = self.attendance_date + timezone.timedelta(days=1)
        self.enrollment.save(update_fields=['start_date'])
        before_start = self.client.post(
            self.bulk_url,
            self.bulk_data(attendance_records=[{
                'enrollment': self.enrollment.id,
                'status': AttendanceRecord.StatusChoices.PRESENT,
            }]),
            format='json',
        )
        self.assertEqual(before_start.status_code, status.HTTP_400_BAD_REQUEST)

        self.enrollment.start_date = self.attendance_date - timezone.timedelta(days=10)
        self.enrollment.end_date = self.attendance_date - timezone.timedelta(days=1)
        self.enrollment.save(update_fields=['start_date', 'end_date'])
        after_end = self.client.post(
            self.bulk_url,
            self.bulk_data(attendance_records=[{
                'enrollment': self.enrollment.id,
                'status': AttendanceRecord.StatusChoices.PRESENT,
            }]),
            format='json',
        )
        self.assertEqual(after_end.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(AttendanceRecord.objects.count(), 0)

    def test_audit_write_failure_rolls_back_all_bulk_attendance_records(self):
        self.client.force_authenticate(user=self.admin)
        with patch(
            'utilities.views.AttendanceAudit.objects.bulk_create',
            side_effect=IntegrityError('simulated audit failure'),
        ):
            response = self.client.post(self.bulk_url, self.bulk_data(), format='json')

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(AttendanceRecord.objects.count(), 0)
        self.assertEqual(AttendanceAudit.objects.count(), 0)

    def test_non_admin_cannot_submit_bulk_attendance(self):
        self.client.force_authenticate(user=self.student_user)

        response = self.client.post(self.bulk_url, self.bulk_data(), format='json')

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class AttendanceReportsAPITests(APITestCase):
    def setUp(self):
        self.school_one = SchoolProfile.objects.create(
            name='Attendance Reports School One',
            address='Address One',
            phone='9595959595',
            email='attendance-reports-one@example.com',
        )
        self.school_two = SchoolProfile.objects.create(
            name='Attendance Reports School Two',
            address='Address Two',
            phone='9696969696',
            email='attendance-reports-two@example.com',
        )
        self.admin = User.objects.create_user(
            username='attendance_reports_admin',
            email='attendance-reports-admin@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.SCHOOL_ADMIN,
            school=self.school_one,
        )
        self.teacher = User.objects.create_user(
            username='attendance_reports_teacher',
            email='attendance-reports-teacher@example.com',
            password='StrongTestPassword123!',
            role=RoleChoices.TEACHER,
            school=self.school_one,
        )
        self.today = timezone.localdate()
        self.month_start = self.today.replace(day=1)
        self.academic_year = AcademicYear.objects.create(
            school=self.school_one,
            start_year=self.today.year,
            end_year=self.today.year + 1,
        )
        self.other_school_academic_year = AcademicYear.objects.create(
            school=self.school_two,
            start_year=self.today.year,
            end_year=self.today.year + 1,
        )
        self.classroom = ClassRoom.objects.create(school=self.school_one, class_number=1)
        self.other_classroom = ClassRoom.objects.create(school=self.school_one, class_number=2)
        self.other_school_classroom = ClassRoom.objects.create(
            school=self.school_two,
            class_number=1,
        )
        self.section = ClassSection.objects.create(classroom=self.classroom, name='A')
        self.other_section = ClassSection.objects.create(classroom=self.other_classroom, name='B')
        self.other_school_section = ClassSection.objects.create(
            classroom=self.other_school_classroom,
            name='A',
        )
        self.students = [
            Student.objects.create(
                school=self.school_one,
                admission_number=f'RPT-{index:03}',
                first_name=f'Report Student {index}',
            )
            for index in range(1, 6)
        ]
        self.other_school_student = Student.objects.create(
            school=self.school_two,
            admission_number='RPT-001',
            first_name='Other School Student',
        )
        self.enrollments = [
            Enrollment.objects.create(
                student=student,
                academic_year=self.academic_year,
                classroom=self.classroom,
                class_section=self.section,
                start_date=self.month_start,
            )
            for student in self.students[:4]
        ]
        self.second_class_enrollment = Enrollment.objects.create(
            student=self.students[4],
            academic_year=self.academic_year,
            classroom=self.other_classroom,
            class_section=self.other_section,
            start_date=self.month_start,
        )
        self.other_school_enrollment = Enrollment.objects.create(
            student=self.other_school_student,
            academic_year=self.other_school_academic_year,
            classroom=self.other_school_classroom,
            class_section=self.other_school_section,
            start_date=self.month_start,
        )
        self.daily_statuses = (
            AttendanceRecord.StatusChoices.PRESENT,
            AttendanceRecord.StatusChoices.ABSENT,
            AttendanceRecord.StatusChoices.LATE,
            AttendanceRecord.StatusChoices.HALF_DAY,
        )
        self.daily_records = [
            self.create_attendance(enrollment, self.today, attendance_status)
            for enrollment, attendance_status in zip(self.enrollments, self.daily_statuses)
        ]
        self.create_attendance(
            self.second_class_enrollment,
            self.today,
            AttendanceRecord.StatusChoices.ABSENT,
        )
        self.create_attendance(
            self.other_school_enrollment,
            self.today,
            AttendanceRecord.StatusChoices.PRESENT,
        )
        self.inactive_enrollment = Enrollment.objects.create(
            student=self.students[4],
            academic_year=AcademicYear.objects.create(
                school=self.school_one,
                start_year=self.today.year + 1,
                end_year=self.today.year + 2,
            ),
            classroom=self.classroom,
            class_section=self.section,
            start_date=self.month_start,
        )
        self.inactive_attendance = self.create_attendance(
            self.inactive_enrollment,
            self.today,
            AttendanceRecord.StatusChoices.PRESENT,
            active_status=False,
        )

        # A transferred historical enrollment has a duplicate student/date mark.
        # Report queries should select the record from the later placement once.
        self.historical_enrollment = Enrollment.objects.create(
            student=self.students[0],
            academic_year=self.academic_year,
            classroom=self.classroom,
            class_section=self.section,
            start_date=self.month_start - timezone.timedelta(days=10),
            status=Enrollment.StatusChoices.TRANSFERRED,
        )
        self.historical_duplicate = self.create_attendance(
            self.historical_enrollment,
            self.today,
            AttendanceRecord.StatusChoices.ABSENT,
        )
        self.secondary_date = self.month_start if self.month_start != self.today else None
        if self.secondary_date is not None:
            self.create_attendance(
                self.enrollments[0],
                self.secondary_date,
                AttendanceRecord.StatusChoices.PRESENT,
            )

        self.client.force_authenticate(user=self.admin)

    def create_attendance(self, enrollment, attendance_date, attendance_status, **kwargs):
        return AttendanceRecord.objects.create(
            enrollment=enrollment,
            attendance_date=attendance_date,
            status=attendance_status,
            **kwargs,
        )

    def daily_url(self, **query):
        return reverse('attendance-report-daily')

    def class_url(self, **query):
        return reverse('attendance-report-class')

    def test_daily_summary_counts_unique_students_and_calculates_weighted_percentage(self):
        response = self.client.get(
            self.daily_url(),
            {'attendance_date': self.today.isoformat()},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data['total_marked'], 5)
        self.assertEqual(response.data['present'], 1)
        self.assertEqual(response.data['absent'], 2)
        self.assertEqual(response.data['late'], 1)
        self.assertEqual(response.data['half_day'], 1)
        self.assertEqual(response.data['attendance_percentage'], 50.0)

    def test_class_report_returns_placement_students_and_statistics(self):
        response = self.client.get(self.class_url(), {
            'academic_year': self.academic_year.pk,
            'classroom': self.classroom.pk,
            'class_section': self.section.pk,
            'attendance_date': self.today.isoformat(),
        })

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data['statistics']['total_marked'], 4)
        self.assertEqual(response.data['statistics']['attendance_percentage'], 62.5)
        self.assertEqual(len(response.data['students']), 4)
        self.assertEqual(
            {row['status'] for row in response.data['students']},
            set(self.daily_statuses),
        )

    def test_student_history_is_school_scoped_and_deduplicates_dates(self):
        response = self.client.get(reverse(
            'attendance-report-student',
            args=[self.students[0].pk],
        ))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data['statistics']['total_marked'], 2 if self.secondary_date else 1)
        self.assertNotIn(self.historical_duplicate.pk, {
            row['attendance_id'] for row in response.data['attendance_records']
        })

        other_school_response = self.client.get(reverse(
            'attendance-report-student',
            args=[self.other_school_student.pk],
        ))
        self.assertEqual(other_school_response.status_code, status.HTTP_404_NOT_FOUND)

    def test_monthly_summary_and_optional_class_filters(self):
        query = {'month': self.today.month, 'year': self.today.year}
        response = self.client.get(reverse('attendance-report-monthly'), query)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        expected_class_rows = 5 if self.secondary_date else 4
        self.assertEqual(response.data['total_marked'], expected_class_rows + 1)

        filtered = self.client.get(reverse('attendance-report-monthly'), {
            **query,
            'classroom': self.classroom.pk,
            'class_section': self.section.pk,
        })
        self.assertEqual(filtered.status_code, status.HTTP_200_OK, filtered.data)
        self.assertEqual(filtered.data['total_marked'], expected_class_rows)
        self.assertEqual(
            filtered.data['attendance_percentage'],
            70.0 if self.secondary_date else 62.5,
        )

    def test_invalid_dates_filters_and_cross_school_placements_are_rejected(self):
        invalid_daily = self.client.get(self.daily_url(), {'attendance_date': 'not-a-date'})
        self.assertEqual(invalid_daily.status_code, status.HTTP_400_BAD_REQUEST)

        invalid_class = self.client.get(self.class_url(), {
            'academic_year': self.academic_year.pk,
            'classroom': self.classroom.pk,
            'class_section': self.other_section.pk,
            'attendance_date': self.today.isoformat(),
        })
        self.assertEqual(invalid_class.status_code, status.HTTP_400_BAD_REQUEST)

        cross_school_class = self.client.get(self.class_url(), {
            'academic_year': self.other_school_academic_year.pk,
            'classroom': self.classroom.pk,
            'class_section': self.section.pk,
            'attendance_date': self.today.isoformat(),
        })
        self.assertEqual(cross_school_class.status_code, status.HTTP_400_BAD_REQUEST)

        invalid_month = self.client.get(reverse('attendance-report-monthly'), {
            'month': 13,
            'year': self.today.year,
        })
        self.assertEqual(invalid_month.status_code, status.HTTP_400_BAD_REQUEST)

        cross_school_month_filter = self.client.get(reverse('attendance-report-monthly'), {
            'month': self.today.month,
            'year': self.today.year,
            'classroom': self.other_school_classroom.pk,
        })
        self.assertEqual(cross_school_month_filter.status_code, status.HTTP_400_BAD_REQUEST)

    def test_inactive_attendance_is_excluded_and_empty_reports_return_zero_statistics(self):
        daily = self.client.get(self.daily_url(), {'attendance_date': self.today.isoformat()})
        self.assertEqual(daily.data['total_marked'], 5)

        empty = self.client.get(self.daily_url(), {
            'attendance_date': (self.today + timezone.timedelta(days=1)).isoformat(),
        })
        self.assertEqual(empty.status_code, status.HTTP_200_OK)
        self.assertEqual(empty.data['total_marked'], 0)
        self.assertEqual(empty.data['attendance_percentage'], 0.0)

    def test_non_admin_roles_cannot_access_attendance_reports(self):
        self.client.force_authenticate(user=self.teacher)
        response = self.client.get(self.daily_url(), {'attendance_date': self.today.isoformat()})
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class SubjectAndPeriodTimingAPITests(APITestCase):
    def setUp(self):
        self.school_one = SchoolProfile.objects.create(
            name='Timetable API School One',
            address='Address One',
            phone='4141414141',
            email='timetable-api-one@example.com',
        )
        self.school_two = SchoolProfile.objects.create(
            name='Timetable API School Two',
            address='Address Two',
            phone='4242424242',
            email='timetable-api-two@example.com',
        )
        self.inactive_school = SchoolProfile.objects.create(
            name='Timetable API Inactive School',
            address='Address Three',
            phone='4343434343',
            email='timetable-api-inactive@example.com',
            active_status=False,
        )
        self.admin_one = self.create_user(
            'timetable_api_admin_one', 'timetable-api-admin-one@example.com', self.school_one,
            RoleChoices.SCHOOL_ADMIN,
        )
        self.admin_two = self.create_user(
            'timetable_api_admin_two', 'timetable-api-admin-two@example.com', self.school_two,
            RoleChoices.SCHOOL_ADMIN,
        )
        self.student = self.create_user(
            'timetable_api_student', 'timetable-api-student@example.com', self.school_one,
            RoleChoices.STUDENT,
        )
        self.inactive_admin = self.create_user(
            'timetable_api_inactive_admin', 'timetable-api-inactive-admin@example.com',
            self.school_one, RoleChoices.SCHOOL_ADMIN, is_active=False,
        )
        self.inactive_school_admin = self.create_user(
            'timetable_api_inactive_school_admin', 'timetable-api-inactive-school-admin@example.com',
            self.inactive_school, RoleChoices.SCHOOL_ADMIN,
        )
        self.subject_list_url = reverse('subject-list-create')
        self.period_list_url = reverse('period-timing-list-create')

    def create_user(self, username, email, school, role, **kwargs):
        return User.objects.create_user(
            username=username,
            email=email,
            password='StrongTestPassword123!',
            school=school,
            role=role,
            **kwargs,
        )

    def create_subject(self, school, code='MATH', name='Mathematics', **kwargs):
        return Subject.objects.create(school=school, code=code, name=name, **kwargs)

    def create_period(self, school, period_number=1, name=None, start_time='09:00', end_time='09:45', **kwargs):
        return PeriodTiming.objects.create(
            school=school,
            period_number=period_number,
            name=name or f'Period {period_number}',
            start_time=start_time,
            end_time=end_time,
            **kwargs,
        )

    def test_only_authenticated_active_school_admins_can_access_both_apis(self):
        for url in (self.subject_list_url, self.period_list_url):
            response = self.client.get(url)
            self.assertIn(response.status_code, (
                status.HTTP_401_UNAUTHORIZED,
                status.HTTP_403_FORBIDDEN,
            ))

        for user in (self.student, self.inactive_admin, self.inactive_school_admin):
            with self.subTest(user=user.username):
                self.client.force_authenticate(user=user)
                for url in (self.subject_list_url, self.period_list_url):
                    self.assertEqual(
                        self.client.get(url).status_code,
                        status.HTTP_403_FORBIDDEN,
                    )

    def test_subject_create_retrieve_patch_normalization_school_and_soft_deactivation(self):
        self.client.force_authenticate(user=self.admin_one)
        response = self.client.post(self.subject_list_url, {
            'code': '  sci  ',
            'name': ' Science ',
            'description': 'Core subject',
            'school': self.school_two.pk,
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        subject_id = response.data['id']
        self.assertEqual(response.data['code'], 'SCI')
        self.assertEqual(response.data['name'], 'Science')
        self.assertEqual(response.data['school'], self.school_one.pk)

        detail_url = reverse('subject-detail', args=[subject_id])
        self.assertEqual(self.client.get(detail_url).status_code, status.HTTP_200_OK)
        response = self.client.patch(detail_url, {
            'name': ' Science and Technology ',
            'description': 'Updated description',
            'school': self.school_two.pk,
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['name'], 'Science and Technology')
        self.assertEqual(response.data['school'], self.school_one.pk)

        response = self.client.patch(detail_url, {'active_status': False}, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.data['active_status'])
        self.assertEqual(self.client.get(self.subject_list_url).data, [])
        self.assertEqual(self.client.get(detail_url).status_code, status.HTTP_200_OK)

    def test_subject_code_is_normalized_for_duplicate_checks_per_school(self):
        self.client.force_authenticate(user=self.admin_one)
        first = self.client.post(self.subject_list_url, {
            'code': 'math',
            'name': 'Mathematics',
        }, format='json')
        self.assertEqual(first.status_code, status.HTTP_201_CREATED)

        duplicate = self.client.post(self.subject_list_url, {
            'code': ' MATH ',
            'name': 'Another Mathematics',
        }, format='json')
        self.assertEqual(duplicate.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('code', duplicate.data)

        self.client.force_authenticate(user=self.admin_two)
        same_code_other_school = self.client.post(self.subject_list_url, {
            'code': 'math',
            'name': 'Mathematics',
        }, format='json')
        self.assertEqual(same_code_other_school.status_code, status.HTTP_201_CREATED)

    def test_subject_validation_errors_and_cross_school_isolation(self):
        self.client.force_authenticate(user=self.admin_one)
        invalid = self.client.post(self.subject_list_url, {
            'code': '   ',
            'name': '   ',
        }, format='json')
        self.assertEqual(invalid.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('code', invalid.data)
        self.assertIn('name', invalid.data)

        other_subject = self.create_subject(self.school_two)
        self.assertEqual(self.client.get(self.subject_list_url).data, [])
        detail_url = reverse('subject-detail', args=[other_subject.pk])
        self.assertEqual(self.client.get(detail_url).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(
            self.client.patch(detail_url, {'name': 'Leaked'}, format='json').status_code,
            status.HTTP_404_NOT_FOUND,
        )

    def test_period_create_retrieve_patch_school_and_non_instructional_period(self):
        self.client.force_authenticate(user=self.admin_one)
        response = self.client.post(self.period_list_url, {
            'period_number': 1,
            'name': '  Morning break  ',
            'start_time': '09:00',
            'end_time': '09:15',
            'is_instructional': False,
            'school': self.school_two.pk,
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        period_id = response.data['id']
        self.assertEqual(response.data['name'], 'Morning break')
        self.assertFalse(response.data['is_instructional'])
        self.assertEqual(response.data['school'], self.school_one.pk)

        detail_url = reverse('period-timing-detail', args=[period_id])
        self.assertEqual(self.client.get(detail_url).status_code, status.HTTP_200_OK)
        response = self.client.patch(detail_url, {
            'name': '  Recess  ',
            'school': self.school_two.pk,
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['name'], 'Recess')
        self.assertEqual(response.data['school'], self.school_one.pk)

    def test_period_number_and_time_validation_errors(self):
        self.client.force_authenticate(user=self.admin_one)
        for payload, expected_field in (
            ({'period_number': 0, 'name': 'Zero', 'start_time': '08:00', 'end_time': '08:30'}, 'period_number'),
            ({'period_number': 1, 'name': 'Invalid', 'start_time': '08:30', 'end_time': '08:30'}, 'end_time'),
            ({'period_number': 1, 'name': 'Invalid', 'start_time': '09:00', 'end_time': '08:30'}, 'end_time'),
        ):
            with self.subTest(payload=payload):
                response = self.client.post(self.period_list_url, payload, format='json')
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn(expected_field, response.data)

    def test_overlapping_periods_are_rejected_but_adjacent_periods_are_allowed(self):
        self.client.force_authenticate(user=self.admin_one)
        self.create_period(self.school_one)

        overlap = self.client.post(self.period_list_url, {
            'period_number': 2,
            'name': 'Overlap',
            'start_time': '09:30',
            'end_time': '10:00',
        }, format='json')
        self.assertEqual(overlap.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('start_time', overlap.data)

        adjacent = self.client.post(self.period_list_url, {
            'period_number': 2,
            'name': 'Adjacent',
            'start_time': '09:45',
            'end_time': '10:15',
        }, format='json')
        self.assertEqual(adjacent.status_code, status.HTTP_201_CREATED)

        duplicate_number = self.client.post(self.period_list_url, {
            'period_number': 1,
            'name': 'Duplicate number',
            'start_time': '10:15',
            'end_time': '10:45',
        }, format='json')
        self.assertEqual(duplicate_number.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('period_number', duplicate_number.data)

    def test_period_update_excludes_itself_from_overlap_validation(self):
        self.client.force_authenticate(user=self.admin_one)
        period = self.create_period(self.school_one)
        response = self.client.patch(
            reverse('period-timing-detail', args=[period.pk]),
            {'name': 'Updated period'},
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['name'], 'Updated period')

    def test_period_creation_acquires_school_lock_before_validation(self):
        self.client.force_authenticate(user=self.admin_one)
        events = []
        lock_school = _lock_school_for_scheduling
        validate = PeriodTimingSerializer.validate
        clean = PeriodTiming.clean

        def track_lock(school_id):
            events.append('lock')
            return lock_school(school_id)

        def track_validate(serializer, attrs):
            events.append('serializer_validate')
            return validate(serializer, attrs)

        def track_clean(period):
            events.append('model_overlap_validation')
            return clean(period)

        with patch('utilities.views._lock_school_for_scheduling', side_effect=track_lock):
            with patch.object(PeriodTimingSerializer, 'validate', track_validate):
                with patch.object(PeriodTiming, 'clean', track_clean):
                    response = self.client.post(self.period_list_url, {
                        'period_number': 1,
                        'name': 'First period',
                        'start_time': '09:00',
                        'end_time': '09:45',
                    }, format='json')

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertLess(events.index('lock'), events.index('serializer_validate'))
        self.assertLess(events.index('lock'), events.index('model_overlap_validation'))

    def test_period_update_acquires_school_lock_before_overlap_validation(self):
        self.client.force_authenticate(user=self.admin_one)
        period = self.create_period(self.school_one)
        events = []
        lock_school = _lock_school_for_scheduling
        validate = PeriodTimingSerializer.validate
        clean = PeriodTiming.clean

        def track_lock(school_id):
            events.append('lock')
            return lock_school(school_id)

        def track_validate(serializer, attrs):
            events.append('serializer_validate')
            return validate(serializer, attrs)

        def track_clean(period_instance):
            events.append('model_overlap_validation')
            return clean(period_instance)

        with patch('utilities.views._lock_school_for_scheduling', side_effect=track_lock):
            with patch.object(PeriodTimingSerializer, 'validate', track_validate):
                with patch.object(PeriodTiming, 'clean', track_clean):
                    response = self.client.patch(
                        reverse('period-timing-detail', args=[period.pk]),
                        {'start_time': '09:05', 'end_time': '09:50'},
                        format='json',
                    )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertLess(events.index('lock'), events.index('serializer_validate'))
        self.assertLess(events.index('lock'), events.index('model_overlap_validation'))

    def test_period_deactivation_checks_dependencies_after_school_lock(self):
        self.client.force_authenticate(user=self.admin_one)
        period = self.create_period(self.school_one)
        academic_year = AcademicYear.objects.create(
            school=self.school_one,
            start_year=2026,
            end_year=2027,
        )
        classroom = ClassRoom.objects.create(school=self.school_one, class_number=1)
        section = ClassSection.objects.create(classroom=classroom, name='A')
        subject = self.create_subject(self.school_one)
        teacher = self.create_user(
            'period_lock_teacher', 'period-lock-teacher@example.com',
            self.school_one, RoleChoices.TEACHER,
        )
        TimetableEntry.objects.create(
            academic_year=academic_year,
            class_section=section,
            subject=subject,
            teacher=teacher,
            day_of_week=TimetableEntry.DayChoices.MONDAY,
            period=period,
        )
        events = []
        lock_school = _lock_school_for_scheduling
        validate = PeriodTimingSerializer.validate

        def track_lock(school_id):
            events.append('lock')
            return lock_school(school_id)

        def track_validate(serializer, attrs):
            events.append('dependency_validation')
            return validate(serializer, attrs)

        with patch('utilities.views._lock_school_for_scheduling', side_effect=track_lock):
            with patch.object(PeriodTimingSerializer, 'validate', track_validate):
                response = self.client.patch(
                    reverse('period-timing-detail', args=[period.pk]),
                    {'active_status': False},
                    format='json',
                )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('active_status', response.data)
        self.assertLess(events.index('lock'), events.index('dependency_validation'))

    def test_period_deactivation_is_soft_and_blocked_by_active_timetable_entries(self):
        self.client.force_authenticate(user=self.admin_one)
        protected_period = self.create_period(self.school_one)
        academic_year = AcademicYear.objects.create(
            school=self.school_one,
            start_year=2026,
            end_year=2027,
        )
        classroom = ClassRoom.objects.create(school=self.school_one, class_number=1)
        section = ClassSection.objects.create(classroom=classroom, name='A')
        subject = self.create_subject(self.school_one)
        teacher = self.create_user(
            'timetable_api_teacher',
            'timetable-api-teacher@example.com',
            self.school_one,
            RoleChoices.TEACHER,
        )
        TimetableEntry.objects.create(
            academic_year=academic_year,
            class_section=section,
            subject=subject,
            teacher=teacher,
            day_of_week=TimetableEntry.DayChoices.MONDAY,
            period=protected_period,
        )

        blocked = self.client.patch(
            reverse('period-timing-detail', args=[protected_period.pk]),
            {'active_status': False},
            format='json',
        )
        self.assertEqual(blocked.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('active_status', blocked.data)
        protected_period.refresh_from_db()
        self.assertTrue(protected_period.active_status)

        unused_period = self.create_period(
            self.school_one,
            period_number=2,
            start_time='10:00',
            end_time='10:45',
        )
        deactivated = self.client.patch(
            reverse('period-timing-detail', args=[unused_period.pk]),
            {'active_status': False},
            format='json',
        )
        self.assertEqual(deactivated.status_code, status.HTTP_200_OK)
        self.assertFalse(PeriodTiming.objects.get(pk=unused_period.pk).active_status)
        self.assertEqual(len(self.client.get(self.period_list_url).data), 1)

    def test_period_cross_school_isolation_and_unsupported_methods(self):
        other_period = self.create_period(self.school_two)
        self.client.force_authenticate(user=self.admin_one)
        self.assertEqual(self.client.get(self.period_list_url).data, [])
        detail_url = reverse('period-timing-detail', args=[other_period.pk])
        self.assertEqual(self.client.get(detail_url).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(
            self.client.patch(detail_url, {'name': 'Leaked'}, format='json').status_code,
            status.HTTP_404_NOT_FOUND,
        )

        own_period = self.create_period(self.school_one)
        own_detail_url = reverse('period-timing-detail', args=[own_period.pk])
        self.assertEqual(self.client.put(own_detail_url, {}, format='json').status_code,
                         status.HTTP_405_METHOD_NOT_ALLOWED)
        self.assertEqual(self.client.delete(own_detail_url).status_code,
                         status.HTTP_405_METHOD_NOT_ALLOWED)


class TimetableEntryAPITests(APITestCase):
    def setUp(self):
        self.school_one = SchoolProfile.objects.create(
            name='Timetable Entry API School One',
            address='Address One',
            phone='5151515151',
            email='timetable-entry-api-one@example.com',
        )
        self.school_two = SchoolProfile.objects.create(
            name='Timetable Entry API School Two',
            address='Address Two',
            phone='5252525252',
            email='timetable-entry-api-two@example.com',
        )
        self.inactive_school = SchoolProfile.objects.create(
            name='Timetable Entry API Inactive School',
            address='Address Three',
            phone='5353535353',
            email='timetable-entry-api-inactive@example.com',
            active_status=False,
        )
        self.admin_one = self.create_user(
            'timetable_entry_admin_one', 'timetable-entry-admin-one@example.com',
            self.school_one, RoleChoices.SCHOOL_ADMIN,
        )
        self.admin_two = self.create_user(
            'timetable_entry_admin_two', 'timetable-entry-admin-two@example.com',
            self.school_two, RoleChoices.SCHOOL_ADMIN,
        )
        self.student_user = self.create_user(
            'timetable_entry_student', 'timetable-entry-student@example.com',
            self.school_one, RoleChoices.STUDENT,
        )
        self.inactive_admin = self.create_user(
            'timetable_entry_inactive_admin', 'timetable-entry-inactive-admin@example.com',
            self.school_one, RoleChoices.SCHOOL_ADMIN, is_active=False,
        )
        self.inactive_school_admin = self.create_user(
            'timetable_entry_inactive_school_admin',
            'timetable-entry-inactive-school-admin@example.com',
            self.inactive_school, RoleChoices.SCHOOL_ADMIN,
        )
        self.teacher_one = self.create_user(
            'timetable_entry_teacher_one', 'timetable-entry-teacher-one@example.com',
            self.school_one, RoleChoices.TEACHER,
        )
        self.teacher_two = self.create_user(
            'timetable_entry_teacher_two', 'timetable-entry-teacher-two@example.com',
            self.school_one, RoleChoices.TEACHER,
        )
        self.other_school_teacher = self.create_user(
            'timetable_entry_other_teacher', 'timetable-entry-other-teacher@example.com',
            self.school_two, RoleChoices.TEACHER,
        )
        self.inactive_teacher = self.create_user(
            'timetable_entry_inactive_teacher', 'timetable-entry-inactive-teacher@example.com',
            self.school_one, RoleChoices.TEACHER, is_active=False,
        )

        self.academic_year = AcademicYear.objects.create(
            school=self.school_one,
            start_year=2026,
            end_year=2027,
        )
        self.second_academic_year = AcademicYear.objects.create(
            school=self.school_one,
            start_year=2027,
            end_year=2028,
        )
        self.other_school_academic_year = AcademicYear.objects.create(
            school=self.school_two,
            start_year=2026,
            end_year=2027,
        )
        self.inactive_academic_year = AcademicYear.objects.create(
            school=self.school_one,
            start_year=2028,
            end_year=2029,
            active_status=False,
        )

        self.classroom = ClassRoom.objects.create(school=self.school_one, class_number=1)
        self.second_classroom = ClassRoom.objects.create(school=self.school_one, class_number=2)
        self.other_school_classroom = ClassRoom.objects.create(
            school=self.school_two,
            class_number=1,
        )
        self.inactive_classroom = ClassRoom.objects.create(
            school=self.school_one,
            class_number=3,
            active_status=False,
        )
        self.section = ClassSection.objects.create(classroom=self.classroom, name='A')
        self.second_section = ClassSection.objects.create(classroom=self.second_classroom, name='B')
        self.other_school_section = ClassSection.objects.create(
            classroom=self.other_school_classroom,
            name='A',
        )
        self.inactive_section = ClassSection.objects.create(
            classroom=self.classroom,
            name='C',
            active_status=False,
        )
        self.inactive_classroom_section = ClassSection.objects.create(
            classroom=self.inactive_classroom,
            name='D',
            active_status=False,
        )

        self.subject = Subject.objects.create(
            school=self.school_one,
            code='MATH',
            name='Mathematics',
        )
        self.second_subject = Subject.objects.create(
            school=self.school_one,
            code='SCI',
            name='Science',
        )
        self.other_school_subject = Subject.objects.create(
            school=self.school_two,
            code='MATH',
            name='Mathematics',
        )
        self.inactive_subject = Subject.objects.create(
            school=self.school_one,
            code='ART',
            name='Art',
            active_status=False,
        )

        self.period = PeriodTiming.objects.create(
            school=self.school_one,
            period_number=1,
            name='Period 1',
            start_time='09:00',
            end_time='09:45',
        )
        self.second_period = PeriodTiming.objects.create(
            school=self.school_one,
            period_number=2,
            name='Period 2',
            start_time='09:45',
            end_time='10:30',
        )
        self.break_period = PeriodTiming.objects.create(
            school=self.school_one,
            period_number=3,
            name='Break',
            start_time='10:30',
            end_time='10:45',
            is_instructional=False,
        )
        self.other_school_period = PeriodTiming.objects.create(
            school=self.school_two,
            period_number=1,
            name='Period 1',
            start_time='09:00',
            end_time='09:45',
        )
        self.inactive_period = PeriodTiming.objects.create(
            school=self.school_one,
            period_number=4,
            name='Inactive period',
            start_time='10:45',
            end_time='11:30',
            active_status=False,
        )
        self.list_url = reverse('timetable-list-create')

    def create_user(self, username, email, school, role, **kwargs):
        return User.objects.create_user(
            username=username,
            email=email,
            password='StrongTestPassword123!',
            school=school,
            role=role,
            **kwargs,
        )

    def entry_payload(self, **overrides):
        payload = {
            'academic_year': self.academic_year.pk,
            'class_section': self.section.pk,
            'subject': self.subject.pk,
            'teacher': self.teacher_one.pk,
            'day_of_week': TimetableEntry.DayChoices.MONDAY,
            'period': self.period.pk,
        }
        payload.update(overrides)
        return payload

    def create_entry(self, **overrides):
        values = {
            'academic_year': self.academic_year,
            'class_section': self.section,
            'subject': self.subject,
            'teacher': self.teacher_one,
            'day_of_week': TimetableEntry.DayChoices.MONDAY,
            'period': self.period,
        }
        values.update(overrides)
        return TimetableEntry.objects.create(**values)

    def test_only_active_school_admins_can_access_timetable_api(self):
        response = self.client.get(self.list_url)
        self.assertIn(response.status_code, (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ))

        for user in (self.student_user, self.inactive_admin, self.inactive_school_admin):
            with self.subTest(user=user.username):
                self.client.force_authenticate(user=user)
                self.assertEqual(self.client.get(self.list_url).status_code,
                                 status.HTTP_403_FORBIDDEN)

    def test_timetable_creation_acquires_school_lock_before_assignment_validation(self):
        self.client.force_authenticate(user=self.admin_one)
        events = []
        lock_school = _lock_school_for_scheduling
        validate = TimetableEntrySerializer.validate

        def track_lock(school_id):
            events.append('lock')
            return lock_school(school_id)

        def track_validate(serializer, attrs):
            events.append('assignment_validation')
            return validate(serializer, attrs)

        with patch('utilities.views._lock_school_for_scheduling', side_effect=track_lock):
            with patch.object(TimetableEntrySerializer, 'validate', track_validate):
                response = self.client.post(
                    self.list_url, self.entry_payload(), format='json'
                )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertLess(events.index('lock'), events.index('assignment_validation'))

    def test_timetable_reactivation_acquires_school_lock_before_assignment_validation(self):
        self.client.force_authenticate(user=self.admin_one)
        entry = self.create_entry(active_status=False)
        events = []
        lock_school = _lock_school_for_scheduling
        validate = TimetableEntrySerializer.validate

        def track_lock(school_id):
            events.append('lock')
            return lock_school(school_id)

        def track_validate(serializer, attrs):
            events.append('assignment_validation')
            return validate(serializer, attrs)

        with patch('utilities.views._lock_school_for_scheduling', side_effect=track_lock):
            with patch.object(TimetableEntrySerializer, 'validate', track_validate):
                response = self.client.patch(
                    reverse('timetable-detail', args=[entry.pk]),
                    {'active_status': True},
                    format='json',
                )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertLess(events.index('lock'), events.index('assignment_validation'))

    def test_admin_can_create_list_retrieve_and_patch_with_related_read_only_details(self):
        self.client.force_authenticate(user=self.admin_one)
        response = self.client.post(self.list_url, self.entry_payload(school=self.school_two.pk), format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        entry_id = response.data['id']
        self.assertEqual(response.data['academic_year_name'], self.academic_year.name)
        self.assertEqual(response.data['classroom_id'], self.classroom.pk)
        self.assertEqual(response.data['classroom_name'], self.classroom.name)
        self.assertEqual(response.data['class_section_name'], self.section.name)
        self.assertEqual(response.data['subject_code'], self.subject.code)
        self.assertEqual(response.data['teacher_username'], self.teacher_one.username)
        self.assertEqual(response.data['period_number'], self.period.period_number)
        self.assertEqual(response.data['school'], self.school_one.pk)

        self.assertEqual(self.client.get(self.list_url).status_code, status.HTTP_200_OK)
        self.assertEqual(len(self.client.get(self.list_url).data), 1)
        detail_url = reverse('timetable-detail', args=[entry_id])
        self.assertEqual(self.client.get(detail_url).status_code, status.HTTP_200_OK)

        response = self.client.patch(detail_url, {
            'day_of_week': TimetableEntry.DayChoices.TUESDAY,
            'school': self.school_two.pk,
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['weekday'], 'Tuesday')
        self.assertEqual(response.data['school'], self.school_one.pk)

    def test_cross_school_entries_are_hidden_and_related_school_ids_are_rejected(self):
        foreign_entry = self.create_entry(
            academic_year=self.other_school_academic_year,
            class_section=self.other_school_section,
            subject=self.other_school_subject,
            teacher=self.other_school_teacher,
            period=self.other_school_period,
        )
        self.client.force_authenticate(user=self.admin_one)
        self.assertEqual(self.client.get(self.list_url).data, [])
        detail_url = reverse('timetable-detail', args=[foreign_entry.pk])
        self.assertEqual(self.client.get(detail_url).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(
            self.client.patch(detail_url, {'day_of_week': 1}, format='json').status_code,
            status.HTTP_404_NOT_FOUND,
        )

        for field, value in (
            ('academic_year', self.other_school_academic_year.pk),
            ('class_section', self.other_school_section.pk),
            ('subject', self.other_school_subject.pk),
            ('teacher', self.other_school_teacher.pk),
            ('period', self.other_school_period.pk),
        ):
            with self.subTest(field=field):
                payload = self.entry_payload(**{field: value})
                response = self.client.post(self.list_url, payload, format='json')
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn(field, response.data)

    def test_inactive_and_invalid_related_assignments_are_rejected(self):
        self.client.force_authenticate(user=self.admin_one)
        invalid_payloads = (
            ('academic_year', self.inactive_academic_year.pk, 'academic_year'),
            ('class_section', self.inactive_section.pk, 'class_section'),
            ('class_section', self.inactive_classroom_section.pk, 'class_section'),
            ('subject', self.inactive_subject.pk, 'subject'),
            ('teacher', self.student_user.pk, 'teacher'),
            ('teacher', self.inactive_teacher.pk, 'teacher'),
            ('period', self.inactive_period.pk, 'period'),
            ('period', self.break_period.pk, 'period'),
        )
        for field, value, expected_error in invalid_payloads:
            with self.subTest(field=field, value=value):
                response = self.client.post(
                    self.list_url,
                    self.entry_payload(**{field: value}),
                    format='json',
                )
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn(expected_error, response.data)

        invalid_weekday = self.client.post(
            self.list_url,
            self.entry_payload(day_of_week=5),
            format='json',
        )
        self.assertEqual(invalid_weekday.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('day_of_week', invalid_weekday.data)

    def test_active_section_and_teacher_conflicts_are_rejected(self):
        self.client.force_authenticate(user=self.admin_one)
        first = self.client.post(self.list_url, self.entry_payload(), format='json')
        self.assertEqual(first.status_code, status.HTTP_201_CREATED)

        section_conflict = self.client.post(
            self.list_url,
            self.entry_payload(teacher=self.teacher_two.pk),
            format='json',
        )
        self.assertEqual(section_conflict.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('class_section', section_conflict.data)

        teacher_conflict = self.client.post(
            self.list_url,
            self.entry_payload(class_section=self.second_section.pk),
            format='json',
        )
        self.assertEqual(teacher_conflict.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('teacher', teacher_conflict.data)

    def test_database_constraints_protect_both_active_slots(self):
        self.create_entry()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                self.create_entry(teacher=self.teacher_two)

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                self.create_entry(class_section=self.second_section)

    def test_integrity_error_is_caught_after_atomic_rollback_and_not_exposed(self):
        self.client.force_authenticate(user=self.admin_one)
        with patch(
            'utilities.views.TimetableEntrySerializer.save',
            side_effect=IntegrityError('raw database constraint details'),
        ):
            response = self.client.post(self.list_url, self.entry_payload(), format='json')

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertNotIn('raw database constraint details', str(response.data))
        self.assertIn('detail', response.data)
        self.assertEqual(TimetableEntry.objects.count(), 0)

    def test_soft_deactivation_releases_slot_and_reactivation_checks_conflicts(self):
        self.client.force_authenticate(user=self.admin_one)
        created = self.client.post(self.list_url, self.entry_payload(), format='json')
        self.assertEqual(created.status_code, status.HTTP_201_CREATED)
        entry_id = created.data['id']
        detail_url = reverse('timetable-detail', args=[entry_id])

        deactivated = self.client.patch(detail_url, {'active_status': False}, format='json')
        self.assertEqual(deactivated.status_code, status.HTTP_200_OK)
        self.assertFalse(TimetableEntry.objects.get(pk=entry_id).active_status)
        self.assertEqual(self.client.get(self.list_url).data, [])

        replacement = self.client.post(self.list_url, self.entry_payload(), format='json')
        self.assertEqual(replacement.status_code, status.HTTP_201_CREATED)
        reactivation = self.client.patch(detail_url, {'active_status': True}, format='json')
        self.assertEqual(reactivation.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('class_section', reactivation.data)
        self.assertFalse(TimetableEntry.objects.get(pk=entry_id).active_status)

    def test_inactive_entry_reactivation_revalidates_related_record_activity(self):
        self.client.force_authenticate(user=self.admin_one)
        created = self.client.post(self.list_url, self.entry_payload(), format='json')
        detail_url = reverse('timetable-detail', args=[created.data['id']])
        self.assertEqual(
            self.client.patch(detail_url, {'active_status': False}, format='json').status_code,
            status.HTTP_200_OK,
        )
        self.subject.active_status = False
        self.subject.save()

        reactivation = self.client.patch(detail_url, {'active_status': True}, format='json')
        self.assertEqual(reactivation.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('subject', reactivation.data)

    def test_all_supported_filters_return_only_matching_school_records(self):
        first = self.create_entry()
        second = self.create_entry(
            academic_year=self.second_academic_year,
            class_section=self.second_section,
            subject=self.second_subject,
            teacher=self.teacher_two,
            day_of_week=TimetableEntry.DayChoices.TUESDAY,
            period=self.second_period,
        )
        self.client.force_authenticate(user=self.admin_one)

        filters = (
            ('academic_year', self.academic_year.pk, first.pk),
            ('class_section', self.section.pk, first.pk),
            ('classroom', self.classroom.pk, first.pk),
            ('day_of_week', 0, first.pk),
            ('teacher', self.teacher_one.pk, first.pk),
            ('subject', self.subject.pk, first.pk),
        )
        for field, value, expected_id in filters:
            with self.subTest(field=field):
                response = self.client.get(self.list_url, {field: value})
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual([item['id'] for item in response.data], [expected_id])

        combined = self.client.get(self.list_url, {
            'classroom': self.classroom.pk,
            'class_section': self.second_section.pk,
        })
        self.assertEqual(combined.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('class_section', combined.data)
        self.assertNotEqual(first.pk, second.pk)

    def test_invalid_and_cross_school_filter_ids_are_rejected(self):
        self.client.force_authenticate(user=self.admin_one)
        for field, value in (
            ('academic_year', self.other_school_academic_year.pk),
            ('class_section', self.other_school_section.pk),
            ('classroom', self.other_school_classroom.pk),
            ('teacher', self.other_school_teacher.pk),
            ('subject', self.other_school_subject.pk),
            ('academic_year', 99999999),
        ):
            with self.subTest(field=field, value=value):
                response = self.client.get(self.list_url, {field: value})
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn(field, response.data)

        invalid_weekday = self.client.get(self.list_url, {'day_of_week': 5})
        self.assertEqual(invalid_weekday.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('day_of_week', invalid_weekday.data)

    def test_put_and_delete_are_not_exposed(self):
        entry = self.create_entry()
        self.client.force_authenticate(user=self.admin_one)
        detail_url = reverse('timetable-detail', args=[entry.pk])
        self.assertEqual(
            self.client.put(detail_url, {}, format='json').status_code,
            status.HTTP_405_METHOD_NOT_ALLOWED,
        )
        self.assertEqual(
            self.client.delete(detail_url).status_code,
            status.HTTP_405_METHOD_NOT_ALLOWED,
        )


class RoleBasedTimetableReadAPITests(APITestCase):
    def setUp(self):
        self.school_one = SchoolProfile.objects.create(
            name='Role Timetable School One',
            address='Address One',
            phone='6161616161',
            email='role-timetable-one@example.com',
        )
        self.school_two = SchoolProfile.objects.create(
            name='Role Timetable School Two',
            address='Address Two',
            phone='6262626262',
            email='role-timetable-two@example.com',
        )
        self.admin_one = self.create_user(
            'role_timetable_admin_one', 'role-timetable-admin-one@example.com',
            self.school_one, RoleChoices.SCHOOL_ADMIN,
        )
        self.admin_two = self.create_user(
            'role_timetable_admin_two', 'role-timetable-admin-two@example.com',
            self.school_two, RoleChoices.SCHOOL_ADMIN,
        )
        self.teacher_one = self.create_user(
            'role_timetable_teacher_one', 'role-timetable-teacher-one@example.com',
            self.school_one, RoleChoices.TEACHER, first_name='Tara', last_name='Teacher',
        )
        self.teacher_two = self.create_user(
            'role_timetable_teacher_two', 'role-timetable-teacher-two@example.com',
            self.school_one, RoleChoices.TEACHER, first_name='Tom', last_name='Teacher',
        )
        self.other_school_teacher = self.create_user(
            'role_timetable_other_teacher', 'role-timetable-other-teacher@example.com',
            self.school_two, RoleChoices.TEACHER,
        )
        self.student_user_one = self.create_user(
            'role_timetable_student_one', 'role-timetable-student-one@example.com',
            self.school_one, RoleChoices.STUDENT,
        )
        self.student_user_two = self.create_user(
            'role_timetable_student_two', 'role-timetable-student-two@example.com',
            self.school_one, RoleChoices.STUDENT,
        )
        self.unrelated_student_user = self.create_user(
            'role_timetable_unrelated_student', 'role-timetable-unrelated-student@example.com',
            self.school_one, RoleChoices.STUDENT,
        )
        self.student_without_enrollment_user = self.create_user(
            'role_timetable_no_enrollment', 'role-timetable-no-enrollment@example.com',
            self.school_one, RoleChoices.STUDENT,
        )
        self.student_without_profile_user = self.create_user(
            'role_timetable_no_profile', 'role-timetable-no-profile@example.com',
            self.school_one, RoleChoices.STUDENT,
        )
        self.parent_user_one = self.create_user(
            'role_timetable_parent_one', 'role-timetable-parent-one@example.com',
            self.school_one, RoleChoices.PARENT,
        )
        self.parent_user_two = self.create_user(
            'role_timetable_parent_two', 'role-timetable-parent-two@example.com',
            self.school_one, RoleChoices.PARENT,
        )
        self.accountant = self.create_user(
            'role_timetable_accountant', 'role-timetable-accountant@example.com',
            self.school_one, RoleChoices.ACCOUNTANT,
        )

        self.student_one = self.create_student(self.student_user_one, 'ROLE-001', 'Student One')
        self.student_two = self.create_student(self.student_user_two, 'ROLE-002', 'Student Two')
        self.unrelated_student = self.create_student(
            self.unrelated_student_user, 'ROLE-003', 'Unrelated Student',
        )
        self.student_without_enrollment = self.create_student(
            self.student_without_enrollment_user, 'ROLE-004', 'No Enrollment Student',
        )
        self.parent_one = Parent.objects.create(
            school=self.school_one,
            user=self.parent_user_one,
            first_name='Parent',
            last_name='One',
        )
        self.parent_two = Parent.objects.create(
            school=self.school_one,
            user=self.parent_user_two,
            first_name='Parent',
            last_name='Two',
        )
        for student, parent in (
            (self.student_one, self.parent_one),
            (self.student_two, self.parent_one),
            (self.unrelated_student, self.parent_two),
        ):
            StudentParent.objects.create(
                student=student,
                parent=parent,
                relationship_type=StudentParent.RelationshipChoices.GUARDIAN,
            )

        self.academic_year = AcademicYear.objects.create(
            school=self.school_one,
            start_year=2026,
            end_year=2027,
            is_current=True,
        )
        self.other_academic_year = AcademicYear.objects.create(
            school=self.school_one,
            start_year=2027,
            end_year=2028,
        )
        self.other_school_academic_year = AcademicYear.objects.create(
            school=self.school_two,
            start_year=2026,
            end_year=2027,
        )
        self.classroom_one = ClassRoom.objects.create(school=self.school_one, class_number=1)
        self.classroom_two = ClassRoom.objects.create(school=self.school_one, class_number=2)
        self.other_school_classroom = ClassRoom.objects.create(school=self.school_two, class_number=1)
        self.section_one = ClassSection.objects.create(classroom=self.classroom_one, name='A')
        self.section_two = ClassSection.objects.create(classroom=self.classroom_two, name='B')
        self.section_three = ClassSection.objects.create(classroom=self.classroom_two, name='C')
        self.other_school_section = ClassSection.objects.create(
            classroom=self.other_school_classroom,
            name='A',
        )

        self.subject_one = Subject.objects.create(
            school=self.school_one, code='ROLE-MATH', name='Mathematics',
        )
        self.subject_two = Subject.objects.create(
            school=self.school_one, code='ROLE-SCI', name='Science',
        )
        self.other_school_subject = Subject.objects.create(
            school=self.school_two, code='ROLE-MATH', name='Mathematics',
        )
        self.period_one = PeriodTiming.objects.create(
            school=self.school_one, period_number=1, name='Period 1',
            start_time='09:00', end_time='09:45',
        )
        self.period_two = PeriodTiming.objects.create(
            school=self.school_one, period_number=2, name='Period 2',
            start_time='09:45', end_time='10:30',
        )
        self.other_school_period = PeriodTiming.objects.create(
            school=self.school_two, period_number=1, name='Period 1',
            start_time='09:00', end_time='09:45',
        )

        self.enrollment_one = self.create_enrollment(
            self.student_one, self.academic_year, self.classroom_one, self.section_one,
        )
        self.enrollment_two = self.create_enrollment(
            self.student_two, self.academic_year, self.classroom_two, self.section_two,
        )
        self.enrollment_unrelated = self.create_enrollment(
            self.unrelated_student, self.academic_year, self.classroom_two, self.section_three,
        )
        self.no_active_enrollment = self.create_enrollment(
            self.student_without_enrollment, self.academic_year,
            self.classroom_one, self.section_one, active_status=False,
        )

        self.entry_student_one_monday_late = self.create_entry(
            self.academic_year, self.section_one, self.subject_one, self.teacher_one,
            TimetableEntry.DayChoices.MONDAY, self.period_two,
        )
        self.entry_student_two_monday_early = self.create_entry(
            self.academic_year, self.section_two, self.subject_two, self.teacher_two,
            TimetableEntry.DayChoices.MONDAY, self.period_one,
        )
        self.entry_student_one_tuesday = self.create_entry(
            self.academic_year, self.section_one, self.subject_two, self.teacher_two,
            TimetableEntry.DayChoices.TUESDAY, self.period_one,
        )
        self.entry_unrelated_student = self.create_entry(
            self.academic_year, self.section_three, self.subject_one, self.teacher_two,
            TimetableEntry.DayChoices.WEDNESDAY, self.period_two,
        )
        self.entry_other_year = self.create_entry(
            self.other_academic_year, self.section_one, self.subject_one, self.teacher_one,
            TimetableEntry.DayChoices.THURSDAY, self.period_one,
        )
        self.inactive_entry = self.create_entry(
            self.academic_year, self.section_one, self.subject_one, self.teacher_one,
            TimetableEntry.DayChoices.FRIDAY, self.period_one, active_status=False,
        )
        self.other_school_entry = TimetableEntry.objects.create(
            academic_year=self.other_school_academic_year,
            class_section=self.other_school_section,
            subject=self.other_school_subject,
            teacher=self.other_school_teacher,
            day_of_week=TimetableEntry.DayChoices.MONDAY,
            period=self.other_school_period,
        )

        self.my_url = reverse('timetable-my')

    def create_user(self, username, email, school, role, **kwargs):
        return User.objects.create_user(
            username=username,
            email=email,
            password='StrongTestPassword123!',
            school=school,
            role=role,
            **kwargs,
        )

    def create_student(self, user, admission_number, first_name):
        return Student.objects.create(
            school=self.school_one,
            user=user,
            admission_number=admission_number,
            first_name=first_name,
        )

    def create_enrollment(self, student, year, classroom, section, **kwargs):
        return Enrollment.objects.create(
            student=student,
            academic_year=year,
            classroom=classroom,
            class_section=section,
            **kwargs,
        )

    def create_entry(self, year, section, subject, teacher, day, period, **kwargs):
        return TimetableEntry.objects.create(
            academic_year=year,
            class_section=section,
            subject=subject,
            teacher=teacher,
            day_of_week=day,
            period=period,
            **kwargs,
        )

    def ids(self, response):
        return [item['id'] for item in response.data]

    def test_teacher_views_only_own_timetable(self):
        self.client.force_authenticate(user=self.teacher_one)
        own = self.client.get(self.my_url)
        self.assertEqual(own.status_code, status.HTTP_200_OK)
        self.assertEqual(self.ids(own), [
            self.entry_student_one_monday_late.pk,
            self.entry_other_year.pk,
        ])

        own_specific = self.client.get(reverse(
            'timetable-teacher-detail', args=[self.teacher_one.pk],
        ))
        self.assertEqual(own_specific.status_code, status.HTTP_200_OK)
        self.assertEqual(self.ids(own_specific), self.ids(own))

        other_teacher = self.client.get(reverse(
            'timetable-teacher-detail', args=[self.teacher_two.pk],
        ))
        self.assertEqual(other_teacher.status_code, status.HTTP_403_FORBIDDEN)
        cross_school = self.client.get(reverse(
            'timetable-teacher-detail', args=[self.other_school_teacher.pk],
        ))
        self.assertEqual(cross_school.status_code, status.HTTP_403_FORBIDDEN)

    def test_student_views_only_currently_enrolled_section_and_ignores_student_id_input(self):
        self.client.force_authenticate(user=self.student_user_one)
        response = self.client.get(self.my_url, {'student_id': self.student_user_two.pk})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(set(self.ids(response)), {
            self.entry_student_one_monday_late.pk,
            self.entry_student_one_tuesday.pk,
        })
        self.assertNotIn(self.entry_other_year.pk, self.ids(response))

        own_section = self.client.get(reverse(
            'timetable-section-detail', args=[self.section_one.pk],
        ))
        self.assertEqual(own_section.status_code, status.HTTP_200_OK)
        self.assertEqual(set(self.ids(own_section)), set(self.ids(response)))

        unrelated_section = self.client.get(reverse(
            'timetable-section-detail', args=[self.section_two.pk],
        ))
        self.assertEqual(unrelated_section.status_code, status.HTTP_404_NOT_FOUND)

    def test_student_without_active_enrollment_or_profile_gets_empty_timetable(self):
        self.client.force_authenticate(user=self.student_without_enrollment_user)
        response = self.client.get(self.my_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, [])

    def test_student_and_parent_get_empty_timetables_without_current_year(self):
        AcademicYear.objects.filter(pk=self.academic_year.pk).update(is_current=False)
        for user in (self.student_user_one, self.parent_user_one):
            with self.subTest(user=user.username):
                self.client.force_authenticate(user=user)
                response = self.client.get(self.my_url)
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(response.data, [])

        self.client.force_authenticate(user=self.student_without_profile_user)
        response = self.client.get(self.my_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, [])

    def test_parent_views_linked_children_but_no_unrelated_student_information(self):
        self.client.force_authenticate(user=self.parent_user_one)
        response = self.client.get(self.my_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(set(self.ids(response)), {
            self.entry_student_one_monday_late.pk,
            self.entry_student_one_tuesday.pk,
            self.entry_student_two_monday_early.pk,
        })
        self.assertNotIn(self.entry_unrelated_student.pk, self.ids(response))
        self.assertNotIn(self.entry_other_year.pk, self.ids(response))
        for item in response.data:
            self.assertNotIn('student', item)
            self.assertNotIn('student_name', item)
            self.assertNotIn('admission_number', item)

    def test_parent_with_multiple_children_can_view_each_linked_section_only(self):
        self.client.force_authenticate(user=self.parent_user_one)
        for section, entries in (
            (self.section_one, (
                self.entry_student_one_monday_late,
                self.entry_student_one_tuesday,
            )),
            (self.section_two, (self.entry_student_two_monday_early,)),
        ):
            with self.subTest(section=section.pk):
                response = self.client.get(reverse(
                    'timetable-section-detail', args=[section.pk],
                ))
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(set(self.ids(response)), {entry.pk for entry in entries})

        unrelated = self.client.get(reverse(
            'timetable-section-detail', args=[self.section_three.pk],
        ))
        self.assertEqual(unrelated.status_code, status.HTTP_404_NOT_FOUND)

    def test_school_admin_can_view_school_timetables_and_other_school_ids_are_hidden(self):
        self.client.force_authenticate(user=self.admin_one)
        all_school = self.client.get(self.my_url)
        self.assertEqual(all_school.status_code, status.HTTP_200_OK)
        self.assertEqual(set(self.ids(all_school)), {
            self.entry_student_one_monday_late.pk,
            self.entry_student_two_monday_early.pk,
            self.entry_student_one_tuesday.pk,
            self.entry_unrelated_student.pk,
            self.entry_other_year.pk,
        })
        self.assertNotIn(self.inactive_entry.pk, self.ids(all_school))
        self.assertNotIn(self.other_school_entry.pk, self.ids(all_school))

        teacher_schedule = self.client.get(reverse(
            'timetable-teacher-detail', args=[self.teacher_two.pk],
        ))
        self.assertEqual(teacher_schedule.status_code, status.HTTP_200_OK)
        self.assertEqual(set(self.ids(teacher_schedule)), {
            self.entry_student_two_monday_early.pk,
            self.entry_student_one_tuesday.pk,
            self.entry_unrelated_student.pk,
        })
        section_schedule = self.client.get(reverse(
            'timetable-section-detail', args=[self.section_three.pk],
        ))
        self.assertEqual(self.ids(section_schedule), [self.entry_unrelated_student.pk])

        foreign_teacher = self.client.get(reverse(
            'timetable-teacher-detail', args=[self.other_school_teacher.pk],
        ))
        self.assertEqual(foreign_teacher.status_code, status.HTTP_404_NOT_FOUND)
        foreign_section = self.client.get(reverse(
            'timetable-section-detail', args=[self.other_school_section.pk],
        ))
        self.assertEqual(foreign_section.status_code, status.HTTP_404_NOT_FOUND)

    def test_accountant_and_unauthenticated_users_are_denied(self):
        response = self.client.get(self.my_url)
        self.assertIn(response.status_code, (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ))
        self.client.force_authenticate(user=self.accountant)
        response = self.client.get(self.my_url)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        response = self.client.get(reverse(
            'timetable-teacher-detail', args=[self.teacher_one.pk],
        ))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_read_filters_ordering_and_empty_results(self):
        self.client.force_authenticate(user=self.admin_one)
        monday = self.client.get(self.my_url, {'day_of_week': 0})
        self.assertEqual(monday.status_code, status.HTTP_200_OK)
        monday_ids = self.ids(monday)
        self.assertLess(
            monday_ids.index(self.entry_student_two_monday_early.pk),
            monday_ids.index(self.entry_student_one_monday_late.pk),
        )

        year_filter = self.client.get(self.my_url, {'academic_year': self.academic_year.pk})
        self.assertEqual(year_filter.status_code, status.HTTP_200_OK)
        self.assertNotIn(self.entry_other_year.pk, self.ids(year_filter))

        empty = self.client.get(self.my_url, {'day_of_week': 4})
        self.assertEqual(empty.status_code, status.HTTP_200_OK)
        self.assertEqual(empty.data, [])

        invalid_day = self.client.get(self.my_url, {'day_of_week': 5})
        self.assertEqual(invalid_day.status_code, status.HTTP_400_BAD_REQUEST)
        invalid_year = self.client.get(self.my_url, {'academic_year': self.other_school_academic_year.pk})
        self.assertEqual(invalid_year.status_code, status.HTTP_400_BAD_REQUEST)
        unknown_year = self.client.get(self.my_url, {'academic_year': 99999999})
        self.assertEqual(unknown_year.status_code, status.HTTP_400_BAD_REQUEST)

    def test_role_read_endpoints_do_not_accept_write_methods(self):
        self.client.force_authenticate(user=self.admin_one)
        for url in (
            self.my_url,
            reverse('timetable-teacher-detail', args=[self.teacher_one.pk]),
            reverse('timetable-section-detail', args=[self.section_one.pk]),
        ):
            with self.subTest(url=url):
                self.assertEqual(self.client.post(url, {}, format='json').status_code,
                                 status.HTTP_405_METHOD_NOT_ALLOWED)
                self.assertEqual(self.client.patch(url, {}, format='json').status_code,
                                 status.HTTP_405_METHOD_NOT_ALLOWED)


class SchedulingSchoolRowLockTests(TransactionTestCase):
    @skipUnless(connection.vendor == 'mysql', 'MySQL row locks are required for this test.')
    def test_period_model_write_waits_for_school_lock_on_an_independent_connection(self):
        school = SchoolProfile.objects.create(
            name='Scheduling Lock Test School',
            address='Lock test address',
            phone='6161616161',
            email='scheduling-lock@example.com',
        )
        school_locked = threading.Event()
        release_school_lock = threading.Event()
        contender_started = threading.Event()
        contender_finished = threading.Event()
        results = {}

        def hold_school_lock():
            db_connection = connections['default']
            try:
                with transaction.atomic():
                    _lock_school_for_scheduling(school.pk)
                    with db_connection.cursor() as cursor:
                        cursor.execute('SELECT CONNECTION_ID()')
                        results['holder_connection_id'] = cursor.fetchone()[0]
                    school_locked.set()
                    if not release_school_lock.wait(timeout=10):
                        results['holder_timeout'] = True
            finally:
                db_connection.close()

        def attempt_period_write():
            db_connection = connections['default']
            try:
                with db_connection.cursor() as cursor:
                    cursor.execute('SET SESSION innodb_lock_wait_timeout = 1')
                    cursor.execute('SELECT CONNECTION_ID()')
                    results['contender_connection_id'] = cursor.fetchone()[0]
                contender_started.set()
                try:
                    PeriodTiming.objects.create(
                        school_id=school.pk,
                        period_number=1,
                        name='Contending period',
                        start_time='09:00',
                        end_time='09:45',
                    )
                except OperationalError as exc:
                    results['contender_blocked'] = bool(exc.args and exc.args[0] == 1205)
                    results['contender_error'] = exc.args
                else:
                    results['contender_blocked'] = False
            finally:
                contender_finished.set()
                db_connection.close()

        holder = threading.Thread(target=hold_school_lock, daemon=True)
        contender = threading.Thread(target=attempt_period_write, daemon=True)
        holder.start()
        try:
            self.assertTrue(school_locked.wait(timeout=5), 'Lock holder did not acquire the school row.')
            contender.start()
            self.assertTrue(contender_started.wait(timeout=5), 'Contender did not begin its write.')
            self.assertTrue(contender_finished.wait(timeout=5), 'Contender did not finish within its lock timeout.')
            self.assertTrue(
                results.get('contender_blocked'),
                f'Expected MySQL lock wait timeout, got {results.get("contender_error", "write completed")}.',
            )
            self.assertNotEqual(
                results.get('holder_connection_id'),
                results.get('contender_connection_id'),
                'The lock test must use independent MySQL connections.',
            )
        finally:
            release_school_lock.set()
            holder.join(timeout=5)
            if contender.ident is not None:
                contender.join(timeout=5)

        self.assertFalse(holder.is_alive(), 'Lock holder thread did not exit cleanly.')
        self.assertFalse(contender.is_alive(), 'Contender thread did not exit cleanly.')
        self.assertEqual(PeriodTiming.objects.count(), 0)

    @skipUnless(connection.vendor == 'mysql', 'MySQL row locks are required for this test.')
    def test_period_deactivation_serializes_against_timetable_assignment(self):
        school = SchoolProfile.objects.create(
            name='Period Race Test School', address='Race address', phone='6363636363',
            email='period-race@example.com',
        )
        year = AcademicYear.objects.create(school=school, start_year=2032, end_year=2033)
        classroom = ClassRoom.objects.create(school=school, class_number=9)
        section = ClassSection.objects.create(classroom=classroom, name='R')
        subject = Subject.objects.create(school=school, code='RACE', name='Race Test')
        teacher = User.objects.create_user(
            username='period_race_teacher', email='period-race-teacher@example.com',
            password='StrongTestPassword123!', school=school, role=RoleChoices.TEACHER,
        )
        period = PeriodTiming.objects.create(
            school=school, period_number=1, name='Race Period',
            start_time='09:00', end_time='09:45',
        )
        deactivation_locked = threading.Event()
        release_deactivation = threading.Event()
        assignment_started = threading.Event()
        assignment_finished = threading.Event()
        results = {}

        def deactivate_period():
            db_connection = connections['default']
            try:
                with transaction.atomic():
                    _lock_school_for_scheduling(school.pk)
                    if TimetableEntry.objects.filter(period=period, active_status=True).exists():
                        results['deactivation_blocked'] = True
                        return
                    period.active_status = False
                    period.save(update_fields=['active_status', 'updated_at'])
                    deactivation_locked.set()
                    if not release_deactivation.wait(timeout=10):
                        results['holder_timeout'] = True
            except Exception as exc:
                results['deactivation_error'] = repr(exc)
            finally:
                db_connection.close()

        def assign_timetable():
            db_connection = connections['default']
            try:
                with db_connection.cursor() as cursor:
                    cursor.execute('SET SESSION innodb_lock_wait_timeout = 5')
                    cursor.execute('SELECT CONNECTION_ID()')
                    results['assignment_connection_id'] = cursor.fetchone()[0]
                assignment_started.set()
                try:
                    TimetableEntry.objects.create(
                        academic_year=year, class_section=section, subject=subject,
                        teacher=teacher, day_of_week=TimetableEntry.DayChoices.MONDAY,
                        period=period,
                    )
                except ValidationError as exc:
                    results['assignment_rejected'] = 'period' in getattr(exc, 'message_dict', {})
                    results['assignment_error'] = str(exc)
                else:
                    results['assignment_rejected'] = False
            except Exception as exc:
                results['assignment_error'] = repr(exc)
            finally:
                assignment_finished.set()
                db_connection.close()

        deactivation = threading.Thread(target=deactivate_period, daemon=True)
        assignment = threading.Thread(target=assign_timetable, daemon=True)
        deactivation.start()
        try:
            self.assertTrue(deactivation_locked.wait(timeout=5), 'Deactivation did not acquire the lock.')
            assignment.start()
            self.assertTrue(assignment_started.wait(timeout=5), 'Assignment contender did not start.')
            release_deactivation.set()
            self.assertTrue(assignment_finished.wait(timeout=10), 'Assignment did not finish.')
        finally:
            release_deactivation.set()
            deactivation.join(timeout=5)
            if assignment.ident is not None:
                assignment.join(timeout=5)

        self.assertFalse(deactivation.is_alive())
        self.assertFalse(assignment.is_alive())
        self.assertNotIn('deactivation_error', results, results.get('deactivation_error'))
        self.assertTrue(results.get('assignment_rejected'), results.get('assignment_error'))
        period.refresh_from_db()
        self.assertFalse(period.active_status)
        self.assertFalse(TimetableEntry.objects.filter(active_status=True).exists())


class DependencyLifecycleAPITests(APITestCase):
    def setUp(self):
        self.school = SchoolProfile.objects.create(
            name='Lifecycle School', address='Address', phone='9191919191',
            email='lifecycle@example.com',
        )
        self.admin = User.objects.create_user(
            username='lifecycle_admin', email='lifecycle-admin@example.com',
            password='StrongTestPassword123!', role=RoleChoices.SCHOOL_ADMIN,
            school=self.school,
        )
        self.teacher = User.objects.create_user(
            username='lifecycle_teacher', email='lifecycle-teacher@example.com',
            password='StrongTestPassword123!', role=RoleChoices.TEACHER,
            school=self.school,
        )
        self.year = AcademicYear.objects.create(school=self.school, start_year=2030, end_year=2031)
        self.classroom = ClassRoom.objects.create(school=self.school, class_number=8)
        self.section = ClassSection.objects.create(classroom=self.classroom, name='A')
        self.subject = Subject.objects.create(school=self.school, code='ENG', name='English')
        self.period = PeriodTiming.objects.create(
            school=self.school, period_number=1, name='Period 1',
            start_time='09:00', end_time='09:45',
        )
        self.entry = TimetableEntry.objects.create(
            academic_year=self.year, class_section=self.section, subject=self.subject,
            teacher=self.teacher, day_of_week=0, period=self.period,
        )
        self.client.force_authenticate(self.admin)

    def test_subject_academic_year_and_section_deactivation_are_blocked(self):
        response = self.client.patch(
            reverse('subject-detail', args=[self.subject.pk]),
            {'active_status': False}, format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('active_status', response.data)

        for route, pk in (
            ('academic-year-detail', self.year.pk),
            ('class-section-detail', self.section.pk),
        ):
            with self.subTest(route=route):
                response = self.client.delete(reverse(route, args=[pk]))
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn('active_status', response.data)

    def test_classroom_deactivation_blocked_by_active_section_or_timetable(self):
        response = self.client.delete(reverse('classroom-detail', args=[self.classroom.pk]))
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('active_status', response.data)

        self.section.active_status = False
        self.section.save(update_fields=['active_status'])
        response = self.client.delete(reverse('classroom-detail', args=[self.classroom.pk]))
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_teacher_deactivation_blocked_and_non_teacher_can_deactivate(self):
        response = self.client.delete(reverse('school-user-detail', args=[self.teacher.pk]))
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('is_active', response.data)

        other = User.objects.create_user(
            username='lifecycle_accountant', email='lifecycle-accountant@example.com',
            password='StrongTestPassword123!', role=RoleChoices.ACCOUNTANT, school=self.school,
        )
        response = self.client.delete(reverse('school-user-detail', args=[other.pk]))
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_subject_without_active_entries_can_be_deactivated_and_foreign_ids_are_hidden(self):
        self.entry.active_status = False
        self.entry.save(update_fields=['active_status'])
        response = self.client.patch(
            reverse('subject-detail', args=[self.subject.pk]), {'active_status': False}, format='json'
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        foreign_school = SchoolProfile.objects.create(
            name='Foreign Lifecycle School', address='Address', phone='9292929292',
            email='foreign-lifecycle@example.com',
        )
        foreign_year = AcademicYear.objects.create(school=foreign_school, start_year=2030, end_year=2031)
        self.assertEqual(
            self.client.delete(reverse('academic-year-detail', args=[foreign_year.pk])).status_code,
            status.HTTP_404_NOT_FOUND,
        )


class ExaminationGradingAPITests(APITestCase):
    def setUp(self):
        self.school = SchoolProfile.objects.create(
            name='Exam API School', address='Address', phone='5656565656',
            email='exam-api-school@example.com',
        )
        self.other_school = SchoolProfile.objects.create(
            name='Other Exam API School', address='Address', phone='5757575757',
            email='other-exam-api-school@example.com',
        )
        self.inactive_school = SchoolProfile.objects.create(
            name='Inactive Exam API School', address='Address', phone='5858585858',
            email='inactive-exam-api-school@example.com', active_status=False,
        )
        self.year = AcademicYear.objects.create(school=self.school, start_year=2042, end_year=2043)
        self.other_year = AcademicYear.objects.create(
            school=self.other_school, start_year=2042, end_year=2043,
        )
        self.classroom = ClassRoom.objects.create(school=self.school, class_number=9)
        self.section = ClassSection.objects.create(classroom=self.classroom, name='A')
        self.subject = Subject.objects.create(school=self.school, code='API-SCI', name='Science')
        self.admin = self.make_user('exam_api_admin', RoleChoices.SCHOOL_ADMIN, self.school)
        self.other_admin = self.make_user('other_exam_api_admin', RoleChoices.SCHOOL_ADMIN, self.other_school)
        self.teacher = self.make_user('exam_api_teacher', RoleChoices.TEACHER, self.school)
        self.other_teacher = self.make_user('exam_api_other_teacher', RoleChoices.TEACHER, self.school)
        self.student_user = self.make_user('exam_api_student', RoleChoices.STUDENT, self.school)
        self.parent_user = self.make_user('exam_api_parent', RoleChoices.PARENT, self.school)
        self.accountant = self.make_user('exam_api_accountant', RoleChoices.ACCOUNTANT, self.school)
        self.inactive_admin = self.make_user(
            'inactive_exam_api_admin', RoleChoices.SCHOOL_ADMIN, self.school, is_active=False,
        )
        self.inactive_school_admin = self.make_user(
            'inactive_school_exam_admin', RoleChoices.SCHOOL_ADMIN, self.inactive_school,
        )
        self.exam = self.create_exam()
        self.schedule = self.create_schedule(self.exam, self.teacher)
        self.scheme = self.create_scheme()

    def make_user(self, username, role, school, **kwargs):
        return User.objects.create_user(
            username=username,
            email=f'{username}@example.com',
            password='StrongTestPassword123!',
            role=role,
            school=school,
            **kwargs,
        )

    def create_exam(self, **overrides):
        values = {
            'school': self.school,
            'academic_year': self.year,
            'name': 'API Term Exam',
            'exam_type': Examination.ExamTypeChoices.TERM,
            'start_date': '2042-09-01',
            'end_date': '2042-09-30',
        }
        values.update(overrides)
        return Examination.objects.create(**values)

    def create_schedule(self, examination, teacher=None, **overrides):
        values = {
            'examination': examination,
            'class_section': self.section,
            'subject': self.subject,
            'marks_teacher': teacher or self.teacher,
            'paper_number': 1,
            'exam_date': '2042-09-10',
            'start_time': '09:00',
            'end_time': '10:00',
            'maximum_marks': '100.00',
            'pass_marks': '40.00',
        }
        values.update(overrides)
        return ExaminationSchedule.objects.create(**values)

    def create_scheme(self, **overrides):
        values = {
            'school': self.school,
            'academic_year': self.year,
            'name': 'API Grade Scheme',
        }
        values.update(overrides)
        return GradingScheme.objects.create(**values)

    def add_complete_bands(self, scheme):
        return [
            GradeBand.objects.create(
                grading_scheme=scheme, grade='F', minimum_percentage='0', maximum_percentage='50',
            ),
            GradeBand.objects.create(
                grading_scheme=scheme, grade='A', minimum_percentage='50', maximum_percentage='100',
            ),
        ]

    def exam_payload(self, **overrides):
        payload = {
            'academic_year': self.year.pk,
            'name': 'Created Through API',
            'exam_type': Examination.ExamTypeChoices.TERM,
            'start_date': '2042-10-01',
            'end_date': '2042-10-31',
        }
        payload.update(overrides)
        return payload

    def schedule_payload(self, examination=None, teacher=None, **overrides):
        payload = {
            'examination': (examination or self.exam).pk,
            'class_section': self.section.pk,
            'subject': self.subject.pk,
            'marks_teacher': (teacher or self.teacher).pk,
            'paper_number': 1,
            'exam_date': '2042-09-15',
            'start_time': '10:00',
            'end_time': '11:00',
            'maximum_marks': '100.00',
            'pass_marks': '40.00',
        }
        payload.update(overrides)
        return payload

    def use_admin(self):
        self.client.force_authenticate(self.admin)

    def test_examination_crud_school_assignment_validation_and_isolation(self):
        self.use_admin()
        url = reverse('examination-list-create')
        response = self.client.post(url, self.exam_payload(school=self.other_school.pk), format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        created_id = response.data['id']
        self.assertEqual(response.data['school'], self.school.pk)
        self.assertEqual(response.data['status'], Examination.StatusChoices.DRAFT)

        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn(created_id, [item['id'] for item in response.data])
        detail_url = reverse('examination-detail', args=[created_id])
        self.assertEqual(self.client.get(detail_url).status_code, status.HTTP_200_OK)
        response = self.client.patch(detail_url, {'description': 'Updated'}, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        self.assertEqual(
            self.client.post(url, self.exam_payload(academic_year=self.other_year.pk), format='json').status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            self.client.post(url, self.exam_payload(name=self.exam.name), format='json').status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            self.client.post(url, self.exam_payload(start_date='2042-11-02', end_date='2042-11-01'),
                             format='json').status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            self.client.patch(detail_url, {'status': Examination.StatusChoices.PUBLISHED}, format='json').status_code,
            status.HTTP_400_BAD_REQUEST,
        )

        foreign_exam = Examination.objects.create(
            school=self.other_school, academic_year=self.other_year, name='Foreign Exam',
            exam_type=Examination.ExamTypeChoices.TERM,
            start_date='2042-09-01', end_date='2042-09-30',
        )
        self.assertEqual(
            self.client.get(reverse('examination-detail', args=[foreign_exam.pk])).status_code,
            status.HTTP_404_NOT_FOUND,
        )

    def test_scheduled_examination_requires_complete_scheme_coverage(self):
        self.use_admin()
        empty_scheme = self.create_scheme(name='Incomplete Scheme')
        detail = reverse('examination-detail', args=[self.exam.pk])
        response = self.client.patch(detail, {
            'status': Examination.StatusChoices.SCHEDULED,
            'grading_scheme': empty_scheme.pk,
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.add_complete_bands(empty_scheme)
        response = self.client.patch(detail, {
            'status': Examination.StatusChoices.SCHEDULED,
            'grading_scheme': empty_scheme.pk,
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        inactive_scheme = self.create_scheme(name='Inactive API Scheme', active_status=False)
        another_exam = self.create_exam(name='Inactive Scheme Exam')
        response = self.client.patch(
            reverse('examination-detail', args=[another_exam.pk]),
            {'grading_scheme': inactive_scheme.pk}, format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_published_examination_is_read_only(self):
        self.exam.status = Examination.StatusChoices.SCHEDULED
        self.exam.grading_scheme = self.scheme
        self.exam.save()
        self.add_complete_bands(self.scheme)
        Examination.objects.filter(pk=self.exam.pk).update(
            status=Examination.StatusChoices.PUBLISHED, published_at=timezone.now(),
        )
        self.use_admin()
        response = self.client.patch(
            reverse('examination-detail', args=[self.exam.pk]), {'name': 'Changed'}, format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self.client.get(reverse('examination-detail', args=[self.exam.pk])).status_code,
            status.HTTP_200_OK,
        )

    def test_schedule_crud_teacher_read_scope_and_validation(self):
        self.use_admin()
        url = reverse('examination-schedule-list-create')
        response = self.client.post(
            url,
            self.schedule_payload(examination=self.create_exam(name='Schedule API Exam'), school=self.other_school.pk),
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        created_id = response.data['id']
        self.assertEqual(response.data['school'], self.school.pk)
        detail = reverse('examination-schedule-detail', args=[created_id])
        self.assertEqual(self.client.get(detail).status_code, status.HTTP_200_OK)
        response = self.client.patch(detail, {'exam_date': '2042-09-20'}, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            self.client.patch(detail, {'pass_marks': '101'}, format='json').status_code,
            status.HTTP_400_BAD_REQUEST,
        )

        self.client.force_authenticate(self.teacher)
        self.assertEqual(self.client.get(url).status_code, status.HTTP_200_OK)
        self.assertIn(created_id, [item['id'] for item in self.client.get(url).data])
        self.assertEqual(self.client.get(detail).status_code, status.HTTP_200_OK)
        self.assertEqual(self.client.patch(detail, {'exam_date': '2042-09-22'}, format='json').status_code,
                         status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.post(url, self.schedule_payload(paper_number=2), format='json').status_code,
                         status.HTTP_403_FORBIDDEN)

        self.client.force_authenticate(self.other_teacher)
        self.assertEqual(self.client.get(detail).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(self.client.get(url).data, [])

    def test_schedule_rejects_cross_school_ids_and_published_changes(self):
        self.use_admin()
        url = reverse('examination-schedule-list-create')
        foreign_exam = Examination.objects.create(
            school=self.other_school, academic_year=self.other_year, name='Other API Exam',
            exam_type=Examination.ExamTypeChoices.TERM,
            start_date='2042-09-01', end_date='2042-09-30',
        )
        response = self.client.post(url, self.schedule_payload(
            examination=foreign_exam, paper_number=2,
        ), format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        foreign_class = ClassRoom.objects.create(school=self.other_school, class_number=9)
        foreign_section = ClassSection.objects.create(classroom=foreign_class, name='A')
        foreign_subject = Subject.objects.create(
            school=self.other_school, code='OTHER-API-SUBJECT', name='Foreign Subject',
        )
        foreign_teacher = self.make_user('foreign_schedule_teacher', RoleChoices.TEACHER, self.other_school)
        student_role_user = self.make_user('wrong_schedule_role', RoleChoices.STUDENT, self.school)
        for payload in (
            self.schedule_payload(class_section=foreign_section.pk, paper_number=2),
            self.schedule_payload(subject=foreign_subject.pk, paper_number=2),
            self.schedule_payload(marks_teacher=foreign_teacher.pk, paper_number=2),
            self.schedule_payload(marks_teacher=student_role_user.pk, paper_number=2),
        ):
            with self.subTest(payload=payload):
                self.assertEqual(self.client.post(url, payload, format='json').status_code,
                                 status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self.client.get(reverse('examination-schedule-detail', args=[999999])).status_code,
            status.HTTP_404_NOT_FOUND,
        )

        Examination.objects.filter(pk=self.exam.pk).update(
            status=Examination.StatusChoices.PUBLISHED, published_at=timezone.now(),
        )
        response = self.client.patch(
            reverse('examination-schedule-detail', args=[self.schedule.pk]),
            {'maximum_marks': '90'}, format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_schedule_maximum_cannot_change_after_marks_exist(self):
        self.exam.status = Examination.StatusChoices.SCHEDULED
        self.exam.save()
        student = Student.objects.create(
            school=self.school, admission_number='SCHEDULE-MARK', first_name='Mark',
        )
        enrollment = Enrollment.objects.create(
            student=student, academic_year=self.year, classroom=self.classroom,
            class_section=self.section, start_date='2042-06-01',
        )
        StudentMark.objects.create(
            schedule=self.schedule, student=student, enrollment=enrollment, marks_obtained='80',
        )
        self.use_admin()
        response = self.client.patch(
            reverse('examination-schedule-detail', args=[self.schedule.pk]),
            {'maximum_marks': '90'}, format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('maximum_marks', response.data)

    def test_grading_scheme_crud_and_published_protection(self):
        self.use_admin()
        url = reverse('grading-scheme-list-create')
        response = self.client.post(url, {
            'academic_year': self.year.pk, 'name': 'Created API Scheme',
            'school': self.other_school.pk,
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        scheme_id = response.data['id']
        self.assertEqual(response.data['school'], self.school.pk)
        self.assertEqual(self.client.get(url).status_code, status.HTTP_200_OK)
        detail = reverse('grading-scheme-detail', args=[scheme_id])
        self.assertEqual(self.client.get(detail).status_code, status.HTTP_200_OK)
        self.assertEqual(self.client.patch(detail, {'description': 'Edit'}, format='json').status_code,
                         status.HTTP_200_OK)
        self.assertEqual(self.client.post(url, {
            'academic_year': self.other_year.pk, 'name': 'Wrong School Year',
        }, format='json').status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.client.post(url, {
            'academic_year': self.year.pk, 'name': 'Created API Scheme',
        }, format='json').status_code, status.HTTP_400_BAD_REQUEST)

        published_scheme = self.create_scheme(name='Published API Scheme')
        self.add_complete_bands(published_scheme)
        exam = self.create_exam(name='Published Scheme Exam', grading_scheme=published_scheme)
        Examination.objects.filter(pk=exam.pk).update(
            status=Examination.StatusChoices.PUBLISHED, published_at=timezone.now(),
        )
        response = self.client.patch(
            reverse('grading-scheme-detail', args=[published_scheme.pk]),
            {'active_status': False}, format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_grade_band_nested_crud_normalization_and_history_protection(self):
        self.use_admin()
        bands_url = reverse('grade-band-list-create', args=[self.scheme.pk])
        response = self.client.post(bands_url, {
            'grade': ' f ', 'minimum_percentage': '0', 'maximum_percentage': '50',
            'grading_scheme': 999999,
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        first_id = response.data['id']
        self.assertEqual(response.data['grade'], 'F')
        self.assertEqual(response.data['grading_scheme'], self.scheme.pk)
        response = self.client.post(bands_url, {
            'grade': 'a', 'minimum_percentage': '50', 'maximum_percentage': '100',
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        second_id = response.data['id']
        self.assertEqual(self.client.get(bands_url).status_code, status.HTTP_200_OK)
        band_detail = reverse('grade-band-detail', args=[second_id])
        self.assertEqual(self.client.get(band_detail).status_code, status.HTTP_200_OK)
        self.assertEqual(self.client.patch(band_detail, {'remark': 'Top grade'}, format='json').status_code,
                         status.HTTP_200_OK)
        self.assertEqual(self.client.post(bands_url, {
            'grade': 'B', 'minimum_percentage': '40', 'maximum_percentage': '60',
        }, format='json').status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.client.post(bands_url, {
            'grade': 'f', 'minimum_percentage': '10', 'maximum_percentage': '20',
        }, format='json').status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.client.patch(reverse('grade-band-detail', args=[first_id]), {
            'minimum_percentage': '-1',
        }, format='json').status_code, status.HTTP_400_BAD_REQUEST)

        exam = self.create_exam(name='Protected Bands Exam', grading_scheme=self.scheme)
        Examination.objects.filter(pk=exam.pk).update(
            status=Examination.StatusChoices.PUBLISHED, published_at=timezone.now(),
        )
        response = self.client.patch(
            reverse('grade-band-detail', args=[first_id]), {'remark': 'Changed history'}, format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        foreign_scheme = self.create_scheme(school=self.other_school, academic_year=self.other_year,
                                            name='Foreign Band Scheme')
        self.assertEqual(
            self.client.get(reverse('grade-band-list-create', args=[foreign_scheme.pk])).status_code,
            status.HTTP_404_NOT_FOUND,
        )

    def test_unauthorized_inactive_and_cross_school_access(self):
        foreign_exam = Examination.objects.create(
            school=self.other_school, academic_year=self.other_year, name='Isolated API Exam',
            exam_type=Examination.ExamTypeChoices.TERM,
            start_date='2042-09-01', end_date='2042-09-30',
        )
        examination_list = reverse('examination-list-create')
        schedule_list = reverse('examination-schedule-list-create')
        scheme_list = reverse('grading-scheme-list-create')
        band_list = reverse('grade-band-list-create', args=[self.scheme.pk])
        for user in (self.teacher, self.student_user, self.parent_user, self.accountant):
            self.client.force_authenticate(user)
            with self.subTest(role=user.role):
                self.assertEqual(self.client.get(examination_list).status_code, status.HTTP_403_FORBIDDEN)
                expected_schedule = status.HTTP_200_OK if user.role == RoleChoices.TEACHER else status.HTTP_403_FORBIDDEN
                self.assertEqual(self.client.get(schedule_list).status_code, expected_schedule)
                self.assertEqual(self.client.get(scheme_list).status_code, status.HTTP_403_FORBIDDEN)
                self.assertEqual(self.client.get(band_list).status_code, status.HTTP_403_FORBIDDEN)
        for user in (self.inactive_admin, self.inactive_school_admin):
            self.client.force_authenticate(user)
            self.assertEqual(self.client.get(examination_list).status_code, status.HTTP_403_FORBIDDEN)
            self.assertEqual(self.client.get(schedule_list).status_code, status.HTTP_403_FORBIDDEN)

        self.client.force_authenticate(self.admin)
        self.assertEqual(
            self.client.get(reverse('examination-detail', args=[foreign_exam.pk])).status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(
            self.client.get(reverse('examination-schedule-detail', args=[999999])).status_code,
            status.HTTP_404_NOT_FOUND,
        )

    def test_school_lock_is_acquired_before_each_write_serializer_validation(self):
        self.use_admin()
        original_lock = _lock_school_for_scheduling

        cases = [
            (ExaminationSerializer, reverse('examination-list-create'), self.exam_payload()),
            (ExaminationScheduleSerializer, reverse('examination-schedule-list-create'),
             self.schedule_payload(paper_number=2)),
            (GradingSchemeSerializer, reverse('grading-scheme-list-create'), {
                'academic_year': self.year.pk, 'name': 'Lock Order Scheme',
            }),
            (GradeBandSerializer, reverse('grade-band-list-create', args=[self.scheme.pk]), {
                'grade': 'LOCK', 'minimum_percentage': '0', 'maximum_percentage': '100',
            }),
        ]
        for serializer_class, url, payload in cases:
            events = []
            original_is_valid = serializer_class.is_valid

            def lock_school(school_id):
                events.append('lock')
                return original_lock(school_id)

            def validate(serializer, *args, **kwargs):
                events.append('validate')
                return original_is_valid(serializer, *args, **kwargs)

            with self.subTest(serializer=serializer_class.__name__):
                with patch('utilities.views._lock_school_for_scheduling', side_effect=lock_school):
                    with patch.object(serializer_class, 'is_valid', new=validate):
                        response = self.client.post(url, payload, format='json')
                self.assertIn(response.status_code, (status.HTTP_201_CREATED, status.HTTP_400_BAD_REQUEST), response.data)
                self.assertGreaterEqual(len(events), 2)
                self.assertEqual(events[:2], ['lock', 'validate'])

    def test_school_lock_precedes_validation_on_each_update_path(self):
        self.use_admin()
        band = GradeBand.objects.create(
            grading_scheme=self.scheme, grade='ALL', minimum_percentage='0', maximum_percentage='100',
        )
        original_lock = _lock_school_for_scheduling
        cases = [
            (ExaminationSerializer, reverse('examination-detail', args=[self.exam.pk]), {'description': 'Edit'}),
            (ExaminationScheduleSerializer,
             reverse('examination-schedule-detail', args=[self.schedule.pk]), {'exam_date': '2042-09-11'}),
            (GradingSchemeSerializer, reverse('grading-scheme-detail', args=[self.scheme.pk]),
             {'description': 'Edit'}),
            (GradeBandSerializer, reverse('grade-band-detail', args=[band.pk]), {'remark': 'Edit'}),
        ]
        for serializer_class, url, payload in cases:
            events = []
            original_is_valid = serializer_class.is_valid

            def lock_school(school_id):
                events.append('lock')
                return original_lock(school_id)

            def validate(serializer, *args, **kwargs):
                events.append('validate')
                return original_is_valid(serializer, *args, **kwargs)

            with self.subTest(serializer=serializer_class.__name__):
                with patch('utilities.views._lock_school_for_scheduling', side_effect=lock_school):
                    with patch.object(serializer_class, 'is_valid', new=validate):
                        response = self.client.patch(url, payload, format='json')
                self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
                self.assertGreaterEqual(len(events), 2)
                self.assertEqual(events[:2], ['lock', 'validate'])


class StudentMarkAPITests(APITestCase):
    def setUp(self):
        self.school = SchoolProfile.objects.create(
            name='Marks API School', address='Address', phone='7777777777', email='marks-api@example.com',
        )
        self.other_school = SchoolProfile.objects.create(
            name='Other Marks School', address='Address', phone='7878787878', email='other-marks@example.com',
        )
        self.year = AcademicYear.objects.create(school=self.school, start_year=2045, end_year=2046)
        self.classroom = ClassRoom.objects.create(school=self.school, class_number=7)
        self.section = ClassSection.objects.create(classroom=self.classroom, name='A')
        self.subject = Subject.objects.create(school=self.school, code='MARK-API', name='Maths')
        self.admin = self.user('marks_admin', RoleChoices.SCHOOL_ADMIN, self.school)
        self.teacher = self.user('marks_teacher', RoleChoices.TEACHER, self.school)
        self.other_teacher = self.user('marks_other_teacher', RoleChoices.TEACHER, self.school)
        self.student = Student.objects.create(
            school=self.school, admission_number='MARK-001', first_name='Learner',
        )
        self.enrollment = Enrollment.objects.create(
            student=self.student, academic_year=self.year, classroom=self.classroom,
            class_section=self.section, start_date='2045-06-01',
        )
        scheme = GradingScheme.objects.create(school=self.school, academic_year=self.year, name='Marks Grades')
        GradeBand.objects.create(grading_scheme=scheme, grade='F', minimum_percentage='0', maximum_percentage='50')
        GradeBand.objects.create(grading_scheme=scheme, grade='A', minimum_percentage='50', maximum_percentage='100')
        self.exam = Examination.objects.create(
            school=self.school, academic_year=self.year, name='Marks Exam',
            exam_type=Examination.ExamTypeChoices.TERM, start_date='2045-09-01', end_date='2045-09-30',
            status=Examination.StatusChoices.SCHEDULED, grading_scheme=scheme,
        )
        self.schedule = ExaminationSchedule.objects.create(
            examination=self.exam, class_section=self.section, subject=self.subject,
            marks_teacher=self.teacher, exam_date='2045-09-10', start_time='09:00', end_time='10:00',
            maximum_marks='100', pass_marks='40',
        )

    def user(self, username, role, school):
        return User.objects.create_user(
            username=username, email=f'{username}@example.com', password='StrongTestPassword123!',
            role=role, school=school,
        )

    def mark_payload(self, **kwargs):
        data = {
            'student': str(self.student.uuid), 'enrollment': str(self.enrollment.uuid),
            'marks_obtained': '80.00', 'is_absent': False,
        }
        data.update(kwargs)
        return data

    def test_teacher_can_create_and_retrieve_marks_for_assigned_schedule(self):
        self.client.force_authenticate(self.teacher)
        url = reverse('schedule-marks-list-create', args=[self.schedule.pk])
        response = self.client.post(url, self.mark_payload(), format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(StudentMark.objects.get().entered_by, self.teacher)
        self.assertFalse(MarkAudit.objects.exists())
        self.assertEqual(self.client.get(url).status_code, status.HTTP_200_OK)

    def test_unassigned_teacher_cannot_read_schedule_marks(self):
        self.client.force_authenticate(self.other_teacher)
        response = self.client.get(reverse('schedule-marks-list-create', args=[self.schedule.pk]))
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_bulk_is_atomic_and_rejects_duplicate_students(self):
        self.client.force_authenticate(self.admin)
        url = reverse('schedule-marks-bulk-create', args=[self.schedule.pk])

        second_student = Student.objects.create(
            school=self.school, admission_number='MARK-002', first_name='Second Learner',
        )
        second_enrollment = Enrollment.objects.create(
            student=second_student, academic_year=self.year, classroom=self.classroom,
            class_section=self.section, start_date='2045-06-01',
        )
        first_valid = self.mark_payload()
        second_valid = {
            'student': str(second_student.uuid),
            'enrollment': str(second_enrollment.uuid),
            'marks_obtained': '70.00',
            'is_absent': False,
        }
        invalid_payloads = [
            ('malformed item shape', {'marks': [first_valid, 'not-an-object']}),
            ('missing required field', {
                'marks': [first_valid, {
                    'student': second_valid['student'],
                    'enrollment': second_valid['enrollment'],
                    'is_absent': False,
                }],
            }),
            ('marks exceed schedule maximum', {
                'marks': [first_valid, {**second_valid, 'marks_obtained': '100.01'}],
            }),
            ('negative marks', {
                'marks': [first_valid, {**second_valid, 'marks_obtained': '-0.01'}],
            }),
            ('duplicate student', {
                'marks': [first_valid, {**first_valid, 'marks_obtained': '70.00'}],
            }),
        ]

        for case, payload in invalid_payloads:
            with self.subTest(case=case):
                response = self.client.post(url, payload, format='json')
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
                self.assertTrue(response.data)
                self.assertEqual(StudentMark.objects.count(), 0)

        response = self.client.post(url, {'marks': [first_valid, second_valid]}, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(StudentMark.objects.count(), 2)

    def test_correction_requires_reason_and_creates_audit(self):
        mark = StudentMark.objects.create(
            schedule=self.schedule, student=self.student, enrollment=self.enrollment, marks_obtained='80',
            entered_by=self.teacher,
        )
        self.client.force_authenticate(self.teacher)
        url = reverse('student-mark-correction', args=[mark.pk])
        response = self.client.patch(url, {'marks_obtained': '75.00'}, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        response = self.client.patch(url, {'marks_obtained': '75.00', 'reason': 'Transcription correction'}, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        audit = MarkAudit.objects.get(mark=mark)
        self.assertEqual((audit.old_marks, audit.new_marks), (Decimal('80'), Decimal('75.00')))
        self.assertEqual(audit.changed_by, self.teacher)

    def test_published_correction_recalculates_only_result_snapshot(self):
        mark = StudentMark.objects.create(
            schedule=self.schedule, student=self.student, enrollment=self.enrollment, marks_obtained='80',
            entered_by=self.teacher,
        )
        publish_examination(self.exam.pk)
        self.exam.refresh_from_db()
        old_published_at = self.exam.published_at
        self.client.force_authenticate(self.admin)
        response = self.client.patch(
            reverse('student-mark-correction', args=[mark.pk]),
            {'marks_obtained': '30.00', 'reason': 'Verified answer review'}, format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        mark.refresh_from_db()
        result = ExamResult.objects.get(examination=self.exam, student=self.student)
        self.exam.refresh_from_db()
        self.assertEqual(mark.marks_obtained, Decimal('30.00'))
        self.assertEqual(result.total_marks, Decimal('30.00'))
        self.assertEqual(result.outcome, ExamResult.OutcomeChoices.FAIL)
        self.assertEqual(self.exam.status, Examination.StatusChoices.PUBLISHED)
        self.assertEqual(self.exam.published_at, old_published_at)
        self.assertEqual(MarkAudit.objects.count(), 1)


class ExaminationResultsAPITests(APITestCase):
    def setUp(self):
        self.school = SchoolProfile.objects.create(
            name='Published Results School', address='Address', phone='5656565656',
            email='published-results@example.com',
        )
        self.other_school = SchoolProfile.objects.create(
            name='Other Published Results School', address='Address', phone='5757575757',
            email='other-published-results@example.com',
        )
        self.year = AcademicYear.objects.create(school=self.school, start_year=2046, end_year=2047)
        self.other_year = AcademicYear.objects.create(school=self.other_school, start_year=2046, end_year=2047)
        self.classroom = ClassRoom.objects.create(school=self.school, class_number=6)
        self.section = ClassSection.objects.create(classroom=self.classroom, name='A')
        self.subject = Subject.objects.create(school=self.school, code='RESULTS-API', name='Science')
        self.admin = self.make_user('results_admin', RoleChoices.SCHOOL_ADMIN, self.school)
        self.principal = self.make_user('results_principal', RoleChoices.PRINCIPAL, self.school)
        self.teacher = self.make_user('results_teacher', RoleChoices.TEACHER, self.school)
        self.unassigned_teacher = self.make_user('results_unassigned', RoleChoices.TEACHER, self.school)
        self.student_user = self.make_user('results_student', RoleChoices.STUDENT, self.school)
        self.parent_user = self.make_user('results_parent', RoleChoices.PARENT, self.school)
        self.accountant = self.make_user('results_accountant', RoleChoices.ACCOUNTANT, self.school)
        self.student = self.make_student('RES-001', 'Asha', self.student_user)
        self.child_two = self.make_student('RES-002', 'Ben')
        self.unlinked_student = self.make_student('RES-003', 'Cara')
        self.parent = Parent.objects.create(
            school=self.school, first_name='Parent', last_name='One', user=self.parent_user,
        )
        for linked in (self.student, self.child_two):
            relationship = StudentParent(
                student=linked, parent=self.parent,
                relationship_type=StudentParent.RelationshipChoices.GUARDIAN,
            )
            relationship.full_clean()
            relationship.save()
        self.enrollments = [self.enroll(student, f'2046-06-0{n}') for n, student in enumerate(
            (self.student, self.child_two, self.unlinked_student), start=1,
        )]
        self.scheme = GradingScheme.objects.create(
            school=self.school, academic_year=self.year, name='Results Grades',
        )
        GradeBand.objects.create(
            grading_scheme=self.scheme, grade='F', minimum_percentage='0', maximum_percentage='50',
        )
        GradeBand.objects.create(
            grading_scheme=self.scheme, grade='A', minimum_percentage='50', maximum_percentage='100',
        )
        self.exam = Examination.objects.create(
            school=self.school, academic_year=self.year, name='Results Term',
            exam_type=Examination.ExamTypeChoices.TERM, start_date='2046-09-01', end_date='2046-09-30',
            grading_scheme=self.scheme,
        )
        self.schedule = ExaminationSchedule.objects.create(
            examination=self.exam, class_section=self.section, subject=self.subject,
            marks_teacher=self.teacher, exam_date='2046-09-10', start_time='09:00', end_time='10:00',
            maximum_marks='100', pass_marks='40',
        )
        for index, (student, enrollment) in enumerate(zip(
            (self.student, self.child_two, self.unlinked_student), self.enrollments,
        )):
            StudentMark.objects.create(
                schedule=self.schedule, student=student, enrollment=enrollment,
                marks_obtained=str(80 - index * 10), entered_by=self.teacher,
            )
        self.other_exam = Examination.objects.create(
            school=self.other_school, academic_year=self.other_year, name='Foreign Results',
            exam_type=Examination.ExamTypeChoices.TERM, start_date='2046-09-01', end_date='2046-09-30',
        )
        self.other_student = Student.objects.create(
            school=self.other_school, admission_number='FOREIGN-001', first_name='Foreign',
        )

    def make_user(self, username, role, school):
        return User.objects.create_user(
            username=username, email=f'{username}@example.com', password='StrongTestPassword123!',
            role=role, school=school,
        )

    def make_student(self, admission_number, first_name, user=None):
        student = Student(
            school=self.school, admission_number=admission_number,
            first_name=first_name, user=user,
        )
        student.full_clean()
        student.save()
        return student

    def enroll(self, student, start_date):
        enrollment = Enrollment(
            student=student, academic_year=self.year, classroom=self.classroom,
            class_section=self.section, start_date=start_date,
        )
        enrollment.full_clean()
        enrollment.save()
        return enrollment

    def publish(self):
        return publish_examination(self.exam.pk)

    def test_admin_publication_and_already_published_response(self):
        self.client.force_authenticate(self.admin)
        url = reverse('examination-publish', args=[self.exam.pk])
        response = self.client.post(url, {}, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data['result_count'], 3)
        self.assertEqual(response.data['status'], Examination.StatusChoices.PUBLISHED)
        self.assertEqual(self.client.post(url, {}, format='json').status_code, status.HTTP_409_CONFLICT)

    def test_publication_is_school_scoped_and_staff_only(self):
        self.client.force_authenticate(self.admin)
        self.assertEqual(
            self.client.post(reverse('examination-publish', args=[self.other_exam.pk]), {}, format='json').status_code,
            status.HTTP_404_NOT_FOUND,
        )
        for user in (self.teacher, self.student_user, self.parent_user, self.accountant):
            with self.subTest(role=user.role):
                self.client.force_authenticate(user)
                self.assertEqual(
                    self.client.post(reverse('examination-publish', args=[self.exam.pk]), {}, format='json').status_code,
                    status.HTTP_403_FORBIDDEN,
                )

    def test_incomplete_publication_is_rejected_without_publishing(self):
        ExaminationSchedule.objects.create(
            examination=self.exam, class_section=self.section,
            subject=Subject.objects.create(school=self.school, code='RESULTS-OTHER', name='History'),
            marks_teacher=self.teacher, exam_date='2046-09-11', start_time='10:00', end_time='11:00',
            maximum_marks='100', pass_marks='40',
        )
        self.client.force_authenticate(self.admin)
        response = self.client.post(reverse('examination-publish', args=[self.exam.pk]), {}, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.exam.refresh_from_db()
        self.assertNotEqual(self.exam.status, Examination.StatusChoices.PUBLISHED)
        self.assertFalse(ExamResult.objects.filter(examination=self.exam).exists())

    def test_unpublished_results_are_hidden_and_staff_result_lists_paginate(self):
        self.client.force_authenticate(self.admin)
        url = reverse('examination-results', args=[self.exam.pk])
        self.assertEqual(self.client.get(url).status_code, status.HTTP_404_NOT_FOUND)
        self.publish()
        response = self.client.get(url, {'page_size': 1, 'page': 2})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['count'], 3)
        self.assertEqual(len(response.data['results']), 1)
        self.assertIsNotNone(response.data['next'])

    def test_principal_can_read_results_and_teacher_is_limited_to_assigned_sections(self):
        self.publish()
        self.client.force_authenticate(self.principal)
        response = self.client.get(reverse('examination-results', args=[self.exam.pk]))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['count'], 3)
        self.client.force_authenticate(self.teacher)
        response = self.client.get(reverse(
            'examination-section-results', args=[self.exam.pk, self.section.pk],
        ))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['count'], 3)
        self.client.force_authenticate(self.unassigned_teacher)
        response = self.client.get(reverse(
            'examination-section-results', args=[self.exam.pk, self.section.pk],
        ))
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_student_sees_only_own_results_even_with_client_student_filter(self):
        self.publish()
        self.client.force_authenticate(self.student_user)
        response = self.client.get(reverse('my-examination-results'), {'student_id': self.child_two.pk})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['count'], 1)
        self.assertEqual(response.data['results'][0]['student'], self.student.pk)

    def test_parent_sees_only_active_linked_children_and_not_after_relationship_deactivation(self):
        self.publish()
        self.client.force_authenticate(self.parent_user)
        response = self.client.get(reverse('my-examination-results'))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['count'], 2)
        self.assertNotIn(self.unlinked_student.pk, [row['student'] for row in response.data['results']])
        relation = StudentParent.objects.get(student=self.child_two, parent=self.parent)
        relation.active_status = False
        relation.save()
        response = self.client.get(reverse('my-examination-results'))
        self.assertEqual(response.data['count'], 1)

    def test_cross_school_student_results_and_unauthorized_roles_are_denied(self):
        self.publish()
        self.client.force_authenticate(self.admin)
        response = self.client.get(reverse('staff-student-results', args=[self.other_student.pk]))
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.client.force_authenticate(self.accountant)
        response = self.client.get(reverse('examination-results', args=[self.exam.pk]))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class FeeManagementAPITests(APITestCase):
    def setUp(self):
        self.school = SchoolProfile.objects.create(name='Fee School', address='A', phone='123', email='fee@example.com')
        self.other_school = SchoolProfile.objects.create(name='Other Fee School', address='B', phone='456', email='otherfee@example.com')
        self.admin = User.objects.create_user(username='feeadmin', email='feeadmin@example.com', password='Pass123!x', role=RoleChoices.SCHOOL_ADMIN, school=self.school)
        self.accountant = User.objects.create_user(username='feeaccountant', email='accountant@example.com', password='Pass123!x', role=RoleChoices.ACCOUNTANT, school=self.school)
        self.principal = User.objects.create_user(username='feeprincipal', email='principal@example.com', password='Pass123!x', role=RoleChoices.PRINCIPAL, school=self.school)
        self.student_user = User.objects.create_user(username='feestudent', email='studentfee@example.com', password='Pass123!x', role=RoleChoices.STUDENT, school=self.school)
        self.parent_user = User.objects.create_user(username='feeparent', email='parentfee@example.com', password='Pass123!x', role=RoleChoices.PARENT, school=self.school)
        self.other_admin = User.objects.create_user(username='otherfeeadmin', email='otheradminfee@example.com', password='Pass123!x', role=RoleChoices.SCHOOL_ADMIN, school=self.other_school)
        self.year = AcademicYear.objects.create(school=self.school, start_year=2026, end_year=2027)
        self.classroom = ClassRoom.objects.create(school=self.school, class_number=1)
        self.section = ClassSection.objects.create(classroom=self.classroom, name='A')
        self.student = Student.objects.create(school=self.school, admission_number='F001', first_name='Fee', last_name='Student', user=self.student_user)
        self.enrollment = Enrollment.objects.create(student=self.student, academic_year=self.year, classroom=self.classroom, class_section=self.section)
        self.parent = Parent.objects.create(school=self.school, first_name='Fee', last_name='Parent', user=self.parent_user)
        self.relationship = StudentParent.objects.create(student=self.student, parent=self.parent, relationship_type=StudentParent.RelationshipChoices.GUARDIAN)
        self.category = FeeCategory.objects.create(school=self.school, name='Tuition')
        self.structure = FeeStructure.objects.create(school=self.school, academic_year=self.year, category=self.category, classroom=self.classroom, amount=Decimal('100.00'))
        self.fee = assign_student_fee(school_id=self.school.pk, enrollment_id=self.enrollment.pk, fee_structure_id=self.structure.pk)

    def pay(self, amount, actor=None):
        return record_fee_payment(
            school_id=self.school.pk, student_fee_id=self.fee.pk,
            amount=Decimal(amount), payment_date=timezone.localdate(),
            payment_method=FeePayment.PaymentMethodChoices.CASH,
            recorded_by=actor or self.admin,
        )

    def test_partial_full_and_overpayment_keep_ledger_consistent(self):
        first = self.pay('35.00')
        self.fee.refresh_from_db()
        self.assertEqual(first.receipt.amount, Decimal('35.00'))
        self.assertEqual(self.fee.amount_paid, Decimal('35.00'))
        self.assertEqual(self.fee.outstanding_balance, Decimal('65.00'))
        second = self.pay('65.00', self.accountant)
        self.fee.refresh_from_db()
        self.assertEqual(self.fee.payment_status, StudentFee.PaymentStatusChoices.PAID)
        self.assertEqual(self.fee.outstanding_balance, Decimal('0.00'))
        with self.assertRaises(FeePaymentError):
            self.pay('0.01')
        self.assertEqual(FeePayment.objects.filter(student_fee=self.fee).count(), 2)
        self.assertEqual(PaymentReceipt.objects.filter(payment__student_fee=self.fee).count(), 2)
        self.assertNotEqual(first.pk, second.pk)

    def test_api_assignment_payment_receipt_and_student_parent_scoping(self):
        # Second assignment is rejected by uniqueness without creating a duplicate.
        self.client.force_authenticate(self.admin)
        response = self.client.post(reverse('student-fee-list-create'), {'enrollment': self.enrollment.pk, 'fee_structure': self.structure.pk}, format='json')
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        payment_response = self.client.post(reverse('student-fee-payments', args=[self.fee.pk]), {
            'amount': '20.00', 'payment_method': 'cash',
        }, format='json')
        self.assertEqual(payment_response.status_code, status.HTTP_201_CREATED)
        receipt_id = PaymentReceipt.objects.get(payment_id=payment_response.data['id']).pk
        self.client.force_authenticate(self.student_user)
        response = self.client.get(reverse('my-fee-summary'))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['outstanding_balance'], Decimal('80.00'))
        self.assertEqual(self.client.get(reverse('fee-receipt-detail', args=[receipt_id])).status_code, status.HTTP_200_OK)
        self.client.force_authenticate(self.parent_user)
        self.assertEqual(self.client.get(reverse('my-fee-summary')).data['students'][0]['student_id'], self.student.pk)
        self.client.force_authenticate(self.principal)
        self.assertEqual(self.client.post(reverse('student-fee-payments', args=[self.fee.pk]), {'amount': '1.00', 'payment_method': 'cash'}, format='json').status_code, status.HTTP_403_FORBIDDEN)

    def test_cross_school_records_are_not_disclosed_and_student_cannot_read_other_student(self):
        self.client.force_authenticate(self.other_admin)
        self.assertEqual(self.client.get(reverse('student-fee-detail', args=[self.fee.pk])).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(self.client.get(reverse('fee-category-detail', args=[self.category.pk])).status_code, status.HTTP_404_NOT_FOUND)

    def test_duplicate_active_category_and_structure_rejected_by_database(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            FeeCategory.objects.create(school=self.school, name=self.category.name)
        with self.assertRaises(IntegrityError), transaction.atomic():
            FeeStructure.objects.create(school=self.school, academic_year=self.year, category=self.category, classroom=self.classroom, amount=Decimal('25.00'))

    def test_category_soft_deactivation_and_parent_relationship_revocation(self):
        self.client.force_authenticate(self.admin)
        response = self.client.delete(reverse('fee-category-detail', args=[self.category.pk]))
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.category.refresh_from_db()
        self.assertFalse(self.category.active_status)
        self.client.force_authenticate(self.parent_user)
        self.assertEqual(self.client.get(reverse('my-fee-summary')).data['outstanding_balance'], Decimal('100.00'))
        self.relationship.active_status = False
        self.relationship.save(update_fields=['active_status', 'updated_at'])
        self.assertEqual(self.client.get(reverse('my-fee-summary')).data['students'], [])

    def test_receipt_failure_rolls_back_payment_and_balance(self):
        original_save = PaymentReceipt.save

        def fail_save(receipt, *args, **kwargs):
            if receipt.pk is None:
                raise IntegrityError('simulated receipt write failure')
            return original_save(receipt, *args, **kwargs)

        with patch.object(PaymentReceipt, 'save', fail_save):
            with self.assertRaises(FeePaymentError):
                self.pay('10.00')
        self.fee.refresh_from_db()
        self.assertEqual(self.fee.amount_paid, Decimal('0.00'))
        self.assertFalse(FeePayment.objects.filter(student_fee=self.fee).exists())
        self.assertFalse(PaymentReceipt.objects.filter(payment__student_fee=self.fee).exists())

    def test_invalid_payment_amounts_and_student_admin_endpoint_denied(self):
        self.client.force_authenticate(self.admin)
        url = reverse('student-fee-payments', args=[self.fee.pk])
        for amount in ('0.00', '-1.00', '100.01'):
            response = self.client.post(url, {'amount': amount, 'payment_method': 'cash'}, format='json')
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.client.force_authenticate(self.student_user)
        response = self.client.post(reverse('fee-category-list-create'), {'name': 'Hack'}, format='json')
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


@skipUnless(connection.vendor == 'mysql', 'Fee payment concurrency regression requires MySQL.')
class ConcurrentFeePaymentTests(TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        self.school = SchoolProfile.objects.create(name='Concurrent Fees', address='A', phone='123', email='concurrentfee@example.com')
        self.user = User.objects.create_user(username='concurrentfeeadmin', email='concurrentfeeadmin@example.com', password='Pass123!x', role=RoleChoices.SCHOOL_ADMIN, school=self.school)
        self.year = AcademicYear.objects.create(school=self.school, start_year=2026, end_year=2027)
        self.room = ClassRoom.objects.create(school=self.school, class_number=1)
        self.section = ClassSection.objects.create(classroom=self.room, name='A')
        self.student = Student.objects.create(school=self.school, admission_number='CF001', first_name='Concurrent')
        enrollment = Enrollment.objects.create(student=self.student, academic_year=self.year, classroom=self.room, class_section=self.section)
        category = FeeCategory.objects.create(school=self.school, name='Tuition')
        structure = FeeStructure.objects.create(school=self.school, academic_year=self.year, category=category, classroom=self.room, amount=Decimal('100.00'))
        self.fee = assign_student_fee(school_id=self.school.pk, enrollment_id=enrollment.pk, fee_structure_id=structure.pk)

    def test_parallel_payments_cannot_overpay_balance(self):
        barrier = threading.Barrier(2)
        results = []
        errors = []

        def submit():
            connections['default'].close()
            try:
                user = User.objects.get(pk=self.user.pk)
                barrier.wait(timeout=10)
                result = record_fee_payment(
                    school_id=self.school.pk, student_fee_id=self.fee.pk,
                    amount=Decimal('70.00'), payment_date=timezone.localdate(),
                    payment_method=FeePayment.PaymentMethodChoices.CASH, recorded_by=user,
                )
                results.append(result.pk)
            except FeePaymentError as exc:
                errors.append(str(exc))
            except Exception as exc:
                errors.append(f'unexpected: {exc!r}')
            finally:
                connections['default'].close()

        threads = [threading.Thread(target=submit) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        self.assertTrue(all(not thread.is_alive() for thread in threads), 'Payment worker did not finish.')
        self.assertEqual(len(results), 1)
        self.assertEqual(len(errors), 1)
        self.fee.refresh_from_db()
        self.assertEqual(self.fee.amount_paid, Decimal('70.00'))
        self.assertEqual(FeePayment.objects.filter(student_fee=self.fee).count(), 1)
        self.assertEqual(PaymentReceipt.objects.filter(payment__student_fee=self.fee).count(), 1)

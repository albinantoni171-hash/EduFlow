from datetime import time
from decimal import Decimal
from unittest.mock import Mock, patch

from django.test import TestCase, override_settings
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from authentication.models import RoleChoices, User
from utilities.models import (
    AcademicYear,
    AttendanceRecord,
    ClassRoom,
    ClassSection,
    Enrollment,
    Examination,
    ExaminationSchedule,
    GradeBand,
    GradingScheme,
    Parent,
    PeriodTiming,
    SchoolProfile,
    Student,
    StudentMark,
    StudentParent,
    Subject,
    TimetableEntry,
)
from utilities.services import publish_examination

from .services import AIConfigurationError, AIServiceError, calculate_academic_insights, collect_school_context, generate_explanation


class AIAssistantTests(TestCase):
    def setUp(self):
        cache.clear()
        self.school = SchoolProfile.objects.create(
            name='AI School', address='Address', phone='1111111111', email='ai@example.com',
        )
        self.other_school = SchoolProfile.objects.create(
            name='Other AI School', address='Address', phone='2222222222', email='other-ai@example.com',
        )
        self.year = AcademicYear.objects.create(school=self.school, start_year=2048, end_year=2049, is_current=True)
        self.classroom = ClassRoom.objects.create(school=self.school, class_number=4)
        self.section = ClassSection.objects.create(classroom=self.classroom, name='A')
        self.subject = Subject.objects.create(school=self.school, code='AI-MATH', name='Mathematics')
        self.admin = self.make_user('ai-admin', RoleChoices.SCHOOL_ADMIN, self.school)
        self.teacher = self.make_user('ai-teacher', RoleChoices.TEACHER, self.school)
        self.student_user = self.make_user('ai-student', RoleChoices.STUDENT, self.school)
        self.parent_user = self.make_user('ai-parent', RoleChoices.PARENT, self.school)
        self.accountant = self.make_user('ai-accountant', RoleChoices.ACCOUNTANT, self.school)
        self.student = Student.objects.create(
            school=self.school, admission_number='AI-001', first_name='Learner', user=self.student_user,
        )
        self.enrollment = Enrollment.objects.create(
            student=self.student, academic_year=self.year, classroom=self.classroom,
            class_section=self.section, start_date=timezone.localdate(),
        )
        parent = Parent.objects.create(school=self.school, first_name='Guardian', user=self.parent_user)
        self.relationship = StudentParent.objects.create(
            student=self.student, parent=parent, relationship_type=StudentParent.RelationshipChoices.GUARDIAN,
        )
        self.client = APIClient()

    def make_user(self, username, role, school):
        return User.objects.create_user(
            username=username, email=f'{username}@example.com', password='StrongTestPassword123!',
            role=role, school=school,
        )

    def publish_sample_results(self):
        scheme = GradingScheme.objects.create(school=self.school, academic_year=self.year, name='AI Grades')
        GradeBand.objects.create(grading_scheme=scheme, grade='F', minimum_percentage='0', maximum_percentage='50')
        GradeBand.objects.create(grading_scheme=scheme, grade='A', minimum_percentage='50', maximum_percentage='100')
        today = timezone.localdate()
        exam = Examination.objects.create(
            school=self.school, academic_year=self.year, grading_scheme=scheme,
            name='AI Term Exam', exam_type=Examination.ExamTypeChoices.TERM,
            start_date=today, end_date=today,
        )
        schedule = ExaminationSchedule.objects.create(
            examination=exam, class_section=self.section, subject=self.subject,
            marks_teacher=self.teacher, exam_date=today, start_time=time(9), end_time=time(10),
            maximum_marks='100', pass_marks='40',
        )
        StudentMark.objects.create(
            schedule=schedule, student=self.student, enrollment=self.enrollment,
            marks_obtained=Decimal('80.00'),
        )
        publish_examination(exam.pk)
        return exam

    @override_settings(GEMINI_API_KEY='test-key', GEMINI_MODEL='gemini-test')
    def test_assistant_scope_is_django_controlled_and_school_isolated(self):
        other_user = self.make_user('foreign-student', RoleChoices.STUDENT, self.other_school)
        other_year = AcademicYear.objects.create(school=self.other_school, start_year=2048, end_year=2049, is_current=True)
        other_room = ClassRoom.objects.create(school=self.other_school, class_number=4)
        other_section = ClassSection.objects.create(classroom=other_room, name='A')
        other_student = Student.objects.create(school=self.other_school, admission_number='OTHER-1', first_name='Other', user=other_user)
        Enrollment.objects.create(student=other_student, academic_year=other_year, classroom=other_room, class_section=other_section)
        self.client.force_authenticate(self.admin)
        with patch('ai_assistant.views.generate_explanation', return_value='One active learner is enrolled.') as generate:
            response = self.client.post(reverse('ai-assistant-ask'), {'question': 'How many students are enrolled?'}, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['data_used']['active_enrollment_count'], 1)
        self.assertEqual(generate.call_args.args[1]['active_enrollment_count'], 1)

    @override_settings(GEMINI_API_KEY='test-key', GEMINI_MODEL='gemini-test')
    def test_student_and_parent_can_only_resolve_their_own_active_relationship_scope(self):
        foreign_student = Student.objects.create(school=self.school, admission_number='AI-002', first_name='Private')
        self.client.force_authenticate(self.student_user)
        with self.assertRaises(LookupError):
            collect_school_context(self.student_user, scope_type='student', student_id=foreign_student.pk)
        self.client.force_authenticate(self.parent_user)
        self.relationship.active_status = False
        self.relationship.save(update_fields=['active_status', 'updated_at'])
        with self.assertRaises(LookupError):
            collect_school_context(self.parent_user, scope_type='student', student_id=self.student.pk)
        response = self.client.post(reverse('ai-assistant-ask'), {'question': 'How is my child doing?', 'scope_type': 'student', 'student_id': self.student.pk}, format='json')
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_teacher_data_is_limited_to_current_assigned_sections(self):
        other_section = ClassSection.objects.create(classroom=self.classroom, name='B')
        other_student = Student.objects.create(school=self.school, admission_number='AI-002', first_name='Second')
        Enrollment.objects.create(student=other_student, academic_year=self.year, classroom=self.classroom, class_section=other_section)
        PeriodTiming.objects.create(school=self.school, period_number=1, name='Period 1', start_time=time(9), end_time=time(10))
        TimetableEntry.objects.create(
            academic_year=self.year, class_section=self.section, subject=self.subject,
            teacher=self.teacher, day_of_week=0, period=PeriodTiming.objects.get(school=self.school),
        )
        context = collect_school_context(self.teacher)
        self.assertEqual(context['active_enrollment_count'], 1)
        with self.assertRaises(LookupError):
            collect_school_context(self.teacher, scope_type='class_section', section_id=other_section.pk)

    def test_academic_metrics_are_calculated_deterministically_in_django(self):
        self.publish_sample_results()
        metrics = calculate_academic_insights(self.admin)['calculated_data']
        self.assertEqual(metrics['published_result_count'], 1)
        self.assertEqual(metrics['class_average_percentage'], '80.00')
        self.assertEqual(metrics['pass_count'], 1)
        self.assertEqual(metrics['fail_count'], 0)
        self.assertEqual(metrics['subject_averages'][0]['average_percentage'], '80.00')
        self.assertEqual(metrics['performance_trend'], [])

    @override_settings(GEMINI_API_KEY='', GEMINI_MODEL='gemini-test')
    def test_missing_gemini_configuration_is_graceful(self):
        with self.assertRaises(AIConfigurationError):
            generate_explanation('test', {})
        self.client.force_authenticate(self.admin)
        response = self.client.post(reverse('ai-assistant-ask'), {'question': 'How many students?'}, format='json')
        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)

    @override_settings(GEMINI_API_KEY='test-key', GEMINI_MODEL='gemini-test', GEMINI_TIMEOUT_MS=12345)
    def test_official_sdk_call_uses_timeout_no_tools_and_closes_client(self):
        fake_client = Mock()
        fake_client.models.generate_content.return_value.text = 'A concise answer.'
        with patch('google.genai.Client', return_value=fake_client) as client_factory:
            answer = generate_explanation('explain', {'count': 2}, 'Question')
        self.assertEqual(answer, 'A concise answer.')
        self.assertEqual(client_factory.call_args.kwargs['api_key'], 'test-key')
        self.assertEqual(client_factory.call_args.kwargs['http_options'].timeout, 12345)
        self.assertIsNone(fake_client.models.generate_content.call_args.kwargs['config'].tools)
        fake_client.close.assert_called_once()

    @override_settings(GEMINI_API_KEY='test-key', GEMINI_MODEL='gemini-test')
    def test_gemini_failure_is_sanitized_and_report_is_a_reviewable_draft(self):
        fake_client = Mock()
        fake_client.models.generate_content.side_effect = TimeoutError('secret-bearing request details')
        with patch('google.genai.Client', return_value=fake_client):
            with self.assertRaises(AIServiceError):
                generate_explanation('test', {}, 'Question')
        self.client.force_authenticate(self.admin)
        with patch('ai_assistant.views.generate_explanation', return_value='Review this draft.'):
            response = self.client.post(reverse('ai-report-generate'), {'report_type': 'attendance'}, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.data['editable'])
        self.assertTrue(response.data['human_review_required'])
        self.assertFalse(response.data['published'])
        self.assertFalse(response.data['sent'])

    def test_permissions_validation_and_parent_message_scope(self):
        self.client.force_authenticate(self.accountant)
        response = self.client.post(reverse('ai-academic-insights'), {}, format='json')
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.client.force_authenticate(self.admin)
        malformed = self.client.post(reverse('ai-assistant-ask'), {'question': 'x', 'scope_type': 'student'}, format='json')
        self.assertEqual(malformed.status_code, status.HTTP_400_BAD_REQUEST)
        missing_student = self.client.post(reverse('ai-report-generate'), {'report_type': 'parent_message'}, format='json')
        self.assertEqual(missing_student.status_code, status.HTTP_400_BAD_REQUEST)

    @override_settings(REST_FRAMEWORK={
        'DEFAULT_AUTHENTICATION_CLASSES': ['rest_framework_simplejwt.authentication.JWTAuthentication'],
        'DEFAULT_THROTTLE_RATES': {'ai_assistant': '1/minute'},
    })
    @override_settings(GEMINI_API_KEY='test-key', GEMINI_MODEL='gemini-test')
    def test_ai_endpoint_throttling(self):
        self.client.force_authenticate(self.admin)
        with patch('rest_framework.throttling.ScopedRateThrottle.THROTTLE_RATES', {'ai_assistant': '1/minute'}):
            with patch('ai_assistant.views.generate_explanation', return_value='Answer'):
                first = self.client.post(reverse('ai-assistant-ask'), {'question': 'How many students?'}, format='json')
                second = self.client.post(reverse('ai-assistant-ask'), {'question': 'How many students?'}, format='json')
        self.assertEqual(first.status_code, status.HTTP_200_OK)
        self.assertEqual(second.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

from rest_framework import status
from rest_framework.permissions import BasePermission
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from .serializers import AcademicInsightSerializer, AssistantQuestionSerializer, ReportRequestSerializer
from .services import (
    AIConfigurationError,
    AIServiceError,
    calculate_academic_insights,
    collect_school_context,
    generate_explanation,
)


ALLOWED_AI_ROLES = {'school_admin', 'principal', 'teacher', 'student', 'parent', 'accountant'}


class IsActiveSchoolAIUser(BasePermission):
    def has_permission(self, request, view):
        user = request.user
        return bool(
            user.is_authenticated and user.is_active and user.school_id
            and user.school.active_status and user.role in ALLOWED_AI_ROLES
        )


class AIEndpoint(APIView):
    permission_classes = [IsActiveSchoolAIUser]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'ai_assistant'

    def error_response(self, exc):
        if isinstance(exc, LookupError):
            return Response({'detail': str(exc)}, status=status.HTTP_404_NOT_FOUND)
        if isinstance(exc, ValueError):
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        if isinstance(exc, AIConfigurationError):
            return Response({'detail': str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        return Response({'detail': 'AI service is temporarily unavailable.'}, status=status.HTTP_503_SERVICE_UNAVAILABLE)


class SchoolAssistantView(AIEndpoint):
    def post(self, request):
        serializer = AssistantQuestionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            context = collect_school_context(
                request.user,
                question=data['question'],
                scope_type=data.get('scope_type', 'school'),
                section_id=data.get('section_id'),
                student_id=data.get('student_id'),
            )
            if request.user.role == 'teacher':
                context.pop('outstanding_fee_total', None)
            lowered_question = data['question'].casefold()
            if any(word in lowered_question for word in ('attendance', 'absent', 'absence', 'present')):
                allowed_fields = {'attendance_record_count', 'attendance_percent', 'low_attendance_students'}
                task = 'Answer an attendance question from the supplied attendance aggregates.'
            elif any(word in lowered_question for word in ('fee', 'fees', 'outstanding', 'balance', 'payment')):
                allowed_fields = {'fee_assignment_count', 'outstanding_fee_total'}
                task = 'Answer a fee question from the supplied fee aggregates.'
            elif any(word in lowered_question for word in ('academic', 'performance', 'marks', 'grade', 'pass', 'fail', 'subject', 'exam', 'result')):
                allowed_fields = {
                    'published_result_count', 'average_published_percentage', 'pass_count',
                    'fail_count', 'subject_average_mark_values',
                }
                task = 'Answer an academic question from the supplied published-result aggregates.'
            elif any(word in lowered_question for word in ('student', 'enroll', 'class')):
                allowed_fields = {'active_enrollment_count'}
                task = 'Answer an enrollment question from the supplied enrollment aggregate.'
            else:
                allowed_fields = {'active_enrollment_count'}
                task = 'Answer briefly using only the supplied enrollment aggregate, or say the data is insufficient.'
            context = {key: value for key, value in context.items() if key in allowed_fields}
            answer = generate_explanation(task, context, data['question'])
        except (LookupError, ValueError, AIConfigurationError, AIServiceError) as exc:
            return self.error_response(exc)
        return Response({
            'answer': answer,
            'source': 'Django-authorized deterministic school aggregates',
            'data_used': context,
            'generated_by_ai': True,
        })


class AcademicInsightsView(AIEndpoint):
    def post(self, request):
        if request.user.role == 'accountant':
            return Response({'detail': 'You do not have permission to access academic insights.'}, status=status.HTTP_403_FORBIDDEN)
        serializer = AcademicInsightSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            calculated = calculate_academic_insights(
                request.user,
                scope_type=data.get('scope_type', 'school'),
                section_id=data.get('section_id'),
                student_id=data.get('student_id'),
            )
            explanation = generate_explanation(
                'Explain the application-calculated academic performance data. Do not recalculate it.',
                calculated['calculated_data'], data.get('question', ''),
            )
        except (LookupError, ValueError, AIConfigurationError, AIServiceError) as exc:
            return self.error_response(exc)
        return Response({
            'calculated_data': calculated['calculated_data'],
            'student_percentages': calculated['student_percentages'],
            'ai_interpretation': explanation,
            'interpretation_is_not_authoritative': True,
        })


class ReportGeneratorView(AIEndpoint):
    def post(self, request):
        serializer = ReportRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        report_type = data['report_type']
        if request.user.role == 'accountant':
            return Response({'detail': 'You do not have permission to generate reports.'}, status=403)
        if report_type == 'parent_message' and request.user.role not in {'school_admin', 'principal', 'teacher'}:
            return Response({'detail': 'Only authorized school staff may draft parent messages.'}, status=403)
        try:
            if report_type in {'academic', 'parent_message'}:
                source = calculate_academic_insights(
                    request.user,
                    scope_type=data.get('scope_type', 'school'),
                    section_id=data.get('section_id'),
                    student_id=data.get('student_id'),
                )['calculated_data']
                if report_type == 'parent_message':
                    attendance = collect_school_context(
                        request.user,
                        scope_type=data.get('scope_type', 'school'),
                        section_id=data.get('section_id'),
                        student_id=data.get('student_id'),
                    )
                    source = {
                        'academic': source,
                        'attendance_percent': attendance['attendance_percent'],
                        'attendance_record_count': attendance['attendance_record_count'],
                    }
            else:
                source = collect_school_context(
                    request.user,
                    scope_type=data.get('scope_type', 'school'),
                    section_id=data.get('section_id'),
                    student_id=data.get('student_id'),
                )
                source = {
                    'attendance_record_count': source['attendance_record_count'],
                    'attendance_percent': source['attendance_percent'],
                    'low_attendance_students': source['low_attendance_students'],
                }
            task = {
                'attendance': 'Write a concise attendance report from the supplied aggregates.',
                'academic': 'Write an academic performance report explaining calculated figures without changing them.',
                'parent_message': 'Draft a respectful parent message based only on the supplied anonymous academic or attendance figures. Do not include names or claims not present in the data.',
            }[report_type]
            draft_body = generate_explanation(task, source, data.get('instructions', ''))
        except (LookupError, ValueError, AIConfigurationError, AIServiceError) as exc:
            return self.error_response(exc)
        title = {
            'attendance': 'Attendance Report Draft',
            'academic': 'Academic Performance Report Draft',
            'parent_message': 'Parent Message Draft',
        }[report_type]
        return Response({
            'draft': {'title': title, 'body': draft_body},
            'report_type': report_type,
            'source_data': source,
            'editable': True,
            'human_review_required': True,
            'published': False,
            'sent': False,
        }, status=status.HTTP_200_OK)

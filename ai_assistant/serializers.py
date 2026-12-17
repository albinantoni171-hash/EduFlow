from rest_framework import serializers


class ScopeInputSerializer(serializers.Serializer):
    scope_type = serializers.ChoiceField(
        choices=('school', 'class_section', 'student'), default='school', required=False,
    )
    section_id = serializers.IntegerField(min_value=1, required=False)
    student_id = serializers.IntegerField(min_value=1, required=False)

    def validate(self, attrs):
        scope_type = attrs.get('scope_type', 'school')
        if scope_type == 'class_section' and 'section_id' not in attrs:
            raise serializers.ValidationError({'section_id': 'This field is required for class-section scope.'})
        if scope_type == 'student' and 'student_id' not in attrs:
            raise serializers.ValidationError({'student_id': 'This field is required for student scope.'})
        if scope_type != 'class_section' and 'section_id' in attrs:
            raise serializers.ValidationError({'section_id': 'Only valid for class-section scope.'})
        if scope_type != 'student' and 'student_id' in attrs:
            raise serializers.ValidationError({'student_id': 'Only valid for student scope.'})
        return attrs


class AssistantQuestionSerializer(ScopeInputSerializer):
    question = serializers.CharField(min_length=3, max_length=1000, trim_whitespace=True)


class AcademicInsightSerializer(ScopeInputSerializer):
    question = serializers.CharField(max_length=800, required=False, allow_blank=True, default='')


class ReportRequestSerializer(ScopeInputSerializer):
    report_type = serializers.ChoiceField(choices=('attendance', 'academic', 'parent_message'))
    instructions = serializers.CharField(max_length=800, required=False, allow_blank=True, default='')

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if attrs['report_type'] == 'parent_message' and attrs.get('scope_type', 'school') != 'student':
            raise serializers.ValidationError({'student_id': 'Parent-message drafts require one authorized student scope.'})
        return attrs

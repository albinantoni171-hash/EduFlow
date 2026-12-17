from decimal import Decimal

from rest_framework import serializers
from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils import timezone

from authentication.models import User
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
    StudentMark,
    StudentParent,
    Subject,
    TimetableEntry,
)


def teacher_has_active_attendance_assignment(teacher, academic_year_id, class_section_id):
    return TimetableEntry.objects.filter(
        teacher_id=teacher.pk,
        teacher__is_active=True,
        teacher__school_id=teacher.school_id,
        academic_year_id=academic_year_id,
        academic_year__school_id=teacher.school_id,
        academic_year__active_status=True,
        class_section_id=class_section_id,
        class_section__active_status=True,
        class_section__classroom__active_status=True,
        class_section__classroom__school_id=teacher.school_id,
        active_status=True,
    ).exists()


class SchoolProfileSerializer(serializers.ModelSerializer):

    class Meta:
        model = SchoolProfile
        fields = '__all__'
        read_only_fields = ['active_status']


class AcademicYearSerializer(serializers.ModelSerializer):
    name = serializers.ReadOnlyField()
    school = serializers.PrimaryKeyRelatedField(read_only=True)

    class Meta:
        model = AcademicYear
        fields = [
            'id',
            'uuid',
            'name',
            'start_year',
            'end_year',
            'is_current',
            'school',
            'active_status',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['uuid', 'school', 'active_status', 'is_current', 'created_at', 'updated_at']

    def validate(self, attrs):
        start_year = attrs.get('start_year')
        end_year = attrs.get('end_year')

        if self.instance is not None:
            start_year = start_year if start_year is not None else self.instance.start_year
            end_year = end_year if end_year is not None else self.instance.end_year

        if start_year is not None and end_year is not None and end_year != start_year + 1:
            raise serializers.ValidationError({'end_year': 'End year must be exactly one year after start year.'})

        school = self.context['request'].user.school
        duplicate_year = AcademicYear.objects.filter(school=school, start_year=start_year)
        if self.instance is not None:
            duplicate_year = duplicate_year.exclude(pk=self.instance.pk)
        if start_year is not None and duplicate_year.exists():
            raise serializers.ValidationError({'start_year': 'This academic year already exists for this school.'})

        return attrs


class ClassRoomSerializer(serializers.ModelSerializer):
    class_number = serializers.IntegerField(min_value=1, max_value=12)
    name = serializers.ReadOnlyField()
    school = serializers.PrimaryKeyRelatedField(read_only=True)

    class Meta:
        model = ClassRoom
        fields = [
            'id',
            'uuid',
            'name',
            'class_number',
            'school',
            'active_status',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['uuid', 'school', 'active_status', 'created_at', 'updated_at']

    def validate(self, attrs):
        class_number = attrs.get('class_number')
        if self.instance is not None and class_number is None:
            class_number = self.instance.class_number

        school = self.context['request'].user.school
        duplicate_classroom = ClassRoom.objects.filter(
            school=school,
            class_number=class_number,
        )
        if self.instance is not None:
            duplicate_classroom = duplicate_classroom.exclude(pk=self.instance.pk)
        if class_number is not None and duplicate_classroom.exists():
            raise serializers.ValidationError({
                'class_number': 'This class already exists for this school.'
            })

        return attrs


class ClassSectionSerializer(serializers.ModelSerializer):
    name = serializers.CharField(max_length=20, trim_whitespace=True)
    classroom = serializers.PrimaryKeyRelatedField(queryset=ClassRoom.objects.none())
    classroom_name = serializers.ReadOnlyField(source='classroom.name')
    class_number = serializers.ReadOnlyField(source='classroom.class_number')
    school = serializers.IntegerField(source='classroom.school_id', read_only=True)

    class Meta:
        model = ClassSection
        fields = [
            'id',
            'uuid',
            'name',
            'classroom',
            'classroom_name',
            'class_number',
            'school',
            'active_status',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['uuid', 'active_status', 'created_at', 'updated_at']
        validators = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request = self.context.get('request')
        if request is not None and request.user.is_authenticated:
            self.fields['classroom'].queryset = ClassRoom.objects.filter(
                school=request.user.school,
                active_status=True,
            )

    def validate_name(self, value):
        return value.strip().upper()

    def validate(self, attrs):
        classroom = attrs.get('classroom')
        if classroom is None and self.instance is not None:
            classroom = self.instance.classroom

        name = attrs.get('name')
        if name is None and self.instance is not None:
            name = self.instance.name

        school = self.context['request'].user.school
        duplicate_section = ClassSection.objects.filter(
            classroom__school=school,
            classroom=classroom,
            name=name,
        )
        if self.instance is not None:
            duplicate_section = duplicate_section.exclude(pk=self.instance.pk)
        if classroom is not None and name is not None and duplicate_section.exists():
            raise serializers.ValidationError({
                'name': 'This section already exists in this classroom.'
            })

        return attrs


class SubjectSerializer(serializers.ModelSerializer):
    school = serializers.PrimaryKeyRelatedField(read_only=True)
    code = serializers.CharField(max_length=30, trim_whitespace=True)
    name = serializers.CharField(max_length=150, trim_whitespace=True)
    description = serializers.CharField(required=False, allow_blank=True, trim_whitespace=False)

    class Meta:
        model = Subject
        fields = [
            'id',
            'uuid',
            'code',
            'name',
            'description',
            'school',
            'active_status',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['uuid', 'school', 'created_at', 'updated_at']
        validators = []

    def validate_code(self, value):
        value = value.strip().upper()
        if not value:
            raise serializers.ValidationError('Subject code cannot be blank.')
        return value

    def validate_name(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError('Subject name cannot be blank.')
        return value

    def validate(self, attrs):
        school = self.context['request'].user.school
        code = attrs.get('code', self.instance.code if self.instance is not None else None)
        if code is not None:
            duplicate_subjects = Subject.objects.filter(school=school, code=code)
            if self.instance is not None:
                duplicate_subjects = duplicate_subjects.exclude(pk=self.instance.pk)
            if duplicate_subjects.exists():
                raise serializers.ValidationError({
                    'code': 'A subject with this code already exists for this school.'
                })
        return attrs


class PeriodTimingSerializer(serializers.ModelSerializer):
    school = serializers.PrimaryKeyRelatedField(read_only=True)

    class Meta:
        model = PeriodTiming
        fields = [
            'id',
            'uuid',
            'period_number',
            'name',
            'start_time',
            'end_time',
            'is_instructional',
            'school',
            'active_status',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['uuid', 'school', 'created_at', 'updated_at']
        validators = []

    def validate_name(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError('Period name cannot be blank.')
        return value

    def validate(self, attrs):
        school = self.context['request'].user.school
        period_number = attrs.get(
            'period_number',
            self.instance.period_number if self.instance is not None else None,
        )
        if period_number is not None:
            duplicate_periods = PeriodTiming.objects.filter(
                school=school,
                period_number=period_number,
            )
            if self.instance is not None:
                duplicate_periods = duplicate_periods.exclude(pk=self.instance.pk)
            if duplicate_periods.exists():
                raise serializers.ValidationError({
                    'period_number': 'A period with this number already exists for this school.'
                })

        if (
            self.instance is not None
            and self.instance.active_status
            and attrs.get('active_status') is False
            and self.instance.timetable_entries.filter(active_status=True).exists()
        ):
            raise serializers.ValidationError({
                'active_status': 'This period cannot be deactivated while active timetable entries depend on it.'
            })

        return attrs


class TimetableEntrySerializer(serializers.ModelSerializer):
    academic_year = serializers.PrimaryKeyRelatedField(queryset=AcademicYear.objects.none())
    class_section = serializers.PrimaryKeyRelatedField(queryset=ClassSection.objects.none())
    subject = serializers.PrimaryKeyRelatedField(queryset=Subject.objects.none())
    teacher = serializers.PrimaryKeyRelatedField(queryset=User.objects.none())
    period = serializers.PrimaryKeyRelatedField(queryset=PeriodTiming.objects.none())
    school = serializers.IntegerField(source='class_section.classroom.school_id', read_only=True)
    academic_year_name = serializers.ReadOnlyField(source='academic_year.name')
    classroom_id = serializers.IntegerField(source='class_section.classroom_id', read_only=True)
    classroom_name = serializers.ReadOnlyField(source='class_section.classroom.name')
    class_section_name = serializers.ReadOnlyField(source='class_section.name')
    subject_code = serializers.ReadOnlyField(source='subject.code')
    subject_name = serializers.ReadOnlyField(source='subject.name')
    teacher_name = serializers.CharField(source='teacher.get_full_name', read_only=True)
    teacher_username = serializers.ReadOnlyField(source='teacher.username')
    weekday = serializers.CharField(source='get_day_of_week_display', read_only=True)
    period_number = serializers.IntegerField(source='period.period_number', read_only=True)
    period_name = serializers.ReadOnlyField(source='period.name')
    period_start_time = serializers.TimeField(source='period.start_time', read_only=True)
    period_end_time = serializers.TimeField(source='period.end_time', read_only=True)

    class Meta:
        model = TimetableEntry
        fields = [
            'id',
            'uuid',
            'academic_year',
            'academic_year_name',
            'classroom_id',
            'classroom_name',
            'class_section',
            'class_section_name',
            'subject',
            'subject_code',
            'subject_name',
            'teacher',
            'teacher_name',
            'teacher_username',
            'day_of_week',
            'weekday',
            'period',
            'period_number',
            'period_name',
            'period_start_time',
            'period_end_time',
            'school',
            'active_status',
            'created_at',
            'updated_at',
        ]
        read_only_fields = [
            'uuid',
            'school',
            'academic_year_name',
            'classroom_id',
            'classroom_name',
            'class_section_name',
            'subject_code',
            'subject_name',
            'teacher_name',
            'teacher_username',
            'weekday',
            'period_number',
            'period_name',
            'period_start_time',
            'period_end_time',
            'created_at',
            'updated_at',
        ]
        validators = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request = self.context.get('request')
        if request is not None and request.user.is_authenticated:
            school = request.user.school
            self.fields['academic_year'].queryset = AcademicYear.objects.filter(school=school)
            self.fields['class_section'].queryset = ClassSection.objects.filter(
                classroom__school=school,
            ).select_related('classroom')
            self.fields['subject'].queryset = Subject.objects.filter(school=school)
            self.fields['teacher'].queryset = User.objects.filter(school=school)
            self.fields['period'].queryset = PeriodTiming.objects.filter(school=school)

    def validate(self, attrs):
        school = self.context['request'].user.school
        values = {}
        for field in (
            'academic_year',
            'class_section',
            'subject',
            'teacher',
            'day_of_week',
            'period',
            'active_status',
        ):
            if field in attrs:
                values[field] = attrs[field]
            elif self.instance is not None:
                values[field] = getattr(self.instance, field)
            elif field == 'active_status':
                values[field] = True
            else:
                values[field] = TimetableEntry._meta.get_field(field).get_default()

        if self.instance is None and not values['active_status']:
            raise serializers.ValidationError({
                'active_status': 'Create the timetable entry as active, then deactivate it with PATCH if needed.'
            })

        academic_year = values['academic_year']
        class_section = values['class_section']
        subject = values['subject']
        teacher = values['teacher']
        period = values['period']
        classroom = class_section.classroom

        if academic_year.school_id != school.pk:
            raise serializers.ValidationError({'academic_year': 'Academic year must belong to your school.'})
        if classroom.school_id != school.pk:
            raise serializers.ValidationError({'class_section': 'Class section must belong to your school.'})
        if subject.school_id != school.pk:
            raise serializers.ValidationError({'subject': 'Subject must belong to your school.'})
        if teacher.school_id != school.pk:
            raise serializers.ValidationError({'teacher': 'Teacher must belong to your school.'})
        if period.school_id != school.pk:
            raise serializers.ValidationError({'period': 'Period must belong to your school.'})

        should_be_active = values['active_status']
        assignment_fields = (
            'academic_year',
            'class_section',
            'subject',
            'teacher',
            'day_of_week',
            'period',
        )
        assignment_changed = self.instance is None or any(
            field in attrs and attrs[field] != getattr(self.instance, field)
            for field in assignment_fields
        )
        validate_related_status = (
            self.instance is None
            or should_be_active
            or assignment_changed
        )
        if validate_related_status:
            inactive_errors = {}
            if not academic_year.active_status:
                inactive_errors['academic_year'] = 'Academic year must be active.'
            if not classroom.active_status:
                inactive_errors['class_section'] = 'Classroom must be active.'
            if not class_section.active_status:
                inactive_errors['class_section'] = 'Class section must be active.'
            if not subject.active_status:
                inactive_errors['subject'] = 'Subject must be active.'
            if not teacher.is_active:
                inactive_errors['teacher'] = 'Teacher user must be active.'
            elif teacher.role != 'teacher':
                inactive_errors['teacher'] = 'Assigned user must have the teacher role.'
            if not period.active_status:
                inactive_errors['period'] = 'Period timing must be active.'
            elif not period.is_instructional:
                inactive_errors['period'] = 'Timetable entries cannot use non-instructional periods.'
            if inactive_errors:
                raise serializers.ValidationError(inactive_errors)

        candidate = TimetableEntry(
            pk=self.instance.pk if self.instance is not None else None,
            academic_year=academic_year,
            class_section=class_section,
            subject=subject,
            teacher=teacher,
            day_of_week=values['day_of_week'],
            period=period,
            active_status=should_be_active,
        )
        try:
            candidate.full_clean(validate_unique=False, validate_constraints=False)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.message_dict)

        if should_be_active:
            section_conflicts = TimetableEntry.objects.filter(
                active_status=True,
                academic_year__school=school,
                class_section__classroom__school=school,
                academic_year=academic_year,
                class_section=class_section,
                day_of_week=values['day_of_week'],
                period=period,
            )
            teacher_conflicts = TimetableEntry.objects.filter(
                active_status=True,
                academic_year__school=school,
                class_section__classroom__school=school,
                academic_year=academic_year,
                day_of_week=values['day_of_week'],
                period=period,
                teacher=teacher,
            )
            if self.instance is not None:
                section_conflicts = section_conflicts.exclude(pk=self.instance.pk)
                teacher_conflicts = teacher_conflicts.exclude(pk=self.instance.pk)
            conflict_errors = {}
            if section_conflicts.exists():
                conflict_errors['class_section'] = 'This section already has an active entry for this day and period.'
            if teacher_conflicts.exists():
                conflict_errors['teacher'] = 'This teacher already has an active entry for this day and period.'
            if conflict_errors:
                raise serializers.ValidationError(conflict_errors)

        return attrs


class TimetableEntryFilterSerializer(serializers.Serializer):
    academic_year = serializers.PrimaryKeyRelatedField(
        queryset=AcademicYear.objects.none(),
        required=False,
    )
    class_section = serializers.PrimaryKeyRelatedField(
        queryset=ClassSection.objects.none(),
        required=False,
    )
    classroom = serializers.PrimaryKeyRelatedField(
        queryset=ClassRoom.objects.none(),
        required=False,
    )
    day_of_week = serializers.ChoiceField(
        choices=TimetableEntry.DayChoices.choices,
        required=False,
    )
    teacher = serializers.PrimaryKeyRelatedField(
        queryset=User.objects.none(),
        required=False,
    )
    subject = serializers.PrimaryKeyRelatedField(
        queryset=Subject.objects.none(),
        required=False,
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request = self.context.get('request')
        if request is not None and request.user.is_authenticated:
            school = request.user.school
            self.fields['academic_year'].queryset = AcademicYear.objects.filter(school=school)
            self.fields['class_section'].queryset = ClassSection.objects.filter(
                classroom__school=school,
            )
            self.fields['classroom'].queryset = ClassRoom.objects.filter(school=school)
            self.fields['teacher'].queryset = User.objects.filter(school=school)
            self.fields['subject'].queryset = Subject.objects.filter(school=school)

    def validate(self, attrs):
        classroom = attrs.get('classroom')
        class_section = attrs.get('class_section')
        if (
            classroom is not None
            and class_section is not None
            and class_section.classroom_id != classroom.pk
        ):
            raise serializers.ValidationError({
                'class_section': 'The selected section does not belong to the selected classroom.'
            })
        return attrs


class TimetableEntryReadSerializer(serializers.ModelSerializer):
    academic_year_name = serializers.ReadOnlyField(source='academic_year.name')
    school_id = serializers.IntegerField(source='class_section.classroom.school_id', read_only=True)
    classroom_id = serializers.IntegerField(source='class_section.classroom_id', read_only=True)
    classroom_name = serializers.ReadOnlyField(source='class_section.classroom.name')
    class_section_name = serializers.ReadOnlyField(source='class_section.name')
    subject_code = serializers.ReadOnlyField(source='subject.code')
    subject_name = serializers.ReadOnlyField(source='subject.name')
    teacher_name = serializers.CharField(source='teacher.get_full_name', read_only=True)
    weekday = serializers.CharField(source='get_day_of_week_display', read_only=True)
    period_number = serializers.IntegerField(source='period.period_number', read_only=True)
    period_name = serializers.ReadOnlyField(source='period.name')
    period_start_time = serializers.TimeField(source='period.start_time', read_only=True)
    period_end_time = serializers.TimeField(source='period.end_time', read_only=True)

    class Meta:
        model = TimetableEntry
        fields = [
            'id',
            'academic_year',
            'academic_year_name',
            'school_id',
            'classroom_id',
            'classroom_name',
            'class_section',
            'class_section_name',
            'subject',
            'subject_code',
            'subject_name',
            'teacher',
            'teacher_name',
            'day_of_week',
            'weekday',
            'period',
            'period_number',
            'period_name',
            'period_start_time',
            'period_end_time',
        ]
        read_only_fields = fields


class TimetableReadFilterSerializer(serializers.Serializer):
    academic_year = serializers.PrimaryKeyRelatedField(
        queryset=AcademicYear.objects.none(),
        required=False,
    )
    day_of_week = serializers.ChoiceField(
        choices=TimetableEntry.DayChoices.choices,
        required=False,
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request = self.context.get('request')
        if request is not None and request.user.is_authenticated:
            self.fields['academic_year'].queryset = AcademicYear.objects.filter(
                school=request.user.school,
            )


class StudentSerializer(serializers.ModelSerializer):
    school = serializers.PrimaryKeyRelatedField(read_only=True)
    user = serializers.PrimaryKeyRelatedField(
        queryset=User.objects.none(),
        required=False,
        allow_null=True,
    )

    class Meta:
        model = Student
        fields = [
            'id',
            'uuid',
            'admission_number',
            'first_name',
            'last_name',
            'date_of_birth',
            'gender',
            'address',
            'phone',
            'email',
            'user',
            'school',
            'active_status',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['uuid', 'school', 'active_status', 'created_at', 'updated_at']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request = self.context.get('request')
        if request is not None and request.user.is_authenticated:
            self.fields['user'].queryset = User.objects.filter(school=request.user.school)

    def validate(self, attrs):
        request_school = self.context['request'].user.school
        admission_number = attrs.get('admission_number')
        if admission_number is None and self.instance is not None:
            admission_number = self.instance.admission_number

        existing_students = Student.objects.filter(
            school=request_school,
            admission_number=admission_number,
        )
        if self.instance is not None:
            existing_students = existing_students.exclude(pk=self.instance.pk)
        if admission_number is not None and existing_students.exists():
            raise serializers.ValidationError({
                'admission_number': 'This admission number is already in use at this school.'
            })

        student_fields = (
            'admission_number',
            'first_name',
            'last_name',
            'date_of_birth',
            'gender',
            'address',
            'phone',
            'email',
            'user',
        )
        student_data = {}
        for field in student_fields:
            if field in attrs:
                student_data[field] = attrs[field]
            elif self.instance is not None:
                student_data[field] = getattr(self.instance, field)
            else:
                student_data[field] = Student._meta.get_field(field).get_default()
        linked_user = student_data['user']
        if linked_user is not None:
            linked_students = Student.objects.filter(
                school=request_school,
                user=linked_user,
            )
            if self.instance is not None:
                linked_students = linked_students.exclude(pk=self.instance.pk)
            if linked_students.exists():
                raise serializers.ValidationError({
                    'user': 'This user is already linked to a student at this school.'
                })

        candidate = Student(
            pk=self.instance.pk if self.instance is not None else None,
            school=request_school,
            **student_data,
        )
        try:
            candidate.full_clean(validate_unique=False, validate_constraints=False)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.message_dict)

        return attrs


class ParentSerializer(serializers.ModelSerializer):
    school = serializers.PrimaryKeyRelatedField(read_only=True)
    user = serializers.PrimaryKeyRelatedField(
        queryset=User.objects.none(),
        required=False,
        allow_null=True,
    )

    class Meta:
        model = Parent
        fields = [
            'id',
            'uuid',
            'first_name',
            'last_name',
            'phone',
            'email',
            'address',
            'user',
            'school',
            'active_status',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['uuid', 'school', 'active_status', 'created_at', 'updated_at']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request = self.context.get('request')
        if request is not None and request.user.is_authenticated:
            self.fields['user'].queryset = User.objects.filter(school=request.user.school)

    def validate(self, attrs):
        request_school = self.context['request'].user.school
        parent_fields = ('first_name', 'last_name', 'phone', 'email', 'address', 'user')
        parent_data = {}
        for field in parent_fields:
            if field in attrs:
                parent_data[field] = attrs[field]
            elif self.instance is not None:
                parent_data[field] = getattr(self.instance, field)
            else:
                parent_data[field] = Parent._meta.get_field(field).get_default()

        linked_user = parent_data['user']
        if linked_user is not None:
            linked_parents = Parent.objects.filter(
                school=request_school,
                user=linked_user,
            )
            if self.instance is not None:
                linked_parents = linked_parents.exclude(pk=self.instance.pk)
            if linked_parents.exists():
                raise serializers.ValidationError({
                    'user': 'This user is already linked to a parent at this school.'
                })

        candidate = Parent(
            pk=self.instance.pk if self.instance is not None else None,
            school=request_school,
            **parent_data,
        )
        try:
            candidate.full_clean(validate_unique=False, validate_constraints=False)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.message_dict)

        return attrs


class StudentParentSerializer(serializers.ModelSerializer):
    student = serializers.PrimaryKeyRelatedField(queryset=Student.objects.none())
    parent = serializers.PrimaryKeyRelatedField(queryset=Parent.objects.none())

    class Meta:
        model = StudentParent
        fields = [
            'id',
            'uuid',
            'student',
            'parent',
            'relationship_type',
            'is_primary_contact',
            'is_emergency_contact',
            'contact_phone',
            'contact_email',
            'active_status',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['uuid', 'active_status', 'created_at', 'updated_at']
        validators = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request = self.context.get('request')
        if request is not None and request.user.is_authenticated:
            school = request.user.school
            self.fields['student'].queryset = Student.objects.filter(
                school=school,
                active_status=True,
            )
            self.fields['parent'].queryset = Parent.objects.filter(
                school=school,
                active_status=True,
            )

    def validate(self, attrs):
        request_school = self.context['request'].user.school
        student = attrs.get('student')
        parent = attrs.get('parent')
        if self.instance is not None:
            student = student if student is not None else self.instance.student
            parent = parent if parent is not None else self.instance.parent

        if self.instance is None:
            if student is not None and not student.active_status:
                raise serializers.ValidationError({'student': 'Student must be active.'})
            if parent is not None and not parent.active_status:
                raise serializers.ValidationError({'parent': 'Parent must be active.'})

        duplicate_relationships = StudentParent.objects.filter(
            student__school=request_school,
            parent__school=request_school,
            student=student,
            parent=parent,
            active_status=True,
        )
        if self.instance is not None:
            duplicate_relationships = duplicate_relationships.exclude(pk=self.instance.pk)
        if student is not None and parent is not None and duplicate_relationships.exists():
            raise serializers.ValidationError({
                'parent': 'This student-parent relationship already exists.'
            })

        relationship_fields = (
            'relationship_type',
            'is_primary_contact',
            'is_emergency_contact',
            'contact_phone',
            'contact_email',
        )
        relationship_data = {}
        for field in relationship_fields:
            if field in attrs:
                relationship_data[field] = attrs[field]
            elif self.instance is not None:
                relationship_data[field] = getattr(self.instance, field)
            else:
                relationship_data[field] = StudentParent._meta.get_field(field).get_default()

        candidate = StudentParent(
            pk=self.instance.pk if self.instance is not None else None,
            student=student,
            parent=parent,
            **relationship_data,
        )
        try:
            candidate.full_clean(validate_unique=False, validate_constraints=False)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.message_dict)

        return attrs

    def create(self, validated_data):
        inactive_relationship = StudentParent.objects.filter(
            student__school=self.context['request'].user.school,
            parent__school=self.context['request'].user.school,
            student=validated_data['student'],
            parent=validated_data['parent'],
            active_status=False,
        ).first()

        if inactive_relationship is None:
            return super().create(validated_data)

        for field, value in validated_data.items():
            setattr(inactive_relationship, field, value)
        inactive_relationship.active_status = True
        inactive_relationship.save()
        return inactive_relationship


class EnrollmentSerializer(serializers.ModelSerializer):
    student = serializers.PrimaryKeyRelatedField(queryset=Student.objects.none())
    academic_year = serializers.PrimaryKeyRelatedField(queryset=AcademicYear.objects.none())
    classroom = serializers.PrimaryKeyRelatedField(queryset=ClassRoom.objects.none())
    class_section = serializers.PrimaryKeyRelatedField(queryset=ClassSection.objects.none())

    class Meta:
        model = Enrollment
        fields = [
            'id',
            'uuid',
            'student',
            'academic_year',
            'classroom',
            'class_section',
            'start_date',
            'end_date',
            'status',
            'active_status',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['uuid', 'active_status', 'created_at', 'updated_at']
        validators = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request = self.context.get('request')
        if request is not None and request.user.is_authenticated:
            school = request.user.school
            self.fields['student'].queryset = Student.objects.filter(
                school=school,
                active_status=True,
            )
            self.fields['academic_year'].queryset = AcademicYear.objects.filter(
                school=school,
                active_status=True,
            )
            self.fields['classroom'].queryset = ClassRoom.objects.filter(
                school=school,
                active_status=True,
            )
            self.fields['class_section'].queryset = ClassSection.objects.filter(
                classroom__school=school,
                classroom__active_status=True,
                active_status=True,
            )

    def validate(self, attrs):
        request_school = self.context['request'].user.school
        enrollment_fields = (
            'student',
            'academic_year',
            'classroom',
            'class_section',
            'start_date',
            'end_date',
            'status',
        )
        enrollment_data = {}
        for field in enrollment_fields:
            if field in attrs:
                enrollment_data[field] = attrs[field]
            elif self.instance is not None:
                enrollment_data[field] = getattr(self.instance, field)
            else:
                enrollment_data[field] = Enrollment._meta.get_field(field).get_default()

        student = enrollment_data['student']
        academic_year = enrollment_data['academic_year']
        status_value = enrollment_data['status']
        if status_value == Enrollment.StatusChoices.ACTIVE:
            active_enrollments = Enrollment.objects.filter(
                student__school=request_school,
                student=student,
                academic_year=academic_year,
                status=Enrollment.StatusChoices.ACTIVE,
            )
            if self.instance is not None:
                active_enrollments = active_enrollments.exclude(pk=self.instance.pk)
            if active_enrollments.exists():
                raise serializers.ValidationError({
                    'student': 'This student already has an active enrollment for this academic year.'
                })

        candidate = Enrollment(
            pk=self.instance.pk if self.instance is not None else None,
            **enrollment_data,
        )
        try:
            candidate.full_clean(validate_unique=False, validate_constraints=False)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.message_dict)

        return attrs


class AttendanceRecordSerializer(serializers.ModelSerializer):
    enrollment = serializers.PrimaryKeyRelatedField(queryset=Enrollment.objects.none())
    marked_by = serializers.PrimaryKeyRelatedField(read_only=True)
    reason = serializers.CharField(write_only=True, required=False, allow_blank=True)

    class Meta:
        model = AttendanceRecord
        fields = [
            'id',
            'uuid',
            'enrollment',
            'attendance_date',
            'status',
            'remarks',
            'marked_by',
            'active_status',
            'created_at',
            'updated_at',
            'reason',
        ]
        read_only_fields = ['uuid', 'marked_by', 'active_status', 'created_at', 'updated_at']
        validators = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request = self.context.get('request')
        if request is not None and request.user.is_authenticated:
            self.fields['enrollment'].queryset = Enrollment.objects.filter(
                student__school=request.user.school,
                active_status=True,
                status=Enrollment.StatusChoices.ACTIVE,
            )

    def validate(self, attrs):
        enrollment = attrs.get('enrollment')
        if self.instance is not None:
            if enrollment is not None and enrollment.pk != self.instance.enrollment_id:
                raise serializers.ValidationError({
                    'enrollment': 'Attendance cannot be reassigned to another enrollment.'
                })
            enrollment = enrollment or self.instance.enrollment
        if enrollment is None:
            raise serializers.ValidationError({'enrollment': 'An enrollment is required.'})

        request = self.context.get('request')
        if (
            request is not None
            and request.user.role == 'teacher'
            and not teacher_has_active_attendance_assignment(
                request.user, enrollment.academic_year_id, enrollment.class_section_id,
            )
        ):
            raise serializers.ValidationError({
                'enrollment': 'Teachers may only manage attendance for their assigned sections.'
            })

        attendance_date = attrs.get(
            'attendance_date',
            self.instance.attendance_date if self.instance is not None else None,
        )
        if attendance_date is not None:
            duplicates = AttendanceRecord.objects.filter(
                enrollment=enrollment,
                attendance_date=attendance_date,
            )
            if self.instance is not None:
                duplicates = duplicates.exclude(pk=self.instance.pk)
            if duplicates.exists():
                raise serializers.ValidationError({
                    'attendance_date': 'Attendance already exists for this enrollment and date.'
                })

        if self.instance is not None:
            new_status = attrs.get('status', self.instance.status)
            if new_status != self.instance.status and not attrs.get('reason', '').strip():
                raise serializers.ValidationError({
                    'reason': 'A non-empty reason is required when changing attendance status.'
                })

        candidate_data = {
            'enrollment': enrollment,
            'attendance_date': attendance_date,
            'status': attrs.get(
                'status',
                self.instance.status if self.instance is not None else AttendanceRecord.StatusChoices.PRESENT,
            ),
            'remarks': attrs.get('remarks', self.instance.remarks if self.instance is not None else ''),
        }
        candidate = AttendanceRecord(
            pk=self.instance.pk if self.instance is not None else None,
            **candidate_data,
        )
        candidate._state.adding = self.instance is None
        try:
            candidate.full_clean(validate_unique=False, validate_constraints=False)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.message_dict)

        return attrs

    def create(self, validated_data):
        validated_data.pop('reason', None)
        return super().create(validated_data)

    def update(self, instance, validated_data):
        validated_data.pop('reason', None)
        return super().update(instance, validated_data)


class BulkAttendanceItemSerializer(serializers.Serializer):
    enrollment = serializers.IntegerField(min_value=1)
    status = serializers.ChoiceField(choices=AttendanceRecord.StatusChoices.choices)
    remarks = serializers.CharField(required=False, allow_blank=True)


class BulkAttendanceSerializer(serializers.Serializer):
    attendance_date = serializers.DateField()
    classroom = serializers.PrimaryKeyRelatedField(queryset=ClassRoom.objects.none())
    class_section = serializers.PrimaryKeyRelatedField(queryset=ClassSection.objects.none())
    academic_year = serializers.PrimaryKeyRelatedField(queryset=AcademicYear.objects.none())
    attendance_records = BulkAttendanceItemSerializer(many=True, allow_empty=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request = self.context.get('request')
        if request is not None and request.user.is_authenticated:
            school = request.user.school
            self.fields['classroom'].queryset = ClassRoom.objects.filter(school=school)
            self.fields['class_section'].queryset = ClassSection.objects.filter(
                classroom__school=school,
            )
            self.fields['academic_year'].queryset = AcademicYear.objects.filter(school=school)

    def validate(self, attrs):
        classroom = attrs['classroom']
        class_section = attrs['class_section']
        academic_year = attrs['academic_year']
        attendance_date = attrs['attendance_date']
        records = attrs['attendance_records']

        if class_section.classroom_id != classroom.pk:
            raise serializers.ValidationError({
                'class_section': 'Section must belong to the selected classroom.'
            })

        request = self.context.get('request')
        if (
            request is not None
            and request.user.role == 'teacher'
            and not teacher_has_active_attendance_assignment(
                request.user, academic_year.pk, class_section.pk,
            )
        ):
            raise serializers.ValidationError({
                'class_section': 'Teachers may only manage attendance for their assigned sections.'
            })

        enrollment_ids = [item['enrollment'] for item in records]
        seen_ids = set()
        duplicate_ids = set()
        for enrollment_id in enrollment_ids:
            if enrollment_id in seen_ids:
                duplicate_ids.add(enrollment_id)
            seen_ids.add(enrollment_id)
        if duplicate_ids:
            raise serializers.ValidationError({
                'attendance_records': (
                    'Duplicate enrollment IDs are not allowed: '
                    + ', '.join(str(value) for value in sorted(duplicate_ids))
                )
            })

        school = self.context['request'].user.school
        enrollments = Enrollment.objects.filter(
            pk__in=enrollment_ids,
            student__school=school,
            active_status=True,
            status=Enrollment.StatusChoices.ACTIVE,
        ).select_related(
            'student',
            'academic_year',
            'classroom',
            'class_section',
        )
        enrollments_by_id = {enrollment.pk: enrollment for enrollment in enrollments}
        existing_attendance = set(AttendanceRecord.objects.filter(
            enrollment_id__in=enrollment_ids,
            attendance_date=attendance_date,
        ).values_list('enrollment_id', flat=True))

        item_errors = {}
        for index, item in enumerate(records):
            enrollment_id = item['enrollment']
            enrollment = enrollments_by_id.get(enrollment_id)
            errors = {}

            if enrollment is None:
                errors['enrollment'] = ['Active enrollment not found in this school.']
            else:
                if (
                    enrollment.academic_year_id != academic_year.pk
                    or enrollment.classroom_id != classroom.pk
                    or enrollment.class_section_id != class_section.pk
                ):
                    errors['enrollment'] = [
                        'Enrollment must match the selected academic year, classroom and section.'
                    ]
                if enrollment_id in existing_attendance:
                    errors['attendance_date'] = [
                        'Attendance already exists for this enrollment and date.'
                    ]

                candidate = AttendanceRecord(
                    enrollment=enrollment,
                    attendance_date=attendance_date,
                    status=item['status'],
                    remarks=item.get('remarks', ''),
                )
                try:
                    candidate.full_clean(
                        validate_unique=False,
                        validate_constraints=False,
                    )
                except DjangoValidationError as exc:
                    errors.update(exc.message_dict)

                item['enrollment'] = enrollment

            if errors:
                item_errors[index] = errors

        if item_errors:
            raise serializers.ValidationError({'attendance_records': item_errors})

        return attrs


class AttendanceDailyReportQuerySerializer(serializers.Serializer):
    attendance_date = serializers.DateField()


class AttendanceClassReportQuerySerializer(serializers.Serializer):
    academic_year = serializers.PrimaryKeyRelatedField(queryset=AcademicYear.objects.none())
    classroom = serializers.PrimaryKeyRelatedField(queryset=ClassRoom.objects.none())
    class_section = serializers.PrimaryKeyRelatedField(queryset=ClassSection.objects.none())
    attendance_date = serializers.DateField()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request = self.context.get('request')
        if request is not None and request.user.is_authenticated:
            school = request.user.school
            self.fields['academic_year'].queryset = AcademicYear.objects.filter(school=school)
            self.fields['classroom'].queryset = ClassRoom.objects.filter(school=school)
            self.fields['class_section'].queryset = ClassSection.objects.filter(
                classroom__school=school,
            )

    def validate(self, attrs):
        if attrs['class_section'].classroom_id != attrs['classroom'].pk:
            raise serializers.ValidationError({
                'class_section': 'Section must belong to the selected classroom.'
            })
        return attrs


class AttendanceMonthlyReportQuerySerializer(serializers.Serializer):
    month = serializers.IntegerField(min_value=1, max_value=12)
    year = serializers.IntegerField(min_value=1000, max_value=9999)
    classroom = serializers.PrimaryKeyRelatedField(
        queryset=ClassRoom.objects.none(),
        required=False,
    )
    class_section = serializers.PrimaryKeyRelatedField(
        queryset=ClassSection.objects.none(),
        required=False,
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request = self.context.get('request')
        if request is not None and request.user.is_authenticated:
            school = request.user.school
            self.fields['classroom'].queryset = ClassRoom.objects.filter(school=school)
            self.fields['class_section'].queryset = ClassSection.objects.filter(
                classroom__school=school,
            )

    def validate(self, attrs):
        classroom = attrs.get('classroom')
        class_section = attrs.get('class_section')
        if (
            classroom is not None
            and class_section is not None
            and class_section.classroom_id != classroom.pk
        ):
            raise serializers.ValidationError({
                'class_section': 'Section must belong to the selected classroom.'
            })
        return attrs


class ExaminationSerializer(serializers.ModelSerializer):
    school = serializers.PrimaryKeyRelatedField(read_only=True)
    academic_year = serializers.PrimaryKeyRelatedField(queryset=AcademicYear.objects.none())
    grading_scheme = serializers.PrimaryKeyRelatedField(
        queryset=GradingScheme.objects.none(),
        required=False,
        allow_null=True,
    )

    class Meta:
        model = Examination
        fields = [
            'id', 'uuid', 'school', 'academic_year', 'grading_scheme', 'name',
            'exam_type', 'description', 'start_date', 'end_date', 'status',
            'published_at', 'active_status', 'created_at', 'updated_at',
        ]
        read_only_fields = ['uuid', 'school', 'published_at', 'created_at', 'updated_at']
        validators = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request = self.context.get('request')
        if request is not None and request.user.is_authenticated:
            school_id = request.user.school_id
            self.fields['academic_year'].queryset = AcademicYear.objects.filter(school_id=school_id)
            self.fields['grading_scheme'].queryset = GradingScheme.objects.filter(school_id=school_id)

    def validate(self, attrs):
        if self.instance is not None and self.instance.status == Examination.StatusChoices.PUBLISHED:
            raise serializers.ValidationError('Published examinations are read-only.')

        request = self.context['request']
        school = request.user.school
        academic_year = attrs.get(
            'academic_year', self.instance.academic_year if self.instance is not None else None,
        )
        grading_scheme = attrs.get(
            'grading_scheme', self.instance.grading_scheme if self.instance is not None else None,
        )
        status_value = attrs.get(
            'status', self.instance.status if self.instance is not None else Examination.StatusChoices.DRAFT,
        )
        if status_value == Examination.StatusChoices.PUBLISHED:
            raise serializers.ValidationError({
                'status': 'Use the examination publication workflow; ordinary API updates cannot publish.'
            })
        if academic_year is not None and academic_year.school_id != school.pk:
            raise serializers.ValidationError({'academic_year': 'Academic year must belong to your school.'})
        if grading_scheme is not None:
            if grading_scheme.school_id != school.pk:
                raise serializers.ValidationError({'grading_scheme': 'Grading scheme must belong to your school.'})
            if academic_year is not None and grading_scheme.academic_year_id != academic_year.pk:
                raise serializers.ValidationError({
                    'grading_scheme': 'Grading scheme must belong to the selected academic year.'
                })
            if not grading_scheme.active_status:
                raise serializers.ValidationError({'grading_scheme': 'Only active grading schemes can be assigned.'})
            if status_value == Examination.StatusChoices.SCHEDULED:
                try:
                    grading_scheme.validate_complete_coverage()
                except DjangoValidationError as exc:
                    detail = exc.message_dict if hasattr(exc, 'message_dict') else exc.messages
                    raise serializers.ValidationError({'grading_scheme': detail})

        model_values = {
            'school': school,
            'academic_year': academic_year,
            'grading_scheme': grading_scheme,
            'name': attrs.get('name', self.instance.name if self.instance is not None else None),
            'exam_type': attrs.get('exam_type', self.instance.exam_type if self.instance is not None else None),
            'description': attrs.get('description', self.instance.description if self.instance is not None else ''),
            'start_date': attrs.get('start_date', self.instance.start_date if self.instance is not None else None),
            'end_date': attrs.get('end_date', self.instance.end_date if self.instance is not None else None),
            'status': status_value,
            'active_status': attrs.get('active_status', self.instance.active_status if self.instance is not None else True),
        }
        if all(model_values[field] is not None for field in ('academic_year', 'name', 'exam_type', 'start_date', 'end_date')):
            candidate = Examination(
                pk=self.instance.pk if self.instance is not None else None,
                **model_values,
            )
            try:
                candidate.full_clean(validate_unique=False, validate_constraints=False)
            except DjangoValidationError as exc:
                raise serializers.ValidationError(
                    exc.message_dict if hasattr(exc, 'message_dict') else exc.messages
                )
        return attrs


class ExaminationScheduleSerializer(serializers.ModelSerializer):
    examination = serializers.PrimaryKeyRelatedField(queryset=Examination.objects.none())
    class_section = serializers.PrimaryKeyRelatedField(queryset=ClassSection.objects.none())
    subject = serializers.PrimaryKeyRelatedField(queryset=Subject.objects.none())
    marks_teacher = serializers.PrimaryKeyRelatedField(queryset=User.objects.none())
    paper_number = serializers.IntegerField(min_value=1, required=False, default=1)
    school = serializers.IntegerField(source='examination.school_id', read_only=True)
    examination_name = serializers.ReadOnlyField(source='examination.name')
    academic_year = serializers.IntegerField(source='examination.academic_year_id', read_only=True)
    classroom_name = serializers.ReadOnlyField(source='class_section.classroom.name')
    class_section_name = serializers.ReadOnlyField(source='class_section.name')
    subject_name = serializers.ReadOnlyField(source='subject.name')
    marks_teacher_name = serializers.CharField(source='marks_teacher.get_full_name', read_only=True)

    class Meta:
        model = ExaminationSchedule
        fields = [
            'id', 'uuid', 'examination', 'examination_name', 'academic_year',
            'class_section', 'classroom_name', 'class_section_name', 'subject',
            'subject_name', 'marks_teacher', 'marks_teacher_name', 'paper_number',
            'exam_date', 'start_time', 'end_time', 'maximum_marks', 'pass_marks',
            'school', 'active_status', 'created_at', 'updated_at',
        ]
        read_only_fields = [
            'uuid', 'examination_name', 'academic_year', 'classroom_name',
            'class_section_name', 'subject_name', 'marks_teacher_name', 'school',
            'created_at', 'updated_at',
        ]
        validators = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request = self.context.get('request')
        if request is not None and request.user.is_authenticated:
            school_id = request.user.school_id
            self.fields['examination'].queryset = Examination.objects.filter(
                school_id=school_id, active_status=True,
            )
            self.fields['class_section'].queryset = ClassSection.objects.filter(
                classroom__school_id=school_id,
            ).select_related('classroom')
            self.fields['subject'].queryset = Subject.objects.filter(school_id=school_id)
            self.fields['marks_teacher'].queryset = User.objects.filter(school_id=school_id)

    def validate(self, attrs):
        if self.instance is not None and self.instance.examination.status == Examination.StatusChoices.PUBLISHED:
            raise serializers.ValidationError('Schedules for published examinations are read-only.')

        examination = attrs.get('examination', self.instance.examination if self.instance else None)
        class_section = attrs.get('class_section', self.instance.class_section if self.instance else None)
        subject = attrs.get('subject', self.instance.subject if self.instance else None)
        marks_teacher = attrs.get('marks_teacher', self.instance.marks_teacher if self.instance else None)
        if examination is not None and examination.status == Examination.StatusChoices.PUBLISHED:
            raise serializers.ValidationError({'examination': 'Published examinations cannot be rescheduled.'})

        candidate_values = {}
        for field in ('paper_number', 'exam_date', 'start_time', 'end_time', 'maximum_marks', 'pass_marks'):
            if field in attrs:
                candidate_values[field] = attrs[field]
            elif self.instance is not None:
                candidate_values[field] = getattr(self.instance, field)
        if all(value is not None for value in (examination, class_section, subject, marks_teacher)) and len(candidate_values) == 6:
            candidate = ExaminationSchedule(
                pk=self.instance.pk if self.instance is not None else None,
                examination=examination,
                class_section=class_section,
                subject=subject,
                marks_teacher=marks_teacher,
                active_status=attrs.get('active_status', self.instance.active_status if self.instance else True),
                **candidate_values,
            )
            try:
                candidate.full_clean(validate_unique=False, validate_constraints=False)
            except DjangoValidationError as exc:
                raise serializers.ValidationError(
                    exc.message_dict if hasattr(exc, 'message_dict') else exc.messages
                )
        return attrs


class GradingSchemeSerializer(serializers.ModelSerializer):
    school = serializers.PrimaryKeyRelatedField(read_only=True)
    academic_year = serializers.PrimaryKeyRelatedField(queryset=AcademicYear.objects.none())

    class Meta:
        model = GradingScheme
        fields = [
            'id', 'uuid', 'school', 'academic_year', 'name', 'description',
            'active_status', 'created_at', 'updated_at',
        ]
        read_only_fields = ['uuid', 'school', 'created_at', 'updated_at']
        validators = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request = self.context.get('request')
        if request is not None and request.user.is_authenticated:
            self.fields['academic_year'].queryset = AcademicYear.objects.filter(
                school_id=request.user.school_id,
            )

    def validate(self, attrs):
        request = self.context['request']
        year = attrs.get('academic_year', self.instance.academic_year if self.instance else None)
        name = attrs.get('name', self.instance.name if self.instance else None)
        description = attrs.get('description', self.instance.description if self.instance else '')
        active_status = attrs.get('active_status', self.instance.active_status if self.instance else True)
        if year is not None and year.school_id != request.user.school_id:
            raise serializers.ValidationError({'academic_year': 'Academic year must belong to your school.'})
        if name is not None:
            candidate = GradingScheme(
                pk=self.instance.pk if self.instance else None,
                school=request.user.school,
                academic_year=year,
                name=name,
                description=description,
                active_status=active_status,
            )
            try:
                candidate.full_clean(validate_unique=False, validate_constraints=False)
            except DjangoValidationError as exc:
                raise serializers.ValidationError(
                    exc.message_dict if hasattr(exc, 'message_dict') else exc.messages
                )
        return attrs


class GradeBandSerializer(serializers.ModelSerializer):
    grading_scheme = serializers.PrimaryKeyRelatedField(read_only=True)
    grade = serializers.CharField(max_length=20, trim_whitespace=True)

    class Meta:
        model = GradeBand
        fields = [
            'id', 'uuid', 'grading_scheme', 'grade', 'minimum_percentage',
            'maximum_percentage', 'remark', 'active_status', 'created_at', 'updated_at',
        ]
        read_only_fields = ['uuid', 'grading_scheme', 'created_at', 'updated_at']
        validators = []

    def validate_grade(self, value):
        value = value.strip().upper()
        if not value:
            raise serializers.ValidationError('Grade label cannot be blank.')
        return value

    def validate(self, attrs):
        scheme = self.context.get('grading_scheme')
        if scheme is None and self.instance is not None:
            scheme = self.instance.grading_scheme
        if scheme is None:
            raise serializers.ValidationError({'grading_scheme': 'A grading scheme is required.'})
        values = {
            'grading_scheme': scheme,
            'grade': attrs.get('grade', self.instance.grade if self.instance else None),
            'minimum_percentage': attrs.get(
                'minimum_percentage', self.instance.minimum_percentage if self.instance else None,
            ),
            'maximum_percentage': attrs.get(
                'maximum_percentage', self.instance.maximum_percentage if self.instance else None,
            ),
            'remark': attrs.get('remark', self.instance.remark if self.instance else ''),
            'active_status': attrs.get('active_status', self.instance.active_status if self.instance else True),
        }
        if all(values[field] is not None for field in ('grade', 'minimum_percentage', 'maximum_percentage')):
            candidate = GradeBand(pk=self.instance.pk if self.instance else None, **values)
            try:
                candidate.full_clean(validate_unique=False, validate_constraints=False)
            except DjangoValidationError as exc:
                raise serializers.ValidationError(
                    exc.message_dict if hasattr(exc, 'message_dict') else exc.messages
                )
        return attrs


def _validate_student_mark_candidate(schedule, student, enrollment, marks_obtained, is_absent):
    duplicates = StudentMark.objects.filter(schedule=schedule, student=student)
    if duplicates.exists():
        raise serializers.ValidationError({
            'student': 'A mark already exists for this student and schedule.'
        })
    candidate = StudentMark(
        schedule=schedule,
        student=student,
        enrollment=enrollment,
        marks_obtained=marks_obtained,
        is_absent=is_absent,
    )
    try:
        candidate.full_clean(validate_unique=False, validate_constraints=False)
    except DjangoValidationError as exc:
        raise serializers.ValidationError(
            exc.message_dict if hasattr(exc, 'message_dict') else exc.messages
        )


class StudentMarkSerializer(serializers.ModelSerializer):
    schedule = serializers.IntegerField(source='schedule_id', read_only=True)
    student = serializers.SlugRelatedField(slug_field='uuid', queryset=Student.objects.none())
    enrollment = serializers.SlugRelatedField(slug_field='uuid', queryset=Enrollment.objects.none())
    entered_by = serializers.PrimaryKeyRelatedField(read_only=True)
    school = serializers.IntegerField(source='schedule.examination.school_id', read_only=True)
    student_name = serializers.SerializerMethodField()
    admission_number = serializers.ReadOnlyField(source='student.admission_number')

    class Meta:
        model = StudentMark
        fields = [
            'id', 'uuid', 'school', 'schedule', 'student', 'student_name',
            'admission_number', 'enrollment', 'marks_obtained', 'is_absent',
            'entered_by', 'entered_at', 'active_status', 'created_at', 'updated_at',
        ]
        read_only_fields = [
            'uuid', 'school', 'schedule', 'student_name', 'admission_number',
            'entered_by', 'entered_at', 'active_status', 'created_at', 'updated_at',
        ]
        validators = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request = self.context.get('request')
        if request is not None and request.user.is_authenticated:
            self.fields['student'].queryset = Student.objects.filter(
                school_id=request.user.school_id,
                active_status=True,
            )
            self.fields['enrollment'].queryset = Enrollment.objects.filter(
                student__school_id=request.user.school_id,
                active_status=True,
                status=Enrollment.StatusChoices.ACTIVE,
            )

    def get_student_name(self, instance):
        return f'{instance.student.first_name} {instance.student.last_name}'.strip()

    def validate(self, attrs):
        schedule = self.context['schedule']
        try:
            _validate_student_mark_candidate(
                schedule,
                attrs['student'],
                attrs['enrollment'],
                attrs['marks_obtained'],
                attrs.get('is_absent', False),
            )
        except serializers.ValidationError:
            raise
        return attrs

    def create(self, validated_data):
        return StudentMark.objects.create(
            schedule=self.context['schedule'],
            entered_by=self.context['request'].user,
            **validated_data,
        )


class StudentMarkBulkItemSerializer(serializers.Serializer):
    student = serializers.SlugRelatedField(slug_field='uuid', queryset=Student.objects.none())
    enrollment = serializers.SlugRelatedField(slug_field='uuid', queryset=Enrollment.objects.none())
    marks_obtained = serializers.DecimalField(max_digits=7, decimal_places=2, min_value=0)
    is_absent = serializers.BooleanField(default=False)


class BulkStudentMarkSerializer(serializers.Serializer):
    marks = StudentMarkBulkItemSerializer(many=True, allow_empty=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request = self.context.get('request')
        if request is not None and request.user.is_authenticated:
            child = self.fields['marks'].child
            child.fields['student'].queryset = Student.objects.filter(
                school_id=request.user.school_id,
                active_status=True,
            )
            child.fields['enrollment'].queryset = Enrollment.objects.filter(
                student__school_id=request.user.school_id,
                active_status=True,
                status=Enrollment.StatusChoices.ACTIVE,
            )

    def validate(self, attrs):
        schedule = self.context['schedule']
        items = attrs['marks']
        student_indexes = {}
        for index, item in enumerate(items):
            student_indexes.setdefault(item['student'].pk, []).append(index)

        item_errors = {}
        for indexes in student_indexes.values():
            if len(indexes) > 1:
                for index in indexes:
                    item_errors[index] = {'student': ['A student may appear only once in a bulk request.']}

        existing_student_ids = set(StudentMark.objects.filter(
            schedule=schedule,
            student_id__in=student_indexes.keys(),
        ).values_list('student_id', flat=True))

        for index, item in enumerate(items):
            if item['student'].pk in existing_student_ids:
                item_errors[index] = {'student': ['A mark already exists for this student and schedule.']}
                continue
            try:
                candidate = StudentMark(
                    schedule=schedule,
                    student=item['student'],
                    enrollment=item['enrollment'],
                    marks_obtained=item['marks_obtained'],
                    is_absent=item['is_absent'],
                )
                candidate.full_clean(validate_unique=False, validate_constraints=False)
            except DjangoValidationError as exc:
                item_errors[index] = (
                    exc.message_dict if hasattr(exc, 'message_dict') else {'non_field_errors': exc.messages}
                )

        if item_errors:
            raise serializers.ValidationError({'marks': item_errors})
        return attrs


class MarkCorrectionSerializer(serializers.Serializer):
    marks_obtained = serializers.DecimalField(
        max_digits=7, decimal_places=2, min_value=0, required=False,
    )
    is_absent = serializers.BooleanField(required=False)
    reason = serializers.CharField(trim_whitespace=True, allow_blank=False, required=True)

    def validate(self, attrs):
        if not any(field in attrs for field in ('marks_obtained', 'is_absent')):
            raise serializers.ValidationError({
                'non_field_errors': 'Provide a marks_obtained or is_absent correction.'
            })
        return attrs


class ExaminationResultSerializer(serializers.ModelSerializer):
    examination_name = serializers.CharField(source='examination.name', read_only=True)
    academic_year = serializers.IntegerField(source='examination.academic_year_id', read_only=True)
    academic_year_name = serializers.CharField(source='examination.academic_year.name', read_only=True)
    student = serializers.IntegerField(source='student_id', read_only=True)
    student_name = serializers.SerializerMethodField()
    admission_number = serializers.CharField(source='student.admission_number', read_only=True)
    class_number = serializers.IntegerField(source='enrollment.classroom.class_number', read_only=True)
    class_section = serializers.IntegerField(source='enrollment.class_section_id', read_only=True)
    section_name = serializers.CharField(source='enrollment.class_section.name', read_only=True)

    class Meta:
        model = ExamResult
        fields = [
            'id', 'examination', 'examination_name', 'academic_year', 'academic_year_name',
            'student', 'student_name', 'admission_number', 'class_number', 'class_section',
            'section_name', 'total_marks', 'maximum_marks', 'percentage', 'grade',
            'outcome', 'published_at',
        ]
        read_only_fields = fields

    def get_student_name(self, result):
        return f'{result.student.first_name} {result.student.last_name}'.strip()


class FeeCategorySerializer(serializers.ModelSerializer):
    school = serializers.IntegerField(source='school_id', read_only=True)
    active_status = serializers.BooleanField(read_only=True)

    class Meta:
        model = FeeCategory
        fields = [
            'id', 'uuid', 'school', 'name', 'description', 'active_status',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'uuid', 'school', 'active_status', 'created_at', 'updated_at']
        validators = []

    def validate(self, attrs):
        request = self.context['request']
        candidate = FeeCategory(
            pk=self.instance.pk if self.instance else None,
            school=request.user.school,
            name=attrs.get('name', self.instance.name if self.instance else ''),
            description=attrs.get('description', self.instance.description if self.instance else ''),
            active_status=self.instance.active_status if self.instance else True,
        )
        try:
            candidate.full_clean(validate_unique=False, validate_constraints=False)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(
                exc.message_dict if hasattr(exc, 'message_dict') else exc.messages
            )
        return attrs


class FeeStructureSerializer(serializers.ModelSerializer):
    school = serializers.IntegerField(source='school_id', read_only=True)
    academic_year = serializers.PrimaryKeyRelatedField(queryset=AcademicYear.objects.none())
    category = serializers.PrimaryKeyRelatedField(queryset=FeeCategory.objects.none())
    classroom = serializers.PrimaryKeyRelatedField(queryset=ClassRoom.objects.none())
    academic_year_name = serializers.CharField(source='academic_year.name', read_only=True)
    category_name = serializers.CharField(source='category.name', read_only=True)
    classroom_name = serializers.CharField(source='classroom.name', read_only=True)
    active_status = serializers.BooleanField(read_only=True)

    class Meta:
        model = FeeStructure
        fields = [
            'id', 'uuid', 'school', 'academic_year', 'academic_year_name',
            'category', 'category_name', 'classroom', 'classroom_name',
            'amount', 'due_date', 'active_status', 'created_at', 'updated_at',
        ]
        read_only_fields = [
            'id', 'uuid', 'school', 'academic_year_name', 'category_name',
            'classroom_name', 'active_status', 'created_at', 'updated_at',
        ]
        validators = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request = self.context.get('request')
        if request is not None and request.user.is_authenticated:
            school_id = request.user.school_id
            self.fields['academic_year'].queryset = AcademicYear.objects.filter(
                school_id=school_id, active_status=True,
            )
            self.fields['category'].queryset = FeeCategory.objects.filter(
                school_id=school_id, active_status=True,
            )
            self.fields['classroom'].queryset = ClassRoom.objects.filter(
                school_id=school_id, active_status=True,
            )

    def validate(self, attrs):
        request = self.context['request']
        values = {
            'school': request.user.school,
            'academic_year': attrs.get(
                'academic_year', self.instance.academic_year if self.instance else None,
            ),
            'category': attrs.get('category', self.instance.category if self.instance else None),
            'classroom': attrs.get('classroom', self.instance.classroom if self.instance else None),
            'amount': attrs.get('amount', self.instance.amount if self.instance else None),
            'due_date': attrs.get('due_date', self.instance.due_date if self.instance else None),
            'active_status': self.instance.active_status if self.instance else True,
        }
        if all(values[field] is not None for field in ('academic_year', 'category', 'classroom', 'amount')):
            candidate = FeeStructure(pk=self.instance.pk if self.instance else None, **values)
            try:
                candidate.full_clean(validate_unique=False, validate_constraints=False)
            except DjangoValidationError as exc:
                raise serializers.ValidationError(
                    exc.message_dict if hasattr(exc, 'message_dict') else exc.messages
                )
        return attrs


class StudentFeeSerializer(serializers.ModelSerializer):
    school = serializers.IntegerField(source='school_id', read_only=True)
    student = serializers.IntegerField(source='student_id', read_only=True)
    enrollment = serializers.PrimaryKeyRelatedField(queryset=Enrollment.objects.none())
    fee_structure = serializers.PrimaryKeyRelatedField(queryset=FeeStructure.objects.none())
    student_name = serializers.SerializerMethodField()
    admission_number = serializers.CharField(source='student.admission_number', read_only=True)
    fee_category = serializers.CharField(source='fee_structure.category.name', read_only=True)
    assigned_amount = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    amount_paid = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    outstanding_balance = serializers.DecimalField(
        max_digits=10, decimal_places=2, read_only=True,
    )
    payment_status = serializers.CharField(read_only=True)

    class Meta:
        model = StudentFee
        fields = [
            'id', 'uuid', 'school', 'student', 'student_name', 'admission_number',
            'enrollment', 'fee_structure', 'fee_category', 'assigned_amount',
            'amount_paid', 'outstanding_balance', 'due_date', 'payment_status',
            'active_status', 'created_at', 'updated_at',
        ]
        read_only_fields = [
            'id', 'uuid', 'school', 'student', 'student_name', 'admission_number',
            'fee_category', 'assigned_amount', 'amount_paid', 'outstanding_balance',
            'payment_status', 'active_status', 'created_at', 'updated_at',
        ]
        validators = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request = self.context.get('request')
        if request is not None and request.user.is_authenticated:
            school_id = request.user.school_id
            self.fields['enrollment'].queryset = Enrollment.objects.filter(
                student__school_id=school_id,
                student__active_status=True,
                academic_year__active_status=True,
                classroom__active_status=True,
                class_section__active_status=True,
                active_status=True,
                status=Enrollment.StatusChoices.ACTIVE,
            ).select_related('student')
            self.fields['fee_structure'].queryset = FeeStructure.objects.filter(
                school_id=school_id,
                active_status=True,
                academic_year__active_status=True,
                category__active_status=True,
                classroom__active_status=True,
            ).select_related('academic_year', 'category', 'classroom')

    def get_student_name(self, instance):
        return f'{instance.student.first_name} {instance.student.last_name}'.strip()

    def validate(self, attrs):
        request = self.context['request']
        enrollment = attrs.get('enrollment')
        structure = attrs.get('fee_structure')
        if enrollment is not None and structure is not None:
            candidate = StudentFee(
                school=request.user.school,
                student=enrollment.student,
                enrollment=enrollment,
                fee_structure=structure,
                assigned_amount=structure.amount,
                amount_paid=Decimal('0.00'),
                due_date=structure.due_date,
                payment_status=StudentFee.PaymentStatusChoices.PENDING,
            )
            try:
                candidate.full_clean(validate_unique=False, validate_constraints=False)
            except DjangoValidationError as exc:
                raise serializers.ValidationError(
                    exc.message_dict if hasattr(exc, 'message_dict') else exc.messages
                )
        return attrs


class FeePaymentCreateSerializer(serializers.Serializer):
    amount = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=Decimal('0.01'))
    payment_date = serializers.DateField(required=False, default=timezone.localdate)
    payment_method = serializers.ChoiceField(choices=FeePayment.PaymentMethodChoices.choices)
    reference_number = serializers.CharField(max_length=100, required=False, allow_blank=True)


class FeePaymentSerializer(serializers.ModelSerializer):
    student_fee = serializers.IntegerField(source='student_fee_id', read_only=True)
    recorded_by = serializers.IntegerField(source='recorded_by_id', read_only=True)
    receipt_number = serializers.CharField(source='receipt.receipt_number', read_only=True)

    class Meta:
        model = FeePayment
        fields = [
            'id', 'school', 'student_fee', 'amount', 'payment_date', 'payment_method',
            'reference_number', 'recorded_by', 'created_at', 'receipt_number',
        ]
        read_only_fields = fields


class PaymentReceiptSerializer(serializers.ModelSerializer):
    class Meta:
        model = PaymentReceipt
        fields = [
            'id', 'school_id', 'payment_id', 'receipt_number', 'issued_at',
            'student_name', 'admission_number', 'fee_description', 'amount',
            'payment_date', 'payment_method',
        ]
        read_only_fields = fields


class OutstandingFeeFilterSerializer(serializers.Serializer):
    academic_year = serializers.IntegerField(required=False, min_value=1)
    classroom = serializers.IntegerField(required=False, min_value=1)
    due_before = serializers.DateField(required=False)
    page = serializers.IntegerField(required=False, min_value=1)
    page_size = serializers.IntegerField(required=False, min_value=1, max_value=100)

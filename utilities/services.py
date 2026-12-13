"""Examination result calculation and publication services.

Percentages are rounded to two decimal places with ROUND_HALF_UP before grade
band lookup. The same timestamp is stored as the calculation and publication
time for every result created by one publication transaction.
"""

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from .models import (
    AcademicYear,
    ClassRoom,
    ClassSection,
    Enrollment,
    ExamResult,
    Examination,
    ExaminationSchedule,
    GradeBand,
    GradingScheme,
    SchoolProfile,
    Student,
    StudentMark,
    MarkAudit,
    _lock_school_for_scheduling,
)


class ExaminationPublicationError(Exception):
    """Safe, user-facing failure from result calculation or publication."""


class StudentMarkCorrectionError(Exception):
    """Safe, user-facing failure from a transactional marks correction."""


@dataclass(frozen=True)
class CalculatedExamResult:
    student_id: int
    enrollment_id: int
    total_marks: Decimal
    maximum_marks: Decimal
    percentage: Decimal
    grade: str
    outcome: str


def _examination_pk(examination_or_id):
    return getattr(examination_or_id, 'pk', examination_or_id)


def _locked_publication_context(examination_or_id):
    """Acquire all publication locks in a stable order inside atomic()."""
    examination_id = _examination_pk(examination_or_id)
    school_id = Examination.objects.filter(pk=examination_id).values_list(
        'school_id', flat=True,
    ).first()
    if school_id is None:
        raise ExaminationPublicationError('Examination was not found.')

    # Lock order: school, examination, academic year, grading scheme and bands,
    # schedules, rooms and sections, students, enrollments, then marks.
    school = _lock_school_for_scheduling(school_id)
    try:
        examination = Examination.objects.select_for_update().get(
            pk=examination_id,
            school_id=school.pk,
        )
    except Examination.DoesNotExist as exc:
        raise ExaminationPublicationError('Examination changed while publication was starting.') from exc

    if not examination.active_status:
        raise ExaminationPublicationError('Only an active examination can be published.')
    if examination.status == Examination.StatusChoices.PUBLISHED:
        raise ExaminationPublicationError('Examination is already published.')

    try:
        academic_year = AcademicYear.objects.select_for_update().get(
            pk=examination.academic_year_id,
            school_id=school.pk,
        )
    except AcademicYear.DoesNotExist as exc:
        raise ExaminationPublicationError('Examination academic year is invalid for its school.') from exc

    if not examination.grading_scheme_id:
        raise ExaminationPublicationError('An active grading scheme is required before publication.')
    try:
        grading_scheme = GradingScheme.objects.select_for_update().get(
            pk=examination.grading_scheme_id,
            school_id=school.pk,
            academic_year_id=academic_year.pk,
            active_status=True,
        )
    except GradingScheme.DoesNotExist as exc:
        raise ExaminationPublicationError('Examination requires an active grading scheme for its school and year.') from exc

    # Lock all bands, including inactive ones, so concurrent edits/inserts cannot
    # change the grading scheme while this transaction is calculating results.
    list(GradeBand.objects.select_for_update().filter(
        grading_scheme_id=grading_scheme.pk,
    ).order_by('pk'))
    try:
        grading_scheme.validate_complete_coverage()
    except ValidationError as exc:
        raise ExaminationPublicationError('Grading scheme must cover 0 through 100 without gaps or overlaps.') from exc

    schedules = list(
        ExaminationSchedule.objects.select_for_update().filter(
            examination_id=examination.pk,
            active_status=True,
        ).order_by('pk')
    )
    if not schedules:
        raise ExaminationPublicationError('An examination needs at least one active schedule to publish.')
    for schedule in schedules:
        try:
            schedule.full_clean(validate_unique=False, validate_constraints=False)
        except ValidationError as exc:
            raise ExaminationPublicationError(
                f'Examination schedule {schedule.pk} is invalid and prevents publication.'
            ) from exc

    section_ids = sorted({schedule.class_section_id for schedule in schedules})
    classroom_ids = sorted({schedule.class_section.classroom_id for schedule in schedules})
    list(ClassRoom.objects.select_for_update().filter(pk__in=classroom_ids).order_by('pk'))
    list(ClassSection.objects.select_for_update().filter(pk__in=section_ids).order_by('pk'))

    # Lock students first, then every enrollment in this academic year. Locking
    # inactive/history rows as well prevents one being reactivated into the
    # eligible set while publication is in progress.
    student_ids = list(
        Enrollment.objects.filter(academic_year_id=academic_year.pk)
        .order_by('student_id')
        .values_list('student_id', flat=True)
        .distinct()
    )
    students = list(
        Student.objects.select_for_update().filter(pk__in=student_ids).order_by('pk')
    )
    students_by_id = {student.pk: student for student in students}
    enrollments = list(
        Enrollment.objects.select_for_update().filter(
            academic_year_id=academic_year.pk,
        ).order_by('student_id', 'pk')
    )

    scheduled_section_ids = set(section_ids)
    eligible_enrollments = []
    for enrollment in enrollments:
        if (
            enrollment.active_status
            and enrollment.status == Enrollment.StatusChoices.ACTIVE
            and enrollment.class_section_id in scheduled_section_ids
        ):
            student = students_by_id.get(enrollment.student_id)
            if student is None or not student.active_status:
                continue
            if student.school_id != school.pk:
                raise ExaminationPublicationError('An active enrollment crosses the examination school boundary.')
            if enrollment.class_section.classroom_id != enrollment.classroom_id:
                raise ExaminationPublicationError('An active enrollment has an inconsistent classroom and section.')
            if enrollment.classroom.school_id != school.pk:
                raise ExaminationPublicationError('An active enrollment belongs to another school.')
            eligible_enrollments.append(enrollment)

    enrollments_by_section = {}
    for enrollment in eligible_enrollments:
        enrollments_by_section.setdefault(enrollment.class_section_id, []).append(enrollment)
    empty_sections = sorted(section_id for section_id in section_ids if not enrollments_by_section.get(section_id))
    if empty_sections:
        raise ExaminationPublicationError(
            'Every scheduled section must have at least one eligible active student.'
        )

    eligible_student_ids = sorted({enrollment.student_id for enrollment in eligible_enrollments})
    marks = list(
        StudentMark.objects.select_for_update().filter(
            schedule_id__in=[schedule.pk for schedule in schedules],
            student_id__in=eligible_student_ids,
            active_status=True,
        ).order_by('schedule_id', 'student_id', 'pk')
    )
    marks_by_pair = {(mark.schedule_id, mark.student_id): mark for mark in marks}

    schedules_by_section = {}
    for schedule in schedules:
        schedules_by_section.setdefault(schedule.class_section_id, []).append(schedule)

    results = []
    for enrollment in eligible_enrollments:
        student_schedules = schedules_by_section[enrollment.class_section_id]
        total_marks = Decimal('0.00')
        maximum_marks = Decimal('0.00')
        passed_every_schedule = True

        for schedule in student_schedules:
            mark = marks_by_pair.get((schedule.pk, enrollment.student_id))
            if mark is None:
                raise ExaminationPublicationError(
                    f'Marks are missing for student {enrollment.student_id} '
                    f'on required schedule {schedule.pk}.'
                )
            if mark.enrollment_id != enrollment.pk:
                raise ExaminationPublicationError(
                    f'Marks for student {enrollment.student_id} do not match the active enrollment.'
                )
            if (
                mark.marks_obtained < 0
                or mark.marks_obtained > schedule.maximum_marks
                or (mark.is_absent and mark.marks_obtained != 0)
            ):
                raise ExaminationPublicationError(
                    f'Marks for student {enrollment.student_id} are invalid for schedule {schedule.pk}.'
                )
            total_marks += Decimal('0.00') if mark.is_absent else mark.marks_obtained
            maximum_marks += schedule.maximum_marks
            if mark.marks_obtained < schedule.pass_marks:
                passed_every_schedule = False

        percentage = (total_marks * Decimal('100') / maximum_marks).quantize(
            Decimal('0.01'), rounding=ROUND_HALF_UP,
        )
        try:
            grade = grading_scheme.get_band_for_percentage(percentage).grade
        except ValidationError as exc:
            raise ExaminationPublicationError(
                f'No unique grade band matches student {enrollment.student_id} percentage.'
            ) from exc

        results.append(CalculatedExamResult(
            student_id=enrollment.student_id,
            enrollment_id=enrollment.pk,
            total_marks=total_marks,
            maximum_marks=maximum_marks,
            percentage=percentage,
            grade=grade,
            outcome=(
                ExamResult.OutcomeChoices.PASS
                if passed_every_schedule
                else ExamResult.OutcomeChoices.FAIL
            ),
        ))

    return examination, grading_scheme, results


def calculate_examination_results(examination_or_id):
    """Return deterministic result snapshots without saving or publishing them."""
    try:
        with transaction.atomic():
            _, _, results = _locked_publication_context(examination_or_id)
            return results
    except IntegrityError as exc:
        raise ExaminationPublicationError(
            'Result calculation could not complete because the examination data changed concurrently.'
        ) from exc


def publish_examination(examination_or_id):
    """Validate, calculate, snapshot, and publish an examination atomically."""
    try:
        with transaction.atomic():
            examination, _, results = _locked_publication_context(examination_or_id)
            if ExamResult.objects.filter(examination_id=examination.pk).exists():
                raise ExaminationPublicationError(
                    'Unpublished examination already has result snapshots; publication was stopped.'
                )

            published_at = timezone.now()
            for result in results:
                ExamResult.objects.create(
                    examination_id=examination.pk,
                    student_id=result.student_id,
                    enrollment_id=result.enrollment_id,
                    total_marks=result.total_marks,
                    maximum_marks=result.maximum_marks,
                    percentage=result.percentage,
                    grade=result.grade,
                    outcome=result.outcome,
                    calculated_at=published_at,
                    published_at=published_at,
                )

            # This guarded update is intentionally service-owned. Ordinary model
            # saves cannot transition an examination to published.
            updated = Examination.objects.filter(
                pk=examination.pk,
                status__in=[
                    Examination.StatusChoices.DRAFT,
                    Examination.StatusChoices.SCHEDULED,
                ],
                active_status=True,
            ).update(
                status=Examination.StatusChoices.PUBLISHED,
                published_at=published_at,
                updated_at=published_at,
            )
            if updated != 1:
                raise ExaminationPublicationError('Examination could not be published in its current state.')

            examination.status = Examination.StatusChoices.PUBLISHED
            examination.published_at = published_at
            return list(ExamResult.objects.filter(
                examination_id=examination.pk,
            ).order_by('student_id'))
    except IntegrityError as exc:
        raise ExaminationPublicationError(
            'Examination results could not be published because a conflicting result record exists.'
        ) from exc


def correct_student_mark(mark_id, *, marks_obtained, is_absent, reason, changed_by):
    """Correct one mark and, when published, its result snapshot atomically.

    This is the sole authorized bypass for published StudentMark/ExamResult
    immutability. It uses narrow queryset updates only after the shared school
    lock and stable row locks have been acquired and validation has completed.
    """
    try:
        with transaction.atomic():
            lookup = StudentMark.objects.filter(pk=mark_id).values(
                'schedule_id', 'schedule__examination_id', 'schedule__examination__school_id',
            ).first()
            if lookup is None:
                raise StudentMarkCorrectionError('Student mark was not found.')
            school = _lock_school_for_scheduling(lookup['schedule__examination__school_id'])
            try:
                examination = Examination.objects.select_for_update().get(
                    pk=lookup['schedule__examination_id'], school_id=school.pk,
                )
                schedule = ExaminationSchedule.objects.select_for_update().select_related(
                    'class_section__classroom', 'subject', 'marks_teacher',
                ).get(pk=lookup['schedule_id'], examination=examination)
                student_id = StudentMark.objects.filter(pk=mark_id).values_list('student_id', flat=True).get()
                student = Student.objects.select_for_update().get(pk=student_id)
                enrollment_id = StudentMark.objects.filter(pk=mark_id).values_list('enrollment_id', flat=True).get()
                enrollment = Enrollment.objects.select_for_update().select_related(
                    'student', 'academic_year', 'classroom', 'class_section',
                ).get(pk=enrollment_id)
                mark = StudentMark.objects.select_for_update().select_related(
                    'schedule__examination', 'schedule__class_section__classroom',
                    'schedule__subject', 'schedule__marks_teacher', 'student',
                    'enrollment__student', 'enrollment__academic_year',
                    'enrollment__classroom', 'enrollment__class_section',
                ).get(pk=mark_id)
            except (Examination.DoesNotExist, ExaminationSchedule.DoesNotExist,
                    Student.DoesNotExist, Enrollment.DoesNotExist, StudentMark.DoesNotExist) as exc:
                raise StudentMarkCorrectionError('Student mark changed while correction was starting.') from exc

            if examination.status != Examination.StatusChoices.PUBLISHED and not examination.active_status:
                raise StudentMarkCorrectionError('Marks on an inactive examination cannot be corrected.')
            if changed_by.role == 'teacher':
                if examination.status == Examination.StatusChoices.PUBLISHED or schedule.marks_teacher_id != changed_by.pk:
                    raise StudentMarkCorrectionError('Teachers may correct only their own unpublished schedules.')
            elif changed_by.role != 'school_admin' or changed_by.school_id != school.pk:
                raise StudentMarkCorrectionError('Only a school administrator may correct these marks.')
            changed_at = timezone.now()
            old_marks, old_absent = mark.marks_obtained, mark.is_absent
            target_marks = mark.marks_obtained if marks_obtained is None else marks_obtained
            target_absent = mark.is_absent if is_absent is None else is_absent
            corrected = mark
            corrected.schedule = schedule
            corrected.student = student
            corrected.enrollment = enrollment
            corrected.marks_obtained = target_marks
            corrected.is_absent = target_absent
            try:
                corrected.validate_mark_values(allow_published=True)
            except ValidationError as exc:
                raise StudentMarkCorrectionError(exc.message_dict if hasattr(exc, 'message_dict') else exc.messages) from exc

            if (old_marks, old_absent) == (target_marks, target_absent):
                raise StudentMarkCorrectionError('Correction must change marks or absence status.')

            if examination.status != Examination.StatusChoices.PUBLISHED:
                corrected.save(update_fields=['marks_obtained', 'is_absent', 'updated_at'])
            else:
                # Follow publication's lock order through marks; then lock the
                # existing result snapshot before updating either immutable row.
                result = ExamResult.objects.select_for_update().filter(
                    examination=examination, student=student,
                ).first()
                if result is None:
                    raise StudentMarkCorrectionError('Published result snapshot was not found.')
                changed = StudentMark.objects.filter(pk=mark.pk).update(
                    marks_obtained=target_marks, is_absent=target_absent, updated_at=changed_at,
                )
                if changed != 1:
                    raise StudentMarkCorrectionError('Student mark could not be corrected.')

                # Recalculate only this student's snapshot using the same
                # schedule/mark/grade rules used during publication.
                schedules = list(ExaminationSchedule.objects.filter(
                    examination=examination, class_section_id=enrollment.class_section_id,
                    active_status=True,
                ).select_related('class_section', 'subject').order_by('pk'))
                marks = {row.schedule_id: row for row in StudentMark.objects.filter(
                    schedule_id__in=[row.pk for row in schedules], student=student,
                    active_status=True,
                )}
                total = Decimal('0.00')
                maximum = Decimal('0.00')
                passed = True
                for scheduled in schedules:
                    current = marks.get(scheduled.pk)
                    if current is None or current.enrollment_id != enrollment.pk:
                        raise StudentMarkCorrectionError('Required student marks are incomplete for recalculation.')
                    if current.marks_obtained > scheduled.maximum_marks or current.marks_obtained < 0 or (current.is_absent and current.marks_obtained != 0):
                        raise StudentMarkCorrectionError('Student marks are invalid for result recalculation.')
                    total += Decimal('0.00') if current.is_absent else current.marks_obtained
                    maximum += scheduled.maximum_marks
                    if current.marks_obtained < scheduled.pass_marks:
                        passed = False
                if maximum <= 0 or examination.grading_scheme_id is None:
                    raise StudentMarkCorrectionError('Published result cannot be recalculated from the current examination setup.')
                percentage = (total * Decimal('100') / maximum).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                try:
                    grade = examination.grading_scheme.get_band_for_percentage(percentage).grade
                except ValidationError as exc:
                    raise StudentMarkCorrectionError('No grade band matches the recalculated result.') from exc
                result_changed = ExamResult.objects.filter(pk=result.pk).update(
                    enrollment_id=enrollment.pk, total_marks=total, maximum_marks=maximum,
                    percentage=percentage, grade=grade,
                    outcome=ExamResult.OutcomeChoices.PASS if passed else ExamResult.OutcomeChoices.FAIL,
                    calculated_at=changed_at,
                )
                if result_changed != 1:
                    raise StudentMarkCorrectionError('Result snapshot could not be recalculated.')

            audit = MarkAudit(
                mark=mark, old_marks=old_marks, new_marks=target_marks,
                old_is_absent=old_absent, new_is_absent=target_absent,
                changed_by=changed_by, reason=reason,
            )
            audit.save()
            mark.marks_obtained, mark.is_absent = target_marks, target_absent
            return mark, audit
    except IntegrityError as exc:
        raise StudentMarkCorrectionError('Correction conflicted with another marks operation.') from exc

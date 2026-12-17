import uuid
from decimal import Decimal, ROUND_HALF_UP
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.utils import timezone


class BaseClass(models.Model):
    uuid = models.UUIDField(unique=True,default=uuid.uuid4,editable=False)
    active_status = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True

class SchoolProfile(BaseClass):
    name = models.CharField(max_length=200)
    address = models.TextField()
    phone = models.CharField(max_length=15)
    email = models.EmailField()
    website = models.URLField(blank=True, null=True)
    established_year = models.PositiveIntegerField(blank=True, null=True)
    logo = models.ImageField(upload_to='school/logo/', blank=True, null=True)

    class Meta:
        verbose_name = 'School Profile'
        verbose_name_plural = 'School Profile'

    def __str__(self):
        return self.name


def _lock_school_for_scheduling(school_id):
    """Lock the school row shared by period and timetable write operations.

    Callers must already be inside transaction.atomic().
    """
    return SchoolProfile.objects.select_for_update().get(pk=school_id)


class AcademicYear(BaseClass):
    school = models.ForeignKey(
        SchoolProfile,
        on_delete=models.PROTECT,
        related_name='academic_years',
    )
    start_year = models.PositiveSmallIntegerField()
    end_year = models.PositiveSmallIntegerField()
    is_current = models.BooleanField(default=False)
    current_year_key = models.GeneratedField(
        expression=models.Case(
            models.When(is_current=True, then=models.Value(1)),
            default=models.Value(None),
            output_field=models.IntegerField(),
        ),
        output_field=models.IntegerField(null=True),
        db_persist=True,
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['school', 'start_year'],
                name='unique_academic_year_per_school',
            ),
            models.CheckConstraint(
                condition=models.Q(end_year=models.F('start_year') + 1),
                name='academic_year_end_follows_start',
            ),
            models.CheckConstraint(
                condition=models.Q(is_current=False) | models.Q(active_status=True),
                name='current_academic_year_must_be_active',
            ),
            models.UniqueConstraint(
                fields=['school', 'current_year_key'],
                name='unique_current_academic_year_per_school',
            ),
        ]
        ordering = ['start_year']

    @property
    def name(self):
        return f'{self.start_year}-{self.end_year}'

    def clean(self):
        super().clean()
        if self.is_current and not self.active_status:
            raise ValidationError({'is_current': 'Only an active academic year can be current.'})
        if self.start_year and self.end_year and self.end_year != self.start_year + 1:
            raise ValidationError({
                'end_year': 'End year must be exactly one year after start year.'
            })

    def __str__(self):
        return f'{self.name} - {self.school.name}'


class ClassRoom(BaseClass):
    school = models.ForeignKey(
        SchoolProfile,
        on_delete=models.PROTECT,
        related_name='classrooms',
    )
    class_number = models.PositiveSmallIntegerField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['school', 'class_number'],
                name='unique_class_number_per_school',
            ),
            models.CheckConstraint(
                condition=models.Q(class_number__gte=1, class_number__lte=12),
                name='class_number_between_1_and_12',
            ),
        ]
        ordering = ['class_number']

    @property
    def name(self):
        return f'Class {self.class_number}'

    def clean(self):
        super().clean()
        if self.class_number is not None and not 1 <= self.class_number <= 12:
            raise ValidationError({
                'class_number': 'Class number must be between 1 and 12.'
            })

    def __str__(self):
        return f'{self.name} - {self.school.name}'


class ClassSection(BaseClass):
    classroom = models.ForeignKey(
        ClassRoom,
        on_delete=models.PROTECT,
        related_name='sections',
    )
    name = models.CharField(max_length=20)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['classroom', 'name'],
                name='unique_section_name_per_classroom',
            ),
        ]
        ordering = ['name']

    def __str__(self):
        return f'{self.classroom.name} - Section {self.name} ({self.classroom.school.name})'


class Student(BaseClass):
    class GenderChoices(models.TextChoices):
        MALE = 'male', 'Male'
        FEMALE = 'female', 'Female'
        OTHER = 'other', 'Other'

    school = models.ForeignKey(
        SchoolProfile,
        on_delete=models.PROTECT,
        related_name='students',
    )
    admission_number = models.CharField(max_length=50)
    first_name = models.CharField(max_length=150)
    last_name = models.CharField(max_length=150, blank=True)
    date_of_birth = models.DateField(blank=True, null=True)
    gender = models.CharField(max_length=10, choices=GenderChoices.choices, blank=True)
    address = models.TextField(blank=True)
    phone = models.CharField(max_length=15, blank=True)
    email = models.EmailField(blank=True)
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='student_profile',
        blank=True,
        null=True,
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['school', 'admission_number'],
                name='unique_student_admission_per_school',
            ),
        ]
        ordering = ['admission_number']

    def clean(self):
        super().clean()
        if self.user_id and self.school_id:
            errors = {}
            if self.user.role != 'student':
                errors['user'] = 'Linked user must have the student role.'
            if self.user.school_id != self.school_id:
                errors['user'] = 'Linked student user must belong to the same school.'
            if errors:
                raise ValidationError(errors)

    def __str__(self):
        return f'{self.admission_number} - {self.first_name} {self.last_name}'.strip()


class Parent(BaseClass):
    school = models.ForeignKey(
        SchoolProfile,
        on_delete=models.PROTECT,
        related_name='parents',
    )
    first_name = models.CharField(max_length=150)
    last_name = models.CharField(max_length=150, blank=True)
    phone = models.CharField(max_length=15, blank=True)
    email = models.EmailField(blank=True)
    address = models.TextField(blank=True)
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='parent_profile',
        blank=True,
        null=True,
    )

    class Meta:
        ordering = ['last_name', 'first_name']

    def clean(self):
        super().clean()
        if self.user_id and self.school_id:
            errors = {}
            if self.user.role != 'parent':
                errors['user'] = 'Linked user must have the parent role.'
            if self.user.school_id != self.school_id:
                errors['user'] = 'Linked parent user must belong to the same school.'
            if errors:
                raise ValidationError(errors)

    def __str__(self):
        return f'{self.first_name} {self.last_name}'.strip()


class StudentParent(BaseClass):
    class RelationshipChoices(models.TextChoices):
        MOTHER = 'mother', 'Mother'
        FATHER = 'father', 'Father'
        GUARDIAN = 'guardian', 'Guardian'
        GRANDPARENT = 'grandparent', 'Grandparent'
        OTHER = 'other', 'Other'

    student = models.ForeignKey(
        Student,
        on_delete=models.PROTECT,
        related_name='parent_relationships',
    )
    parent = models.ForeignKey(
        Parent,
        on_delete=models.PROTECT,
        related_name='student_relationships',
    )
    relationship_type = models.CharField(max_length=20, choices=RelationshipChoices.choices)
    is_primary_contact = models.BooleanField(default=False)
    is_emergency_contact = models.BooleanField(default=False)
    contact_phone = models.CharField(max_length=15, blank=True)
    contact_email = models.EmailField(blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['student', 'parent'],
                name='unique_parent_per_student',
            ),
        ]
        ordering = ['student_id', 'parent_id']

    def clean(self):
        super().clean()
        if self.student_id and self.parent_id:
            if self.student.school_id != self.parent.school_id:
                raise ValidationError({
                    'parent': 'Student and parent must belong to the same school.'
                })

    def __str__(self):
        return f'{self.parent} - {self.relationship_type} of {self.student}'


class Enrollment(BaseClass):
    class StatusChoices(models.TextChoices):
        ACTIVE = 'active', 'Active'
        TRANSFERRED = 'transferred', 'Transferred'
        COMPLETED = 'completed', 'Completed'
        WITHDRAWN = 'withdrawn', 'Withdrawn'

    student = models.ForeignKey(
        Student,
        on_delete=models.PROTECT,
        related_name='enrollments',
    )
    academic_year = models.ForeignKey(
        AcademicYear,
        on_delete=models.PROTECT,
        related_name='enrollments',
    )
    classroom = models.ForeignKey(
        ClassRoom,
        on_delete=models.PROTECT,
        related_name='enrollments',
    )
    class_section = models.ForeignKey(
        ClassSection,
        on_delete=models.PROTECT,
        related_name='enrollments',
    )
    start_date = models.DateField(default=timezone.localdate)
    end_date = models.DateField(blank=True, null=True)
    status = models.CharField(
        max_length=20,
        choices=StatusChoices.choices,
        default=StatusChoices.ACTIVE,
    )
    active_enrollment_key = models.GeneratedField(
        expression=models.Case(
            models.When(status=StatusChoices.ACTIVE, then=models.Value(1)),
            default=models.Value(None),
            output_field=models.IntegerField(),
        ),
        output_field=models.IntegerField(null=True),
        db_persist=True,
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['student', 'academic_year', 'active_enrollment_key'],
                name='unique_active_enrollment_per_student_year',
            ),
        ]
        ordering = ['-start_date', '-id']

    def clean(self):
        super().clean()
        errors = {}
        school_id = self.student.school_id if self.student_id else None

        if school_id and self.academic_year_id and self.academic_year.school_id != school_id:
            errors['academic_year'] = 'Academic year must belong to the student\'s school.'
        if school_id and self.classroom_id and self.classroom.school_id != school_id:
            errors['classroom'] = 'Classroom must belong to the student\'s school.'
        if school_id and self.class_section_id:
            if self.class_section.classroom.school_id != school_id:
                errors['class_section'] = 'Section must belong to the student\'s school.'
            if self.classroom_id and self.class_section.classroom_id != self.classroom_id:
                errors['class_section'] = 'Section must belong to the selected classroom.'
        if self.start_date and self.end_date and self.end_date < self.start_date:
            errors['end_date'] = 'End date cannot be earlier than start date.'

        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return (
            f'{self.student} - {self.classroom.name} '
            f'{self.class_section.name} ({self.academic_year.name})'
        )


class FeeCategory(BaseClass):
    school = models.ForeignKey(
        SchoolProfile,
        on_delete=models.PROTECT,
        related_name='fee_categories',
    )
    name = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    active_name_key = models.GeneratedField(
        expression=models.Case(
            models.When(active_status=True, then=models.Value(1)),
            default=models.Value(None),
            output_field=models.IntegerField(),
        ),
        output_field=models.IntegerField(null=True),
        db_persist=True,
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['school', 'name', 'active_name_key'],
                name='unique_active_fee_category_name',
            ),
        ]
        indexes = [models.Index(fields=['school', 'active_status', 'name'])]
        ordering = ['name']

    def clean(self):
        super().clean()
        if self.name is not None:
            self.name = self.name.strip()
        if self.active_status and self.school_id and not self.school.active_status:
            raise ValidationError({'school': 'An active fee category requires an active school.'})

    def save(self, *args, **kwargs):
        self.full_clean(validate_unique=False, validate_constraints=False)
        return super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.name} - {self.school.name}'


class FeeStructure(BaseClass):
    school = models.ForeignKey(
        SchoolProfile,
        on_delete=models.PROTECT,
        related_name='fee_structures',
    )
    academic_year = models.ForeignKey(
        AcademicYear,
        on_delete=models.PROTECT,
        related_name='fee_structures',
    )
    category = models.ForeignKey(
        FeeCategory,
        on_delete=models.PROTECT,
        related_name='fee_structures',
    )
    classroom = models.ForeignKey(
        ClassRoom,
        on_delete=models.PROTECT,
        related_name='fee_structures',
    )
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    due_date = models.DateField(blank=True, null=True)
    active_structure_key = models.GeneratedField(
        expression=models.Case(
            models.When(active_status=True, then=models.Value(1)),
            default=models.Value(None),
            output_field=models.IntegerField(),
        ),
        output_field=models.IntegerField(null=True),
        db_persist=True,
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=[
                    'school', 'academic_year', 'classroom', 'category',
                    'active_structure_key',
                ],
                name='unique_active_fee_structure_scope',
            ),
            models.CheckConstraint(
                condition=models.Q(amount__gt=0),
                name='fee_structure_amount_positive',
            ),
        ]
        indexes = [
            models.Index(fields=['school', 'academic_year', 'active_status']),
            models.Index(fields=['classroom', 'category']),
        ]
        ordering = ['academic_year_id', 'classroom_id', 'category__name']

    def clean(self):
        super().clean()
        errors = {}
        if self.school_id and self.academic_year_id and self.academic_year.school_id != self.school_id:
            errors['academic_year'] = 'Academic year must belong to the fee structure school.'
        if self.school_id and self.category_id and self.category.school_id != self.school_id:
            errors['category'] = 'Fee category must belong to the fee structure school.'
        if self.school_id and self.classroom_id and self.classroom.school_id != self.school_id:
            errors['classroom'] = 'Classroom must belong to the fee structure school.'
        if self.amount is not None and self.amount <= 0:
            errors['amount'] = 'Fee amount must be greater than zero.'
        if self.active_status:
            if self.school_id and not self.school.active_status:
                errors['school'] = 'An active fee structure requires an active school.'
            if self.academic_year_id and not self.academic_year.active_status:
                errors['academic_year'] = 'An active fee structure requires an active academic year.'
            if self.category_id and not self.category.active_status:
                errors['category'] = 'An active fee structure requires an active fee category.'
            if self.classroom_id and not self.classroom.active_status:
                errors['classroom'] = 'An active fee structure requires an active classroom.'
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.full_clean(validate_unique=False, validate_constraints=False)
        return super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.category.name} - {self.classroom.name} ({self.amount})'


class StudentFee(BaseClass):
    class PaymentStatusChoices(models.TextChoices):
        PENDING = 'pending', 'Pending'
        PARTIAL = 'partial', 'Partially Paid'
        PAID = 'paid', 'Paid'

    school = models.ForeignKey(
        SchoolProfile,
        on_delete=models.PROTECT,
        related_name='student_fees',
    )
    student = models.ForeignKey(
        Student,
        on_delete=models.PROTECT,
        related_name='fee_assignments',
    )
    enrollment = models.ForeignKey(
        Enrollment,
        on_delete=models.PROTECT,
        related_name='fee_assignments',
    )
    fee_structure = models.ForeignKey(
        FeeStructure,
        on_delete=models.PROTECT,
        related_name='student_fees',
    )
    assigned_amount = models.DecimalField(max_digits=10, decimal_places=2)
    amount_paid = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    due_date = models.DateField(blank=True, null=True)
    payment_status = models.CharField(
        max_length=10,
        choices=PaymentStatusChoices.choices,
        default=PaymentStatusChoices.PENDING,
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['enrollment', 'fee_structure'],
                name='unique_fee_assignment_per_enrollment',
            ),
            models.CheckConstraint(
                condition=models.Q(assigned_amount__gt=0),
                name='student_fee_assigned_amount_positive',
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(amount_paid__gte=0)
                    & models.Q(amount_paid__lte=models.F('assigned_amount'))
                ),
                name='student_fee_amount_paid_in_range',
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(payment_status='pending', amount_paid=0)
                    | models.Q(
                        payment_status='partial', amount_paid__gt=0,
                        amount_paid__lt=models.F('assigned_amount'),
                    )
                    | models.Q(
                        payment_status='paid',
                        amount_paid=models.F('assigned_amount'),
                    )
                ),
                name='student_fee_payment_status_matches_balance',
            ),
        ]
        indexes = [
            models.Index(fields=['school', 'payment_status', 'due_date']),
            models.Index(fields=['student', 'due_date']),
        ]
        ordering = ['due_date', 'student_id', 'pk']

    @property
    def outstanding_balance(self):
        return self.assigned_amount - self.amount_paid

    def clean(self):
        super().clean()
        errors = {}
        if self.school_id and self.student_id and self.student.school_id != self.school_id:
            errors['student'] = 'Student must belong to the student fee school.'
        if self.enrollment_id and self.student_id and self.enrollment.student_id != self.student_id:
            errors['enrollment'] = 'Enrollment must belong to the selected student.'
        if self.fee_structure_id and self.school_id:
            structure = self.fee_structure
            if structure.school_id != self.school_id:
                errors['fee_structure'] = 'Fee structure must belong to the student fee school.'
            if self.enrollment_id:
                if self.enrollment.academic_year_id != structure.academic_year_id:
                    errors['enrollment'] = 'Enrollment academic year must match the fee structure.'
                if self.enrollment.classroom_id != structure.classroom_id:
                    errors['enrollment'] = 'Enrollment classroom must match the fee structure.'
        if self.assigned_amount is not None and self.assigned_amount <= 0:
            errors['assigned_amount'] = 'Assigned amount must be greater than zero.'
        if self.amount_paid is not None and self.amount_paid < 0:
            errors['amount_paid'] = 'Amount paid cannot be negative.'
        if (
            self.assigned_amount is not None and self.amount_paid is not None
            and self.amount_paid > self.assigned_amount
        ):
            errors['amount_paid'] = 'Amount paid cannot exceed the assigned amount.'
        if self.payment_status and self.assigned_amount is not None and self.amount_paid is not None:
            expected_status = (
                self.PaymentStatusChoices.PENDING if self.amount_paid == 0
                else self.PaymentStatusChoices.PAID if self.amount_paid == self.assigned_amount
                else self.PaymentStatusChoices.PARTIAL
            )
            if self.payment_status != expected_status:
                errors['payment_status'] = 'Payment status must match the outstanding balance.'
        if self._state.adding:
            if self.fee_structure_id and not self.fee_structure.active_status:
                errors['fee_structure'] = 'New assignments require an active fee structure.'
            if self.fee_structure_id and not self.fee_structure.category.active_status:
                errors['fee_structure'] = 'New assignments require an active fee category.'
            if self.fee_structure_id and not self.fee_structure.academic_year.active_status:
                errors['fee_structure'] = 'New assignments require an active academic year.'
            if self.enrollment_id:
                if not self.enrollment.active_status or self.enrollment.status != Enrollment.StatusChoices.ACTIVE:
                    errors['enrollment'] = 'New fee assignments require an active enrollment.'
                if not self.enrollment.academic_year.active_status:
                    errors['enrollment'] = 'New fee assignments require an active academic year.'
            if self.student_id and not self.student.active_status:
                errors['student'] = 'New fee assignments require an active student.'
            if self.fee_structure_id and not self.fee_structure.classroom.active_status:
                errors['fee_structure'] = 'New assignments require an active classroom.'
        if self.pk is not None:
            previous = type(self).objects.filter(pk=self.pk).values(
                'school_id', 'student_id', 'enrollment_id', 'fee_structure_id',
                'assigned_amount', 'amount_paid', 'due_date', 'payment_status',
            ).first()
            if previous and any((
                previous['school_id'] != self.school_id,
                previous['student_id'] != self.student_id,
                previous['enrollment_id'] != self.enrollment_id,
                previous['fee_structure_id'] != self.fee_structure_id,
                previous['assigned_amount'] != self.assigned_amount,
                previous['amount_paid'] != self.amount_paid,
                previous['due_date'] != self.due_date,
                previous['payment_status'] != self.payment_status,
            )):
                errors['__all__'] = (
                    'Student fee financial fields can only be changed through the fee services.'
                )
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.full_clean(validate_unique=False, validate_constraints=False)
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if self.pk is not None and self.payments.exists():
            raise ValidationError('Student fees with payment history cannot be deleted.')
        return super().delete(*args, **kwargs)

    def __str__(self):
        return f'{self.student} - {self.fee_structure.category.name} ({self.outstanding_balance} outstanding)'


class FeePayment(models.Model):
    class PaymentMethodChoices(models.TextChoices):
        CASH = 'cash', 'Cash'
        BANK_TRANSFER = 'bank_transfer', 'Bank Transfer'
        CHEQUE = 'cheque', 'Cheque'
        CARD = 'card', 'Card'
        OTHER = 'other', 'Other'

    school = models.ForeignKey(
        SchoolProfile,
        on_delete=models.PROTECT,
        related_name='fee_payments',
    )
    student_fee = models.ForeignKey(
        StudentFee,
        on_delete=models.PROTECT,
        related_name='payments',
    )
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    payment_date = models.DateField(default=timezone.localdate)
    payment_method = models.CharField(max_length=20, choices=PaymentMethodChoices.choices)
    reference_number = models.CharField(max_length=100, blank=True)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name='recorded_fee_payments',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(amount__gt=0),
                name='fee_payment_amount_positive',
            ),
        ]
        indexes = [models.Index(fields=['school', 'payment_date', 'id'])]
        ordering = ['-payment_date', '-pk']

    def clean(self):
        super().clean()
        errors = {}
        if self.school_id and self.student_fee_id and self.student_fee.school_id != self.school_id:
            errors['student_fee'] = 'Student fee must belong to the payment school.'
        if self.amount is not None and self.amount <= 0:
            errors['amount'] = 'Payment amount must be greater than zero.'
        if self.student_fee_id and self.amount is not None:
            fee = self.student_fee
            if not fee.active_status:
                errors['student_fee'] = 'Payments require an active student fee assignment.'
            if fee.amount_paid + self.amount > fee.assigned_amount:
                errors['amount'] = 'Payment cannot exceed the outstanding balance.'
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise ValidationError('Payment history is immutable and cannot be updated.')
        self.full_clean(validate_unique=False, validate_constraints=False)
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('Payment history cannot be deleted.')

    def __str__(self):
        return f'{self.student_fee} - {self.amount} on {self.payment_date}'


class PaymentReceipt(models.Model):
    school = models.ForeignKey(
        SchoolProfile,
        on_delete=models.PROTECT,
        related_name='payment_receipts',
    )
    payment = models.OneToOneField(
        FeePayment,
        on_delete=models.PROTECT,
        related_name='receipt',
    )
    receipt_number = models.CharField(max_length=64)
    issued_at = models.DateTimeField(default=timezone.now)
    student_name = models.CharField(max_length=301)
    admission_number = models.CharField(max_length=50)
    fee_description = models.CharField(max_length=200)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    payment_date = models.DateField()
    payment_method = models.CharField(max_length=20, choices=FeePayment.PaymentMethodChoices.choices)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['school', 'receipt_number'],
                name='unique_receipt_number_per_school',
            ),
        ]
        indexes = [models.Index(fields=['school', 'issued_at', 'id'])]
        ordering = ['-issued_at', '-pk']

    def clean(self):
        super().clean()
        errors = {}
        if self.school_id and self.payment_id and self.payment.school_id != self.school_id:
            errors['payment'] = 'Payment must belong to the receipt school.'
        if self.payment_id and self.amount is not None and self.payment.amount != self.amount:
            errors['amount'] = 'Receipt amount must match its payment.'
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise ValidationError('Issued receipts are immutable and cannot be updated.')
        self.full_clean(validate_unique=False, validate_constraints=False)
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('Issued receipts cannot be deleted.')

    def __str__(self):
        return self.receipt_number


class AttendanceRecord(BaseClass):
    class StatusChoices(models.TextChoices):
        PRESENT = 'present', 'Present'
        ABSENT = 'absent', 'Absent'
        LATE = 'late', 'Late'
        HALF_DAY = 'half_day', 'Half Day'

    enrollment = models.ForeignKey(
        Enrollment,
        on_delete=models.PROTECT,
        related_name='attendance_records',
    )
    attendance_date = models.DateField()
    status = models.CharField(max_length=10, choices=StatusChoices.choices)
    remarks = models.TextField(blank=True)
    marked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name='marked_attendance_records',
        blank=True,
        null=True,
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['enrollment', 'attendance_date'],
                name='unique_attendance_per_enrollment_date',
            ),
        ]
        indexes = [
            models.Index(fields=['attendance_date'], name='attendance_date_idx'),
        ]
        ordering = ['-attendance_date', 'enrollment_id']

    def clean(self):
        super().clean()
        if not self.enrollment_id or not self.attendance_date:
            return

        errors = {}
        if self._state.adding:
            if (
                not self.enrollment.active_status
                or self.enrollment.status != Enrollment.StatusChoices.ACTIVE
            ):
                errors['enrollment'] = 'New attendance requires an active enrollment.'
        else:
            original_enrollment_id = type(self).objects.filter(pk=self.pk).values_list(
                'enrollment_id', flat=True,
            ).first()
            if (
                original_enrollment_id is not None
                and original_enrollment_id != self.enrollment_id
            ):
                errors['enrollment'] = 'Attendance cannot be reassigned to another enrollment.'

        if self.attendance_date < self.enrollment.start_date:
            errors['attendance_date'] = 'Attendance date cannot be before the enrollment start date.'
        if self.enrollment.end_date and self.attendance_date > self.enrollment.end_date:
            errors['attendance_date'] = 'Attendance date cannot be after the enrollment end date.'
        if self.attendance_date > timezone.localdate():
            errors['attendance_date'] = 'Attendance date cannot be in the future.'

        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return f'{self.enrollment} - {self.attendance_date} ({self.get_status_display()})'


class AttendanceAudit(models.Model):
    attendance = models.ForeignKey(
        AttendanceRecord,
        on_delete=models.PROTECT,
        related_name='audit_entries',
    )
    old_status = models.CharField(
        max_length=10,
        choices=AttendanceRecord.StatusChoices.choices,
        blank=True,
        null=True,
    )
    new_status = models.CharField(
        max_length=10,
        choices=AttendanceRecord.StatusChoices.choices,
    )
    changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name='attendance_audit_entries',
        blank=True,
        null=True,
    )
    reason = models.TextField(blank=True)
    changed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-changed_at', '-id']

    def save(self, *args, **kwargs):
        if self.pk is not None and type(self).objects.filter(pk=self.pk).exists():
            raise ValidationError('Attendance audit records cannot be updated.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if self.pk is not None and type(self).objects.filter(pk=self.pk).exists():
            raise ValidationError('Attendance audit records cannot be deleted.')
        return super().delete(*args, **kwargs)

    def __str__(self):
        return f'Attendance {self.attendance_id}: {self.old_status} -> {self.new_status}'


class Subject(BaseClass):
    school = models.ForeignKey(
        SchoolProfile,
        on_delete=models.PROTECT,
        related_name='subjects',
    )
    code = models.CharField(max_length=30)
    name = models.CharField(max_length=150)
    description = models.TextField(blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['school', 'code'],
                name='unique_subject_code_per_school',
            ),
        ]
        ordering = ['name', 'code']

    def clean(self):
        super().clean()
        errors = {}

        if self.code is not None:
            self.code = self.code.strip().upper()
            if not self.code:
                errors['code'] = 'Subject code cannot be blank.'

        if self.name is not None:
            self.name = self.name.strip()
            if not self.name:
                errors['name'] = 'Subject name cannot be blank.'

        if self.active_status and self.school_id and not self.school.active_status:
            errors['school'] = 'An active subject must belong to an active school.'

        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.full_clean(validate_unique=False, validate_constraints=False)
        return super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.code} - {self.name} ({self.school.name})'


class PeriodTiming(BaseClass):
    school = models.ForeignKey(
        SchoolProfile,
        on_delete=models.PROTECT,
        related_name='period_timings',
    )
    period_number = models.PositiveSmallIntegerField()
    name = models.CharField(max_length=40)
    start_time = models.TimeField()
    end_time = models.TimeField()
    is_instructional = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['school', 'period_number'],
                name='unique_period_number_per_school',
            ),
            models.CheckConstraint(
                condition=models.Q(end_time__gt=models.F('start_time')),
                name='period_end_after_start',
            ),
            models.CheckConstraint(
                condition=models.Q(period_number__gte=1),
                name='period_number_at_least_one',
            ),
        ]
        ordering = ['period_number']

    def clean(self):
        super().clean()
        errors = {}

        if self.period_number is not None and self.period_number < 1:
            errors['period_number'] = 'Period number must be at least 1.'

        if self.start_time is not None and self.end_time is not None:
            if self.end_time <= self.start_time:
                errors['end_time'] = 'End time must be later than start time.'
            elif self.active_status and self.school_id:
                overlapping_periods = PeriodTiming.objects.filter(
                    school_id=self.school_id,
                    active_status=True,
                    start_time__lt=self.end_time,
                    end_time__gt=self.start_time,
                )
                if self.pk is not None:
                    overlapping_periods = overlapping_periods.exclude(pk=self.pk)
                if overlapping_periods.exists():
                    errors['start_time'] = 'Active period timings cannot overlap within a school.'

        if self.active_status and self.school_id and not self.school.active_status:
            errors['school'] = 'An active period timing must belong to an active school.'

        if (
            self.pk is not None
            and not self.active_status
            and PeriodTiming.objects.filter(pk=self.pk, active_status=True).exists()
            and self.timetable_entries.filter(active_status=True).exists()
        ):
            errors['active_status'] = (
                'This period cannot be deactivated while active timetable entries depend on it.'
            )

        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if self.school_id is None:
            self.full_clean(validate_unique=False, validate_constraints=False)
            return super().save(*args, **kwargs)

        with transaction.atomic():
            self.school = _lock_school_for_scheduling(self.school_id)
            self.full_clean(validate_unique=False, validate_constraints=False)
            return super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.name} ({self.start_time:%H:%M}-{self.end_time:%H:%M}) - {self.school.name}'


class TimetableEntry(BaseClass):
    class DayChoices(models.IntegerChoices):
        MONDAY = 0, 'Monday'
        TUESDAY = 1, 'Tuesday'
        WEDNESDAY = 2, 'Wednesday'
        THURSDAY = 3, 'Thursday'
        FRIDAY = 4, 'Friday'

    academic_year = models.ForeignKey(
        AcademicYear,
        on_delete=models.PROTECT,
        related_name='timetable_entries',
    )
    class_section = models.ForeignKey(
        ClassSection,
        on_delete=models.PROTECT,
        related_name='timetable_entries',
    )
    subject = models.ForeignKey(
        Subject,
        on_delete=models.PROTECT,
        related_name='timetable_entries',
    )
    teacher = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='timetable_entries',
    )
    day_of_week = models.PositiveSmallIntegerField(choices=DayChoices.choices)
    period = models.ForeignKey(
        PeriodTiming,
        on_delete=models.PROTECT,
        related_name='timetable_entries',
    )
    active_entry_key = models.GeneratedField(
        expression=models.Case(
            models.When(active_status=True, then=models.Value(1)),
            default=models.Value(None),
            output_field=models.IntegerField(),
        ),
        output_field=models.IntegerField(null=True),
        db_persist=True,
    )

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(day_of_week__gte=0, day_of_week__lte=4),
                name='timetable_weekday_monday_to_friday',
            ),
            models.UniqueConstraint(
                fields=[
                    'academic_year',
                    'class_section',
                    'day_of_week',
                    'period',
                    'active_entry_key',
                ],
                name='unique_active_section_timetable_slot',
            ),
            models.UniqueConstraint(
                fields=[
                    'academic_year',
                    'day_of_week',
                    'period',
                    'teacher',
                    'active_entry_key',
                ],
                name='unique_active_teacher_timetable_slot',
            ),
        ]
        ordering = ['academic_year_id', 'class_section_id', 'day_of_week', 'period_id']

    def clean(self):
        super().clean()
        errors = {}

        if self.day_of_week is not None and not 0 <= self.day_of_week <= 4:
            errors['day_of_week'] = 'Timetable entries are supported Monday through Friday.'

        if not all((self.academic_year_id, self.class_section_id, self.subject_id,
                    self.teacher_id, self.period_id)):
            if errors:
                raise ValidationError(errors)
            return

        section = self.class_section
        classroom = section.classroom
        school_id = classroom.school_id
        if self.academic_year.school_id != school_id:
            errors['academic_year'] = 'Academic year and section must belong to the same school.'
        if self.subject.school_id != school_id:
            errors['subject'] = 'Subject must belong to the section\'s school.'
        if self.period.school_id != school_id:
            errors['period'] = 'Period timing must belong to the section\'s school.'
        if self.teacher.school_id != school_id:
            errors['teacher'] = 'Teacher must belong to the section\'s school.'

        previous = None
        if not self._state.adding and self.pk is not None:
            previous = type(self).objects.filter(pk=self.pk).values(
                'academic_year_id',
                'class_section_id',
                'subject_id',
                'teacher_id',
                'period_id',
                'active_status',
            ).first()

        assignment_fields = (
            'academic_year_id',
            'class_section_id',
            'subject_id',
            'teacher_id',
            'period_id',
        )
        assignment_changed = previous is None or any(
            previous[field] != getattr(self, field)
            for field in assignment_fields
        )
        activating = previous is not None and not previous['active_status'] and self.active_status
        validate_assignment = self.active_status and (assignment_changed or activating)

        if validate_assignment:
            if not classroom.active_status:
                errors['class_section'] = 'Classroom must be active.'
            if not section.active_status:
                errors['class_section'] = 'Class section must be active.'
            if not self.academic_year.active_status:
                errors['academic_year'] = 'Academic year must be active.'
            if not self.subject.active_status:
                errors['subject'] = 'Subject must be active.'
            if not self.period.active_status:
                errors['period'] = 'Period timing must be active.'
            if not self.period.is_instructional:
                errors['period'] = 'Timetable entries cannot use non-instructional periods.'
            if not self.teacher.is_active:
                errors['teacher'] = 'Teacher user must be active.'
            if self.teacher.role != 'teacher':
                errors['teacher'] = 'Assigned user must have the teacher role.'
            if not classroom.school.active_status:
                errors['class_section'] = 'School must be active.'

        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        with transaction.atomic():
            school_id = None
            if self.class_section_id is not None:
                school_id = ClassSection.objects.filter(
                    pk=self.class_section_id,
                ).values_list('classroom__school_id', flat=True).first()

            if school_id is not None:
                _lock_school_for_scheduling(school_id)

            # Related objects may have been cached before the lock was acquired.
            # Re-fetch them so active/inactive checks use the post-lock state.
            for relation in (
                'academic_year',
                'class_section',
                'subject',
                'teacher',
                'period',
            ):
                self._state.fields_cache.pop(relation, None)

            self.full_clean(validate_unique=False, validate_constraints=False)
            return super().save(*args, **kwargs)

    def __str__(self):
        return (
            f'{self.class_section} - {self.get_day_of_week_display()} '
            f'{self.period.name}: {self.subject} ({self.teacher})'
        )


class Examination(BaseClass):
    class ExamTypeChoices(models.TextChoices):
        UNIT = 'unit', 'Unit Examination'
        MID_TERM = 'mid_term', 'Mid-term Examination'
        TERM = 'term', 'Term Examination'
        FINAL = 'final', 'Final Examination'
        OTHER = 'other', 'Other'

    class StatusChoices(models.TextChoices):
        DRAFT = 'draft', 'Draft'
        SCHEDULED = 'scheduled', 'Scheduled'
        PUBLISHED = 'published', 'Published'

    school = models.ForeignKey(
        SchoolProfile,
        on_delete=models.PROTECT,
        related_name='examinations',
    )
    academic_year = models.ForeignKey(
        AcademicYear,
        on_delete=models.PROTECT,
        related_name='examinations',
    )
    grading_scheme = models.ForeignKey(
        'GradingScheme',
        on_delete=models.PROTECT,
        related_name='examinations',
        blank=True,
        null=True,
    )
    name = models.CharField(max_length=150)
    exam_type = models.CharField(max_length=20, choices=ExamTypeChoices.choices)
    description = models.TextField(blank=True)
    start_date = models.DateField()
    end_date = models.DateField()
    status = models.CharField(
        max_length=20,
        choices=StatusChoices.choices,
        default=StatusChoices.DRAFT,
    )
    published_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['school', 'academic_year', 'name'],
                name='unique_exam_name_per_school_year',
            ),
            models.CheckConstraint(
                condition=models.Q(end_date__gte=models.F('start_date')),
                name='examination_end_on_or_after_start',
            ),
        ]
        ordering = ['-start_date', 'name']

    def clean(self):
        super().clean()
        errors = {}
        previous = None

        if self.school_id and self.academic_year_id and self.academic_year.school_id != self.school_id:
            errors['academic_year'] = 'Academic year must belong to the examination school.'
        if self.grading_scheme_id:
            scheme = self.grading_scheme
            if scheme.school_id != self.school_id:
                errors['grading_scheme'] = 'Grading scheme must belong to the examination school.'
            if scheme.academic_year_id != self.academic_year_id:
                errors['grading_scheme'] = 'Grading scheme must belong to the examination academic year.'
            if not scheme.active_status:
                errors['grading_scheme'] = 'Only active grading schemes can be assigned.'
        if self.status == self.StatusChoices.PUBLISHED and not self.grading_scheme_id:
            errors['grading_scheme'] = 'A grading scheme is required before publication.'
        elif self.status == self.StatusChoices.PUBLISHED and self.grading_scheme_id:
            try:
                self.grading_scheme.validate_complete_coverage()
            except ValidationError as exc:
                if hasattr(exc, 'message_dict'):
                    errors.update(exc.message_dict)
                else:
                    errors['grading_scheme'] = exc.messages
        if self.start_date and self.end_date and self.end_date < self.start_date:
            errors['end_date'] = 'End date must not precede start date.'
        if self.status == self.StatusChoices.PUBLISHED and self.published_at is None:
            errors['published_at'] = 'Published examinations require a publication timestamp.'

        if self.school_id and self.academic_year_id and self.name:
            duplicate = type(self).objects.filter(
                school_id=self.school_id,
                academic_year_id=self.academic_year_id,
                name=self.name,
            )
            if self.pk is not None:
                duplicate = duplicate.exclude(pk=self.pk)
            if duplicate.exists():
                errors['name'] = 'An examination with this name already exists for this school and academic year.'

        if self.pk is not None:
            previous = type(self).objects.filter(pk=self.pk).values().first()
            if (
                self.status == self.StatusChoices.PUBLISHED
                and previous
                and previous['status'] != self.StatusChoices.PUBLISHED
            ):
                errors['status'] = 'Publish examinations through the result publication service.'
            if previous and previous['status'] == self.StatusChoices.PUBLISHED:
                changed_fields = [
                    field.name for field in self._meta.concrete_fields
                    if field.name not in {'id', 'uuid', 'created_at', 'updated_at'}
                    and previous[field.attname] != getattr(self, field.attname)
                ]
                if changed_fields:
                    errors['status'] = 'Published examinations cannot be edited through ordinary saves.'
        elif self.status == self.StatusChoices.PUBLISHED:
            errors['status'] = 'Publish examinations through the result publication service.'

        if not self.active_status and self.status == self.StatusChoices.PUBLISHED:
            errors['active_status'] = 'Published examinations cannot be deactivated.'

        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.full_clean(validate_unique=False, validate_constraints=False)
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if self.pk is not None and type(self).objects.filter(
            pk=self.pk,
            status=self.StatusChoices.PUBLISHED,
        ).exists():
            raise ValidationError('Published examinations cannot be deleted.')
        return super().delete(*args, **kwargs)

    def __str__(self):
        return f'{self.name} ({self.academic_year.name}) - {self.school.name}'


class ExaminationSchedule(BaseClass):
    examination = models.ForeignKey(
        Examination,
        on_delete=models.PROTECT,
        related_name='schedules',
    )
    class_section = models.ForeignKey(
        ClassSection,
        on_delete=models.PROTECT,
        related_name='examination_schedules',
    )
    subject = models.ForeignKey(
        Subject,
        on_delete=models.PROTECT,
        related_name='examination_schedules',
    )
    marks_teacher = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='examination_schedules',
    )
    paper_number = models.PositiveIntegerField(default=1)
    exam_date = models.DateField()
    start_time = models.TimeField()
    end_time = models.TimeField()
    maximum_marks = models.DecimalField(max_digits=7, decimal_places=2)
    pass_marks = models.DecimalField(max_digits=7, decimal_places=2)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['examination', 'class_section', 'subject', 'paper_number'],
                name='unique_exam_section_subject_paper',
            ),
            models.CheckConstraint(
                condition=models.Q(paper_number__gte=1),
                name='exam_paper_number_at_least_one',
            ),
            models.CheckConstraint(
                condition=models.Q(maximum_marks__gt=0),
                name='exam_schedule_maximum_marks_positive',
            ),
            models.CheckConstraint(
                condition=models.Q(pass_marks__gte=0)
                & models.Q(pass_marks__lte=models.F('maximum_marks')),
                name='exam_schedule_pass_marks_in_range',
            ),
            models.CheckConstraint(
                condition=models.Q(end_time__gt=models.F('start_time')),
                name='exam_schedule_end_after_start',
            ),
        ]
        ordering = ['exam_date', 'start_time', 'class_section_id', 'subject_id']

    def clean(self):
        super().clean()
        errors = {}

        if self.examination_id:
            examination = self.examination
            if not examination.active_status:
                errors['examination'] = 'Examination must be active.'
            if examination.status == Examination.StatusChoices.PUBLISHED:
                errors['examination'] = 'Published examinations cannot be rescheduled.'
            if self.exam_date and not examination.start_date <= self.exam_date <= examination.end_date:
                errors['exam_date'] = 'Exam date must fall within the examination date range.'

        school_id = self.examination.school_id if self.examination_id else None
        if self.class_section_id:
            classroom = self.class_section.classroom
            if not self.class_section.active_status:
                errors['class_section'] = 'Class section must be active.'
            if not classroom.active_status:
                errors['class_section'] = 'Classroom must be active.'
            if school_id and classroom.school_id != school_id:
                errors['class_section'] = 'Class section must belong to the examination school.'

        if self.subject_id:
            if not self.subject.active_status:
                errors['subject'] = 'Subject must be active.'
            if school_id and self.subject.school_id != school_id:
                errors['subject'] = 'Subject must belong to the examination school.'

        if self.marks_teacher_id:
            if not self.marks_teacher.is_active:
                errors['marks_teacher'] = 'Marks teacher must be active.'
            if self.marks_teacher.role != 'teacher':
                errors['marks_teacher'] = 'Assigned user must have the teacher role.'
            if school_id and self.marks_teacher.school_id != school_id:
                errors['marks_teacher'] = 'Marks teacher must belong to the examination school.'

        if self.maximum_marks is not None and self.maximum_marks <= 0:
            errors['maximum_marks'] = 'Maximum marks must be greater than zero.'
        if self.pass_marks is not None and self.pass_marks < 0:
            errors['pass_marks'] = 'Pass marks cannot be negative.'
        if (
            self.maximum_marks is not None
            and self.pass_marks is not None
            and self.pass_marks > self.maximum_marks
        ):
            errors['pass_marks'] = 'Pass marks cannot exceed maximum marks.'
        if self.start_time and self.end_time and self.end_time <= self.start_time:
            errors['end_time'] = 'End time must be later than start time.'

        if all((self.examination_id, self.class_section_id, self.subject_id, self.paper_number)):
            duplicate = type(self).objects.filter(
                examination_id=self.examination_id,
                class_section_id=self.class_section_id,
                subject_id=self.subject_id,
                paper_number=self.paper_number,
            )
            if self.pk is not None:
                duplicate = duplicate.exclude(pk=self.pk)
            if duplicate.exists():
                errors['paper_number'] = 'This examination paper is already scheduled for the section and subject.'

        if self.pk is not None and self.maximum_marks is not None:
            previous_maximum = type(self).objects.filter(pk=self.pk).values_list(
                'maximum_marks', flat=True,
            ).first()
            if (
                previous_maximum is not None
                and previous_maximum != self.maximum_marks
                and StudentMark.objects.filter(schedule_id=self.pk).exists()
            ):
                errors['maximum_marks'] = 'Maximum marks cannot change after marks have been recorded.'

        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.full_clean(validate_unique=False, validate_constraints=False)
        return super().save(*args, **kwargs)

    def __str__(self):
        return (
            f'{self.examination.name} - {self.class_section} - {self.subject.name} '
            f'(Paper {self.paper_number})'
        )


class GradingScheme(BaseClass):
    school = models.ForeignKey(
        SchoolProfile,
        on_delete=models.PROTECT,
        related_name='grading_schemes',
    )
    academic_year = models.ForeignKey(
        AcademicYear,
        on_delete=models.PROTECT,
        related_name='grading_schemes',
    )
    name = models.CharField(max_length=100)
    description = models.TextField(blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['school', 'academic_year', 'name'],
                name='unique_grading_scheme_per_school_year',
            ),
        ]
        ordering = ['name']

    def clean(self):
        super().clean()
        errors = {}
        if self.name is not None:
            self.name = self.name.strip()
            if not self.name:
                errors['name'] = 'Grading scheme name cannot be blank.'
        if self.school_id and self.academic_year_id and self.academic_year.school_id != self.school_id:
            errors['academic_year'] = 'Academic year must belong to the grading scheme school.'

        if self.school_id and self.academic_year_id and self.name:
            duplicate = type(self).objects.filter(
                school_id=self.school_id,
                academic_year_id=self.academic_year_id,
                name=self.name,
            )
            if self.pk is not None:
                duplicate = duplicate.exclude(pk=self.pk)
            if duplicate.exists():
                errors['name'] = 'A grading scheme with this name already exists for this school and academic year.'

        published_examinations = Examination.objects.filter(
            grading_scheme_id=self.pk,
            status=Examination.StatusChoices.PUBLISHED,
        ) if self.pk is not None else Examination.objects.none()
        if published_examinations.exists():
            previous = type(self).objects.filter(pk=self.pk).values(
                'school_id', 'academic_year_id', 'name', 'description', 'active_status',
            ).first()
            changed = previous and any((
                previous['school_id'] != self.school_id,
                previous['academic_year_id'] != self.academic_year_id,
                previous['name'] != self.name,
                previous['description'] != self.description,
                previous['active_status'] != self.active_status,
            ))
            if changed:
                errors['non_field_errors'] = (
                    'A grading scheme used by a published examination cannot be changed or deactivated.'
                )

        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.full_clean(validate_unique=False, validate_constraints=False)
        return super().save(*args, **kwargs)

    def validate_complete_coverage(self):
        bands = list(self.grade_bands.filter(active_status=True).order_by(
            'minimum_percentage', 'maximum_percentage', 'id',
        ))
        if not bands:
            raise ValidationError({'grade_bands': 'At least one active grade band is required.'})
        if bands[0].minimum_percentage != 0:
            raise ValidationError({'grade_bands': 'Grade bands must begin at 0 percent.'})
        expected_minimum = 0
        for band in bands:
            if band.minimum_percentage != expected_minimum:
                message = 'Grade bands must be contiguous without gaps or overlaps.'
                raise ValidationError({'grade_bands': message})
            expected_minimum = band.maximum_percentage
        if expected_minimum != 100:
            raise ValidationError({'grade_bands': 'Grade bands must extend through 100 percent.'})
        return True

    def get_band_for_percentage(self, percentage):
        percentage = Decimal(str(percentage))
        if not Decimal('0') <= percentage <= Decimal('100'):
            raise ValidationError({'percentage': 'Percentage must be between 0 and 100.'})
        matches = [
            band for band in self.grade_bands.filter(active_status=True)
            if band.minimum_percentage <= percentage < band.maximum_percentage
            or (percentage == 100 and band.maximum_percentage == 100)
        ]
        if len(matches) != 1:
            raise ValidationError({'grade_bands': 'Percentage does not map to exactly one active grade band.'})
        return matches[0]

    def __str__(self):
        return f'{self.name} ({self.academic_year.name}) - {self.school.name}'


class GradeBand(BaseClass):
    grading_scheme = models.ForeignKey(
        GradingScheme,
        on_delete=models.PROTECT,
        related_name='grade_bands',
    )
    grade = models.CharField(max_length=20)
    minimum_percentage = models.DecimalField(max_digits=5, decimal_places=2)
    maximum_percentage = models.DecimalField(max_digits=5, decimal_places=2)
    remark = models.CharField(max_length=150, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['grading_scheme', 'grade'],
                name='unique_grade_label_per_scheme',
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(minimum_percentage__gte=0)
                    & models.Q(minimum_percentage__lte=100)
                    & models.Q(maximum_percentage__gte=0)
                    & models.Q(maximum_percentage__lte=100)
                    & models.Q(minimum_percentage__lte=models.F('maximum_percentage'))
                ),
                name='grade_band_percentages_in_range',
            ),
        ]
        ordering = ['minimum_percentage', 'maximum_percentage', 'grade']

    def clean(self):
        super().clean()
        errors = {}
        if self.grade is not None:
            self.grade = self.grade.strip().upper()
            if not self.grade:
                errors['grade'] = 'Grade label cannot be blank.'

        for field_name in ('minimum_percentage', 'maximum_percentage'):
            value = getattr(self, field_name)
            if value is not None and not Decimal('0') <= value <= Decimal('100'):
                errors[field_name] = 'Percentage must be between 0 and 100.'
        if (
            self.minimum_percentage is not None
            and self.maximum_percentage is not None
            and self.minimum_percentage > self.maximum_percentage
        ):
            errors['maximum_percentage'] = 'Maximum percentage must be at least the minimum percentage.'

        if self.grading_scheme_id and self.grade:
            duplicate_label = type(self).objects.filter(
                grading_scheme_id=self.grading_scheme_id,
                grade=self.grade,
            )
            if self.pk is not None:
                duplicate_label = duplicate_label.exclude(pk=self.pk)
            if duplicate_label.exists():
                errors['grade'] = 'This grade label already exists in the grading scheme.'

        if self.grading_scheme_id and self.minimum_percentage is not None and self.maximum_percentage is not None:
            if self.active_status:
                bands = type(self).objects.filter(
                    grading_scheme_id=self.grading_scheme_id,
                    active_status=True,
                )
                if self.pk is not None:
                    bands = bands.exclude(pk=self.pk)
                for other in bands:
                    positive_range_overlap = (
                        self.minimum_percentage < self.maximum_percentage
                        and other.minimum_percentage < other.maximum_percentage
                        and self.minimum_percentage < other.maximum_percentage
                        and other.minimum_percentage < self.maximum_percentage
                    )
                    both_include_100 = (
                        self.maximum_percentage == 100
                        and other.maximum_percentage == 100
                    )
                    if positive_range_overlap or both_include_100:
                        errors['minimum_percentage'] = 'Active grade bands cannot overlap.'
                        break

            previous = type(self).objects.filter(pk=self.pk).values(
                'grading_scheme_id', 'grade', 'minimum_percentage',
                'maximum_percentage', 'remark', 'active_status',
            ).first() if self.pk is not None else None
            affected_scheme_ids = {self.grading_scheme_id}
            if previous:
                affected_scheme_ids.add(previous['grading_scheme_id'])
            if GradingScheme.objects.filter(
                pk__in=affected_scheme_ids,
                examinations__status=Examination.StatusChoices.PUBLISHED,
            ).exists():
                changed = previous is None or any((
                    previous['grading_scheme_id'] != self.grading_scheme_id,
                    previous['grade'] != self.grade,
                    previous['minimum_percentage'] != self.minimum_percentage,
                    previous['maximum_percentage'] != self.maximum_percentage,
                    previous['remark'] != self.remark,
                    previous['active_status'] != self.active_status,
                ))
                if changed:
                    errors['grading_scheme'] = 'Grade bands used by a published examination are immutable.'

        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.full_clean(validate_unique=False, validate_constraints=False)
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if self.grading_scheme.examinations.filter(
            status=Examination.StatusChoices.PUBLISHED,
        ).exists():
            raise ValidationError('Grade bands used by a published examination cannot be deleted.')
        return super().delete(*args, **kwargs)

    def __str__(self):
        return f'{self.grade}: {self.minimum_percentage}-{self.maximum_percentage}%'


class StudentMark(BaseClass):
    schedule = models.ForeignKey(
        ExaminationSchedule,
        on_delete=models.PROTECT,
        related_name='student_marks',
    )
    student = models.ForeignKey(
        Student,
        on_delete=models.PROTECT,
        related_name='examination_marks',
    )
    enrollment = models.ForeignKey(
        Enrollment,
        on_delete=models.PROTECT,
        related_name='examination_marks',
    )
    marks_obtained = models.DecimalField(max_digits=7, decimal_places=2)
    is_absent = models.BooleanField(default=False)
    entered_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name='entered_student_marks',
        blank=True,
        null=True,
    )
    entered_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['schedule', 'student'],
                name='unique_student_mark_per_schedule',
            ),
            models.CheckConstraint(
                condition=models.Q(marks_obtained__gte=0),
                name='student_mark_nonnegative',
            ),
            models.CheckConstraint(
                condition=~models.Q(is_absent=True) | models.Q(marks_obtained=0),
                name='absent_student_mark_is_zero',
            ),
        ]
        ordering = ['schedule_id', 'student_id']

    def clean(self):
        super().clean()
        self.validate_mark_values(require_active_enrollment=self._state.adding)
        errors = {}
        schedule = self.schedule if self.schedule_id else None
        examination = schedule.examination if schedule else None
        if examination and examination.status == Examination.StatusChoices.PUBLISHED:
            errors['schedule'] = 'Marks for a published examination cannot be changed through ordinary saves.'

        if self.pk is not None:
            previous = type(self).objects.filter(pk=self.pk).values(
                'schedule_id', 'student_id', 'enrollment_id', 'marks_obtained',
                'is_absent', 'entered_by_id', 'active_status',
            ).first()
            if previous:
                immutable_relation_changes = any((
                    previous['schedule_id'] != self.schedule_id,
                    previous['student_id'] != self.student_id,
                    previous['enrollment_id'] != self.enrollment_id,
                ))
                if immutable_relation_changes:
                    errors['enrollment'] = 'A recorded mark cannot be reassigned to another student, enrollment or schedule.'
                if (
                    examination
                    and examination.status != Examination.StatusChoices.PUBLISHED
                    and any((
                        previous['marks_obtained'] != self.marks_obtained,
                        previous['is_absent'] != self.is_absent,
                        previous['entered_by_id'] != self.entered_by_id,
                        previous['active_status'] != self.active_status,
                    ))
                ):
                    errors['marks_obtained'] = (
                        'Recorded mark values and entry metadata cannot be changed through ordinary saves.'
                    )
                if examination and examination.status == Examination.StatusChoices.PUBLISHED:
                    mark_changes = any((
                        previous['marks_obtained'] != self.marks_obtained,
                        previous['is_absent'] != self.is_absent,
                        previous['entered_by_id'] != self.entered_by_id,
                        previous['active_status'] != self.active_status,
                    ))
                    if mark_changes:
                        errors['marks_obtained'] = 'Published examination marks cannot be changed through ordinary saves.'

        if errors:
            raise ValidationError(errors)

    def validate_mark_values(self, require_active_enrollment=False, allow_published=False):
        """Validate mark relationships and values without changing persistence state.

        Correction services use this for published marks; ordinary save() still
        enforces the separate published-mark immutability guard in clean().
        """
        errors = {}
        schedule = self.schedule if self.schedule_id else None
        student = self.student if self.student_id else None
        enrollment = self.enrollment if self.enrollment_id else None
        examination = schedule.examination if schedule else None

        if schedule and student and examination.school_id != student.school_id:
            errors['student'] = 'Student must belong to the examination school.'
        if schedule and examination:
            if schedule.class_section.classroom.school_id != examination.school_id:
                errors['schedule'] = 'Scheduled section must belong to the examination school.'
            if schedule.subject.school_id != examination.school_id:
                errors['schedule'] = 'Scheduled subject must belong to the examination school.'
            if schedule.marks_teacher.school_id != examination.school_id:
                errors['schedule'] = 'Assigned marks teacher must belong to the examination school.'
        if enrollment and student:
            if enrollment.student_id != student.pk:
                errors['enrollment'] = 'Enrollment must belong to the selected student.'
            if enrollment.student.school_id != student.school_id:
                errors['enrollment'] = 'Enrollment and student must belong to the same school.'
        if schedule and enrollment:
            if enrollment.student.school_id != examination.school_id:
                errors['enrollment'] = 'Enrollment must belong to the examination school.'
            if enrollment.academic_year_id != examination.academic_year_id:
                errors['enrollment'] = 'Enrollment academic year must match the examination.'
            if enrollment.classroom_id != schedule.class_section.classroom_id:
                errors['enrollment'] = 'Enrollment classroom must match the scheduled section.'
            if enrollment.class_section_id != schedule.class_section_id:
                errors['enrollment'] = 'Enrollment section must match the scheduled section.'

        if self.marks_obtained is not None:
            if self.marks_obtained < 0:
                errors['marks_obtained'] = 'Marks cannot be negative.'
            if schedule and self.marks_obtained > schedule.maximum_marks:
                errors['marks_obtained'] = 'Marks cannot exceed the schedule maximum.'
            if self.is_absent and self.marks_obtained != 0:
                errors['marks_obtained'] = 'Absent students must have zero marks.'

        if schedule and examination:
            if not schedule.active_status:
                errors['schedule'] = 'Marks require an active examination schedule.'
            if not examination.active_status:
                errors['schedule'] = 'Marks require an active examination.'
            if examination.status == Examination.StatusChoices.PUBLISHED and not allow_published:
                errors['schedule'] = 'Marks for a published examination cannot be changed through ordinary saves.'

        if require_active_enrollment:
            if student and not student.active_status:
                errors['student'] = 'Only active students can receive new marks.'
            if enrollment:
                if not enrollment.active_status or enrollment.status != Enrollment.StatusChoices.ACTIVE:
                    errors['enrollment'] = 'New marks require an active enrollment.'
                if not enrollment.academic_year.active_status:
                    errors['enrollment'] = 'Enrollment academic year must be active for new marks.'
                if not enrollment.classroom.active_status or not enrollment.class_section.active_status:
                    errors['enrollment'] = 'Enrollment classroom and section must be active for new marks.'
            if schedule:
                if not schedule.class_section.active_status or not schedule.class_section.classroom.active_status:
                    errors['schedule'] = 'Schedule section and classroom must be active for new marks.'
                if not schedule.subject.active_status:
                    errors['schedule'] = 'Schedule subject must be active for new marks.'
                if not schedule.marks_teacher.is_active:
                    errors['schedule'] = 'Assigned marks teacher must be active for new marks.'

        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        with transaction.atomic():
            school_id = ExaminationSchedule.objects.filter(
                pk=self.schedule_id,
            ).values_list('examination__school_id', flat=True).first()
            if school_id is not None:
                _lock_school_for_scheduling(school_id)
            self._state.fields_cache.pop('schedule', None)
            self._state.fields_cache.pop('student', None)
            self._state.fields_cache.pop('enrollment', None)
            self.full_clean(validate_unique=False, validate_constraints=False)
            return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        with transaction.atomic():
            school_id = ExaminationSchedule.objects.filter(
                pk=self.schedule_id,
            ).values_list('examination__school_id', flat=True).first()
            if school_id is not None:
                _lock_school_for_scheduling(school_id)
            self._state.fields_cache.pop('schedule', None)
            if self.pk is not None and self.schedule.examination.status == Examination.StatusChoices.PUBLISHED:
                raise ValidationError('Marks for a published examination cannot be deleted.')
            return super().delete(*args, **kwargs)

    def __str__(self):
        return f'{self.student} - {self.schedule.subject} - {self.marks_obtained}'


class MarkAudit(models.Model):
    mark = models.ForeignKey(
        StudentMark,
        on_delete=models.PROTECT,
        related_name='audit_entries',
    )
    old_marks = models.DecimalField(max_digits=7, decimal_places=2, blank=True, null=True)
    new_marks = models.DecimalField(max_digits=7, decimal_places=2)
    old_is_absent = models.BooleanField(blank=True, null=True)
    new_is_absent = models.BooleanField(default=False)
    changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name='student_mark_audit_entries',
        blank=True,
        null=True,
    )
    reason = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at', 'pk']

    def clean(self):
        super().clean()
        errors = {}
        self.reason = self.reason.strip() if self.reason else ''
        if not self.reason:
            errors['reason'] = 'A non-empty correction reason is required.'
        if self.mark_id:
            maximum = self.mark.schedule.maximum_marks
            if self.new_marks is not None and not Decimal('0') <= self.new_marks <= maximum:
                errors['new_marks'] = 'New marks must be between zero and the schedule maximum.'
            if self.new_is_absent and self.new_marks != 0:
                errors['new_marks'] = 'An absent student must have zero new marks.'
            if self.old_marks is not None and not Decimal('0') <= self.old_marks <= maximum:
                errors['old_marks'] = 'Old marks must be between zero and the schedule maximum.'
            if self.old_is_absent and self.old_marks != 0:
                errors['old_marks'] = 'An absent student must have zero old marks.'
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise ValidationError('Mark audit records are append-only and cannot be updated.')
        self.full_clean(validate_unique=False, validate_constraints=False)
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if self.pk is not None:
            raise ValidationError('Mark audit records are append-only and cannot be deleted.')
        return super().delete(*args, **kwargs)

    def __str__(self):
        return f'Mark audit {self.pk or "(new)"} for {self.mark}'


class ExamResult(models.Model):
    class OutcomeChoices(models.TextChoices):
        PASS = 'pass', 'Pass'
        FAIL = 'fail', 'Fail'

    examination = models.ForeignKey(
        Examination,
        on_delete=models.PROTECT,
        related_name='results',
    )
    student = models.ForeignKey(
        Student,
        on_delete=models.PROTECT,
        related_name='examination_results',
    )
    enrollment = models.ForeignKey(
        Enrollment,
        on_delete=models.PROTECT,
        related_name='examination_results',
    )
    total_marks = models.DecimalField(max_digits=10, decimal_places=2)
    maximum_marks = models.DecimalField(max_digits=10, decimal_places=2)
    percentage = models.DecimalField(max_digits=5, decimal_places=2)
    grade = models.CharField(max_length=20)
    outcome = models.CharField(max_length=10, choices=OutcomeChoices.choices)
    calculated_at = models.DateTimeField()
    published_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['examination', 'student'],
                name='unique_exam_result_per_student',
            ),
            models.CheckConstraint(
                condition=models.Q(maximum_marks__gt=0),
                name='exam_result_maximum_marks_positive',
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(total_marks__gte=0)
                    & models.Q(total_marks__lte=models.F('maximum_marks'))
                ),
                name='exam_result_total_in_range',
            ),
            models.CheckConstraint(
                condition=models.Q(percentage__gte=0) & models.Q(percentage__lte=100),
                name='exam_result_percentage_in_range',
            ),
        ]
        ordering = ['examination_id', 'student_id']

    def clean(self):
        super().clean()
        errors = {}
        if self.examination_id and self.student_id:
            if self.examination.school_id != self.student.school_id:
                errors['student'] = 'Student must belong to the examination school.'
        if self.enrollment_id and self.student_id:
            if self.enrollment.student_id != self.student_id:
                errors['enrollment'] = 'Enrollment must belong to the result student.'
            if self.enrollment.student.school_id != self.student.school_id:
                errors['enrollment'] = 'Enrollment must belong to the examination school.'
        if self.examination_id and self.enrollment_id:
            if self.enrollment.academic_year_id != self.examination.academic_year_id:
                errors['enrollment'] = 'Enrollment academic year must match the examination.'
            if not ExaminationSchedule.objects.filter(
                examination_id=self.examination_id,
                class_section_id=self.enrollment.class_section_id,
                active_status=True,
            ).exists():
                errors['enrollment'] = 'Enrollment must preserve an eligible scheduled placement.'

        if self.maximum_marks is not None and self.maximum_marks <= 0:
            errors['maximum_marks'] = 'Maximum marks must be positive.'
        if self.total_marks is not None and self.total_marks < 0:
            errors['total_marks'] = 'Total marks cannot be negative.'
        if (
            self.total_marks is not None
            and self.maximum_marks is not None
            and self.total_marks > self.maximum_marks
        ):
            errors['total_marks'] = 'Total marks cannot exceed maximum marks.'
        if self.percentage is not None and not Decimal('0') <= self.percentage <= Decimal('100'):
            errors['percentage'] = 'Percentage must be between 0 and 100.'
        if (
            self.total_marks is not None
            and self.maximum_marks is not None
            and self.maximum_marks > 0
            and self.percentage is not None
        ):
            expected_percentage = (
                self.total_marks * Decimal('100') / self.maximum_marks
            ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            if self.percentage != expected_percentage:
                errors['percentage'] = 'Percentage does not match the stored marks and maximum.'

        if self.examination_id and self.examination.grading_scheme_id and self.percentage is not None:
            try:
                expected_grade = self.examination.grading_scheme.get_band_for_percentage(
                    self.percentage,
                ).grade
                if self.grade != expected_grade:
                    errors['grade'] = 'Grade does not match the examination grading scheme.'
            except ValidationError as exc:
                errors['grade'] = exc.messages
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if self.pk is not None:
            previous = type(self).objects.filter(pk=self.pk).values().first()
            if previous:
                changed = any(
                    previous[field.attname] != getattr(self, field.attname)
                    for field in self._meta.concrete_fields
                    if field.name != 'id'
                )
                if changed:
                    raise ValidationError('Published result snapshots cannot be modified.')
        self.full_clean(validate_unique=False, validate_constraints=False)
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('Published result snapshots cannot be deleted.')

    def __str__(self):
        return f'{self.examination.name} - {self.student} ({self.grade}, {self.percentage}%)'

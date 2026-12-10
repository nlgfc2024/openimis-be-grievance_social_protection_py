from django.apps import apps
from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.db import models
from graphql import ResolveInfo

from core import models as core_models
from core.models import HistoryBusinessModel, User, HistoryModel
from .access_control import GrievanceAccessControl
from .apps import TicketConfig


def check_if_user_or_individual(generic_field):
    individual = apps.get_model('individual', 'Individual')
    beneficiary = apps.get_model('social_protection', 'Beneficiary')
    if not isinstance(generic_field, (User, individual, beneficiary)):
        raise ValueError('Reporter must be either a User or a Beneficiary or an Individual.')


class Ticket(HistoryBusinessModel):
    class OwnershipType(models.TextChoices):
        PROGRAMME = 'PROGRAMME', 'Programme-specific'
        GENERAL = 'GENERAL', 'General'
        UNKNOWN = 'UNKNOWN', 'Unknown historical ownership'

    class TicketStatus(models.TextChoices):
        # TMP FOR NOW
        RECEIVED = 'RECEIVED', 'Received'
        OPEN = 'OPEN', 'Open'
        IN_PROGRESS = 'IN_PROGRESS', 'In Progress'
        REFERRED = 'REFERRED', 'Referred'
        RESOLVED = 'RESOLVED', 'Resolved'
        CLOSED = 'CLOSED', 'Closed'

    key = models.TextField(null=True, blank=True)
    title = models.CharField(max_length=255, blank=True, null=True)
    description = models.TextField(max_length=255, blank=True, null=True)
    code = models.CharField(max_length=16, unique=True, blank=True, null=True)

    reporter_type = models.ForeignKey(ContentType, on_delete=models.DO_NOTHING, null=True, blank=True)
    reporter_id = models.CharField(max_length=255, null=True, blank=True)
    reporter = GenericForeignKey('reporter_type', 'reporter_id')

    attending_staff = models.ForeignKey(User, models.DO_NOTHING, blank=True, null=True)
    date_of_incident = models.DateField(blank=True, null=True)
    status = models.CharField(
        max_length=20, blank=False, null=False, choices=TicketStatus.choices, default=TicketStatus.RECEIVED
    )
    priority = models.CharField(max_length=20, blank=True, null=True)
    due_date = models.DateField(blank=True, null=True)

    category = models.CharField(max_length=255, blank=True, null=True)
    flags = models.CharField(max_length=255, blank=True, null=True)
    channel = models.CharField(max_length=255, blank=True, null=True)
    resolution = models.CharField(max_length=255, blank=True, null=True)

    wage_amount = models.DecimalField(max_digits=18, decimal_places=2, blank=True, null=True)
    benefit_plan = models.ForeignKey(
        'social_protection.BenefitPlan',
        models.DO_NOTHING,
        blank=True,
        null=True,
        db_index=True,
        related_name='grievance_tickets',
    )
    ownership_type = models.CharField(
        max_length=16,
        choices=OwnershipType.choices,
        default=OwnershipType.UNKNOWN,
        db_index=True,
    )

    def clean(self):
        super().clean()
        if self.reporter:
            check_if_user_or_individual(self.reporter)

    def __str__(self):
        return f"{self.title}"

    def save(self, *args, **kwargs):
        # Set default category if empty
        if not self.category:
            self.category = TicketConfig.default_grievance_type
        super().save(*args, **kwargs)

    @classmethod
    def filter_queryset(cls, queryset=None):
        if queryset is None:
            queryset = cls.objects.all()
        queryset = queryset.filter(is_deleted=False, date_valid_to__isnull=True)
        return queryset

    @classmethod
    def get_queryset(cls, queryset, user):
        queryset = cls.filter_queryset(queryset)
        return cls.scope_queryset(queryset, user)

    @classmethod
    def scope_queryset(cls, queryset, user):
        """Apply every user scope without changing record validity.

        History resolvers use this method so old versions remain queryable but
        cannot bypass Benefit Plan, category, flag, or geographical access.
        """
        from .benefit_plan_access import filter_tickets_by_benefit_plan_access

        if isinstance(user, ResolveInfo):
            user = user.context.user
        # Benefit Plan scope is a separate security boundary. It must remain
        # effective even when legacy ROW_SECURITY filtering is disabled.
        queryset = filter_tickets_by_benefit_plan_access(queryset, user)
        if settings.ROW_SECURITY and user.is_anonymous:
            return queryset.filter(id=None)
        if settings.ROW_SECURITY:
            # Apply category and flag permission filtering
            queryset = GrievanceAccessControl.filter_ticket_queryset(queryset, user)
            # AND view-scope restriction on top.
            queryset = GrievanceAccessControl.apply_view_scope(queryset, user)
        return queryset

    class Meta:
        constraints = [
            models.CheckConstraint(
                check=(
                    models.Q(
                        ownership_type='PROGRAMME',
                        benefit_plan__isnull=False,
                    )
                    | models.Q(
                        ownership_type__in=('GENERAL', 'UNKNOWN'),
                        benefit_plan__isnull=True,
                    )
                ),
                name='grievance_ticket_valid_ownership',
            ),
        ]


class TicketMutation(core_models.UUIDModel, core_models.ObjectMutation):
    ticket = models.ForeignKey(Ticket, models.DO_NOTHING,
                               related_name='mutations')
    mutation = models.ForeignKey(
        core_models.MutationLog, models.DO_NOTHING, related_name='tickets')

    class Meta:
        managed = True
        db_table = "ticket_TicketMutation"


class Comment(HistoryModel):
    ticket = models.ForeignKey(Ticket, on_delete=models.DO_NOTHING, null=False, blank=False)
    commenter_type = models.ForeignKey(ContentType, on_delete=models.DO_NOTHING, null=True, blank=True)
    commenter_id = models.CharField(max_length=255, null=True, blank=True)
    commenter = GenericForeignKey('commenter_type', 'commenter_id')
    comment = models.TextField(blank=False, null=False)
    is_resolution = models.BooleanField(blank=False, null=False, default=False)

    def clean(self):
        super().clean()
        if self.commenter:
            check_if_user_or_individual(self.commenter)

        if self.is_resolution:
            existing_resolved_comments = Comment.objects.filter(ticket=self.ticket, is_resolution=True)

            if self.id:
                existing_resolved_comments = existing_resolved_comments.exclude(id=self.id)

            if existing_resolved_comments.exists():
                raise ValueError("Another comment for this ticket is already marked as resolved.")

    @classmethod
    def filter_queryset(cls, queryset=None):
        if queryset is None:
            queryset = cls.objects.all()
        queryset = queryset.filter(is_deleted=False)
        return queryset

    @classmethod
    def get_queryset(cls, queryset, user):
        queryset = cls.filter_queryset(queryset)
        # GraphQL calls with an info object while Rest calls with the user itself
        if isinstance(user, ResolveInfo):
            user = user.context.user
        if settings.ROW_SECURITY and user.is_anonymous:
            return queryset.filter(id=None)
        if settings.ROW_SECURITY:
            # Preserve the legacy parent-ticket category/flag restriction.
            allowed_tickets = Ticket.filter_queryset()
            allowed_tickets = GrievanceAccessControl.filter_ticket_queryset(
                allowed_tickets,
                user,
            )
            queryset = queryset.filter(
                ticket_id__in=allowed_tickets.values_list('id', flat=True),
            )

        from .benefit_plan_access import (
            access_control_enabled,
            filter_tickets_by_benefit_plan_access,
        )
        if access_control_enabled():
            allowed_tickets = filter_tickets_by_benefit_plan_access(
                Ticket.filter_queryset(),
                user,
            )
            queryset = queryset.filter(
                ticket_id__in=allowed_tickets.values_list('id', flat=True),
            )
        return queryset


# LEFT IF NEEDED IN THE FUTURE

# class TicketAttachment(core_models.UUIDModel, core_models.UUIDVersionedModel, ):
#     uuid = models.CharField(db_column='AttachmentUUID', max_length=36, default=uuid.uuid4, unique=True)
#     ticket = models.ForeignKey(
#         Ticket, models.DO_NOTHING, related_name='attachment', db_column='TicketId', blank=True, null=True)
#     filename = models.TextField(max_length=1000, blank=True, null=True)
#     mime_type = models.TextField(max_length=255, blank=True, null=True)
#     url = models.TextField(max_length=1000, blank=True, null=True)
#     document = models.TextField(blank=True, null=True)
#     date = fields.DateField(blank=True, default=py_datetime.now)
#
#     def __str__(self):
#         return f"{self.filename}"
#
#     def full_file_path(self):
#         if not TicketConfig.tickets_attachments_root_path or not self.filename:
#             return None
#         return os.path.join(TicketConfig.tickets_attachments_root_path, self.filename)
#
#     class Meta:
#         managed = True
#         db_table = 'tblTicketAttachment'
#
#     @classmethod
#     def filter_queryset(cls, queryset=None):
#         if queryset is None:
#             queryset = cls.objects.all()
#         queryset = queryset.filter(*core.filter_validity())
#         return queryset
#
#     @classmethod
#     def get_queryset(cls, queryset, user):
#         queryset = cls.filter_queryset(queryset)
#         if isinstance(user, ResolveInfo):
#             user = user.context.user
#         if settings.ROW_SECURITY and user.is_anonymous:
#             return queryset.filter(id=None)
#         if settings.ROW_SECURITY:
#             pass
#         return queryset


# LEFT IF NEEDED IN THE FUTURE

# class AttachmentMutation(core_models.UUIDModel, core_models.ObjectMutation):
#     ticket = models.ForeignKey(TicketAttachment, models.DO_NOTHING,
#                                related_name='mutations')
#     mutation = models.ForeignKey(
#         core_models.MutationLog, models.DO_NOTHING, related_name='attachment')
#
#     class Meta:
#         managed = True
#         db_table = "ticket_AttachmentMutation"

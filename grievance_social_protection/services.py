import logging
import random
from datetime import date, timedelta

from django.apps import apps
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError, PermissionDenied, ObjectDoesNotExist
from django.core.mail import send_mail, BadHeaderError
from django.db import transaction
from django.template import loader

from core.code_generation import generate_unique_year_code
from core.services import BaseService
from core.signals import register_service_signal
from core.services.utils import check_authentication as check_authentication, output_exception, \
    model_representation, output_result_success
from grievance_social_protection.models import Ticket, Comment
from grievance_social_protection.validations import (
    TicketValidation,
    CommentValidation,
    validate_resolution,
    validate_wage_amount,
    validate_status_transition,
    validate_partial_wages_workflow,
    is_terminal_status,
    parse_resolution_time
)
from grievance_social_protection.access_control import GrievanceAccessControl
from grievance_social_protection.apps import TicketConfig
from grievance_social_protection.benefit_plan_access import (
    access_control_enabled,
    resolve_grievance_ownership,
    validate_ticket_benefit_plan_access,
)
from tasks_management.apps import TasksManagementConfig
from tasks_management.models import Task
from tasks_management.services import TaskService, _get_std_task_data_payload

logger = logging.getLogger(__name__)

# Reporter jsonExt keys (Individual `individual_schema`) denormalised onto
# ticket.json_ext at create, so the Ticket Custom Filter Wizard can
# filter on them without traversing the reporter's GenericForeignKey.
DENORMALIZED_REPORTER_JSON_EXT_FIELDS = (
    'form_number',
    'national_id',
    'location_code',
    'location_name',
    'traditional_authority_name',
    'group_village_head_name',
    'traditional_authority_code',
    'group_village_head_code',
)

# Safety cap on hierarchy walk depth, guarding against a parent cycle in
# location data. Today's 4 levels (R/D/W/V) need at most 3 hops (V->W->D->R);
# one hop of margin covers a future 5th level without needing this touched.
MAX_LOCATION_ANCESTOR_DEPTH = 4


def _resolve_district_ancestor(location_code):
    """
    Walk the location hierarchy up from `location_code` to the District (type R)
    ancestor — in Malawi data type R is the District, not a Region. Returns
    (code, name), or (None, None) if the location isn't found or has no type-R
    ancestor.
    """
    if not location_code:
        return None, None

    location_model = apps.get_model('location', 'Location')
    location = location_model.objects.select_related(
        'parent', 'parent__parent', 'parent__parent__parent'
    ).filter(code=location_code).first()

    depth = 0
    while location and location.type != 'R' and depth < MAX_LOCATION_ANCESTOR_DEPTH:
        location = location.parent
        depth += 1

    if location and location.type == 'R':
        return location.code, location.name
    return None, None


def _resolve_micro_catchment(gvh_code, ta_code):
    """
    Resolve the micro-catchment name from the reporter's Group Village
    Head code, falling back to their Traditional Authority
    code, via the location.MicroCatchmentGVH /
    MicroCatchmentTA link tables. Returns None if no code is given or no
    mapping exists.
    """
    if gvh_code:
        micro_catchment_gvh_model = apps.get_model('location', 'MicroCatchmentGVH')
        link = micro_catchment_gvh_model.objects.filter(
            *micro_catchment_gvh_model.filter_validity(), location__code=gvh_code
        ).select_related('micro_catchment').first()
        if link:
            return link.micro_catchment.name

    if ta_code:
        micro_catchment_ta_model = apps.get_model('location', 'MicroCatchmentTA')
        link = micro_catchment_ta_model.objects.filter(
            *micro_catchment_ta_model.filter_validity(), location__code=ta_code
        ).select_related('micro_catchment').first()
        if link:
            return link.micro_catchment.name

    return None


def _count_enrollment_days_worked(enrollment):
    """Worked-day count (percent_complete > 0) for one project enrolment."""
    return enrollment.time_entries.filter(is_deleted=False, percent_complete__gt=0).count()


def _resolve_reporter_enrolment(reporter_type, reporter_id, *, project_id=None, group_beneficiary_id=None):
    """
    Legacy feature-disabled reporter enrolment derivation. Honour the intake
    selection when it is passed:

      * ``project_id`` / ``group_beneficiary_id`` pin the exact enrolment, and
        the reporter must actually belong to it (the individual behind the
        Beneficiary, or a non-deleted member of the household) — a mismatch
        yields ``(None, None)`` so no unrelated project / hotspot / days-worked
        is derived;
      * without them, fall back to the reporter's first non-deleted enrolment,
        then to a bare Beneficiary / GroupBeneficiary for the plan name only.

    Deleted beneficiary, group-beneficiary, membership and enrolment rows are
    excluded throughout.

    Returns ``(holder, enrollment)``:
      holder      social_protection.Beneficiary | GroupBeneficiary | None
      enrollment  project_social_protection.*ProjectEnrollment | None
    """
    model_object = reporter_type.get_object_for_this_type(pk=reporter_id)
    if not model_object:
        return None, None

    ben_enrolment_model = apps.get_model('project_social_protection', 'BeneficiaryProjectEnrollment')
    grp_enrolment_model = apps.get_model('project_social_protection', 'GroupBeneficiaryProjectEnrollment')
    beneficiary_model = apps.get_model('social_protection', 'Beneficiary')
    group_beneficiary_model = apps.get_model('social_protection', 'GroupBeneficiary')
    pinned = bool(project_id or group_beneficiary_id)

    if reporter_type.name == 'beneficiary':
        beneficiary = model_object
        qs = ben_enrolment_model.objects.filter(
            beneficiary_id=beneficiary.id, is_deleted=False,
        ).select_related('project', 'project__hotspot')
        if project_id:
            qs = qs.filter(project_id=project_id)
        enrollment = qs.first()
        if enrollment or not pinned:
            return beneficiary, enrollment
        return None, None

    if reporter_type.name != 'individual':
        return None, None

    individual = model_object

    # 1. individual Beneficiary -> project enrolment (INDIVIDUAL benefit plans)
    ben_qs = ben_enrolment_model.objects.filter(
        is_deleted=False,
        beneficiary__is_deleted=False,
        beneficiary__individual_id=individual.id,
    ).select_related('beneficiary__benefit_plan', 'project', 'project__hotspot')
    if project_id:
        ben_qs = ben_qs.filter(project_id=project_id)
    enrollment = ben_qs.first()
    if enrollment:
        return enrollment.beneficiary, enrollment

    # 2. household GroupBeneficiary -> project enrolment (GROUP / PWP plans)
    grp_qs = grp_enrolment_model.objects.filter(
        is_deleted=False,
        group_beneficiary__is_deleted=False,
        group_beneficiary__group__groupindividuals__individual_id=individual.id,
        group_beneficiary__group__groupindividuals__is_deleted=False,
    ).select_related('group_beneficiary__benefit_plan', 'project', 'project__hotspot').distinct()
    if group_beneficiary_id:
        grp_qs = grp_qs.filter(group_beneficiary_id=group_beneficiary_id)
    if project_id:
        grp_qs = grp_qs.filter(project_id=project_id)
    enrollment = grp_qs.first()
    if enrollment:
        return enrollment.group_beneficiary, enrollment

    if pinned:
        # a project/household was selected but the reporter isn't enrolled in it
        return None, None

    # 3. no enrolment anywhere — a bare Beneficiary / GroupBeneficiary is still
    #    enough for the benefit-plan name
    beneficiary = beneficiary_model.objects.filter(
        individual_id=individual.id, is_deleted=False,
    ).select_related('benefit_plan').first()
    if beneficiary:
        return beneficiary, None

    group_ids = individual.groupindividuals.filter(is_deleted=False).values_list('group_id', flat=True)
    group_beneficiary = group_beneficiary_model.objects.filter(
        group_id__in=group_ids, is_deleted=False,
    ).select_related('benefit_plan').first()
    return group_beneficiary, None


class AssignmentService:
    """
    Auto-assignment: picks an attending-staff user for a newly
    created ticket from its category's `default_attending_staff_role_ids`
    config (a role-id list, or a `{role_ids, strategy, scope}` dict).
    No config, no role holder, or (when scope=district) no holder in the
    ticket's district leaves the ticket unassigned — logged, not an error.
    """

    STRATEGY_RANDOM = 'random'
    STRATEGY_ROUND_ROBIN = 'round_robin'
    STRATEGY_LEAST_LOADED = 'least_loaded'

    _TERMINAL_STATUSES = {Ticket.TicketStatus.RESOLVED, Ticket.TicketStatus.CLOSED}

    @classmethod
    def get_assignee(cls, category, district_code=None):
        config = (TicketConfig.default_attending_staff_role_ids or {}).get(category)
        if not config:
            return None

        role_ids, strategy, scope = cls._parse_config(config)
        if not role_ids:
            return None

        candidates = cls._eligible_users(role_ids, scope, district_code)
        if not candidates:
            logger.info(
                "No eligible attending-staff user for category '%s' (role_ids=%s, "
                "scope=%s, district_code=%s); leaving ticket unassigned.",
                category, role_ids, scope, district_code,
            )
            return None

        return cls._pick(candidates, strategy, category)

    @staticmethod
    def _parse_config(config):
        if isinstance(config, dict):
            return (
                list(config.get('role_ids') or []),
                config.get('strategy') or AssignmentService.STRATEGY_RANDOM,
                config.get('scope'),
            )
        # Legacy plain role-id list — no strategy/scope.
        return list(config or []), AssignmentService.STRATEGY_RANDOM, None

    @staticmethod
    def _eligible_users(role_ids, scope, district_code):
        user_role_model = apps.get_model('core', 'UserRole')
        user_model = apps.get_model('core', 'User')

        interactive_user_ids = user_role_model.objects.filter(
            role_id__in=role_ids, *user_role_model.filter_validity()
        ).values_list('user_id', flat=True).distinct()

        if scope == 'district' and district_code:
            user_district_model = apps.get_model('location', 'UserDistrict')
            interactive_user_ids = user_district_model.objects.filter(
                user_id__in=interactive_user_ids,
                location__code=district_code,
                *user_district_model.filter_validity(),
            ).values_list('user_id', flat=True).distinct()

        return list(
            user_model.objects.filter(i_user_id__in=interactive_user_ids, i_user__isnull=False).distinct()
        )

    @classmethod
    def _pick(cls, candidates, strategy, category):
        if strategy == cls.STRATEGY_LEAST_LOADED:
            open_statuses = [s for s in Ticket.TicketStatus.values if s not in cls._TERMINAL_STATUSES]
            return min(
                candidates,
                key=lambda u: Ticket.objects.filter(attending_staff=u, status__in=open_statuses).count(),
            )
        if strategy == cls.STRATEGY_ROUND_ROBIN:
            # Stateless rotation: order candidates deterministically and cycle
            # through them based on how many tickets already exist in this
            # category, rather than persisting a separate counter.
            ordered = sorted(candidates, key=lambda u: u.id)
            total_in_category = Ticket.objects.filter(category=category).count()
            return ordered[total_in_category % len(ordered)]
        return random.choice(candidates)  # 'random' (default)


# plain-text template, mirroring core's password_reset.txt convention.
ASSIGNMENT_NOTIFICATION_TEMPLATE = 'ticket_assignment_notification.txt'
ASSIGNMENT_NOTIFICATION_SUBJECT = "[OpenIMIS] New case assigned: %s"


def _resolve_user_email(user):
    """Return an email address for a core User (interactive or technical), or None."""
    if not user:
        return None
    i_user = getattr(user, 'i_user', None)
    if i_user and getattr(i_user, 'email', None):
        return i_user.email
    t_user = getattr(user, 't_user', None)
    if t_user and getattr(t_user, 'email', None):
        return t_user.email
    return None


def _send_assignment_email(ticket, include_due_date=True):
    """Email the ticket's attending_staff that they've been assigned a case."""
    email = _resolve_user_email(ticket.attending_staff)
    if not email:
        logger.info(
            "Assignee '%s' has no email address; skipping assignment notification for ticket %s.",
            getattr(ticket.attending_staff, 'username', ticket.attending_staff_id), ticket.code,
        )
        return

    context = {'ticket': ticket, 'due_date': ticket.due_date if include_due_date else None}
    try:
        message = loader.render_to_string(ASSIGNMENT_NOTIFICATION_TEMPLATE, context)
        send_mail(
            subject=ASSIGNMENT_NOTIFICATION_SUBJECT % (ticket.code or ticket.title or ticket.uuid),
            message=message,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[email],
            fail_silently=False,
        )
    except BadHeaderError:
        logger.warning("Invalid header while sending assignment notification for ticket %s.", ticket.code)
    except Exception as exc:
        # Notifications are best-effort. This runs after the ticket has already
        # been saved, and the create/update mutation is wrapped in a
        # transaction — so letting an SMTP error (mail server down, timeout,
        # TLS failure, ...) propagate here would roll back the ticket write and
        # surface a 500 for a ticket that actually persisted. Log and move on.
        logger.warning(
            "Failed to send assignment notification for ticket %s: %s", ticket.code, exc,
        )


# Partial-wages maker-checker -> arrears hand-off.
PARTIAL_WAGES_TASK_SOURCE = 'grievance_partial_wages_approval'
PARTIAL_WAGES_TASK_BUSINESS_EVENT = 'grievance_social_protection.partial_wages_approval'
PARTIAL_WAGES_ON_APPROVED_SIGNAL = 'payroll.benefit_consumption.create'
ARREARS_BENEFIT_CONSUMPTION_TYPE = 'ARREARS'


def _resolve_individual_for_benefit_consumption(reporter):
    """Return the Individual behind a ticket's reporter (individual or beneficiary), or None."""
    if reporter is None:
        return None
    individual_model = apps.get_model('individual', 'Individual')
    if isinstance(reporter, individual_model):
        return reporter
    beneficiary_model = apps.get_model('social_protection', 'Beneficiary')
    if isinstance(reporter, beneficiary_model):
        return reporter.individual
    return None


def _create_arrears_benefit_consumption(user, ticket):
    """
    Create the Payments arrears record for an approved partial-wages case.
    Returns the BenefitConsumptionService.create() result, or None if the
    reporter has no resolvable Individual (logged, not raised — the task is
    already approved at this point, so failing loudly here would strand it).
    """
    from payroll.services import BenefitConsumptionService

    individual = _resolve_individual_for_benefit_consumption(ticket.reporter)
    if not individual:
        logger.warning(
            "Cannot create arrears for ticket %s: reporter has no resolvable Individual.",
            ticket.code,
        )
        return None

    return BenefitConsumptionService(user).create({
        'individual': individual,
        'code': f"ARREARS-{ticket.code}",
        'amount': ticket.wage_amount,
        'type': ARREARS_BENEFIT_CONSUMPTION_TYPE,
        'date_due': date.today(),
    })


def handle_partial_wages_task_completion(task, user):
    """
    React to a partial-wages approval task completing, called from
    signals.py's 'task_service.complete_task' receiver. On COMPLETED, fire
    the configured on_approved_signal (creates the arrears record); on
    FAILED (rejected), do nothing, per the acceptance criteria.
    """
    if task.get('business_event') != PARTIAL_WAGES_TASK_BUSINESS_EVENT:
        return
    if task.get('status') != Task.Status.COMPLETED:
        return

    ticket_id = task.get('entity_id')
    if not ticket_id:
        return
    ticket = Ticket.objects.filter(id=ticket_id).first()
    if not ticket or ticket.wage_amount is None:
        return

    workflow = TicketService._get_category_workflow(ticket.category) or {}
    if workflow.get('on_approved_signal') != PARTIAL_WAGES_ON_APPROVED_SIGNAL:
        logger.warning(
            "Partial-wages task completed for ticket %s but on_approved_signal "
            "is not '%s'; no arrears created.", ticket.code, PARTIAL_WAGES_ON_APPROVED_SIGNAL,
        )
        return

    _create_arrears_benefit_consumption(user, ticket)


class TicketService(BaseService):
    OBJECT_TYPE = Ticket

    def __init__(self, user, validation_class=TicketValidation):
        super().__init__(user, validation_class)

    @register_service_signal('ticket_service.create')
    def create(self, obj_data):
        self._get_content_type(obj_data)
        ownership_context = self._resolve_creation_ownership(obj_data)
        self._generate_code(obj_data)
        # Assign default category before access control so permission
        # checks always have a category to validate against.
        if not obj_data.get('category'):
            obj_data['category'] = TicketConfig.default_grievance_type
        self._validate_access_control(obj_data, access_type=GrievanceAccessControl.PERM_CREATE)
        self._apply_category_defaults(obj_data)
        # Re-validate after defaults may have added restricted flags
        self._validate_access_control(obj_data, access_type=GrievanceAccessControl.PERM_CREATE)
        resolution_error = validate_resolution(obj_data)
        if resolution_error:
            raise ValidationError(resolution_error)
        wage_amount_error = validate_wage_amount(obj_data)
        if wage_amount_error:
            raise ValidationError(wage_amount_error)
        self._apply_default_status(obj_data)
        self._apply_due_date(obj_data)
        self._apply_unregistered_reporter(obj_data)
        self._denormalize_reporter_fields(obj_data)
        self._apply_derived_district(obj_data)
        self._apply_derived_micro_catchment(obj_data)
        self._apply_derived_paid(obj_data, ownership_context)
        self._apply_derived_project_fields(obj_data, ownership_context)
        self._apply_auto_assignment(obj_data)
        self._apply_status_transition(obj_data)
        self._apply_partial_wages_workflow(obj_data)
        result = super().create(obj_data)
        self._notify_assignee_if_needed(result, previous_attending_staff_id=None)
        self._create_partial_wages_task_if_needed(result)
        return result

    @register_service_signal('ticket_service.update')
    def update(self, obj_data):
        existing_ticket = self._validate_existing_ticket_access(
            obj_data,
            access_type=GrievanceAccessControl.PERM_UPDATE,
        )
        self._validate_immutable_ownership(existing_ticket, obj_data)
        self._validate_updated_reporter(existing_ticket, obj_data)
        # Reporter enrolment and Benefit Plan context are create-time only.
        for key in self.REPORTER_ENROLMENT_CONTEXT_KEYS:
            obj_data.pop(key, None)
        obj_data.pop('benefit_plan_id', None)
        obj_data.pop('benefit_plan', None)
        obj_data.pop('ownership_type', None)
        self._get_content_type(obj_data)
        self._apply_unregistered_reporter(obj_data)
        self._validate_access_control(obj_data, access_type=GrievanceAccessControl.PERM_UPDATE)
        self._apply_category_defaults(obj_data)
        # Re-validate after defaults may have added restricted flags
        self._validate_access_control(obj_data, access_type=GrievanceAccessControl.PERM_UPDATE)
        resolution_error = validate_resolution(obj_data)
        if resolution_error:
            raise ValidationError(resolution_error)
        wage_amount_error = validate_wage_amount(obj_data)
        if wage_amount_error:
            raise ValidationError(wage_amount_error)
        existing_ticket = self._get_existing_ticket(obj_data)
        previous_attending_staff_id = existing_ticket.attending_staff_id if existing_ticket else None
        self._apply_due_date(obj_data, existing_ticket=existing_ticket)
        self._apply_status_transition(obj_data, existing_ticket=existing_ticket)
        self._apply_partial_wages_workflow(obj_data, existing_ticket=existing_ticket)
        result = super().update(obj_data)
        self._notify_assignee_if_needed(result, previous_attending_staff_id)
        self._create_partial_wages_task_if_needed(result)
        return result

    @register_service_signal('ticket_service.delete')
    def delete(self, obj_data):
        self._validate_existing_ticket_access(obj_data, access_type=GrievanceAccessControl.PERM_DELETE)
        return super().delete(obj_data)

    def _check_access_or_raise(self, category, flags, access_type):
        """Validate ticket access and convert PermissionDenied to ValidationError"""
        try:
            GrievanceAccessControl.validate_ticket_access(
                self.user, category, flags, access_type
            )
        except PermissionDenied as e:
            raise ValidationError(str(e))

    def _get_existing_ticket(self, obj_data):
        """Look up the ticket being updated/deleted by uuid or id, or None if not given/found."""
        ticket_uuid = obj_data.get('uuid')
        ticket_id = obj_data.get('id')
        if not ticket_uuid and not ticket_id:
            return None

        base_qs = Ticket.filter_queryset()
        ticket = None
        if ticket_uuid:
            ticket = base_qs.filter(uuid=ticket_uuid).first()
        if not ticket and ticket_id:
            if isinstance(ticket_id, int) or (isinstance(ticket_id, str) and ticket_id.isdigit()):
                ticket = base_qs.filter(id=ticket_id).first()
            else:
                ticket = base_qs.filter(uuid=ticket_id).first()
        return ticket

    def _validate_existing_ticket_access(self, obj_data, access_type):
        """Validate every access layer against the persisted ticket."""
        if not obj_data.get('uuid') and not obj_data.get('id'):
            return None

        ticket = self._get_existing_ticket(obj_data)
        if not ticket:
            raise ValidationError("Ticket does not exist.")

        try:
            validate_ticket_benefit_plan_access(ticket, self.user)
        except PermissionDenied as exc:
            raise ValidationError(str(exc))
        self._check_access_or_raise(ticket.category, ticket.flags, access_type)
        return ticket

    @staticmethod
    def _submitted_benefit_plan_id(obj_data):
        value = obj_data.get('benefit_plan_id', obj_data.get('benefit_plan'))
        return getattr(value, 'pk', value)

    def _validate_immutable_ownership(self, ticket, obj_data):
        """Reject attempts to rewrite canonical ownership on an update."""
        if ticket is None:
            return
        if 'benefit_plan_id' in obj_data or 'benefit_plan' in obj_data:
            submitted = self._submitted_benefit_plan_id(obj_data)
            if str(submitted or '') != str(ticket.benefit_plan_id or ''):
                raise ValidationError(
                    "A grievance's Benefit Plan ownership cannot be changed."
                )
        if (
            'ownership_type' in obj_data
            and obj_data.get('ownership_type') != ticket.ownership_type
        ):
            raise ValidationError(
                "A grievance's ownership classification cannot be changed."
            )

    def _validate_updated_reporter(self, ticket, obj_data):
        """Keep reporter changes within the ticket's stored ownership."""
        if ticket is None or not access_control_enabled():
            return
        reporter_changed = any(
            key in obj_data for key in ('reporter_type', 'reporter_id')
        )
        if not reporter_changed:
            return
        if ticket.ownership_type == Ticket.OwnershipType.UNKNOWN:
            raise ValidationError(
                "A reporter cannot be changed while grievance ownership is unknown."
            )

        reporter_type = obj_data.get('reporter_type', ticket.reporter_type)
        if isinstance(reporter_type, str):
            reporter_type = ContentType.objects.get(
                model=reporter_type.lower(),
            )
        reporter_id = obj_data.get('reporter_id', ticket.reporter_id)
        context = resolve_grievance_ownership(
            self.user,
            reporter_type,
            reporter_id,
            benefit_plan_id=ticket.benefit_plan_id,
            project_id=obj_data.get('reporter_project_id'),
            group_beneficiary_id=obj_data.get(
                'reporter_group_beneficiary_id'
            ),
        )
        if (
            context.ownership_type != ticket.ownership_type
            or getattr(context.benefit_plan, 'pk', None)
            != ticket.benefit_plan_id
        ):
            raise ValidationError(
                "The selected reporter conflicts with grievance ownership."
            )

    @register_service_signal('ticket_service.reopen_ticket')
    @check_authentication
    def reopen_ticket(self, obj_data):
        try:
            with transaction.atomic():
                self.validation_class.validate_update(self.user, **obj_data)
                ticket_id = obj_data.get('id')
                if access_control_enabled():
                    ticket = self._validate_existing_ticket_access(
                        {'id': ticket_id},
                        access_type=GrievanceAccessControl.PERM_UPDATE,
                    )
                else:
                    ticket = Ticket.objects.filter(id=ticket_id).first()
                ticket.status = Ticket.TicketStatus.OPEN
                self._check_if_comment_resolution(ticket_id)
                ticket.save(user=self.user)
                return {
                    "success": True,
                    "message": "Ok",
                    "detail": "reopen_ticket",
                }
        except Exception as exc:
            return output_exception(model_name=self.OBJECT_TYPE.__name__, method="reopen_ticket", exception=exc)

    @transaction.atomic
    def _check_if_comment_resolution(self, ticket_id):
        comment_queryset = Comment.objects.filter(ticket_id=ticket_id, is_resolution=True)
        if comment_queryset.exists():
            comment = comment_queryset.first()
            comment.is_resolution = False
            comment.save(user=self.user)

    def _get_content_type(self, obj_data):
        if obj_data.get('reporter_type'):
            content_type = ContentType.objects.get(model=obj_data['reporter_type'].lower())
            obj_data['reporter_type'] = content_type

    def _resolve_creation_ownership(self, obj_data):
        """Authorize and persist intake ownership before any derivation."""
        benefit_plan_id = obj_data.pop('benefit_plan_id', None)
        context = resolve_grievance_ownership(
            self.user,
            obj_data.get('reporter_type'),
            obj_data.get('reporter_id'),
            benefit_plan_id=benefit_plan_id,
            project_id=obj_data.get('reporter_project_id'),
            group_beneficiary_id=obj_data.get(
                'reporter_group_beneficiary_id'
            ),
        )
        if context is None:
            return None
        obj_data['ownership_type'] = context.ownership_type
        obj_data['benefit_plan'] = context.benefit_plan
        return context

    def _generate_code(self, obj_data):
        if not obj_data.get('code'):
            obj_data['code'] = generate_unique_year_code(
                Ticket, {}, prefix='GRS'
            )

    def _validate_access_control(self, obj_data, access_type=GrievanceAccessControl.PERM_CREATE):
        """Validate user has permission to use selected category and flags"""
        category = obj_data.get('category')
        if category and TicketConfig.grievance_types:
            if category not in TicketConfig.grievance_types:
                raise ValidationError(
                    f"Unknown category: '{category}'. "
                    f"Must be one of the configured grievance types."
                )
        flags = obj_data.get('flags')
        if flags and TicketConfig.grievance_flags:
            flag_list = GrievanceAccessControl.parse_flags(flags)
            for flag in flag_list:
                if flag not in TicketConfig.grievance_flags:
                    raise ValidationError(
                        f"Unknown flag: '{flag}'. "
                        f"Must be one of the configured grievance flags."
                    )
        self._check_access_or_raise(
            obj_data.get('category'), obj_data.get('flags'), access_type
        )

    @staticmethod
    def _category_resolution_time(category):
        """The category's configured SLA (`{days},{hours}` string) or None."""
        if not category:
            return None
        return (
            (TicketConfig.processed_categories or {}).get(category, {}).get('resolution_times')
            or (TicketConfig.unified_resolution_times or {}).get(category)
        )

    def _apply_category_defaults(self, obj_data):
        """Apply category defaults (flags, priority, resolution SLA)."""
        category = obj_data.get('category')
        if not category:
            return

        # Get category defaults
        defaults = GrievanceAccessControl.get_category_defaults(category)

        # Apply default flags
        default_flags = defaults.get('default_flags', [])
        if default_flags:
            existing_flags = GrievanceAccessControl.parse_flags(obj_data.get('flags'))
            for flag in default_flags:
                if flag not in existing_flags:
                    existing_flags.append(flag)
            obj_data['flags'] = ' '.join(existing_flags)

        # Get effective priority if not set
        if not obj_data.get('priority'):
            obj_data['priority'] = GrievanceAccessControl.get_effective_priority(
                category, obj_data.get('flags')
            )

        # Resolution SLA comes from the case type: fill it from the category's
        # configured resolution_times when the client hasn't supplied one. The
        # authoritative timer (`due_date`) is always derived category-first in
        # _apply_due_date regardless of this string.
        if not obj_data.get('resolution'):
            category_resolution = self._category_resolution_time(category)
            if category_resolution:
                obj_data['resolution'] = category_resolution

    def _apply_default_status(self, obj_data):
        """Default new tickets to the configured initial status (OPEN) when unset."""
        if obj_data.get('status'):
            return
        obj_data['status'] = self._get_initial_status()

    @staticmethod
    def _get_initial_status():
        for status in TicketConfig.ticket_statuses or []:
            if isinstance(status, dict) and status.get('initial') and status.get('code'):
                return status['code']
        # Sane fallback if ticket_statuses is misconfigured/empty at runtime
        return Ticket.TicketStatus.OPEN

    def _apply_due_date(self, obj_data, existing_ticket=None):
        """
        Compute due_date from the category's configured SLA (resolution_times),
        falling back to the ticket's own `resolution` value when the category has
        none. On create this always runs; on update it only re-computes when the
        category actually changed (so a case-type correction moves the timer,
        but a normal edit leaves it alone). Categories without any SLA are left
        without a due_date — no error.
        """
        if not (TicketConfig.sla or {}).get('set_due_date_on_create', True):
            return

        category = obj_data.get('category')
        if existing_ticket is not None:
            # update: only re-derive on a genuine category change
            if not category or category == existing_ticket.category:
                return
        elif obj_data.get('due_date'):
            # create: respect an explicitly supplied due_date
            return

        resolution_time = self._category_resolution_time(category) or obj_data.get('resolution')
        parsed = parse_resolution_time(resolution_time)
        if not parsed:
            return

        days, hours = parsed
        # The SLA clock runs from case creation; on a later category correction
        # keep the same origin rather than restarting from today.
        origin = (
            existing_ticket.date_created.date()
            if existing_ticket is not None and existing_ticket.date_created
            else date.today()
        )
        due_date = origin + timedelta(days=days)
        if hours:
            # due_date is date-only; round a partial-day SLA up to the next day.
            due_date += timedelta(days=1)
        obj_data['due_date'] = due_date

    # Mutation input keys for a hand-captured walk-in complainant, and the
    # ticket.json_ext['unregistered_reporter'] keys they map to.
    UNREGISTERED_REPORTER_INPUT_KEYS = {
        'reporter_first_name': 'first_name',
        'reporter_last_name': 'last_name',
        'reporter_dob': 'dob',
        'reporter_phone': 'phone',
        'reporter_national_id': 'national_id',
    }

    def _apply_unregistered_reporter(self, obj_data):
        """
        A walk-in / unregistered complainant is captured by hand rather than registered as an Individual.
        Their details are moved off the flat mutation input onto ``ticket.json_ext['unregistered_reporter']``
        and the searchable ``national_id`` / ``household_mobile_number`` keys are mirrored alongside the ones ``_denormalize_reporter_fields`` writes.

        Ignored (but still stripped from obj_data) when a real ``reporter_id``
        is supplied.
        """
        captured = {}
        for input_key, ext_key in self.UNREGISTERED_REPORTER_INPUT_KEYS.items():
            value = obj_data.pop(input_key, None)
            if value not in (None, ''):
                captured[ext_key] = value

        if not captured or obj_data.get('reporter_id'):
            return

        dob = captured.get('dob')
        if hasattr(dob, 'isoformat'):
            captured['dob'] = dob.isoformat()

        json_ext = dict(obj_data.get('json_ext') or {})
        json_ext['unregistered_reporter'] = captured
        if captured.get('national_id'):
            json_ext.setdefault('national_id', captured['national_id'])
        if captured.get('phone'):
            json_ext.setdefault('household_mobile_number', captured['phone'])
        obj_data['json_ext'] = json_ext

    def _denormalize_reporter_fields(self, obj_data):
        """
        Copy searchable participant fields from the reporter's jsonExt into
        ticket.json_ext at create time. Django can't `.filter()` across the
        reporter's GenericForeignKey, so the Ticket Custom Filter Wizard
        filters the ticket's own json_ext instead.
        Missing individual data or an unsupported reporter type (e.g. User) is
        skipped silently; already-present json_ext keys are left untouched.
        """
        reporter_type = obj_data.get('reporter_type')
        reporter_id = obj_data.get('reporter_id')
        if not reporter_type or not reporter_id:
            return

        individual = self._resolve_reporter_individual(reporter_type, reporter_id)
        if not individual:
            return

        source = individual.json_ext or {}
        json_ext = dict(obj_data.get('json_ext') or {})
        for field in DENORMALIZED_REPORTER_JSON_EXT_FIELDS:
            value = source.get(field)
            if value not in (None, ''):
                json_ext[field] = value
        if json_ext:
            obj_data['json_ext'] = json_ext

    @staticmethod
    def _resolve_reporter_individual(reporter_type, reporter_id):
        """
        Return the Individual behind a reporter — directly, or via Beneficiary —
        or None. Mirrors the reporter_type.name branching already used in
        TicketGQLType.resolve_reporter_first_name/_last_name.
        """
        model_object = reporter_type.get_object_for_this_type(pk=reporter_id)
        if not model_object:
            return None
        if reporter_type.name == 'individual':
            return model_object
        if reporter_type.name == 'beneficiary':
            return model_object.individual
        return None  # 'user' reporters have no household jsonExt to denormalize

    def _apply_derived_district(self, obj_data):
        """
        Derive district_code/district_name from the location_code
        already denormalised onto ticket.json_ext by _denormalize_reporter_fields,
        walking up to the District (type R) ancestor — in Malawi data type R is
        the District, not a Region. No location_code, or no type-R ancestor
        found, leaves the ticket without a district — no error.
        """
        json_ext = obj_data.get('json_ext') or {}
        location_code = json_ext.get('location_code')
        if not location_code:
            return

        district_code, district_name = _resolve_district_ancestor(location_code)
        if district_code:
            json_ext['district_code'] = district_code
            json_ext['district_name'] = district_name
            obj_data['json_ext'] = json_ext

    def _apply_derived_micro_catchment(self, obj_data):
        """
        Derive micro_catchment from the group_village_head_code /
        traditional_authority_code already denormalised onto ticket.json_ext
        by _denormalize_reporter_fields. No code, or no mapping found, leaves
        the ticket without a micro-catchment — no error.
        """
        json_ext = obj_data.get('json_ext') or {}
        gvh_code = json_ext.get('group_village_head_code')
        ta_code = json_ext.get('traditional_authority_code')
        if not gvh_code and not ta_code:
            return

        micro_catchment_name = _resolve_micro_catchment(gvh_code, ta_code)
        if micro_catchment_name:
            json_ext['micro_catchment'] = micro_catchment_name
            obj_data['json_ext'] = json_ext

    # Intake-selection keys threaded alongside the reporter (mutation input /
    # preview args); consumed and stripped here, never written to the model.
    REPORTER_ENROLMENT_CONTEXT_KEYS = ('reporter_project_id', 'reporter_group_beneficiary_id')

    def _apply_derived_paid(self, obj_data, ownership_context=None):
        """Save the reporter's payment status as an immutable ticket snapshot.

        A reconciled benefit is a confirmed payment. Group benefits are paid to
        the household's PRIMARY recipient, so a grievance by any household
        member uses that recipient's payment status. The status is scoped to
        the selected programme's payrolls; a reconciled benefit in any payment
        cycle counts as paid.
        """
        reporter_type = obj_data.get('reporter_type')
        reporter_id = obj_data.get('reporter_id')
        if not reporter_type or not reporter_id:
            return

        individual = self._resolve_reporter_individual(reporter_type, reporter_id)
        if not individual:
            return

        if (
            ownership_context is not None
            and ownership_context.benefit_plan is None
        ):
            return

        holder = getattr(ownership_context, 'holder', None)
        enrollment = getattr(ownership_context, 'enrollment', None)
        if ownership_context is None:
            try:
                holder, enrollment = _resolve_reporter_enrolment(
                    reporter_type,
                    reporter_id,
                    project_id=obj_data.get('reporter_project_id'),
                    group_beneficiary_id=obj_data.get(
                        'reporter_group_beneficiary_id'
                    ),
                )
            except (ValueError, ValidationError, ObjectDoesNotExist):
                # Preserve the feature-disabled legacy fallback.
                pass

        recipient_ids = [individual.id]
        if holder is not None and getattr(holder, 'group_id', None):
            primary_recipient_ids = holder.group.groupindividuals.filter(
                is_deleted=False,
                recipient_type='PRIMARY',
                individual__is_deleted=False,
            ).values_list('individual_id', flat=True)
            recipient_ids = list(primary_recipient_ids)

        try:
            from payroll.models import BenefitConsumptionStatus

            payroll_benefit_model = apps.get_model('payroll', 'PayrollBenefitConsumption')
            benefit_plan_id = (
                getattr(getattr(enrollment, 'project', None), 'benefit_plan_id', None)
                or getattr(holder, 'benefit_plan_id', None)
            )
            if benefit_plan_id:
                paid = payroll_benefit_model.objects.filter(
                    is_deleted=False,
                    benefit__individual_id__in=recipient_ids,
                    benefit__is_deleted=False,
                    benefit__status=BenefitConsumptionStatus.RECONCILED,
                    payroll__is_deleted=False,
                    payroll__payment_plan__benefit_plan_id=str(benefit_plan_id),
                ).exists()
            else:
                paid = False
        except (ImportError, LookupError):
            # Payroll is optional in some deployments; do not block intake.
            paid = False

        json_ext = dict(obj_data.get('json_ext') or {})
        json_ext['paid'] = 'Yes' if paid else 'No'
        obj_data['json_ext'] = json_ext

    def _apply_derived_project_fields(self, obj_data, ownership_context=None):
        """
        Derive project_name, days_worked and hotspot_name from the exact project
        enrolment the intake form pointed at (`reporter_project_id` /
        `reporter_group_beneficiary_id`). The verified ownership context is used
        while Benefit Plan access control is enabled; only the feature-disabled
        legacy path falls back to the reporter's first enrolment.
        """
        project_id = obj_data.pop('reporter_project_id', None)
        group_beneficiary_id = obj_data.pop('reporter_group_beneficiary_id', None)

        reporter_type = obj_data.get('reporter_type')
        reporter_id = obj_data.get('reporter_id')
        if not reporter_type or not reporter_id:
            return

        if ownership_context is not None:
            if ownership_context.benefit_plan is None:
                return
            holder = ownership_context.holder
            enrollment = ownership_context.enrollment
        else:
            try:
                holder, enrollment = _resolve_reporter_enrolment(
                    reporter_type, reporter_id,
                    project_id=project_id,
                    group_beneficiary_id=group_beneficiary_id,
                )
            except (ValueError, ValidationError, ObjectDoesNotExist):
                # Preserve the feature-disabled legacy tolerance.
                return
        if holder is None and enrollment is None:
            return

        json_ext = dict(obj_data.get('json_ext') or {})
        if enrollment is not None:
            json_ext['project_name'] = enrollment.project.name
            json_ext['days_worked'] = _count_enrollment_days_worked(enrollment)
            if enrollment.project and enrollment.project.hotspot_id:
                json_ext['hotspot_name'] = enrollment.project.hotspot.name
        elif holder is not None and not (project_id or group_beneficiary_id):
            # a registered beneficiary with no project enrolment yet — record 0
            # so the field is present (matches the pre-project behaviour)
            json_ext['days_worked'] = 0

        obj_data['json_ext'] = json_ext

    def preview_reporter_derived_fields(
        self,
        reporter_type_name,
        reporter_id,
        project_id=None,
        group_beneficiary_id=None,
        benefit_plan_id=None,
    ):
        """
        The participant ``json_ext`` a ticket WOULD receive for this reporter and
        the selected project/household, computed without persisting anything —
        lets the intake form show district / micro-catchment / project / hotspot
        before the grievance is saved. Runs the same pipeline as ``create``.
        """
        if not reporter_type_name or not reporter_id:
            return {}
        obj_data = {
            'reporter_type': reporter_type_name,
            'reporter_id': str(reporter_id),
            'reporter_project_id': project_id or None,
            'reporter_group_beneficiary_id': group_beneficiary_id or None,
        }
        try:
            self._get_content_type(obj_data)
            ownership_context = resolve_grievance_ownership(
                self.user,
                obj_data.get('reporter_type'),
                obj_data.get('reporter_id'),
                benefit_plan_id=benefit_plan_id,
                project_id=project_id,
                group_beneficiary_id=group_beneficiary_id,
            )
            self._denormalize_reporter_fields(obj_data)
            self._apply_derived_district(obj_data)
            self._apply_derived_micro_catchment(obj_data)
            self._apply_derived_paid(obj_data, ownership_context)
            self._apply_derived_project_fields(obj_data, ownership_context)
        except (LookupError, ObjectDoesNotExist, ValueError):
            # Unknown / malformed reporter — nothing to preview, not an error.
            return {}
        return obj_data.get('json_ext') or {}

    def _apply_auto_assignment(self, obj_data):
        """
        Auto-assign attending_staff via AssignmentService, when the
        caller hasn't already supplied one.
        """
        if obj_data.get('attending_staff') or obj_data.get('attending_staff_id'):
            return
        category = obj_data.get('category')
        if not category:
            return

        district_code = (obj_data.get('json_ext') or {}).get('district_code')
        assignee = AssignmentService.get_assignee(category, district_code)
        if assignee:
            obj_data['attending_staff'] = assignee

    def _notify_assignee_if_needed(self, result, previous_attending_staff_id=None):
        """
        Email the assignee when attending_staff is set/changed, gated
        by notifications.on_assign and the 'email' channel. Runs after the
        ticket is actually saved, so it reflects the final persisted state
        (including auto-assignment). No email when attending_staff is unset,
        unchanged from before this call, or the config disables it.
        """
        if not result or not result.get('success'):
            return

        notifications_cfg = TicketConfig.notifications or {}
        if not notifications_cfg.get('on_assign', True):
            return
        if 'email' not in (notifications_cfg.get('channels') or []):
            return

        ticket_id = (result.get('data') or {}).get('id')
        if not ticket_id:
            return
        ticket = Ticket.objects.filter(id=ticket_id).first()
        if not ticket or not ticket.attending_staff_id:
            return
        if ticket.attending_staff_id == previous_attending_staff_id:
            return

        _send_assignment_email(ticket, include_due_date=notifications_cfg.get('include_due_date', True))

    def _apply_status_transition(self, obj_data, existing_ticket=None):
        """
        Validate + apply status-transition side effects:
        - the new status must be one of the deployment's enabled
          ticket_statuses;
        - REFERRED requires a valid `referred_to` (popped out of obj_data
          since it isn't a model field — stored in json_ext instead);
        - `was_referred` stays sticky once set, even through a later
          RESOLVED, so the referral authority is never lost;
        - `resolved_date` is set the first time a ticket reaches a terminal
          status (per config `ticket_statuses[].terminal`).
        Runs on both create and update; on create `existing_ticket` is None
        so there's nothing to preserve from a prior state.
        """
        if 'status' not in obj_data and 'referred_to' not in obj_data:
            return

        new_status = obj_data.get('status') or (existing_ticket.status if existing_ticket else None)
        referred_to = obj_data.pop('referred_to', None)

        transition_error = validate_status_transition(new_status, referred_to)
        if transition_error:
            raise ValidationError(transition_error)

        existing_json_ext = (existing_ticket.json_ext if existing_ticket else None) or {}
        # Merge onto the existing json_ext so the create-time derived fields
        # (district_code, project_name, micro_catchment, ...) survive a partial
        # payload update instead of being replaced wholesale by an incoming
        # json_ext that only carries a subset of keys.
        json_ext = {**existing_json_ext, **(obj_data.get('json_ext') or {})}

        if new_status == Ticket.TicketStatus.REFERRED:
            json_ext['was_referred'] = True
            if referred_to:
                json_ext['referred_to'] = referred_to
        elif existing_json_ext.get('was_referred'):
            json_ext['was_referred'] = True
            if 'referred_to' not in json_ext and existing_json_ext.get('referred_to'):
                json_ext['referred_to'] = existing_json_ext['referred_to']

        if is_terminal_status(new_status) and not existing_json_ext.get('resolved_date'):
            json_ext['resolved_date'] = date.today().isoformat()

        if json_ext:
            obj_data['json_ext'] = json_ext

    @staticmethod
    def _get_category_workflow(category):
        if not category:
            return None
        return (TicketConfig.processed_categories or {}).get(category, {}).get('workflow')

    def _apply_partial_wages_workflow(self, obj_data, existing_ticket=None):
        """
        Validate the maker-checker precondition before save: if the
        category's workflow requires an amount and the ticket is moving to a
        terminal status, wage_amount must be present. The actual tasks_management approval task is
        created post-save (_create_partial_wages_task_if_needed), once the
        ticket has a real pk to attach as the task's entity.
        """
        category = obj_data.get('category') or (existing_ticket.category if existing_ticket else None)
        workflow = self._get_category_workflow(category)
        new_status = obj_data.get('status') or (existing_ticket.status if existing_ticket else None)
        wage_amount = obj_data.get('wage_amount')
        if wage_amount is None and existing_ticket:
            wage_amount = existing_ticket.wage_amount

        error = validate_partial_wages_workflow(workflow, new_status, wage_amount)
        if error:
            raise ValidationError(error)

    def _create_partial_wages_task_if_needed(self, result):
        """
        Post-save: create the tasks_management approval task (maker step)
        for a partial-wages resolution, once the ticket is actually saved.
        A checker later approves/rejects it via tasks_management's own
        mutations; signals.py reacts to completion.
        """
        if not result or not result.get('success'):
            return

        ticket_id = (result.get('data') or {}).get('id')
        if not ticket_id:
            return
        ticket = Ticket.objects.filter(id=ticket_id).first()
        if not ticket or ticket.wage_amount is None:
            return

        workflow = self._get_category_workflow(ticket.category)
        if not workflow or not workflow.get('maker_checker'):
            return
        if not is_terminal_status(ticket.status):
            return
        if self._has_existing_partial_wages_task(ticket):
            return

        TaskService(self.user).create({
            'source': PARTIAL_WAGES_TASK_SOURCE,
            'entity': ticket,
            'status': Task.Status.RECEIVED,
            'executor_action_event': TasksManagementConfig.default_executor_event,
            'business_event': PARTIAL_WAGES_TASK_BUSINESS_EVENT,
            'data': _get_std_task_data_payload({
                'ticket_code': ticket.code,
                'wage_amount': ticket.wage_amount,
            }),
        })

    @staticmethod
    def _has_existing_partial_wages_task(ticket):
        content_type = ContentType.objects.get_for_model(Ticket)
        return Task.objects.filter(
            entity_type=content_type, entity_id=str(ticket.id),
            business_event=PARTIAL_WAGES_TASK_BUSINESS_EVENT,
        ).exists()


class CommentService:
    OBJECT_TYPE = Comment

    def __init__(self, user, validation_class=CommentValidation):
        self.user = user
        self.validation_class = validation_class

    @register_service_signal('comment_service.create')
    @check_authentication
    def create(self, obj_data):
        try:
            with transaction.atomic():
                self._get_content_type(obj_data)
                ticket_id = obj_data.get('ticket_id')
                ticket = Ticket.filter_queryset().filter(id=ticket_id).first()
                validate_ticket_benefit_plan_access(ticket, self.user)
                self.validation_class.validate_create(self.user, **obj_data)

                comment_obj = self.OBJECT_TYPE(**obj_data)
                response_data = self.save_instance(comment_obj)
                self._update_ticket_comment_ids(ticket_id, response_data['data']['id'])

                return response_data

        except Exception as exc:
            return output_exception(
                model_name=self.OBJECT_TYPE.__name__,
                method="create",
                exception=exc
            )

    @transaction.atomic
    def _update_ticket_comment_ids(self, ticket_id, comment_id):
        ticket = Ticket.objects.filter(id=ticket_id).first()
        if ticket:
            json_ext = ticket.json_ext or {}
            comment_ids = json_ext.get('comment_ids', [])
            comment_ids.append(comment_id)
            json_ext['comment_ids'] = comment_ids
            ticket.json_ext = json_ext
            ticket.save(user=self.user)

    @register_service_signal('comment_service.resolve_grievance_by_comment')
    @check_authentication
    def resolve_grievance_by_comment(self, obj_data):
        try:
            with transaction.atomic():
                self.validation_class.validate_resolve_grievance_by_comment(self.user, **obj_data)
                comment = Comment.objects.filter(id=obj_data.get('id')).first()
                ticket = comment.ticket
                validate_ticket_benefit_plan_access(ticket, self.user)
                ticket.status = Ticket.TicketStatus.CLOSED
                comment.is_resolution = True
                ticket.save(user=self.user)
                comment.save(user=self.user)
                return {
                    "success": True,
                    "message": "Ok",
                    "detail": "resolve_grievance_by_comment",
                }
        except Exception as exc:
            return output_exception(
                model_name=self.OBJECT_TYPE.__name__,
                method="resolve_grievance_by_comment",
                exception=exc
            )

    def save_instance(self, obj_):
        obj_.save(user=self.user)
        dict_repr = model_representation(obj_)
        return output_result_success(dict_representation=dict_repr)

    def _get_content_type(self, obj_data):
        if 'commenter_type' in obj_data:
            content_type = ContentType.objects.get(model=obj_data['commenter_type'].lower())
            obj_data['commenter_type'] = content_type

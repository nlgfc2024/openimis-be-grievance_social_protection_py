"""Benefit Plan ownership rules for grievances.

The shared Social Protection module remains authoritative for feature state,
assignments, active plans, all-plan access, and the superuser bypass.  This
module only adds the grievance ownership policy on top of those helpers.
"""

from dataclasses import dataclass

from django.apps import apps
from django.core.exceptions import (
    ObjectDoesNotExist,
    PermissionDenied,
    ValidationError,
)
from django.db.models import Q


def access_control_enabled():
    """Expose the shared feature switch without maintaining a local copy."""
    from social_protection.benefit_plan_access import (
        benefit_plan_access_control_enabled,
    )

    return benefit_plan_access_control_enabled()


def _ownership_values():
    # Local import avoids a models -> access helpers -> models cycle.
    from grievance_social_protection.models import Ticket

    return Ticket.OwnershipType


def can_access_general_grievances(user):
    """Return whether the Benefit Plan layer permits general grievances.

    General ownership is an explicit classification, not the absence of a
    Benefit Plan. Category, flag, role, and geographical checks remain the
    responsibility of the existing grievance access-control layer.
    """
    return bool(user and not getattr(user, "is_anonymous", False))


@dataclass(frozen=True)
class GrievanceOwnershipContext:
    """Verified ownership and reporter relationship used during intake."""

    ownership_type: str
    benefit_plan: object = None
    reporter: object = None
    holder: object = None
    enrollment: object = None


def _one_or_none(queryset, ambiguity_message):
    matches = list(queryset[:2])
    if len(matches) > 1:
        raise ValidationError(ambiguity_message)
    return matches[0] if matches else None


def _reporter_object(reporter_type, reporter_id):
    if not reporter_type or not reporter_id:
        return None
    try:
        return reporter_type.get_object_for_this_type(pk=reporter_id)
    except (ValueError, ValidationError, ObjectDoesNotExist):
        return None


def resolve_grievance_ownership(
    user,
    reporter_type,
    reporter_id,
    benefit_plan_id=None,
    project_id=None,
    group_beneficiary_id=None,
):
    """Resolve and authorize one intake ownership context.

    ``None`` means the shared feature is disabled and callers must retain the
    legacy derivation behavior. When enabled, programme context is explicit;
    no programme is inferred from an arbitrary first enrolment.
    """
    if not access_control_enabled():
        return None

    ownership = _ownership_values()
    if not benefit_plan_id:
        if getattr(reporter_type, "model", "") == "beneficiary":
            raise ValidationError(
                "A Benefit Plan is required for Beneficiary reporters."
            )
        if not can_access_general_grievances(user):
            raise PermissionDenied("General grievance access is required.")
        if project_id or group_beneficiary_id:
            raise ValidationError(
                "A Benefit Plan is required for programme-related selections."
            )
        reporter = _reporter_object(reporter_type, reporter_id)
        if reporter_id and reporter is None:
            raise ValidationError(
                "The selected grievance reporter does not exist."
            )
        return GrievanceOwnershipContext(
            ownership_type=ownership.GENERAL,
            reporter=reporter,
        )

    BenefitPlan = apps.get_model("social_protection", "BenefitPlan")
    try:
        benefit_plan = BenefitPlan.objects.filter(
            pk=benefit_plan_id,
            is_deleted=False,
        ).first()
    except (ValueError, ValidationError):
        benefit_plan = None
    if benefit_plan is None:
        raise ValidationError("The selected Benefit Plan does not exist.")

    from social_protection.benefit_plan_access import (
        require_benefit_plan_access,
    )

    require_benefit_plan_access(user, benefit_plan.pk)

    reporter = _reporter_object(reporter_type, reporter_id)
    if reporter_id and reporter is None:
        raise ValidationError(
            "The selected grievance reporter does not exist."
        )

    if reporter is None:
        if project_id or group_beneficiary_id:
            raise ValidationError(
                "An unregistered reporter cannot use project or household "
                "selections."
            )
        return GrievanceOwnershipContext(
            ownership_type=ownership.PROGRAMME,
            benefit_plan=benefit_plan,
        )

    reporter_model = getattr(reporter_type, "model", "")
    if reporter_model not in ("individual", "beneficiary"):
        raise ValidationError(
            "The selected reporter cannot be linked to a Benefit Plan."
        )
    if getattr(reporter, "is_deleted", False):
        raise ValidationError("The selected grievance reporter is inactive.")

    Project = apps.get_model("project_social_protection", "Project")
    project = None
    if project_id:
        try:
            project = Project.objects.filter(
                pk=project_id,
                is_deleted=False,
            ).first()
        except (ValueError, ValidationError):
            project = None
        if project is None:
            raise ValidationError("The selected project does not exist.")
        if project.benefit_plan_id != benefit_plan.pk:
            raise ValidationError(
                "The selected project does not belong to the Benefit Plan."
            )

    Beneficiary = apps.get_model("social_protection", "Beneficiary")
    GroupBeneficiary = apps.get_model(
        "social_protection",
        "GroupBeneficiary",
    )
    BeneficiaryEnrollment = apps.get_model(
        "project_social_protection",
        "BeneficiaryProjectEnrollment",
    )
    GroupEnrollment = apps.get_model(
        "project_social_protection",
        "GroupBeneficiaryProjectEnrollment",
    )

    if reporter_model == "beneficiary":
        if group_beneficiary_id:
            raise ValidationError(
                "A Beneficiary reporter cannot use a household selection."
            )
        if reporter.is_deleted or reporter.benefit_plan_id != benefit_plan.pk:
            raise ValidationError(
                "The reporter does not belong to the selected Benefit Plan."
            )
        enrollment = None
        if project:
            enrollment = BeneficiaryEnrollment.objects.filter(
                beneficiary=reporter,
                project=project,
                is_deleted=False,
            ).first()
            if enrollment is None:
                raise ValidationError(
                    "The reporter is not enrolled in the selected project."
                )
        return GrievanceOwnershipContext(
            ownership_type=ownership.PROGRAMME,
            benefit_plan=benefit_plan,
            reporter=reporter,
            holder=reporter,
            enrollment=enrollment,
        )

    individual = reporter
    holder = None
    enrollment = None
    if group_beneficiary_id:
        try:
            holder = GroupBeneficiary.objects.filter(
                pk=group_beneficiary_id,
                benefit_plan=benefit_plan,
                is_deleted=False,
                group__groupindividuals__individual=individual,
                group__groupindividuals__is_deleted=False,
            ).distinct().first()
        except (ValueError, ValidationError):
            holder = None
        if holder is None:
            raise ValidationError(
                "The reporter does not belong to the selected household "
                "programme."
            )
        if project:
            enrollment = GroupEnrollment.objects.filter(
                group_beneficiary=holder,
                project=project,
                is_deleted=False,
            ).first()
            if enrollment is None:
                raise ValidationError(
                    "The selected household is not enrolled in the project."
                )
    elif project:
        direct_enrollment = BeneficiaryEnrollment.objects.filter(
            beneficiary__individual=individual,
            beneficiary__benefit_plan=benefit_plan,
            beneficiary__is_deleted=False,
            project=project,
            is_deleted=False,
        ).select_related("beneficiary")
        group_enrollment = GroupEnrollment.objects.filter(
            group_beneficiary__benefit_plan=benefit_plan,
            group_beneficiary__is_deleted=False,
            group_beneficiary__group__groupindividuals__individual=individual,
            group_beneficiary__group__groupindividuals__is_deleted=False,
            project=project,
            is_deleted=False,
        ).select_related("group_beneficiary").distinct()
        candidates = [
            *(entry for entry in direct_enrollment[:2]),
            *(entry for entry in group_enrollment[:2]),
        ]
        if len(candidates) != 1:
            message = (
                "The reporter's selected project membership is ambiguous."
                if candidates
                else "The reporter is not enrolled in the selected project."
            )
            raise ValidationError(message)
        enrollment = candidates[0]
        holder = getattr(enrollment, "beneficiary", None) or getattr(
            enrollment,
            "group_beneficiary",
            None,
        )
    elif benefit_plan.type == BenefitPlan.BenefitPlanType.INDIVIDUAL_TYPE:
        holder = _one_or_none(
            Beneficiary.objects.filter(
                individual=individual,
                benefit_plan=benefit_plan,
                is_deleted=False,
            ),
            "The reporter has ambiguous Benefit Plan membership.",
        )
    else:
        holder = _one_or_none(
            GroupBeneficiary.objects.filter(
                benefit_plan=benefit_plan,
                is_deleted=False,
                group__groupindividuals__individual=individual,
                group__groupindividuals__is_deleted=False,
            ).distinct(),
            "Select the reporter's household for this Benefit Plan.",
        )

    if holder is None:
        raise ValidationError(
            "The reporter does not belong to the selected Benefit Plan."
        )
    return GrievanceOwnershipContext(
        ownership_type=ownership.PROGRAMME,
        benefit_plan=benefit_plan,
        reporter=reporter,
        holder=holder,
        enrollment=enrollment,
    )


def filter_tickets_by_benefit_plan_access(queryset, user):
    """Limit tickets to assigned programmes and approved general records.

    Unknown historical ownership is deliberately omitted for assignment-
    scoped users. Superusers and users with all-plan access retain visibility
    through the shared helper's unrestricted ``None`` scope.
    """
    if not access_control_enabled():
        return queryset

    from social_protection.benefit_plan_access import (
        get_accessible_benefit_plan_ids,
    )

    accessible_ids = get_accessible_benefit_plan_ids(user)
    if accessible_ids is None:
        return queryset

    ownership = _ownership_values()
    scope = Q(
        ownership_type=ownership.PROGRAMME,
        benefit_plan_id__in=accessible_ids,
    )
    if can_access_general_grievances(user):
        scope |= Q(
            ownership_type=ownership.GENERAL,
            benefit_plan_id__isnull=True,
        )
    return queryset.filter(scope)


def validate_ticket_benefit_plan_access(ticket, user):
    """Validate one ticket against the current Benefit Plan assignments."""
    if not access_control_enabled():
        return ticket
    if ticket is None:
        raise PermissionDenied("Grievance access is required.")

    from social_protection.benefit_plan_access import (
        get_accessible_benefit_plan_ids,
        require_benefit_plan_access,
    )

    # The shared unrestricted scope covers superusers and explicit all-plan
    # users, including safe administrative handling of historical records.
    if get_accessible_benefit_plan_ids(user) is None:
        return ticket

    ownership = _ownership_values()
    if ticket.ownership_type == ownership.PROGRAMME:
        if ticket.benefit_plan_id is None:
            raise PermissionDenied(
                "Programme grievance ownership is unresolved."
            )
        require_benefit_plan_access(user, ticket.benefit_plan_id)
        return ticket

    if ticket.ownership_type == ownership.GENERAL:
        if ticket.benefit_plan_id is not None:
            raise PermissionDenied("General grievance ownership is invalid.")
        if can_access_general_grievances(user):
            return ticket
        raise PermissionDenied("General grievance access is required.")

    # UNKNOWN, invalid values, and inconsistent ownership are fail-closed.
    raise PermissionDenied("Grievance Benefit Plan ownership is unknown.")

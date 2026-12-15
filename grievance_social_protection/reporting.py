"""Report fields of a grievance (ticket), indexed for the OpenSearch dashboards. Kept apart from documents.py so the
rules can be tested.

Dashboard users don't need grievance rights to read the index, so a restricted ticket (its category or a flag has
access restrictions, e.g. SEA/SH) is indexed for counting only: no reporter details, description or resolution.
"""
from datetime import date

from location.models import Location
from social_protection.reporting import location_levels

from grievance_social_protection.access_control import GrievanceAccessControl
from grievance_social_protection.apps import CATEGORY_SEPARATOR, TicketConfig
from grievance_social_protection.models import Ticket

CLOSED_STATUSES = (Ticket.TicketStatus.RESOLVED, Ticket.TicketStatus.CLOSED)


def is_restricted(ticket):
    if ticket.category and GrievanceAccessControl.has_category_restrictions(ticket.category):
        return True
    return any(GrievanceAccessControl.has_flag_restrictions(flag)
               for flag in GrievanceAccessControl.parse_flags(ticket.flags))


def status_label(status):
    """The status as the instance's grievance settings name it (e.g. "In progress"), else its built-in label."""
    for configured in TicketConfig.ticket_statuses or []:
        if isinstance(configured, dict) and configured.get("code") == status and configured.get("label"):
            return configured["label"]
    return Ticket.TicketStatus(status).label if status in Ticket.TicketStatus.values else status


def _date(value):
    if not value:
        return None
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _reporter(ticket, json_ext):
    """Name, National ID and form number of whoever raised the grievance (a registered person or not)."""
    person = ticket.reporter if ticket.reporter_id else None
    unregistered = json_ext.get("unregistered_reporter") or {}
    first = getattr(person, "first_name", None) or unregistered.get("first_name")
    last = getattr(person, "last_name", None) or unregistered.get("last_name")
    return {
        "name": " ".join(part for part in (first, last) if part) or None,
        "national_id": json_ext.get("national_id") or unregistered.get("national_id"),
        "form_number": json_ext.get("form_number"),
    }


def ticket_fields(ticket):
    """Everything the grievance report document indexes."""
    json_ext = ticket.json_ext or {}
    restricted = is_restricted(ticket)
    path = (ticket.category or "").split(CATEGORY_SEPARATOR)
    place = Location.objects.filter(code=json_ext.get("location_code"), validity_to__isnull=True) \
        .select_related("parent__parent__parent").first() if json_ext.get("location_code") else None
    created = ticket.date_created.date() if ticket.date_created else None
    resolved = _date(json_ext.get("resolved_date"))
    return {
        "benefit_plan": {"code": ticket.benefit_plan.code, "name": ticket.benefit_plan.name}
        if ticket.benefit_plan_id else None,
        "category": ticket.category,
        "category_group": path[0] or None,
        "case_category": path[-1] or None,
        "status_label": status_label(ticket.status),
        "open": ticket.status not in CLOSED_STATUSES,
        "was_referred": bool(json_ext.get("was_referred")),
        "referred_to": json_ext.get("referred_to"),
        "date_launched": created,
        "resolved_date": resolved,
        "days_to_resolve": (resolved - created).days if resolved and created else None,
        "location": location_levels(place),
        "district_name": json_ext.get("district_name"),
        "micro_catchment": json_ext.get("micro_catchment"),
        "project_name": json_ext.get("project_name"),
        "hotspot_name": json_ext.get("hotspot_name"),
        "restricted": restricted,
        "reporter": None if restricted else _reporter(ticket, json_ext),
        "description": None if restricted else ticket.description,
        "resolution_text": None if restricted else ticket.resolution,
    }

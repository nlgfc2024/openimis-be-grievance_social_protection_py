import json
import re
from datetime import date

from django.core.serializers.json import DjangoJSONEncoder

camel_pat = re.compile(r'([A-Z])')
under_pat = re.compile(r'_([a-z])')


def camel_to_underscore(name):
    return camel_pat.sub(lambda x: '_' + x.group(1).lower(), name)


def underscore_to_camel(name):
    return under_pat.sub(lambda x: x.group(1).upper(), name)


def model_obj_to_json(model_obj):
    model_obj_dict = model_obj.__dict__
    model_obj_dict.pop('_state', None)
    model_obj_dict = {underscore_to_camel(k): v for k, v in list(model_obj_dict.items())}
    return json.dumps(model_obj_dict, cls=DjangoJSONEncoder)


def resolved_date(ticket):
    """The date stored when the ticket reached a terminal status (json_ext resolved_date, ISO), or None."""
    value = (ticket.json_ext or {}).get('resolved_date')
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def duration_days(ticket, today=None):
    """Days from the ticket's creation to its resolved date or, while unresolved, to ``today`` (None without it).
    The ticket list's Duration column and the grievance report index both use it."""
    if not ticket.date_created:
        return None
    created = ticket.date_created.date() if hasattr(ticket.date_created, 'date') else ticket.date_created
    end = resolved_date(ticket) or today
    return (end - created).days if end else None

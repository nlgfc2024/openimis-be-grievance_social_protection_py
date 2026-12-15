from django.apps import apps
from django.conf import settings

is_unit_test_env = getattr(settings, 'IS_UNIT_TEST_ENV', False)

# Check if the 'opensearch_reports' app is in INSTALLED_APPS
if 'opensearch_reports' in apps.app_configs and not is_unit_test_env:
    from opensearch_reports.service import BaseSyncDocument
    from django_opensearch_dsl import fields as opensearch_fields
    from django_opensearch_dsl.registries import registry
    from grievance_social_protection.models import Ticket

    @registry.register_document
    class TicketDocument(BaseSyncDocument):
        DASHBOARD_NAME = 'Grievance'

        key = opensearch_fields.KeywordField(),
        title = opensearch_fields.KeywordField(),

        description = opensearch_fields.KeywordField(),
        code = opensearch_fields.KeywordField(),
        attending_staff = opensearch_fields.KeywordField(),
        status = opensearch_fields.KeywordField(),

        category = opensearch_fields.KeywordField(),
        flags = opensearch_fields.KeywordField(),
        channel = opensearch_fields.KeywordField(),
        resolution = opensearch_fields.KeywordField(),

        class Index:
            name = 'ticket'
            settings = {
                'number_of_shards': 1,
                'number_of_replicas': 0
            }
            auto_refresh = True

        class Django:
            model = Ticket
            fields = [
                'id', 'key', 'title', 'code',
                'description', 'status', 'category', 'flags',
                'channel', 'resolution'
            ]
            queryset_pagination = 5000

    import logging

    from kombu.exceptions import OperationalError as BrokerOperationalError
    from opensearchpy.exceptions import OpenSearchException
    from social_protection.models import BenefitPlan
    from grievance_social_protection.reporting import ticket_fields

    logger = logging.getLogger(__name__)

    def _named():
        return opensearch_fields.ObjectField(properties={
            'code': opensearch_fields.KeywordField(), 'name': opensearch_fields.KeywordField(),
        })

    @registry.register_document
    class TicketReportDocument(BaseSyncDocument):
        """A grievance for the PWP reports: Phase, case category, status, referral, dates and place. Restricted
        tickets (e.g. SEA/SH) are indexed for counting only, without reporter details, description or resolution."""
        DASHBOARD_NAME = 'Grievances report'

        code = opensearch_fields.KeywordField()
        status = opensearch_fields.KeywordField()
        priority = opensearch_fields.KeywordField()
        channel = opensearch_fields.KeywordField()
        date_of_incident = opensearch_fields.DateField()
        due_date = opensearch_fields.DateField()
        benefit_plan = _named()
        category = opensearch_fields.KeywordField()
        category_group = opensearch_fields.KeywordField()
        case_category = opensearch_fields.KeywordField()
        status_label = opensearch_fields.KeywordField()
        open = opensearch_fields.BooleanField()
        was_referred = opensearch_fields.BooleanField()
        referred_to = opensearch_fields.KeywordField()
        date_launched = opensearch_fields.DateField()
        resolved_date = opensearch_fields.DateField()
        days_to_resolve = opensearch_fields.IntegerField()
        location = opensearch_fields.ObjectField(properties={
            'district': _named(), 'ta': _named(), 'gvh': _named(), 'village': _named(),
        })
        district_name = opensearch_fields.KeywordField()
        micro_catchment = opensearch_fields.KeywordField()
        project_name = opensearch_fields.KeywordField()
        hotspot_name = opensearch_fields.KeywordField()
        restricted = opensearch_fields.BooleanField()
        reporter = opensearch_fields.ObjectField(properties={
            'name': opensearch_fields.KeywordField(), 'national_id': opensearch_fields.KeywordField(),
            'form_number': opensearch_fields.KeywordField(),
        })
        description = opensearch_fields.TextField()
        resolution_text = opensearch_fields.TextField()

        class Index:
            name = 'ticket_report'
            settings = {'number_of_shards': 1, 'number_of_replicas': 0}
            auto_refresh = True

        class Django:
            model = Ticket
            related_models = [BenefitPlan]
            fields = ['id']
            queryset_pagination = 5000

        def get_queryset(self, *args, **kwargs):
            return super().get_queryset(*args, **kwargs).filter(is_deleted=False).select_related('benefit_plan')

        def bulk(self, actions, using=None, from_celery=False, **kwargs):
            try:
                return super().bulk(actions, using=using, from_celery=from_celery, **kwargs)
            except (BrokerOperationalError, OpenSearchException, ConnectionError, TimeoutError, OSError):
                # Indexing must not roll back the database change
                logger.warning("Unable to queue grievance OpenSearch synchronization; the database change will "
                               "still be committed.", exc_info=True)
                return None

        def get_instances_from_related(self, related_instance):
            if isinstance(related_instance, BenefitPlan):
                return Ticket.objects.filter(benefit_plan=related_instance)

        def _report_fields(self, instance):
            # One computation per document, shared by the prepare_* methods
            cached = getattr(instance, '_report_fields', None)
            if cached is None:
                cached = instance._report_fields = ticket_fields(instance)
            return cached

    def _prepare(field):
        return lambda self, instance: self._report_fields(instance)[field]

    for _field in ('benefit_plan', 'category', 'category_group', 'case_category', 'status_label', 'open', 'was_referred',
                   'referred_to', 'date_launched', 'resolved_date', 'days_to_resolve', 'location', 'district_name',
                   'micro_catchment', 'project_name', 'hotspot_name', 'restricted', 'reporter', 'description',
                   'resolution_text'):
        setattr(TicketReportDocument, f'prepare_{_field}', _prepare(_field))


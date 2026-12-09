"""
Tests for tickets_export (BE-19), backed by core's ExportableQueryMixin —
reuses resolve_tickets (and therefore its category/flag access control and
BE-16 view scoping) as the base queryset before writing the CSV file.

Executed via a real GraphQL Client (not a bare resolver call): resolve_tickets
calls graphene_django_optimizer.query(query, info), which needs a genuine
ResolveInfo with real field-selection AST — a Mock(spec=ResolveInfo) makes it
hang trying to introspect the mock.
"""
import csv
import io
import json
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied
from django.test import SimpleTestCase, TestCase
from graphene import Schema
from graphene.test import Client
from pandas import DataFrame, isna

from location.models import Location, UserDistrict

from core.models import ExportableQueryModel
from core.models.openimis_graphql_test_case import BaseTestContext
from core.test_helpers import LogInHelper, create_test_interactive_user, create_test_role
from grievance_social_protection.apps import TicketConfig
from grievance_social_protection.gql_queries import TicketGQLType
from grievance_social_protection.models import Ticket
from grievance_social_protection.schema import Query
from grievance_social_protection.tests.test_helpers import (
    setup_grievance_config, restore_grievance_config, assign_rights_to_user, create_test_individual,
)


class ReporterNameExportPatchTest(SimpleTestCase):
    def test_name_uses_existing_field_restrictions(self):
        ticket = SimpleNamespace(
            reporter_type=None,
            json_ext={'unregistered_reporter': {'first_name': 'Private', 'last_name': 'Person'}},
        )
        with patch('grievance_social_protection.gql_queries.check_ticket_perms'), \
             patch.object(TicketGQLType, '_should_restrict_field', return_value=True):
            self.assertEqual(TicketGQLType.resolve_reporter_name(ticket, object()), '[Restricted]')

    def test_computes_names_without_exporting_internal_fields(self):
        tickets = [
            SimpleNamespace(id=1, version=1, first='Jane', last='Doe'),
            SimpleNamespace(id=2, version=1, first='Jane', last='Jane'),
            SimpleNamespace(id=3, version=2, first='', last='Doe'),
        ]
        with patch.object(TicketGQLType, '_should_restrict_field', return_value=False), \
             patch.object(TicketGQLType, 'resolve_reporter_first_name', side_effect=lambda ticket, info: ticket.first), \
             patch.object(TicketGQLType, 'resolve_reporter_last_name', side_effect=lambda ticket, info: ticket.last):
            fields, patches = Query.prepare_export('tickets', tickets, ['code', 'reporter_name'], object())
            data = DataFrame([['A', 1, 1], ['B', 2, 1], ['C', 3, 2]], columns=fields)
            for export_patch in patches:
                data = export_patch(data)
        self.assertEqual(list(data.columns), ['code', 'reporter_name'])
        self.assertEqual(data['reporter_name'].tolist(), ['Jane Doe', 'Jane', 'Doe'])

    def test_preserves_requested_id_and_version(self):
        ticket = SimpleNamespace(id=1, version=2, first='Jane', last='Doe')
        with patch.object(TicketGQLType, 'resolve_reporter_first_name', return_value=ticket.first), \
             patch.object(TicketGQLType, 'resolve_reporter_last_name', return_value=ticket.last):
            fields, patches = Query.prepare_export('tickets', [ticket], ['id', 'version', 'reporter_name'], object())
            data = DataFrame([[1, 2]], columns=fields)
            for export_patch in patches:
                data = export_patch(data)
        self.assertEqual(list(data.columns), ['id', 'version', 'reporter_name'])
        self.assertEqual(data['reporter_name'].tolist(), ['Jane Doe'])

    def test_removes_raw_unregistered_reporter_details(self):
        ticket = SimpleNamespace(id=1, version=1)
        with patch.object(TicketGQLType, '_should_restrict_field', return_value=True), \
             patch.object(TicketGQLType, 'resolve_reporter_name', return_value='[Restricted]'):
            fields, patches = Query.prepare_export('tickets', [ticket], ['json_ext', 'reporter_name'], object())
            data = DataFrame(
                [[{'unregistered_reporter': {'first_name': 'Private', 'last_name': 'Person'}}, 1, 1]],
                columns=fields,
            )
            for export_patch in patches:
                data = export_patch(data)
        self.assertEqual(data.to_dict('records'), [{'reporter_name': '[Restricted]'}])

    def test_orders_columns_and_masks_restricted_export_fields(self):
        tickets = [SimpleNamespace(id=1, version=1), SimpleNamespace(id=2, version=1)]
        requested = ['status', 'reporter_name', 'json_ext__national_id', 'priority']
        with patch.object(TicketGQLType, 'resolve_reporter_name', side_effect=['Jane Doe', '[Restricted]']), \
             patch.object(TicketGQLType, '_should_restrict_field', side_effect=lambda field, ticket, info: ticket.id == 2):
            fields, patches = Query.prepare_export('tickets', tickets, requested, object())
            data = DataFrame(
                [['OPEN', 'A', 'High', 1, 1], ['OPEN', 'B', 'High', 2, 1]],
                columns=fields,
            )
            for export_patch in patches:
                data = export_patch(data)
        self.assertEqual(list(data.columns), requested)
        self.assertEqual(data.iloc[0].tolist(), ['OPEN', 'Jane Doe', 'A', 'High'])
        self.assertEqual(data.iloc[1]['reporter_name'], '[Restricted]')
        self.assertTrue(all(isna(data.iloc[1][field]) for field in ('status', 'json_ext__national_id', 'priority')))

    def test_masks_restricted_fields_without_reporter_name(self):
        tickets = [SimpleNamespace(id=1, version=1), SimpleNamespace(id=2, version=1)]
        requested = ['status', 'json_ext', 'priority']
        with patch.object(
            TicketGQLType,
            '_should_restrict_field',
            side_effect=lambda field, ticket, info: ticket.id == 2,
        ):
            fields, patches = Query.prepare_export('tickets', tickets, requested, object())
            data = DataFrame(
                [
                    ['OPEN', {'national_id': 'A', 'unregistered_reporter': {'first_name': 'Jane'}}, 'High', 1, 1],
                    ['OPEN', {'national_id': 'B', 'unregistered_reporter': {'first_name': 'Private'}}, 'High', 2, 1],
                ],
                columns=fields,
            )
            for export_patch in patches:
                data = export_patch(data)
        self.assertEqual(list(data.columns), ['status', 'priority', 'national_id'])
        self.assertEqual(data.iloc[0].tolist(), ['OPEN', 'High', 'A'])
        self.assertTrue(all(isna(data.iloc[1][field]) for field in ('status', 'priority', 'national_id')))
        self.assertNotIn('unregistered_reporter.first_name', data.columns)


class TicketExportTest(TestCase):

    _config_snapshot = None

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.schema = Schema(query=Query)
        cls.user = LogInHelper().get_or_create_user_api()
        cls._config_snapshot = setup_grievance_config({
            'grievance_types': ['Default', 'Other'],
            'enable_export': True,
            # These tests exercise filters/columns/gating, not scoping
            # itself; opt out of BE-16 view scoping (which AND-s on top).
            'view_scope': {'default': 'all_cases'},
        })

        cls.district_a = Location.objects.create(code='BE19-DA', name='District A', type='R')

        cls.ticket_default = Ticket(
            title='Default ticket', category='Default', status='OPEN', code='TCK-DEF',
            json_ext={'district_code': cls.district_a.code},
        )
        cls.ticket_default.save(user=cls.user)
        cls.ticket_other = Ticket(
            title='Other ticket', category='Other', status='RESOLVED', code='TCK-OTH',
        )
        cls.ticket_other.save(user=cls.user)

    @classmethod
    def tearDownClass(cls):
        Ticket.objects.filter(id__in=[cls.ticket_default.id, cls.ticket_other.id]).delete()
        restore_grievance_config(cls._config_snapshot)
        Location.objects.filter(code__startswith='BE19-').delete()
        super().tearDownClass()

    # Filter args written as bare identifiers (GraphQL enum literals, e.g.
    # status: RESOLVED) rather than quoted strings.
    _ENUM_FILTER_ARGS = frozenset({'status'})

    def _export_query(self, fields, fields_columns, **filter_args):
        fields_literal = json.dumps(fields)
        columns_literal = json.dumps(fields_columns).replace('"', '\\"')
        filters = ''.join(
            f', {k}: {v}' if k in self._ENUM_FILTER_ARGS else f', {k}: "{v}"'
            for k, v in filter_args.items()
        )
        return f'''
            {{
                ticketsExport(fields: {fields_literal}, fieldsColumns: "{columns_literal}"{filters})
            }}
        '''

    def _export(self, user=None, fields=None, fields_columns=None, **filter_args):
        query = self._export_query(
            fields or ['code', 'title', 'status'],
            fields_columns or {'code': 'Code', 'title': 'Title', 'status': 'Status'},
            **filter_args,
        )
        client = Client(self.schema)
        context = BaseTestContext(user or self.user)
        result = client.execute(query, context=context.get_request())
        return result

    @staticmethod
    def _content_for(result):
        assert not result.get('errors'), result.get('errors')
        filename = result['data']['ticketsExport']
        export = ExportableQueryModel.objects.get(name=filename)
        return export.content.read().decode('utf-8')

    def test_export_returns_configured_columns_and_matching_rows(self):
        content = self._content_for(self._export())
        self.assertIn('Code,Title,Status', content)
        self.assertIn('Default ticket', content)
        self.assertIn('Other ticket', content)

    def test_export_honours_first_class_filter(self):
        content = self._content_for(self._export(status='RESOLVED'))
        self.assertNotIn('Default ticket', content)
        self.assertIn('Other ticket', content)

    def test_export_honours_category_filter(self):
        content = self._content_for(self._export(category='Default'))
        self.assertIn('Default ticket', content)
        self.assertNotIn('Other ticket', content)

    def test_export_disabled_raises(self):
        original = TicketConfig.enable_export
        TicketConfig.enable_export = False
        try:
            result = self._export()
            self.assertTrue(result.get('errors'))
        finally:
            TicketConfig.enable_export = original

    def test_export_respects_view_scoping(self):
        """
        A district-scoped caller only exports tickets in their own district
        (BE-16 AND-ed in): scoped to district_a, they see only the ticket
        with a matching district_code, not the other one.

        Note: deliberately keeps at least one visible ticket rather than
        testing a fully scoped-out (zero-row) caller — core's
        ExportableQueryModel.create_csv_export raises EmptyResultSet for a
        queryset with zero possible rows (qs.query.sql_with_params(), used
        only to log the SQL, isn't guarded for Django's .none() case). This
        is a pre-existing bug in core shared by every ExportableQueryMixin
        consumer, not specific to grievance; left as a known limitation.
        """
        district_role = create_test_role(name='BE19DistrictRole')
        district_user = create_test_interactive_user(username='be19_district', roles=[district_role.id])
        assign_rights_to_user(district_user, TicketConfig.gql_query_tickets_perms, 'BE19DistrictExportRights')
        UserDistrict.objects.create(
            user=district_user.i_user, location=self.district_a, audit_user_id=district_user.i_user.id,
        )

        original_view_scope = TicketConfig.view_scope
        TicketConfig.view_scope = {
            'district_scoped_roles': [district_role.id],
            'default': 'district_scoped',
        }
        try:
            content = self._content_for(self._export(user=district_user))
            self.assertIn('Default ticket', content)
            self.assertNotIn('Other ticket', content)
        finally:
            TicketConfig.view_scope = original_view_scope

    def test_export_unfolds_json_ext_columns(self):
        ticket = Ticket(
            title='With json_ext', category='Default', status='OPEN', code='TCK-JE',
            json_ext={'form_number': 'FN-42'},
        )
        ticket.save(user=self.user)
        try:
            content = self._content_for(self._export(
                fields=['code', 'json_ext'],
                fields_columns={'code': 'Code', 'form_number': 'Form Number'},
            ))
            self.assertIn('Form Number', content)
            self.assertIn('FN-42', content)
        finally:
            ticket.delete(username=self.user.username)

    def test_export_resolves_reporter_names_and_hides_internal_fields(self):
        individual = create_test_individual(self.user)
        ticket = Ticket(
            title='Named reporter', category='Default', status='OPEN', code='TCK-NAME',
            reporter_type=ContentType.objects.get_for_model(individual),
            reporter_id=str(individual.id),
        )
        ticket.save(user=self.user)
        with patch(
            'grievance_social_protection.gql_queries.TicketGQLType._should_restrict_field',
            return_value=False,
        ):
            content = self._content_for(self._export(
                fields=['code', 'reporterName'],
                fields_columns={'code': 'Code', 'reporter_name': 'Name'},
                code='TCK-NAME',
            ))
        rows = list(csv.DictReader(io.StringIO(content)))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['Name'], 'TestFN TestLN')
        self.assertNotIn('id', rows[0])
        self.assertNotIn('version', rows[0])

    def test_export_applies_reporter_name_restrictions(self):
        ticket = Ticket(
            title='Restricted reporter', category='Default', status='OPEN', code='TCK-RESTRICT',
            json_ext={'unregistered_reporter': {'first_name': 'Private', 'last_name': 'Person'}},
        )
        ticket.save(user=self.user)
        with patch(
            'grievance_social_protection.gql_queries.TicketGQLType._should_restrict_field',
            return_value=True,
        ):
            content = self._content_for(self._export(
                fields=['code', 'json_ext', 'reporterName'],
                fields_columns={'code': 'Code', 'reporter_name': 'Name'},
                code='TCK-RESTRICT',
            ))
        rows = list(csv.DictReader(io.StringIO(content)))
        self.assertEqual(rows[0]['Name'], '[Restricted]')
        self.assertNotIn('Private', content)
        self.assertNotIn('Person', content)

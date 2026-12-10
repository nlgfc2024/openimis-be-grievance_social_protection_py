import json
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase, override_settings
from graphene import Schema
from graphene.test import Client

from core.models import ExportableQueryModel
from core.models.openimis_graphql_test_case import BaseTestContext
from core.test_helpers import create_test_technical_user
from grievance_social_protection.access_control import GrievanceAccessControl
from grievance_social_protection.apps import TicketConfig
from grievance_social_protection.gql_queries import (
    CommentGQLType,
    TicketGQLType,
)
from grievance_social_protection.models import Comment, Ticket
from grievance_social_protection.schema import Query
from grievance_social_protection.tests.test_helpers import (
    create_test_grievance_user,
    restore_grievance_config,
    setup_grievance_config,
)
from social_protection.apps import SocialProtectionConfig
from social_protection.models import BenefitPlan, UserBenefitPlanAccess


@override_settings(ROW_SECURITY=False)
class GrievanceGraphQLBenefitPlanAccessTest(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.original_enable_export = TicketConfig.enable_export
        cls.original_view_scope = TicketConfig.view_scope
        cls.config_snapshot = setup_grievance_config({
            'grievance_types': ['Default'],
            'grievance_flags': [],
            'enable_export': True,
            'view_scope': {'default': 'all_cases'},
        })
        cls.schema = Schema(query=Query)

    @classmethod
    def tearDownClass(cls):
        restore_grievance_config(cls.config_snapshot)
        TicketConfig.enable_export = cls.original_enable_export
        TicketConfig.view_scope = cls.original_view_scope
        super().tearDownClass()

    @classmethod
    def setUpTestData(cls):
        cls.audit_user = create_test_technical_user(
            username='grievance-gql-auditor',
        )
        cls.user = create_test_grievance_user(
            username='grievance-gql-user',
        )
        cls.upg = BenefitPlan(code='GQLUPG', name='GQL UPG')
        cls.upg.save(user=cls.audit_user)
        cls.rmep = BenefitPlan(code='GQLRMEP', name='GQL RMEP')
        cls.rmep.save(user=cls.audit_user)
        cls.assignment = UserBenefitPlanAccess(
            user=cls.user,
            benefit_plan=cls.upg,
        )
        cls.assignment.save(user=cls.audit_user)

        cls.upg_ticket = cls._ticket(
            'GQL-UPG',
            Ticket.OwnershipType.PROGRAMME,
            cls.upg,
            marker='visible',
        )
        cls.rmep_ticket = cls._ticket(
            'GQL-RMEP',
            Ticket.OwnershipType.PROGRAMME,
            cls.rmep,
            marker='visible',
        )
        cls.general_ticket = cls._ticket(
            'GQL-GENERAL',
            Ticket.OwnershipType.GENERAL,
            marker='visible',
        )
        cls.unknown_ticket = cls._ticket(
            'GQL-UNKNOWN',
            Ticket.OwnershipType.UNKNOWN,
            marker='visible',
        )
        cls.upg_comment = cls._comment(cls.upg_ticket, 'UPG comment')
        cls.rmep_comment = cls._comment(cls.rmep_ticket, 'RMEP comment')

        cls.upg_ticket.title = 'UPG historical update'
        cls.upg_ticket.save(user=cls.audit_user)
        cls.rmep_ticket.title = 'RMEP historical update'
        cls.rmep_ticket.save(user=cls.audit_user)

    @classmethod
    def _ticket(
        cls,
        code,
        ownership_type,
        benefit_plan=None,
        marker=None,
    ):
        ticket = Ticket(
            code=code,
            title=code,
            category='Default',
            ownership_type=ownership_type,
            benefit_plan=benefit_plan,
            json_ext={'marker': marker},
        )
        ticket.save(user=cls.audit_user)
        return ticket

    @classmethod
    def _comment(cls, ticket, text):
        comment = Comment(ticket=ticket, comment=text)
        comment.save(user=cls.audit_user)
        return comment

    def setUp(self):
        self.original_enabled = (
            SocialProtectionConfig.enable_benefit_plan_access_control
        )
        self.original_all_perms = (
            SocialProtectionConfig.gql_benefit_plan_all_access_perms
        )
        SocialProtectionConfig.enable_benefit_plan_access_control = True
        SocialProtectionConfig.gql_benefit_plan_all_access_perms = ['160006']

    def tearDown(self):
        SocialProtectionConfig.enable_benefit_plan_access_control = (
            self.original_enabled
        )
        SocialProtectionConfig.gql_benefit_plan_all_access_perms = (
            self.original_all_perms
        )

    def info(self):
        return SimpleNamespace(
            context=SimpleNamespace(user=self.user),
        )

    def execute(self, query):
        context = BaseTestContext(self.user)
        return Client(self.schema).execute(
            query,
            context=context.get_request(),
        )

    def test_counts_and_pagination_use_authorized_queryset(self):
        result = self.execute('''
            {
              tickets(first: 1, orderBy: ["code"]) {
                totalCount
                edgeCount
                edges { node { code } }
              }
            }
        ''')
        self.assertNotIn('errors', result, result.get('errors'))
        data = result['data']['tickets']
        self.assertEqual(data['totalCount'], 2)
        self.assertEqual(data['edgeCount'], 1)
        self.assertEqual(len(data['edges']), 1)

    @patch('grievance_social_protection.schema.gql_optimizer.query')
    def test_all_ticket_resolvers_apply_benefit_plan_scope(self, optimize):
        optimize.side_effect = lambda queryset, info: queryset
        info = self.info()
        expected = {'GQL-UPG', 'GQL-GENERAL'}
        resolvers = (
            Query.resolve_tickets,
            Query.resolve_ticketsStr,
            Query.resolve_ticket_details,
        )
        for row_security in (False, True):
            with self.settings(ROW_SECURITY=row_security):
                for resolver in resolvers:
                    with self.subTest(
                        row_security=row_security,
                        resolver=resolver.__name__,
                    ):
                        with patch.object(
                            GrievanceAccessControl,
                            'filter_ticket_queryset',
                            wraps=GrievanceAccessControl.filter_ticket_queryset,
                        ) as filter_tickets, patch.object(
                            GrievanceAccessControl,
                            'apply_view_scope',
                            wraps=GrievanceAccessControl.apply_view_scope,
                        ) as apply_view_scope:
                            queryset = resolver(None, info)
                        self.assertEqual(
                            set(queryset.values_list('code', flat=True)),
                            expected,
                        )
                        filter_tickets.assert_called_once()
                        apply_view_scope.assert_called_once()

    @patch('grievance_social_protection.schema.gql_optimizer.query')
    def test_feature_disabled_query_and_comment_behavior_matches_legacy(
        self,
        optimize,
    ):
        optimize.side_effect = lambda queryset, info: queryset
        SocialProtectionConfig.enable_benefit_plan_access_control = False
        info = self.info()
        expected_tickets = {
            'GQL-UPG',
            'GQL-RMEP',
            'GQL-GENERAL',
            'GQL-UNKNOWN',
        }
        resolvers = (
            Query.resolve_tickets,
            Query.resolve_ticketsStr,
            Query.resolve_ticket_details,
        )

        for row_security in (False, True):
            with self.settings(ROW_SECURITY=row_security):
                for resolver in resolvers:
                    with self.subTest(
                        row_security=row_security,
                        resolver=resolver.__name__,
                    ):
                        queryset = resolver(None, info)
                        self.assertEqual(
                            set(queryset.values_list('code', flat=True)),
                            expected_tickets,
                        )
                comments = Query.resolve_comments(None, info)
                self.assertEqual(
                    set(comments.values_list('comment', flat=True)),
                    {'UPG comment', 'RMEP comment'},
                )

    @patch('grievance_social_protection.schema.gql_optimizer.query')
    def test_comments_and_nested_ticket_are_parent_scoped(self, optimize):
        optimize.side_effect = lambda queryset, info: queryset
        queryset = Query.resolve_comments(None, self.info())
        self.assertEqual(
            set(queryset.values_list('comment', flat=True)),
            {'UPG comment'},
        )
        result = self.execute('''
            {
              comments {
                totalCount
                edges { node { comment ticket { code } } }
              }
            }
        ''')
        self.assertNotIn('errors', result, result.get('errors'))
        self.assertEqual(result['data']['comments']['totalCount'], 1)
        node = result['data']['comments']['edges'][0]['node']
        self.assertEqual(node['ticket']['code'], 'GQL-UPG')

    def test_direct_relay_node_loaders_deny_cross_programme_ids(self):
        info = self.info()
        self.assertIsNone(TicketGQLType.get_node(info, self.rmep_ticket.id))
        self.assertEqual(
            TicketGQLType.get_node(info, self.upg_ticket.id).id,
            self.upg_ticket.id,
        )
        self.assertIsNone(CommentGQLType.get_node(info, self.rmep_comment.id))
        self.assertEqual(
            CommentGQLType.get_node(info, self.upg_comment.id).id,
            self.upg_comment.id,
        )

    def test_direct_uuid_filters_cannot_bypass_scope(self):
        result = self.execute(f'''
            {{
              tickets(id: "{self.rmep_ticket.id}") {{ totalCount }}
              ticketDetails(id: "{self.rmep_ticket.id}") {{ totalCount }}
            }}
        ''')
        self.assertNotIn('errors', result, result.get('errors'))
        self.assertEqual(result['data']['tickets']['totalCount'], 0)
        self.assertEqual(result['data']['ticketDetails']['totalCount'], 0)

    @patch('grievance_social_protection.schema.gql_optimizer.query')
    def test_history_versions_are_programme_scoped(self, optimize):
        optimize.side_effect = lambda queryset, info: queryset
        queryset = Query.resolve_tickets(
            None,
            self.info(),
            show_history=True,
        )
        self.assertGreaterEqual(queryset.filter(code='GQL-UPG').count(), 2)
        self.assertFalse(queryset.filter(code='GQL-RMEP').exists())
        self.assertFalse(queryset.filter(code='GQL-UNKNOWN').exists())

    @patch(
        'grievance_social_protection.schema.'
        'CustomFilterWizardStorage.build_custom_filters_queryset'
    )
    @patch('grievance_social_protection.schema.gql_optimizer.query')
    def test_custom_filters_receive_an_already_scoped_queryset(
        self,
        optimize,
        build_filters,
    ):
        optimize.side_effect = lambda queryset, info: queryset

        def apply_filter(module, object_type, filters, queryset):
            self.assertFalse(queryset.filter(code='GQL-RMEP').exists())
            return queryset.filter(json_ext__marker='visible')

        build_filters.side_effect = apply_filter
        queryset = Query.resolve_tickets(
            None,
            self.info(),
            customFilters=['marker__string="visible"'],
        )
        self.assertEqual(
            set(queryset.values_list('code', flat=True)),
            {'GQL-UPG', 'GQL-GENERAL'},
        )

    def test_export_contains_only_authorized_programmes(self):
        fields = json.dumps(['code', 'title'])
        columns = json.dumps({'code': 'Code', 'title': 'Title'}).replace(
            '"',
            '\\"',
        )
        result = self.execute(f'''
            {{
              ticketsExport(
                fields: {fields},
                fieldsColumns: "{columns}"
              )
            }}
        ''')
        self.assertNotIn('errors', result, result.get('errors'))
        filename = result['data']['ticketsExport']
        export = ExportableQueryModel.objects.get(name=filename)
        content = export.content.read().decode('utf-8')
        self.assertIn('GQL-UPG', content)
        self.assertIn('GQL-GENERAL', content)
        self.assertNotIn('GQL-RMEP', content)
        self.assertNotIn('GQL-UNKNOWN', content)

from types import SimpleNamespace

from django.core.exceptions import PermissionDenied
from django.test import TestCase, override_settings

from core.test_helpers import create_test_technical_user
from grievance_social_protection.benefit_plan_access import (
    filter_tickets_by_benefit_plan_access,
    validate_ticket_benefit_plan_access,
)
from grievance_social_protection.models import Ticket
from social_protection.apps import SocialProtectionConfig
from social_protection.models import BenefitPlan, UserBenefitPlanAccess


@override_settings(ROW_SECURITY=False)
class GrievanceBenefitPlanAccessTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = create_test_technical_user(username='grievance-plan-user')
        cls.unassigned_user = create_test_technical_user(
            username='grievance-no-plan-user',
        )
        cls.audit_user = create_test_technical_user(
            username='grievance-plan-auditor',
        )
        cls.upg = BenefitPlan(code='GRVUPG', name='UPG')
        cls.upg.save(user=cls.audit_user)
        cls.rmep = BenefitPlan(code='GRVRMEP', name='RMEP')
        cls.rmep.save(user=cls.audit_user)

        cls.upg_ticket = cls._ticket(
            'GRV-UPG',
            Ticket.OwnershipType.PROGRAMME,
            cls.upg,
        )
        cls.rmep_ticket = cls._ticket(
            'GRV-RMEP',
            Ticket.OwnershipType.PROGRAMME,
            cls.rmep,
        )
        cls.general_ticket = cls._ticket(
            'GRV-GENERAL',
            Ticket.OwnershipType.GENERAL,
        )
        cls.unknown_ticket = cls._ticket(
            'GRV-UNKNOWN',
            Ticket.OwnershipType.UNKNOWN,
        )

    @classmethod
    def _ticket(cls, code, ownership_type, benefit_plan=None):
        ticket = Ticket(
            code=code,
            title=code,
            ownership_type=ownership_type,
            benefit_plan=benefit_plan,
        )
        ticket.save(user=cls.audit_user)
        return ticket

    def setUp(self):
        self.original_enabled = (
            SocialProtectionConfig.enable_benefit_plan_access_control
        )
        self.original_all_perms = (
            SocialProtectionConfig.gql_benefit_plan_all_access_perms
        )
        SocialProtectionConfig.enable_benefit_plan_access_control = True
        SocialProtectionConfig.gql_benefit_plan_all_access_perms = ['160006']
        UserBenefitPlanAccess.objects.filter(user=self.user).delete()
        self.assignment = UserBenefitPlanAccess(
            user=self.user,
            benefit_plan=self.upg,
        )
        self.assignment.save(user=self.audit_user)

    def tearDown(self):
        SocialProtectionConfig.enable_benefit_plan_access_control = (
            self.original_enabled
        )
        SocialProtectionConfig.gql_benefit_plan_all_access_perms = (
            self.original_all_perms
        )

    def scoped_codes(self, user):
        queryset = Ticket.objects.filter(code__startswith='GRV-')
        return set(
            filter_tickets_by_benefit_plan_access(queryset, user).values_list(
                'code',
                flat=True,
            )
        )

    def test_assigned_user_sees_own_programme_and_general_only(self):
        self.assertEqual(
            self.scoped_codes(self.user),
            {'GRV-UPG', 'GRV-GENERAL'},
        )
        self.assertIs(
            validate_ticket_benefit_plan_access(self.upg_ticket, self.user),
            self.upg_ticket,
        )
        self.assertIs(
            validate_ticket_benefit_plan_access(
                self.general_ticket,
                self.user,
            ),
            self.general_ticket,
        )
        with self.assertRaises(PermissionDenied):
            validate_ticket_benefit_plan_access(self.rmep_ticket, self.user)

    def test_multiple_assignments_expose_both_programmes(self):
        assignment = UserBenefitPlanAccess(
            user=self.user,
            benefit_plan=self.rmep,
        )
        assignment.save(user=self.audit_user)
        self.assertEqual(
            self.scoped_codes(self.user),
            {'GRV-UPG', 'GRV-RMEP', 'GRV-GENERAL'},
        )

    def test_unassigned_user_sees_general_but_not_unknown(self):
        self.assertEqual(
            self.scoped_codes(self.unassigned_user),
            {'GRV-GENERAL'},
        )
        with self.assertRaises(PermissionDenied):
            validate_ticket_benefit_plan_access(
                self.unknown_ticket,
                self.unassigned_user,
            )

    def test_all_plan_and_superusers_retain_access(self):
        all_plan_user = SimpleNamespace(
            is_superuser=False,
            is_anonymous=False,
            has_perms=lambda permissions: True,
        )
        superuser = SimpleNamespace(
            is_superuser=True,
            is_anonymous=False,
        )
        expected = {'GRV-UPG', 'GRV-RMEP', 'GRV-GENERAL', 'GRV-UNKNOWN'}
        self.assertEqual(self.scoped_codes(all_plan_user), expected)
        self.assertEqual(self.scoped_codes(superuser), expected)

    def test_assignment_revocation_is_effective_immediately(self):
        validate_ticket_benefit_plan_access(self.upg_ticket, self.user)
        UserBenefitPlanAccess.objects.filter(pk=self.assignment.pk).update(
            is_deleted=True,
        )
        with self.assertRaises(PermissionDenied):
            validate_ticket_benefit_plan_access(self.upg_ticket, self.user)
        self.assertNotIn('GRV-UPG', self.scoped_codes(self.user))

    def test_null_benefit_plan_is_not_implicitly_general(self):
        self.assertEqual(
            self.unknown_ticket.ownership_type,
            Ticket.OwnershipType.UNKNOWN,
        )
        self.assertIsNone(self.unknown_ticket.benefit_plan_id)
        self.assertNotIn('GRV-UNKNOWN', self.scoped_codes(self.user))

    def test_history_records_canonical_ownership(self):
        history = self.upg_ticket.history.latest()
        self.assertEqual(history.benefit_plan_id, self.upg.id)
        self.assertEqual(
            history.ownership_type,
            Ticket.OwnershipType.PROGRAMME,
        )

    def test_ticket_queryset_applies_plan_scope_without_row_security(self):
        queryset = Ticket.objects.filter(code__startswith='GRV-')
        filtered = Ticket.get_queryset(queryset, self.user)
        self.assertEqual(
            set(filtered.values_list('code', flat=True)),
            {'GRV-UPG', 'GRV-GENERAL'},
        )

    def test_feature_disabled_preserves_existing_behavior(self):
        SocialProtectionConfig.enable_benefit_plan_access_control = False
        queryset = Ticket.objects.filter(code__startswith='GRV-')
        self.assertEqual(
            set(
                Ticket.get_queryset(
                    queryset,
                    self.unassigned_user,
                ).values_list('code', flat=True)
            ),
            {'GRV-UPG', 'GRV-RMEP', 'GRV-GENERAL', 'GRV-UNKNOWN'},
        )
        self.assertIs(
            validate_ticket_benefit_plan_access(
                self.unknown_ticket,
                self.unassigned_user,
            ),
            self.unknown_ticket,
        )

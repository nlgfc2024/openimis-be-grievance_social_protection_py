from unittest.mock import patch

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings

from core.test_helpers import create_test_technical_user
from grievance_social_protection.apps import DEFAULT_CFG
from grievance_social_protection.gql_mutations import DeleteTicketMutation
from grievance_social_protection.models import Comment, Ticket
from grievance_social_protection.services import CommentService, TicketService
from grievance_social_protection.tests.test_helpers import (
    create_test_grievance_user,
    create_test_individual,
    restore_grievance_config,
    setup_grievance_config,
)
from social_protection.apps import SocialProtectionConfig
from social_protection.models import (
    Beneficiary,
    BeneficiaryStatus,
    BenefitPlan,
    UserBenefitPlanAccess,
)


@override_settings(ROW_SECURITY=False)
class MutationBenefitPlanAccessTest(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.config_snapshot = setup_grievance_config(DEFAULT_CFG)

    @classmethod
    def tearDownClass(cls):
        restore_grievance_config(cls.config_snapshot)
        super().tearDownClass()

    @classmethod
    def setUpTestData(cls):
        cls.audit_user = create_test_technical_user(
            username='grievance-mutation-auditor',
        )
        cls.upg_user = create_test_grievance_user(
            username='grievance-mutation-upg',
        )
        cls.rmep_user = create_test_grievance_user(
            username='grievance-mutation-rmep',
        )
        cls.upg = BenefitPlan(
            code='GRVMUPG',
            name='UPG mutation plan',
            type=BenefitPlan.BenefitPlanType.INDIVIDUAL_TYPE,
        )
        cls.upg.save(user=cls.audit_user)
        cls.rmep = BenefitPlan(
            code='GRVMRMEP',
            name='RMEP mutation plan',
            type=BenefitPlan.BenefitPlanType.INDIVIDUAL_TYPE,
        )
        cls.rmep.save(user=cls.audit_user)
        for user, plan in (
            (cls.upg_user, cls.upg),
            (cls.rmep_user, cls.rmep),
        ):
            assignment = UserBenefitPlanAccess(user=user, benefit_plan=plan)
            assignment.save(user=cls.audit_user)

        cls.upg_individual = create_test_individual(cls.audit_user)
        cls.rmep_individual = create_test_individual(cls.audit_user)
        for individual, plan in (
            (cls.upg_individual, cls.upg),
            (cls.rmep_individual, cls.rmep),
        ):
            beneficiary = Beneficiary(
                individual=individual,
                benefit_plan=plan,
                status=BeneficiaryStatus.ACTIVE,
            )
            beneficiary.save(user=cls.audit_user)
        cls.individual_type = ContentType.objects.get_for_model(
            cls.upg_individual,
        )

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

    def ticket(self, plan=None, reporter=None, status=Ticket.TicketStatus.OPEN):
        ticket = Ticket(
            title='mutation access ticket',
            category='Default',
            status=status,
            ownership_type=(
                Ticket.OwnershipType.PROGRAMME
                if plan else Ticket.OwnershipType.GENERAL
            ),
            benefit_plan=plan,
            reporter_type=self.individual_type if reporter else None,
            reporter_id=str(reporter.id) if reporter else None,
        )
        ticket.save(user=self.audit_user)
        return ticket

    def comment(self, ticket, is_resolution=False):
        comment = Comment(
            ticket=ticket,
            comment='mutation access comment',
            is_resolution=is_resolution,
        )
        comment.save(user=self.audit_user)
        return comment

    @patch.object(TicketService, '_create_partial_wages_task_if_needed')
    @patch.object(TicketService, '_notify_assignee_if_needed')
    def test_unauthorized_update_has_no_side_effects(self, notify, create_task):
        ticket = self.ticket(self.upg, self.upg_individual)
        with self.assertRaises(ValidationError):
            TicketService(self.rmep_user).update({
                'id': ticket.id,
                'title': 'unauthorized title',
            })
        ticket.refresh_from_db()
        self.assertEqual(ticket.title, 'mutation access ticket')
        notify.assert_not_called()
        create_task.assert_not_called()

    def test_unauthorized_delete_and_reopen_have_no_side_effects(self):
        ticket = self.ticket(
            self.upg,
            self.upg_individual,
            status=Ticket.TicketStatus.CLOSED,
        )
        resolution = self.comment(ticket, is_resolution=True)
        service = TicketService(self.rmep_user)

        with self.assertRaises(ValidationError):
            service.delete({'id': ticket.id})
        reopen = service.reopen_ticket({'id': ticket.id})

        ticket.refresh_from_db()
        resolution.refresh_from_db()
        self.assertFalse(reopen['success'])
        self.assertFalse(ticket.is_deleted)
        self.assertEqual(ticket.status, Ticket.TicketStatus.CLOSED)
        self.assertTrue(resolution.is_resolution)

    def test_unauthorized_comment_operations_have_no_side_effects(self):
        ticket = self.ticket(self.upg, self.upg_individual)
        comment = self.comment(ticket)
        service = CommentService(self.rmep_user)
        before = Comment.objects.filter(ticket=ticket).count()

        created = service.create({
            'ticket_id': ticket.id,
            'comment': 'unauthorized comment',
        })
        resolved = service.resolve_grievance_by_comment({'id': comment.id})

        ticket.refresh_from_db()
        comment.refresh_from_db()
        self.assertFalse(created['success'])
        self.assertFalse(resolved['success'])
        self.assertEqual(Comment.objects.filter(ticket=ticket).count(), before)
        self.assertEqual(ticket.status, Ticket.TicketStatus.OPEN)
        self.assertFalse(comment.is_resolution)
        self.assertNotIn('comment_ids', ticket.json_ext or {})

    def test_authorized_update_comment_resolve_and_reopen(self):
        ticket = self.ticket(self.upg, self.upg_individual)
        updated = TicketService(self.upg_user).update({
            'id': ticket.id,
            'title': 'authorized title',
        })
        self.assertTrue(updated['success'], updated)

        created = CommentService(self.upg_user).create({
            'ticket_id': ticket.id,
            'comment': 'authorized comment',
        })
        self.assertTrue(created['success'], created)
        comment_id = created['data']['id']
        resolved = CommentService(
            self.upg_user,
        ).resolve_grievance_by_comment({'id': comment_id})
        self.assertTrue(resolved['success'], resolved)
        reopened = TicketService(self.upg_user).reopen_ticket({'id': ticket.id})
        self.assertTrue(reopened['success'], reopened)

        ticket.refresh_from_db()
        self.assertEqual(ticket.title, 'authorized title')
        self.assertEqual(ticket.status, Ticket.TicketStatus.OPEN)
        self.assertFalse(Comment.objects.get(id=comment_id).is_resolution)

    def test_ownership_and_conflicting_reporter_changes_are_rejected(self):
        ticket = self.ticket(self.upg, self.upg_individual)
        service = TicketService(self.upg_user)

        with self.assertRaisesMessage(ValidationError, 'cannot be changed'):
            service.update({
                'id': ticket.id,
                'benefit_plan_id': self.rmep.id,
            })
        with self.assertRaisesMessage(ValidationError, 'does not belong'):
            service.update({
                'id': ticket.id,
                'reporter_type': 'individual',
                'reporter_id': str(self.rmep_individual.id),
            })

        ticket.refresh_from_db()
        self.assertEqual(ticket.benefit_plan_id, self.upg.id)
        self.assertEqual(ticket.reporter_id, str(self.upg_individual.id))

    def test_delete_mutation_preflights_batch_authorization(self):
        authorized = self.ticket(self.upg, self.upg_individual)
        denied = self.ticket(self.rmep, self.rmep_individual)

        with self.assertRaises(ValidationError):
            DeleteTicketMutation._mutate(
                self.upg_user,
                ids=[authorized.id, denied.id],
            )

        authorized.refresh_from_db()
        denied.refresh_from_db()
        self.assertFalse(authorized.is_deleted)
        self.assertFalse(denied.is_deleted)

    @patch.object(
        TicketService,
        'delete',
        side_effect=AssertionError('delete authorization was duplicated'),
    )
    def test_authorized_delete_batch_delegates_once_to_inherited_mutation(
        self,
        service_delete,
    ):
        first = self.ticket(self.upg, self.upg_individual)
        second = self.ticket(self.upg, self.upg_individual)

        DeleteTicketMutation._mutate(
            self.upg_user,
            ids=[first.id, second.id],
        )

        service_delete.assert_not_called()
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertTrue(first.is_deleted)
        self.assertTrue(second.is_deleted)

    def test_feature_disabled_preserves_legacy_mutation_access(self):
        ticket = self.ticket(self.upg, self.upg_individual)
        SocialProtectionConfig.enable_benefit_plan_access_control = False

        result = TicketService(self.rmep_user).update({
            'id': ticket.id,
            'title': 'legacy update',
        })
        comment = CommentService(self.rmep_user).create({
            'ticket_id': ticket.id,
            'comment': 'legacy comment',
        })

        self.assertTrue(result['success'], result)
        self.assertTrue(comment['success'], comment)
        ticket.refresh_from_db()
        self.assertEqual(ticket.title, 'legacy update')

        closed = self.ticket(
            self.upg,
            self.upg_individual,
            status=Ticket.TicketStatus.CLOSED,
        )
        resolution = self.comment(closed, is_resolution=True)
        service = TicketService(self.rmep_user)
        with patch.object(
            service,
            '_validate_existing_ticket_access',
            side_effect=AssertionError('legacy reopen was authorization-gated'),
        ):
            reopened = service.reopen_ticket({'id': closed.id})
        self.assertTrue(reopened['success'], reopened)
        closed.refresh_from_db()
        resolution.refresh_from_db()
        self.assertEqual(closed.status, Ticket.TicketStatus.OPEN)
        self.assertFalse(resolution.is_resolution)

        deleted = self.ticket(self.upg, self.upg_individual)
        with patch.object(
            TicketService,
            '_validate_existing_ticket_access',
            side_effect=AssertionError('legacy deletion was authorization-gated'),
        ):
            DeleteTicketMutation._mutate(
                self.rmep_user,
                ids=[deleted.id],
            )
        deleted.refresh_from_db()
        self.assertTrue(deleted.is_deleted)

    def test_feature_disabled_direct_service_delete_keeps_permissions(self):
        ticket = self.ticket(self.upg, self.upg_individual)
        SocialProtectionConfig.enable_benefit_plan_access_control = False
        service = TicketService(self.rmep_user)

        with patch.object(
            service,
            '_check_access_or_raise',
            wraps=service._check_access_or_raise,
        ) as check_access:
            result = service.delete({'id': ticket.id})

        self.assertTrue(result['success'], result)
        check_access.assert_called_once_with(
            ticket.category,
            ticket.flags,
            'delete',
        )

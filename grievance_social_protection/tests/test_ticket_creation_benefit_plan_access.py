from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase, override_settings

from individual.models import Group, GroupIndividual
from location.models import Location
from project_social_protection.models import (
    Activity,
    BeneficiaryProjectEnrollment,
    GroupBeneficiaryProjectEnrollment,
    Project,
)
from social_protection.apps import SocialProtectionConfig
from social_protection.models import (
    Beneficiary,
    BeneficiaryStatus,
    BenefitPlan,
    GroupBeneficiary,
    UserBenefitPlanAccess,
)

from core.test_helpers import create_test_technical_user
from grievance_social_protection.apps import DEFAULT_CFG
from grievance_social_protection.models import Ticket
from grievance_social_protection.services import TicketService
from grievance_social_protection.tests.test_helpers import (
    create_test_grievance_user,
    create_test_individual,
    restore_grievance_config,
    setup_grievance_config,
)


@override_settings(ROW_SECURITY=False)
class TicketCreationBenefitPlanAccessTest(TestCase):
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
            username='grievance-ownership-auditor',
        )
        cls.user = create_test_grievance_user(
            username='grievance-ownership-user',
        )
        cls.upg = BenefitPlan(
            code='GRVUPG2',
            name='UPG',
            type=BenefitPlan.BenefitPlanType.INDIVIDUAL_TYPE,
        )
        cls.upg.save(user=cls.audit_user)
        cls.rmep = BenefitPlan(
            code='GRVRMEP2',
            name='RMEP',
            type=BenefitPlan.BenefitPlanType.GROUP_TYPE,
        )
        cls.rmep.save(user=cls.audit_user)
        cls.assignment = UserBenefitPlanAccess(
            user=cls.user,
            benefit_plan=cls.upg,
        )
        cls.assignment.save(user=cls.audit_user)

        cls.activity = Activity(name='Grievance ownership activity')
        cls.activity.save(user=cls.audit_user)
        cls.location = Location.objects.create(
            code='GRVOWNLOC',
            name='Grievance ownership location',
            type='V',
        )
        cls.upg_project = cls._project(cls.upg, 'UPG project')
        cls.rmep_project = cls._project(cls.rmep, 'RMEP project')

        cls.individual = create_test_individual(cls.audit_user)
        cls.upg_beneficiary = Beneficiary(
            individual=cls.individual,
            benefit_plan=cls.upg,
            status=BeneficiaryStatus.ACTIVE,
        )
        cls.upg_beneficiary.save(user=cls.audit_user)
        cls.upg_enrollment = BeneficiaryProjectEnrollment(
            beneficiary=cls.upg_beneficiary,
            project=cls.upg_project,
        )
        cls.upg_enrollment.save(user=cls.audit_user)

        cls.group = Group(code='GRVOWNHH')
        cls.group.save(user=cls.audit_user)
        cls.membership = GroupIndividual(
            individual=cls.individual,
            group=cls.group,
            role='HEAD',
        )
        cls.membership.save(user=cls.audit_user)
        cls.rmep_group_beneficiary = GroupBeneficiary(
            group=cls.group,
            benefit_plan=cls.rmep,
            status=BeneficiaryStatus.ACTIVE,
        )
        cls.rmep_group_beneficiary.save(user=cls.audit_user)
        cls.rmep_enrollment = GroupBeneficiaryProjectEnrollment(
            group_beneficiary=cls.rmep_group_beneficiary,
            project=cls.rmep_project,
        )
        cls.rmep_enrollment.save(user=cls.audit_user)

    @classmethod
    def _project(cls, benefit_plan, name):
        project = Project(
            benefit_plan=benefit_plan,
            name=f'{name} {uuid4().hex[:6]}',
            activity=cls.activity,
            location=cls.location,
            target_beneficiaries=10,
            working_days=20,
        )
        project.save(user=cls.audit_user)
        return project

    def setUp(self):
        self.original_enabled = (
            SocialProtectionConfig.enable_benefit_plan_access_control
        )
        self.original_all_perms = (
            SocialProtectionConfig.gql_benefit_plan_all_access_perms
        )
        SocialProtectionConfig.enable_benefit_plan_access_control = True
        SocialProtectionConfig.gql_benefit_plan_all_access_perms = ['160006']
        self.service = TicketService(self.user)

    def tearDown(self):
        SocialProtectionConfig.enable_benefit_plan_access_control = (
            self.original_enabled
        )
        SocialProtectionConfig.gql_benefit_plan_all_access_perms = (
            self.original_all_perms
        )

    def payload(self, **overrides):
        data = {
            'category': 'Default',
            'title': f'ownership-{uuid4().hex[:8]}',
            'channel': 'Channel A',
            'reporter_type': 'individual',
            'reporter_id': str(self.individual.id),
        }
        data.update(overrides)
        return data

    def created_ticket(self, result):
        self.assertTrue(result.get('success'), result.get('detail'))
        return Ticket.objects.get(id=result['data']['id'])

    def test_create_persists_verified_programme_ownership(self):
        result = self.service.create(self.payload(
            benefit_plan_id=str(self.upg.id),
            reporter_project_id=str(self.upg_project.id),
        ))
        ticket = self.created_ticket(result)
        self.assertEqual(ticket.ownership_type, Ticket.OwnershipType.PROGRAMME)
        self.assertEqual(ticket.benefit_plan_id, self.upg.id)
        self.assertEqual(
            ticket.json_ext.get('project_name'),
            self.upg_project.name,
        )

    def test_beneficiary_reporter_requires_explicit_benefit_plan(self):
        with self.assertRaisesMessage(
            ValidationError,
            'Benefit Plan is required for Beneficiary reporters',
        ):
            self.service.create(self.payload(
                reporter_type='beneficiary',
                reporter_id=str(self.upg_beneficiary.id),
            ))

    def test_beneficiary_reporter_accepts_authorized_matching_plan(self):
        ticket = self.created_ticket(self.service.create(self.payload(
            reporter_type='beneficiary',
            reporter_id=str(self.upg_beneficiary.id),
            benefit_plan_id=str(self.upg.id),
        )))

        self.assertEqual(ticket.ownership_type, Ticket.OwnershipType.PROGRAMME)
        self.assertEqual(ticket.benefit_plan_id, self.upg.id)
        self.assertEqual(ticket.reporter_id, str(self.upg_beneficiary.id))

    def test_beneficiary_reporter_rejects_unauthorized_plan(self):
        with self.assertRaises(PermissionDenied):
            self.service.create(self.payload(
                reporter_type='beneficiary',
                reporter_id=str(self.upg_beneficiary.id),
                benefit_plan_id=str(self.rmep.id),
            ))

    def test_beneficiary_reporter_cannot_cross_programmes(self):
        assignment = UserBenefitPlanAccess(
            user=self.user,
            benefit_plan=self.rmep,
        )
        assignment.save(user=self.audit_user)

        with self.assertRaisesMessage(
            ValidationError,
            'does not belong to the selected Benefit Plan',
        ):
            self.service.create(self.payload(
                reporter_type='beneficiary',
                reporter_id=str(self.upg_beneficiary.id),
                benefit_plan_id=str(self.rmep.id),
            ))

    def test_group_programme_validates_household_and_project(self):
        rmep_assignment = UserBenefitPlanAccess(
            user=self.user,
            benefit_plan=self.rmep,
        )
        rmep_assignment.save(user=self.audit_user)
        result = self.service.create(self.payload(
            benefit_plan_id=str(self.rmep.id),
            reporter_project_id=str(self.rmep_project.id),
            reporter_group_beneficiary_id=str(
                self.rmep_group_beneficiary.id
            ),
        ))
        ticket = self.created_ticket(result)
        self.assertEqual(ticket.benefit_plan_id, self.rmep.id)
        self.assertEqual(
            ticket.json_ext.get('project_name'),
            self.rmep_project.name,
        )

    @patch.object(TicketService, '_create_partial_wages_task_if_needed')
    @patch.object(TicketService, '_notify_assignee_if_needed')
    def test_unauthorized_plan_has_no_ticket_or_side_effects(
        self,
        notify,
        create_task,
    ):
        before = Ticket.objects.count()
        with self.assertRaises(PermissionDenied):
            self.service.create(self.payload(
                benefit_plan_id=str(self.rmep.id),
                reporter_project_id=str(self.rmep_project.id),
                reporter_group_beneficiary_id=str(
                    self.rmep_group_beneficiary.id
                ),
            ))
        self.assertEqual(Ticket.objects.count(), before)
        notify.assert_not_called()
        create_task.assert_not_called()

    def test_mismatched_project_and_plan_are_rejected(self):
        with self.assertRaisesMessage(
            ValidationError,
            'project does not belong',
        ):
            self.service.create(self.payload(
                benefit_plan_id=str(self.upg.id),
                reporter_project_id=str(self.rmep_project.id),
            ))

    def test_reporter_must_belong_to_selected_project(self):
        outsider = create_test_individual(self.audit_user)
        with self.assertRaisesMessage(
            ValidationError,
            'not enrolled in the selected project',
        ):
            self.service.create(self.payload(
                reporter_id=str(outsider.id),
                benefit_plan_id=str(self.upg.id),
                reporter_project_id=str(self.upg_project.id),
            ))

    def test_preview_uses_the_same_authorization_and_relationship_checks(self):
        preview = self.service.preview_reporter_derived_fields(
            'individual',
            str(self.individual.id),
            str(self.upg_project.id),
            None,
            str(self.upg.id),
        )
        self.assertEqual(preview.get('project_name'), self.upg_project.name)
        with self.assertRaises(PermissionDenied):
            self.service.preview_reporter_derived_fields(
                'individual',
                str(self.individual.id),
                str(self.rmep_project.id),
                str(self.rmep_group_beneficiary.id),
                str(self.rmep.id),
            )

    def test_beneficiary_preview_requires_and_authorizes_benefit_plan(self):
        with self.assertRaisesMessage(
            ValidationError,
            'Benefit Plan is required for Beneficiary reporters',
        ):
            self.service.preview_reporter_derived_fields(
                'beneficiary',
                str(self.upg_beneficiary.id),
            )

        preview = self.service.preview_reporter_derived_fields(
            'beneficiary',
            str(self.upg_beneficiary.id),
            project_id=str(self.upg_project.id),
            benefit_plan_id=str(self.upg.id),
        )
        self.assertEqual(preview.get('project_name'), self.upg_project.name)

        with self.assertRaises(PermissionDenied):
            self.service.preview_reporter_derived_fields(
                'beneficiary',
                str(self.upg_beneficiary.id),
                benefit_plan_id=str(self.rmep.id),
            )

    def test_no_plan_is_explicit_general_not_first_enrollment(self):
        ticket = self.created_ticket(self.service.create(self.payload()))
        self.assertEqual(ticket.ownership_type, Ticket.OwnershipType.GENERAL)
        self.assertIsNone(ticket.benefit_plan_id)
        self.assertNotIn('project_name', ticket.json_ext or {})
        self.assertNotIn('days_worked', ticket.json_ext or {})
        self.assertNotIn('paid', ticket.json_ext or {})

    def test_general_ticket_update_cannot_add_beneficiary_reporter(self):
        ticket = self.created_ticket(self.service.create(self.payload()))

        with self.assertRaisesMessage(
            ValidationError,
            'Benefit Plan is required for Beneficiary reporters',
        ):
            self.service.update({
                'id': ticket.id,
                'reporter_type': 'beneficiary',
                'reporter_id': str(self.upg_beneficiary.id),
            })

        ticket.refresh_from_db()
        self.assertEqual(ticket.ownership_type, Ticket.OwnershipType.GENERAL)
        self.assertEqual(ticket.reporter_id, str(self.individual.id))

    def test_unregistered_reporter_supports_general_and_programme(
        self,
    ):
        general = self.created_ticket(self.service.create(self.payload(
            reporter_type=None,
            reporter_id=None,
            reporter_first_name='Walk-in',
        )))
        self.assertEqual(general.ownership_type, Ticket.OwnershipType.GENERAL)

        programme = self.created_ticket(self.service.create(self.payload(
            reporter_type=None,
            reporter_id=None,
            reporter_first_name='Programme walk-in',
            benefit_plan_id=str(self.upg.id),
        )))
        self.assertEqual(
            programme.ownership_type,
            Ticket.OwnershipType.PROGRAMME,
        )
        self.assertEqual(programme.benefit_plan_id, self.upg.id)

    def test_revoked_assignment_blocks_preview_and_create_immediately(self):
        UserBenefitPlanAccess.objects.filter(pk=self.assignment.pk).update(
            is_deleted=True,
        )
        with self.assertRaises(PermissionDenied):
            self.service.preview_reporter_derived_fields(
                'individual',
                str(self.individual.id),
                benefit_plan_id=str(self.upg.id),
            )
        with self.assertRaises(PermissionDenied):
            self.service.create(self.payload(
                benefit_plan_id=str(self.upg.id),
            ))

    def test_feature_disabled_preserves_legacy_first_enrollment_behavior(self):
        SocialProtectionConfig.enable_benefit_plan_access_control = False
        ticket = self.created_ticket(self.service.create(self.payload()))
        self.assertEqual(ticket.ownership_type, Ticket.OwnershipType.UNKNOWN)
        self.assertIsNone(ticket.benefit_plan_id)
        self.assertEqual(
            ticket.json_ext.get('project_name'),
            self.upg_project.name,
        )

    def test_feature_disabled_allows_beneficiary_without_benefit_plan(self):
        SocialProtectionConfig.enable_benefit_plan_access_control = False
        ticket = self.created_ticket(self.service.create(self.payload(
            reporter_type='beneficiary',
            reporter_id=str(self.upg_beneficiary.id),
        )))

        self.assertEqual(ticket.ownership_type, Ticket.OwnershipType.UNKNOWN)
        self.assertIsNone(ticket.benefit_plan_id)
        self.assertEqual(ticket.reporter_id, str(self.upg_beneficiary.id))

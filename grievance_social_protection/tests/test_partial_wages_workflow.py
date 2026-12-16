import copy
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase

from core.test_helpers import LogInHelper
from tasks_management.models import Task

from grievance_social_protection.apps import DEFAULT_CFG
from grievance_social_protection.models import Ticket
from grievance_social_protection.services import TicketService, PARTIAL_WAGES_TASK_BUSINESS_EVENT
from grievance_social_protection.tests.test_helpers import setup_grievance_config, restore_grievance_config
from grievance_social_protection.validations import runs_partial_wages_workflow, validate_partial_wages_workflow

WORKFLOW = {'requires_amount': True, 'maker_checker': True}


class PartialWagesWorkflowTest(SimpleTestCase):
    def test_runs_only_on_resolved(self):
        self.assertTrue(runs_partial_wages_workflow(WORKFLOW, Ticket.TicketStatus.RESOLVED))
        self.assertFalse(runs_partial_wages_workflow(WORKFLOW, Ticket.TicketStatus.CLOSED))
        self.assertFalse(runs_partial_wages_workflow({'requires_amount': True}, Ticket.TicketStatus.RESOLVED))
        self.assertFalse(runs_partial_wages_workflow(None, Ticket.TicketStatus.RESOLVED))

    def test_wage_amount_required_only_on_resolved(self):
        self.assertIsNotNone(validate_partial_wages_workflow(WORKFLOW, Ticket.TicketStatus.RESOLVED, None))
        self.assertIsNone(validate_partial_wages_workflow(WORKFLOW, Ticket.TicketStatus.CLOSED, None))


class ClosedAsInvalidTest(TestCase):
    """Closing a partial wages grievance as invalid creates no payment approval task."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cfg = copy.deepcopy(DEFAULT_CFG)
        cfg['ticket_statuses'].append({'code': 'CLOSED', 'label': 'Closed – invalid', 'terminal': True})
        cls.snapshot = setup_grievance_config(cfg)
        cls.service = TicketService(LogInHelper().get_or_create_user_api())

    @classmethod
    def tearDownClass(cls):
        restore_grievance_config(cls.snapshot)
        super().tearDownClass()

    @patch.object(TicketService, '_get_category_workflow', return_value=WORKFLOW)
    def test_closed_with_wage_amount_creates_no_task(self, _):
        result = self.service.create({
            'category': 'Default', 'title': 'Partial wages', 'channel': 'Channel A',
            'status': Ticket.TicketStatus.CLOSED, 'wage_amount': '100',
        })
        self.assertTrue(result.get('success'), result.get('detail'))
        self.assertFalse(Task.objects.filter(business_event=PARTIAL_WAGES_TASK_BUSINESS_EVENT).exists())

    @patch.object(TicketService, '_get_category_workflow', return_value=WORKFLOW)
    def test_closed_without_wage_amount_is_saved(self, _):
        result = self.service.create({
            'category': 'Default', 'title': 'Partial wages', 'channel': 'Channel A',
            'status': Ticket.TicketStatus.CLOSED,
        })
        self.assertTrue(result.get('success'), result.get('detail'))

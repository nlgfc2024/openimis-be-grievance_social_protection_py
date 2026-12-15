from datetime import date

from django.contrib.contenttypes.models import ContentType
from unittest.mock import patch

from django.test import TestCase

from core.test_helpers import create_test_interactive_user
from individual.models import Individual
from location.models import Location
from social_protection.models import BenefitPlan

from grievance_social_protection.models import Ticket
from grievance_social_protection.reporting import ticket_fields
from grievance_social_protection.tests.test_helpers import restore_grievance_config, setup_grievance_config

CONFIG = {
    'grievance_types': [
        {'name': 'Updates', 'children': [{'name': 'Replacement (upcoming phase)'}]},
        {'name': 'Sexual Exploitation and Abuse / Sexual Harassment', 'permissions': ['restricted_read']},
    ],
    'grievance_flags': [],
}


class TicketReportFieldsTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = create_test_interactive_user(username='reportsgrievances')
        location = None
        for location_type in ['R', 'D', 'W', 'V']:
            location = Location.objects.create(type=location_type, code=f'GRV-{location_type}',
                                               name=f'Grievance {location_type}', parent=location, audit_user_id=-1)
        cls.phase = BenefitPlan(code='GRVPH', name='Grievance phase', type='GROUP')
        cls.phase.save(user=cls.user)
        cls.reporter = Individual(first_name='Ann', last_name='Phiri', dob=date(1990, 1, 1), json_ext={})
        cls.reporter.save(user=cls.user)

    def setUp(self):
        snapshot = setup_grievance_config(CONFIG)
        self.addCleanup(restore_grievance_config, snapshot)

    def _ticket(self, category, **json_ext):
        ticket = Ticket(
            title='Replacement', description='Worker moved away', category=category, status='RESOLVED',
            resolution='Replaced', benefit_plan=self.phase, ownership_type=Ticket.OwnershipType.PROGRAMME,
            reporter_type=ContentType.objects.get_for_model(Individual), reporter_id=str(self.reporter.id),
            json_ext={'location_code': 'GRV-V', 'district_name': 'Grievance R', 'micro_catchment': 'MC1',
                      'project_name': 'Terraces', 'national_id': 'NID1', 'form_number': 'F-1',
                      'was_referred': True, 'referred_to': 'Police', **json_ext},
        )
        ticket.save(user=self.user)
        Ticket.objects.filter(pk=ticket.pk).update(date_created='2026-12-01T09:00:00')
        ticket.refresh_from_db()
        return ticket

    def test_ticket_fields(self):
        fields = ticket_fields(self._ticket('Updates > Replacement (upcoming phase)', resolved_date='2026-12-11'))

        self.assertEqual(fields['benefit_plan'], {'code': 'GRVPH', 'name': 'Grievance phase'})
        self.assertEqual((fields['category_group'], fields['case_category']), ('Updates', 'Replacement (upcoming phase)'))
        self.assertEqual((fields['open'], fields['was_referred'], fields['referred_to']), (False, True, 'Police'))
        self.assertEqual(fields['status_label'], 'Resolved')
        self.assertEqual((fields['date_launched'], fields['resolved_date'], fields['days_to_resolve']),
                         (date(2026, 12, 1), date(2026, 12, 11), 10))
        self.assertEqual((fields['location']['district']['code'], fields['location']['village']['code']),
                         ('GRV-R', 'GRV-V'))
        self.assertEqual((fields['micro_catchment'], fields['project_name']), ('MC1', 'Terraces'))
        self.assertFalse(fields['restricted'])
        self.assertEqual(fields['reporter'], {'name': 'Ann Phiri', 'national_id': 'NID1', 'form_number': 'F-1'})
        self.assertEqual((fields['description'], fields['resolution_text']), ('Worker moved away', 'Replaced'))

    def test_a_restricted_ticket_is_counted_without_personal_details_or_text(self):
        fields = ticket_fields(self._ticket('Sexual Exploitation and Abuse / Sexual Harassment'))

        self.assertTrue(fields['restricted'])
        self.assertEqual(fields['case_category'], 'Sexual Exploitation and Abuse / Sexual Harassment')
        self.assertEqual(fields['location']['district']['code'], 'GRV-R')
        self.assertIsNone(fields['reporter'])
        self.assertEqual((fields['description'], fields['resolution_text']), (None, None))

    def test_an_unregistered_reporter_is_named_from_the_ticket(self):
        ticket = self._ticket('Updates > Replacement (upcoming phase)',
                              unregistered_reporter={'first_name': 'Ben', 'last_name': 'Banda', 'national_id': 'NID2'},
                              national_id=None)
        Ticket.objects.filter(pk=ticket.pk).update(reporter_id=None, reporter_type=None)
        ticket.refresh_from_db()

        self.assertEqual(ticket_fields(ticket)['reporter'],
                         {'name': 'Ben Banda', 'national_id': 'NID2', 'form_number': 'F-1'})

    def test_status_labels_follow_the_grievance_settings(self):
        from grievance_social_protection.apps import TicketConfig
        from grievance_social_protection.reporting import status_label

        with patch.object(TicketConfig, 'ticket_statuses', [{'code': 'IN_PROGRESS', 'label': 'In progress'}]):
            self.assertEqual(status_label('IN_PROGRESS'), 'In progress')
            self.assertEqual(status_label('REFERRED'), 'Referred')


    def test_open_follows_the_configured_terminal_statuses(self):
        from grievance_social_protection.apps import TicketConfig

        ticket = self._ticket('Updates > Replacement (upcoming phase)')
        statuses = [{'code': 'RESOLVED', 'label': 'Resolved'}, {'code': 'CLOSED', 'label': 'Closed', 'terminal': True}]
        with patch.object(TicketConfig, 'ticket_statuses', statuses):
            self.assertTrue(ticket_fields(ticket)['open'])
            Ticket.objects.filter(pk=ticket.pk).update(status='CLOSED')
            ticket.refresh_from_db()
            self.assertFalse(ticket_fields(ticket)['open'])

    def test_days_to_resolve_matches_the_ticket_list_duration(self):
        from grievance_social_protection.gql_queries import TicketGQLType

        resolved = self._ticket('Updates > Replacement (upcoming phase)', resolved_date='2026-12-11')
        self.assertEqual(ticket_fields(resolved)['days_to_resolve'], TicketGQLType._compute_duration_days(resolved))

        unresolved = self._ticket('Updates > Replacement (upcoming phase)')
        self.assertIsNone(ticket_fields(unresolved)['days_to_resolve'])

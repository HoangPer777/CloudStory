import unittest
from dataclasses import replace

from cloudstory.config import Settings
from cloudstory.persistence.campaigns import campaign_policy
from cloudstory.persistence.repository import Conflict
from cloudstory.providers.live_budget import daily_reservation


class DailyPolicyTests(unittest.TestCase):
    def setUp(self):
        self.settings = Settings('unused', 'x' * 32, 'unused', 'unused')
        self.request = {'series': 'may', 'mode': 'mock', 'starts_on': '2026-12-20',
                        'ends_on': '2027-01-20', 'confirm_paid': False,
                        'data_consent': False, 'accept_soft_overrun': False}

    def test_defaults_and_locked_bounds(self):
        self.assertFalse(self.settings.daily_enabled)
        policy = campaign_policy(self.settings, self.request)
        self.assertEqual((policy['hour'], policy['minute'], policy['timezone']), (9, 0, 'Asia/Ho_Chi_Minh'))
        self.assertEqual((policy['ready_target'], policy['refill_below']), (30, 14))
        self.assertEqual((policy['initial_batches'], policy['refill_batches'], policy['batch_candidates']), (6, 2, 5))
        self.assertEqual(policy['models']['embedding'], ['qwen/qwen3-embedding-8b', 'nebius'])
        self.assertEqual(policy['publication'], 'NOT_PUBLISHED')
        self.assertFalse(policy['auto_retry'] or policy['auto_repair'] or policy['auto_renew'])

    def test_live_requires_each_exact_boolean_consent(self):
        live = {**self.request, 'mode': 'live', 'confirm_paid': True,
                'data_consent': True, 'accept_soft_overrun': True}
        campaign_policy(self.settings, live)
        for key in ('confirm_paid', 'data_consent', 'accept_soft_overrun'):
            for value in (False, 1, 'yes'):
                with self.subTest(key=key, value=value), self.assertRaises(Conflict):
                    campaign_policy(self.settings, {**live, key: value})

    def test_dates_contract_and_server_limits_are_not_user_budget(self):
        for body in ({**self.request, 'stop_usd': '100'}, {**self.request, 'starts_on': 'bad'},
                     {**self.request, 'ends_on': '2026-01-01'}, {**self.request, 'series': ' '}):
            with self.assertRaises(Conflict):
                campaign_policy(self.settings, body)
        for limit in ('0', 'NaN', '1', '-1'):
            with self.assertRaises(Conflict):
                campaign_policy(replace(self.settings, daily_day_stop_usd=limit), self.request)

    def test_joint_day_month_reservation_and_unknown(self):
        self.assertEqual(str(daily_reservation('0.1', '0.5', '0.4', '0.5')), '0.1')
        self.assertEqual(str(daily_reservation('0.49', '0.5', '0', '0.5')), '0.01')
        for values in (('0.5', '0.5', '0', '0.5'), ('0', '0.5', '0.5', '0.5')):
            with self.assertRaises(ValueError):
                daily_reservation(*values)
        with self.assertRaises(ValueError):
            daily_reservation('0', '0.5', '0', '0.5', unresolved=True)

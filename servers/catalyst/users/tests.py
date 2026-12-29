from datetime import datetime, timezone as dt_timezone
from types import SimpleNamespace

from django.test import TestCase

from users.analytics.analyticsDailyActivity import DailyStatsUpdater
from users.analytics.analyticsUserStats import AnalyticsUpdaterUserStats
from users.models import User, UserDailyActivity, UserStats


class ActiveDayCountingTest(TestCase):
    """SESS-04: several sessions on one India date are one active day."""

    def setUp(self):
        self.user = User.objects.create(email="streak@example.com", name="Test User")

    def _submit(self, *utc):
        attempts = [SimpleNamespace(
            answered_at=datetime(*utc, tzinfo=dt_timezone.utc),
            is_correct=False, time_taken_seconds=10,
        )]
        AnalyticsUpdaterUserStats().update(self.user.id, attempts)
        DailyStatsUpdater().update(self.user.id, attempts)

    def _streak(self):
        return UserStats.objects.get(user=self.user).current_streak

    def test_sessions_either_side_of_utc_midnight_are_one_day(self):
        self._submit(2026, 1, 15, 23, 0)  # 04:30 IST on the 16th
        self._submit(2026, 1, 16, 1, 0)   # 06:30 IST on the 16th

        self.assertEqual(self._streak(), 1)
        self.assertEqual(UserDailyActivity.objects.filter(user=self.user).count(), 1)

    def test_next_india_day_extends_streak(self):
        self._submit(2026, 1, 15, 18, 0)  # 23:30 IST on the 15th
        self._submit(2026, 1, 15, 19, 0)  # 00:30 IST on the 16th

        self.assertEqual(self._streak(), 2)

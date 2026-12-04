from datetime import datetime
import math
from pathlib import Path
import sys
import unittest
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/agent-coord/scripts"))
from agent_coord.schedule_recurrence import DAY_NAMES, next_occurrence, validate_recurrence, within_window
from agent_coord.store import CoordinationError


class RecurrenceTests(unittest.TestCase):
    zone = "America/Chicago"

    def instant(self, value):
        return datetime.fromisoformat(value).replace(tzinfo=ZoneInfo(self.zone)).timestamp()

    def next(self, frequency, anchor, after=None):
        start = self.instant(anchor)
        return datetime.fromtimestamp(next_occurrence(start, self.instant(after) if after else start,
                                      self.zone, {"frequency": frequency}), ZoneInfo(self.zone)).isoformat()

    def test_validation_rejects_extra_fields_and_nonintegral_intervals(self):
        for value in [False, "daily", {}, {"frequency": []}, {"frequency": "yearly"},
                      {"frequency": "daily", "minutes": 10}, {"frequency": "interval"},
                      *({"frequency": "interval", "minutes": minutes} for minutes in [True, 0, -1, 1.5, "60", 525601])]:
            with self.subTest(value=value), self.assertRaises(CoordinationError):
                validate_recurrence(value)
        self.assertIsNone(validate_recurrence(None))
        self.assertEqual(validate_recurrence({"frequency": "interval", "minutes": 1})["minutes"], 1)

    def test_daily_preserves_local_time_across_both_dst_transitions(self):
        self.assertEqual(self.next("daily", "2027-03-13T09:00"), "2027-03-14T09:00:00-05:00")
        self.assertEqual(self.next("daily", "2026-10-31T09:00"), "2026-11-01T09:00:00-06:00")

    def test_spring_gap_is_skipped_and_fall_fold_occurs_once(self):
        self.assertEqual(self.next("daily", "2027-03-13T02:30"), "2027-03-15T02:30:00-05:00")
        self.assertEqual(self.next("daily", "2026-10-31T01:30", "2026-11-01T01:30"), "2026-11-02T01:30:00-06:00")

    def test_weekdays_skip_weekends_and_weekly_retains_weekday(self):
        self.assertEqual(self.next("weekdays", "2026-10-30T09:00"), "2026-11-02T09:00:00-06:00")
        self.assertEqual(self.next("weekly", "2026-10-30T09:00", "2026-11-02T12:00"), "2026-11-06T09:00:00-06:00")

    def test_monthly_clamps_short_months_without_drifting_original_day(self):
        self.assertEqual(self.next("monthly", "2027-01-31T09:00"), "2027-02-28T09:00:00-06:00")
        self.assertEqual(self.next("monthly", "2027-01-31T09:00", "2027-02-28T09:00"), "2027-03-31T09:00:00-05:00")
        self.assertEqual(self.next("monthly", "2028-01-31T09:00"), "2028-02-29T09:00:00-06:00")

    def test_interval_retains_phase_and_skips_years_of_missed_occurrences(self):
        anchor = self.instant("2026-10-31T09:00")
        rule = {"frequency": "interval", "minutes": 60}
        after = self.instant("2036-11-01T11:45")
        following = next_occurrence(anchor, after, self.zone, rule)
        self.assertGreater(following, after)
        self.assertLessEqual(following - after, 3600)
        self.assertEqual((following - anchor) % 3600, 0)
        self.assertEqual(next_occurrence(anchor, anchor + 3600, self.zone, rule), anchor + 7200)

    def test_calendar_skips_years_of_downtime(self):
        self.assertEqual(self.next("daily", "2026-10-31T09:00", "2036-10-31T12:00"), "2036-11-01T09:00:00-05:00")


WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday"]
BUSINESS = {"frequency": "interval", "minutes": 15, "days_of_week": WEEKDAYS,
            "active_hours": {"start": "08:00", "end": "18:00"}}


class RecurrenceWindowTests(unittest.TestCase):
    zone = "America/Chicago"

    def instant(self, value, zone=None):
        return datetime.fromisoformat(value).replace(tzinfo=ZoneInfo(zone or self.zone)).timestamp()

    def local(self, timestamp, zone=None):
        return datetime.fromtimestamp(timestamp, ZoneInfo(zone or self.zone)).isoformat()

    def occurrences(self, rule, anchor, until, zone=None, *, include_anchor=False):
        zone = zone or self.zone
        result, current = [], anchor - 1 if include_anchor else anchor
        while True:
            current = next_occurrence(anchor, current, zone, rule)
            if current >= until:
                return result
            result.append(current)

    def test_validation_accepts_windows_and_canonicalizes_day_order(self):
        saved = validate_recurrence({**BUSINESS, "days_of_week": ["friday", "monday", "wednesday"]})
        self.assertEqual(saved["days_of_week"], ["monday", "wednesday", "friday"])
        self.assertEqual(saved["active_hours"], {"start": "08:00", "end": "18:00"})
        self.assertEqual(validate_recurrence({"frequency": "daily", "days_of_week": ["sunday"]})["days_of_week"], ["sunday"])
        self.assertEqual(validate_recurrence({"frequency": "interval", "minutes": 30,
                                              "active_hours": {"start": "22:00", "end": "06:00"}})["active_hours"]["start"], "22:00")

    def test_validation_rejects_invalid_or_inapplicable_windows(self):
        for value in [
            {**BUSINESS, "days_of_week": []},
            {**BUSINESS, "days_of_week": ["monday", "monday"]},
            {**BUSINESS, "days_of_week": ["Mon"]},
            {**BUSINESS, "days_of_week": [0, 1]},
            {**BUSINESS, "days_of_week": "monday"},
            {**BUSINESS, "active_hours": {"start": "8:00", "end": "18:00"}},
            {**BUSINESS, "active_hours": {"start": "08:00", "end": "24:00"}},
            {**BUSINESS, "active_hours": {"start": "08:00"}},
            {**BUSINESS, "active_hours": {"start": "08:00", "end": "18:00", "zone": "UTC"}},
            {**BUSINESS, "active_hours": {"start": "09:00", "end": "09:00"}},
            {**BUSINESS, "active_hours": None},
            {"frequency": "daily", "active_hours": {"start": "08:00", "end": "18:00"}},
            {"frequency": "weekly", "days_of_week": WEEKDAYS},
            {"frequency": "monthly", "days_of_week": WEEKDAYS},
            {"frequency": "weekdays", "days_of_week": WEEKDAYS},
            {**BUSINESS, "timezone": "UTC"},
        ]:
            with self.subTest(value=value), self.assertRaises(CoordinationError):
                validate_recurrence(value)

    def test_business_hours_jump_from_friday_evening_to_monday_morning(self):
        anchor = self.instant("2026-11-02T08:00")  # Monday
        self.assertEqual(self.local(next_occurrence(anchor, self.instant("2026-11-06T17:45"), self.zone, BUSINESS)),
                         "2026-11-09T08:00:00-06:00")
        self.assertEqual(self.local(next_occurrence(anchor, self.instant("2026-11-06T17:30"), self.zone, BUSINESS)),
                         "2026-11-06T17:45:00-06:00")
        self.assertEqual(self.local(next_occurrence(anchor, self.instant("2026-11-07T12:00"), self.zone, BUSINESS)),
                         "2026-11-09T08:00:00-06:00")

    def test_business_hours_week_has_exactly_forty_runs_per_weekday_and_none_off_hours(self):
        anchor = self.instant("2026-11-02T08:00")
        runs = self.occurrences(BUSINESS, anchor, self.instant("2026-11-09T08:00"), include_anchor=True)
        self.assertEqual(len(runs), 5 * 40)
        for run in runs:
            local = datetime.fromtimestamp(run, ZoneInfo(self.zone))
            self.assertLess(local.weekday(), 5)
            self.assertTrue(8 <= local.hour < 18, local)
        self.assertEqual(self.local(runs[-1]), "2026-11-06T17:45:00-06:00")

    def test_window_jump_across_spring_dst_keeps_local_opening_time(self):
        # Clocks advance on Sunday 2027-03-14; Monday opens at 08:00 CDT.
        anchor = self.instant("2027-03-08T08:00")
        self.assertEqual(self.local(next_occurrence(anchor, self.instant("2027-03-12T17:45"), self.zone, BUSINESS)),
                         "2027-03-15T08:00:00-05:00")
        # Clocks fall back on Sunday 2026-11-01; Monday opens at 08:00 CST.
        anchor = self.instant("2026-10-26T08:00")
        self.assertEqual(self.local(next_occurrence(anchor, self.instant("2026-10-30T17:45"), self.zone, BUSINESS)),
                         "2026-11-02T08:00:00-06:00")

    def test_window_containing_spring_gap_and_autumn_repeat(self):
        rule = {"frequency": "interval", "minutes": 30, "active_hours": {"start": "01:00", "end": "04:00"}}
        anchor = self.instant("2027-03-13T01:00")
        runs = self.occurrences(rule, anchor, self.instant("2027-03-14T12:00"))
        spring = [self.local(run) for run in runs if self.local(run).startswith("2027-03-14")]
        self.assertEqual(spring, ["2027-03-14T01:00:00-06:00", "2027-03-14T01:30:00-06:00",
                                  "2027-03-14T03:00:00-05:00", "2027-03-14T03:30:00-05:00"])
        rule = {"frequency": "interval", "minutes": 30, "active_hours": {"start": "01:00", "end": "02:00"}}
        anchor = self.instant("2026-10-31T01:00")
        runs = self.occurrences(rule, anchor, self.instant("2026-11-01T12:00"))
        autumn = [self.local(run) for run in runs if self.local(run).startswith("2026-11-01")]
        # The repeated local hour lies inside the window twice.
        self.assertEqual(autumn, ["2026-11-01T01:00:00-05:00", "2026-11-01T01:30:00-05:00",
                                  "2026-11-01T01:00:00-06:00", "2026-11-01T01:30:00-06:00"])

    def test_window_opening_inside_spring_gap_starts_after_the_gap(self):
        rule = {"frequency": "interval", "minutes": 30, "active_hours": {"start": "02:30", "end": "04:00"}}
        anchor = self.instant("2027-03-13T02:30")
        following = next_occurrence(anchor, self.instant("2027-03-13T03:45"), self.zone, rule)
        self.assertEqual(self.local(following), "2027-03-14T03:00:00-05:00")

    def test_overnight_window_belongs_to_its_opening_day(self):
        rule = {"frequency": "interval", "minutes": 60, "days_of_week": ["friday"],
                "active_hours": {"start": "22:00", "end": "06:00"}}
        inside = ["2026-11-06T22:00", "2026-11-06T23:59", "2026-11-07T00:00", "2026-11-07T05:59"]
        outside = ["2026-11-06T21:59", "2026-11-07T06:00", "2026-11-07T22:00", "2026-11-06T05:00", "2026-11-08T02:00"]
        for value in inside:
            self.assertTrue(within_window(rule, self.zone, self.instant(value)), value)
        for value in outside:
            self.assertFalse(within_window(rule, self.zone, self.instant(value)), value)
        anchor = self.instant("2026-11-06T22:00")
        runs = [self.local(run) for run in self.occurrences(rule, anchor, self.instant("2026-11-14T00:00"), include_anchor=True)]
        self.assertEqual(runs[:8], [f"2026-11-0{6 if hour >= 22 else 7}T{hour:02d}:00:00-06:00"
                                    for hour in (22, 23, 0, 1, 2, 3, 4, 5)])
        self.assertEqual(runs[8], "2026-11-13T22:00:00-06:00")

    def test_window_boundaries_are_half_open(self):
        self.assertTrue(within_window(BUSINESS, self.zone, self.instant("2026-11-06T08:00")))
        self.assertTrue(within_window(BUSINESS, self.zone, self.instant("2026-11-06T17:59:59")))
        self.assertFalse(within_window(BUSINESS, self.zone, self.instant("2026-11-06T18:00")))
        self.assertFalse(within_window(BUSINESS, self.zone, self.instant("2026-11-06T07:59:59")))
        self.assertTrue(within_window({"frequency": "daily"}, self.zone, self.instant("2026-11-07T03:00")))
        self.assertTrue(within_window(None, self.zone, 0))

    def test_unaligned_interval_starts_at_first_phase_inside_window(self):
        rule = {"frequency": "interval", "minutes": 25, "active_hours": {"start": "08:00", "end": "09:00"}}
        anchor = self.instant("2026-11-02T08:00")
        runs = [self.local(run) for run in self.occurrences(rule, anchor, self.instant("2026-11-03T09:00"), include_anchor=True)]
        # Elapsed phase is retained: 24 hours is not a multiple of 25 minutes.
        self.assertEqual(runs, ["2026-11-02T08:00:00-06:00", "2026-11-02T08:25:00-06:00", "2026-11-02T08:50:00-06:00",
                                "2026-11-03T08:10:00-06:00", "2026-11-03T08:35:00-06:00"])

    def test_daily_selected_days_skip_other_days_and_keep_local_time(self):
        rule = {"frequency": "daily", "days_of_week": ["monday", "wednesday"]}
        anchor = self.instant("2027-03-08T09:00")  # Monday before the spring change
        runs = [self.local(run) for run in self.occurrences(rule, anchor, self.instant("2027-03-17T00:00"))]
        self.assertEqual(runs, ["2027-03-10T09:00:00-06:00", "2027-03-15T09:00:00-05:00"])

    def test_window_that_never_aligns_with_interval_fails_promptly(self):
        import time
        rule = {"frequency": "interval", "minutes": 7 * 24 * 60, "days_of_week": ["monday"]}
        anchor = self.instant("2026-11-07T09:00")  # Saturday; every run is a Saturday.
        started = time.monotonic()
        with self.assertRaises(CoordinationError):
            next_occurrence(anchor, anchor, self.zone, rule)
        self.assertLess(time.monotonic() - started, 2)

    def test_window_search_matches_brute_force_oracle(self):
        import random
        generator = random.Random(20261203)
        zones = ["America/Chicago", "Europe/London", "Australia/Lord_Howe", "Asia/Kolkata", "America/Santiago", "UTC"]
        for case in range(250):
            zone = generator.choice(zones)
            minutes = generator.choice([1, 7, 15, 25, 45, 60, 90, 180, 1440])
            rule = {"frequency": "interval", "minutes": minutes}
            if generator.random() < 0.8:
                rule["days_of_week"] = sorted(generator.sample(DAY_NAMES, generator.randint(1, 7)), key=DAY_NAMES.index)
            if generator.random() < 0.8:
                start, end = generator.sample(range(0, 24 * 60, 15), 2)
                rule["active_hours"] = {"start": f"{start // 60:02d}:{start % 60:02d}", "end": f"{end // 60:02d}:{end % 60:02d}"}
            rule = validate_recurrence(rule)
            # Sample near both 2027 DST transitions in each hemisphere.
            anchor = self.instant(generator.choice(["2027-03-10T00:00", "2027-03-26T00:00", "2027-04-01T00:00",
                                                    "2027-09-24T00:00", "2027-10-29T00:00", "2027-11-05T00:00"]), zone)
            anchor += generator.randrange(0, 86400, 60)
            after = anchor + generator.randrange(0, 5 * 86400, 60)
            expected = anchor + (math.floor((after - anchor) / (minutes * 60)) + 1) * minutes * 60
            horizon = after + 60 * 86400
            while expected < horizon and not within_window(rule, zone, expected):
                expected += minutes * 60
            with self.subTest(case=case, zone=zone, rule=rule):
                if expected < horizon:
                    self.assertEqual(next_occurrence(anchor, after, zone, rule), expected)
                else:
                    # A phase that misses the window for 60 days lies beyond the oracle.
                    try:
                        self.assertGreaterEqual(next_occurrence(anchor, after, zone, rule), horizon)
                    except CoordinationError:
                        pass


class RecurrenceTransitionTests(unittest.TestCase):
    zone = "America/Chicago"

    def instant(self, value, fold=0):
        return datetime.fromisoformat(value).replace(tzinfo=ZoneInfo(self.zone), fold=fold).timestamp()

    def local(self, timestamp):
        return datetime.fromtimestamp(timestamp, ZoneInfo(self.zone)).isoformat()

    def test_weekly_window_lost_to_a_spring_gap_continues_the_following_week(self):
        rule = {"frequency": "interval", "minutes": 15, "days_of_week": ["sunday"],
                "active_hours": {"start": "02:00", "end": "02:30"}}
        anchor = self.instant("2027-03-07T02:00")
        self.assertEqual(self.local(next_occurrence(anchor, self.instant("2027-03-07T02:15"), self.zone, rule)),
                         "2027-03-21T02:00:00-05:00")

    def test_partial_window_in_repeated_autumn_hour_runs_in_both_instances(self):
        rule = {"frequency": "interval", "minutes": 15, "active_hours": {"start": "01:15", "end": "01:45"}}
        anchor = self.instant("2027-11-06T01:15")
        self.assertEqual(self.local(next_occurrence(anchor, self.instant("2027-11-07T01:30"), self.zone, rule)),
                         "2027-11-07T01:15:00-06:00")

    def test_autumn_change_moving_the_clock_back_into_a_window_reopens_it(self):
        # 00:30-01:45: after 01:45 CDT the clock returns to 01:00 CST, inside the window.
        rule = {"frequency": "interval", "minutes": 15, "active_hours": {"start": "00:30", "end": "01:45"}}
        anchor = self.instant("2027-11-06T00:30")
        self.assertEqual(self.local(next_occurrence(anchor, self.instant("2027-11-07T01:30"), self.zone, rule)),
                         "2027-11-07T01:00:00-06:00")

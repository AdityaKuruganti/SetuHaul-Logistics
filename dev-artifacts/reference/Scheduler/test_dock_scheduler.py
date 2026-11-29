import unittest
from datetime import date, datetime

from dock_scheduler import (ContainerSize as C, DockRequest, DockScheduler,
                            Priority as P, Status)

WH = "WH"
DAY = date(2026, 11, 27)


def at(h, m=0):
    return datetime(2026, 11, 27, h, m)


def req(rid, driver, size, start, goods="GENERAL", prio=P.MEDIUM, slots=None, origin="X", dest=WH):
    return DockRequest(rid, driver, size, prio, origin, dest, start, goods, slots)


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.s = DockScheduler(total_docks=10, warehouse=WH)

    def test_dock_split_70_20_10(self):
        sizes = [d.size for d in self.s.docks]
        self.assertEqual(sizes.count(C.BIG), 7)
        self.assertEqual(sizes.count(C.MEDIUM), 2)
        self.assertEqual(sizes.count(C.SMALL), 1)

    def test_books_requested_time_on_matching_dock(self):
        r = self.s.book(req("a", "d1", C.BIG, at(9)))
        self.assertEqual(r.status, Status.CONFIRMED)
        self.assertEqual(r.booking.dock_id, "B1")
        self.assertEqual(r.booking.start_time, at(9))
        self.assertEqual(r.booking.n_slots, 6)

    def test_perishable_goes_to_reefer_dock_with_R(self):
        r = self.s.book(req("a", "d1", C.BIG, at(9), goods="PERISHABLE"))
        self.assertTrue(r.booking.refrigerated)
        self.assertTrue(all(x["R"] == "R" for x in r.booking.slot_labels()))

    def test_general_goods_avoid_reefer_docks(self):
        r = self.s.book(req("a", "d1", C.BIG, at(9)))
        self.assertFalse(r.booking.refrigerated)

    def test_short_wait_preferred_over_using_reefer_dock(self):
        for i in range(5):  # fill all 5 non-reefer big docks 09:00-09:30
            self.s.book(req(f"a{i}", f"d{i}", C.BIG, at(9), slots=2))
        r = self.s.book(req("x", "dx", C.BIG, at(9)))
        self.assertFalse(r.booking.refrigerated)          # waits 2 slots (score 2) instead of R dock (score 6)
        self.assertEqual(r.booking.start_time, at(9, 30))

    def test_small_uses_own_dock_then_waits_before_moving_up(self):
        a = self.s.book(req("a", "d1", C.SMALL, at(9)))
        b = self.s.book(req("b", "d2", C.SMALL, at(9)))
        self.assertEqual(a.booking.dock_id, "S1")
        self.assertEqual(b.booking.dock_id, "S1")          # waits 2 slots (<8 penalty)
        self.assertEqual(b.booking.start_time, at(9, 30))

    def test_no_overlap_ever(self):
        results = self.s.schedule_batch([req(f"r{i}", f"d{i}", C.MEDIUM, at(9)) for i in range(12)])
        seen = set()
        for r in results:
            if r.booking:
                for x in range(r.booking.start_slot, r.booking.end_slot):
                    key = (r.booking.dock_id, x)
                    self.assertNotIn(key, seen)
                    seen.add(key)

    def test_driver_extension_within_8_slots_is_sequential(self):
        a = self.s.book(req("a", "d1", C.BIG, at(9)))              # 6 slots, ends 10:30
        b = self.s.book(req("b", "d1", C.SMALL, at(10, 30)))       # +2 = 8
        self.assertEqual(b.status, Status.CONFIRMED)
        self.assertEqual(b.booking.dock_id, a.booking.dock_id)
        self.assertEqual(b.booking.start_slot, a.booking.end_slot)

    def test_driver_cannot_exceed_8_slots(self):
        self.s.book(req("a", "d1", C.BIG, at(9)))                  # 6
        r = self.s.book(req("b", "d1", C.MEDIUM, at(10, 30)))      # +4 = 10
        self.assertEqual(r.status, Status.REJECTED)

    def test_non_sequential_request_rejected(self):
        self.s.book(req("a", "d1", C.MEDIUM, at(9)))
        r = self.s.book(req("b", "d1", C.SMALL, at(14)))
        self.assertEqual(r.status, Status.REJECTED)
        self.assertIn("sequential", r.reason)

    def test_single_request_over_8_rejected(self):
        r = self.s.book(req("a", "d1", C.BIG, at(9), slots=9))
        self.assertEqual(r.status, Status.REJECTED)

    def test_high_priority_served_first_in_batch(self):
        low = req("low", "d1", C.SMALL, at(9), prio=P.LOW)
        high = req("high", "d2", C.SMALL, at(9), prio=P.HIGH)
        res = {r.request.request_id: r for r in self.s.schedule_batch([low, high])}
        self.assertEqual(res["high"].booking.start_time, at(9))
        self.assertGreater(res["low"].booking.start_time, at(9))

    def test_waitlist_when_day_full_and_retry_after_cancel(self):
        first = self.s.book(req("a", "d1", C.SMALL, at(21, 30), slots=2))
        # only one small dock; fill the rest of the evening on every compatible dock
        for i, d in enumerate(self.s.docks):
            for slot in range(86, 88):
                d.booked.setdefault((DAY, slot), "BLOCK")
        r = self.s.book(req("b", "d2", C.SMALL, at(21, 30), slots=2))
        self.assertEqual(r.status, Status.WAITLISTED)
        self.s.cancel(first.booking.booking_id)
        for d in self.s.docks:
            for slot in range(86, 88):
                d.booked.pop((DAY, slot), None)
        retried = self.s.retry_waitlist()
        self.assertEqual(retried[0].status, Status.CONFIRMED)

    def test_cancel_frees_slots_and_driver_allowance(self):
        a = self.s.book(req("a", "d1", C.BIG, at(9)))
        self.s.cancel(a.booking.booking_id)
        b = self.s.book(req("b", "d1", C.BIG, at(9)))
        self.assertEqual(b.status, Status.CONFIRMED)
        self.assertEqual(b.booking.dock_id, "B1")

    def test_cannot_cancel_middle_of_sequence(self):
        self.s.book(req("a", "d1", C.SMALL, at(9)))
        b = self.s.book(req("b", "d1", C.SMALL, at(9, 30)))
        self.s.book(req("c", "d1", C.SMALL, at(10)))
        with self.assertRaises(ValueError):
            self.s.cancel(b.booking.booking_id)


if __name__ == "__main__":
    unittest.main()

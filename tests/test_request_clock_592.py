"""kittrial-5bb.592 r5, ruling 2026-12-04T08:39Z option 2: one auth-clock reading per request.

The auth clock (Service._expiry_now -> RecordStore.monotonic_now) commits the high-water mark to SQLite, with an
fsync, whenever it sees a later moment: about 0.18 s a call on goomba, and a page request made two. Now authenticate
takes the moment and the route reuses it.
- (a) a request makes exactly one monotonic_now call;
- (b) the route's expiry decision uses authenticate's moment, though the clock moved between the two;
- (c) two separate requests still advance and persist the floor, as before;
- (d) a blocking wait's passes are not frozen: each pass re-reads the clock for its authority re-check (a reading
  opened afresh per pass), so an item that expires during a long wait is still seen.
"""
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
import http_authority  # noqa: E402
import http_service  # noqa: E402
import test_http_review_fixes as fixes  # noqa: E402


class RequestClock(fixes.Harness):
    def setUp(self):
        super().setUp()
        self.token = self.admin_token()
        self.records = self.service.store.records

    def floor(self):
        with self.records._connection() as connection:
            return http_authority.clock_state(connection).get('high_water')

    def test_a_a_request_makes_one_clock_reading(self):
        real = self.records.monotonic_now
        calls = []
        with mock.patch.object(self.records, 'monotonic_now', side_effect=lambda *a, **k: calls.append(1) or real(*a, **k)):
            answer = self.request('GET', '/v1/agents?limit=20', token=self.token)
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual(1, len(calls))

    def test_b_the_route_decides_on_authenticates_moment(self):
        real = self.records.monotonic_now
        base = real()
        moments = iter([base + 1.0, base + 2.0, base + 3.0, base + 4.0])
        seen = []
        require = http_service.ApiHandler.require

        def spy(handler, ctx, capability, *, moment=None):
            seen.append(moment)
            return require(handler, ctx, capability, moment=moment)
        # Each reading is later than the one before, as if the clock moved between authenticate and the route.
        with mock.patch.object(self.records, 'monotonic_now', side_effect=lambda *a, **k: next(moments)), \
                mock.patch.object(http_service.ApiHandler, 'require', autospec=True, side_effect=spy):
            answer = self.request('GET', '/v1/agents?limit=20', token=self.token)
        self.assertEqual(200, answer.status, answer.data)
        self.assertTrue(seen)
        self.assertEqual({base + 1.0}, set(seen))

    def test_c_separate_requests_still_advance_and_persist_the_floor(self):
        self.assertEqual(200, self.request('GET', '/v1/agents?limit=20', token=self.token).status)
        first = self.floor()
        time.sleep(1.1)
        self.assertEqual(200, self.request('GET', '/v1/agents?limit=20', token=self.token).status)
        second = self.floor()
        self.assertIsNotNone(first)
        self.assertGreater(second, first + 1.0)

    def test_d_a_fresh_reading_is_taken_when_one_is_opened_again(self):
        # The blocking wait opens a reading before each pass; outside a request every call reads the clock.
        real = self.records.monotonic_now
        calls = []
        with mock.patch.object(self.records, 'monotonic_now', side_effect=lambda *a, **k: calls.append(1) or real(*a, **k)):
            self.service._expiry_now(); self.service._expiry_now()
            self.assertEqual(2, len(calls))                      # no request: each call reads
            self.service.begin_request_clock()
            try:
                first = self.service._expiry_now(); again = self.service._expiry_now()
                self.assertEqual(first, again)
                self.assertEqual(3, len(calls))                  # one reading for the request
                self.service.begin_request_clock()               # a wait pass opens a new one
                self.service._expiry_now()
                self.assertEqual(4, len(calls))
            finally:
                self.service.end_request_clock()
            self.service._expiry_now()
            self.assertEqual(5, len(calls))                      # closed: reads again

    def test_d_the_wait_loop_opens_a_reading_before_each_pass(self):
        import inspect
        source = inspect.getsource(http_service.ApiHandler)
        # kittrial-5bb.207 (candidate B as carried): the pass's authority is agent_wait_authority, and the slot release
        # sits under `if key is not None:`. The pin is unchanged: a fresh reading opens before each pass's authority.
        loop = source[source.index('            while pause > 0:'):
                      source.index('        finally:\n            if key is not None:\n                self._wait_slots.release(key)')]
        self.assertLess(loop.index('self.service.begin_request_clock()'), loop.index('self.service.agent_wait_authority('))


if __name__ == '__main__':
    unittest.main()

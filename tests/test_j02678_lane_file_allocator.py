"""jjbp-j02.678 PLAN-678-r7 section 8.2 and 11.8: per-tick shares, the rotation, and the deferral bound.

The properties are checked at the real numbers (H = 2 GiB) for the endpoints, and at scaled numbers
(H scaled, the 1 MiB probe margin scaled with it, the cap at H/2) for the bound, as 11.8 asks.
"""
import random
import unittest

from lanefile import allocator as alloc

GIB = 1024 ** 3
MIB = 1024 ** 2
KIB = 1024
H = 2 * GIB
CAP = 1 * GIB


def names(n):
    return ["acct%02d" % i for i in range(n)]


class Endpoints(unittest.TestCase):
    def test_one_account_gets_the_whole_tick(self):
        self.assertEqual(alloc.allocate_shares(names(1), 0), {"acct00": H})

    def test_nine_accounts_at_the_real_numbers(self):
        shares = alloc.allocate_shares(names(9), 0)
        priority = [a for a in shares if shares[a] == GIB + MIB]
        others = [a for a in shares if shares[a] != GIB + MIB]
        self.assertEqual(len(priority), 1)
        self.assertEqual(len(others), 8)
        self.assertEqual({shares[a] for a in others}, {128 * MIB - 128 * KIB})   # 134,086,656 bytes
        self.assertEqual(sum(shares.values()), H)

    def test_the_priority_share_covers_the_cap_and_its_probe_byte(self):
        shares = alloc.allocate_shares(names(9), 0)
        self.assertGreaterEqual(max(shares.values()), CAP + 1)

    def test_a_non_priority_share_is_the_floor_of_the_pool_over_p_minus_one(self):
        for p in (2, 3, 7, 9, 50):
            shares = alloc.allocate_shares(names(p), 0)
            pool = H // 2 - MIB
            non_priority = sorted(set(shares.values()))[0]
            self.assertEqual(non_priority, pool // (p - 1))


class Rotation(unittest.TestCase):
    def test_the_priority_account_advances_one_per_tick_and_visits_each_once_in_p_ticks(self):
        for p in (2, 3, 9, 50):
            seen = []
            for tick in range(p):
                shares = alloc.allocate_shares(names(p), tick)
                seen.append(max(shares, key=shares.get))
            self.assertEqual(sorted(seen), sorted(names(p)), p)

    def test_shares_sum_to_exactly_h_for_every_p_and_every_tick(self):
        for p in range(1, 51):
            for tick in (0, 1, p, 137):
                shares = alloc.allocate_shares(names(p), tick)
                self.assertEqual(sum(shares.values()), H, (p, tick))
                self.assertEqual(len(shares), p)


class Bound(unittest.TestCase):
    """11.8: a candidate of size at most the cap completes within (k + 1) x P ticks, where k is the number
    of older candidates of the same account ahead of it. Simulated at scaled numbers."""

    def simulate(self, p, seed):
        scale = 1 << 16                       # H = 2 GiB / scale; the margin and the cap scale with it
        h, cap, margin = H // scale, (H // 2) // scale, MIB // scale
        rng = random.Random(seed)
        queues = {a: [] for a in names(p)}
        for a in queues:
            for i in range(rng.randint(1, 4)):
                queues[a].append(("%s-%d" % (a, i), rng.randint(0, cap)))
        arrivals = {}
        tick = 0
        limit = 50 * p * 4
        while any(queues.values()) and tick < limit:
            shares = alloc.allocate_shares(names(p), tick, total=h, margin=margin)
            for a in names(p):
                remaining = shares[a]
                queue = queues[a]
                while queue:
                    name, size = queue[0]
                    if remaining < size + 1:            # a candidate completes iff size + 1 bytes remain
                        break
                    remaining -= size + 1
                    queue.pop(0)
                    arrivals[name] = (tick, size)
                    remaining += 1                      # the probe byte is refunded when EOF is seen
            tick += 1
        self.assertFalse(any(queues.values()), "a candidate never completed")
        return arrivals, p

    def test_every_candidate_completes_within_k_plus_one_times_p_ticks(self):
        for seed in range(25):
            for p in (1, 2, 3, 7, 12):
                arrivals, p_used = self.simulate(p, seed)
                for name, (done_tick, size) in arrivals.items():
                    account, _, index = name.rpartition("-")
                    k = int(index)
                    self.assertLessEqual(done_tick, (k + 1) * p_used - 1, (name, seed, p))   # ticks count from 0


class Refusals(unittest.TestCase):
    def test_zero_accounts_has_no_shares(self):
        self.assertEqual(alloc.allocate_shares([], 0), {})


if __name__ == "__main__":
    unittest.main()

"""Per-tick byte shares for the accounts (jjbp-j02.678 PLAN-678-r7 section 8.2).

H = 2 GiB per tick. P = the accounts with at least one active registration. One account, the one at
the rotating cursor (tick mod P, over the sorted names), gets the priority share H/2 + 1 MiB + R; the
others get floor((H/2 - 1 MiB) / (P - 1)) each, where R is the integer remainder given to the priority
account. The 1 MiB is the EOF probe margin of 4.3 step 4, so a file of exactly the 1 GiB cap completes on
a priority turn. The shares always sum to H exactly.
"""

H_BYTES = 2 * 1024 ** 3
MIB = 1024 ** 2


def allocate_shares(accounts, tick, *, total=H_BYTES, margin=MIB):
    names = sorted(accounts)
    p = len(names)
    if p == 0:
        return {}
    if p == 1:
        return {names[0]: total}
    half = total // 2
    pool = half - margin
    non_priority = pool // (p - 1)
    remainder = pool - (p - 1) * non_priority
    priority = half + margin + remainder
    cursor = tick % p
    return {name: (priority if index == cursor else non_priority) for index, name in enumerate(names)}

"""Mutants for kittrial-3czk. Run from the repository root: python3 tests/wake_damaged_3czk_mutants.py

As tests/wake_followups_mutants.py, whose runner this uses: one process at a time in a temporary copy, and a mutant is
killed only when the test class named beside it fails by assertion with no error. Arguments: names of single mutants.
"""
import sys

import wake_followups_mutants as runner

MODULE = 'tests.test_wake_damaged_3czk'
# test class, name, file, exact text, replacement
MUTANTS = (
    ('NothingIsLost', '1-the-feed-writes-back-what-it-could-read', 'http_service.py',
     "                if bindings and not damaged:\n", "                if bindings:\n"),
    ('DamageTable', '1-the-enrollment-write-writes-back-what-it-could-read', 'http_auth.py',
     "        if wake_delivery.enrollments_damaged(block):\n", '        if False:\n'),
    ('NothingIsLost', '1-the-feed-looks-only-before-the-read', 'http_service.py',
     "            damaged = damaged or self._wake_enrollments_damaged()\n", ''),
    ('NothingIsLost', '2-requests-of-the-unreadable-are-withdrawn', 'http_service.py',
     "                    queue.withdraw_unbound(bound)\n",
     "                    queue.withdraw_unbound(bound)\n"
     "                if bindings and damaged:\n"
     "                    queue.withdraw_unbound({(entry['project'], entry['recipient'])\n"
     "                                            for entry in self.service.live_wake_enrollments().values()})\n"),
    ('NothingIsLost', '2-an-owed-read-marks-no-carrier', 'http_service.py',
     "        if self._wake_enrollments_damaged():\n            # Whether", "        if False:\n            # Whether"),
    ('DamageTable', '3-the-feed-says-complete', 'http_service.py',
     "len(offers) <= 50 and not damaged)", "len(offers) <= 50)"),
    ('DamageTable', '3-the-feed-names-no-error', 'http_service.py',
     "**({'wake_error': wake_delivery.ENROLLMENTS_DAMAGED} if damaged else {})}", '}'),
    ('NothingIsLost', '3-the-idle-reply-is-reused', 'http_service.py',
     "            elif start and not damaged and idle_key in idle_feeds:\n",
     "            elif start and idle_key in idle_feeds:\n"),
    ('DamageTable', '3-an-empty-damaged-block-is-no-wakes', 'http_service.py',
     "block = self.service.state.get('wake_enrollments', {})\n",
     "block = self.service.state.get('wake_enrollments') or {}\n"),
    ('DamageTable', '4-an-empty-damaged-block-is-replaced', 'http_auth.py',
     "        block = self.state.get('wake_enrollments', {})\n",
     "        block = self.state.get('wake_enrollments') or {}\n"),
    ('RightsComeFirst', '4-damage-is-named-before-the-rights', 'http_auth.py',
     "        block = self.state.get('wake_enrollments', {})\n",
     "        block = self.state.get('wake_enrollments', {})\n"
     "        if wake_delivery.enrollments_damaged(block):\n"
     "            raise HttpError(503, 'unavailable', wake_delivery.ENROLLMENTS_DAMAGED)\n"),
    ('RightsComeFirst', '4-a-damaged-entry-has-no-owner', 'http_auth.py',
     "holder = old.get('owner') if isinstance(old, dict) else None\n",
     "holder = old.get('owner') if wake_delivery.sound_enrollment(old) else None\n"),
    # test_wake_followups killed this one until the owed step of the same read began to name an error of its own.
    ('NothingIsLost', 'R665-60-no-error-named', 'http_service.py',
     "body.update(complete=False, wake_error='Wake enrollment store is damaged')", 'body.update(complete=False)'),
    ('DamageTable', '5-owed-names-no-error', 'http_service.py',
     "                body['wake_error'] = wake_delivery.ENROLLMENTS_DAMAGED\n", '                pass\n'),
    ('DamageTable', '6-an-unknown-request-is-told-apart', 'http_service.py',
     "old['recipient'] not in start:\n                    raise not_yours()\n",
     "old['recipient'] not in start:\n"
     "                    raise not_yours() if old else not_found('Wake request not found')\n"),
    ('DamageTable', '6-any-damage-stops-every-step', 'http_service.py',
     "old['recipient'] not in start:\n", "old['recipient'] not in start or damaged:\n"),
    ('RightsComeFirst', '6-a-step-names-the-damage-before-the-rights', 'http_service.py',
     "        project = ctx.params['pid']\n        self._carrier_gate(ctx)\n        with self.service.store.lock:\n",
     "        project = ctx.params['pid']\n        if step and self._wake_enrollments_damaged():\n"
     "            raise HttpError(503, 'unavailable', 'damaged')\n"
     "        self._carrier_gate(ctx)\n        with self.service.store.lock:\n"),
    ('DamageTable', '6-a-step-says-not-found', 'http_service.py',
     "            if damaged:\n                return HttpError(503",
     "            if False:\n                return HttpError(503"),
    ('OneRule', '6-live-enrollments-trust-the-entries', 'http_auth.py',
     "wake_delivery.sound_enrollments(self.state.get('wake_enrollments')).items()\n",
     "(self.state.get('wake_enrollments') or {}).items()\n"),
    ('DamageTable', '6-the-carrier-trusts-the-entries', 'http_service.py',
     "        sound = wake_delivery.sound_enrollments(self.service.state.get('wake_enrollments'))\n",
     "        sound = self.service.state.get('wake_enrollments') or {}\n"),
    ('EndpointReader', '6-the-endpoint-trusts-the-block', 'endpoint.py',
     "        held = wake_delivery.sound_enrollments(enrollments).get(wake_key)\n",
     "        held = (enrollments or {}).get(wake_key)\n"),
    ('EndpointReader', '6-the-endpoint-says-no-longer-current', 'endpoint.py',
     "        if held is None and wake_delivery.enrollments_damaged(enrollments):\n", '        if False:\n'),
    ('AMarkIsClearedOnlyByItsOwnDelivery', '8-a-mark-goes-for-any-recipient', 'http_service.py',
     "            if (crossing.get('project') == project and crossing.get('recipient') == actor\n"
     "                    and crossing.get('active') and crossing.get('delivered')):\n",
     "            if (crossing.get('project') == project\n"
     "                    and crossing.get('active') and crossing.get('delivered')):\n"),
    ('AMarkIsClearedOnlyByItsOwnDelivery', '8-a-mark-goes-without-a-delivery', 'http_service.py',
     "and crossing.get('active') and crossing.get('delivered')):\n                delivery_result(",
     "and crossing.get('active')):\n                delivery_result("),
)


def main(names):
    unknown = set(names) - {name for _, name, *_ in MUTANTS}
    if unknown:
        raise SystemExit('no such mutant: %s' % sorted(unknown))
    failed = 0
    for group in dict.fromkeys(entry[0] for entry in MUTANTS):
        runner.MODULE = '%s.%s' % (MODULE, group)
        runner.MUTANTS = [entry[1:] for entry in MUTANTS if entry[0] == group and (not names or entry[1] in names)]
        if runner.MUTANTS:
            print('-- %s' % group, flush=True)
            failed |= runner.main()
    return failed


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))

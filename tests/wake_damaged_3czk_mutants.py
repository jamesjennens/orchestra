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
    ('DamageStopsTheReconciliation', '2-an-owed-read-marks-no-carrier', 'http_service.py',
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
     "holder = old.get('owner') if wake_delivery.sound_enrollment(key, old) else None\n"),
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
     "        sound = wake_delivery.sound_enrollments(self.service.state.get('wake_enrollments'))\n"
     "        return {entry['recipient']: entry for entry in sound.values()\n"
     "                if entry['project'] == project and entry['carrier']",
     "        sound = self.service.state.get('wake_enrollments') or {}\n"
     "        return {entry['recipient']: entry for entry in sound.values()\n"
     "                if entry['project'] == project and entry['carrier']"),
    ('EndpointReader', '6-the-endpoint-trusts-the-block', 'endpoint.py',
     "        held = wake_delivery.sound_enrollments(enrollments).get(wake_key)\n",
     "        held = (enrollments or {}).get(wake_key)\n"),
    ('EndpointReader', '6-the-endpoint-says-no-longer-current', 'endpoint.py',
     "        if held is None and wake_delivery.enrollments_damaged(enrollments):\n", '        if False:\n'),
    # round 2, the outside review
    ('ReconcileKeepsTheDamage', 'H1-a-reconcile-carries-into-a-damaged-block', 'http_auth.py',
     "            if wake_delivery.enrollments_damaged(theirs.get('wake_enrollments', {})) else ())\n",
     "            if False else ())\n"),
    ('ReconcileKeepsTheDamage', 'H1-a-reconcile-carries-the-requests', 'http_auth.py',
     "    kept = (('wake_enrollments', 'wake_ended_enrollments') + wake_delivery.STORE_FIELDS\n",
     "    kept = (('wake_enrollments', 'wake_ended_enrollments')\n"),
    ('ReconcileKeepsTheDamage', 'H1-a-reconcile-carries-the-ended-ones', 'http_auth.py',
     "    kept = (('wake_enrollments', 'wake_ended_enrollments') + ", "    kept = (('wake_enrollments',) + "),
    ('ReconcileKeepsTheDamage', 'H1-a-dropped-wake-field-is-not-named', 'http_auth.py',
     "        if key in kept:\n            if old != new:\n", "        if key in kept:\n            if False:\n"),
    ('ReconcileKeepsTheDamage', 'H1-a-sound-block-is-not-reconciled', 'http_auth.py',
     "            if wake_delivery.enrollments_damaged(theirs.get('wake_enrollments', {})) else ())\n",
     "            if True else ())\n"),
    ('DamageTable', 'H2-any-kind-is-sound', 'wake_delivery.py',
     "            and entry.get('kind') in ENROLLMENT_KINDS\n", "            and isinstance(entry.get('kind'), str)\n"),
    ('DamageTable', 'H2-an-empty-field-is-sound', 'wake_delivery.py',
     "isinstance(entry.get(field), str) and entry[field]\n", "isinstance(entry.get(field), str)\n"),
    ('RightsComeFirst', 'H2-a-field-that-is-no-string-is-sound', 'wake_delivery.py',
     "isinstance(entry.get(field), str) and entry[field]\n", "entry.get(field)\n"),
    ('DamageTable', 'H2-an-inbox-entry-needs-no-uid', 'wake_delivery.py',
     "            and (entry['kind'] != 'inbox' or inbox_uid(entry.get('unix_uid')))\n", ''),
    ('DamageTable', 'H2-any-number-is-a-uid', 'wake_delivery.py',
     "    return type(uid) is int and uid in INBOX_UIDS\n", "    return type(uid) is int\n"),
    ('SoundStoreIsUnchanged', 'H2-root-is-a-uid', 'wake_delivery.py',
     "INBOX_UIDS = range(1, ", "INBOX_UIDS = range(0, "),
    ('SoundStoreIsUnchanged', 'H2-the-last-uid-is-none', 'wake_delivery.py', "2147483647 + 1)", "2147483647)"),
    ('DamageTable', 'H2-any-key-will-do', 'wake_delivery.py',
     "            and key == identity(entry['project'], entry['recipient'], 'enrollment', None, 'recipient'))\n",
     "            and isinstance(key, str))\n"),
    ('OneRule', 'H2-the-own-bindings-trust-the-entries', 'http_service.py',
     "        sound = wake_delivery.sound_enrollments(self.service.state.get('wake_enrollments'))\n"
     "        return {entry['recipient']: entry for entry in sound.values()\n"
     "                if entry['project'] == project and entry['owner']",
     "        sound = self.service.state.get('wake_enrollments') or {}\n"
     "        return {entry['recipient']: entry for entry in sound.values()\n"
     "                if entry['project'] == project and entry['owner']"),
    ('RightsComeFirst', 'H2-an-empty-owner-is-another-owner', 'http_auth.py',
     "holder not in ('', principal.user_id)", "holder != principal.user_id"),
    ('DamageStopsTheReconciliation', 'M1-attention-looks-only-before-the-read', 'http_service.py',
     "        with self.service.store.lock:\n"
     "            wakes_damaged = wakes_damaged or self._wake_enrollments_damaged()\n", ''),
    ('DamageStopsTheReconciliation', 'M1-only-for-a-caller-with-wakes', 'http_service.py',
     "            wakes_damaged = wakes_damaged or self._wake_enrollments_damaged()\n",
     "            wakes_damaged = wakes_damaged or include_wakes and self._wake_enrollments_damaged()\n"),
    ('CarrierGoesOn', 'M2-one-refused-outcome-ends-the-pass', 'wake_delivery.py',
     "                    refused = refused or error\n                    continue\n", "                    raise\n"),
    ('CarrierGoesOn', 'M2-a-refused-outcome-is-forgotten', 'wake_delivery.py',
     "                    refused = refused or error\n                    continue\n",
     "                    refused = refused or error\n"),
    ('CarrierGoesOn', 'M2-an-unreported-wake-is-delivered-again', 'wake_delivery.py',
     "            if key in self.unreported:\n                continue",
     "            if False:\n                continue"),
    ('CarrierGoesOn', 'M2-every-status-goes-on', 'wake_delivery.py',
     "                if error.status == 503:\n                    # The",
     "                if error.status >= 500:\n                    # The"),
    ('CarrierGoesOn', 'M2-the-line-comes-at-each-pass', 'tools/wake_carrier.py', "            told.add(name)\n", ''),
    ('CarrierGoesOn', 'M2-the-end-is-not-said', 'tools/wake_carrier.py', "            tell(over)\n", ''),
    ('CarrierGoesOn', 'M2-the-first-refusal-is-not-said', 'wake_delivery.py',
     "                    self.outcome_error = self.refusal(error)\n", '                    pass\n'),
    ('CarrierGoesOn', 'M2-the-text-is-raw', 'tools/wake_carrier.py',
     "    return server_text(' '.join(text.split())[:200]).encode('ascii', 'backslashreplace').decode('ascii')\n",
     "    return ' '.join(text.split())[:200]\n"),
    ('CarrierGoesOn', 'M2-the-credential-is-written', 'tools/wake_carrier.py',
     "        foreground(carrier, secret=config['token'])\n", "        foreground(carrier)\n"),
    ('OnlyAMissingFcntlSkips', 'L3-any-missing-module-skips', 'tests/test_owed_r2_664.py',
     "    if error.name != 'fcntl' and sys.modules.get('endpoint', error) is not None:  # None: a test blocks it\n"
     "        raise\n", ''),
    ('OnlyAMissingFcntlSkips', 'L3-a-missing-endpoint-skips', 'tests/test_owed_r2_664.py',
     "sys.modules.get('endpoint', error) is not None:", "error.name != 'endpoint':"),
    ('OnlyAMissingFcntlSkips', 'L3-a-blocked-endpoint-raises', 'tests/test_owed_r2_664.py',
     " and sys.modules.get('endpoint', error) is not None:", ':'),
    # round 3
    ('DamageTable', 'owed-stays-complete', 'http_service.py',
     "                body['complete'] = False\n                body['wake_error'] = ",
     "                body['wake_error'] = "),
    ('OwedIsIncomplete', 'owed-looks-only-at-the-end', 'http_service.py',
     "            enrollments_damaged = enrollments_damaged or self._wake_enrollments_damaged()\n"
     "            if enrollments_damaged:\n",
     "            enrollments_damaged = self._wake_enrollments_damaged()\n            if enrollments_damaged:\n"),
    ('OwedIsIncomplete', 'owed-does-not-look-at-the-start', 'http_service.py',
     "            enrollments_damaged = self._wake_enrollments_damaged()\n        for project in projects",
     "            enrollments_damaged = False\n        for project in projects"),
    ('DamageStopsTheReconciliation', 'owed-does-not-look-beside-a-project', 'http_service.py',
     "                    enrollments_damaged = enrollments_damaged or self._wake_enrollments_damaged()\n", ''),
    ('OwedIsIncomplete', 'owed-does-not-look-at-the-end', 'http_service.py',
     "            enrollments_damaged = enrollments_damaged or self._wake_enrollments_damaged()\n"
     "            if enrollments_damaged:\n",
     "            if enrollments_damaged:\n"),
    ('OwedIsIncomplete', 'owed-is-incomplete-for-every-wake-error', 'http_service.py',
     "            body['wake_error'] = 'Owed reconciliation is unavailable'\n",
     "            body['wake_error'] = 'Owed reconciliation is unavailable'\n            body['complete'] = False\n"),
    ('ReconcileNamesWhatItDropped', 'the-wake-fields-are-cut-off', 'http_auth.py',
     "    names = first + sorted(name for name in dropped if name not in first)\n", "    names = sorted(dropped)\n"),
    ('ReconcileNamesWhatItDropped', 'the-counts-are-cut-off', 'http_auth.py',
     "        if count == 0 or len(head + listed + tail) <= limit:\n            return head + listed + tail\n",
     "        if True:\n            return (head + listed + tail)[:limit]\n"),
    ('ReconcileNamesWhatItDropped', 'the-others-are-in-no-order', 'http_auth.py',
     "    names = first + sorted(name for name in dropped if name not in first)\n",
     "    names = first + [name for name in dropped if name not in first]\n"),
    ('ReconcileNamesWhatItDropped', 'what-is-left-out-is-not-said', 'http_auth.py',
     "(['...'] if count < len(names) else [])", "[]"),
    ('CarrierGoesOn', 'new-offers-without-a-bound', 'wake_delivery.py',
     "            if self.full:\n                break ", "            if False:\n                break "),
    ('CarrierGoesOn', 'the-bound-counts-one-too-many', 'wake_delivery.py',
     "owed >= MAX_UNREPORTED", "owed > MAX_UNREPORTED"),
    ('CarrierGoesOn', 'the-bound-stops-the-retries', 'wake_delivery.py',
     "        for key, receipt in list(self.unreported.items()):\n",
     "        for key, receipt in [] if self.full else list(self.unreported.items()):\n"),
    ('CarrierGoesOn', 'a-full-carrier-says-nothing', 'tools/wake_carrier.py',
     "                for stopped in carrier.claim_changes:\n", "                for stopped in ():\n"),
    ('CarrierGoesOn', 'an-empty-refusal-is-none', 'wake_delivery.py',
     "        return str(error.message or '').strip() or 'the service gave no reason'\n",
     "        return error.message\n"),
    # round 4
    ('DamageStopsTheReconciliation', 'reconcile-after-damage', 'http_service.py',
     "                    if reconcile_view is not None and not enrollments_damaged:\n",
     "                    if reconcile_view is not None:\n"),
    ('DamageStopsTheReconciliation', 'the-lookup-forgets-damage', 'http_service.py',
     "                if self._wake_enrollments_damaged():\n"
     "                    raise wake_delivery.EnrollmentsDamaged()\n", ''),
    ('DamageStopsTheReconciliation', 'owed-takes-a-damaged-lookup-for-any-error', 'http_service.py',
     "                    except wake_delivery.EnrollmentsDamaged:\n                        enrollments_damaged = True\n",
     ''),
    ('DamageStopsTheReconciliation', 'attention-takes-damage-for-any-error', 'http_service.py',
     "            except wake_delivery.EnrollmentsDamaged:\n                raise\n", ''),
    ('DamageStopsTheReconciliation', 'attention-reconciles-after-damage', 'http_service.py',
     "            if wakes_damaged:\n                break ", "            if False:\n                break "),
    ('CarrierGoesOn', 'only-the-end-of-the-pass-is-told', 'wake_delivery.py',
     "            if self.full and not self.stopped:\n                self.stopped = True\n"
     "                self.claim_changes.append(self.full)\n",
     "            self.claim_changes = [self.full] if self.full else [None]\n"),
    ('CarrierGoesOn', 'room-alone-is-said', 'wake_delivery.py',
     "        self.outcome_error = refused and self.refusal(refused)\n",
     "        self.outcome_error = refused and self.refusal(refused)\n"
     "        if self.stopped and not self.full:\n            self.stopped = False\n"
     "            self.claim_changes.append(None)\n"),
    ('CarrierGoesOn', 'an-error-loses-the-stop', 'wake_delivery.py',
     "        try:\n            return self._pass()\n        finally:\n",
     "        delay = self._pass()\n        try:\n            return delay\n        finally:\n"),
    ('CarrierGoesOn', 'an-error-that-ends-the-carrier-loses-the-lines', 'tools/wake_carrier.py',
     "            try:\n                delay = carrier.pass_once()\n            finally:\n",
     "            try:\n                delay = carrier.pass_once()\n            except HttpApiError as error:\n"
     "                if error.status in (401, 403, 404):\n                    raise\n            if True:\n"),
    # those of the review that survived, or ended in an error
    ('SoundStoreIsUnchanged', 'AGY-2-bool-unix-uid-is-sound', 'wake_delivery.py',
     "    return type(uid) is int and", "    return isinstance(uid, (int, bool)) and"),
    ('NothingIsLost', 'AGY-4-feed-writes-back-on-mid-read-repair', 'http_service.py',
     "                if bindings and not damaged:\n",
     "                if bindings and not self._wake_enrollments_damaged():\n"),
    ('RightsComeFirst', 'AGY-5-a-non-string-owner-is-another-owner', 'http_auth.py',
     "(isinstance(holder, str) and holder not in ('', principal.user_id))",
     "(holder is not None and holder not in ('', principal.user_id))"),
    ('NothingIsLost', 'AGY-6-a-step-says-not-found-at-its-second-look', 'http_service.py',
     "                if row is None or row['recipient'] not in bindings or row['project'] != project:\n"
     "                    raise not_yours()\n",
     "                if row is None or row['recipient'] not in bindings or row['project'] != project:\n"
     "                    raise not_found('Wake request not found')\n"),
    ('EndpointReader', 'AGY-8-endpoint-rejects-a-sound-entry-beside-damage', 'endpoint.py',
     "        if held is None and wake_delivery.enrollments_damaged(enrollments):\n",
     "        if wake_delivery.enrollments_damaged(enrollments):\n"),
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

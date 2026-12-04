"""kittrial-5bb.518: the AGENT.md the set-up page writes carries a version, and its text cannot change without a bump.

The first line of the file is ``AGENT.md version N (task)``. ``GET /v1/agents/me`` answers the N the server knows
(``agent_md.version``) so an agent with an older file can tell. The hash below pins the text of every variant the
page writes; changing any word of AGENT.md changes the hash, and this test then fails until the version is raised
(web/js/agentSetup.js AGENT_MD_VERSION_LINE and http_service.ApiHandler.AGENT_MD_VERSION) and the new pin is added.
"""
import hashlib
import re
import sys
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))
sys.path.insert(0, str(KIT / 'tests'))
import http_service
import test_coordinator_agent_md as md

#: AGENT.md version -> sha256 of the four texts the page writes for the fixed payload below, in order
#: (worker, worker with certificate, coordinator, coordinator with certificate), each ended by a NUL.
#: Candidate 1112a: version 2 first ships with this candidate, so its pin is the text as integrated (with .521/.541,
#: .550 and .559), not the text on .518's own base (01c340cc...), which was never on main.
PINS = {
    2: '1eeed6d71b17d7e6fe6230e1aa52f8138da23118fe6964d1bb90a9af00c8acd1',
    3: '0bb74d99cc65af1ecd0b146d923eb9ce1173d434a0b44b52ac1d5163cbff8ee2',
    #: Version 4 (kittrial-5bb.588 r3, on .598's version 3): the coordinator's nudge rule names waiting-on-own-job
    #: among the declared waits.
    4: '06ed4196fc735e5cd800df34ffb0b471bdb20fb628556b2b4ad090690fa8fd7a',
    #: Version 5 (kittrial-5bb.656): adds wokenExternally option for No Bridge agents (omits watch loops and Bridge
    #: tool hints; adds batched curl -K reads and wake-is-trigger guidance).
    5: '337e55e36ffcd71348c04f7e7895b478b24b480b53a34d7ebc7c1127651110f7',
}


class VersionTests(md.CoordinatorGuideTests):

    def texts(self):
        worker = self.guides('[]')
        coordinator = self.guides("[{ project: 'alpha', effective: true }]")
        return [worker['guide'], worker['cert'], coordinator['guide'], coordinator['cert']]

    def test_the_first_line_is_the_version_line_and_the_server_knows_the_same_version(self):
        for text in self.texts():
            first = text.split('\n', 1)[0]
            self.assertEqual('AGENT.md version 5 (kittrial-5bb.656)', first)
            self.assertTrue(text.split('\n')[1].startswith('# '))
            found = int(re.fullmatch(r'AGENT\.md version (\d+) \(kittrial-5bb\.\d+\)', first).group(1))
            self.assertEqual(http_service.ApiHandler.AGENT_MD_VERSION, found)

    def test_the_text_cannot_change_without_a_version_bump(self):
        texts = self.texts()
        version = int(re.match(r'AGENT\.md version (\d+) ', texts[0]).group(1))
        digest = hashlib.sha256(''.join(text + '\0' for text in texts).encode('utf-8')).hexdigest()
        self.assertIn(version, PINS, 'a new AGENT.md version needs its pin: %s' % digest)
        self.assertEqual(PINS[version], digest,
                         'AGENT.md text changed without a version bump (raise AGENT_MD_VERSION_LINE and '
                         'ApiHandler.AGENT_MD_VERSION, then pin %s under the new version)' % digest)

    def test_rule_nine_says_the_setting_and_that_the_server_is_authoritative(self):
        step = self.guides("[{ project: 'alpha', effective: true }]")['steps'][8]
        for text in ("depends on the project's agent_approval setting (GET /v1/projects/PROJECT answers it, and so "
                     "does approval_permission in the brief): by-agent lets you, by-person needs another party.",
                     "Your owner's server may be newer than this file. Where a read answers approval_permission, "
                     "it is authoritative."):
            self.assertIn(text, step)

    def test_woken_externally_no_bridge_has_no_watch_loop_no_bridge_tools_and_batched_reads(self):
        """kittrial-5bb.656: No Bridge + wokenExternally omits watch loops and #orchestra tools,
        includes PowerShell 5.1 batched reads (using return, never exit) and wake-is-trigger guidance,
        while leaving default No Bridge (wokenExternally: false) with its 60-second watch."""
        import json
        import shutil
        import subprocess
        node = shutil.which('node')
        if not node:
            self.skipTest('node is not installed')
        script = (
            "const m = await import(process.argv[1]);\n"
            "const w = m.secretlessPayload({agent:{id:'a1',name:'Office Bot',owner_display_name:'Jo',projects:['alpha']},"
            "setup:{config:{server_url:'https://office.example:7443',agent_id:'a1',projects:['alpha'],name:'Office Bot'}}});\n"
            "const c = m.secretlessPayload({agent:{id:'a2',name:'Office Coord',owner_display_name:'Jo',projects:['alpha'],"
            "coordinates:[{project:'alpha',effective:true}]},"
            "setup:{config:{server_url:'https://office.example:7443',agent_id:'a2',projects:['alpha'],name:'Office Coord'}}});\n"
            "console.log(JSON.stringify({\n"
            "  workerWatch: m.agentGuide(w, {hasCertificate:true, bridge:false}),\n"
            "  workerExt: m.agentGuide(w, {hasCertificate:true, bridge:false, wokenExternally:true}),\n"
            "  coordExt: m.agentGuide(c, {hasCertificate:true, bridge:false, wokenExternally:true}),\n"
            "  setupPromptExt: m.setupPrompt(w, {bridge:false, wokenExternally:true}),\n"
            "}));\n"
        )
        out = subprocess.check_output(
            [node, '--input-type=module', '-e', script, (KIT / 'web' / 'js' / 'agentSetup.js').as_uri()],
            text=True, encoding='utf-8',
        )
        got = json.loads(out)
        # Default No Bridge keeps the 60s watch loop intact.
        self.assertIn('## Waiting for work (without Orchestra Bridge)', got['workerWatch'])
        self.assertIn('Never end the turn idle without a watch running', got['workerWatch'])
        # Externally woken worker: no watch loop, no #orchestra / orchestra_* tool mentions, batched reads with return.
        w_ext = got['workerExt']
        self.assertNotIn('## Waiting for work (without Orchestra Bridge)', w_ext)
        self.assertNotIn('Never end the turn idle without a watch running', w_ext)
        self.assertNotIn('#orchestra', w_ext)
        self.assertNotIn('orchestra_files_list', w_ext)
        self.assertNotIn('orchestra_checkpoint', w_ext)
        self.assertNotIn('exit $LASTEXITCODE', w_ext)
        self.assertIn('if ($LASTEXITCODE -ne 0) { return }', w_ext)
        self.assertIn('=== GUIDANCE', w_ext)
        self.assertIn('=== NEXT ===', w_ext)
        self.assertIn('=== BRIEF ===', w_ext)
        self.assertIn('=== HISTORY ===', w_ext)
        self.assertIn('Never poll in a loop', w_ext)
        self.assertIn('the wake is the trigger', w_ext)
        # Externally woken coordinator: no coordinatorWaitLoop, no 2-minute notes poll, no #orchestra tools.
        c_ext = got['coordExt']
        self.assertNotIn('timeout=50', c_ext)
        self.assertNotIn('GET /v1/me/notes every 2 minutes', c_ext)
        self.assertNotIn('#orchestra', c_ext)
        self.assertNotIn('orchestra_files_list', c_ext)
        self.assertNotIn('exit $LASTEXITCODE', c_ext)
        self.assertIn('if ($LASTEXITCODE -ne 0) { return }', c_ext)
        self.assertIn('Never poll in a loop', c_ext)
        # setupPrompt threads wokenExternally through.
        self.assertNotIn('Never end the turn idle without a watch running', got['setupPromptExt'])
        self.assertIn('Never poll in a loop', got['setupPromptExt'])


# The base class's own tests are run by test_coordinator_agent_md; this module runs only its own.
for _name in [n for n in dir(md.CoordinatorGuideTests) if n.startswith('test_')]:
    if _name not in VersionTests.__dict__:
        setattr(VersionTests, _name, None)

if __name__ == '__main__':
    unittest.main()

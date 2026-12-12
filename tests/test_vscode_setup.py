"""kittrial-5bb.203 reviews 01a12408 and 01a12488: the certificate route, the fingerprint and the prompt.

Three surfaces:

* the service's own public leaf certificate at ``GET /v1/service/certificate``, served without a
  log-in by an https service that was given a certificate, with nothing served by a plain-http
  one, and never anything but what the TLS handshake presents first: the answer is taken from one
  in-memory handshake against the loaded ``ssl.SSLContext`` (review 01a12488, items 1 and 2), so the
  ``--cert`` file is not read a second time and no armour is pattern-matched. A combined key-and-
  certificate PEM, a chain, a 64 MB file, an ``openssl x509 -text`` dump, a ``TRUSTED CERTIFICATE``
  or ``X509 CERTIFICATE`` label, an old certificate kept above the real one, a block-like comment and
  a key's DER inside ``CERTIFICATE`` armour all leave the answer exactly the handshake's first
  certificate -- and a context the handshake cannot be made against answers 404, never 500;
* the My agents dialog's set-up prompt (``web/js/agentSetup.js``): the two files in
  ``.orchestra/``, the ``# server = ADDRESS`` (and fingerprint) lines written into the credential
  file's own content, idempotently, under ``umask 077`` in a subshell (review 01a12488, item 3),
  and NO ``.vscode/settings.json`` and no certificate file (item 2: the extension's own
  "Orchestra Bridge: Set up" writes the settings from that address);
* the fingerprint in the dialog and the docs: what comparing it proves and what it does not.

The fingerprint is checked against ``openssl x509 -noout -fingerprint -sha256`` where openssl
exists, because the point of the string is that a person compares it with what the extension
shows. The JavaScript is run under node where node is installed; the static checks carry the same
rules where it is not.
"""
import base64
import hashlib
import http.client
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import http_service  # noqa: E402
from http_auth import Service, Store  # noqa: E402
from http_service import (certificate_fingerprint, create_server,  # noqa: E402
                          service_certificate_pem)
from test_office_listener import OPENSSL, self_signed  # noqa: E402
from test_http_service import unique_dir  # noqa: E402
from test_http_web import WEB, run_node_module  # noqa: E402

SETUP_JS = WEB / 'js' / 'agentSetup.js'
AGENTS_JS = WEB / 'js' / 'views' / 'agents.js'
API_JS = WEB / 'js' / 'api.js'
ADMIN, PASSWORD = 'root-admin', 'correct horse battery staple 1'
BASH = shutil.which('bash')
POWERSHELL = shutil.which('pwsh') or shutil.which('powershell')
ONE_MIB = 1 << 20

#: A throwaway pair of blocks, for the tests that never reach a socket. Not a certificate.
SAMPLE_PEM = ('-----BEGIN CERTIFICATE-----\n'
              + base64.b64encode(b'not a real certificate').decode()
              + '\n-----END CERTIFICATE-----\n')
#: A comment whose own text looks like the start of a block, before the real one: the reviewer's
#: variant (k). The first match is not base64, so no leaf can be produced from it.
BLOCK_LIKE_COMMENT = ('# example: -----BEGIN CERTIFICATE-----\n'
                      'not base64 !!\n'
                      '-----END CERTIFICATE-----\n')


def pem_blocks(text):
    """Every ``-----BEGIN CERTIFICATE-----`` body in a text, whitespace removed."""
    return [''.join(match.split())
            for match in re.findall(r'-----BEGIN CERTIFICATE-----(.*?)-----END CERTIFICATE-----', text, re.S)]


def der_of(text, which=0):
    """The DER of one certificate block of a PEM text."""
    return base64.b64decode(pem_blocks(text)[which])


def colon_fingerprint(certificate, which=0):
    """The SHA-256 fingerprint computed here, independently of the service's own code."""
    blocks = re.findall(r'-----BEGIN CERTIFICATE-----(.*?)-----END CERTIFICATE-----', certificate, re.S)
    der = base64.b64decode(''.join(blocks[which].split()))
    return ':'.join('%02X' % byte for byte in hashlib.sha256(der).digest())


def colon_of_der(der):
    """The same string, from DER bytes (what the handshake and openssl give)."""
    return ':'.join('%02X' % byte for byte in hashlib.sha256(der).digest())


def make_cert(directory, stem, name):
    """A self-signed certificate and key with an explicit file stem, so a chain is possible."""
    cert, key = Path(directory) / (stem + '.crt'), Path(directory) / (stem + '.key')
    subprocess.check_call([OPENSSL, 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '2',
                           '-keyout', str(key), '-out', str(cert), '-subj', '/CN=' + name,
                           '-addext', 'subjectAltName=DNS:%s,IP:127.0.0.1' % name],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return cert, key


def relabel(certificate, label):
    """The same certificate block under another label OpenSSL accepts (``TRUSTED CERTIFICATE``)."""
    return (certificate.replace('BEGIN CERTIFICATE', 'BEGIN ' + label)
            .replace('END CERTIFICATE', 'END ' + label))


def server_context(certfile, keyfile=None):
    """The TLS context ``create_server`` fills: ``load_cert_chain`` and the same minimum version.

    What the route serves is asked of THIS object, so the test asks the same question the service
    does (kittrial-5bb.203 review 01a12488, items 1 and 2).
    """
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(str(certfile), str(keyfile) if keyfile else None)
    return context


def key_in_certificate_armour(key_path, indent='', first_line=''):
    """The key file's base64 body re-wrapped in ``CERTIFICATE`` armour (reviewer shapes j2 and j3).

    OpenSSL reads armour only at the start of a line, so a block whose ``BEGIN`` line is indented
    (``indent='  '``) or merely ends a line that says something else (``first_line='note '``) is
    invisible to the loader -- while a regex that searched anywhere in a line saw it and served the
    private key (review 01a12488, item 1).
    """
    body = ''.join(re.findall(r'-----BEGIN [A-Z ]+-----(.*?)-----END [A-Z ]+-----',
                              Path(key_path).read_text(encoding='ascii'), re.S)[0].split())
    lines = [body[at:at + 64] for at in range(0, len(body), 64)]
    block = [indent + '-----BEGIN CERTIFICATE-----'] + [indent + line for line in lines] \
        + [indent + '-----END CERTIFICATE-----']
    if first_line:
        block[0] = first_line + '-----BEGIN CERTIFICATE-----'
    return '\n'.join(block) + '\n'


class CertificateFingerprintCase(unittest.TestCase):
    """The helper itself: the shape the extension shows, and a refusal that is not a certificate."""

    def test_the_shape_is_what_the_dialog_and_the_extension_compare(self):
        fingerprint = certificate_fingerprint(SAMPLE_PEM)
        self.assertRegex(fingerprint, r'^[0-9A-F]{2}(:[0-9A-F]{2}){31}$')
        self.assertEqual(colon_fingerprint(SAMPLE_PEM), fingerprint)
        self.assertEqual(fingerprint, certificate_fingerprint(SAMPLE_PEM))

    def test_the_leaf_is_used_when_a_chain_follows_and_only_pem_is_accepted(self):
        self.assertEqual(certificate_fingerprint(SAMPLE_PEM), certificate_fingerprint(SAMPLE_PEM + SAMPLE_PEM))
        for bad in ('', None, 'no certificate here',
                    '-----BEGIN CERTIFICATE-----\n!!!\n-----END CERTIFICATE-----\n'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                certificate_fingerprint(bad)


class CertificateFileShapesCase(unittest.TestCase):
    """``service_certificate_pem``: what the loaded context presents, for every ``--cert`` shape.

    The file is never read here -- ``server_context`` is what the TLS loader filled, and the answer
    is one in-memory handshake against it (review 01a12488, items 1 and 2). No socket is opened.
    """

    def setUp(self):
        if not OPENSSL:
            self.skipTest('openssl is not installed; the certificate fixtures are made with it')
        self.tmp = unique_dir('vscode-shapes-')
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.leaf, self.leaf_key = make_cert(self.tmp, 'leaf', 'leaf.example.invalid')
        self.middle, _ = make_cert(self.tmp, 'middle', 'middle.example.invalid')
        self.root_cert, _ = make_cert(self.tmp, 'root', 'root.example.invalid')
        self.old_cert, _ = make_cert(self.tmp, 'old', 'old.example.invalid')
        self.leaf_pem = self.leaf.read_text(encoding='ascii')

    def write(self, name, data):
        path = self.tmp / name
        path.write_bytes(data if isinstance(data, bytes) else data.encode('utf-8'))
        return path

    def served(self, certfile, keyfile=None):
        """The PEM the route would serve for this start-up shape."""
        return service_certificate_pem(server_context(certfile, keyfile))

    def test_separate_files_serve_the_leaf_re_encoded_by_the_kit(self):
        served = self.served(self.leaf, self.leaf_key)
        self.assertEqual(der_of(self.leaf_pem), der_of(served))
        self.assertEqual(1, len(pem_blocks(served)))
        self.assertNotIn('PRIVATE KEY', served)

    def test_a_combined_pem_serves_only_the_certificate_key_first_and_certificate_first(self):
        key = self.leaf_key.read_text(encoding='ascii')
        for name, combined in (('keyfirst.pem', key + self.leaf_pem),
                               ('certfirst.pem', self.leaf_pem + key)):
            with self.subTest(name=name):
                served = self.served(self.write(name, combined))
                self.assertEqual(der_of(self.leaf_pem), der_of(served))
                self.assertNotIn('PRIVATE KEY', served)
                self.assertNotIn(base64.b64encode(b'PRIVATE KEY').decode(), served)

    def test_the_same_combined_file_as_certificate_and_key_serves_no_key(self):
        key = self.leaf_key.read_text(encoding='ascii')
        combined = self.write('both.pem', key + self.leaf_pem)
        served = self.served(combined, combined)            # create_server passes it as both
        self.assertEqual(der_of(self.leaf_pem), der_of(served))
        self.assertNotIn('PRIVATE KEY', served)

    def test_a_real_chain_serves_the_first_certificate_not_the_last(self):
        # Three DISTINCT blocks (the old test used the same block twice, so a mutant that took the
        # last one of a chain survived: review item 4).
        chain = self.write('chain.pem', self.leaf_pem
                           + self.middle.read_text(encoding='ascii')
                           + self.root_cert.read_text(encoding='ascii'))
        served = self.served(chain, self.leaf_key)
        self.assertEqual(der_of(self.leaf_pem), der_of(served))
        self.assertNotEqual(der_of(served, 0), der_of(self.root_cert.read_text(encoding='ascii')))
        self.assertEqual(colon_fingerprint(self.leaf_pem), certificate_fingerprint(served))

    def test_a_huge_file_starts_and_serves_the_handshake_leaf(self):
        huge = self.write('huge.pem', self.leaf_pem + '# filler\n' * (64 * ONE_MIB // 9))
        self.assertGreater(huge.stat().st_size, 64 * ONE_MIB)
        served = self.served(huge, self.leaf_key)
        self.assertEqual(der_of(self.leaf_pem), der_of(served))
        self.assertLess(len(served), 8192)                 # never as large as the file

    def test_a_file_larger_than_the_old_read_cap_still_serves_the_handshake_leaf(self):
        # The old route read at most 1 MiB (reviewer shape l3) and answered 404 for this file. It no
        # longer reads the file at all, so the answer is the handshake's leaf (review 01a12488, item 4:
        # the caps are gone -- say which).
        big = self.write('comments.pem', ('# ordinary filler ' + '.' * 76 + '\n') * 21000 + self.leaf_pem)
        self.assertGreater(big.stat().st_size, ONE_MIB)
        self.assertEqual(der_of(self.leaf_pem), der_of(self.served(big, self.leaf_key)))

    def test_a_block_larger_than_the_old_per_block_cap_is_never_decoded(self):
        # The old route refused a block past 64 kB of base64; nothing is decoded now. The block here
        # is invisible to OpenSSL (indented) and irrelevant to the answer, whatever its size.
        huge_block = key_in_certificate_armour(self.leaf_key, indent='  ') * 260
        served = self.served(self.write('bigblock.pem', huge_block + self.leaf_pem), self.leaf_key)
        self.assertEqual(der_of(self.leaf_pem), der_of(served))

    def test_an_openssl_text_dump_is_never_echoed(self):
        text = subprocess.run([OPENSSL, 'x509', '-in', str(self.leaf), '-noout', '-text'],
                              capture_output=True, text=True, check=True).stdout
        dumped = self.write('text.pem', text + self.leaf_pem)
        served = self.served(dumped, self.leaf_key)
        self.assertEqual(der_of(self.leaf_pem), der_of(served))
        self.assertNotIn('Certificate:', served)
        self.assertNotIn('Signature Algorithm', served)
        self.assertNotIn(text.strip()[:40], served)

    def test_a_trusted_certificate_leaf_is_served_as_the_handshake_presents_it(self):
        # Corrected: the old test asserted 404 here, pinning the mismatch the reviewer found
        # (tests/test_vscode_setup.py:192 -> review 01a12488, item 2). OpenSSL accepts this label,
        # so the handshake presents it and the route must serve it.
        trusted = self.write('trusted.pem', relabel(self.leaf_pem, 'TRUSTED CERTIFICATE'))
        served = self.served(trusted, self.leaf_key)
        self.assertEqual(der_of(self.leaf_pem), der_of(served))
        self.assertNotIn('PRIVATE KEY', served)

    def test_a_block_like_comment_before_the_block_does_not_change_what_is_served(self):
        # Corrected the same way: `:197` asserted 404 although the handshake presents a good leaf.
        commented = self.write('comment.pem', BLOCK_LIKE_COMMENT + self.leaf_pem)
        served = self.served(commented, self.leaf_key)
        self.assertEqual(der_of(self.leaf_pem), der_of(served))

    def test_the_certificate_file_is_read_once_only(self):
        # A mutant that builds a second context from the file survives without this (N3):
        # create_server loads the chain once; service_certificate_pem must not read the file again.
        # The empty password is passed through as well: it is what stops an encrypted key asking the
        # terminal for a passphrase (kittrial-5bb.168 review item 2.1).
        original = ssl.SSLContext.load_cert_chain
        calls = []
        passwords = []
        def counting(self, certfile=None, keyfile=None, password=None):
            calls.append(certfile)
            passwords.append(password)
            return original(self, certfile, keyfile, password=password)
        self.addCleanup(setattr, ssl.SSLContext, 'load_cert_chain', original)
        ssl.SSLContext.load_cert_chain = counting
        state = unique_dir('vscode-once-')
        self.addCleanup(shutil.rmtree, state, ignore_errors=True)
        store = Store(state / 'state.json')
        Service.bootstrap_superuser(store, ADMIN, PASSWORD)
        service = Service(store)
        httpd = create_server(service, http_service.InProcessBackend(service),
                              host='127.0.0.1', port=0,
                              certfile=str(self.leaf), keyfile=str(self.leaf_key))
        self.addCleanup(httpd.server_close)
        self.assertEqual([str(self.leaf)], calls, 'the --cert file must be read once, by the TLS loader')
        self.assertEqual([''], passwords, 'the loader is given an empty password, never None')
        self.assertEqual(der_of(self.leaf_pem), der_of(httpd.tls_certificate_pem))

    def test_a_context_with_no_certificate_can_produce_no_leaf(self):
        # The one way the route answers 404 with a working service: the handshake cannot be made.
        self.assertIsNone(service_certificate_pem(ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)))

    def test_a_latin1_comment_is_read_without_failing(self):
        latin = self.write('latin1.pem', b'# Zertifikat f\xfcr B\xfcro\n' + self.leaf_pem.encode('ascii'))
        served = self.served(latin, self.leaf_key)
        self.assertEqual(der_of(self.leaf_pem), der_of(served))

    def test_crlf_line_ends_are_fine(self):
        crlf = self.write('crlf.pem', self.leaf_pem.replace('\n', '\r\n'))
        self.assertEqual(der_of(self.leaf_pem), der_of(self.served(crlf, self.leaf_key)))


class CertificateRouteCase(unittest.TestCase):
    """A real TLS listener: the route answers anonymously with the handshake's first certificate."""

    def setUp(self):
        if not OPENSSL:
            self.skipTest('openssl is not installed; the self-signed certificate is made with it')
        self.tmp = unique_dir('vscode-route-')
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.leaf, self.leaf_key = make_cert(self.tmp, 'leaf', 'leaf.example.invalid')
        self.middle, _ = make_cert(self.tmp, 'middle', 'middle.example.invalid')
        self.root_cert, _ = make_cert(self.tmp, 'root', 'root.example.invalid')
        self.old_cert, _ = make_cert(self.tmp, 'old', 'old.example.invalid')
        self.leaf_pem = self.leaf.read_text(encoding='ascii')

    def write(self, name, data):
        path = self.tmp / name
        path.write_bytes(data if isinstance(data, bytes) else data.encode('utf-8'))
        return path

    def serve_server(self, certfile, keyfile=None, tls=True):
        """The real listener ``create_server`` made, for a test that must change something on it."""
        state = unique_dir('vscode-state-')
        self.addCleanup(shutil.rmtree, state, ignore_errors=True)
        store = Store(state / 'state.json')
        Service.bootstrap_superuser(store, ADMIN, PASSWORD)
        service = Service(store)
        options = {'certfile': str(certfile)} if tls else {}
        if tls and keyfile is not None:
            options['keyfile'] = str(keyfile)
        httpd = create_server(service, http_service.InProcessBackend(service), host='127.0.0.1', port=0, **options)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (httpd.shutdown(), httpd.server_close(), thread.join(timeout=5)))
        return httpd

    def serve(self, certfile, keyfile=None, tls=True):
        """A real listener on 127.0.0.1, https with the given files or plain http when not tls."""
        return self.serve_server(certfile, keyfile, tls).server_address[1]

    def request(self, tls, port, path, cert=None, method='GET', body=None, headers=None):
        """Return (status, body, peer DER): the peer certificate is the handshake's own first one."""
        if tls:
            context = (ssl.create_default_context(cafile=str(cert)) if cert
                       else ssl._create_unverified_context())
            connection = http.client.HTTPSConnection('127.0.0.1', port, timeout=15, context=context)
        else:
            connection = http.client.HTTPConnection('127.0.0.1', port, timeout=15)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            # The peer leaf is read before the body, while the connection is certainly open.
            peer = connection.sock.getpeercert(binary_form=True) if (tls and connection.sock is not None) else None
            response = connection.getresponse()
            data = response.read()
            return response.status, data, peer
        finally:
            connection.close()

    def answer(self, status, body):
        self.assertEqual(200, status, body)
        return json.loads(body)

    def test_an_https_service_serves_only_the_leaf_without_a_log_in(self):
        port = self.serve(self.leaf, self.leaf_key)
        status, body, peer = self.request(True, port, '/v1/service/certificate', self.leaf)
        answer = self.answer(status, body)
        self.assertEqual(der_of(self.leaf_pem), der_of(answer['certificate']))
        self.assertNotIn('PRIVATE KEY', answer['certificate'])
        self.assertEqual(peer, der_of(answer['certificate']))               # the handshake's own first
        self.assertEqual(colon_of_der(peer), answer['sha256'])
        self.assertEqual(self.openssl_fingerprint(self.leaf_pem), answer['sha256'])
        key = self.leaf_key.read_text(encoding='ascii')
        self.assertNotIn(key.strip(), body.decode())
        self.assertNotIn('PRIVATE KEY', body.decode())

    def openssl_fingerprint(self, certificate):
        """What openssl prints for the same certificate: the string a person compares."""
        path = self.write('openssl-fingerprint.pem', certificate)
        out = subprocess.run([OPENSSL, 'x509', '-in', str(path), '-noout', '-fingerprint', '-sha256'],
                             capture_output=True, text=True, check=True).stdout
        return out.split('=', 1)[1].strip()

    def test_a_combined_certificate_file_starts_and_serves_no_key(self):
        key = self.leaf_key.read_text(encoding='ascii')
        for name, combined in (('keyfirst.pem', key + self.leaf_pem),
                               ('certfirst.pem', self.leaf_pem + key)):
            with self.subTest(name=name):
                path = self.write(name, combined)
                port = self.serve(path)                     # --cert alone, as office_service does
                status, body, _ = self.request(True, port, '/v1/service/certificate')
                answer = self.answer(status, body)
                self.assertEqual(der_of(self.leaf_pem), der_of(answer['certificate']))
                self.assertNotIn('PRIVATE KEY', body.decode())
                self.assertEqual(colon_fingerprint(self.leaf_pem), answer['sha256'])

    def test_the_same_combined_file_as_certificate_and_key_serves_no_key(self):
        key = self.leaf_key.read_text(encoding='ascii')
        path = self.write('both.pem', key + self.leaf_pem)
        port = self.serve(path, path)
        status, body, _ = self.request(True, port, '/v1/service/certificate')
        answer = self.answer(status, body)
        self.assertEqual(der_of(self.leaf_pem), der_of(answer['certificate']))
        self.assertNotIn('PRIVATE KEY', body.decode())

    def test_a_chain_answers_the_leaf_fingerprint(self):
        chain = self.write('chain.pem', self.leaf_pem
                           + self.middle.read_text(encoding='ascii')
                           + self.root_cert.read_text(encoding='ascii'))
        port = self.serve(chain, self.leaf_key)
        status, body, peer = self.request(True, port, '/v1/service/certificate')
        answer = self.answer(status, body)
        self.assertEqual(der_of(self.leaf_pem), der_of(answer['certificate']))
        self.assertEqual(peer, der_of(answer['certificate']))
        self.assertEqual(colon_of_der(peer), answer['sha256'])
        self.assertEqual(colon_fingerprint(self.leaf_pem), answer['sha256'])

    def shapes_that_used_to_serve_the_key_or_the_wrong_certificate(self):
        """The reviewer's j2, j3, h2, h3, i2, i3 files, built here from fresh certificates."""
        leaf_key = self.leaf_key
        return {
            # j2/j3: the private key's DER base64 inside CERTIFICATE armour, where OpenSSL does not
            # read armour -- indented, or after a line that merely ends with it. The old route served
            # the KEY for these two (review 01a12488, item 1).
            'j2': (self.write('j2.pem', key_in_certificate_armour(leaf_key, indent='  ') + self.leaf_pem), leaf_key),
            'j3': (self.write('j3.pem', key_in_certificate_armour(leaf_key, first_line='note ') + self.leaf_pem), leaf_key),
            # h2/h3: a leaf under a label OpenSSL accepts but the old regex did not, before a chain.
            'h2': (self.write('h2.pem', relabel(self.leaf_pem, 'TRUSTED CERTIFICATE')
                              + self.middle.read_text(encoding='ascii')
                              + self.root_cert.read_text(encoding='ascii')), leaf_key),
            'h3': (self.write('h3.pem', relabel(self.leaf_pem, 'X509 CERTIFICATE')
                              + self.middle.read_text(encoding='ascii')
                              + self.root_cert.read_text(encoding='ascii')), leaf_key),
            # i2: one comment line that merely names both armour lines (served 12 bytes of nothing).
            'i2': (self.write('i2.pem', '# a -----BEGIN CERTIFICATE----- line then data then '
                              '-----END CERTIFICATE----- line\n' + self.leaf_pem), leaf_key),
            # i3: an old certificate kept indented above the real one (served the OLD one).
            'i3': (self.write('i3.pem', '# the certificate we used before (kept for reference):\n'
                              + ''.join('    ' + line + '\n'
                                        for line in self.old_cert.read_text(encoding='ascii').splitlines())
                              + self.leaf_pem), leaf_key),
        }

    def test_the_shapes_that_used_to_serve_the_key_or_the_wrong_certificate(self):
        """j2, j3, h2, h3, i2, i3 served by the running service: what the handshake presents.

        Every one of these made the delivered pattern-matching route answer 200 with the private key
        or with a certificate the handshake does not present (review 01a12488, items 1 and 2). In each
        served case the served DER and the route's fingerprint are compared with the first certificate
        of a real handshake against that same running service.
        """
        for name, (path, key) in self.shapes_that_used_to_serve_the_key_or_the_wrong_certificate().items():
            with self.subTest(shape=name):
                port = self.serve(path, key)
                status, body, peer = self.request(True, port, '/v1/service/certificate')
                answer = self.answer(status, body)
                self.assertNotIn('PRIVATE KEY', body.decode())
                self.assertEqual(der_of(self.leaf_pem), der_of(answer['certificate']),
                                 '%s: the served certificate is not the handshake leaf' % name)
                self.assertEqual(peer, der_of(answer['certificate']),
                                 '%s: served != the first certificate of the real handshake' % name)
                self.assertEqual(colon_of_der(peer), answer['sha256'], name)
                self.assertEqual(colon_fingerprint(self.leaf_pem), answer['sha256'], name)

    def test_a_huge_file_starts_and_answers_one_small_leaf(self):
        huge = self.write('huge.pem', self.leaf_pem + '# filler\n' * (64 * ONE_MIB // 9))
        port = self.serve(huge, self.leaf_key)
        status, body, peer = self.request(True, port, '/v1/service/certificate')
        answer = self.answer(status, body)
        self.assertLess(len(body), 8192)
        self.assertEqual(der_of(self.leaf_pem), der_of(answer['certificate']))
        self.assertEqual(peer, der_of(answer['certificate']))

    def test_a_latin1_comment_file_starts_and_serves_the_leaf(self):
        latin = self.write('latin1.pem', b'# Zertifikat f\xfcr B\xfcro\n' + self.leaf_pem.encode('ascii'))
        port = self.serve(latin, self.leaf_key)             # main starts on this file; the tip did not
        status, body, _ = self.request(True, port, '/v1/service/certificate')
        self.assertEqual(der_of(self.leaf_pem), der_of(self.answer(status, body)['certificate']))

    def test_a_context_the_handshake_cannot_be_made_against_answers_404_not_500(self):
        # The route's 404: a service whose TLS context could present no certificate still starts and
        # answers nothing there (review 01a12488, item 2).
        httpd = self.serve_server(self.leaf, self.leaf_key)
        port = httpd.server_address[1]
        status, body, _ = self.request(True, port, '/v1/service/certificate')
        self.assertEqual(200, status, body)                 # before: the handshake's leaf
        httpd.tls_certificate_pem = None
        status, body, _ = self.request(True, port, '/v1/service/certificate')
        self.assertEqual(404, status, body)                 # never 500, never the raw file
        status, body, _ = self.request(True, port, '/healthz')
        self.assertEqual(200, status, body)                 # the service is up

    def test_a_plain_http_service_serves_nothing_there(self):
        port = self.serve(self.leaf, self.leaf_key, tls=False)
        status, body, _ = self.request(False, port, '/v1/service/certificate')
        self.assertEqual(404, status, body)
        status, body, _ = self.request(False, port, '/healthz')
        self.assertEqual(200, status, body)                 # the route is absent, not the service

    def test_the_route_is_a_read_and_still_refuses_anything_else(self):
        port = self.serve(self.leaf, self.leaf_key)
        connection = http.client.HTTPSConnection('127.0.0.1', port, timeout=15,
                                                 context=ssl._create_unverified_context())
        try:
            connection.request('POST', '/v1/service/certificate', body='{}',
                               headers={'Content-Type': 'application/json'})
            self.assertEqual(404, connection.getresponse().status)
        finally:
            connection.close()


class SetupPromptCase(unittest.TestCase):
    """The prompt's own text, run under node against the real module (item 2 and item 3a)."""

    SERVER = 'https://office.example.invalid:7443'
    SCRIPT = r"""
const m = await import(process.argv[1]);
const payload = m.secretlessPayload({ agent: { id: 'agent_1', name: 'Kestrel', owner_display_name: 'Olive',
  working_directory: 'C:\\Users\\olive\\kestrel', projects: ['proj_a', 'proj_b'] } }, 'https://ignored.example.invalid');
const dove = m.secretlessPayload({ agent: { id: 'agent_3', name: 'Dove', owner_display_name: 'Olive',
  working_directory: null, projects: [] } }, 'https://ignored.example.invalid');
const certificate = { certificate: '-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n',
  sha256: 'AB:CD:EF' };
const server = 'https://office.example.invalid:7443';
const worker = m.setupPrompt(payload, { bridgeServer: server, certificate });
const reviewer = m.setupPrompt(payload, { role: 'reviewer', bridgeServer: server, certificate });
const plain = m.setupPrompt(dove, { bridgeServer: server });
const line = (text, label) => (text.match(new RegExp('^   - ' + label + ': (.*)$', 'm')) || [])[1] || null;
console.log(JSON.stringify({
  workerText: worker, reviewerText: reviewer, plainText: plain,
  addressComment: worker.includes('# server = ' + server),
  fingerprintComment: worker.includes('# server certificate sha256 = AB:CD:EF'),
  noFingerprintWithoutCertificate: !plain.includes('# server certificate'),
  writesSettings: /\.vscode\/settings\.json|settings\.json|VSCODE_SETTINGS_PATH|mergeSettings/.test(worker),
  carriesPem: worker.includes('MIIB'),
  roleWorker: worker.includes('role is worker'),
  roleReviewer: reviewer.includes('role is reviewer'),
  posixCommand: line(worker, 'macOS/Linux'),
  powershellCommand: line(worker, 'PowerShell'),
  commentLines: m.credentialCommentLines(server, 'AB:CD:EF'),
  certFile: m.certificateFile('Kestrel (agent of Olive)'),
}));
"""

    def run_script(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('node is not installed; the static checks below still apply')
        out = run_node_module(self, node, self.SCRIPT, SETUP_JS.as_uri())
        self.assertEqual(0, out.returncode, out.stderr)
        return json.loads(out.stdout)

    def test_the_prompt_writes_no_settings_and_carries_no_certificate(self):
        result = self.run_script()
        self.assertFalse(result['writesSettings'],
                         'the prompt must not mention .vscode/settings.json, orchestraBridge or caFile')
        self.assertFalse(result['carriesPem'], 'the certificate PEM must not ride in the prompt')

    def test_the_credential_file_gets_the_address_and_the_fingerprint_lines(self):
        result = self.run_script()
        self.assertTrue(result['addressComment'])
        self.assertTrue(result['fingerprintComment'])
        self.assertTrue(result['noFingerprintWithoutCertificate'])
        self.assertEqual(['# server = ' + self.SERVER, '# server certificate sha256 = AB:CD:EF'],
                         result['commentLines'])

    def test_the_prompt_names_the_window_role(self):
        result = self.run_script()
        self.assertTrue(result['roleWorker'])
        self.assertTrue(result['roleReviewer'])

    def test_the_worker_is_told_a_path_on_another_machine_is_not_reachable(self):
        """kittrial-5bb.366: the agent's own steps say to ask, not to search another machine."""
        text = self.run_script()['workerText']
        self.assertIn("A path on someone else's machine is not reachable", text)
        self.assertIn('do not search for it', text)
        self.assertIn('ask in the task for the content or a repository path', text)

    def test_the_worker_is_told_where_a_question_goes(self):
        """kittrial-5bb.372: questions go to the coordinator in the task, not to the person."""
        text = self.run_script()['workerText']
        self.assertIn('When you need a decision or information, ask in the task (a comment, or an open '
                      'item of kind question in your checkpoint) so the coordinator answers it there', text)
        self.assertIn('do not ask the person at the keyboard, who may not be watching, '
                      'unless they started this turn with a question for you.', text)

    def test_the_rewrite_command_replaces_instead_of_appending(self):
        result = self.run_script()
        posix, powershell = result['posixCommand'], result['powershellCommand']
        self.assertIsNotNone(posix)
        # A rewrite, in a subshell under umask 077 so the temporary file that holds the header line
        # is never group- or world-readable (review 01a12488, item 3). A plain `>>` append is M8.
        self.assertTrue(posix.startswith('( umask 077; '), posix)
        self.assertIn("printf '%s\\n'", posix)
        self.assertIn('grep -vE', posix)
        self.assertIn('chmod 600', posix)
        self.assertIn('mv ', posix)
        self.assertIn('.orchestra-agent-kestrel.curlrc.new', posix)   # only the temp file is appended to
        self.assertIsNotNone(powershell)
        # The PowerShell form runs in its own scope, so $c does not stay in the session (item 3).
        self.assertTrue(powershell.startswith('& { '), powershell)
        self.assertTrue(powershell.endswith(' }'), powershell)
        self.assertIn('Regex]::Replace', powershell)
        self.assertIn('WriteAllText', powershell)
        self.assertNotIn('Add-Content', powershell)          # the old append-every-time command
        self.assertTrue(result['certFile']['name'].endswith('.crt'))


class CredentialFileRewriteCase(unittest.TestCase):
    """The prompt's own POSIX command, run twice against a Notepad-style file (items 3a and 3).

    The three POSIX runs need node (the command is read out of the real module) AND a POSIX shell
    with a real HOME: they are skipped on koopa (no node) and on Windows (WSL's bash is not this
    test's filesystem), so they happen only in CI's two ubuntu jobs (review 01a12488, item 4).
    """

    HEADER = 'header = "Authorization: Bearer SECRET-XYZ-123"'

    def prompt_commands(self):
        """The prompt's own two rewrite commands, read out of the real module under node."""
        node = shutil.which('node')
        if not node:
            self.skipTest('needs node to read the prompt\'s own command out of web/js/agentSetup.js; '
                          'runs only in the ubuntu CI jobs, which have node and a shell')
        script = ("const m = await import(process.argv[1]);"
                  "const p = m.secretlessPayload({agent:{id:'a',name:'Kestrel',projects:['p1']}},"
                  "'https://ignored.example.invalid');"
                  "const c = {certificate:'-----BEGIN CERTIFICATE-----\\nMIIB\\n-----END CERTIFICATE-----\\n',"
                  "sha256:'AB:CD:EF'};"
                  "const text = m.setupPrompt(p,{bridgeServer:'https://office.example.invalid:7443',certificate:c});"
                  "const line = (l) => (text.match(new RegExp('^   - ' + l + ': (.*)$','m'))||[])[1]||'';"
                  "console.log(JSON.stringify({posix: line('macOS/Linux'), powershell: line('PowerShell')}))")
        out = run_node_module(self, node, script, SETUP_JS.as_uri())
        self.assertEqual(0, out.returncode, out.stderr)
        return json.loads(out.stdout)

    def prompt_posix_command(self):
        commands = self.prompt_commands()
        if os.name != 'posix' or not BASH:
            # Needs node (above) AND a POSIX shell with a real HOME. On Windows `bash` is the WSL
            # stub, whose HOME and filesystem are not this test's, and Koopa has no node: these three
            # runs happen only in CI's two ubuntu jobs (review 01a12488, item 4).
            self.skipTest('needs node and a POSIX shell with a real HOME; runs only in the two ubuntu CI jobs')
        command = commands['posix']
        self.assertTrue(command.startswith('( umask 077; '), command)
        return command

    def prompt_powershell_command(self):
        commands = self.prompt_commands()
        if os.name != 'nt' or not POWERSHELL:
            self.skipTest('the PowerShell command is run where PowerShell is the real one')
        command = commands['powershell']
        self.assertTrue(command.startswith('& { $p='), command)
        return command

    def run_command(self, command, home):
        env = dict(os.environ, HOME=str(home))
        subprocess.run([BASH, '-c', command], check=True, env=env, capture_output=True, text=True)

    def first_creation_commands(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('needs node to read the local credential writer')
        script = ("const m = await import(process.argv[1]);"
                  "const p = m.secretlessPayload({agent:{id:'a',name:'Kestrel'}},'https://office.example.invalid');"
                  "const comments = m.credentialCommentLines(p.server, 'AB:CD:EF');"
                  "console.log(JSON.stringify(m.credentialFileCommand(p.secretFile, comments,"
                  "{certFile:p.certificateFile, hasCertificate:true, server:p.server, fromPending:true})))")
        output = run_node_module(self, node, script, SETUP_JS.as_uri())
        self.assertEqual(0, output.returncode, output.stderr)
        return json.loads(output.stdout)

    @unittest.skipUnless(os.name == 'posix' and BASH, 'needs a POSIX shell with an actual HOME')
    def test_curlrc_writer_expands_the_posix_home(self):
        root = unique_dir('credential-first-')
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        home = root / 'Quoted " profile'
        home.mkdir()
        final = home / '.orchestra-agent-kestrel.curlrc'
        pending = final.with_name(final.name + '.pending')
        pending.touch()
        (home / '.orchestra-agent-kestrel.crt').write_text('Fixture certificate\n', encoding='utf-8')
        command = self.first_creation_commands()['posix']
        missing = subprocess.run([BASH, '-c', command], env=dict(os.environ, HOME=str(home)),
                                 capture_output=True, text=True, timeout=120)
        self.assertNotEqual(0, missing.returncode)
        self.assertIn('Save the pending header first', missing.stderr)
        self.assertFalse(final.exists())
        pending.write_text(self.HEADER + '\n', encoding='utf-8')
        self.run_command(command, home)
        self.assertTrue(final.is_file(), 'the local writer did not create the usable curlrc')
        path = str(home / '.orchestra-agent-kestrel.crt').replace('\\', '\\\\').replace('"', '\\"')
        self.assertIn(f'cacert = "{path}"', final.read_text(encoding='utf-8'))
        self.assert_file_shape(final)
        self.assertFalse(pending.exists())
        self.assertEqual(0o600, final.stat().st_mode & 0o777)

    def test_curlrc_writer_expands_the_windows_userprofile(self):
        command = self.first_creation_commands()['powershell']
        self.assertIn('.pending', command)
        self.assertIn("$env:USERPROFILE -replace", command)
        self.assertIn('.orchestra-agent-kestrel.crt', command)
        self.assertNotIn('<your-name>', command)
        if os.name != 'nt' or not POWERSHELL:
            return
        home = Path(os.environ['USERPROFILE'])
        self.assertTrue(home.drive)
        # Run the exact creation command in an isolated directory. The configured
        # Windows profile in the command still supplies the certificate path.
        scratch = unique_dir('credential-first-ps-')
        self.addCleanup(shutil.rmtree, scratch, ignore_errors=True)
        final = scratch / '.orchestra-agent-kestrel.curlrc'
        pending = final.with_name(final.name + '.pending')
        pending.write_text(self.HEADER + '\n', encoding='utf-8')
        (scratch / '.orchestra-agent-kestrel.crt').write_text('Fixture certificate\n', encoding='utf-8')
        env = dict(os.environ, USERPROFILE=str(scratch), LOCALAPPDATA=str(scratch))
        done = subprocess.run([POWERSHELL, '-NoProfile', '-NonInteractive', '-Command', command],
                              check=True, env=env, cwd=scratch, capture_output=True, text=True, timeout=120)
        self.assertEqual('', done.stderr)
        self.assert_file_shape(final)
        self.assertIn(f'cacert = "{scratch.as_posix()}/.orchestra-agent-kestrel.crt"',
                      final.read_text(encoding='utf-8'))
        self.assertFalse(pending.exists())

    def assert_file_shape(self, path):
        text = path.read_text(encoding='utf-8')
        # PowerShell writes CRLF; sh writes LF. Both must satisfy the same shape (review item 4).
        lines = [line.rstrip('\r') for line in text.split('\n')]
        address = [line for line in lines if re.fullmatch(r'#\s*server\s*=\s*https?://\S+', line)]
        fingerprint = [line for line in lines if re.fullmatch(r'#\s*server certificate sha256 = \S+', line)]
        self.assertEqual(1, len(address), text)
        self.assertEqual(1, len(fingerprint), text)
        # The header line is a complete line of its own: the Notepad file has no final newline, and
        # an append onto it produced `header = "..."# server = ...` on one line (review item 3a).
        self.assertIn(self.HEADER, lines, text)
        self.assertEqual([], [line for line in lines if self.HEADER in line and line != self.HEADER], text)
        # And the Notepad file must come out WITH a final newline, in both forms (review item 4).
        self.assertTrue(text.endswith('\n'), repr(text[-40:]))

    def test_the_command_is_idempotent_and_survives_a_missing_final_newline(self):
        command = self.prompt_posix_command()
        home = unique_dir('vscode-home-')
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        path = home / '.orchestra-agent-kestrel.curlrc'
        for name, first in (('no-final-newline', self.HEADER), ('with-final-newline', self.HEADER + '\n')):
            with self.subTest(name=name):
                path.write_text(first, encoding='utf-8')
                self.run_command(command, home)
                self.assert_file_shape(path)
                after_first = path.read_text(encoding='utf-8')
                self.run_command(command, home)
                self.assert_file_shape(path)
                self.assertEqual(after_first, path.read_text(encoding='utf-8'))

    def test_a_leftover_wide_new_file_never_holds_the_secret(self):
        # The leading `rm -f` of the .new file is what keeps a leftover .new of an older, wider
        # mode from holding the secret (kittrial-5bb.246 N2). Redirecting `>` into an existing
        # file keeps its mode, so without the rm the temporary stays 644 while it holds the
        # header line; a mutant without the rm survives. Run the command stopped before its own
        # chmod (as the mode test above does) so the mode is the one the prefix left behind.
        command = self.prompt_posix_command()
        head, _, tail = command.partition(' && chmod 600')
        self.assertNotEqual(command, head, 'the command no longer reaches its chmod step')
        home = unique_dir('vscode-home-')
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        path = home / '.orchestra-agent-kestrel.curlrc'
        leftover = home / '.orchestra-agent-kestrel.curlrc.new'
        path.write_text(self.HEADER + '\n', encoding='utf-8')
        leftover.write_text('stale = "SECRET-XYZ-123"\n', encoding='utf-8')
        leftover.chmod(0o644)
        proc = subprocess.run([BASH, '-c', head + ' )'], env=dict(os.environ, HOME=str(home)),
                              capture_output=True, text=True)
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertTrue(leftover.exists(), 'the stopped command left no temporary file to check')
        self.assertEqual(0o600, leftover.stat().st_mode & 0o777,
                         'a leftover mode-644 .new still holds the secret')
        self.assertIn(self.HEADER, leftover.read_text(encoding='utf-8'))
        # And the whole command leaves no file holding the secret wider than 600.
        self.run_command(command, home)
        self.assert_file_shape(path)
        for candidate in home.iterdir():
            data = candidate.read_text(encoding='utf-8', errors='replace')
            if 'SECRET-XYZ-123' in data:
                self.assertLessEqual(candidate.stat().st_mode & 0o777, 0o600, candidate.name)

    def test_the_command_leaves_a_missing_credential_file_alone(self):
        # kittrial-5bb.342: reading a file that is not there must print one plain sentence,
        # not a raw grep/PowerShell error, and must leave nothing half-written.
        command = self.prompt_posix_command()
        home = unique_dir('vscode-home-')
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        path = home / '.orchestra-agent-kestrel.curlrc'
        proc = subprocess.run([BASH, '-c', command], env=dict(os.environ, HOME=str(home)),
                              capture_output=True, text=True)
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertEqual('Save the header line first, then run this again.', proc.stdout.strip())
        self.assertEqual('', proc.stderr.strip(), 'a raw shell error leaked to the person')
        self.assertFalse(path.exists())                     # nothing half-written
        self.assertFalse((home / '.orchestra-agent-kestrel.curlrc.new').exists())

    def test_the_certificate_move_says_what_to_click_when_nothing_was_downloaded(self):
        # James had not clicked Save certificate, so the move command failed with a raw
        # PowerShell/mv error instead of saying what to do (kittrial-5bb.342 item 3).
        node = shutil.which('node')
        if not node or os.name != 'posix' or not BASH:
            self.skipTest('needs node and a POSIX shell with a real HOME; runs only in the ubuntu CI jobs')
        script = ("const m = await import(process.argv[1]);"
                  "console.log(m.certificateMoveCommands(m.certificateFile('Kestrel')).posix)")
        out = run_node_module(self, node, script, SETUP_JS.as_uri())
        self.assertEqual(0, out.returncode, out.stderr)
        command = out.stdout.strip()
        home = unique_dir('vscode-move-')
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        (home / 'Downloads').mkdir()
        proc = subprocess.run([BASH, '-c', command], env=dict(os.environ, HOME=str(home)),
                              capture_output=True, text=True)
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertEqual('Click Save certificate first, then run this again.', proc.stdout.strip())
        self.assertEqual('', proc.stderr.strip(), 'a raw mv error leaked to the person')

    @unittest.skipUnless(os.name == 'posix', 'the temporary file\'s mode is a POSIX property')
    def test_the_temporary_file_is_never_group_or_world_readable(self):
        # The reviewer stopped the command before its own `chmod 600` and found the file mode 664
        # while it held the header line with the secret (their F2, ev/05-follow-posix.txt). Here the
        # command's own prefix -- everything up to the chmod, with the subshell closed -- is run, and
        # the file it wrote the header line into must already be mode 600 (review 01a12488, item 3).
        command = self.prompt_posix_command()
        head, _, _ = command.partition(' && chmod 600')
        self.assertNotEqual(command, head, 'the command no longer reaches its chmod step')
        home = unique_dir('vscode-home-')
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        path = home / '.orchestra-agent-kestrel.curlrc'
        path.write_text(self.HEADER + '\n', encoding='utf-8')
        proc = subprocess.run([BASH, '-c', head + ' )'], env=dict(os.environ, HOME=str(home)),
                              capture_output=True, text=True)
        self.assertEqual(0, proc.returncode, proc.stderr)
        temporary = home / '.orchestra-agent-kestrel.curlrc.new'
        self.assertTrue(temporary.exists(), 'the stopped command left no temporary file to check')
        self.assertEqual(0o600, temporary.stat().st_mode & 0o777)
        self.assertIn(self.HEADER, temporary.read_text(encoding='utf-8'))

    def test_the_powershell_command_is_idempotent_too(self):
        command = self.prompt_powershell_command()
        home = unique_dir('vscode-pshome-')
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        path = home / '.orchestra-agent-kestrel.curlrc'
        path.write_text(self.HEADER, encoding='utf-8')      # Notepad: no final newline
        # LOCALAPPDATA too: PowerShell writes its module analysis cache there (kittrial-5bb.361).
        env = dict(os.environ, USERPROFILE=str(home), LOCALAPPDATA=str(home))
        for run in range(2):
            with self.subTest(run=run):
                out = subprocess.run([POWERSHELL, '-NoProfile', '-NonInteractive', '-Command', command],
                                     env=env, cwd=str(home), capture_output=True, text=True, timeout=120)
                self.assertEqual(0, out.returncode, out.stderr)
                self.assert_file_shape(path)

    def test_the_powershell_command_says_what_to_save_when_the_file_is_missing(self):
        # kittrial-5bb.342: the rewrite reads the credential file; when it is absent the
        # person gets one plain sentence instead of a raw .NET/PowerShell error.
        command = self.prompt_powershell_command()
        home = unique_dir('vscode-psmissing-')
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        # LOCALAPPDATA too: PowerShell writes its module analysis cache there (kittrial-5bb.361).
        env = dict(os.environ, USERPROFILE=str(home), LOCALAPPDATA=str(home))
        out = subprocess.run([POWERSHELL, '-NoProfile', '-NonInteractive', '-Command', command],
                             env=env, cwd=str(home), capture_output=True, text=True, timeout=120)
        self.assertEqual(0, out.returncode, out.stderr)
        self.assertIn('Save the header line first, then run this again.', out.stdout)
        self.assertNotIn('Exception', out.stderr)
        self.assertFalse((home / '.orchestra-agent-kestrel.curlrc').exists())

    def test_curl_reads_the_file_the_command_wrote(self):
        if not shutil.which('curl'):
            self.skipTest('curl is not installed')
        command = self.prompt_posix_command()
        home = unique_dir('vscode-home-')
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        path = home / '.orchestra-agent-kestrel.curlrc'
        path.write_text(self.HEADER, encoding='utf-8')      # Notepad: no final newline
        self.run_command(command, home)
        # The rewritten file names the certificate with cacert; newer curl (ubuntu-26.04 runners,
        # 2026-10-26) refuses a config whose --cacert file is missing even for --version, so put
        # the certificate where the setup's move step leaves it.
        (home / '.orchestra-agent-kestrel.crt').write_text('PEM-DATA\n', encoding='utf-8')
        out = subprocess.run([BASH, '-c', 'curl -K "$HOME/.orchestra-agent-kestrel.curlrc" --version'],
                             env=dict(os.environ, HOME=str(home)), capture_output=True, text=True)
        self.assertEqual(0, out.returncode, out.stderr)     # curl parsed the config file

    def test_powershell_move_and_check_commands(self):
        # kittrial-5bb.328 & .329: verify PowerShell certificateMoveCommands and checkCommands
        # against a real temporary USERPROFILE / HOME on Windows.
        node = shutil.which('node')
        if not node or os.name != 'nt' or not POWERSHELL:
            self.skipTest('runs where node and Windows PowerShell are installed')
        script = ("const m = await import(process.argv[1]);"
                  "const p = m.secretlessPayload({agent:{id:'a',name:'Kestrel',projects:['p1']}},"
                  "'https://127.0.0.1:1');"
                  "console.log(JSON.stringify({"
                  "move: m.certificateMoveCommands(m.certificateFile('Kestrel')).powershell,"
                  "check: m.checkCommands(p, {hasCertificate: true}).powershell}))")
        out = run_node_module(self, node, script, SETUP_JS.as_uri())
        self.assertEqual(0, out.returncode, out.stderr)
        cmds = json.loads(out.stdout)
        home = unique_dir('vscode-pscheck-')
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        # LOCALAPPDATA too, so PowerShell's module analysis cache lands in the scratch home, not the checkout.
        env = dict(os.environ, USERPROFILE=str(home), HOME=str(home), LOCALAPPDATA=str(home))
        # 1. Extra .txt extension is diagnosed by checkCommands:
        (home / '.orchestra-agent-kestrel.curlrc.txt').write_text(self.HEADER, encoding='utf-8')
        res1 = subprocess.run([POWERSHELL, '-NoProfile', '-NonInteractive', '-Command', cmds['check']],
                              env=env, capture_output=True, text=True, timeout=120)
        self.assertIn('.txt', res1.stderr + res1.stdout)
        # 2. Unreplaced <your-name> placeholder is diagnosed by checkCommands:
        cred = home / '.orchestra-agent-kestrel.curlrc'
        cred.write_text('cacert = "C:/Users/<your-name>/.orchestra-agent-kestrel.crt"\n' + self.HEADER + '\n',
                        encoding='utf-8')
        res2 = subprocess.run([POWERSHELL, '-NoProfile', '-NonInteractive', '-Command', cmds['check']],
                              env=env, capture_output=True, text=True, timeout=120)
        self.assertIn('unreplaced placeholder', res2.stderr + res2.stdout)
        # 3. Certificate in Downloads without leading dot is diagnosed by checkCommands and moved by move:
        cred.write_text(self.HEADER + '\n', encoding='utf-8')
        downloads = home / 'Downloads'
        downloads.mkdir()
        (downloads / 'orchestra-agent-kestrel.crt').write_text('PEM-DATA\n', encoding='utf-8')
        res3 = subprocess.run([POWERSHELL, '-NoProfile', '-NonInteractive', '-Command', cmds['check']],
                              env=env, capture_output=True, text=True, timeout=120)
        self.assertIn('Downloads\\orchestra-agent-kestrel.crt', res3.stderr + res3.stdout)
        res_move = subprocess.run([POWERSHELL, '-NoProfile', '-NonInteractive', '-Command', cmds['move']],
                                  env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(0, res_move.returncode, res_move.stderr)
        self.assertTrue((home / '.orchestra-agent-kestrel.crt').exists())
        self.assertFalse((downloads / 'orchestra-agent-kestrel.crt').exists())
        # 4. Nothing in Downloads (Save certificate never clicked): one plain sentence, no raw
        # PowerShell error (kittrial-5bb.342 item 3).
        (home / '.orchestra-agent-kestrel.crt').unlink()
        res_move2 = subprocess.run([POWERSHELL, '-NoProfile', '-NonInteractive', '-Command', cmds['move']],
                                   env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(0, res_move2.returncode, res_move2.stderr)
        self.assertIn('Click Save certificate first, then run this again.', res_move2.stdout)
        self.assertNotIn('ItemNotFoundException', res_move2.stderr)
        self.assertNotIn('Cannot find path', res_move2.stderr)


class TheDialogAndThePageCase(unittest.TestCase):
    """Static checks of what the page offers, where node may not be installed at all."""

    def test_the_agent_guide_declines_guidance_outside_the_owners_limits(self):
        # kittrial-5bb.349 (S-2): the web guide carries the same decline-and-report rule
        # as templates/AGENT_POLL_PROMPT.md and names the coordinator grant.
        setup = SETUP_JS.read_text(encoding='utf-8')
        self.assertIn("agents holding the project's coordinator grant", setup)
        self.assertNotIn('authorized agents', setup)
        self.assertIn("decline any part that conflicts with your owner's limits and report it to your owner and "
                      "the coordinator", setup)

    def test_the_deployment_doc_keeps_its_own_title_first(self):
        # kittrial-5bb.349 (N2): .212 put a top-level guidance heading above the title.
        docs = (ROOT / 'docs' / 'HTTP_DEPLOYMENT.md').read_text(encoding='utf-8').splitlines()
        self.assertEqual(docs[0], '# Office HTTP service: installation, TLS and recovery runbook')
        self.assertIn('## Guidance and onboarding disclosure', docs)
        self.assertNotIn('# Guidance and onboarding disclosure', docs)

    def test_the_guide_says_what_the_credential_file_holds(self):
        # After set-up step 6 without its own certificate it holds three lines (two comments
        # and the header line), not one (N4). With a certificate it holds the curl options too
        # (kittrial-5bb.275).
        setup = SETUP_JS.read_text(encoding='utf-8')
        self.assertIn('It holds three lines: two comment lines (the server address and the certificate '
                      'fingerprint) and then ${headerLine()}.', setup)
        self.assertNotIn('It holds one line,', setup)

    def test_the_prompt_says_what_happens_to_a_symlinked_credential_file(self):
        # A mutant dropping the symlink sentence survives without this (N3).
        setup = SETUP_JS.read_text(encoding='utf-8')
        self.assertIn('If that credential file is a symlink, the rewrite replaces the symlink with a '
                      'regular file and the old target keeps its own content: keep it a regular file.',
                      setup)

    def test_the_dialog_says_what_is_written_and_what_is_left_to_the_person(self):
        # kittrial-5bb.348: one action per screen. The files screen says in one sentence what is
        # written (and that neither file holds the secret); its "More about this" names the files and
        # the prompt alternative; the VS Code screen names the one command the person runs.
        agents = AGENTS_JS.read_text(encoding='utf-8')
        self.assertIn("'Pick the agent’s folder. Two small files are written there; neither holds the secret.'", agents)
        self.assertIn('It writes .orchestra/agent.json and .orchestra/AGENT.md and adds .orchestra/ to an existing .gitignore.', agents)
        self.assertIn("commandLine('Orchestra Bridge: Set up', 'VS Code command')", agents)
        self.assertIn('It chooses this agent from your credential file, confirms the server, trusts the certificate by its fingerprint', agents)
        setup = SETUP_JS.read_text(encoding='utf-8')
        self.assertIn("export const BRIDGE_ROLES = Object.freeze(['worker', 'reviewer']);", setup)

    def test_the_wizard_does_not_pass_null_as_a_child(self):
        # A browser inserts the text "null" for a null child; the wizard used to pass
        # existingChildren[0] || null to replaceChildren (kittrial-5bb.342 review
        # item static-lists-and-null). kittrial-5bb.348: a screen leaves out what does not apply
        # (a null), so the screen list is filtered, and the in-dialog error line never gets one.
        agents = AGENTS_JS.read_text(encoding='utf-8')
        self.assertNotIn('existingChildren[0] || null', agents)
        self.assertIn('screenNode.replaceChildren(...screens[state.screen]().filter((node) => node !== null && node !== undefined && node !== false));', agents)
        self.assertIn('errorLine.replaceChildren(...parts);', agents)

    def test_the_page_writes_no_settings_and_no_ca_file(self):
        agents = AGENTS_JS.read_text(encoding='utf-8')
        setup = SETUP_JS.read_text(encoding='utf-8')
        for source, name in ((agents, 'agents.js'), (setup, 'agentSetup.js')):
            for gone in ('VSCODE_SETTINGS_PATH', 'mergeSettings',
                         'SETTINGS_REFUSED_SENTENCE', 'bridgeSettings'):
                self.assertNotIn(gone, source, '%s still mentions %s' % (name, gone))
            # kittrial-5bb.329 (01a14b60): Step 3 and AGENT.md name orchestraBridge.caFile
            # and warn against system certificate stores, --use-system-ca, and NODE_EXTRA_CA_CERTS.
            self.assertIn('orchestraBridge.caFile', source, name)
            self.assertIn('--use-system-ca', source, name)
            self.assertIn('NODE_EXTRA_CA_CERTS', source, name)
        # The save path writes the two .orchestra files and the .gitignore line, and nothing else.
        save = re.search(r'async function saveSetupFiles\(files\) \{.*?\n\}', agents, re.S).group(0)
        self.assertNotIn('.vscode', save)
        self.assertNotIn('settings.json', save)
        self.assertIn("getFileHandle('.gitignore')", save)
        self.assertIn('.orchestra/', save)

    def test_the_page_asks_for_the_certificate_and_offers_the_save(self):
        agents = AGENTS_JS.read_text(encoding='utf-8')
        self.assertIn("const data = await ctx.api.certificate(); return data && data.certificate ? data : null;", agents)
        self.assertIn("'data-fingerprint': certificate.sha256", agents)
        self.assertIn("onclick: () => saveCertificate(certificate, payload.certificateFile)", agents)
        self.assertIn("const blob = new Blob([certificate.certificate], { type: 'application/x-pem-file' });", agents)
        self.assertIn("download: file.name", agents)
        # The certificate screens are only in the plan when the service has one (kittrial-5bb.348).
        setup = SETUP_JS.read_text(encoding='utf-8')
        self.assertIn("...(hasCertificate ? ['cert-save', 'cert-move'] : [])", setup)
        # The role is still chosen here, one window is one role; worker comes first.
        self.assertIn("role: 'What this agent does',", agents)
        self.assertIn("choice('setup-role', 'worker', 'Works on tasks'", agents)
        self.assertIn("choice('setup-role', 'reviewer', 'Reviews deliveries'", agents)
        api = API_JS.read_text(encoding='utf-8')
        self.assertIn("certificate: () => call('GET', '/v1/service/certificate')", api)

    def test_the_dialog_says_what_the_fingerprint_comparison_proves(self):
        agents = AGENTS_JS.read_text(encoding='utf-8')
        # The one line the person acts on (review item 2) ...
        self.assertIn('In VS Code run “Orchestra Bridge: Set up”: it will show this fingerprint', agents)
        # ... and what comparing it does and does not prove (review item 4).
        self.assertIn('What that comparison proves: the extension reached the same endpoint this page did', agents)
        self.assertIn('anyone who can serve this page can serve his own certificate and his own fingerprint', agents)
        self.assertIn('openssl x509 -in <the certificate file> -noout -fingerprint -sha256', agents)
        docs = (ROOT / 'docs' / 'HTTP_DEPLOYMENT.md').read_text(encoding='utf-8')
        self.assertIn('openssl x509 -in <the certificate file> -noout -fingerprint -sha256', docs)
        self.assertIn('a third party who can serve the page', docs)
        self.assertIn('serves his own certificate and his own fingerprint', docs)

    def test_the_settings_never_hold_the_secret_and_the_rewrite_never_prints_it(self):
        setup = SETUP_JS.read_text(encoding='utf-8')
        rewrite = re.search(r'export function credentialFileCommand\(file, comments.*?\n\}', setup, re.S).group(0)
        self.assertIn('grep -vE', rewrite)
        self.assertIn('chmod 600', rewrite)
        self.assertIn('Regex]::Replace', rewrite)
        # Review 01a12488 item 3: the POSIX temp file is created under umask 077 and the PowerShell
        # form keeps $c in its own scope.
        self.assertIn('( umask 077; ', rewrite)
        self.assertIn('& { $p=', rewrite)
        self.assertIsNone(re.search(r'\bsecret\b|\bcredential\b', re.sub(r"'[^']*'", "''", rewrite)))
        prompt = re.search(r'export function setupPrompt\(payload, \{.*?\n\}', setup, re.S).group(0)
        self.assertIn('The first line is the address the extension reads, so nobody types it', prompt)
        # The steps no longer contradict each other: step 5 names the step-6 command as its one
        # exception and step 6 says exactly what that command does (review 01a12488, item 3).
        self.assertIn('the single exception of step 6', prompt)
        self.assertIn('the one exception to step 5', prompt)
        self.assertIn('nothing is printed and the secret is copied nowhere else', prompt)
        self.assertIn('Do not change any other file in this folder', prompt)
        self.assertNotIn('it never prints or copies what the file holds', prompt)
        self.assertIn('the kit writes no settings file', prompt)
        self.assertNotIn('settings.json', prompt)
        self.assertNotIn('caFile', prompt)

    def test_the_docs_say_what_is_served_and_the_temporary_files_mode(self):
        # Review 01a12488, item 4: the sentences the code and the old summary made untrue.
        docs = (ROOT / 'docs' / 'HTTP_DEPLOYMENT.md').read_text(encoding='utf-8')
        self.assertIn('the certificate the TLS handshake\npresents first, taken from the loaded TLS context', docs)
        self.assertIn('the private key is never served', docs)
        self.assertIn('There is no size cap and no\nper-block cap', docs)
        self.assertIn('umask 077', docs)
        self.assertIn('mode 600', docs)
        self.assertIn('symlink', docs)
        design = (ROOT / 'docs' / 'HTTP_TRANSPORT_DESIGN.md').read_text(encoding='utf-8')
        self.assertNotIn('read capped at 1 MiB', design)
        self.assertIn('the certificate the handshake presents first', design)
        proposal = json.loads((ROOT / 'capability-proposals' /
                               'http.service-own-certificate.json').read_text(encoding='utf-8'))
        summary = proposal['summary']
        self.assertIn('the one the TLS handshake presents first', summary)
        self.assertIn('the private key is never served', summary)
        self.assertIn('no size or per-block cap', summary)
        self.assertIn('umask 077', summary)
        self.assertLessEqual(len(summary), 1200)

    def test_the_route_table_lists_the_certificate_route(self):
        design = (ROOT / 'docs' / 'HTTP_TRANSPORT_DESIGN.md').read_text(encoding='utf-8')
        self.assertIn('| `GET /v1/service/certificate` |', design)

    def test_the_wizard_and_docs_describe_step_by_step_setup_and_bridge_014(self):
        # kittrial-5bb.329: the wizard and docs describe the 3-step screen-by-screen flow,
        # OS selector, Downloads leading-dot move command, zero-placeholder rewrite, and
        # Orchestra Bridge 0.14+ vs older extension fallback.
        docs = (ROOT / 'docs' / 'HTTP_DEPLOYMENT.md').read_text(encoding='utf-8')
        onboarding = (ROOT / 'docs' / 'ONBOARDING.md').read_text(encoding='utf-8')
        for text in ('Step-by-step setup wizard', 'Orchestra Bridge 0.14 or later',
                     'PATCH /v1/agents/me', 'working_directory', 'startIn'):
            self.assertIn(text, docs)
        for text in ('Web personal-agent setup wizard', 'Orchestra Bridge 0.14 or later',
                     'PATCH /v1/agents/me'):
            self.assertIn(text, onboarding)

    def test_windows_terminal_text_is_in_the_doc_and_pointed_to_by_the_wizard(self):
        """kittrial-5bb.377: the Windows terminal fix is upgrading PSReadLine; the policy only allows the install."""
        onboarding = ' '.join((ROOT / 'docs' / 'ONBOARDING.md').read_text(encoding='utf-8').split())
        agents = (ROOT / 'web' / 'js' / 'views' / 'agents.js').read_text(encoding='utf-8')
        heading = '## Windows: VS Code terminals hang or show no output'
        self.assertIn(heading, onboarding)
        section = onboarding[onboarding.index(heading):onboarding.index('## Web personal-agent setup wizard')]
        for text in ('(Get-Module PSReadLine -ListAvailable).Version', '$PSVersionTable.PSVersion',
                     'Set-ExecutionPolicy -Scope CurrentUser RemoteSigned',
                     'Install-Module PSReadLine -Scope CurrentUser -Force -SkipPublisherCheck',
                     'If `Get-ExecutionPolicy -List` shows MachinePolicy or UserPolicy set, '
                     'the command will not take effect; ask IT.',
                     'powershellgallery.com/packages/PSReadLine', 'Unblock-File', 'rename it to `.zip`',
                     'PSReadLine\\2.4.5', '$env:PSModulePath', 'OneDrive',
                     '`[Content_Types].xml`, `_rels`, `package`', 'restart VS Code'):
            with self.subTest(text=text):
                self.assertIn(text, section)
        self.assertNotIn('PowerShell 7', section)
        self.assertNotIn('PowerShell execution policy', onboarding)
        self.assertIn("setupText.osKind(state.os) === 'windows'", agents)
        self.assertIn('“Windows: VS Code terminals hang or show no output” in docs/ONBOARDING.md', agents)
        self.assertNotIn('Windows: PowerShell execution policy', agents)


class ProxyAwareSelfCheckCase(unittest.TestCase):
    """kittrial-5bb.348: every curl the wizard gives bypasses a command-line proxy for the server's
    own host and stops after 20 s, and the self-check says in ONE sentence that a proxy probably
    answered when the answer is not Orchestra's. An office PC's HTTPS_PROXY sent curl to a corporate
    proxy that could not reach the internal server; it answered with its own HTML page (HTTP 503)
    after hanging. These run the real commands in PowerShell and bash against local servers that
    play the proxy's part. Nothing leaves 127.0.0.1."""

    HEADER = 'header = "Authorization: Bearer SECRET-XYZ-123"'
    PAGE = b'<!DOCTYPE html><html><body><h1>Network Error</h1><p>Operation timed out</p></body></html>'

    def serve(self, kind, requests=None, certificate=None):
        import http.server
        page = self.PAGE
        chunked = kind == 'chunked-oversize'

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1' if chunked else 'HTTP/1.0'

            def log_message(self, *args):
                pass

            def do_GET(self):
                if requests is not None:
                    requests.append((self.path, self.headers.get('Authorization')))
                if kind == 'silent':
                    threading.Event().wait(30)      # never answers within curl's 20 s
                    return
                if kind in ('html503', 'html200'):
                    body, status, ctype = page, 503 if kind == 'html503' else 200, 'text/html'
                elif kind == 'kit503':
                    body, status, ctype = b'{"error": {"code": "busy", "message": "The service is busy"}}', 503, 'application/json'
                elif kind in ('oversize', 'chunked-oversize'):
                    body = json.dumps({'agent': {'id': 'a', 'name': 'Z' * (70 * 1024)}}).encode()
                    status, ctype = 200, 'application/json'
                else:
                    body, status, ctype = b'{"agent": {"id": "a", "name": "Kestrel"}}', 200, 'application/json'
                self.send_response(status)
                self.send_header('Content-Type', ctype)
                if chunked:
                    self.send_header('Transfer-Encoding', 'chunked')
                else:
                    self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                try:
                    if chunked:
                        for offset in range(0, len(body), 4096):
                            chunk = body[offset:offset + 4096]
                            self.wfile.write(('%x\r\n' % len(chunk)).encode('ascii') + chunk + b'\r\n')
                        self.wfile.write(b'0\r\n\r\n')
                    else:
                        self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    if kind not in ('oversize', 'chunked-oversize'):
                        raise

        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        server.daemon_threads = True
        if certificate:
            tls = server_context(*certificate)
            server.socket = tls.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        scheme = 'https' if certificate else 'http'
        return '%s://127.0.0.1:%d' % (scheme, server.server_address[1])

    def commands(self, server, *, custom_certificate=False):
        node = shutil.which('node')
        if not node:
            self.skipTest('node is not installed')
        script = ("const m = await import(process.argv[1]);"
                  "const p = m.secretlessPayload({agent:{id:'a',name:'Kestrel',projects:['p1']}}, process.argv[2]);"
                  "const hasCertificate = process.argv[3] === 'cert';"
                  "const comments = m.credentialCommentLines(p.server, 'AB:CD:EF');"
                  "const writer = hasCertificate ? m.credentialFileCommand(p.secretFile, comments,"
                  "{certFile:p.certificateFile, hasCertificate, server:p.server, fromPending:true}) : null;"
                  "console.log(JSON.stringify({check: m.checkCommands(p, {hasCertificate}), test: m.testCommands(p),"
                  " sentence: m.proxySentence(p.server), writer}))")
        out = run_node_module(self, node, script, SETUP_JS.as_uri(), server, 'cert' if custom_certificate else 'plain')
        self.assertEqual(0, out.returncode, out.stderr)
        return json.loads(out.stdout)

    def test_every_wizard_curl_bypasses_the_proxy_for_this_host_and_stops_in_20_s(self):
        cmds = self.commands('https://orchestra.office.example:8443')
        for text in (cmds['check']['powershell'], cmds['check']['posix'], cmds['test']['powershell'], cmds['test']['posix']):
            self.assertIn('--noproxy orchestra.office.example --max-time 20', text)
            self.assertNotIn('--noproxy "*"', text)
            self.assertNotIn('--noproxy *', text)
        self.assertEqual("The answer did not come from Orchestra (a web page, an error without Orchestra's details, "
                         "or no answer in 20 seconds): a proxy probably answered; check HTTPS_PROXY in this shell, "
                         "or ask IT to let this computer reach orchestra.office.example directly.", cmds['sentence'])
        # The agent's own calls in AGENT.md carry the same bypass, with the agent's longer limit.
        node = shutil.which('node')
        script = ("const m = await import(process.argv[1]);"
                  "const p = m.secretlessPayload({agent:{id:'a',name:'Kestrel',projects:['p1']}}, 'https://orchestra.office.example:8443');"
                  "console.log(m.agentGuide(p))")
        guide = run_node_module(self, node, script, SETUP_JS.as_uri()).stdout
        # kittrial-5bb.386 + .650.2: the task-file and lookup lines keep the same bypass and limit
        # too, so the calls counted become eleven (the two in "Every call", step 2, list/download/
        # upload in both shells, and lookup in both shells).
        self.assertEqual(11, guide.count('--noproxy orchestra.office.example --max-time 60'), guide)
        for fragment in ("/v1/projects/PROJECT/tasks/TASK/files'",
                         "/v1/projects/PROJECT/tasks/TASK/files/SHA256'",
                         "/v1/projects/PROJECT/tasks/TASK/files?name=NAME&direction=from-worker'",
                         "/v1/projects/PROJECT/lookup'"):
            self.assertEqual(2, guide.count(fragment), fragment)      # PowerShell and POSIX

    def run_check(self, shell, server, env_extra=None):
        cmds = self.commands(server)
        home = unique_dir('vscode-proxycheck-')
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        (home / '.orchestra-agent-kestrel.curlrc').write_text(self.HEADER + '\n', encoding='utf-8')
        # LOCALAPPDATA too: PowerShell writes its module analysis cache there, and it belongs in the
        # scratch home, not the checkout.
        env = dict(os.environ, USERPROFILE=str(home), HOME=str(home), LOCALAPPDATA=str(home), **(env_extra or {}))
        if shell == 'powershell':
            args = [POWERSHELL, '-NoProfile', '-NonInteractive', '-Command', cmds['check']['powershell']]
        else:
            args = [BASH, '-c', cmds['check']['posix']]
        # The working directory is the scratch home too: a slow run (the 20 s timeout case) still left
        # PowerShell's module analysis cache in the checkout's tests/ folder (kittrial-5bb.361).
        done = subprocess.run(args, env=env, cwd=str(home), capture_output=True, text=True, timeout=120)
        return done, cmds['sentence']

    def shells(self):
        found = []
        if POWERSHELL and os.name == 'nt':
            found.append('powershell')
        if BASH and shutil.which('curl'):
            found.append('bash')
        if not found:
            self.skipTest('neither Windows PowerShell nor bash with curl is installed')
        return found

    @unittest.skipUnless(os.name == 'posix' and BASH and shutil.which('curl'), 'needs local bash and curl')
    def test_setup_checks_the_generated_curlrc_with_one_local_request(self):
        for kind in ('valid', 'oversize'):
            with self.subTest(kind=kind):
                requests = []
                done, _ = self.run_check('bash', self.serve(kind, requests))
                self.assertEqual([('/v1/agents/me', 'Bearer SECRET-XYZ-123')], requests)
                self.assertNotIn('SECRET-XYZ-123', done.stdout + done.stderr)
                if kind == 'valid':
                    self.assertEqual(0, done.returncode, done.stderr)
                    self.assertEqual('a', json.loads(done.stdout)['agent']['id'])
                else:
                    self.assertNotEqual(0, done.returncode)
                    self.assertIn('curl exit 63', done.stderr)
                    self.assertLess(len(done.stdout + done.stderr), 1024)

    @unittest.skipUnless(os.name == 'posix' and BASH and shutil.which('curl'), 'needs local bash and curl')
    def test_setup_documents_curl_limit_for_a_chunked_reply(self):
        requests = []
        done, _ = self.run_check('bash', self.serve('chunked-oversize', requests))
        self.assertEqual([('/v1/agents/me', 'Bearer SECRET-XYZ-123')], requests)
        self.assertNotIn('SECRET-XYZ-123', done.stdout + done.stderr)
        version_line = subprocess.check_output(['curl', '--version'], text=True).splitlines()[0]
        version = tuple(map(int, version_line.split()[1].split('.')[:2]))
        if version >= (8, 4):
            self.assertNotEqual(0, done.returncode)
            self.assertIn('curl exit 63', done.stderr)
        else:
            self.assertEqual(0, done.returncode, done.stderr)
            self.assertEqual(70 * 1024, len(json.loads(done.stdout)['agent']['name']))
        docs = (ROOT / 'docs' / 'HTTP_DEPLOYMENT.md').read_text(encoding='utf-8')
        self.assertTrue('Curl versions before 8.4 cannot enforce that size limit on a chunked reply.' in docs,
                        'The curl diagnostic documentation must state the legacy chunked-response limit.')

    @unittest.skipUnless(os.name == 'posix' and BASH and OPENSSL and shutil.which('curl'),
                         'needs a POSIX shell, curl and OpenSSL')
    def test_setup_creates_and_checks_a_tls_verified_curlrc(self):
        home = unique_dir('vscode-tlscheck-')
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        requests = []
        certificate = make_cert(home, 'server', 'localhost')
        server = self.serve('valid', requests, certificate=certificate)
        commands = self.commands(server, custom_certificate=True)
        local_certificate = home / '.orchestra-agent-kestrel.crt'
        shutil.copyfile(certificate[0], local_certificate)
        pending = home / '.orchestra-agent-kestrel.curlrc.pending'
        pending.write_text(self.HEADER + '\n', encoding='utf-8')
        env = dict(os.environ, HOME=str(home))
        subprocess.run([BASH, '-c', commands['writer']['posix']], env=env, cwd=home,
                       check=True, capture_output=True, text=True, timeout=120)
        check = [BASH, '-c', commands['check']['posix']]
        verified = subprocess.run(check, env=env, cwd=home, check=True,
                                  capture_output=True, text=True, timeout=120)
        self.assertEqual('a', json.loads(verified.stdout)['agent']['id'])
        self.assertEqual([('/v1/agents/me', 'Bearer SECRET-XYZ-123')], requests)
        self.assertNotIn('SECRET-XYZ-123', verified.stdout + verified.stderr)

        # An unrelated certificate leaves the HTTPS connection untrusted.
        wrong_certificate, _ = make_cert(home, 'different', 'localhost')
        shutil.copyfile(wrong_certificate, local_certificate)
        refused = subprocess.run(check, env=env, cwd=home, capture_output=True, text=True, timeout=120)
        self.assertNotEqual(0, refused.returncode)
        self.assertIn('curl exit 60', refused.stderr)
        self.assertEqual(1, len(requests))

    def test_an_html_503_from_a_proxy_is_the_one_sentence(self):
        server = self.serve('html503')
        for shell in self.shells():
            with self.subTest(shell=shell):
                done, sentence = self.run_check(shell, server)
                said = done.stdout + done.stderr
                self.assertIn(sentence, ' '.join(said.split()), said)
                self.assertNotIn('Operation timed out', said)       # the proxy's page is not printed
                self.assertNotIn('$p=', said)                       # nor the command around the sentence

    def test_an_html_page_with_status_200_is_the_one_sentence_too(self):
        # A proxy's own sign-in or block page can come with 200: it is still not Orchestra's JSON.
        server = self.serve('html200')
        for shell in self.shells():
            with self.subTest(shell=shell):
                done, sentence = self.run_check(shell, server)
                said = done.stdout + done.stderr
                self.assertIn(sentence, ' '.join(said.split()), said)
                self.assertNotIn('Network Error', said)

    def test_a_refused_connection_is_not_blamed_on_a_proxy(self):
        # Nothing listens on the port: curl exit 7 is said as it is, in one line, with no command echoed
        # (an ErrorRecord's echo of --noproxy once made every curl failure read as a proxy's).
        import socket
        probe = socket.socket()
        probe.bind(('127.0.0.1', 0))
        port = probe.getsockname()[1]
        probe.close()
        for shell in self.shells():
            with self.subTest(shell=shell):
                done, _ = self.run_check(shell, 'http://127.0.0.1:%d' % port)
                said = done.stdout + done.stderr
                self.assertIn('curl exit 7', said)
                self.assertNotIn('proxy probably answered', said)
                self.assertNotIn('$p=', said)

    def test_no_answer_stops_after_20_s_with_the_one_sentence(self):
        import time
        server = self.serve('silent')
        for shell in self.shells():
            with self.subTest(shell=shell):
                started = time.monotonic()
                done, sentence = self.run_check(shell, server)
                self.assertLess(time.monotonic() - started, 60)
                self.assertIn(sentence, ' '.join((done.stdout + done.stderr).split()))

    def test_the_kits_own_error_is_not_blamed_on_a_proxy(self):
        server = self.serve('kit503')
        for shell in self.shells():
            with self.subTest(shell=shell):
                done, sentence = self.run_check(shell, server)
                said = done.stdout + done.stderr
                self.assertIn('HTTP 503 from Orchestra', said)
                self.assertNotIn('proxy probably answered', said)

    def test_a_proxy_in_the_environment_is_bypassed_for_this_server(self):
        server = self.serve('kit200')
        proxy = self.serve('html503')
        for shell in self.shells():
            with self.subTest(shell=shell):
                done, _ = self.run_check(shell, server, {'http_proxy': proxy, 'HTTP_PROXY': proxy,
                                                         'https_proxy': proxy, 'HTTPS_PROXY': proxy})
                self.assertIn('"name": "Kestrel"', done.stdout, done.stderr)
                self.assertNotIn('proxy probably answered', done.stdout + done.stderr)


class TheQuotesAndTheBrowserRuleCase(unittest.TestCase):
    """kittrial-5bb.361, from the review of kittrial-5bb.360: (1) PowerShell 5.1 ends a single-quoted
    string at U+2018, U+2019, U+201A and U+201B as well as the ASCII quote, so both quote functions
    double all five; (2) the browser copy of the address rule is pinned for $, (, ) and a space one
    by one; (3) the browser rule and the server rule give the same answer on one shared table."""

    QUOTES = "'‘’‚‛"

    def node_json(self, script, *args):
        node = shutil.which('node')
        if not node:
            self.skipTest('node is not installed')
        out = run_node_module(self, node, "const m = await import(process.argv[1]);" + script, SETUP_JS.as_uri(), *args)
        self.assertEqual(0, out.returncode, out.stderr)
        return json.loads(out.stdout)

    def hostile(self):
        """For each PowerShell quote: text that a quote-ending, command-running value would hold."""
        return ['x%s;New-Item -ItemType File PWNED%d;%s' % (quote, index, quote)
                for index, quote in enumerate(self.QUOTES)]

    def test_both_quote_functions_double_every_powershell_quote(self):
        from server_address import ps_quote
        for quote in self.QUOTES:
            self.assertEqual("'a%s%sb'" % (quote, quote), ps_quote('a%sb' % quote))
        values = self.hostile()
        browser = self.node_json("console.log(JSON.stringify(JSON.parse(process.argv[2]).map((t) => m.psQuote(t))))",
                                 json.dumps(values))
        self.assertEqual([ps_quote(value) for value in values], browser)

    def test_a_typographic_quote_runs_nothing_in_real_powershell(self):
        if not POWERSHELL or os.name != 'nt':
            self.skipTest('runs where Windows PowerShell is installed')
        from server_address import ps_quote
        home = unique_dir('ps-quotes-')
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        values = self.hostile()
        # The command goes through a UTF-8 file: a -Command argument would pass through the
        # console code page, which is not what a person's pasted command does.
        script = home / 'quoted.ps1'
        script.write_text('\n'.join('Write-Output %s' % ps_quote(value) for value in values) + '\n', encoding='utf-8-sig')
        done = subprocess.run([POWERSHELL, '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
                               '-Command', '[Console]::OutputEncoding = [Text.Encoding]::UTF8; & %s' % ps_quote(str(script))],
                              cwd=str(home), capture_output=True, timeout=120,
                              env=dict(os.environ, LOCALAPPDATA=str(home)))      # its module cache stays in home
        self.assertEqual(0, done.returncode, done.stderr.decode('utf-8', 'replace'))
        self.assertEqual(values, done.stdout.decode('utf-8').splitlines())
        self.assertEqual([], sorted(p.name for p in home.iterdir() if p.name.startswith('PWNED')))

    def test_the_browser_rule_refuses_each_character(self):
        for character in ('$', '(', ')', ' '):
            with self.subTest(character=character):
                said = self.node_json("console.log(JSON.stringify(m.serverUrlProblem(process.argv[2])))",
                                      'https://h.example/a%sb' % character)
                self.assertEqual('The server address has the character %s, which a server address may not hold.'
                                 % json.dumps(character), said)

    def test_the_browser_rule_and_the_server_rule_agree(self):
        from server_address import public_url_problem
        from test_server_address import ACCEPTED, REFUSED
        table = list(ACCEPTED) + [value for value, _named in REFUSED] + [
            'https://-bad-.example', 'https://bad-.example', 'https://-x', 'https://a..b', 'https://[zz]/',
            'https://[::1', 'https://' + 'a' * 63 + '.example', 'https://' + 'a' * 64 + '.example',
            'https://under_score.example', 'https://h.example.', 'https://[fd00::5]:8443/orc', 'https://[1::2::3]',
            'http://10.0.0.1:0', 'https://h/%2', 'https://h/%41', 'ftp://h.example']
        browser = self.node_json("console.log(JSON.stringify(JSON.parse(process.argv[2]).map((u) => m.serverUrlProblem(u) === null)))",
                                 json.dumps(table))
        server = [public_url_problem(value, 'the table') is None for value in table]
        self.assertEqual([(value, answer) for value, answer in zip(table, server)],
                         [(value, answer) for value, answer in zip(table, browser)])
        self.assertIn(False, server)
        self.assertIn(True, server)


class TheServerAddressStaysTextCase(unittest.TestCase):
    """kittrial-5bb.360: a server address is single-quoted in every command the wizard and AGENT.md
    give, so even a hostile value (one the server would refuse; set here directly, past that check)
    runs nothing in real bash or PowerShell. And --noproxy takes an IPv6 address without its
    brackets, which curl needs to bypass the proxy (review of kittrial-5bb.348)."""

    HOSTILE_SH = "http://127.0.0.1:1/x$(touch PWNED1)`touch PWNED2`';touch PWNED3;'"
    HOSTILE_PS = "http://127.0.0.1:1/x$(New-Item -ItemType File PWNED4)';New-Item -ItemType File PWNED5;'"
    PAGE = ProxyAwareSelfCheckCase.PAGE     # for the borrowed proxy-like server

    def commands(self, server):
        node = shutil.which('node')
        if not node:
            self.skipTest('node is not installed')
        script = ("const m = await import(process.argv[1]);"
                  "const good = m.secretlessPayload({agent:{id:'a',name:'Kestrel',projects:['p1']}}, 'https://ok.example');"
                  "const p = Object.assign({}, good, {server: process.argv[2]});"
                  "const guide = m.agentGuide(p).split('\\n');"
                  "console.log(JSON.stringify({test: m.testCommands(p), check: m.checkCommands(p),"
                  " rewrite: m.credentialFileCommand(p.secretFile, m.credentialCommentLines(process.argv[2], null)),"
                  " guidePs: guide.filter((l) => l.startsWith('- Windows (PowerShell): ')).map((l) => l.slice(24)),"
                  " guideSh: guide.filter((l) => l.startsWith('- macOS/Linux: ')).map((l) => l.slice(15)),"
                  " refused: m.secretlessPayload({agent:{id:'a',name:'Kestrel',projects:[]}}, process.argv[2])}))")
        out = run_node_module(self, node, script, SETUP_JS.as_uri(), server)
        self.assertEqual(0, out.returncode, out.stderr)
        return json.loads(out.stdout)

    def home(self):
        home = unique_dir('vscode-hostile-')
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        (home / '.orchestra-agent-kestrel.curlrc').write_text('header = "Authorization: Bearer S3"\n', encoding='utf-8')
        return home

    def test_a_hostile_address_runs_nothing_in_bash(self):
        if not BASH or not shutil.which('curl'):
            self.skipTest('bash with curl is not installed')
        cmds = self.commands(self.HOSTILE_SH)
        self.assertEqual('<ORCHESTRA_SERVER_URL>', cmds['refused']['server'])     # the wizard never builds from it
        self.assertTrue(cmds['refused']['serverRefused'])
        # kittrial-5bb.386 + .650.2: the "Every call" line, the task-file list/download/upload
        # lines, and the lookup line.
        self.assertEqual(5, len(cmds['guideSh']))
        home = self.home()
        env = dict(os.environ, HOME=str(home), USERPROFILE=str(home))
        for command in [cmds['test']['posix'], cmds['check']['posix'], cmds['rewrite']['posix']] + cmds['guideSh']:
            with self.subTest(command=command[:60]):
                subprocess.run([BASH, '-c', command], cwd=str(home), env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual([], sorted(p.name for p in home.iterdir() if p.name.startswith('PWNED')))
        self.assertIn('# server = ' + self.HOSTILE_SH,
                      (home / '.orchestra-agent-kestrel.curlrc').read_text(encoding='utf-8'))    # kept as text

    def test_a_hostile_address_runs_nothing_in_powershell(self):
        if not POWERSHELL or os.name != 'nt':
            self.skipTest('runs where Windows PowerShell is installed')
        cmds = self.commands(self.HOSTILE_PS)
        self.assertEqual(5, len(cmds['guidePs']))       # kittrial-5bb.386 + .650.2: task-file + lookup lines run too
        home = self.home()
        env = dict(os.environ, HOME=str(home), USERPROFILE=str(home), LOCALAPPDATA=str(home))
        for command in [cmds['test']['powershell'], cmds['check']['powershell'], cmds['rewrite']['powershell']] + cmds['guidePs']:
            with self.subTest(command=command[:60]):
                subprocess.run([POWERSHELL, '-NoProfile', '-NonInteractive', '-Command', command], cwd=str(home),
                               env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual([], sorted(p.name for p in home.iterdir() if p.name.startswith('PWNED')))
        self.assertIn('# server = ' + self.HOSTILE_PS,
                      (home / '.orchestra-agent-kestrel.curlrc').read_text(encoding='utf-8'))

    def test_noproxy_takes_an_ipv6_address_without_its_brackets(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('node is not installed')
        script = ("const m = await import(process.argv[1]);"
                  "console.log(JSON.stringify(['https://[::1]:8443', 'http://[fd00::5]/orc', 'https://h.example:1'].map((u) => m.curlFlags(u))))")
        out = run_node_module(self, node, script, SETUP_JS.as_uri())
        self.assertEqual(['--noproxy ::1 --max-time 20', '--noproxy fd00::5 --max-time 20', '--noproxy h.example --max-time 20'],
                         json.loads(out.stdout))

    def test_curl_bypasses_the_proxy_for_an_ipv6_server(self):
        # Where IPv6 loopback works: the server on [::1], http_proxy pointing at a proxy-like page.
        import http.server
        import socket

        class Server(http.server.ThreadingHTTPServer):
            address_family = socket.AF_INET6

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                body = b'{"agent": {"id": "a", "name": "Kestrel"}}'
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        try:
            server = Server(('::1', 0), Handler)
        except OSError:
            self.skipTest('IPv6 loopback is not available here')
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        proxy = ProxyAwareSelfCheckCase.serve(self, 'html503')
        url = 'http://[::1]:%d' % server.server_address[1]
        cmds = ProxyAwareSelfCheckCase.commands(self, url)
        home = self.home()
        env = dict(os.environ, HOME=str(home), USERPROFILE=str(home), LOCALAPPDATA=str(home),
                   http_proxy=proxy, HTTP_PROXY=proxy)
        ran = 0
        if BASH and shutil.which('curl'):
            done = subprocess.run([BASH, '-c', cmds['test']['posix']], env=env, capture_output=True, text=True, timeout=60)
            self.assertIn('"name": "Kestrel"', done.stdout, done.stderr)
            ran += 1
        if POWERSHELL and os.name == 'nt':
            done = subprocess.run([POWERSHELL, '-NoProfile', '-NonInteractive', '-Command', cmds['test']['powershell']],
                                  env=env, capture_output=True, text=True, timeout=120)
            self.assertIn('"name": "Kestrel"', done.stdout, done.stderr)
            ran += 1
        if not ran:
            self.skipTest('neither bash with curl nor Windows PowerShell is installed')


if __name__ == '__main__':
    unittest.main()

"""Certificate pinning for the Proxmox client: a self-signed certificate is accepted only when its fingerprint matches."""
import hashlib
import http.server
import json
import os
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from purrmox.proxmox import ProxmoxClient, ProxmoxError, normalize_pin  # noqa: E402


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"data": [{"id": "node/pve"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@unittest.skipUnless(shutil.which("openssl"), "openssl is not installed")
class PinTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        key, crt = os.path.join(cls.tmp, "k.pem"), os.path.join(cls.tmp, "c.pem")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key, "-out", crt, "-days", "2",
                        "-subj", "/CN=pve.test"], check=True, capture_output=True)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(crt, key)
        cls.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        cls.server.socket = ctx.wrap_socket(cls.server.socket, server_side=True)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        der = ssl.PEM_cert_to_DER_cert(open(crt).read())
        cls.fp = hashlib.sha256(der).hexdigest().upper()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def client(self, **kw):
        return ProxmoxClient("127.0.0.1", "u@pve!t", "secret", port=self.port, timeout=5, **kw)

    def test_matching_pin_is_accepted_in_any_notation(self):
        for pin in (self.fp, ":".join(self.fp[i:i + 2] for i in range(0, 64, 2)), self.fp.lower()):
            self.assertEqual(self.client(pin_sha256=pin)._get("/cluster/resources"), [{"id": "node/pve"}])

    def test_wrong_pin_is_refused(self):
        with self.assertRaises(ProxmoxError):
            self.client(pin_sha256="00" * 32)._get("/cluster/resources")

    def test_self_signed_certificate_is_refused_without_pin_and_verify(self):
        with self.assertRaises(ProxmoxError):
            self.client(verify_ssl=True)._get("/cluster/resources")

    def test_normalize_pin(self):
        self.assertIsNone(normalize_pin(None))
        self.assertIsNone(normalize_pin(""))
        self.assertEqual(normalize_pin("ab" * 32), ":".join(["AB"] * 32))
        with self.assertRaises(ValueError):
            normalize_pin("zz" * 32)
        with self.assertRaises(ValueError):
            normalize_pin("abcd")


if __name__ == "__main__":
    unittest.main()

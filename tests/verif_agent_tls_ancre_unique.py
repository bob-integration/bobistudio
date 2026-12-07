#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""The agent TLS session trusts OUR CA and nothing else (app/deploy.py, 2026-12-05).

`requests` sets `ca_certs` to its public bundle (certifi) on every connection, and urllib3 loads
it into the SSL context the adapter shares: after one call to an agent, the controller trusted
~120 public CAs, with hostname checking off by design — any publicly issued certificate passed
for a container agent, and received the agent token. Checked here, offline (throwaway CA, local
TLS server):
  1. after calls, the shared context still holds exactly one CA;
  2. the chain stays required, even when a caller passes verify=False;
  3. a server whose certificate comes from ANOTHER CA is refused.

    ./venv/bin/python tests/verif_agent_tls_ancre_unique.py
"""
import datetime
import http.server
import os
import ssl
import sys
import tempfile
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cryptography import x509                                                 # noqa: E402
from cryptography.hazmat.primitives import hashes, serialization              # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec                      # noqa: E402
from cryptography.x509.oid import NameOID                                     # noqa: E402

import requests                                                               # noqa: E402

from app import deploy                                                        # noqa: E402

ko = 0
TMP = tempfile.mkdtemp(prefix="verif_tls_")


def verifie(cond, libelle, detail=None):
    global ko
    print(("  ✓ " if cond else "  ✗ ") + libelle + ("" if cond or detail is None else f"  [{detail}]"))
    if not cond:
        ko += 1


def _nom(cn):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])


def _ecrire(nom, cert, cle):
    pc, pk = os.path.join(TMP, nom + ".crt"), os.path.join(TMP, nom + ".key")
    with open(pc, "wb") as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM))
    with open(pk, "wb") as f:
        f.write(cle.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                  serialization.NoEncryption()))
    return pc, pk


def ca(cn):
    k = ec.generate_private_key(ec.SECP256R1())
    now = datetime.datetime.now(datetime.timezone.utc)
    c = (x509.CertificateBuilder().subject_name(_nom(cn)).issuer_name(_nom(cn))
         .public_key(k.public_key()).serial_number(x509.random_serial_number())
         .not_valid_before(now - datetime.timedelta(days=1))
         .not_valid_after(now + datetime.timedelta(days=2))
         .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
         .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=True, crl_sign=True,
                                      content_commitment=False, key_encipherment=False,
                                      data_encipherment=False, key_agreement=False,
                                      encipher_only=False, decipher_only=False), critical=True)
         .add_extension(x509.SubjectKeyIdentifier.from_public_key(k.public_key()), critical=False)
         .sign(k, hashes.SHA256()))
    return c, k


def feuille(cn, ca_c, ca_k):
    k = ec.generate_private_key(ec.SECP256R1())
    now = datetime.datetime.now(datetime.timezone.utc)
    c = (x509.CertificateBuilder().subject_name(_nom(cn)).issuer_name(ca_c.subject)
         .public_key(k.public_key()).serial_number(x509.random_serial_number())
         .not_valid_before(now - datetime.timedelta(days=1))
         .not_valid_after(now + datetime.timedelta(days=2))
         .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_k.public_key()),
                        critical=False)
         .sign(ca_k, hashes.SHA256()))
    return c, k


notre_ca, notre_cle = ca("bobi-test-ca")
autre_ca, autre_cle = ca("other-ca")
p_ca, _ = _ecrire("ca", notre_ca, notre_cle)
p_srv, k_srv = _ecrire("srv", *feuille("agent", notre_ca, notre_cle))
p_rogue, k_rogue = _ecrire("rogue", *feuille("agent", autre_ca, autre_cle))


class _H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *a):
        pass


def serveur(cert, key):
    srv = http.server.HTTPServer(("127.0.0.1", 0), _H)
    sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    sctx.load_cert_chain(cert, key)
    srv.socket = sctx.wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return "https://127.0.0.1:%d/status" % srv.server_address[1]


ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=p_ca)
ctx.check_hostname = False
s = requests.Session()
s.mount("https://", deploy._NoHostnameHTTPSAdapter(ctx))

print("1. one trust anchor after calls")
url = serveur(p_srv, k_srv)
for _ in range(3):
    r = s.get(url, timeout=5)
verifie(r.status_code == 200, "our agent answers")
n = ctx.cert_store_stats()["x509_ca"]
verifie(n == 1, "★★★ the shared context still holds exactly ONE CA", n)

print("2. chain stays required")
try:
    s.get(url, timeout=5, verify=False)
except Exception:                                                           # noqa: BLE001
    pass
verifie(ctx.verify_mode == ssl.CERT_REQUIRED, "verify=False does not turn verification off",
        ctx.verify_mode)

print("3. another CA is refused")
url_rogue = serveur(p_rogue, k_rogue)
try:
    s.get(url_rogue, timeout=5)
    verifie(False, "★★★ certificate from another CA refused", "accepted")
except requests.exceptions.SSLError:
    verifie(True, "★★★ certificate from another CA refused")

print("\n%s" % ("OK" if not ko else "%d FAILURE(S)" % ko))
sys.exit(1 if ko else 0)

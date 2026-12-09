#!/usr/bin/env python3
"""bundlecrypt - PROJ-N-GCM file encryption for the offsite config-backup bundle.
  bundlecrypt.py keygen                 print a new key (base64, 32 bytes)
  bundlecrypt.py enc IN OUT [KEYFILE]   encrypt
  bundlecrypt.py dec IN OUT [KEYFILE]   decrypt (fails loudly on wrong key / tampering)
Key file default: $SECRETS_DIR/<secret-file>   Needs python3 + 'cryptography'."""
import sys, os, base64
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
MAGIC = b"BKBUNDLE1\0"
def load(kf):
    return base64.b64decode(open(kf or os.path.expanduser("$SECRETS_DIR/<secret-file>")).read().strip())
def main(a):
    if len(a) >= 1 and a[0] == "keygen": print(base64.b64encode(os.urandom(32)).decode()); return 0
    if len(a) < 3 or a[0] not in ("enc", "dec"): sys.stderr.write(__doc__); return 2
    k = load(a[3] if len(a) > 3 else None); data = open(a[1], "rb").read()
    if a[0] == "enc":
        n = os.urandom(12); out = MAGIC + n + AESGCM(k).encrypt(n, data, MAGIC)
    else:
        if not data.startswith(MAGIC): sys.stderr.write("not a bundlecrypt file\n"); return 1
        out = AESGCM(k).decrypt(data[len(MAGIC):len(MAGIC)+12], data[len(MAGIC)+12:], MAGIC)
    tmp = a[2] + ".tmp"; open(tmp, "wb").write(out); os.replace(tmp, a[2]); return 0
sys.exit(main(sys.argv[1:]))

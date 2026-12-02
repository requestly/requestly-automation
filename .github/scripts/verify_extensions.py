#!/usr/bin/env python3
"""Fail unless every shipped extension binary traces back to Google's or Mozilla's store signature.

- requestly.crx: a valid CRX3 signed by the Chrome Web Store publisher key and by the developer key
  of Requestly's Web Store listing. Every signature in the header must verify, as Chrome requires.
- requestly-unpacked/: must equal the signed CRX's contents byte-for-byte (index.js ships it too).
- requestly.xpi: a valid Mozilla AMO signature for extension@requestly.in, chained to the pinned AMO
  root, with every file covered by the signed manifest. Cert expiry is ignored, as Firefox does.

Old builds pass as long as they were store-signed; nothing here depends on time or network.
Needs python3 (3.9+) and OpenSSL 3 (macOS's default LibreSSL can't build the AMO chain).
"""
import base64, hashlib, os, subprocess, sys, tempfile, zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
EXT = os.path.join(ROOT, "extensions")
AMO_ROOT = os.path.join(ROOT, ".github", "mozilla-amo-root.pem")  # Firefox: security/manager/ssl/addons-public.pem
ADDON_ID = "extension@requestly.in"
CRX_ID = "mdnleldcmiljblolnjhpnblkcekpdkpa"  # chromewebstore.google.com/detail/mdnleldcmiljblolnjhpnblkcekpdkpa
# kPublisherKeyHash in Chromium components/crx_file/crx_verifier.cc (unchanged since CRX3 shipped in 2017).
# A set, so a future Google key rotation is a one-line addition.
CWS_PUBLISHER_KEY_SHA256 = {"61f7f2a6bfcf74cd0bc1fe2497cc9b04254c658f79f2145392867ea8366367cf"}
# CRX3 header field -> DER OID its key must use (in the SPKI's leading AlgorithmIdentifier), as Chromium enforces.
PROOF_KEY_OID = {2: bytes.fromhex("06092a864886f70d010101"),  # sha256_with_rsa   -> rsaEncryption
                 3: bytes.fromhex("06072a8648ce3d0201")}       # sha256_with_ecdsa -> id-ecPublicKey
errors = []


def zip_files(path):
    with zipfile.ZipFile(path) as z:  # zipfile tolerates the CRX3 header before the zip
        names = [n for n in z.namelist() if not n.endswith("/")]
        if len(names) != len(set(names)):  # z.read() would only ever see the last copy
            errors.append(f"{os.path.basename(path)}: duplicate zip entries")
        return {n: z.read(n) for n in names}


def openssl(*args):
    return subprocess.run(["openssl", *args], capture_output=True, text=True)


# ---------- Chrome ----------

def proto_fields(buf):
    """Yield (field_number, bytes) for length-delimited protobuf fields; skip other wire types."""
    i = 0

    def varint():
        nonlocal i
        v = shift = 0
        while True:
            c = buf[i]
            i += 1
            v |= (c & 0x7F) << shift
            shift += 7
            if c < 0x80:
                return v

    while i < len(buf):
        tag = varint()
        wire = tag & 7
        if wire == 0:
            varint()
        elif wire == 1:
            i += 8
        elif wire == 5:
            i += 4
        elif wire == 2:
            n = varint()
            if i + n > len(buf):
                raise ValueError("truncated protobuf field")
            yield tag >> 3, buf[i:i + n]
            i += n
        else:
            raise ValueError(f"unsupported protobuf wire type {wire}")
        if i > len(buf):  # a fixed-width field ran past the end
            raise ValueError("truncated protobuf field")


def to_id(raw16):
    return "".join("abcdefghijklmnop"[b >> 4] + "abcdefghijklmnop"[b & 15] for b in raw16)


def ext_id(key_der):
    return to_id(hashlib.sha256(key_der).digest()[:16])


def check_crx_signature(crx):
    if crx[:4] != b"Cr24" or int.from_bytes(crx[4:8], "little") != 3:
        return errors.append("crx: not a CRX3 file")
    n = int.from_bytes(crx[8:12], "little")
    header, archive = crx[12:12 + n], crx[12 + n:]
    if b"PK\x05\x06" in header or b"PK\x06\x07" in header:  # same rejection as Chromium
        return errors.append("crx: zip end-of-directory marker inside the header")
    try:
        proofs, signed = [], b""
        for f, v in proto_fields(header):
            if f in PROOF_KEY_OID:  # AsymmetricKeyProof{1: key, 2: sig}
                p = dict(proto_fields(v))
                key = p.get(1, b"")
                if PROOF_KEY_OID[f] not in key[:24]:
                    return errors.append(f"crx: header field {f} holds the wrong key type (Chrome rejects this)")
                proofs.append((key, p.get(2, b"")))
            elif f == 10000:  # signed_header_data: SignedData{1: crx_id}
                signed = v
        crx_id = dict(proto_fields(signed)).get(1, b"")
    except (ValueError, IndexError) as e:
        return errors.append(f"crx: malformed header: {e}")

    if to_id(crx_id) != CRX_ID:
        return errors.append(f"crx: built for a different extension ID (want {CRX_ID})")

    msg = b"CRX3 SignedData\x00" + len(signed).to_bytes(4, "little") + signed + archive
    signers = set()
    with tempfile.TemporaryDirectory() as t:
        with open(f"{t}/msg", "wb") as fh:
            fh.write(msg)
        for i, (key, sig) in enumerate(proofs):
            with open(f"{t}/key", "wb") as fh:
                fh.write(key)
            with open(f"{t}/sig", "wb") as fh:
                fh.write(sig)
            if openssl("dgst", "-sha256", "-keyform", "DER", "-verify", f"{t}/key",
                       "-signature", f"{t}/sig", f"{t}/msg").returncode != 0:
                errors.append(f"crx: signature #{i} does not verify (file modified after signing)")
            else:
                signers.add(key)
    if not any(hashlib.sha256(k).hexdigest() in CWS_PUBLISHER_KEY_SHA256 for k in signers):
        errors.append("crx: not signed by the Chrome Web Store")
    if not any(ext_id(k) == CRX_ID for k in signers):
        errors.append(f"crx: not signed by the developer key of {CRX_ID}")


def check_crx():
    path = os.path.join(EXT, "requestly.crx")
    with open(path, "rb") as fh:
        check_crx_signature(fh.read())

    packed = zip_files(path)
    packed.pop("_metadata/verified_contents.json", None)  # added and signed by the Web Store
    src_dir = os.path.join(EXT, "requestly-unpacked")
    unpacked = {}
    for d, _, files in os.walk(src_dir):
        for f in files:
            rel = os.path.relpath(os.path.join(d, f), src_dir).replace(os.sep, "/")
            # ponytail: Chrome writes these rule indexes into the folder when it loads it unpacked;
            # they have no signed counterpart, so they're the one unverified path. Delete them from
            # git (Chrome regenerates them) if security wants zero exceptions.
            if not rel.startswith("_metadata/generated_indexed_rulesets/"):
                with open(os.path.join(d, f), "rb") as fh:
                    unpacked[rel] = fh.read()
    for n in sorted(packed.keys() | unpacked.keys()):
        if packed.get(n) != unpacked.get(n):
            errors.append(f"crx: {n} differs from requestly-unpacked/ (or exists in only one)")


# ---------- Firefox ----------

def jar_sections(text):
    """Parse a JAR manifest into a list of {key: value} dicts (handles 72-byte line wrapping)."""
    lines = []
    for line in text.replace("\r\n", "\n").split("\n"):  # not splitlines(): it also splits on \x1c, \x85, ...
        if line.startswith(" ") and lines:
            lines[-1] += line[1:]
        else:
            lines.append(line)
    sections, cur = [], {}
    for line in lines + [""]:
        if not line:
            if cur:
                sections.append(cur)
            cur = {}
        else:
            k, _, v = line.partition(": ")
            cur[k] = v
    return sections


def sha256_b64(data):
    return base64.b64encode(hashlib.sha256(data).digest()).decode()


def check_xpi():
    xpi = zip_files(os.path.join(EXT, "requestly.xpi"))
    mf, sf, rsa = (xpi.get(f"META-INF/{n}") for n in ("manifest.mf", "mozilla.sf", "mozilla.rsa"))
    if not (mf and sf and rsa):
        return errors.append("xpi: missing Mozilla signature files in META-INF/")

    # 1. mozilla.rsa is a valid AMO signature over mozilla.sf, issued for exactly our add-on ID.
    with tempfile.TemporaryDirectory() as t:
        for name, data in (("sf", sf), ("rsa", rsa)):
            with open(os.path.join(t, name), "wb") as fh:
                fh.write(data)
        signer = os.path.join(t, "signer.pem")
        # -no-CApath/-no-CAstore: trust ONLY the pinned AMO root, not the system CAs OpenSSL loads by default.
        # -no_check_time: Firefox ignores signing-cert expiry; without it this fails in 2035 on an unchanged file.
        r = openssl("cms", "-verify", "-binary", "-inform", "DER", "-in", f"{t}/rsa", "-content", f"{t}/sf",
                    "-CAfile", AMO_ROOT, "-no-CApath", "-no-CAstore", "-purpose", "any", "-no_check_time",
                    "-signer", signer, "-out", os.devnull)
        if r.returncode != 0:
            return errors.append(f"xpi: Mozilla signature does not verify against pinned AMO root: {r.stderr.strip()}")
        subj = openssl("x509", "-in", signer, "-noout", "-subject", "-nameopt", "RFC2253").stdout
        if f"CN={ADDON_ID}" not in subj.strip().replace("subject=", "", 1).split(","):
            errors.append(f"xpi: signed for a different add-on: {subj.strip()}")

    # 2. mozilla.sf vouches for manifest.mf ...
    if jar_sections(sf.decode())[0].get("SHA256-Digest-Manifest") != sha256_b64(mf):
        errors.append("xpi: META-INF/manifest.mf does not match the signed mozilla.sf")

    # 3. ... and manifest.mf vouches for every other file, with nothing extra.
    signed = {s["Name"]: s.get("SHA256-Digest") for s in jar_sections(mf.decode()) if "Name" in s}
    sig_files = {"META-INF/manifest.mf", "META-INF/mozilla.sf", "META-INF/mozilla.rsa"}
    content = {n: d for n, d in xpi.items() if n not in sig_files}
    for n in sorted(signed.keys() | content.keys()):
        if n not in content:
            errors.append(f"xpi: {n} is signed but missing")
        elif signed.get(n) != sha256_b64(content[n]):
            errors.append(f"xpi: {n} is not covered by the signature (modified or added)")


if "LibreSSL" in openssl("version").stdout:  # works on OpenSSL 3.x and 4.x
    sys.exit("needs OpenSSL 3+, not LibreSSL (macOS: PATH=/opt/homebrew/opt/openssl@3/bin:$PATH)")
for check in (check_crx, check_xpi):
    try:
        check()
    except Exception as e:  # e.g. a corrupt zip: still fail, but keep the other findings readable
        errors.append(f"{check.__name__}: {type(e).__name__}: {e}")
if errors:
    print("\n".join(errors), file=sys.stderr)
    sys.exit(1)
print("OK: requestly.crx (Chrome Web Store-signed) == requestly-unpacked/, requestly.xpi (Mozilla-signed)")

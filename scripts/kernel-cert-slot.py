#!/usr/bin/env python3
"""Add a build's module certs to a cached x86_64 kernel, without recompiling or relinking it.

The kernel is built with CONFIG_SYSTEM_EXTRA_CERTIFICATE, which reserves space right after the
compiled-in cert list (certs/system_certificates.S). patches-sonic/certs-extra-cert-fill.patch fills
it with a header and incompressible bytes, so kbuild's zstd payload keeps room for certs inserted
later, and the header locates the space and its counters (no System.map needed).

  insert <bzImage> <certs.pem>  per build, before vmlinuz is EFI-signed
      Decompresses the payload, writes the certs into the space after the compiled-in list and
      updates system_extra_cert_used and system_certificate_list_size, as scripts/insert-sys-cert
      does, recompresses it with kbuild's settings (never bigger, as the fill didn't compress),
      zero-pads it to the linked length, updates the bzImage CRC if there is one, and checks the result.

  check <vmlinuz> <certs.pem>  after signing: fails unless the payload has those certs inserted
"""
import base64
import os
import re
import struct
import subprocess
import sys
import zlib
from pathlib import Path

MAGIC = b"KCERTSLT"
HDR = struct.Struct("<8s3I")  # magic, size, offsets of system_extra_cert_used and system_certificate_list_size
ZSTD = ("-22", "--ultra")  # kbuild's cmd_zstd22_with_size (scripts/Makefile.lib)
SEED = 0x2545F491  # the patch's xorshift32 seed


def die(msg):
    sys.exit(f"kernel-cert-slot: error: {msg}")


def zstd(args, data):
    # ZSTD_CLEVEL / ZSTD_NBTHREADS would change the output
    env = {k: v for k, v in os.environ.items() if not k.startswith("ZSTD_")}
    r = subprocess.run(["zstd", *args, "-c"], input=data, capture_output=True, env=env)
    if r.returncode:
        die(f"zstd {' '.join(args)}: {r.stderr.decode().strip()}")
    return r.stdout


def fill(n):
    """The patch's fill: low bytes of xorshift32 from SEED."""
    x, out = SEED, bytearray(n)
    for i in range(n):
        x ^= x << 13 & 0xFFFFFFFF
        x ^= x >> 17
        x ^= x << 5 & 0xFFFFFFFF
        out[i] = x & 0xFF
    return bytes(out)


def frame_size(b):
    """Length of the zstd frame at the start of b, where the kernel's decompressor stops
    (zstd_find_frame_compressed_size(); lib/decompress_unzstd.c ignores what follows)."""
    if b[:4] != b"\x28\xb5\x2f\xfd":
        die("not a zstd frame")
    d = b[4]
    single = d >> 5 & 1
    k = 5 + (not single) + (0, 1, 2, 4)[d & 3] + (single, 2, 4, 8)[d >> 6]
    while k + 3 <= len(b):
        h = int.from_bytes(b[k:k + 3], "little")
        k += 3 + (1 if h >> 1 & 3 == 1 else h >> 3)
        if h & 1:
            return k + 4 * (d >> 2 & 1)
    die("truncated zstd frame")


def der_len(b, i):
    """Length of the certificate at b[i:], in the only form the kernel's loader takes (x509_loader.c)."""
    if b[i:i + 2] != b"\x30\x82":
        return 0
    return int.from_bytes(b[i + 2:i + 4], "big") + 4


def payload(img):
    if img[0x202:0x206] != b"HdrS":
        die("not an x86 bzImage")
    off, n = struct.unpack_from("<II", img, 0x248)
    a = ((img[0x1F1] or 4) + 1) * 512 + off
    if n < 8 or a + n > len(img):
        die("unexpected payload offset or length")
    return a, n


def signed(img):
    """Whether the image has an EFI signature, i.e. its PE header's certificate table entry is set."""
    pe = struct.unpack_from("<I", img, 0x3C)[0]
    if img[pe:pe + 4] != b"PE\0\0":
        return False  # no EFI stub
    opt = pe + 4 + 20  # optional header: after the PE signature and the COFF header
    entry = opt + 112 + 4 * 8  # PE32+ data directory 4 of 8-byte entries
    return any(img[entry:entry + 8])


def crc(img):
    return zlib.crc32(bytes(img[:-4])) ^ 0xFFFFFFFF


def slot(data):
    """The unfilled cert space in the decompressed payload: (offset, size, used and list size
    offsets, compiled-in list length)."""
    s = data.find(MAGIC)
    if s < 0 or data.find(MAGIC, s + 1) >= 0:
        die("no unfilled cert space (certs already inserted, or no certs-extra-cert-fill.patch)")
    _, size, used, lsize = HDR.unpack_from(data, s)
    if not HDR.size < size <= used < size + 4 or lsize < used + 4 or s + lsize + 8 > len(data):
        die("unexpected cert space header")
    if data[s + HDR.size:s + size] != fill(size - HDR.size) or any(data[s + size:s + used + 4]):
        die("cert space or system_extra_cert_used not as built")
    compiled = struct.unpack_from("<Q", data, s + lsize)[0]
    # the compiled-in list ends where the space starts
    i = s - compiled
    while 0 <= i < s and der_len(data, i):
        i += der_len(data, i)
    if compiled == 0 or i != s:
        die("system_certificate_list_size doesn't match the certs before the space")
    return s, size, used, lsize, compiled


def read_certs(pem):
    text, certs = Path(pem).read_text(), []
    blocks = re.findall(r"-----BEGIN CERTIFICATE-----(.*?)-----END CERTIFICATE-----", text, re.S)
    if len(blocks) != text.count("-----BEGIN "):
        die(f"{pem}: has PEM blocks other than CERTIFICATE")
    for b64 in blocks:
        der = base64.b64decode("".join(b64.split()), validate=True)
        if der_len(der, 0) != len(der) or subprocess.run(
                ["openssl", "x509", "-inform", "DER", "-noout"], input=der, capture_output=True).returncode:
            die(f"{pem}: a certificate the kernel can't load")
        certs.append(der)
    if not certs:
        die(f"{pem}: no certificates")
    return certs


def insert(path, pem):
    img = bytearray(Path(path).read_bytes())
    a, n = payload(img)
    if signed(img):
        die(f"{path}: already signed")
    has_crc = crc(img) == struct.unpack_from("<I", img, len(img) - 4)[0]  # none since Linux 6.15
    p = bytes(img[a:a + n])
    out_len = struct.unpack_from("<I", p, n - 4)[0]
    flen = frame_size(p)
    if any(p[flen:n - 4]):
        die(f"{path}: unexpected payload layout")
    old = zstd(("-d",), p[:flen])
    if len(old) != out_len:
        die(f"{path}: payload doesn't decompress to its recorded size")
    s, size, used, lsize, compiled = slot(old)
    certs = read_certs(pem)
    der = b"".join(certs)
    if len(der) > size:
        die(f"{pem}: {len(certs)} certs, {len(der)} bytes, for a {size}-byte space")
    new = bytearray(old)
    new[s:s + size] = der + bytes(size - len(der))
    struct.pack_into("<I", new, s + used, len(der))
    struct.pack_into("<Q", new, s + lsize, compiled + len(der))
    frame = zstd(ZSTD, new)
    gap = n - 4 - len(frame)
    # arch/x86/boot/header.S places the payload so it ends (out_len >> 8) + 128K past the decompressed
    # kernel, which an in-place decompression of any zstd frame keeps under 128K + 3 bytes per 128K
    # block + 22; the frame ends gap bytes earlier, using some of the rest.
    if gap < 0:
        die(f"recompressed frame grew: {flen} -> {len(frame)} bytes (zstd version change?)")
    if gap > (out_len >> 8) - 3 * ((out_len >> 17) + 1) - 64:
        die(f"recompressed frame {gap} bytes shorter, more than the in-place decompression margin allows")
    p2 = frame + bytes(gap) + p[-4:]
    if frame_size(p2) != len(frame) or zstd(("-d",), frame) != new:
        die("verification failed: the payload doesn't decompress to the expected one")
    img[a:a + n] = p2
    if has_crc:
        struct.pack_into("<I", img, len(img) - 4, crc(img))
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(img)
    os.chmod(tmp, os.stat(path).st_mode & 0o7777)
    os.replace(tmp, path)
    print(f"kernel-cert-slot: {path} now also trusts the {len(certs)} cert(s) in {pem} "
          f"({len(der)} of {size} bytes; frame {flen} -> {len(frame)} bytes)")


def check(path, pem):
    img = Path(path).read_bytes()
    a, n = payload(img)
    data = zstd(("-d",), img[a:a + frame_size(img[a:a + n])])
    der = b"".join(read_certs(pem))
    if MAGIC in data or data.count(der) != 1:
        die(f"{path}: the certs in {pem} aren't inserted")
    print(f"kernel-cert-slot: {path} has the certs in {pem}")


def main():
    if len(sys.argv) == 4 and sys.argv[1] == "insert":
        insert(sys.argv[2], sys.argv[3])
    elif len(sys.argv) == 4 and sys.argv[1] == "check":
        check(sys.argv[2], sys.argv[3])
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()

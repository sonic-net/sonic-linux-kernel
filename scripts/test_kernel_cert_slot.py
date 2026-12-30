#!/usr/bin/env python3
"""Tests for kernel-cert-slot.py on a synthetic kernel: python3 scripts/test_kernel_cert_slot.py
Needs openssl and the zstd CLI."""
import importlib.util
import os
import random
import re
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("kcs", os.path.join(HERE, "kernel-cert-slot.py"))
kcs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(kcs)

SIZE = 8192


def read(path, mode="rb"):
    with open(path, mode) as f:
        return f.read()


def write(path, data):
    with open(path, "wb" if isinstance(data, bytes) else "w") as f:
        f.write(data)


def cert(tmp, name):
    key, crt = os.path.join(tmp, name + ".key"), os.path.join(tmp, name + ".crt")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", f"/CN={name}",
                    "-keyout", key, "-out", crt], check=True, capture_output=True)
    return read(crt, "r")


def der(pem):
    return subprocess.run(["openssl", "x509", "-outform", "DER"], input=pem.encode(), check=True,
                          capture_output=True).stdout


def kernel(build_key, tail=4 << 20):
    """A payload laid out like certs/system_certificates.S with certs-extra-cert-fill.patch. The zero tail
    makes it big enough for the in-place decompression margin, as a real kernel is."""
    rng = random.Random(1)
    words = [bytes(rng.choice(b"abcdefghij") for _ in range(rng.randrange(3, 9))) for _ in range(500)]
    text = b" ".join(rng.choice(words) for _ in range(100000))  # compressible, like code
    lst = build_key
    used = SIZE  # .align 4 after the space
    lsize = used + 4 + (-(len(lst) + used + 4) % 8)  # .align 8, from the 8-aligned list start
    space = kcs.HDR.pack(kcs.MAGIC, SIZE, used, lsize) + kcs.fill(SIZE - kcs.HDR.size)
    region = lst + space + bytes(lsize - SIZE) + struct.pack("<QQ", len(lst), len(lst))
    data = text[:len(text) // 2] + bytes(-len(text) // 2 % 8) + region + text[len(text) // 2:] + bytes(tail)
    return data, data.find(region)


def bzimage(frame, size):
    setup = bytearray(2 * 512)
    setup[0x1F1] = 1  # setup_sects
    setup[0x202:0x206] = b"HdrS"
    struct.pack_into("<II", setup, 0x248, 512, len(frame) + 4)  # payload_offset, payload_length
    img = bytes(setup) + random.Random(2).randbytes(512) + frame + struct.pack("<I", size) + bytes(12)
    return img + struct.pack("<I", zlib.crc32(img) ^ 0xFFFFFFFF)


class Slot(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        t = cls.tmp.name
        cls.build_key = der(cert(t, "build"))
        cls.data, cls.list_at = kernel(cls.build_key)
        cls.img = bzimage(kcs.zstd(kcs.ZSTD, cls.data), len(cls.data))
        cls.pem = os.path.join(t, "certs.pem")
        cls.pems = [cert(t, "one"), cert(t, "two")]
        write(cls.pem, "".join(cls.pems))

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def insert(self, img, pem=None):
        with tempfile.TemporaryDirectory() as t:
            path = os.path.join(t, "bzImage")
            write(path, img)
            kcs.insert(path, pem or self.pem)
            return read(path)

    def assertDies(self, msg, fn, *args):
        with self.assertRaises(SystemExit) as e:
            fn(*args)
        self.assertIn(msg, str(e.exception))

    def test_fill_matches_patch(self):
        patch = read(os.path.join(HERE, "../patches-sonic/certs-extra-cert-fill.patch"), "r")
        self.assertIn(f".set .Lfill, 0x{kcs.SEED:X}", patch)
        self.assertEqual(re.findall(r"\(\.Lfill ([<>]{2}) (\d+)\)", patch), [("<<", "13"), (">>", "17"), ("<<", "5")])
        self.assertIn(f'.ascii "{kcs.MAGIC.decode()}"', patch)

    def test_insert(self):
        after = self.insert(self.img)
        self.assertEqual(len(after), len(self.img))
        self.assertEqual(struct.unpack_from("<I", after, len(after) - 4)[0], kcs.crc(after))
        a, n = kcs.payload(after)
        self.assertEqual(after[:a], self.img[:a])
        self.assertEqual(after[a + n - 4:-4], self.img[a + n - 4:-4])
        # Only the space, system_extra_cert_used and the list size change; the build key stays
        certs = b"".join(der(p) for p in self.pems)
        s = self.list_at + len(self.build_key)
        _, _, used, lsize = kcs.HDR.unpack_from(self.data, s)
        want = bytearray(self.data)
        want[s:s + SIZE] = certs + bytes(SIZE - len(certs))
        struct.pack_into("<I", want, s + used, len(certs))
        struct.pack_into("<Q", want, s + lsize, len(self.build_key) + len(certs))
        p = after[a:a + n]
        self.assertEqual(kcs.zstd(("-d",), p[:kcs.frame_size(p)]), want)
        self.assertLessEqual(kcs.frame_size(p), n - 4)
        with tempfile.TemporaryDirectory() as t:
            v, other = os.path.join(t, "v"), os.path.join(t, "other.pem")
            write(other, cert(t, "other"))
            write(v, after)
            kcs.check(v, self.pem)
            self.assertDies("aren't inserted", kcs.check, v, other)
            write(v, self.img)
            self.assertDies("aren't inserted", kcs.check, v, self.pem)
        self.assertDies("no unfilled cert space", self.insert, after)
        # Without the CRC, as since Linux 6.15, the image's last bytes stay
        self.assertEqual(self.insert(self.img[:-4]), after[:-4])

    def test_insert_rejects(self):
        t = self.tmp.name
        signed = bytearray(self.img)
        struct.pack_into("<I", signed, 0x3C, 0x40)
        signed[0x40:0x44] = b"PE\0\0"
        struct.pack_into("<II", signed, 0x40 + 24 + 112 + 32, len(signed), 1712)
        self.assertDies("already signed", self.insert, bytes(signed))
        for name, text, msg in (
                ("key.pem", read(self.pem, "r") + read(os.path.join(t, "one.key"), "r"), "other than CERTIFICATE"),
                ("bad.pem", "-----BEGIN CERTIFICATE-----\nMAAA\n-----END CERTIFICATE-----\n", "can't load"),
                ("big.pem", self.pems[0] * (SIZE // len(der(self.pems[0])) + 1), "-byte space")):
            write(os.path.join(t, name), text)
            with self.subTest(name):
                self.assertDies(msg, self.insert, self.img, os.path.join(t, name))
        # A list size that doesn't end at the space
        data = bytearray(self.data)
        s = self.list_at + len(self.build_key)
        struct.pack_into("<Q", data, s + kcs.HDR.unpack_from(data, s)[3], len(self.build_key) - 1)
        self.assertDies("doesn't match", self.insert, bzimage(kcs.zstd(kcs.ZSTD, bytes(data)), len(data)))
        # A frame recompressed bigger than kbuild's, as with a different zstd
        with mock.patch.object(kcs, "ZSTD", ("-1",)):
            self.assertDies("frame grew", self.insert, self.img)
        # Too small a kernel for the frame to shrink by ~8 KB in place
        small, _ = kernel(self.build_key, tail=0)
        self.assertDies("in-place decompression margin", self.insert, bzimage(kcs.zstd(kcs.ZSTD, small), len(small)))

    def test_frame_size(self):
        data = random.Random(3).randbytes(300000) + bytes(300000)  # raw, RLE and compressed blocks
        for args in (("-1",), ("-19", "--no-check"), kcs.ZSTD):
            frame = kcs.zstd(args, data)
            self.assertEqual(kcs.frame_size(frame + b"junk" * 9), len(frame))

    def test_cli(self):
        r = subprocess.run([sys.executable, os.path.join(HERE, "kernel-cert-slot.py"), "layout"], capture_output=True)
        self.assertEqual(r.returncode, 1)
        self.assertIn(b"insert", r.stderr)


if __name__ == "__main__":
    unittest.main()

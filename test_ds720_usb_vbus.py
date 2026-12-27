# SPDX-License-Identifier: GPL-2.0-only
"""Offline fixtures only; never opens production hardware."""
import contextlib
import errno
import io
import json
import multiprocessing
import os
from pathlib import Path
import signal
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

import ds720_usb_vbus as v

class FakeGpio:
    def __init__(self):
        # front/rear levels, OFF count per pin, ON count per pin
        self.a = multiprocessing.RawArray("i", [1, 1, 0, 0, 0, 0])
        self.inject_other_low = False

    def read(self, pin):
        i = pin - 29
        if self.inject_other_low and i == 1 and self.a[0] == 0:
            self.a[1] = 0  # external fault, not a tool write
        return self.a[i]

    def write(self, pin, value):
        i = pin - 29
        self.a[2 + i + 2 * value] += 1
        self.a[i] = value

    def close(self):
        pass

class Factory:
    def __init__(self, gpio, readonly_fails=False):
        self.gpio = gpio
        self.readonly_fails = readonly_fails
        self.opens = []

    def open(self, write=False):
        self.opens.append(write)
        if not write and self.readonly_fails:
            raise OSError(errno.EACCES, "fixture")
        return self.gpio

class FakePlatform:
    def __init__(self, fail_at=None):
        self.calls = 0
        self.fail_at = fail_at

    def identity(self):
        pass

    def inventory(self, descriptors=False):
        self.calls += 1
        if self.fail_at is not None and self.calls >= self.fail_at:
            raise v.Hold("unexpected enumerated USB device")

def fake_lock():
    # Only for fixture execution; actual production always /run tmpfs lock.
    return os.open("/dev/null", os.O_RDONLY)

def invoke(args, gpio, platform=None, factory=None):
    platform = platform or FakePlatform()
    factory = factory or Factory(gpio)
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = v.main(args, platform_factory=lambda: platform,
                    gpio_factory=factory, lock_factory=fake_lock)
    return rc, out.getvalue(), err.getvalue()

def wait_until(fn, timeout=5):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if fn():
            return True
        time.sleep(0.02)
    return False

class TestPublicEntryPoint(unittest.TestCase):
    def test_default_status_only_reads(self):
        g = FakeGpio()
        f = Factory(g)
        rc, out, _ = invoke([], g, factory=f)
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["result"], "READ_ONLY")
        self.assertEqual(list(g.a), [1, 1, 0, 0, 0, 0])
        self.assertEqual(f.opens, [False])

    def test_status_rdwr_fallback_still_read_only(self):
        g = FakeGpio()
        f = Factory(g, True)
        rc, out, _ = invoke(["status"], g, factory=f)
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["access"], "O_RDWR_GET_ONLY")
        self.assertEqual(list(g.a), [1, 1, 0, 0, 0, 0])
        self.assertEqual(f.opens, [False, True])

    def test_two_ports_pulse_independent_via_entrypoint(self):
        for target in ("front", "rear"):
            with self.subTest(target=target):
                g = FakeGpio()
                rc, out, err = invoke(["pulse", target, "--seconds", "1",
                                       "--confirm-lamp-only"], g)
                self.assertEqual(rc, 0, err)
                self.assertEqual(json.loads(out)["result"], "PULSE_RESTORED")
                self.assertEqual(g.a[:2], [1, 1])
                i = 0 if target == "front" else 1
                self.assertEqual(g.a[2+i], 1)
                self.assertGreaterEqual(g.a[4+i], 1)
                self.assertEqual(g.a[2+(1-i)], 0)
                self.assertEqual(g.a[4+(1-i)], 0)

    def test_explicit_confirmation_and_maximum_required(self):
        g = FakeGpio()
        for args in (["pulse", "front", "--seconds", "1"],
                     ["pulse", "front", "--seconds", "31", "--confirm-lamp-only"]):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                invoke(args, g)
        self.assertEqual(g.a[2:], [0, 0, 0, 0])

    def test_guard_failure_before_write(self):
        g = FakeGpio()
        f = Factory(g)
        rc, _, _ = invoke(["pulse", "front", "--seconds", "1", "--confirm-lamp-only"],
                          g, FakePlatform(fail_at=1), f)
        self.assertEqual(rc, 2)
        self.assertEqual(f.opens, [])
        self.assertEqual(g.a[2:], [0, 0, 0, 0])

    def test_initial_low_refusal_no_write(self):
        g = FakeGpio()
        g.a[0] = 0
        rc, _, _ = invoke(["pulse", "front", "--seconds", "1", "--confirm-lamp-only"], g)
        self.assertEqual(rc, 2)
        self.assertEqual(g.a[2:], [0, 0, 0, 0])

    def test_hotplug_during_pulse_restores_only_target(self):
        g = FakeGpio()
        rc, _, _ = invoke(["pulse", "front", "--seconds", "2", "--confirm-lamp-only"],
                          g, FakePlatform(fail_at=5))
        self.assertEqual(rc, 2)
        self.assertEqual(g.a[:2], [1, 1])
        self.assertEqual(g.a[2], 1)
        self.assertGreaterEqual(g.a[4], 1)
        self.assertEqual((g.a[3], g.a[5]), (0, 0))

    def test_other_rail_fault_no_other_write(self):
        g = FakeGpio()
        g.inject_other_low = True
        rc, _, err = invoke(["pulse", "front", "--seconds", "2", "--confirm-lamp-only"], g)
        self.assertEqual(rc, 2)
        self.assertEqual(g.a[:2], [1, 0])
        self.assertEqual((g.a[3], g.a[5]), (0, 0))
        self.assertIn("final_gpio_readback", err)

    def child_pulse(self, g, seconds=3):
        pid = os.fork()
        if pid == 0:
            try:
                rc, _, _ = invoke(["pulse", "front", "--seconds", str(seconds),
                                   "--confirm-lamp-only"], g)
                os._exit(rc)
            except BaseException:
                os._exit(99)
        return pid

    def test_parent_sigterm_restores(self):
        g = FakeGpio()
        pid = self.child_pulse(g)
        try:
            self.assertTrue(wait_until(lambda: g.a[0] == 0))
            os.kill(pid, signal.SIGTERM)
            _, status = os.waitpid(pid, 0)
            pid = None
            self.assertTrue(os.WIFEXITED(status))
            self.assertEqual(os.WEXITSTATUS(status), 2)
            self.assertEqual(g.a[:2], [1, 1])
        finally:
            if pid is not None:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)

    def test_parent_sigkill_watchdog_restores(self):
        g = FakeGpio()
        pid = self.child_pulse(g)
        try:
            self.assertTrue(wait_until(lambda: g.a[0] == 0))
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
            pid = None
            self.assertTrue(wait_until(lambda: g.a[0] == 1))
            self.assertEqual(g.a[1], 1)
            self.assertEqual((g.a[3], g.a[5]), (0, 0))
        finally:
            if pid is not None:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)

    def test_suspended_parent_deadline_watchdog(self):
        g = FakeGpio()
        pid = self.child_pulse(g, seconds=1)
        try:
            self.assertTrue(wait_until(lambda: g.a[0] == 0))
            os.kill(pid, signal.SIGSTOP)
            self.assertTrue(wait_until(lambda: g.a[0] == 1, 3))
            os.kill(pid, signal.SIGCONT)
            os.waitpid(pid, 0)
            pid = None
            self.assertEqual(g.a[:2], [1, 1])
        finally:
            if pid is not None:
                os.kill(pid, signal.SIGCONT)
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)

    def test_real_entrypoint_unrecognized_environment_fails(self):
        # Never exercise production hardware from offline fixtures.
        if os.uname().release == v.KERNEL:
            self.skipTest("real hardware entrypoint not exercised on target kernel")
        p = Path(__file__).with_name("ds720_usb_vbus.py")
        cp = subprocess.run([sys.executable, "-B", str(p), "status"],
                            capture_output=True, timeout=5)
        # This test is intentionally only for a non-DS720+ offline machine.
        self.assertEqual(cp.returncode, 2)
        self.assertIn(b"HOLD_OR_FAILED", cp.stderr)

class TestHardwareFixtures(unittest.TestCase):
    def test_device_tree_exact_and_extra_slot_refused(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for slot, (pin, u2, u3) in v.SLOTS.items():
                p = root / ("usb_slot@" + str(slot))
                for sub in ("vbus", "usb2", "usb3"):
                    (p / sub).mkdir(parents=True)
                (p / "vbus/syno_gpio").write_bytes(struct.pack(">II", pin, 1))
                (p / "usb2/usb_port").write_bytes(u2)
                (p / "usb3/usb_port").write_bytes(u3)
            v.verify_dt(root)
            (root / "usb_slot@3").mkdir()
            with self.assertRaises(v.Hold):
                v.verify_dt(root)
            (root / "usb_slot@3").rmdir()
            (root / "usb_slot@2/vbus/syno_gpio").write_bytes(struct.pack(">II", 30, 0))
            with self.assertRaises(v.Hold):
                v.verify_dt(root)

    def test_usb_topology_and_reject_disk_hub_ups(self):
        with tempfile.TemporaryDirectory() as d:
            root, pci = Path(d)/"sys", Path(d)/"pci"
            root.mkdir()
            pci.mkdir()
            for name, (bus, product, ports, typ) in v.ROOTS.items():
                p = pci / name
                p.mkdir()
                (root/name).symlink_to(p)
                for key, val in (("idVendor", "1d6b"), ("idProduct", product),
                                 ("bDeviceClass", "09"), ("busnum", str(bus)),
                                 ("devnum", "1"), ("maxchild", str(ports))):
                    (p/key).write_text(val+"\n")
            internal = root/"1-4"
            internal.mkdir()
            (internal/"idVendor").write_text("f400\n")
            (internal/"idProduct").write_text("f400\n")
            (root/"1-4:1.0").mkdir()
            calls = []
            v.verify_usb_inventory(root, pci, lambda *x: calls.append(x))
            self.assertEqual(sorted(calls), [(1, 0x29, 9), (2, 0x2a, 7)])
            for name in ("1-1", "2-2", "1-2.1"):
                (root/name).mkdir()
                with self.assertRaises(v.Hold):
                    v.verify_usb_inventory(root, pci)
                (root/name).rmdir()
            (internal/"idProduct").write_text("0001\n")
            with self.assertRaises(v.Hold):
                v.verify_usb_inventory(root, pci)

    def test_ioctl_abi_exact_two_ints(self):
        seen = []
        def io(fd, request, data, mutate):
            seen.append((request, bytes(data), mutate))
            pin, val = struct.unpack("=ii", data)
            data[:] = struct.pack("=ii", pin, 1 if request == v.GET_GPIO else val)
            return 0
        with mock.patch.object(v.fcntl, "ioctl", io):
            g = v.Gpio(123)
            self.assertEqual(g.read(29), 1)
            g.write(30, 0)
            self.assertEqual(seen, [(0xC0044BCD, struct.pack("=ii", 29, 0), True),
                                    (0xC0044BCE, struct.pack("=ii", 30, 0), True)])
            with self.assertRaises(v.Hold):
                g.write(31, 1)

if __name__ == "__main__":
    unittest.main()

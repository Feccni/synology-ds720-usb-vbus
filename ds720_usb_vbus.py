#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""DS720+ guarded, lamp-only USB VBUS pulse experiment. No persistent off mode."""
import argparse
import ctypes
import fcntl
import json
import os
from pathlib import Path
import re
import select
import signal
import stat
import struct
import sys
import time

MODEL = "DS720+"
KERNEL = "4.4.302+"
DSM = "7.2.2"
PINS = {"front": 29, "rear": 30}
SLOTS = {
    1: (29, b"1-1\0", b"2-1\0"),
    2: (30, b"1-2\0", b"2-2\0"),
}
INTERNAL_DEVICE = ("1-4", "f400", "f400")
ROOTS = {
    "usb1": (1, "0002", 9, 0x29),
    "usb2": (2, "0003", 7, 0x2A),
}
PCI_ROOT = Path("/sys/devices/pci0000:00/0000:00:15.0")
GET_GPIO = 0xC0044BCD
SET_GPIO = 0xC0044BCE
MAX_SECONDS = 30
POLL_SECONDS = 0.1
SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
LOCK = Path("/run/ds720-usb-vbus-lamp.lock")

class Hold(RuntimeError):
    """Safety condition not satisfied. No arbitrary hardware command."""

def require(condition, reason):
    if not condition:
        raise Hold(reason)

def read_small(path, maximum=4096):
    with open(path, "rb") as f:
        data = f.read(maximum + 1)
    require(len(data) <= maximum, "unexpected property length")
    return data

def exact_text(path, expected):
    require(read_small(path).strip() == expected.encode("ascii"),
            "unexpected platform property")

def dsm_version(path):
    raw = read_small(path, 16384).decode("ascii", "strict")
    vals = re.findall(r'(?m)^productversion=["\']([^"\']+)["\']\s*$', raw)
    require(vals == [DSM], "unsupported DSM product version")

def mount_is_tmpfs(path):
    path = os.path.realpath(path)
    best = None
    with open("/proc/self/mountinfo", encoding="ascii") as f:
        for line in f:
            x = line.split()
            j = x.index("-")
            mp = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), x[4])
            if path == mp or path.startswith(mp.rstrip("/") + "/"):
                if best is None or len(mp) > best[0]:
                    best = (len(mp), x[j + 1])
    return best is not None and best[1] == "tmpfs"

class UsbControl(ctypes.Structure):
    """Linux usbdevfs_ctrltransfer ABI; kernel request is GET_DESCRIPTOR only."""
    _fields_ = [
        ("request_type", ctypes.c_uint8), ("request", ctypes.c_uint8),
        ("value", ctypes.c_uint16), ("index", ctypes.c_uint16),
        ("length", ctypes.c_uint16), ("timeout", ctypes.c_uint32),
        ("data", ctypes.c_void_p),
    ]

def get_hub_descriptor(bus, descriptor, ports):
    """IN class GET_DESCRIPTOR on the exact root hub. Never PORT_POWER."""
    path = "/dev/bus/usb/{:03d}/001".format(bus)
    fd = os.open(path, os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        require(stat.S_ISCHR(os.fstat(fd).st_mode), "unexpected root hub device")
        buf = ctypes.create_string_buffer(64)
        ctrl = UsbControl(0xA0, 0x06, descriptor << 8, 0,
                          len(buf), 1000, ctypes.addressof(buf))
        # _IOWR('U', 0, struct usbdevfs_ctrltransfer), architecture-specific size.
        request = (3 << 30) | (ctypes.sizeof(ctrl) << 16) | (ord("U") << 8)
        libc = ctypes.CDLL(None, use_errno=True)
        libc.ioctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_void_p]
        libc.ioctl.restype = ctypes.c_int
        n = libc.ioctl(fd, request, ctypes.byref(ctrl))
        require(n >= 5 and buf.raw[0] >= 5 and buf.raw[1] == descriptor,
                "root hub descriptor unavailable")
        require(buf.raw[2] == ports and struct.unpack_from("<H", buf.raw, 3)[0] == 0x000A,
                "unexpected root hub descriptor")
    finally:
        os.close(fd)

class Platform:
    """Fixed production paths; no CLI option or environment override."""
    def identity(self):
        require(os.geteuid() == 0, "root privileges required")
        u = os.uname()
        require(u.sysname == "Linux" and u.machine == "x86_64" and
                u.release == KERNEL, "unsupported kernel/architecture")
        exact_text(Path("/proc/sys/kernel/syno_hw_version"), MODEL)
        for f in ("/etc.defaults/VERSION", "/etc/VERSION"):
            dsm_version(Path(f))
        verify_dt(Path("/proc/device-tree"))

    def inventory(self, descriptors=False):
        verify_usb_inventory(Path("/sys/bus/usb/devices"), PCI_ROOT,
                             get_hub_descriptor if descriptors else None)

def verify_dt(dt):
    for slot, (pin, usb2, usb3) in SLOTS.items():
        p = dt / ("usb_slot@" + str(slot))
        require(read_small(p / "vbus/syno_gpio") == struct.pack(">II", pin, 1),
                "unexpected GPIO mapping/polarity")
        require(read_small(p / "usb2/usb_port") == usb2 and
                read_small(p / "usb3/usb_port") == usb3,
                "unexpected USB port mapping")
    require({p.name for p in dt.glob("usb_slot@*")} ==
            {"usb_slot@1", "usb_slot@2"}, "unexpected device-tree USB slot")

def verify_usb_inventory(root, pci_root, descriptor_reader=None):
    names = {p.name for p in root.iterdir()}
    hubs = {n for n in names if re.fullmatch(r"usb[0-9]+", n)}
    require(hubs == set(ROOTS), "unexpected USB root hub")
    for name, (bus, product, ports, typ) in ROOTS.items():
        p = root / name
        require(p.resolve() == pci_root / name, "unexpected USB controller")
        for key, val in (("idVendor", "1d6b"), ("idProduct", product),
                         ("bDeviceClass", "09"), ("busnum", str(bus)),
                         ("devnum", "1"), ("maxchild", str(ports))):
            exact_text(p / key, val)
        if descriptor_reader is not None:
            descriptor_reader(bus, typ, ports)
    devices = {n for n in names if re.fullmatch(r"[0-9]+-[0-9]+(?:\.[0-9]+)*", n)}
    require(devices == {INTERNAL_DEVICE[0]}, "unexpected enumerated USB device")
    p = root / INTERNAL_DEVICE[0]
    exact_text(p / "idVendor", INTERNAL_DEVICE[1])
    exact_text(p / "idProduct", INTERNAL_DEVICE[2])
    for n in names - hubs - devices:
        if re.fullmatch(r"[0-9]+-[0-9]+(?:\.[0-9]+)*:[0-9]+\.[0-9]+", n):
            continue
        require(not (root / n / "idVendor").exists(),
                "unrecognized USB device entry")

class Gpio:
    def __init__(self, fd):
        self.fd = fd

    @classmethod
    def open(cls, write=False):
        p = "/dev/synobios"
        old = os.lstat(p)
        require(stat.S_ISCHR(old.st_mode), "unexpected synobios device")
        fd = os.open(p, (os.O_RDWR if write else os.O_RDONLY) |
                     os.O_CLOEXEC | os.O_NOFOLLOW)
        try:
            s = os.fstat(fd)
            require(stat.S_ISCHR(s.st_mode) and (s.st_dev, s.st_ino, s.st_rdev) ==
                    (old.st_dev, old.st_ino, old.st_rdev), "synobios device changed")
        except BaseException:
            os.close(fd)
            raise
        return cls(fd)

    def close(self):
        os.close(self.fd)

    def _io(self, request, pin, value):
        require(pin in PINS.values() and value in (0, 1), "invalid GPIO request")
        # Synology's non-HI3535 ioctl number encodes int size (4), while the
        # handler copies two native ints (8). This eight-byte mutable buffer
        # matches the observed x86_64 API. No generic GPIO interface is exposed.
        data = bytearray(struct.pack("=ii", pin, value))
        rc = fcntl.ioctl(self.fd, request, data, True)
        got_pin, got_value = struct.unpack("=ii", data)
        require(rc == 0 and got_pin == pin and got_value in (0, 1),
                "GPIO acknowledgement invalid")
        return got_value

    def read(self, pin):
        return self._io(GET_GPIO, pin, 0)

    def write(self, pin, value):
        self._io(SET_GPIO, pin, value)

def levels(gpio):
    return {name: gpio.read(pin) for name, pin in PINS.items()}

def both_high(gpio):
    require(levels(gpio) == {"front": 1, "rear": 1},
            "both USB rails must initially be high")

def restore_target(gpio, target):
    """Only the chosen output is ever written, including emergency restoration."""
    pin = PINS[target]
    for _ in range(3):
        try:
            if gpio.read(pin) == 1:
                return True
        except (OSError, Hold):
            pass
        try:
            gpio.write(pin, 1)
            if gpio.read(pin) == 1:
                return True
        except (OSError, Hold):
            pass
        time.sleep(POLL_SECONDS)
    return False

def verify_other(gpio, target):
    other = "rear" if target == "front" else "front"
    require(gpio.read(PINS[other]) == 1, "other USB rail changed; not touched")

def get_lock():
    require(mount_is_tmpfs("/run"), "runtime lock location is not tmpfs")
    fd = os.open(str(LOCK), os.O_CREAT | os.O_RDWR | os.O_CLOEXEC |
                 os.O_NOFOLLOW, 0o600)
    try:
        s = os.fstat(fd)
        require(stat.S_ISREG(s.st_mode) and s.st_uid == 0 and
                stat.S_IMODE(s.st_mode) == 0o600, "unsafe runtime lock")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except BaseException:
        os.close(fd)
        raise

def watchdog_child(gpio, target, deadline, read_fd, ready_fd):
    """Independent best-effort ON-only watchdog; keep watching after timeout
    until parent's pipe closes, including parent suspension before OFF."""
    for sig in SIGNALS:
        signal.signal(sig, signal.SIG_IGN)
    other = "rear" if target == "front" else "front"
    status = 0
    authorized = False
    try:
        both_high(gpio)
        os.write(ready_fd, b"R")
        os.close(ready_fd)
        ready_fd = None
        expired = False
        while True:
            readable, _, _ = select.select([read_fd], [], [], POLL_SECONDS)
            if readable:
                command = os.read(read_fd, 1)
                if not command:
                    break
                if command == b"A":
                    authorized = True
                else:
                    status = 1
                    expired = True
            if authorized:
                try:
                    if gpio.read(PINS[other]) != 1:
                        status = 1
                        expired = True
                except (OSError, Hold):
                    expired = True
                    status = 1
            if time.monotonic() >= deadline:
                expired = True
            if authorized and expired and not restore_target(gpio, target):
                status = 1
        # A guard failure before the explicit arm byte issues no GPIO write.
        # Parent exits normally or dies; recover only an authorized attempt.
        if authorized and not restore_target(gpio, target):
            status = 1
    except BaseException:
        status = 1
        if authorized:
            restore_target(gpio, target)
    finally:
        if ready_fd is not None:
            os.close(ready_fd)
        os.close(read_fd)
    os._exit(status)

def wait_child(pid):
    end = time.monotonic() + 5
    while time.monotonic() < end:
        got, status = os.waitpid(pid, os.WNOHANG)
        if got == pid:
            return os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0
        time.sleep(POLL_SECONDS)
    # Do not terminate the recovery watchdog on timeout. It may still be
    # attempting restoration, and keeps the exclusive runtime lock.
    return False

def pulse(gpio, platform, target, seconds):
    """Run after identity/descriptor/inventory/lock checks; original entrypoint
    also exercised by offline fixtures with fake GPIO and platform only."""
    require(target in PINS and type(seconds) is int and
            1 <= seconds <= MAX_SECONDS, "pulse outside allowed range")
    both_high(gpio)
    platform.inventory()
    # Hard monotonic deadline from arm; any slow pre-pulse checks reduce the
    # pulse rather than extending it. No user-controlled indefinite OFF.
    deadline = time.monotonic() + seconds + 0.5
    rd, wr = os.pipe()
    rr, rw = os.pipe()
    pid = None
    handlers = {}
    attempted = False
    started_at = None
    restored_at = None
    restored = False
    child_ok = False

    def interrupt(signum, _frame):
        raise InterruptedError("pulse interrupted")

    try:
        for sig in SIGNALS:
            handlers[sig] = signal.signal(sig, interrupt)
        pid = os.fork()
        if pid == 0:
            os.close(wr)
            os.close(rr)
            watchdog_child(gpio, target, deadline, rd, rw)
            os._exit(1)
        os.close(rd)
        rd = None
        os.close(rw)
        rw = None
        readable, _, _ = select.select([rr], [], [], min(1.0, seconds / 2))
        require(bool(readable) and os.read(rr, 1) == b"R",
                "watchdog did not arm; no OFF issued")
        both_high(gpio)
        platform.inventory()
        require(time.monotonic() < deadline - 0.2, "arm deadline missed")
        require(os.write(wr, b'A') == 1, 'watchdog authorization failed')
        attempted = True
        gpio.write(PINS[target], 0)
        require(gpio.read(PINS[target]) == 0, "OFF readback failed")
        verify_other(gpio, target)
        start = time.monotonic()
        started_at = start
        # Watchdog may restore before the end if safety checks take time.
        end = min(start + seconds, deadline - 0.05)
        while time.monotonic() < end:
            verify_other(gpio, target)
            require(gpio.read(PINS[target]) == 0, "target unexpectedly restored")
            platform.inventory()
            time.sleep(min(POLL_SECONDS, max(0, end - time.monotonic())))
    finally:
        # Keep normal termination signals pending until the target is restored.
        # SIGKILL/power outage/kernel hang cannot be made safe by software.
        oldmask = signal.pthread_sigmask(signal.SIG_BLOCK, SIGNALS)
        try:
            if attempted:
                restored = restore_target(gpio, target)
                restored_at = time.monotonic()
            else:
                restored = True
            if wr is not None:
                os.close(wr)
                wr = None
            if pid is not None and pid > 0:
                child_ok = wait_child(pid)
            for fd in (rd, rr, rw):
                if fd is not None:
                    os.close(fd)
            require(restored and (child_ok or not attempted and pid is None), "restoration/watchdog not verified; check physically")
            verify_other(gpio, target)
        finally:
            for sig, prior in handlers.items():
                signal.signal(sig, prior)
            signal.pthread_sigmask(signal.SIG_SETMASK, oldmask)
    return round(restored_at - started_at, 3) if started_at is not None and restored_at is not None else None

def status_gpio(factory):
    # The observed DSM test used O_RDWR and GET only. Try O_RDONLY first.
    # An EACCES/EBADF/EPERM/ENOTTY on open/GET is the only mode fallback;
    # invalid GPIO acknowledgement does not authorize another access.
    for writable in (False, True):
        gpio = None
        try:
            gpio = factory.open(write=writable)
            return levels(gpio), "O_RDWR_GET_ONLY" if writable else "O_RDONLY_GET_ONLY"
        except OSError as e:
            if writable or e.errno not in (9, 13, 1, 25):
                raise
        finally:
            if gpio is not None:
                gpio.close()
    raise Hold("GPIO read unavailable")

def main(argv=None, *, platform_factory=Platform, gpio_factory=Gpio,
         lock_factory=get_lock):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action")
    sub.add_parser("status", help="default: read-only GPIO status")
    p = sub.add_parser("pulse", help="bounded test, non-enumerating lamp only")
    p.add_argument("port", choices=tuple(PINS))
    p.add_argument("--seconds", type=int, required=True, choices=range(1, MAX_SECONDS + 1),
                   metavar="1..30")
    p.add_argument("--confirm-lamp-only", action="store_true",
                   help="confirm no UPS, disk, hub, other USB devices or hotplug")
    args = parser.parse_args(argv)
    if args.action == "pulse" and not args.confirm_lamp_only:
        parser.error("pulse requires --confirm-lamp-only")
    lockfd = None
    gpio = None
    try:
        platform = platform_factory()
        platform.identity()
        platform.inventory(descriptors=True)
        if args.action in (None, "status"):
            state, mode = status_gpio(gpio_factory)
            print(json.dumps({"result": "READ_ONLY", "access": mode,
                              "front_gpio29": state["front"],
                              "rear_gpio30": state["rear"]}, sort_keys=True))
            return 0
        lockfd = lock_factory()
        # Revalidate after taking exclusive runtime lock, before any GPIO write.
        platform.identity()
        platform.inventory(descriptors=True)
        gpio = gpio_factory.open(write=True)
        elapsed = pulse(gpio, platform, args.port, args.seconds)
        print(json.dumps({"result": "PULSE_RESTORED", "port": args.port,
                          "requested_seconds": args.seconds, "elapsed_from_off_readback_seconds": elapsed, "front_gpio29": 1,
                          "rear_gpio30": 1}, sort_keys=True))
        return 0
    except (Hold, OSError, InterruptedError, UnicodeError, ValueError) as e:
        # Fixed guard messages are public; no raw paths or external data.
        reason = str(e) if isinstance(e, Hold) else type(e).__name__
        result = {"result": "HOLD_OR_FAILED", "reason": reason}
        if gpio is not None:
            try:result["final_gpio_readback"] = levels(gpio)
            except (Hold, OSError):result["final_gpio_readback"] = "unverified"
        print(json.dumps(result, sort_keys=True), file=sys.stderr)
        return 2
    finally:
        if gpio is not None:
            gpio.close()
        if lockfd is not None:
            os.close(lockfd)

if __name__ == "__main__":
    sys.exit(main())

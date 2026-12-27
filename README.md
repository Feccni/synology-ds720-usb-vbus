# Synology DS720+ USB VBUS — guarded lamp-only experiment

An independent, experimental Python utility for checking the two external USB power rails on **one specific Synology model and software combination**. It is not a general GPIO utility, not an ordinary USB hub controller, and **not a backup automation tool**.

## What was observed

On a Synology DS720+ running DSM 7.2.2, x86-64 kernel `4.4.302+`:

| Physical connector | Device-tree slot | USB 2 / USB 3 path | VBUS GPIO | Polarity |
|---|---|---|---:|---|
| Front USB | `usb_slot@1` | `1-1` / `2-1` | 29 | active high |
| Rear USB | `usb_slot@2` | `1-2` / `2-2` | 30 | active high |

The xHCI controller at PCI address `0000:00:15.0` exposes two virtual root hubs (USB 2: nine ports, USB 3: seven ports). Both reported hub descriptor `wHubCharacteristics = 0x000a`; the logical hub descriptor declares **no standard power switching**. In particular, standard USB hub per-port power control (as normally used by [uhubctl](https://github.com/mvp/uhubctl)) is not the mechanism demonstrated here.

The Synology device tree maps each external connector's VBUS power rail to a separate GPIO. The two physical ports were tested using a **non-enumerating USB-powered lamp**, not a disk or UPS. Two manual test runs moved the lamp from front to rear. The front lamp extinguished during the GPIO 29 low interval (~15 s) and the rear lamp extinguished during the independent GPIO 30 low interval (~30 s); each lit again when the corresponding GPIO returned high. GPIO readback confirmed the other rail remained high at each sample and both rails finished high. This is direct observation of lamp power cutoff/restoration, **not a calibrated voltage/current measurement**. It does not establish USB data-path behavior, disk safety, or long-term reliability.

The internal USB device at `1-4`, USB ID `f400:f400`, is explicitly allowed but is neither toggled nor accessed by the utility. Existing community discussion identifies this as the internal Synology boot device; see [dsm7-usb-serial-drivers issue #84](https://github.com/robertklep/dsm7-usb-serial-drivers/issues/84). Never power-cycle it.

GPIO-based USB power control is not a new general Synology discovery. Related work on other models includes [DS918+](https://blog.lewman.com/synology-serial-console.html), [DS220+](https://blog.bachi.net/?p=13210), and [uhubctl discussion #517](https://github.com/mvp/uhubctl/discussions/517). This project's narrower contribution is a documented independent lamp test on the DS720+ front/rear connectors, plus a guarded, bounded experiment.

## Safety and scope

**Risk of device disconnection, data loss, or power disruption. Experimental, unofficial and unsupported by Synology.**

- Disconnect all external USB devices, including **all storage, UPS devices, hubs, network adapters and peripherals**. Only a simple non-enumerating USB lamp may be attached to the connector you test.
- Do not attach, detach, or move anything during a test. Enumeration cannot detect every physical USB load. The explicit confirmation is mandatory.
- A supported DS720+ on the exact kernel and DSM version is required. The utility checks model, kernel and architecture, both device-tree slot mappings/polarities, and the two root hubs including the read-only hub descriptors. It rejects unexpected device-tree USB slots and unexpected enumerated USB devices. **Do not remove or bypass those guards.**
- The only accepted GPIO pins are 29 and 30. A pulse writes **only the selected output**; it checks that the other one remains high but never writes it. It requires both to be high before starting.
- An exclusive RAM-backed lock prevents simultaneous instances of this tool from pulsing. A signal handler and an independent forked watchdog attempt to restore the selected rail, even after common termination or suspension of the main process. The watchdog never writes the other rail and will not issue any GPIO write before the explicit pulse authorization interprocess signal.
- On `HOLD_OR_FAILED`, physically verify both connectors are back on before attaching anything. If the readback or watchdog cannot verify restoration, the rail state is uncertain. **No software can guarantee restoration after a kernel hang, total process failure, hardware fault, sudden power loss or simultaneous kill of both processes.** Do not rely on the watchdog for unattended operation.
- There is **no indefinite OFF command**, no arbitrary GPIO/register-write option, no automatic backup/eject routine, no startup task and no scheduled repetition. A pulse is limited to 1–30 seconds. The production variant is deliberately restricted to the lamp-only experiment.
- This program does not unmount/eject USB devices, verify backup completion, protect user data, or validate disk re-enumeration. Do not use it to switch an attached SSD/HDD or UPS. Safe storage automation would require separate development and hardware validation, including a supported eject/unmount, mount/use verification, exact disk identity, reconnect, failure handling and restoration testing.

## Usage

Requirements: a locally accessible DS720+ with DSM 7.2.2, x86-64 kernel `4.4.302+`, Python 3 (standard library only), and root privileges. No packages, network access, third-party kernel module, daemon, or ongoing task is installed. No claim is made for other models, DSM builds, kernel releases or bus mappings.

From a trusted local root shell, or an explicitly **manual, one-time, disabled-by-default** DSM Task Scheduler root task, run:

```sh
python3 ds720_usb_vbus.py status
```

With no argument, the command is the same status check. It uses only GET operations to read GPIOs; it first attempts opening `/dev/synobios` read-only and, if the driver denies that access mode with a recognized access error, may reopen read/write but still issues **GET GPIO only**. The previously observed live GPIO test used an `O_RDWR` device handle. The root hub descriptor probe uses the USBFS GET_DESCRIPTOR IN request only and does not issue a port-feature or power command. Both status and pulse refuse unexpected attached devices.

Only after verifying the safety prerequisites, plug a non-enumerating lamp into the front connector and explicitly request a short pulse:

```sh
python3 ds720_usb_vbus.py pulse front --seconds 15 --confirm-lamp-only
```

For the rear connector, move the lamp **after the previous run has fully completed and both rails are physically verified high**:

```sh
python3 ds720_usb_vbus.py pulse rear --seconds 30 --confirm-lamp-only
```

Successful pulse output reports the requested duration, elapsed time between OFF GPIO readback and ON restoration readback, and final GPIO levels. The watchdog's monotonic deadline may shorten a slow or interrupted pulse. GPIO state is not a substitute for electrical measurement.

## Implementation and source references

Original user-space Python code. No vendor C source is copied into this repository. Hardware identification and the specific ioctl interface are based on observed behavior and inspection of publicly distributed Synology GPL source archives:

- Synology official [Geminilake Linux kernel source, 7.3-86009, linux-4.4.x.txz](https://global.synologydownload.com/download/ToolChain/Synology%20NAS%20GPL%20Source/7.3-86009/geminilake/linux-4.4.x.txz). Relevant source: `drivers/usb/core/hub.c`, function `syno_usb_set_power` (sets a VBUS GPIO in accordance with its configured polarity).
- Synology official [Geminilake synobios source, 7.3-86009, synobios.txz](https://global.synologydownload.com/download/ToolChain/Synology%20NAS%20GPL%20Source/7.3-86009/geminilake/synobios.txz). Relevant files: `include/synobios.h` (GPIO data structure and ioctl ABI), `synobios.c` (GPIO ioctl handlers), `common/common.c` (GPIO read/write implementation), and `geminilake/geminilake_common.c` (platform wiring to GPIO operations).

These archives are for **DSM source release 7.3-86009**, not the exact deployed DSM 7.2.2 build. The interface was independently verified on the live DSM 7.2.2 hardware. Archive SHA-256 values for the reviewed copies:

```text
052359f42ac8bd311fa99286ff97d576eab747a8242ea5765c3b1c78b002f2de  linux-4.4.x.txz
afba4ef889977b1b75dd79945b3e26946919bc4102aef3c259ce62992b0b04ec  synobios.txz
```

Observed Linux x86-64 interface: `/dev/synobios`, ioctl magic `K`, GET `0xc0044bcd`, SET `0xc0044bce`. For the non-HI3535 interface the ioctl number encodes the size of an int, but the handler transfers two native 32-bit ints (pin and value). The program therefore passes an eight-byte mutable buffer. These values are not portable to other architectures, platforms or releases.

The original kernel code and Synology source retain their respective copyrights/licences; refer to the upstream archives. This independent Python code and its tests are licensed under GPL-2.0-only (see [LICENSE](LICENSE)); the repository does not redistribute the upstream archives or claim to relicense them. Synology and DiskStation are trademarks of their respective owner. This is not an official Synology product.

## Testing

The underlying GPIO read/write method and the two independent physical lamp observations were verified on the hardware described above. **This exact public program has not yet been rerun on that NAS**; its extra safety guards, bounded CLI, parent termination/suspension recovery, target-only writes and watchdog are tested offline.

Run the included tests on an ordinary Linux computer:

```sh
python3 -B -m unittest -v
```

Tests use synthetic device-tree/sysfs files, fake shared-memory GPIO, mocked ioctl calls and real subprocess/fork/signal handling. They do not open actual USB or synobios hardware. The real command-line entrypoint rejection test is skipped on the target kernel.

No tests on an SSD, HDD, UPS, hub, other NAS model, continuous OFF, reboot persistence, or backup task have been performed. Do not extrapolate the lamp observations to those uses.

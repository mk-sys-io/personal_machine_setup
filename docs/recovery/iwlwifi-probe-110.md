# iwlwifi probe -110 runbook

Read this when a boot comes up without Wi-Fi and NetworkManager lists no
wireless device. Every step carries its reason inline.

## Symptom

```sh
ip -br link                      # no wlp0s20f3 line
sudo journalctl -b -k | grep -c 'probe with driver iwlwifi failed with error -110'
```

`1` means the driver's probe timed out. `0` with no Wi-Fi points elsewhere
(rfkill, NetworkManager profile, DNS) — see `docs/recovery/bootstrap-wifi.md`.

## What the log shows

A failing boot logs, in order:

```text
iwlwifi 0000:00:14.3: enabling device (0000 -> 0002)
iwlwifi 0000:00:14.3: CSR_RESET = 0x10
iwlwifi 0000:00:14.3: Host monitor block 0x0 vector 0x0
...
iwlwifi 0000:00:14.3: probe with driver iwlwifi failed with error -110
```

- `-110` is `-ETIMEDOUT`: the NIC never signalled ready.
- **No** `Detected crf-id` and **no** `loaded firmware version` line — the
  failure is before firmware load, so firmware and kernel versions are not
  the cause.
- The PCI function *is* enumerated and `enabling device` succeeds; only the
  readiness handshake fails.

## Recovery

1. Check whether the boot guard already handled it:

```sh
cat /run/iwlwifi-guard/status
```

`healthy` — the guard saw a netdev; the problem is above the driver.
`recovered:*` — the guard reprobed successfully; the interface should exist.
`failed` — userspace reprobe did not work; use the power cycle below.

The full capture (`dmesg.txt`, `lspci.txt`, `state.txt`) is in the same
directory. `/run` is cleared at boot, so after a reboot read the journal
instead: `journalctl -t iwlwifi-guard -b -1`.

1. Deterministic power cycle. A plain reboot can land in the same broken
   state, so remove power from the Wi-Fi domain:

- shut down,
- **unplug the charger**,
- hold the power button 15 s,
- boot on battery, plug the charger in once the kernel is up.

`/proc/acpi/wakeup` exposes the CNVi power resource as `CNVW S4 *disabled`;
userspace cannot toggle it, which is why the power cycle is the only
reliable reset.

## Evidence

Journal from 2026-10-24 to 2026-12-02 (86 boots):

| kernel | boots | with `-110` |
| --- | --- | --- |
| 6.12.107 | 1 | 0 |
| 6.12.113 | 31 | 0 |
| 6.12.115 | 38 | 0 |
| 6.12.118 | 16 | 1 |

The single failure was 6.12.118 on 2026-12-01 23:18 (pre-NTP clock, ~08:18
local on 2026-12-02): the first boot after a battery-depletion power loss
(battery at ~1 % on that boot), with the charger connected. 1-in-16 versus
0-in-38 is not evidence of a kernel regression.

## What is not the cause

- ASPM / PCIe link power: the device is a Root Complex Integrated Endpoint
  (`Capabilities: [40] Express (v2) Root Complex Integrated Endpoint`), has
  no `link/` directory, and the kernel reports `ACPI FADT declares the system
  doesn't support PCIe ASPM, so disable it`.
- Firmware: the failure precedes `loaded firmware version`; a healthy boot
  loads `so-a0-hr-b0-89.ucode` from `firmware-iwlwifi 20250410-2`.
- BIOS Fast Boot: already `Thorough` (`Fastboot` attribute).
- Intel AMT / vPro: `/sys/class/mei/mei0/kind` is `mei`, `iwlmei` is not
  loaded, and the BIOS attribute list has no AMT/MEBx entry.
- Windows Fast Startup: the same `-110` is reported on machines with no
  Windows installed. Disabling it (`powercfg /h off`) is worth doing as
  hygiene, not as a fix.

## Upstream

Two patches target this, neither merged as of 2026-12-02:

- `wifi: iwlwifi: pcie: use the CSME path when the NIC cannot be woken at probe`
- `wifi: iwlwifi: pcie: support shutdown operation` — a D3hot transition at
  shutdown so the next kernel can re-initialise the device.

Do not pin or hold the kernel: it does not fix this and freezes security
updates.

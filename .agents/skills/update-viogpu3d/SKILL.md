---
name: update-viogpu3d
description: Update the viogpu3d driver inside the already built Windows 3D and Neptune VMs after the milesbuckton/kvm-guest-drivers-windows fork publishes a new release (rebase, upstream merge, Mesa bump), without rebuilding the VMs. Use when the user asks to update/refresh viogpu3d or the Windows GPU driver on the VMs, push a new driver release to the VMs, or check which driver the VMs run. Runs one VM at a time.
---

# Update viogpu3d on the Windows VMs

The VMs get viogpu3d from the fork's **Latest** GitHub release, not from a build
inside the guest, so updating means: wait for the fork's release workflow to
publish, then run `scripts/update-viogpu3d.py`. The script installs the new
package over qemu-ga and reboots each guest; no rebuild, no RDP.

## Hard rules

- **Release first.** A push to the fork does nothing until a manual
  `workflow_dispatch` run of its release workflow on `master` has published new
  `viogpu3d-arm64-win11.zip` / `viogpu3d-neptune-arm64-win11.zip` assets (with
  `.sha256` sidecars) as the Latest release. Check before running:
  `gh release view --repo milesbuckton/kvm-guest-drivers-windows --json tagName,publishedAt,assets`.
- **One VM at a time.** The script refuses to start while another fleet VM runs
  (shared `~/VMs` cache, fixed RDP ports). Close any VM the user has open first.
- **Never `pkill` QEMU.** VMs the script started are shut down with
  `system_powerdown`; VMs that were already running are left running.
- Success marker: last line `VIOGPU3D-UPDATE-OK`. Anything else is a failure;
  report the per-VM summary and the failing lines verbatim before fixing.

## Fixed facts

| VM | Dir | RDP | Package |
|---|---|---|---|
| windows-11-3d-moltenvk | `~/VMs/windows-11-3d-moltenvk` | 3390 | `viogpu3d-arm64-win11.zip` |
| windows-11-3d-kosmickrisp | `~/VMs/windows-11-3d-kosmickrisp` | 3391 | `viogpu3d-arm64-win11.zip` |
| windows-11-neptune | `~/VMs/windows-11-neptune` | 3392 | `viogpu3d-neptune-arm64-win11.zip` |

- The 2D VM (`windows-11-2d`) has no viogpu3d and is never touched.
- Host log: `~/VMs/windows-viogpu3d-update.log` (overwritten per run).
  Guest log: `C:\Windows\Setup\viogpu3d-update.log`.
- Each VM caches its package in `<vm>/viogpu3d.zip` + `<vm>/viogpu3d/`; the
  script re-checks the release `.sha256` and downloads again only when it changed.
- Fork releases now carry `DriverVer`
  `100.6.<run number>.<run attempt>`, so each release has its own INF and
  pnputil installs it as a newer package. Releases up to run 105 all used
  `100.6.101.58000` (only the date moved), so pnputil may rank the new package
  equal to the installed one and keep the old one ("Driver package is
  up-to-date on device"). The script then deletes the other viogpu3d packages
  so the device has to take the new one. Success is judged by the SHA-256 of
  the loaded `viogpu3d.sys`, not the version.

## Steps

```bash
cd ~/Developer/windows-desktop-vm
python3 scripts/update-viogpu3d.py                 # all 3D + Neptune VMs that exist
python3 scripts/update-viogpu3d.py windows-11-neptune   # one VM
```

Allow ~5 min per VM that needs the update (boot, copy, install, reboot) and
under a minute per VM that is already current. Use a 40 min tool timeout for a
full run.

Per VM the script: starts the VM if needed, waits for RDP + the first-logon
marker, waits out any pending first-logon reboot, turns test signing on if it is
off, compares the loaded `viogpu3d.sys` with the package's (`CURRENT` when equal),
else copies the package to `C:\viogpu3d-update.zip`, imports the test certificate
into Root + TrustedPublisher, runs `pnputil /add-driver /install`, reboots, checks
the device (problem 0, `vgpusrv` running, new `viogpu3d.sys`), and removes the
old packages (`UPDATED`).

Options:

- `--drivers DIR` installs a local build (an extracted package with
  `viogpu3d.inf`, `viogpu3d.sys`, `VirtIOTestCert.cer`), e.g. a CI artifact,
  before it is released.
- `--url URL [--sha256 HEX]` installs another release archive (e.g. a tagged one
  instead of Latest).
- `--force` reinstalls even when the VM already runs the package's `viogpu3d.sys`.
- `--keep-running` leaves the VMs running afterwards (for testing in RDP).

## Validate

After `UPDATED`, the graphics checks the user runs by hand still apply: RDP to
the VM, `dxdiag` shows the VirtIO GPU adapter, and a D3D11 app (or the user's
32-bit test app) renders.

## Failure handling

- **`qemu-ga socket: [Errno 61] Connection refused`** for several minutes: the
  guest's QEMU-GA service is missing or stopped. QEMU keeps the first unanswered
  connection open, so every later connect is refused until the guest agent opens
  the port. RDP still works. Start the `QEMU-GA` service over RDP, or rebuild the
  VM.
- **Device problem 28 (`CM_PROB_FAILED_INSTALL`) before the update**: the VM was
  built without the driver (fleet builds before the marker fix verified the VM
  before install.cmd ran). The script installs it like any update.
- **`the device is not running the new viogpu3d.sys`**: read
  `C:\Windows\Setup\viogpu3d-update.log` over RDP; `pnputil /enum-drivers` shows
  which `oemN.inf` packages remain. If pnputil said `(Already exists in the
  system)` with the same `oemN.inf` the device already uses, the VM has an
  earlier build with an identical INF (same driver-store folder) but a
  different `viogpu3d.sys`, so there is no other package to remove. Run
  `pnputil /delete-driver oemN.inf /uninstall` in the guest over qemu-ga, shut
  the VM down with `system_powerdown`, and run the script for that VM again.
- **Test signing off**: the script enables it and reboots once.

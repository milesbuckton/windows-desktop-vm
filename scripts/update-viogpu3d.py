#!/usr/bin/env python3
"""Update the viogpu3d driver inside already built 3D / Neptune VMs.

For use after the kvm-guest-drivers-windows fork publishes a new release, so
the VMs do not have to be rebuilt. For each VM, one at a time: fetch the
package its build used (the Latest release of the same archive, checked
against its .sha256), boot the VM, compare the loaded viogpu3d.sys with the
package's, and when they differ copy the package in over qemu-ga, import the
test certificate, `pnputil /add-driver /install`, reboot, and check that the
device is working on the new viogpu3d.sys. VMs this script started are shut
down again with system_powerdown. Lines and the summary also go to UPDATE_LOG.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import importlib.util
import io
import json
import re
import subprocess
import sys
import time
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
from windows_vm import media
from windows_vm.monitor import qemu_running
from windows_vm.orchestrator import verify
from windows_vm.qga import GuestAgent, QGAError

_spec = importlib.util.spec_from_file_location(
    "build_fleet_sequential", REPO / "scripts" / "build-fleet-sequential.py")
fleet = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fleet)

UPDATE_LOG = Path("~/VMs/windows-viogpu3d-update.log").expanduser()
BOOT_TIMEOUT = 900.0
REBOOT_DOWN_TIMEOUT = 180.0
DEVICE_TIMEOUT = 180.0
FIRSTLOGON_TIMEOUT = 600.0
INSTALL_TIMEOUT = 600.0
GUEST_ZIP = r"C:\viogpu3d-update.zip"

_log_file = None


def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)
    if _log_file is not None:
        _log_file.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}\n")
        _log_file.flush()


def _out(line: str = "") -> None:
    print(line, flush=True)
    if _log_file is not None:
        _log_file.write(line + "\n")
        _log_file.flush()


fleet.log = log  # so fleet.shutdown_vm's lines reach UPDATE_LOG too


# The virtio-gpu device's driver, its device state, the viogpu3d.sys the
# VioGpu3D service runs from (in the driver store folder of the active
# package), test signing, and whether the first-logon viogpu3d step has run
# ("this-boot": it has, and its reboot is still to come), as one JSON line.
STATE_PS = r"""
$ErrorActionPreference = 'SilentlyContinue'
$ProgressPreference = 'SilentlyContinue'
$boot = (Get-CimInstance Win32_OperatingSystem).LastBootUpTime
$fl = Get-Item C:\Windows\Setup\viogpu3d-firstlogon.log
$dev = Get-CimInstance Win32_PnPSignedDriver |
  Where-Object { $_.HardWareID -like 'PCI\VEN_1AF4&DEV_1050*' } | Select-Object -First 1
$svc = Get-CimInstance Win32_SystemDriver -Filter "Name='VioGpu3D'"
$sys = "$($svc.PathName)" -replace '^\\\?\?\\', '' -replace '^\\SystemRoot', $env:SystemRoot
$sys = $sys -replace '^System32', "$env:SystemRoot\System32"
$hash = if ($sys -and (Test-Path $sys)) { (Get-FileHash $sys -Algorithm SHA256).Hash } else { '' }
$pnp = if ($dev) { Get-PnpDevice -InstanceId $dev.DeviceID }
$problem = if ($dev) {
  (Get-PnpDeviceProperty -InstanceId $dev.DeviceID -KeyName DEVPKEY_Device_ProblemCode).Data }
[pscustomobject]@{
  inf = "$($dev.InfName)"; version = "$($dev.DriverVersion)"
  date = if ($dev.DriverDate) { $dev.DriverDate.ToString('yyyy-MM-dd') } else { '' }
  status = "$($pnp.Status)"; problem = "$problem"
  sys = $sys; sha256 = "$hash"
  vgpusrv = "$((Get-Service vgpusrv).Status)"
  testsigning = if ((bcdedit /enum '{current}' | Out-String) -match 'testsigning\s+Yes') { 'Yes' } else { 'No' }
  firstlogon = if (-not $fl) { 'missing' } elseif ($fl.LastWriteTime -gt $boot) { 'this-boot' } else { 'done' }
} | ConvertTo-Json -Compress
"""

# Unpack the uploaded package and install it.
INSTALL_PS = r"""
$ErrorActionPreference = 'Continue'
$ProgressPreference = 'SilentlyContinue'
$zip = '__ZIP__'; $dir = 'C:\viogpu3d-update'
Start-Transcript C:\Windows\Setup\viogpu3d-update.log -Force | Out-Null
Remove-Item $dir -Recurse -Force -ErrorAction SilentlyContinue
Expand-Archive $zip $dir -Force
certutil -addstore -f Root "$dir\VirtIOTestCert.cer" | Out-Null
certutil -addstore -f TrustedPublisher "$dir\VirtIOTestCert.cer" | Out-Null
$out = pnputil /add-driver "$dir\viogpu3d.inf" /install | Out-String
Write-Output $out
$pub = if ($out -match 'Published Name:\s*(oem\d+\.inf)') { $Matches[1] } else { '' }
Remove-Item C:\viogpu3d -Recurse -Force -ErrorAction SilentlyContinue
Copy-Item $dir C:\viogpu3d -Recurse -Force
Remove-Item $zip -Force -ErrorAction SilentlyContinue
Write-Output "PUBLISHED=$pub"
Stop-Transcript | Out-Null
"""

# When Windows keeps the old package on the device after the reboot (both
# carry the same DriverVer date and version, e.g. two releases on one day),
# remove the other viogpu3d packages from the device and the driver store so
# it falls back to the new one.
FORCE_PS = r"""
$ProgressPreference = 'SilentlyContinue'
((pnputil /enum-drivers | Out-String) -split '\r?\n\s*\r?\n') |
  Where-Object { $_ -match 'Original Name:\s*viogpu3d\.inf' } |
  ForEach-Object { if ($_ -match 'Published Name:\s*(oem\d+\.inf)') { $Matches[1] } } |
  Where-Object { $_ -ne '__PUB__' } |
  ForEach-Object { Write-Output "removing $_"; pnputil /delete-driver $_ /uninstall /force | Out-String }
pnputil /scan-devices | Out-String
"""

# After a verified update: drop the viogpu3d packages the device no longer
# uses, so the driver store does not keep one per update.
CLEANUP_PS = r"""
$ProgressPreference = 'SilentlyContinue'
$active = (Get-CimInstance Win32_PnPSignedDriver |
  Where-Object { $_.HardWareID -like 'PCI\VEN_1AF4&DEV_1050*' } | Select-Object -First 1).InfName
((pnputil /enum-drivers | Out-String) -split '\r?\n\s*\r?\n') |
  Where-Object { $_ -match 'Original Name:\s*viogpu3d\.inf' } |
  ForEach-Object { if ($_ -match 'Published Name:\s*(oem\d+\.inf)') { $Matches[1] } } |
  Where-Object { $active -and $_ -ne $active } |
  ForEach-Object { pnputil /delete-driver $_ | Out-Null; Write-Output "removed $_" }
"""


def vm_gpu(target: Path) -> str | None:
    """The VM's --gpu mode from its launcher: "neptune", "3d" or None (2D)."""
    try:
        launcher = (target / "launch-vm.sh").read_text()
    except OSError:
        return None
    if "virtio-gpu-gl-pci" not in launcher:
        return None
    return "neptune" if "neptune=on" in launcher else "3d"


def default_targets() -> list[Path]:
    """The fleet's 3D and Neptune VMs that exist on this host."""
    targets = []
    for cfg in fleet.CONFIGS:
        target = (Path("~/VMs") / cfg["name"]).expanduser()
        if cfg.get("gpu") in ("3d", "neptune") and (target / "launch-vm.sh").exists():
            targets.append(target)
    return targets


def recorded_url(target: Path) -> str | None:
    """The viogpu3d URL the VM was built from (setup_vm.py records it)."""
    try:
        return json.loads((target / "viogpu3d.source.json").read_text()).get("url")
    except (OSError, json.JSONDecodeError):
        return None


def zip_dir(path: Path) -> bytes:
    """Zip a driver directory with its files at the archive root."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        for file in sorted(path.rglob("*")):
            if file.is_file() and not file.name.startswith("."):
                archive.write(file, file.relative_to(path).as_posix())
    return buf.getvalue()


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest().upper()


def driver_package(target: Path, gpu: str, args) -> Path:
    """Directory holding viogpu3d.inf/.sys and the test certificate."""
    if args.drivers:
        return media.viogpu3d_arm64_dir(Path(args.drivers).expanduser())
    url = args.url or recorded_url(target)
    tree = media.ensure_viogpu3d_drivers(target, url=url, expected_sha256=args.sha256,
                                         gpu=gpu, refresh=True)
    return media.viogpu3d_arm64_dir(tree)


def guest_state(agent: GuestAgent, attempts: int = 5) -> dict:
    """STATE_PS's result; qemu-ga can be slow to answer right after boot."""
    for attempt in range(1, attempts + 1):
        try:
            code, out, err = agent.powershell(STATE_PS, timeout=120)
            if code != 0 or not out.strip():
                raise QGAError(f"driver state query failed ({code}): {err.strip()[:300]}")
            return json.loads(out.strip().splitlines()[-1])
        except (QGAError, ValueError):
            if attempt == attempts:
                raise
            time.sleep(10.0)
    raise QGAError("unreachable")


def wait_settled(agent: GuestAgent, target: Path) -> dict:
    """Wait out a pending first-logon viogpu3d step (it enables test signing
    and reboots; a VM powered off right after its marker still has it to
    run) and make sure test signing is on. Returns the settled state."""
    deadline = time.time() + FIRSTLOGON_TIMEOUT
    while True:
        state = guest_state(agent)
        if state.get("firstlogon") == "this-boot":
            log("the first-logon viogpu3d step just ran; waiting for its reboot")
            deadline_down = time.time() + REBOOT_DOWN_TIMEOUT
            while time.time() < deadline_down and agent.ping():
                time.sleep(3.0)
            if not verify(target, timeout=BOOT_TIMEOUT):
                raise QGAError(f"{target.name} did not come back after its reboot")
            continue
        if state.get("firstlogon") == "done" or time.time() >= deadline:
            break
        log("waiting for the first-logon viogpu3d step to run")
        time.sleep(15.0)
    if state.get("testsigning") != "Yes":
        log("test signing is off; turning it on and rebooting")
        code, _, err = agent.run("bcdedit.exe", ["/set", "testsigning", "on"])
        if code != 0:
            raise QGAError(f"bcdedit /set testsigning on failed: {err.strip()}")
        if not reboot(agent, target):
            raise QGAError(f"{target.name} did not come back after the reboot")
        state = guest_state(agent)
    return state


def device_ok(state: dict) -> bool:
    return state.get("status") == "OK" and state.get("problem") in ("", "0")


def describe(state: dict) -> str:
    return (f"{state.get('inf')} {state.get('version')} ({state.get('date')}), "
            f"device {state.get('status')} problem {state.get('problem') or 0}, "
            f"vgpusrv {state.get('vgpusrv') or 'missing'}")


def start_vm(target: Path) -> subprocess.Popen:
    with open(target / "launch.log", "ab") as launch_log:
        return subprocess.Popen(["bash", str(target / "launch-vm.sh")],
                                start_new_session=True, stdin=subprocess.DEVNULL,
                                stdout=launch_log, stderr=subprocess.STDOUT)


def reboot(agent: GuestAgent, target: Path) -> bool:
    """Restart Windows and wait until it is back (RDP + marker)."""
    agent.run("shutdown.exe", ["/r", "/t", "5", "/d", "p:2:4",
                               "/c", "viogpu3d driver update"], timeout=60)
    deadline = time.time() + REBOOT_DOWN_TIMEOUT
    while time.time() < deadline and agent.ping():
        time.sleep(3.0)
    return verify(target, timeout=BOOT_TIMEOUT)


def wait_device(agent: GuestAgent) -> dict:
    """Driver state once the device has started, or the last state seen."""
    deadline = time.time() + DEVICE_TIMEOUT
    while True:
        try:
            state = guest_state(agent)
        except (QGAError, ValueError):
            state = {}
        if device_ok(state) or time.time() >= deadline:
            return state
        time.sleep(10.0)


def force_package(agent: GuestAgent, published: str, reason: str) -> None:
    log(f"{reason}; removing the other viogpu3d packages so the device takes {published}")
    _, out, err = agent.powershell(FORCE_PS.replace("__PUB__", published),
                                   timeout=INSTALL_TIMEOUT)
    for line in (out + err).splitlines():
        if line.strip():
            log(f"  guest: {line.rstrip()}")


def update_vm(target: Path, args) -> str:
    """Update one VM. Returns UPDATED, CURRENT or FAIL."""
    gpu = vm_gpu(target)
    if gpu is None:
        log(f"{target.name}: not a 3D or Neptune VM (no virtio-gpu-gl-pci); skipped")
        return "FAIL"
    package = driver_package(target, gpu, args)
    want = file_sha256(package / "viogpu3d.sys")
    log(f"package: {package} (viogpu3d.sys {want[:12]})")

    agent = GuestAgent(str(target / "qga.sock"), timeout=60.0)
    if not verify(target, timeout=BOOT_TIMEOUT):
        log(f"{target.name} did not come up within {BOOT_TIMEOUT / 60:.0f} min")
        return "FAIL"
    before = wait_settled(agent, target)
    log(f"installed: {describe(before)}, viogpu3d.sys {before.get('sha256', '')[:12]}")
    if before.get("sha256") == want and device_ok(before) and not args.force:
        log(f"{target.name} already runs this viogpu3d.sys; nothing to do")
        return "CURRENT"

    data = zip_dir(package)
    log(f"copying the package into the guest ({len(data) / 1e6:.1f} MB over qemu-ga)")
    agent.write_file(GUEST_ZIP, data)
    code, out, err = agent.powershell(INSTALL_PS.replace("__ZIP__", GUEST_ZIP),
                                      timeout=INSTALL_TIMEOUT)
    for line in (out + err).splitlines():
        if line.strip():
            log(f"  guest: {line.rstrip()}")
    if code != 0:
        log(f"install script exited {code}")
        return "FAIL"

    published = re.search(r"PUBLISHED=(oem\d+\.inf)", out)
    # pnputil keeps the current package when it ranks equal (same DriverVer).
    if published and "up-to-date on device" in out:
        force_package(agent, published.group(1), "pnputil kept the installed package")
    log("rebooting the guest to load the new driver")
    if not reboot(agent, target):
        log(f"{target.name} did not come back after the reboot")
        return "FAIL"
    after = wait_device(agent)
    if after.get("sha256") != want and published:
        force_package(agent, published.group(1), f"the device kept {after.get('inf')}")
        if not reboot(agent, target):
            log(f"{target.name} did not come back after the reboot")
            return "FAIL"
        after = wait_device(agent)
    log(f"now: {describe(after)}, viogpu3d.sys {after.get('sha256', '')[:12]}")
    if after.get("sha256") != want:
        log("the device is not running the new viogpu3d.sys "
            "(see C:\\Windows\\Setup\\viogpu3d-update.log in the guest)")
        return "FAIL"
    if not device_ok(after):
        log("the new driver loaded but the device is not working")
        return "FAIL"
    _, out, _ = agent.powershell(CLEANUP_PS, timeout=300)
    for line in out.splitlines():
        if line.strip():
            log(f"  guest: {line.rstrip()}")
    return "UPDATED"


def run(targets: list[Path], args) -> dict[str, str]:
    results = {target.name: "NOT RUN" for target in targets}
    for target in targets:
        start = time.time()
        log(f"=== {target.name} ===")
        others = [t for t in default_targets() + targets
                  if t != target and qemu_running(t)]
        if others:
            log(f"{others[0].name} is running; only one VM may run at a time")
            results[target.name] = "FAIL"
            break
        was_running = qemu_running(target)
        if not was_running:
            log(f"starting {target.name}")
            start_vm(target)
        try:
            results[target.name] = update_vm(target, args)
        except (media.MediaError, QGAError, OSError, ValueError) as exc:
            log(f"{target.name}: {exc}")
            if isinstance(exc, QGAError) and "socket" in str(exc):
                log("  qemu-ga in the guest never answered (the service is missing "
                    "or stopped); this script needs it, so rebuild the VM or "
                    "start the QEMU-GA service over RDP")
            results[target.name] = "FAIL"
        if was_running or args.keep_running:
            log(f"leaving {target.name} running")
        elif not fleet.shutdown_vm(target):
            log(f"{target.name} did not shut down; not updating further VMs")
            results[target.name] = "FAIL"
            break
        log(f"=== {target.name} {results[target.name]} after {fleet._elapsed(start)} ===")
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("vms", nargs="*",
                        help="VM names under ~/VMs or target dirs "
                             "(default: the fleet's 3D and Neptune VMs)")
    parser.add_argument("--url", help="viogpu3d zip URL (default: the one each VM "
                                      "was built from, i.e. the Latest release)")
    parser.add_argument("--sha256", help="expected sha256 of the --url archive")
    parser.add_argument("--drivers", help="local driver directory instead of a release")
    parser.add_argument("--force", action="store_true",
                        help="install even when the VM already runs this viogpu3d.sys")
    parser.add_argument("--keep-running", action="store_true",
                        help="leave the VMs running afterwards")
    args = parser.parse_args(argv)
    targets = [Path(v).expanduser() if "/" in v else (Path("~/VMs") / v).expanduser()
               for v in args.vms] or default_targets()
    if not targets:
        print("no 3D or Neptune VMs found under ~/VMs")
        return 1

    global _log_file  # pylint: disable=global-statement
    with open(fleet.LOCK_PATH, "w", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("a fleet build or driver update is already running")
            return 1
        UPDATE_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(UPDATE_LOG, "w", encoding="utf-8") as _log_file:
            start = time.time()
            log(f"=== viogpu3d update: {', '.join(t.name for t in targets)} "
                f"(log: {UPDATE_LOG}) ===")
            results = run(targets, args)
            _out()
            _out(f"== viogpu3d update summary ({fleet._elapsed(start)}) ==")
            for name, status in results.items():
                _out(f"  {status:<7}  {name}")
            ok = all(status in ("UPDATED", "CURRENT") for status in results.values())
            _out("VIOGPU3D-UPDATE-OK" if ok else "VIOGPU3D-UPDATE-FAIL")
        _log_file = None
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

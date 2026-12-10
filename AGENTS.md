# AGENTS.md

Maintainer notes for agents working in this repository. User-facing docs are in
[README.md](./README.md); design, gates and timings in
[docs/ARCHITECTURE.md](./docs/ARCHITECTURE.md).

## Project skills

- **`update-viogpu3d`** (`.agents/skills/update-viogpu3d/SKILL.md`, also the
  `/update-viogpu3d` command): after the
  [kvm-guest-drivers-windows](https://github.com/milesbuckton/kvm-guest-drivers-windows)
  fork publishes a new release, installs the new viogpu3d package into each
  built 3D / Neptune VM over qemu-ga with `scripts/update-viogpu3d.py`, one VM
  at a time, without rebuilding them. Use whenever refreshing the Windows GPU
  driver on existing VMs after a fork push.

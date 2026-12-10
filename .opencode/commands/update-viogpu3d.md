---
description: Install the latest kvm-guest-drivers-windows viogpu3d release into the built Windows 3D / Neptune VMs without rebuilding them
---

Load and follow the `update-viogpu3d` skill at `.agents/skills/update-viogpu3d/SKILL.md` exactly as written.

The skill file is the single source of truth for this workflow. In particular, do not improvise anything it pins down:

- Its hard rules: check that the fork's release workflow has published a new Latest release first, one VM at a time, never `pkill` QEMU, and success only on `VIOGPU3D-UPDATE-OK`.
- Run `scripts/update-viogpu3d.py` from the repository root (`~/Developer/windows-desktop-vm`), not from another directory.

If anything in this message conflicts with the skill, the skill wins. Report the per-VM summary (`CURRENT` / `UPDATED` / `FAIL`) and any failing lines verbatim when done.

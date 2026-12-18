# MSM8916-linux-dongle

Builds a custom kernel and root filesystems for the HMUF02 4G modem stick (MSM8916) with GitHub Actions.

The source is [msm8916-mainline/linux](https://github.com/msm8916-mainline/linux), by default tag
`v6.12.1-msm8916`, which is the source postmarketOS uses.

## Layout

```
.github/workflows/MSM8916-linux.yml          manual kernel build
kernel/config/linux-<X.Y>.config             kernel config, picked by the source's version
kernel/dts/<board>.dts                       device trees added to the kernel, all are built
kernel/dts/known-good/<board>.<ref>.sha256   checksums of DTBs proven to boot
kernel/stable/SHA256SUMS                     checksums of kernel.org stable patches
scripts/build.sh                             build steps: fetch, patch, configure, dtb, compile, package
.github/workflows/MSM8916-rootfs.yml         manual rootfs build
rootfs/common/                               device files every distro gets (firmware loader, USB gadget, ...)
rootfs/<distro>/packages.txt                 packages for that distro
scripts/rootfs-<distro>.sh                   rootfs build steps: build, verify, package
```

- `linux-6.12.config`: taken from the working postmarketOS 6.12.1 kernel
- `linux-7.3.config`: the same config adapted to `wip/msm8916/7.3`, without drivers for unrelated new SoCs
- `msm8916-hmuf02-v5.dts`: HMUF02 stick, with the modem and video decoder disabled

## Adding a kernel version

1. Copy the closest config to `kernel/config/linux-<X.Y>.config`.
2. In a checkout of that kernel, run `olddefconfig` on it (`ARCH=arm64 CROSS_COMPILE=aarch64-linux-gnu-`) and review the changes.
3. Run the workflow with the new `kernel_ref`. Pin `wip/` branches to a commit id, because they change.

## Stable updates

Set `stable_version` (for example `7.3.9`) to apply kernel.org's combined `patch-X.Y.Z` to an `X.Y.0` source.
Add the patch's line from `https://cdn.kernel.org/pub/linux/kernel/v7.x/sha256sums.asc` to `kernel/stable/SHA256SUMS` first.

## Adding a device

Put its source in `kernel/dts/<board>.dts`. Boards already in the kernel tree only need a file here if they are customized.

## Build

Actions > **MSM8916-linux** > Run workflow, or `gh workflow run MSM8916-linux`.
The artifact holds `linux-<version>-<run>.tar.gz`, the final config, its differences from the base config, `System.map` and checksums.

## Contents of the tarball

- `boot/vmlinuz-<version>`
- `boot/dtbs/qcom/<board>-<version>.dtb`, one for each board in `kernel/dts`
- `usr/lib/modules/<version>/`, including the `depmod` index

## Install

Manual: copy the three items to the same paths on the stick, run `sudo depmod <version>`,
then point the `linux` and `fdt` lines of `/boot/extlinux/extlinux.conf` at the new files. Keep the old kernel as a fallback.
Use a different `localversion` for each build you want installed at the same time.

## Root filesystem

Actions > **MSM8916-rootfs** > Run workflow (only `fedora` so far). It runs on a native arm64 runner in a
Fedora container, so no QEMU is needed. The artifact holds `rootfs-fedora-<release>-msm8916-<run>.tar.gz`
(owners, modes and file capabilities kept: unpack with `tar --numeric-owner --xattrs --xattrs-include='*' --acls`),
the package list, sizes and checksums.

The image has no kernel modules, Wi-Fi password, SSH key, firmware blobs, host keys or fstab. Those are per stick and
are added when installing: modules from the kernel tarball, the rest from the stick's current system.

Included: systemd, NetworkManager with Wi-Fi, OpenSSH, chrony, BlueZ, PipeWire with WirePlumber and the PulseAudio
service, the firmware loader for the Wi-Fi blobs on the stick's partitions, and a configfs USB gadget
(NCM network on `usb0`, ACM serial on `ttyGS0`). User `user` (uid 1000) has passwordless sudo, logs in with an SSH key
only, and has lingering on so its audio stack runs at boot. Root is locked, but autologs in on the UART console
and on the USB serial port (`ttyGS0` on the stick, `/dev/ttyACM0` on the computer: `picocom /dev/ttyACM0`), which works
without Wi-Fi or SSH. Anyone with physical access to the stick gets a root shell this way.
The kernel has no SELinux, so Fedora runs without it.

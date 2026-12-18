# MSM8916-linux-dongle

Builds a custom kernel for the HMUF02 4G modem stick (MSM8916) with GitHub Actions.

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
rootfs/common/                               device files for a root filesystem (firmware loader, USB gadget, ...)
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

## Root filesystem files

`rootfs/common/` holds the stick's device files, laid out as they go into a root filesystem. There is no rootfs
build yet (a Fedora one was tried and dropped).

- `msm-firmware-loader`: links the Wi-Fi and Bluetooth blobs from the stick's own partitions, once per boot
- `usb-gadget`: configfs gadget with NCM network on `usb0` and ACM serial on `ttyGS0`
- root autologin on the UART console and on the USB serial port (`ttyGS0` on the stick, `/dev/ttyACM0` on the
  computer: `picocom /dev/ttyACM0`), which works without Wi-Fi or SSH. Anyone with physical access gets a root shell.
- systemd hardware watchdog (30 s), journald size and 15 s sync, NetworkManager Wi-Fi power save off, USB link-local SSH

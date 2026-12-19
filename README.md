# MSM8916-linux-dongle

Builds a custom kernel and a minimal Debian root filesystem for the HMUF02 4G modem stick (MSM8916) with GitHub Actions.

The source is [msm8916-mainline/linux](https://github.com/msm8916-mainline/linux), by default tag
`v6.12.1-msm8916`, which is the source postmarketOS uses.

## Layout

```
.github/workflows/MSM8916-linux.yml          manual kernel build
kernel/config/linux-<X.Y>.config             kernel config for all X.Y.Z versions
kernel/dts/<board>.dts                       device trees of our boards, all are built
kernel/dts/overlays/<board>/<target>.dtso    overlays: small changes to a board, merged in by the build
kernel/stable/SHA256SUMS                     checksums of kernel.org stable patches
scripts/build-kernel.sh                      kernel build steps: fetch, patch, configure, dtb, compile, package
.github/workflows/MSM8916-rootfs.yml         manual rootfs build
debian/rootfs/                               device files for the stick (firmware loader, USB gadget, ...)
debian/packages-list                         packages to install
scripts/build-debian-rootfs.sh               rootfs build steps: build, verify, package
scripts/collect_stick_files.py               on your computer: copy the stick's own files (Wi-Fi, SSH key, ...)
scripts/make_image.py                        on your computer: build the images to flash
scripts/common.py                            helpers the scripts share
```

The kernel and rootfs builds are shell scripts; the two for your computer are Python 3.11 or newer without extra
packages. Each starts with a description of what it does. The scripts in `debian/rootfs/` run on the stick, which has no Python, so they are shell.

- `linux-6.12.config`: taken from the working postmarketOS 6.12.1 kernel
- `linux-7.3.config`: the same config adapted to `wip/msm8916/7.3`, without drivers for unrelated new SoCs
- `msm8916-hmuf02-v5.dts`: HMUF02 stick, with the modem and video decoder disabled
- `overlays/msm8916-hmuf02-v5/battery.dtso`: adds the voltage channel of the battery pads

## Adding a kernel version

Only a new major.minor version, such as 7.4, needs a config. Patch releases (7.3.9, 7.3.10) share `linux-7.3.config`.

1. Copy the closest config to `kernel/config/linux-<X.Y>.config`.
2. In a checkout of that kernel, run `olddefconfig` on it (`ARCH=arm64 CROSS_COMPILE=aarch64-linux-gnu-`) and review the changes.
3. Run the workflow with the new `kernel_ref`. Pin `wip/` branches to a commit id, because they change.

## Stable updates

Set `stable_version` (for example `7.3.9`) to apply kernel.org's combined `patch-X.Y.Z` to an `X.Y.0` source.
Add the patch's line from `https://cdn.kernel.org/pub/linux/kernel/v7.x/sha256sums.asc` to `kernel/stable/SHA256SUMS` first.

## Adding a device

Put its device tree in `kernel/dts/<board>.dts`.

To change a board later, leave its `.dts` alone and add an overlay, `kernel/dts/overlays/<board>/<target>.dtso`,
with only the change. The build merges it, so the bootloader always gets one ordinary `.dtb` file. Delete the overlay to undo it.

## Build

Actions > **MSM8916-linux** > Run workflow, or `gh workflow run MSM8916-linux`.
The artifact holds `linux-<version>-<run>.tar.gz`, the final config, its differences from the base config, `System.map` and checksums.

## Contents of the tarball

- `boot/vmlinuz-<version>`
- `boot/dtbs/qcom/<board>-<version>.dtb`, one for each board, with its overlays merged in
- `usr/lib/modules/<version>/`, including the `depmod` index

## Install

Manual: copy the three items to the same paths on the stick, run `sudo depmod <version>`,
then point the `linux` and `fdt` lines of `/boot/extlinux/extlinux.conf` at the new files. Keep the old kernel as a fallback.
Use a different `localversion` for each build you want installed at the same time.

## Images to flash

On a Linux computer with e2fsprogs, the GitHub command line tool (`gh`) and SSH access to the stick:

```
scripts/collect_stick_files.py stick.tar
scripts/make_image.py -s stick.tar -o dongle
```

This takes the latest successful kernel and rootfs builds (or `-k` and `-r`), adds the stick's own files, and writes
`dongle-rootfs.img`, `dongle-boot.img`, their checksums, and `dongle.txt` with the flash commands.
The tar and the images hold your Wi-Fi password and SSH keys: do not publish them.

## Root filesystem

Actions > **MSM8916-rootfs** > Run workflow (`debian`, release `trixie`), or `gh workflow run MSM8916-rootfs`.
It runs `mmdebstrap` in a Debian container on a native arm64 runner, so no QEMU is needed. The artifact holds
`rootfs-debian-<release>-msm8916-<run>.tar.gz` (owners, modes and file capabilities kept: unpack with
`tar --numeric-owner --xattrs --xattrs-include='*' --acls`), the package list, enabled units, sizes and checksums.

Debian minbase plus `debian/packages-list`, without recommends, man pages, docs or translations (also for
packages installed later): systemd, NetworkManager with Wi-Fi, OpenSSH, timesyncd, BlueZ, PipeWire with WirePlumber
and the PulseAudio service (real-time priority through rtkit), btop, htop, tmux and a few tools.

- Host `dongle`, user `debian` (uid 1000): passwordless sudo, lingering on so its audio stack runs at boot. The image
  has no password (locked): log in with an SSH key the first time, and the first interactive login asks you to set
  one (Ctrl-C skips until the next login; `ssh host 'cmd'`, scp and rsync are not stopped by it). Without a key in
  `~debian/.ssh/authorized_keys`, set it from the USB serial console instead: `passwd debian`.
- Root has no password, but autologs in on the UART console and on the USB serial port (`ttyGS0` on the stick,
  `/dev/ttyACM0` on the computer: `picocom /dev/ttyACM0`), which works without Wi-Fi or SSH. These logins start no
  `systemd --user` for root (`touch /etc/systemd/root-user-manager` to allow it). Anyone with physical
  access gets a root shell.
- `/boot` is mounted by `PARTLABEL=boot` with `nofail`. Time zone UTC, locale `C.UTF-8`.
- `systemd-growfs-root` grows `/` to fill its partition at every boot, so an image can be flashed at its used size.
- apt's daily timers are off: run `sudo apt update` before installing packages.

The image has no kernel modules, Wi-Fi password, SSH key, firmware blobs or SSH host keys. Those are per stick and are
added when installing: modules from the kernel tarball, the rest from the stick's current system. Host keys are made
on first boot.

`debian/rootfs/` holds the stick's device files:

- `msm-firmware-loader`: links the Wi-Fi and Bluetooth blobs from the stick's own partitions, once per boot
- `usb-gadget`: configfs gadget with NCM network on `usb0` and ACM serial on `ttyGS0`
- systemd hardware watchdog (30 s), journald size and 15 s sync, NetworkManager Wi-Fi power save off, USB link-local SSH

# MSM8916-linux-dongle

Builds a custom kernel for the HMUF02 4G modem stick (MSM8916) with GitHub Actions.

- Source: [msm8916-mainline/linux](https://github.com/msm8916-mainline/linux), tag `v6.12.1-msm8916` by default (the source postmarketOS uses)
- Config: `kernel/config-<version>`, picked from the source's version
  - `config-6.12`: taken from the working postmarketOS 6.12.1 kernel
  - `config-7.3`: the same config adapted to `wip/msm8916/7.3`, without drivers for unrelated new SoCs
- Device tree: `kernel/msm8916-hmuf02-v5.dts` (modem and video decoder disabled)

## Build

Actions > **MSM8916-linux** > Run workflow, or `gh workflow run MSM8916-linux`.
The artifact holds `linux-<version>-<run>.tar.gz`, the final config, its differences from the base config, `System.map` and checksums.

## Contents of the tarball

- `boot/vmlinuz-<version>`
- `boot/dtbs/qcom/msm8916-hmuf02-v5-<version>.dtb`
- `usr/lib/modules/<version>/`, including the `depmod` index

## Install

Manual: copy the three items to the same paths on the stick, run `sudo depmod <version>`,
then point the `linux` and `fdt` lines of `/boot/extlinux/extlinux.conf` at the new files. Keep the old kernel as a fallback.
Use a different `localversion` for each build you want installed at the same time.

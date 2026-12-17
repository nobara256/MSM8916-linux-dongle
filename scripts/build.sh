#!/bin/bash
# Build steps for the HMUF02 kernel: fetch | configure | dtb | compile | package
set -euo pipefail
TOP=$(cd "$(dirname "$0")/.." && pwd)
: "${KERNEL_REPO:=https://github.com/msm8916-mainline/linux.git}" "${KERNEL_REF:=v6.12.1-msm8916}"
: "${LOCALVER:=-msm8916-nobara}" "${PKGREV:=1}" "${SRC:=$TOP/linux}" "${OUT:=$TOP/out}" "${CROSS_COMPILE:=aarch64-linux-gnu-}"
die() { echo "ERROR: $*" >&2; exit 1; }
[[ $LOCALVER =~ ^-[a-z0-9][a-z0-9.-]*$ ]] || die "bad localversion: $LOCALVER"
[[ $KERNEL_REF =~ ^[A-Za-z0-9][A-Za-z0-9._/-]*$ ]] || die "bad kernel ref: $KERNEL_REF"
[[ $PKGREV =~ ^[0-9]+$ ]] || die "bad package revision: $PKGREV"

KBUILD=$OUT/build DIST=$OUT/dist STAGE=$OUT/stage BOARD=msm8916-hmuf02-v5
QCOM=arch/arm64/boot/dts/qcom
export KBUILD_BUILD_USER=build KBUILD_BUILD_HOST=msm8916-linux-dongle
# LOCALVERSION= (empty) stops kbuild appending "+" to the version
mk() { make -C "$SRC" O="$KBUILD" ARCH=arm64 CROSS_COMPILE="$CROSS_COMPILE" LOCALVERSION= -j"$(nproc)" "$@"; }

# No initramfs: everything needed to mount the eMMC rootfs must be built in.
BUILTIN="EXT4_FS MMC_BLOCK MMC_SDHCI_MSM REGULATOR_QCOM_SMD_RPM QCOM_CLK_SMD_RPM QCOM_SMD_RPM RPMSG_QCOM_SMD
 MSM_GCC_8916 PINCTRL_MSM8916 SPMI_MSM_PMIC_ARB DEVTMPFS DEVTMPFS_MOUNT SERIAL_MSM_CONSOLE"
ENABLED="WCN36XX QCOM_WCNSS_PIL QCOM_WCNSS_CTRL BT_QCOMSMD USB_CONFIGFS USB_CONFIGFS_ACM USB_CONFIGFS_NCM USB_CHIPIDEA_UDC USB_CHIPIDEA_MSM PHY_QCOM_USB_HS"

fetch() {
	# works for tags, branches and commit ids
	git init -q "$SRC"
	git -C "$SRC" fetch -q --depth 1 "$KERNEL_REPO" "$KERNEL_REF"
	git -C "$SRC" checkout -q --detach FETCH_HEAD
	git -C "$SRC" log -1 --format='Source: %H %s'
}
configure() {
	local SERIES BASE
	SERIES=$(sed -nE 's/^(VERSION|PATCHLEVEL) = ([0-9]+)$/\2/p' "$SRC/Makefile" | paste -sd.)
	BASE=$TOP/kernel/config-$SERIES
	[ -s "$BASE" ] || die "no kernel/config-$SERIES for this source; add one first"
	echo "Using kernel/config-$SERIES"
	mkdir -p "$KBUILD" "$DIST"
	cp "$BASE" "$KBUILD/.config"
	"$SRC/scripts/config" --file "$KBUILD/.config" --set-str LOCALVERSION "$LOCALVER" --disable LOCALVERSION_AUTO
	mk olddefconfig
	echo "== changes from the known-good config"
	"$SRC/scripts/diffconfig" "$BASE" "$KBUILD/.config" | tee "$DIST/config.diff"
	for o in $BUILTIN; do grep -qx "CONFIG_$o=y" "$KBUILD/.config" || die "CONFIG_$o must be built in"; done
	for o in $ENABLED; do grep -qxE "CONFIG_$o=[ym]" "$KBUILD/.config" || die "CONFIG_$o must be enabled"; done
}
dtb() {
	cp "$TOP/kernel/$BOARD.dts" "$SRC/$QCOM/"
	mk "qcom/$BOARD.dtb"
	if [ "$KERNEL_REF" = v6.12.1-msm8916 ]; then
		# same DTB that is known to boot on the stick
		(cd "$TOP/kernel" && sha256sum "$KBUILD/$QCOM/$BOARD.dtb" | cut -d' ' -f1 | cmp - "$BOARD-6.12.1.sha256") \
			&& echo "DTB is identical to the known-good one" || echo "::warning::DTB differs from the known-good 6.12.1 build"
	fi
}
compile() {
	mk Image.gz modules
	rm -rf "$STAGE"
	mk INSTALL_MOD_PATH="$STAGE" INSTALL_MOD_STRIP=1 modules_install
}
package() {
	local KVER R E NAME
	KVER=$(cat "$KBUILD/include/config/kernel.release")
	[[ $KVER == *"$LOCALVER" ]] || die "unexpected kernel release $KVER"
	R=$OUT/root NAME=linux-$KVER-$PKGREV
	rm -rf "$R"; mkdir -p "$R/usr/lib/modules" "$DIST"
	install -Dm644 "$KBUILD/arch/arm64/boot/Image.gz" "$R/boot/vmlinuz-$KVER"
	install -Dm644 "$KBUILD/$QCOM/$BOARD.dtb" "$R/boot/dtbs/qcom/$BOARD-$KVER.dtb"
	gzip -t "$R/boot/vmlinuz-$KVER"
	[ "$(stat -c %s "$R/boot/vmlinuz-$KVER")" -lt $((16 << 20)) ] || die "kernel too large for the 64 MB boot partition"

	# An index without dependencies breaks Wi-Fi, so build it here and prove it works
	depmod -b "$STAGE" "$KVER"
	E=$(modprobe -d "$STAGE" -S "$KVER" --show-depends qcom_wcnss_pil)
	grep -q '/mdt_loader\.ko' <<< "$E" || die "Wi-Fi module dependencies are missing"
	cp -r "$STAGE/lib/modules/$KVER" "$R/usr/lib/modules/"
	rm -f "$R/usr/lib/modules/$KVER"/{build,source}
	find "$R" -type d -exec chmod 755 {} +; find "$R" -type f -exec chmod 644 {} +

	# Kernel and modules are already compressed, so gzip -1 is enough
	rm -f "$DIST"/*.tar.gz
	tar -C "$R" --sort=name --owner=0 --group=0 --numeric-owner -cf - boot usr | gzip -1n > "$DIST/$NAME.tar.gz"
	cp "$KBUILD/.config" "$DIST/config-$KVER"
	[ ! -f "$KBUILD/System.map" ] || cp "$KBUILD/System.map" "$DIST/System.map-$KVER"
	printf 'Source: %s\nRef:    %s (%s)\n' "$KERNEL_REPO" "$KERNEL_REF" "$(git -C "$SRC" rev-parse HEAD)" > "$DIST/SOURCE"
	(cd "$DIST" && rm -f SHA256SUMS && sha256sum -- * > SHA256SUMS && ls -l && cat SHA256SUMS)
}
case ${1:-} in fetch|configure|dtb|compile|package) "$1" ;; *) die "usage: $0 fetch|configure|dtb|compile|package" ;; esac

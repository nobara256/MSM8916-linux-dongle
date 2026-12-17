#!/bin/bash
# Build steps for the MSM8916 kernel: fetch | patch | configure | dtb | compile | package
set -euo pipefail
TOP=$(cd "$(dirname "$0")/.." && pwd)
: "${KERNEL_REPO:=https://github.com/msm8916-mainline/linux.git}" "${KERNEL_REF:=v6.12.1-msm8916}"
: "${LOCALVER:=-msm8916-nobara}" "${PKGREV:=1}" "${SRC:=$TOP/linux}" "${OUT:=$TOP/out}" "${CROSS_COMPILE:=aarch64-linux-gnu-}"
die() { echo "ERROR: $*" >&2; exit 1; }
[[ $LOCALVER =~ ^-[a-z0-9][a-z0-9.-]*$ ]] || die "bad localversion: $LOCALVER"
[[ $KERNEL_REF =~ ^[A-Za-z0-9][A-Za-z0-9._/-]*$ ]] || die "bad kernel ref: $KERNEL_REF"
[[ -z ${STABLE:=} || $STABLE =~ ^[0-9]+\.[0-9]+\.[1-9][0-9]*$ ]] || die "bad stable version: $STABLE"
[[ $PKGREV =~ ^[0-9]+$ ]] || die "bad package revision: $PKGREV"

KBUILD=$OUT/build DIST=$OUT/dist STAGE=$OUT/stage
QCOM=arch/arm64/boot/dts/qcom
# Every kernel/dts/*.dts is built and shipped
BOARDS=()
for f in "$TOP"/kernel/dts/*.dts; do [ -e "$f" ] || die "no device trees in kernel/dts"; BOARDS+=("$(basename "$f" .dts)"); done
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
series() { sed -nE 's/^(VERSION|PATCHLEVEL) = ([0-9]+)$/\2/p' "$SRC/Makefile" | paste -sd.; }
# Optional: bring an X.Y.0 source up to kernel.org stable release $STABLE
patch() {
	local P=patch-$STABLE.xz
	[ -n "$STABLE" ] || { echo "No stable patch requested"; return; }
	[ "${STABLE%.*}" = "$(series)" ] || die "stable $STABLE does not match source series $(series)"
	grep -qx 'SUBLEVEL = 0' "$SRC/Makefile" || die "source is not an X.Y.0 tree, cannot apply patch-$STABLE"
	mkdir -p "$OUT"
	grep " $P\$" "$TOP/kernel/stable/SHA256SUMS" > "$OUT/$P.sha256" || die "no checksum for $P in kernel/stable/SHA256SUMS"
	curl -fsSL --retry 3 -o "$OUT/$P" "https://cdn.kernel.org/pub/linux/kernel/v${STABLE%%.*}.x/$P"
	(cd "$OUT" && sha256sum -c "$P.sha256")
	xz -dc "$OUT/$P" | git -C "$SRC" apply --whitespace=nowarn - || die "$P does not apply cleanly"
	grep -qx "SUBLEVEL = ${STABLE##*.}" "$SRC/Makefile" || die "patch did not set the expected version"
	echo "Source is now $STABLE"
}
configure() {
	local SERIES BASE
	SERIES=$(series)
	BASE=$TOP/kernel/config/linux-$SERIES.config
	[ -s "$BASE" ] || die "no kernel/config/linux-$SERIES.config for this source; add one first"
	echo "Using kernel/config/linux-$SERIES.config"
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
	local b KNOWN SUM
	cp "$TOP"/kernel/dts/*.dts "$SRC/$QCOM/"
	local T=("${BOARDS[@]/#/qcom/}"); mk "${T[@]/%/.dtb}"
	for b in "${BOARDS[@]}"; do
		SUM=$(sha256sum < "$KBUILD/$QCOM/$b.dtb" | cut -d' ' -f1)
		echo "DTB $b: $SUM"
		# checksum of a DTB already proven to boot for this kernel ref
		KNOWN=$TOP/kernel/dts/known-good/$b.${KERNEL_REF//\//_}${STABLE:+.$STABLE}.sha256
		[ -f "$KNOWN" ] || continue
		if [ "$SUM" = "$(cat "$KNOWN")" ]; then echo "DTB $b is identical to the known-good one"
		else echo "::warning::DTB $b differs from the known-good one for $KERNEL_REF"; fi
	done
}
compile() {
	mk Image.gz modules
	rm -rf "$STAGE"
	mk INSTALL_MOD_PATH="$STAGE" INSTALL_MOD_STRIP=1 modules_install
}
package() {
	local KVER R E NAME b
	KVER=$(cat "$KBUILD/include/config/kernel.release")
	[[ $KVER == *"$LOCALVER" ]] || die "unexpected kernel release $KVER"
	R=$OUT/root NAME=linux-$KVER-$PKGREV
	rm -rf "$R"; mkdir -p "$R/usr/lib/modules" "$DIST"
	install -Dm644 "$KBUILD/arch/arm64/boot/Image.gz" "$R/boot/vmlinuz-$KVER"
	for b in "${BOARDS[@]}"; do install -Dm644 "$KBUILD/$QCOM/$b.dtb" "$R/boot/dtbs/qcom/$b-$KVER.dtb"; done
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
	printf 'Source: %s\nRef:    %s (%s)\nStable: %s\n' "$KERNEL_REPO" "$KERNEL_REF" "$(git -C "$SRC" rev-parse HEAD)" "${STABLE:-none}" > "$DIST/SOURCE"
	(cd "$DIST" && rm -f SHA256SUMS && sha256sum -- * > SHA256SUMS && ls -l && cat SHA256SUMS)
}
case ${1:-} in fetch|patch|configure|dtb|compile|package) "$1" ;; *) die "usage: $0 fetch|patch|configure|dtb|compile|package" ;; esac

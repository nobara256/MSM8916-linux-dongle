#!/bin/bash
# Builds a minimal Debian rootfs for the MSM8916 dongle. Runs as root in a Debian arm64 container.
#   scripts/rootfs-debian.sh build | verify | package
# Leaves out everything specific to one stick: Wi-Fi passwords, SSH keys, host keys, firmware blobs, kernel modules.
set -euo pipefail
TOP=$(cd "$(dirname "$0")/.." && pwd)
OUT=${OUT:-$TOP/out}
R=$OUT/rootfs
DIST=$OUT/dist
RELEASE=${RELEASE:-trixie}
PKGREV=${PKGREV:-0}
HOST=${HOST:-dongle}
USERNAME=${USERNAME:-debian}
MIRROR=http://deb.debian.org
COMPONENTS="main contrib non-free-firmware"
NAME=rootfs-debian-$RELEASE-msm8916-$PKGREV
# what systemd starts on the stick
UNITS="NetworkManager ssh sshd-keygen bluetooth systemd-timesyncd msm-firmware-loader usb-gadget
	serial-getty@ttyGS0.service"
# off: apt fetches its package lists only when asked (apt update), too heavy to do daily on 457 MB of RAM;
# networkd would compete with NetworkManager, ssh.socket conflicts with ssh.service
NOT_ENABLED="apt-daily.timer apt-daily-upgrade.timer systemd-networkd.service systemd-networkd-wait-online.service ssh.socket"
die() { echo "ERROR: $*" >&2; exit 1; }
[ "$(uname -m)" = aarch64 ] || die "run this on aarch64 (package scripts run natively)"
[[ $RELEASE =~ ^[a-z]+$ && $PKGREV =~ ^[0-9]+$ ]] || die "bad RELEASE or PKGREV"
[[ $HOST =~ ^[a-z0-9-]{1,63}$ && $USERNAME =~ ^[a-z][a-z0-9-]{0,31}$ ]] || die "bad HOST or USERNAME"
in_root() { chroot "$R" "$@"; }
# package scripts and some tools expect /proc, /sys and /dev
mount_api() {
	mkdir -p "$R"/proc "$R"/sys "$R"/dev
	mountpoint -q "$R/proc" || mount -t proc proc "$R/proc"
	mountpoint -q "$R/sys" || { mount --rbind /sys "$R/sys"; mount --make-rslave "$R/sys"; }
	mountpoint -q "$R/dev" || { mount --rbind /dev "$R/dev"; mount --make-rslave "$R/dev"; }
}
umount_api() { local m; for m in dev sys proc; do ! mountpoint -q "$R/$m" || umount -R "$R/$m"; done; }

build() {
	[ ! -e "$R" ] || die "$R exists"
	mkdir -p "$OUT"
	local pkgs
	pkgs=$(sed -e 's/#.*//' -e '/^[[:space:]]*$/d' "$TOP/rootfs/debian/packages.txt" | paste -sd, -)
	# no recommends, no man pages, docs or translations, also for packages installed later
	mmdebstrap --mode=root --variant=minbase --format=directory \
		--aptopt='APT::Install-Recommends "false"' --aptopt='APT::Install-Suggests "false"' \
		--dpkgopt='path-exclude=/usr/share/man/*' --dpkgopt='path-exclude=/usr/share/info/*' \
		--dpkgopt='path-exclude=/usr/share/doc/*' --dpkgopt='path-include=/usr/share/doc/*/copyright' \
		--dpkgopt='path-exclude=/usr/share/locale/*' --dpkgopt='path-include=/usr/share/locale/locale.alias' \
		--include="$pkgs" \
		"$RELEASE" "$R" \
		"deb $MIRROR/debian $RELEASE $COMPONENTS" \
		"deb $MIRROR/debian $RELEASE-updates $COMPONENTS" \
		"deb $MIRROR/debian-security $RELEASE-security $COMPONENTS"
	mount_api; trap umount_api EXIT

	# device files shared by every distro, then fix owners and modes; through tar, so directory
	# links in the image are kept and existing directories keep their package modes; no group/world write
	tar -C "$TOP/rootfs/common" --owner=0 --group=0 --mode='go-w' -cf - . |
		tar -C "$R" --keep-directory-symlink --no-overwrite-dir -xf -
	rm -f "$R/usr/lib/firmware/msm-firmware-loader/.keep"
	chmod 600 "$R/etc/NetworkManager/system-connections/"*.nmconnection

	echo "$HOST" > "$R/etc/hostname"
	printf '127.0.0.1\tlocalhost\n127.0.1.1\t%s\n::1\t\tlocalhost ip6-localhost ip6-loopback\n' "$HOST" > "$R/etc/hosts"
	: > "$R/etc/resolv.conf"	# NetworkManager writes it
	printf 'PARTLABEL=boot\t/boot\text2\tdefaults,nofail\t0 2\n' > "$R/etc/fstab"	# nofail: a bad /boot must not stop the network
	# "uninitialized", not empty: only that makes the first boot a first boot (ConditionFirstBoot),
	# which sshd-keygen needs to make the host keys. An empty file boots without host keys.
	echo uninitialized > "$R/etc/machine-id"
	rm -f "$R/var/lib/dbus/machine-id"
	echo 'LANG=C.UTF-8' > "$R/etc/default/locale"

	# user, SSH key only, passwordless sudo; its audio stack runs without a login (linger)
	local groups g
	groups=sudo; for g in audio bluetooth netdev dialout; do in_root getent group $g >/dev/null && groups+=,$g; done
	in_root useradd -m -u 1000 -U -G "$groups" -s /bin/bash "$USERNAME"
	in_root usermod -p '*' "$USERNAME"
	in_root usermod -p '*' root	# root autologs in on the serial consoles only
	printf '%s ALL=(ALL:ALL) NOPASSWD: ALL\n' "$USERNAME" > "$R/etc/sudoers.d/$USERNAME"; chmod 440 "$R/etc/sudoers.d/$USERNAME"
	in_root visudo -cq
	install -d -m 700 -o 1000 -g 1000 "$R/home/$USERNAME/.ssh"
	mkdir -p "$R/var/lib/systemd/linger"; touch "$R/var/lib/systemd/linger/$USERNAME"

	# units as the packages set them up, plus ours
	in_root systemctl enable $UNITS
	in_root systemctl disable apt-daily.timer apt-daily-upgrade.timer
	# grow / to its partition at boot: images are flashed at their used size. A no-op once it fits.
	# The unit has no [Install] section, so it is linked by hand.
	mkdir -p "$R/etc/systemd/system/local-fs.target.wants"
	ln -sf /usr/lib/systemd/system/systemd-growfs-root.service "$R/etc/systemd/system/local-fs.target.wants/"
	freeze_presets
	rm -f "$R"/etc/ssh/ssh_host_*		# per stick, made by sshd-keygen on first boot

	in_root systemd-hwdb update --usr
	in_root apt-get clean
	rm -rf "$R"/var/lib/apt/lists/* "$R"/tmp/* "$R"/var/tmp/* "$R"/var/log/apt/* "$R"/var/log/*.log
}

# On the first boot (machine-id "uninitialized") systemd applies presets, and Debian's policy is "enable *":
# that would turn on systemd-networkd, ssh.socket, the rsync daemon and TPM units. Write a preset
# that lists what is enabled now and disables the rest, so the first boot changes nothing.
freeze_presets() {
	local P=$R/etc/systemd/system-preset/00-dongle.preset l u
	mkdir -p "${P%/*}"
	{
		echo "# generated by rootfs-debian.sh: the image's units as built, nothing else"
		find "$R/etc/systemd/system" -mindepth 2 -maxdepth 2 -path '*.wants/*' -type l -printf '%f\n' |
			sort -u | while read -r u; do
				case $u in
				*@?*.*) l=${u%%@*}; echo "enable $l@.${u##*.} $(echo "${u#*@}" | sed 's/\.[^.]*$//')" ;;
				*) echo "enable $u" ;;
				esac
			done
		echo "disable *"
	} > "$P"
}

verify() {
	local f u bad=0
	mount_api; trap umount_api EXIT
	for f in usr/sbin/msm-firmware-loader.sh usr/sbin/usb-gadget usr/sbin/agetty usr/sbin/sshd usr/bin/clear \
		usr/bin/pipewire usr/bin/wireplumber usr/bin/bluetoothctl usr/sbin/NetworkManager usr/bin/btop usr/bin/qrtr-ns \
		usr/lib/firmware/regulatory.db usr/lib/aarch64-linux-gnu/spa-0.2/bluez5/libspa-bluez5.so \
		usr/lib/sysctl.d/50-default.conf usr/share/dbus-1/system-services/org.freedesktop.RealtimeKit1.service etc/systemd/system/user@0.service.d/no-root-manager.conf; do
		in_root test -e "/$f" || { echo "missing: /$f"; bad=1; }	# in the chroot: links are absolute
	done
	for u in $UNITS; do in_root systemctl -q is-enabled "$u" || { echo "not enabled: $u"; bad=1; }; done
	[ -L "$R/etc/systemd/system/local-fs.target.wants/systemd-growfs-root.service" ] && in_root test -x /usr/lib/systemd/systemd-growfs ||
		{ echo "growfs not set up"; bad=1; }
	for u in $NOT_ENABLED; do ! in_root systemctl -q is-enabled "$u" 2>/dev/null || { echo "enabled: $u"; bad=1; }; done
	# what the first boot does: with the frozen preset it must not change anything
	f=$(in_root systemctl preset-all 2>&1 | grep -E "^(Created symlink|Removed)" | head) || true
	[ -z "$f" ] || { echo "first boot would change units: $f"; bad=1; }
	for f in lm-sensors modemmanager rmtfs; do ! in_root dpkg -s "$f" >/dev/null 2>&1 || { echo "installed: $f"; bad=1; }; done
	f=$(find "$R/etc" "$R/usr" -xdev \( -type f -o -type d \) -perm /022 ! -path "$R/usr/share/*" -printf '%M %P\n' | head)
	[ -z "$f" ] || { echo "group/world-writable: $f"; bad=1; }
	[ "$(stat -c %a "$R/etc/NetworkManager/system-connections/usb-ssh.nmconnection")" = 600 ] || { echo "nmconnection mode"; bad=1; }
	[ -s "$R/usr/lib/udev/hwdb.bin" ] || { echo "no hwdb.bin"; bad=1; }
	in_root id "$USERNAME" | grep -q 'uid=1000' && [ -f "$R/var/lib/systemd/linger/$USERNAME" ] || { echo "user"; bad=1; }
	[ "$(cat "$R/etc/hostname")" = "$HOST" ] || { echo "hostname"; bad=1; }
	[ -z "$(ls "$R"/etc/ssh/ssh_host_* 2>/dev/null)" ] || { echo "host keys in image"; bad=1; }
	# no password in the image: set at the first login (etc/profile.d/dongle-set-password.sh)
	[ "$(in_root getent shadow "$USERNAME" | cut -d: -f2)" = "*" ] && [ -f "$R/etc/profile.d/dongle-set-password.sh" ] ||
		{ echo "user password not locked, or no first-login prompt"; bad=1; }
	[ "$(cat "$R/etc/machine-id")" = uninitialized ] || { echo "machine-id is not 'uninitialized'"; bad=1; }
	[ ! -s "$R/etc/resolv.conf" ] || { echo "build host resolv.conf in image"; bad=1; }
	f=$(grep -rlE 'BEGIN ([A-Z]+ )?PRIVATE KEY' "$R/etc" "$R/root" "$R/home" 2>/dev/null | head) || true	# none found: grep fails
	[ -z "$f" ] || { echo "private keys: $f"; bad=1; }
	sh -n "$R/usr/sbin/usb-gadget"; sh -n "$R/usr/sbin/msm-firmware-loader.sh"
	in_root /bin/bash -c 'pipewire --version | sed -n 2p; wireplumber --version | sed -n 2p; NetworkManager --version; btop --version; uname -m' || bad=1
	[ $bad = 0 ] || die "verification failed"
	echo "rootfs OK: $(in_root dpkg-query -W | wc -l) packages, $(du -sxm "$R" | cut -f1) MB"
}

package() {
	umount_api
	mountpoint -q "$R/proc" && die "API filesystems still mounted"
	mkdir -p "$DIST"
	in_root dpkg-query -W -f '${Package} ${Version} ${Installed-Size}\n' | sort > "$DIST/$NAME.packages"
	in_root systemctl list-unit-files --state=enabled --no-legend --no-pager | awk '{print $1}' > "$DIST/$NAME.units"
	du -sxm "$R"/usr "$R"/var "$R"/etc | sed "s#$R##" > "$DIST/$NAME.sizes"
	tar -C "$R" --numeric-owner --xattrs --xattrs-include='*' --acls -cf - . | pigz -1 > "$DIST/$NAME.tar.gz"
	(cd "$DIST" && sha256sum -- * > SHA256SUMS && cat SHA256SUMS && ls -l)
}

case ${1:-} in build|verify|package) "$1" ;; *) die "usage: $0 build|verify|package" ;; esac

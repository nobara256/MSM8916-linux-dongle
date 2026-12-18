#!/bin/bash
# Builds a minimal Fedora rootfs for the MSM8916 dongle. Runs as root in a Fedora aarch64 container.
#   scripts/rootfs-fedora.sh build | verify | package
# Leaves out everything specific to one stick: Wi-Fi passwords, SSH keys, firmware blobs, fstab.
set -euo pipefail
TOP=$(cd "$(dirname "$0")/.." && pwd)
OUT=${OUT:-$TOP/out}
R=$OUT/rootfs
DIST=$OUT/dist
RELEASE=${RELEASE:-45}
PKGREV=${PKGREV:-0}
HOSTNAME_=${HOSTNAME_:-openstick-fedora}
NAME=rootfs-fedora-$RELEASE-msm8916-$PKGREV
die() { echo "ERROR: $*" >&2; exit 1; }
[ "$(uname -m)" = aarch64 ] || die "run this on aarch64 (scriptlets run natively)"
[[ $RELEASE =~ ^[0-9]+$ && $PKGREV =~ ^[0-9]+$ ]] || die "bad RELEASE or PKGREV"
[[ $HOSTNAME_ =~ ^[a-z0-9-]{1,63}$ ]] || die "bad hostname"
in_root() { chroot "$R" "$@"; }
# package scripts expect /proc, /sys and /dev
mount_api() {
	mkdir -p "$R"/proc "$R"/sys "$R"/dev
	mountpoint -q "$R/proc" || mount -t proc proc "$R/proc"
	mountpoint -q "$R/sys" || { mount --rbind /sys "$R/sys"; mount --make-rslave "$R/sys"; }
	mountpoint -q "$R/dev" || { mount --rbind /dev "$R/dev"; mount --make-rslave "$R/dev"; }
}
umount_api() { local m; for m in dev sys proc; do ! mountpoint -q "$R/$m" || umount -R "$R/$m"; done; }

build() {
	[ ! -e "$R" ] || die "$R exists"
	mkdir -p "$R"
	mount_api; trap umount_api EXIT
	mapfile -t PKGS < <(sed -e 's/#.*//' -e '/^[[:space:]]*$/d' "$TOP/rootfs/fedora/packages.txt")
	dnf5 -y --installroot="$R" --use-host-config --releasever="$RELEASE" \
		--setopt=install_weak_deps=False --setopt=tsflags=nodocs \
		install "${PKGS[@]}"

	# device files shared by every distro, then fix owners and modes
	# through tar, so directory links in the image (such as /usr/sbin -> bin on Fedora) are kept
	# and existing directories keep the modes their packages gave them; no group/world write from the checkout
	tar -C "$TOP/rootfs/common" --owner=0 --group=0 --mode='go-w' -cf - . |
		tar -C "$R" --keep-directory-symlink --no-overwrite-dir -xf -
	rm -f "$R/usr/lib/firmware/msm-firmware-loader/.keep"
	chmod 600 "$R/etc/NetworkManager/system-connections/"*.nmconnection

	echo "$HOSTNAME_" > "$R/etc/hostname"
	# no /boot: a trial system must never mount the host's boot partition (an unclean
	# shutdown with it mounted once left Debian stuck in emergency mode)
	printf '# / comes from the install step. /boot is deliberately not mounted.\n' > "$R/etc/fstab"
	: > "$R/etc/machine-id"		# generated on first boot
	ln -sf ../usr/share/zoneinfo/UTC "$R/etc/localtime"
	echo 'LANG=C.UTF-8' > "$R/etc/locale.conf"
	[ ! -e "$R/etc/selinux/config" ] || sed -i 's/^SELINUX=.*/SELINUX=disabled/' "$R/etc/selinux/config"

	# user "user" (uid 1000), SSH key only; its audio stack runs without a login (linger)
	in_root useradd -m -u 1000 -U -G wheel -s /bin/bash user
	in_root usermod -p '*' user
	in_root usermod -p '!' root
	printf 'user ALL=(ALL:ALL) NOPASSWD: ALL\n' > "$R/etc/sudoers.d/user"; chmod 440 "$R/etc/sudoers.d/user"
	in_root visudo -cq
	install -d -m 700 -o 1000 -g 1000 "$R/home/user/.ssh"
	mkdir -p "$R/var/lib/systemd/linger"; touch "$R/var/lib/systemd/linger/user"

	systemctl --root="$R" set-default multi-user.target
	systemctl --root="$R" enable NetworkManager sshd bluetooth chronyd msm-firmware-loader usb-gadget \
		serial-getty@ttyGS0.service
	systemctl --root="$R" disable systemd-homed.service systemd-oomd.service	# not used, Debian has neither
	systemctl --root="$R" mask dnf-makecache.timer dnf5-makecache.timer	# too heavy for 457 MB of RAM
	rm -f "$R"/etc/ssh/ssh_host_*		# per-stick, made by sshd-keygen on first boot

	in_root systemd-hwdb update
	rm -rf "$R"/var/cache/dnf/* "$R"/var/cache/libdnf5/* "$R"/var/log/dnf5.log* "$R"/tmp/* "$R"/var/tmp/*
}

verify() {
	local f u bad=0
	mount_api; trap umount_api EXIT
	for f in usr/sbin/msm-firmware-loader.sh usr/sbin/usb-gadget usr/sbin/agetty usr/sbin/sshd \
		usr/bin/pipewire usr/bin/wireplumber usr/bin/bluetoothctl usr/sbin/NetworkManager \
		usr/lib64/spa-0.2/bluez5/libspa-bluez5.so; do
		[ -e "$R/$f" ] || { echo "missing: /$f"; bad=1; }
	done
	for u in NetworkManager sshd bluetooth chronyd msm-firmware-loader usb-gadget serial-getty@ttyGS0; do
		systemctl --root="$R" -q is-enabled "$u" || { echo "not enabled: $u"; bad=1; }
	done
	[ -L "$R/usr/sbin" ] || [ -d "$R/usr/sbin" ] || { echo "/usr/sbin"; bad=1; }
	f=$(find "$R/etc" "$R/usr" -xdev \( -type f -o -type d \) -perm /022 ! -path "$R/usr/share/*" -printf '%M %P\n' | head)
	[ -z "$f" ] || { echo "group/world-writable: $f"; bad=1; }
	[ "$(stat -c %a "$R/etc/NetworkManager/system-connections/usb-ssh.nmconnection")" = 600 ] || { echo "nmconnection mode"; bad=1; }
	[ -s "$R/etc/udev/hwdb.bin" ] || { echo "no hwdb.bin"; bad=1; }
	[ "$(systemctl --root="$R" get-default)" = multi-user.target ] || { echo "default target"; bad=1; }
	[ -f "$R/var/lib/systemd/linger/user" ] && in_root id user | grep -q 'uid=1000' || { echo "user"; bad=1; }
	[ -z "$(ls "$R"/etc/ssh/ssh_host_* 2>/dev/null)" ] || { echo "host keys in image"; bad=1; }
	[ ! -s "$R/etc/machine-id" ] || { echo "machine-id set"; bad=1; }
	sh -n "$R/usr/sbin/usb-gadget"; sh -n "$R/usr/sbin/msm-firmware-loader.sh"
	in_root /usr/bin/bash -c 'pipewire --version | head -2; wireplumber --version | head -1; NetworkManager --version; uname -m' || bad=1
	[ $bad = 0 ] || die "verification failed"
	echo "rootfs OK: $(in_root rpm -qa | wc -l) packages, $(du -sxm "$R" | cut -f1) MB"
}

package() {
	umount_api
	mountpoint -q "$R/proc" && die "API filesystems still mounted"
	mkdir -p "$DIST"
	in_root rpm -qa --qf '%{name} %{version}-%{release} %{size}\n' | sort > "$DIST/$NAME.packages"
	du -sxm "$R"/usr "$R"/var "$R"/etc | sed "s#$R##" > "$DIST/$NAME.sizes"
	tar -C "$R" --numeric-owner --xattrs --xattrs-include='*' --acls -cf - . | pigz -1 > "$DIST/$NAME.tar.gz"
	(cd "$DIST" && sha256sum -- * > SHA256SUMS && cat SHA256SUMS && ls -l)
}

case ${1:-} in build|verify|package) "$1" ;; *) die "usage: $0 build|verify|package" ;; esac

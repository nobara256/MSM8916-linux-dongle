#!/usr/bin/env python3
"""Copy this stick's own files into a tar, for make_image.py. Runs on the computer, uses SSH.

    scripts/collect_stick_files.py [-H SSH_HOST] OUT.tar

It takes:
  - firmware files that no Debian package owns
  - the NetworkManager connections (Wi-Fi), except usb-ssh, which every image has
  - the modules of every installed kernel
  - /home/debian
  - from /boot: extlinux.conf (for its kernel command line), and the fallback kernel with its config

The tar holds the Wi-Fi password and SSH keys: only you can read it (mode 600). Never publish it.
"""
import argparse
import os
import shlex
import tarfile
from collections import Counter
from pathlib import Path

from common import die, main_guard, run

# This part runs on the stick, as root. It is shell because the stick has no Python.
# It writes a list of paths, then sends a tar of them to standard output, which SSH passes on to us.
REMOTE_SCRIPT = r"""
set -eu
cd /
list=$(mktemp)
trap 'rm -f "$list"' EXIT

{
	# Firmware no package owns. Not the loader's own mounts, and not links that Debian's
	# "alternatives" system manages. dpkg may know a file as /lib/... or as /usr/lib/...
	find usr/lib/firmware -xdev \( -type f -o -type l \) \
		! -path 'usr/lib/firmware/msm-firmware-loader/*' ! -lname '/etc/alternatives/*' |
	while read -r file; do
		dpkg -S "/$file" >/dev/null 2>&1 || dpkg -S "/${file#usr/}" >/dev/null 2>&1 || echo "$file"
	done

	find etc/NetworkManager/system-connections -type f ! -name usb-ssh.nmconnection
	find usr/lib/modules -mindepth 1 -maxdepth 1 -type d
	echo home/debian

	echo boot/extlinux/extlinux.conf
	echo boot/extlinux/extlinux.conf.fallback
	# the files named in the "linux" and "fdt" lines of the fallback config
	awk '$1 == "linux" || $1 == "fdt" { sub("^/", "", $2); print "boot/" $2 }' boot/extlinux/extlinux.conf.fallback
} > "$list"

tar --numeric-owner --xattrs --xattrs-include='*' --acls -cf - -T "$list"
"""


def collect(host, target):
    if target.exists():
        die(f"{target} exists")
    # Write to a temporary name first, so a broken connection never leaves a half tar that looks complete
    partial = target.with_name(target.name + ".partial")
    os.umask(0o077)  # files we create are readable only by us
    try:
        with open(partial, "wb") as file:
            # ssh passes one line of text to a shell on the stick; shlex.quote keeps our script one argument
            run("ssh", "-o", "BatchMode=yes", host, "sudo -n sh -c " + shlex.quote(REMOTE_SCRIPT), stdout=file)
        with tarfile.open(partial) as tar:
            names = tar.getnames()
        partial.rename(target)
    finally:
        partial.unlink(missing_ok=True)

    print(f"{target}: {len(names)} entries")
    groups = Counter("/".join(name.split("/")[:3]) for name in names)
    for group, count in sorted(groups.items()):
        print(f"{count:>7}  {group}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("-H", "--host", default="debian-dongle", help="SSH host name of the stick (default: %(default)s)")
    parser.add_argument("output", type=Path, metavar="OUT.tar")
    arguments = parser.parse_args()
    main_guard(collect, arguments.host, arguments.output)

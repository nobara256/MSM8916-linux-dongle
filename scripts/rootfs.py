#!/usr/bin/env python3
"""Build a minimal Debian root filesystem for the MSM8916 dongle. Each step is one command:

    scripts/rootfs.py build     install Debian in out/rootfs and set it up
    scripts/rootfs.py verify    check the result; lists every problem it finds
    scripts/rootfs.py package   put it in out/dist/rootfs-debian-<release>-msm8916-<rev>.tar.gz

Runs as root in a Debian arm64 container (see the MSM8916-rootfs workflow), because the packages'
install scripts are arm64 programs that run inside the new system.

Leaves out everything specific to one stick: Wi-Fi passwords, SSH keys, host keys, firmware blobs
and kernel modules. scripts/make_image.py adds those.
"""
import os
import platform
import re
import subprocess
from contextlib import contextmanager
from pathlib import Path

from common import (TOP, delete, die, output, run, run_step, setting, succeeds, write_checksums)

# --- settings ------------------------------------------------------------------------------------
RELEASE = setting("RELEASE", "trixie", r"[a-z]+")
PKGREV = setting("PKGREV", "0", r"[0-9]+")  # number at the end of the tarball's name
HOST = setting("HOST", "dongle", r"[a-z0-9-]{1,63}")
USERNAME = setting("USERNAME", "debian", r"[a-z][a-z0-9-]{0,31}")
MIRROR = "http://deb.debian.org"
COMPONENTS = "main contrib non-free-firmware"

OUT = Path(setting("OUT", str(TOP / "out")))
ROOT = OUT / "rootfs"  # the new system's / directory
DIST = OUT / "dist"    # the results, uploaded by the workflow
NAME = f"rootfs-debian-{RELEASE}-msm8916-{PKGREV}"

# What systemd starts on the stick
ENABLED_UNITS = [
    "NetworkManager.service", "ssh.service", "sshd-keygen.service", "bluetooth.service",
    "systemd-timesyncd.service", "msm-firmware-loader.service", "usb-gadget.service",
    "serial-getty@ttyGS0.service",  # login on the USB serial port
]
# apt would download its package lists every day: too heavy for 457 MB of RAM
APT_TIMERS = ["apt-daily.timer", "apt-daily-upgrade.timer"]
# What must stay off: systemd-networkd would compete with NetworkManager, ssh.socket with ssh.service
DISABLED_UNITS = APT_TIMERS + [
    "systemd-networkd.service", "systemd-networkd-wait-online.service", "ssh.socket",
]

# Files that `verify` looks for: one per thing that has to work
REQUIRED_FILES = [
    "/usr/sbin/msm-firmware-loader.sh",
    "/usr/sbin/usb-gadget",
    "/usr/sbin/agetty",
    "/usr/sbin/sshd",
    "/usr/sbin/NetworkManager",
    "/usr/bin/clear",
    "/usr/bin/pipewire",
    "/usr/bin/wireplumber",
    "/usr/bin/bluetoothctl",
    "/usr/bin/btop",
    "/usr/bin/qrtr-ns",
    "/usr/lib/firmware/regulatory.db",
    "/usr/lib/aarch64-linux-gnu/spa-0.2/bluez5/libspa-bluez5.so",  # Bluetooth audio
    "/usr/lib/sysctl.d/50-default.conf",  # lets normal users run ping
    "/usr/share/dbus-1/system-services/org.freedesktop.RealtimeKit1.service",  # rtkit
    "/etc/systemd/system/user@0.service.d/no-root-manager.conf",
    "/etc/profile.d/dongle-set-password.sh",
]
UNWANTED_PACKAGES = ["lm-sensors", "modemmanager", "rmtfs"]
GROWFS_LINK = "etc/systemd/system/local-fs.target.wants/systemd-growfs-root.service"


# --- working inside the new system ---------------------------------------------------------------
# chroot runs a program with ROOT as its / directory, so it sees only the new system.

def in_root(*command):
    """Run a program inside the new system."""
    run("chroot", ROOT, *command)


def output_in_root(*command):
    """Run a program inside the new system and return what it printed."""
    return output("chroot", ROOT, *command)


def succeeds_in_root(*command):
    """Run a program inside the new system and return True if it worked."""
    return succeeds("chroot", ROOT, *command)


def unmount_kernel_filesystems():
    for name in ["dev", "sys", "proc"]:
        if os.path.ismount(ROOT / name):
            run("umount", "-R", ROOT / name)


@contextmanager
def kernel_filesystems():
    """Inside `with kernel_filesystems():` the new system has /proc, /sys and /dev.

    Package scripts and tools such as systemctl expect them. They are unmounted at the end, also
    after an error.
    """
    try:
        for name in ["proc", "sys", "dev"]:
            (ROOT / name).mkdir(exist_ok=True)
            if os.path.ismount(ROOT / name):
                continue
            if name == "proc":
                run("mount", "-t", "proc", "proc", ROOT / name)
            else:
                run("mount", "--rbind", f"/{name}", ROOT / name)
                # rslave: unmounting it here must not unmount the build machine's own
                run("mount", "--make-rslave", ROOT / name)
        yield
    finally:
        unmount_kernel_filesystems()


def write(path, text):
    """Write a text file in the new system; `path` is relative to its / directory."""
    target = ROOT / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)


# --- build ---------------------------------------------------------------------------------------

def build():
    if ROOT.exists():
        die(f"{ROOT} exists")
    OUT.mkdir(parents=True, exist_ok=True)
    install_debian()
    with kernel_filesystems():
        copy_device_files()
        write_system_config()
        create_user()
        set_up_units()
        clean_up()


def read_package_list():
    """Return the names in debian/packages-list, without comments and empty lines."""
    lines = (TOP / "debian/packages-list").read_text().splitlines()
    names = [line.split("#")[0].strip() for line in lines]
    return [name for name in names if name]


def install_debian():
    """Install the packages into ROOT with mmdebstrap."""
    # The apt and dpkg options are stored in the image, so they also apply to packages installed
    # later: no recommended packages, no man pages, docs (except licenses) or translations
    run("mmdebstrap", "--mode=root", "--variant=minbase", "--format=directory",
        '--aptopt=APT::Install-Recommends "false"',
        '--aptopt=APT::Install-Suggests "false"',
        "--dpkgopt=path-exclude=/usr/share/man/*",
        "--dpkgopt=path-exclude=/usr/share/info/*",
        "--dpkgopt=path-exclude=/usr/share/doc/*",
        "--dpkgopt=path-include=/usr/share/doc/*/copyright",
        "--dpkgopt=path-exclude=/usr/share/locale/*",
        "--dpkgopt=path-include=/usr/share/locale/locale.alias",
        "--include=" + ",".join(read_package_list()),
        RELEASE, ROOT,
        f"deb {MIRROR}/debian {RELEASE} {COMPONENTS}",
        f"deb {MIRROR}/debian {RELEASE}-updates {COMPONENTS}",
        f"deb {MIRROR}/debian-security {RELEASE}-security {COMPONENTS}")


def copy_device_files():
    """Copy debian/rootfs/ into the image: owned by root, not writable for group and others."""
    # tar, not a plain copy: it keeps links to directories (/lib -> usr/lib) and leaves the modes
    # of directories that already exist alone
    archive = OUT / "common.tar"
    run("tar", "-C", TOP / "debian/rootfs", "--owner=0", "--group=0", "--mode=go-w", "-cf", archive, ".")
    run("tar", "-C", ROOT, "--keep-directory-symlink", "--no-overwrite-dir", "-xf", archive)
    archive.unlink()
    delete(ROOT / "usr/lib/firmware/msm-firmware-loader/.keep")  # only there because git skips empty directories
    for connection in (ROOT / "etc/NetworkManager/system-connections").glob("*.nmconnection"):
        connection.chmod(0o600)  # NetworkManager ignores connections that others can read


def write_system_config():
    write("etc/hostname", f"{HOST}\n")
    write("etc/hosts",
          "127.0.0.1\tlocalhost\n"
          f"127.0.1.1\t{HOST}\n"
          "::1\t\tlocalhost ip6-localhost ip6-loopback\n")
    write("etc/resolv.conf", "")  # NetworkManager fills it in
    # nofail: a damaged /boot must not stop the boot before the network is up
    write("etc/fstab", "PARTLABEL=boot\t/boot\text2\tdefaults,nofail\t0 2\n")
    write("etc/default/locale", "LANG=C.UTF-8\n")
    # "uninitialized", not empty: only then systemd treats the first boot as one
    # (ConditionFirstBoot), and sshd-keygen needs that to make the SSH host keys
    write("etc/machine-id", "uninitialized\n")
    delete(ROOT / "var/lib/dbus/machine-id")


def create_user():
    """Create the user: no password yet, passwordless sudo, and its audio services run without a login."""
    groups = ["sudo"]
    for group in ["audio", "bluetooth", "netdev", "dialout"]:
        if succeeds_in_root("getent", "group", group):
            groups.append(group)
    in_root("useradd", "-m", "-u", "1000", "-U", "-G", ",".join(groups), "-s", "/bin/bash", USERNAME)

    # "*" matches no password. The user sets one at the first login (dongle-set-password.sh);
    # root is logged in automatically, and only on the serial consoles
    in_root("usermod", "-p", "*", USERNAME)
    in_root("usermod", "-p", "*", "root")

    sudoers = f"etc/sudoers.d/{USERNAME}"
    write(sudoers, f"{USERNAME} ALL=(ALL:ALL) NOPASSWD: ALL\n")
    (ROOT / sudoers).chmod(0o440)
    in_root("visudo", "-cq")  # a syntax error would break sudo

    ssh = ROOT / f"home/{USERNAME}/.ssh"  # for authorized_keys; sshd wants it private
    ssh.mkdir()
    ssh.chmod(0o700)
    os.chown(ssh, 1000, 1000)
    write(f"var/lib/systemd/linger/{USERNAME}", "")  # start the user's services at boot


def set_up_units():
    """Choose what systemd starts at boot."""
    in_root("systemctl", "enable", *ENABLED_UNITS)
    in_root("systemctl", "disable", *APT_TIMERS)
    # Grow / to its partition at boot: images are flashed at their used size. Does nothing once it
    # fits. This unit has no [Install] section, so "systemctl enable" cannot do it: link it by hand.
    link = ROOT / GROWFS_LINK
    link.parent.mkdir(parents=True, exist_ok=True)
    link.unlink(missing_ok=True)
    link.symlink_to("/usr/lib/systemd/system/systemd-growfs-root.service")
    freeze_presets()


def preset_line(unit):
    """Return the preset line that enables a unit. Templates name their instance separately:

    ssh.service                 -> enable ssh.service
    serial-getty@ttyGS0.service -> enable serial-getty@.service ttyGS0
    """
    match = re.fullmatch(r"([^@]+)@(.+)\.([^.]+)", unit)
    if not match:
        return f"enable {unit}"
    template, instance, kind = match.groups()
    return f"enable {template}@.{kind} {instance}"


def freeze_presets():
    """Make the first boot keep the units as they are now.

    On the first boot systemd turns units on and off according to preset files, and Debian's say
    "enable *": that would start systemd-networkd, ssh.socket, the rsync daemon and more. So write
    a preset that lists what is enabled now and disables the rest.
    """
    links = (ROOT / "etc/systemd/system").glob("*.wants/*")  # an enabled unit is a link in here
    units = sorted({link.name for link in links if link.is_symlink()})
    write("etc/systemd/system-preset/00-dongle.preset", "\n".join([
        "# generated by scripts/rootfs.py: the image's units as built, nothing else",
        *[preset_line(unit) for unit in units],
        "disable *",
    ]) + "\n")


def clean_up():
    in_root("systemd-hwdb", "update", "--usr")  # build udev's hardware database now, not on the stick
    in_root("apt-get", "clean")
    for pattern in ["var/lib/apt/lists/*", "tmp/*", "var/tmp/*", "var/log/apt/*", "var/log/*.log",
                    "etc/ssh/ssh_host_*"]:  # host keys: every stick makes its own on the first boot
        for path in ROOT.glob(pattern):
            delete(path)


# --- verify --------------------------------------------------------------------------------------
# Each check returns a list of problems; an empty list means everything is fine. To add a check,
# write a function like these and add it to CHECKS below.

def check_files():
    # inside the new system, because absolute links there point into it
    return [f"missing: {path}" for path in REQUIRED_FILES if not succeeds_in_root("test", "-e", path)]


def check_units():
    problems = [f"not enabled: {unit}" for unit in ENABLED_UNITS
                if not succeeds_in_root("systemctl", "is-enabled", unit)]
    problems += [f"enabled: {unit}" for unit in DISABLED_UNITS
                 if succeeds_in_root("systemctl", "is-enabled", unit)]
    if not (ROOT / GROWFS_LINK).is_symlink() or not succeeds_in_root("test", "-x", "/usr/lib/systemd/systemd-growfs"):
        problems.append("growing / at boot is not set up")
    return problems


def check_first_boot():
    """Do what the first boot does with the presets: it must not change anything."""
    result = subprocess.run(["chroot", str(ROOT), "systemctl", "preset-all"],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    return [f"first boot would change units: {line}" for line in result.stdout.splitlines()
            if line.startswith(("Created symlink", "Removed"))]


def check_packages():
    return [f"installed: {name}" for name in UNWANTED_PACKAGES if succeeds_in_root("dpkg", "-s", name)]


def check_modes():
    """Only root may change system files, and only root may read the Wi-Fi and USB connections."""
    problems = []
    for top in [ROOT / "etc", ROOT / "usr"]:
        for path in [top, *top.rglob("*")]:
            if path.is_symlink() or path.is_relative_to(ROOT / "usr/share"):
                continue
            if path.stat().st_mode & 0o022:
                problems.append(f"writable for group or others: /{path.relative_to(ROOT)}")
    connection = ROOT / "etc/NetworkManager/system-connections/usb-ssh.nmconnection"
    if connection.stat().st_mode & 0o777 != 0o600:
        problems.append("usb-ssh.nmconnection must have mode 600")
    return problems


def check_user():
    problems = []
    if output_in_root("id", "-u", USERNAME) != "1000":
        problems.append(f"{USERNAME} does not have uid 1000")
    if not (ROOT / f"var/lib/systemd/linger/{USERNAME}").exists():
        problems.append(f"{USERNAME}'s services do not start at boot (linger)")
    password = output_in_root("getent", "shadow", USERNAME).split(":")[1]
    if password != "*":
        problems.append(f"{USERNAME} has a password in the image")
    return problems


def check_system_config():
    problems = []
    if (ROOT / "etc/hostname").read_text().strip() != HOST:
        problems.append("wrong hostname")
    if (ROOT / "etc/machine-id").read_text().strip() != "uninitialized":
        problems.append("machine-id is not 'uninitialized'")
    if (ROOT / "etc/resolv.conf").read_text():
        problems.append("the build machine's resolv.conf is in the image")
    hwdb = ROOT / "usr/lib/udev/hwdb.bin"
    if not hwdb.exists() or hwdb.stat().st_size == 0:
        problems.append("no hwdb.bin")
    return problems


def check_secrets():
    """The tarball is public: it must not hold any private key."""
    problems = [f"host key in the image: {path.name}" for path in (ROOT / "etc/ssh").glob("ssh_host_*")]
    for top in ["etc", "root", "home"]:
        for path in (ROOT / top).rglob("*"):
            if path.is_symlink() or not path.is_file():
                continue
            if re.search(rb"BEGIN ([A-Z]+ )?PRIVATE KEY", path.read_bytes()):
                problems.append(f"private key: /{path.relative_to(ROOT)}")
    return problems


def check_shell_scripts():
    """Our scripts for the stick must at least be valid shell (sh -n reads them without running them)."""
    scripts = ["usr/sbin/usb-gadget", "usr/sbin/msm-firmware-loader.sh", "etc/profile.d/dongle-set-password.sh"]
    return [f"syntax error: /{script}" for script in scripts if not succeeds("sh", "-n", ROOT / script)]


def check_programs_start():
    """Start a few programs, which finds missing libraries."""
    return [f"does not start: {program}" for program in ["pipewire", "wireplumber", "NetworkManager", "btop"]
            if not succeeds_in_root(program, "--version")]


CHECKS = [check_files, check_units, check_first_boot, check_packages, check_modes, check_user,
          check_system_config, check_secrets, check_shell_scripts, check_programs_start]


def verify():
    """Run all checks, then fail if any of them found a problem."""
    problems = []
    with kernel_filesystems():
        for check in CHECKS:
            found = check()
            print(f"{'FAILED' if found else 'ok':6}  {check.__name__}")
            for problem in found:
                print(f"        {problem}")
            problems += found
        if problems:
            die(f"verification failed: {len(problems)} problem(s)")
        packages = output_in_root("dpkg-query", "-W").splitlines()
    size = output("du", "-sxm", ROOT).split()[0]
    print(f"rootfs OK: {len(packages)} packages, {size} MB")


# --- package -------------------------------------------------------------------------------------

def package():
    """Write the tarball, and lists of what is in it."""
    unmount_kernel_filesystems()  # /proc, /sys and /dev must not end up in the tarball
    DIST.mkdir(parents=True, exist_ok=True)

    packages = output_in_root("dpkg-query", "-W", "-f", r"${Package} ${Version} ${Installed-Size}\n")
    (DIST / f"{NAME}.packages").write_text("\n".join(sorted(packages.splitlines())) + "\n")
    units = output_in_root("systemctl", "list-unit-files", "--state=enabled", "--no-legend", "--no-pager")
    (DIST / f"{NAME}.units").write_text("".join(line.split()[0] + "\n" for line in units.splitlines()))
    sizes = output("du", "-sxm", "usr", "var", "etc", cwd=ROOT)  # in MB
    (DIST / f"{NAME}.sizes").write_text(sizes + "\n")

    # xattrs hold file capabilities, such as ping's right to open raw sockets. pigz: parallel gzip
    run("tar", "-C", ROOT, "--numeric-owner", "--xattrs", "--xattrs-include=*", "--acls",
        "--use-compress-program=pigz -1", "-cf", DIST / f"{NAME}.tar.gz", ".")
    write_checksums(DIST)


if __name__ == "__main__":
    if platform.machine() != "aarch64" or os.geteuid() != 0:
        die("run this as root on an arm64 machine (the MSM8916-rootfs workflow does)")
    run_step({"build": build, "verify": verify, "package": package})

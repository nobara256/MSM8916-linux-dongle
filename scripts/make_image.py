#!/usr/bin/env python3
"""Build the root and boot partition images for the stick. Runs on the computer, without root.

    scripts/make_image.py -s STICK_FILES.tar -o PREFIX

It combines three archives:
  - the root filesystem and the kernel: the latest successful GitHub builds, or -r and -k
  - the stick's own files, from collect_stick_files.py: Wi-Fi password, SSH key, firmware, home,
    modules of other kernels, and the fallback kernel

and writes:
  PREFIX-rootfs.img   ext4, only as big as needed; the stick grows it to the whole partition at boot
  PREFIX-boot.img     ext2, as big as the partition: the kernel, the fallback kernel and their configs
  PREFIX.sha256       checksums
  PREFIX.txt          what went in, and the commands to flash it

The images hold the Wi-Fi password and SSH keys: only you can read them (mode 600). Never publish them.
"""
import argparse
import copy
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

from common import TOP, die, main_guard, output, run, sha256, succeeds

REPO = "nobara256/MSM8916-linux-dongle"
CACHE = TOP / "out/downloads"  # GitHub builds, downloaded once

MB = 1024 * 1024
BLOCK = 4096  # block size of both filesystems, in bytes
# Partition sizes of the HMUF02, in bytes
ROOT_PARTITION = 3730799104
BOOT_PARTITION = 67108864

# The bootloader (lk1st) reads the boot partition itself and knows only old ext2 features, so the
# image has exactly the features and the layout of the stick's original boot partition.
BOOT_FEATURES = "ext_attr resize_inode dir_index filetype sparse_super large_file"
BOOT_INODES = 16384

REQUIRED_PROGRAMS = ["unshare", "tar", "du", "mke2fs", "e2fsck", "resize2fs", "dumpe2fs", "debugfs"]


# --- getting the builds from GitHub --------------------------------------------------------------

def latest_build(workflow, pattern):
    """Download the newest successful run of a workflow, unless we have it, and return its tarball."""
    if not shutil.which("gh"):
        die("the GitHub command line tool (gh) is missing: install it, or pass -k and -r")
    runs = json.loads(output("gh", "-R", REPO, "run", "list", "--workflow", f"{workflow}.yml",
                             "--status", "success", "--limit", "1", "--json", "databaseId,number"))
    if not runs:
        die(f"no successful run of {workflow}")
    folder = CACHE / f"{workflow}-{runs[0]['number']}"
    if not folder.exists():
        print(f"downloading {folder.name}")
        partial = folder.with_name(folder.name + ".partial")  # renamed when complete
        shutil.rmtree(partial, ignore_errors=True)
        run("gh", "-R", REPO, "run", "download", runs[0]["databaseId"], "-D", partial)
        partial.rename(folder)

    tarballs = list(folder.glob(f"*/{pattern}"))
    if len(tarballs) != 1:
        die(f"expected one {pattern} in {folder}, found {len(tarballs)}")
    for line in (tarballs[0].parent / "SHA256SUMS").read_text().splitlines():
        checksum, name = line.split(maxsplit=1)
        if sha256(tarballs[0].parent / name) != checksum:
            die(f"wrong checksum: {name} in {folder}")
    return tarballs[0]


# --- step 1: sort the files of the three archives into root.tar and boot.tar ---------------------
# We copy from archive to archive instead of unpacking, because a normal user cannot create files
# that belong to root. In an archive, the owner is only a number.

def clean_name(name):
    """Return a name from an archive without "./" in front and "/" at the end."""
    return name.removeprefix("./").rstrip("/")


class TarWriter:
    """Writes a tar archive and remembers which names are in it."""

    def __init__(self, path):
        self.tar = tarfile.open(path, "w", format=tarfile.PAX_FORMAT)  # PAX keeps file capabilities
        self.names = set()

    def add(self, entry, source, name, owned_by_root=False):
        """Copy one entry from the archive `source`, under a new name."""
        entry = copy.copy(entry)
        entry.name = "./" + name
        if entry.islnk():  # a hard link: it names another file in the archive
            entry.linkname = "./" + clean_name(entry.linkname)
        if owned_by_root:
            entry.uid = entry.gid = 0
            entry.uname = entry.gname = "root"
            entry.mode &= ~0o022  # not writable for group and others
        self.add_parents(name, entry.mtime)
        self.tar.addfile(entry, source.extractfile(entry) if entry.isreg() else None)
        self.names.add(name)

    def add_text(self, name, text, mtime):
        """Add a new text file that belongs to root."""
        data = text.encode()
        entry = tarfile.TarInfo("./" + name)
        entry.size = len(data)
        entry.mode = 0o644
        entry.mtime = mtime
        self.add_parents(name, mtime)
        self.tar.addfile(entry, io.BytesIO(data))
        self.names.add(name)

    def add_parents(self, name, mtime):
        """Add the directories above `name` that are not in the archive yet, the top one first."""
        parents = [str(parent) for parent in Path(name).parents][:-1]  # the last one is "."
        for parent in reversed(parents):
            if parent not in self.names:
                entry = tarfile.TarInfo("./" + parent)
                entry.type = tarfile.DIRTYPE
                entry.mode = 0o755
                entry.mtime = mtime
                self.tar.addfile(entry)
                self.names.add(parent)


def add_rootfs(rootfs, stick, root):
    """Copy the root filesystem. Where the stick has its own version of a home file, that one wins."""
    with tarfile.open(stick) as tar:
        stick_home = {clean_name(entry.name) for entry in tar if not entry.isdir()}
        stick_home = {name for name in stick_home if name.startswith("home/debian/")}
    with tarfile.open(rootfs) as tar:
        for entry in tar:
            name = clean_name(entry.name)
            if entry.ischr() or entry.isblk() or entry.isfifo():
                continue  # device files: the kernel makes /dev at boot
            if name not in stick_home:
                root.add(entry, tar, name)


def add_kernel(kernel, board, root, boot):
    """Copy the kernel's modules to the root image, and its boot/ files to the boot image.

    Returns the kernel's version and the names of the kernel and device tree on the boot partition.
    """
    version = None
    with tarfile.open(kernel) as tar:
        for entry in tar:
            name = clean_name(entry.name)
            if name.startswith("boot/") and entry.isreg():
                boot.add(entry, tar, name.removeprefix("boot/"), owned_by_root=True)
            elif name.startswith("usr/lib/modules/"):
                version = name.split("/")[3]
                if name not in root.names:
                    root.add(entry, tar, name, owned_by_root=True)
                elif not entry.isdir():
                    die(f"kernel file already in the rootfs: {name}")
    if not version:
        die("no usr/lib/modules/<version> in the kernel tarball")
    vmlinuz, dtb = f"vmlinuz-{version}", f"dtbs/qcom/{board}-{version}.dtb"
    for name in [vmlinuz, dtb]:
        if name not in boot.names:
            die(f"the kernel tarball has no boot/{name}")
    return version, vmlinuz, dtb


def add_stick_files(stick, kernel_version, root, boot):
    """Copy the stick's own files. Returns its kernel command line."""
    command_line = None
    our_modules = f"usr/lib/modules/{kernel_version}"
    with tarfile.open(stick) as tar:
        for entry in tar:
            name = clean_name(entry.name)
            if name == "boot/extlinux/extlinux.conf":
                # We write a new one, and only need the kernel command line from the old one
                for line in tar.extractfile(entry).read().decode().splitlines():
                    keyword, _, value = line.strip().partition(" ")
                    if keyword == "append":
                        command_line = value.strip()
            elif name.startswith("boot/"):
                if not entry.isreg():
                    continue
                name = name.removeprefix("boot/")
                if name in boot.names:
                    die(f"the stick's boot file clashes with the kernel's: {name}")
                boot.add(entry, tar, name, owned_by_root=True)
            elif name == our_modules or name.startswith(our_modules + "/"):
                continue  # the kernel tarball has these
            elif name not in root.names:
                root.add(entry, tar, name)
            elif not entry.isdir():  # directories that exist keep the owner and mode they have
                die(f"the stick's file is already in the image: {name}")
    if not command_line or not re.search(r"(^| )root=", command_line):
        die("no 'append ... root=...' line in the stick's extlinux.conf")
    return command_line


def combine(arguments, work):
    """Create work/root.tar and work/boot.tar. Returns the kernel version."""
    root = TarWriter(work / "root.tar")
    boot = TarWriter(work / "boot.tar")
    add_rootfs(arguments.rootfs, arguments.stick, root)
    version, vmlinuz, dtb = add_kernel(arguments.kernel, arguments.board, root, boot)
    command_line = add_stick_files(arguments.stick, version, root, boot)

    # The bootloader reads extlinux.conf. The second copy keeps a name that says which kernel it is for.
    config = f"linux /{vmlinuz}\nfdt /{dtb}\nappend {command_line}\n"
    mtime = int(arguments.kernel.stat().st_mtime)
    boot.add_text("extlinux/extlinux.conf", config, mtime)
    boot.add_text(f"extlinux/extlinux.conf.{version}", config, mtime)
    if "extlinux/extlinux.conf.fallback" not in boot.names:
        print("WARNING: no fallback kernel in the stick's files")
    root.tar.close()
    boot.tar.close()
    print(f"kernel version: {version}; {len(root.names)} root files, {len(boot.names)} boot files")
    return version


# --- step 2: unpack them and make the filesystems ------------------------------------------------

def as_fake_root(*command):
    """Return the command, changed to run in a "user namespace".

    In there we look like root: files can belong to any user, and mke2fs sees the right owners. On
    the computer itself they belong to spare user ids that /etc/subuid reserves for us.
    """
    return ["unshare", "--map-auto", "--map-root-user", "--setuid", "0", "--setgid", "0", *command]


def unpack(work, name):
    """Unpack work/<name>.tar into work/<name>/. Returns the space it takes, in bytes."""
    directory = work / name
    run(*as_fake_root("mkdir", directory))
    run(*as_fake_root("tar", "-C", directory, "--numeric-owner", "--same-owner", "--acls",
                      "-xpf", work / f"{name}.tar"))
    (work / f"{name}.tar").unlink()
    return int(output(*as_fake_root("du", "-sxk", directory)).split()[0]) * 1024


def make_boot_image(work):
    image = work / "boot.img"
    unpack(work, "boot")
    image.touch()
    os.truncate(image, BOOT_PARTITION)
    run(*as_fake_root("mke2fs", "-q", "-F", "-t", "ext2", "-b", BLOCK, "-I", "256", "-N", BOOT_INODES, "-m", "5",
                      "-O", "none," + BOOT_FEATURES.replace(" ", ","), "-d", work / "boot", image))
    remove_selinux_labels(work, image)
    return image


def make_root_image(work, headroom):
    """Make the root image as small as possible, plus `headroom` bytes of free space."""
    image = work / "root.img"
    used = unpack(work, "root")
    # Start roomy: how much space ext4 needs for itself is not known yet
    image.touch()
    os.truncate(image, (used * 13 // 10 // MB + 128) * MB)
    run(*as_fake_root("mke2fs", "-q", "-F", "-t", "ext4", "-b", BLOCK, "-I", "256",
                      "-O", "metadata_csum,64bit,^orphan_file,^metadata_csum_seed", "-d", work / "root", image))

    # Shrink it to the minimum, add the headroom, and cut the file to that size.
    # resize2fs wants a filesystem that e2fsck has just checked; exit code 1 means "fixed something".
    check = subprocess.run(["e2fsck", "-fy", str(image)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if check.returncode > 1:
        die(f"e2fsck could not repair the new root image (exit code {check.returncode})")
    run("resize2fs", "-M", image, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    blocks = int(filesystem_info(image)["Block count"]) + headroom // BLOCK
    run("resize2fs", image, blocks, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    os.truncate(image, blocks * BLOCK)
    if blocks * BLOCK > ROOT_PARTITION:
        die(f"the root image ({blocks * BLOCK // MB} MB) is larger than the partition")
    remove_selinux_labels(work, image)
    return image


# --- step 3: look into the images and fix the labels ---------------------------------------------
# debugfs reads and changes files inside an image without mounting it, which would need root.

def debugfs(image, command):
    """Run one debugfs command and return what it prints."""
    return output("debugfs", "-R", command, image, stderr=subprocess.DEVNULL)


def exists_in(image, path):
    return debugfs(image, f"stat {path}").startswith("Inode:")


def filesystem_info(image):
    """Return what dumpe2fs says about a filesystem, such as {"Block count": "16384", ...}."""
    lines = output("dumpe2fs", "-h", image, stderr=subprocess.DEVNULL).splitlines()
    return {key.strip(): value.strip() for key, _, value in (line.partition(":") for line in lines)}


def all_inodes(image):
    """Return the number (inode) of every file and directory in an image."""
    inodes = {"2"}  # the top directory is always number 2
    to_visit = ["/"]
    while to_visit:
        directory = to_visit.pop()
        # one line per file: /inode/mode/uid/gid/name/size/
        for line in debugfs(image, f'ls -p "{directory}"').splitlines():
            parts = line.split("/")
            if len(parts) < 8 or parts[5] in (".", "..", ""):
                continue
            inode, mode, name = parts[1], int(parts[2], 8), parts[5]
            inodes.add(inode)
            if mode & 0o170000 == 0o040000:  # a directory
                to_visit.append(f"{directory.rstrip('/')}/{name}")
    return inodes


def remove_selinux_labels(work, image):
    """Remove the SELinux labels that mke2fs copied from the unpacked files on this computer."""
    # by number instead of by name, because a name that is a link would change the link's target
    commands = work / "debugfs-commands"
    commands.write_text("".join(f"ea_rm <{inode}> security.selinux\n" for inode in sorted(all_inodes(image), key=int)))
    run("debugfs", "-w", "-f", commands, image, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def check_images(root_image, boot_image, kernel_version):
    """Return a list of problems; an empty list means both images are fine."""
    problems = []
    for image in [root_image, boot_image]:
        if not succeeds("e2fsck", "-fn", image):
            problems.append(f"e2fsck finds errors in {image.name}")
        if "selinux" in debugfs(image, "ea_list /"):
            problems.append(f"SELinux labels left in {image.name}")

    for path in [f"/usr/lib/modules/{kernel_version}/modules.dep", "/home/debian/.ssh/authorized_keys",
                 "/usr/sbin/msm-firmware-loader.sh",
                 "/etc/systemd/system/local-fs.target.wants/systemd-growfs-root.service"]:
        if not exists_in(root_image, path):
            problems.append(f"missing in the root image: {path}")
    if not re.search(r"Mode: +04755", debugfs(root_image, "stat /usr/bin/sudo")):
        problems.append("sudo has lost its setuid bit")

    for line in debugfs(boot_image, "cat /extlinux/extlinux.conf").splitlines():
        keyword, _, path = line.partition(" ")
        if keyword in ("linux", "fdt") and not exists_in(boot_image, path):
            problems.append(f"missing in the boot image: {path}")
    if filesystem_info(boot_image)["Filesystem features"] != BOOT_FEATURES:
        problems.append("the boot image has features the bootloader may not know")
    if boot_image.stat().st_size != BOOT_PARTITION:
        problems.append("the boot image is not as big as the partition")
    return problems


# --- all together --------------------------------------------------------------------------------

def make_images(arguments):
    prefix = arguments.output.resolve()
    root_target = prefix.with_name(prefix.name + "-rootfs.img")
    boot_target = prefix.with_name(prefix.name + "-boot.img")
    sums_target = prefix.with_name(prefix.name + ".sha256")
    info_target = prefix.with_name(prefix.name + ".txt")
    for path in [root_target, boot_target, sums_target, info_target]:
        if path.exists():
            die(f"{path} exists")
    for program in REQUIRED_PROGRAMS:
        if not shutil.which(program):
            die(f"missing program: {program}")

    arguments.kernel = (arguments.kernel or latest_build("MSM8916-linux", "linux-*.tar.gz")).resolve()
    arguments.rootfs = (arguments.rootfs or latest_build("MSM8916-rootfs", "rootfs-*.tar.gz")).resolve()
    arguments.stick = arguments.stick.resolve()
    sources = (f"kernel: {arguments.kernel}\n"
               f"rootfs: {arguments.rootfs}\n"
               f"stick:  {arguments.stick}\n")
    print(sources, end="")

    os.umask(0o077)  # files we create are readable only by us
    work = Path(tempfile.mkdtemp(prefix=".make-image-", dir=prefix.parent))
    try:
        version = combine(arguments, work)
        boot_image = make_boot_image(work)
        root_image = make_root_image(work, arguments.headroom * MB)
        problems = check_images(root_image, boot_image, version)
        if problems:
            die("the images are not right:\n  " + "\n  ".join(problems))
        config = debugfs(boot_image, "cat /extlinux/extlinux.conf")
        boot_image.rename(boot_target)
        root_image.rename(root_target)
    finally:
        # the unpacked files belong to the spare user ids, so only the fake root can delete them
        run(*as_fake_root("rm", "-rf", work))

    sums = "".join(f"{sha256(path)}  {path.name}\n" for path in [root_target, boot_target])
    sums_target.write_text(sums)
    info = (f"{root_target.name}: {root_target.stat().st_size // MB} MB, grows to the partition's "
            f"{ROOT_PARTITION // MB} MB at boot\n"
            f"{boot_target.name}: {BOOT_PARTITION // MB} MB, boots {version}\n\n"
            f"{sources}\n"
            f"extlinux.conf:\n{config}\n\n"
            f"to flash, with the stick in EDL mode:\n"
            f"  edl w boot {boot_target.name}\n  edl w rootfs {root_target.name}\n  edl reset\n\n"
            f"{sums}")
    info_target.write_text(info)
    print(f"\n{info}", end="")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("-s", "--stick", type=Path, required=True, metavar="TAR", help="from collect_stick_files.py")
    parser.add_argument("-o", "--output", type=Path, required=True, metavar="PREFIX", help="start of the output names")
    parser.add_argument("-k", "--kernel", type=Path, metavar="TAR.GZ", help="default: the latest GitHub build")
    parser.add_argument("-r", "--rootfs", type=Path, metavar="TAR.GZ", help="default: the latest GitHub build")
    parser.add_argument("-b", "--board", default="msm8916-hmuf02-v5", help="device tree name (default: %(default)s)")
    parser.add_argument("-m", "--headroom", type=int, default=64, metavar="MB",
                        help="free space in the root image (default: %(default)s)")
    main_guard(make_images, parser.parse_args())

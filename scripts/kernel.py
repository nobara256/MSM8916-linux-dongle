#!/usr/bin/env python3
"""Build the MSM8916 kernel. Each step is one command, in this order:

    scripts/kernel.py fetch       download the kernel source
    scripts/kernel.py patch       optional: bring it up to a kernel.org stable release
    scripts/kernel.py configure   create the kernel config and check it
    scripts/kernel.py dtb         build the device trees
    scripts/kernel.py compile     build the kernel and its modules
    scripts/kernel.py package     put everything in out/dist/linux-<version>-<rev>.tar.gz

Settings are environment variables, listed below. The MSM8916-linux workflow sets them.
"""
import os
import re
import shutil
from pathlib import Path

from common import (TOP, copy_file, delete, die, output, run, run_step, setting, sha256, write_checksums)

# --- settings ------------------------------------------------------------------------------------
KERNEL_REPO = setting("KERNEL_REPO", "https://github.com/msm8916-mainline/linux.git")
KERNEL_REF = setting("KERNEL_REF", "v6.12.1-msm8916", r"[A-Za-z0-9][A-Za-z0-9._/-]*")  # tag, branch or commit
STABLE = setting("STABLE", "", r"([0-9]+\.[0-9]+\.[1-9][0-9]*)?")  # such as 7.3.9; empty: no stable patch
LOCALVER = setting("LOCALVER", "-msm8916-nobara", r"-[a-z0-9][a-z0-9.-]*")  # end of the version name
PKGREV = setting("PKGREV", "1", r"[0-9]+")  # number at the end of the tarball's name
CROSS_COMPILE = setting("CROSS_COMPILE", "aarch64-linux-gnu-")  # prefix of the compiler's name

# --- directories ---------------------------------------------------------------------------------
SRC = Path(setting("SRC", str(TOP / "linux")))  # kernel source
OUT = Path(setting("OUT", str(TOP / "out")))
KBUILD = OUT / "build"  # what make produces
STAGE = OUT / "stage"   # modules as "make modules_install" puts them
DIST = OUT / "dist"     # the results, uploaded by the workflow
QCOM = "arch/arm64/boot/dts/qcom"  # Qualcomm device trees, in both SRC and KBUILD

# Device trees, all in kernel/dts/:
#   <board>.dts                       describes a board. Every one is built and shipped
#   overlays/<board>/<target>.dtso    an overlay: a small change to that board. The build merges all
#                                     of a board's overlays into its device tree, in alphabetical order
DTS = TOP / "kernel/dts"
BOARDS = sorted(path.stem for path in DTS.glob("*.dts"))

# There is no initramfs, so everything needed to mount the root filesystem from the eMMC must be
# built into the kernel (=y). A module (=m) could not be loaded yet at that point.
MUST_BE_BUILT_IN = """
    EXT4_FS MMC_BLOCK MMC_SDHCI_MSM REGULATOR_QCOM_SMD_RPM QCOM_CLK_SMD_RPM QCOM_SMD_RPM RPMSG_QCOM_SMD
    MSM_GCC_8916 PINCTRL_MSM8916 SPMI_MSM_PMIC_ARB DEVTMPFS DEVTMPFS_MOUNT SERIAL_MSM_CONSOLE
""".split()
# Wi-Fi, Bluetooth and USB: built in or as a module
MUST_BE_ENABLED = """
    WCN36XX QCOM_WCNSS_PIL QCOM_WCNSS_CTRL BT_QCOMSMD USB_CONFIGFS USB_CONFIGFS_ACM USB_CONFIGFS_NCM
    USB_CHIPIDEA_UDC USB_CHIPIDEA_MSM PHY_QCOM_USB_HS
""".split()

MAX_KERNEL_SIZE = 16 * 1024 * 1024  # the boot partition has only 64 MB


def make(*targets):
    """Run the kernel's make for arm64, with the results in KBUILD instead of the source directory."""
    environment = os.environ | {"KBUILD_BUILD_USER": "build", "KBUILD_BUILD_HOST": "msm8916-linux-dongle"}
    run("make", "-C", SRC, f"O={KBUILD}", "ARCH=arm64", f"CROSS_COMPILE={CROSS_COMPILE}",
        "LOCALVERSION=",  # empty: stops the build from adding "+" to the version
        f"-j{len(os.sched_getaffinity(0))}",
        *targets, env=environment)


def source_version():
    """Return the source's version from its Makefile, such as {"VERSION": "7", "PATCHLEVEL": "3", "SUBLEVEL": "0"}."""
    makefile = (SRC / "Makefile").read_text()
    return dict(re.findall(r"^(VERSION|PATCHLEVEL|SUBLEVEL) = ([0-9]+)$", makefile, re.MULTILINE))


def source_series():
    """Return the first two parts of the source's version, such as "7.3"."""
    version = source_version()
    return f"{version['VERSION']}.{version['PATCHLEVEL']}"


# --- steps ---------------------------------------------------------------------------------------

def fetch():
    """Download one revision of the kernel source, without history. Works for tags, branches and commits."""
    run("git", "init", "-q", SRC)
    run("git", "-C", SRC, "fetch", "-q", "--depth", "1", KERNEL_REPO, KERNEL_REF)
    run("git", "-C", SRC, "checkout", "-q", "--detach", "FETCH_HEAD")
    run("git", "-C", SRC, "log", "-1", "--format=Source: %H %s")


def patch():
    """Optional: bring an X.Y.0 source up to the kernel.org stable release STABLE (X.Y.Z)."""
    if not STABLE:
        print("No stable patch requested")
        return
    series, sublevel = STABLE.rsplit(".", 1)  # "7.3.9" -> "7.3" and "9"
    if series != source_series():
        die(f"stable {STABLE} does not match source series {source_series()}")
    if source_version()["SUBLEVEL"] != "0":
        die(f"source is not an X.Y.0 tree, cannot apply patch-{STABLE}")

    # Only patches whose checksum is in the repository are accepted
    name = f"patch-{STABLE}.xz"
    known = dict(reversed(line.split()) for line in (TOP / "kernel/stable/SHA256SUMS").read_text().splitlines() if line)
    if name not in known:
        die(f"no checksum for {name} in kernel/stable/SHA256SUMS")
    OUT.mkdir(parents=True, exist_ok=True)
    download = OUT / name
    run("curl", "-fsSL", "--retry", "3", "-o", download,
        f"https://cdn.kernel.org/pub/linux/kernel/v{STABLE.split('.')[0]}.x/{name}")
    if sha256(download) != known[name]:
        die(f"wrong checksum: {name}")

    run("xz", "-dkf", download)  # unpacks to the same name without .xz
    run("git", "-C", SRC, "apply", "--whitespace=nowarn", download.with_suffix(""))
    if source_version()["SUBLEVEL"] != sublevel:
        die("patch did not set the expected version")
    print(f"Source is now {STABLE}")


def configure():
    """Create KBUILD/.config from our config for this kernel series, and check what the stick needs."""
    series = source_series()
    base = TOP / f"kernel/config/linux-{series}.config"
    if not base.exists():
        die(f"no kernel/config/linux-{series}.config for this source; add one first")
    print(f"Using kernel/config/linux-{series}.config")
    KBUILD.mkdir(parents=True, exist_ok=True)
    DIST.mkdir(parents=True, exist_ok=True)
    config = KBUILD / ".config"
    copy_file(base, config)
    run(SRC / "scripts/config", "--file", config, "--set-str", "LOCALVERSION", LOCALVER,
        "--disable", "LOCALVERSION_AUTO")
    make("olddefconfig")  # options our config does not mention get their default

    print("== changes from our config")
    changes = output(SRC / "scripts/diffconfig", base, config)
    print(changes)
    (DIST / "config.diff").write_text(changes + "\n")

    # The file has lines such as CONFIG_EXT4_FS=y; disabled options are comments
    options = dict(line.split("=", 1) for line in config.read_text().splitlines() if line.startswith("CONFIG_"))
    for option in MUST_BE_BUILT_IN:
        if options.get(f"CONFIG_{option}") != "y":
            die(f"CONFIG_{option} must be built in")
    for option in MUST_BE_ENABLED:
        if options.get(f"CONFIG_{option}") not in ("y", "m"):
            die(f"CONFIG_{option} must be enabled")


def overlays(board):
    """Return the names of a board's overlays, such as ["battery"]."""
    return sorted(path.stem for path in (DTS / "overlays" / board).glob("*.dtso"))


def built_dtb(board):
    """Return the name of a board's finished device tree in KBUILD, without .dtb."""
    return f"{board}-merged" if overlays(board) else board


def dtb():
    """Build the device trees of our boards, with their overlays merged in."""
    if not BOARDS:
        die("no device trees in kernel/dts")
    makefile = SRC / QCOM / "Makefile"
    for board in BOARDS:
        copy_file(DTS / f"{board}.dts", SRC / QCOM / f"{board}.dts")
        if not overlays(board):
            continue
        # The kernel keeps all boards in one directory, so there the overlay's name needs the board's
        for overlay in overlays(board):
            copy_file(DTS / "overlays" / board / f"{overlay}.dtso", SRC / QCOM / f"{board}-{overlay}.dtso")
        # Tell the kernel's build how to make <board>-merged.dtb: the board, then each overlay
        parts = [f"{board}.dtb"] + [f"{board}-{overlay}.dtbo" for overlay in overlays(board)]
        rule = (f"\ndtb-$(CONFIG_ARCH_QCOM) += {built_dtb(board)}.dtb\n"
                f"{built_dtb(board)}-dtbs := {' '.join(parts)}\n")
        if rule not in makefile.read_text():  # it is there already when this step runs again
            with open(makefile, "a") as file:
                file.write(rule)
    make(*[f"qcom/{built_dtb(board)}.dtb" for board in BOARDS])
    for board in BOARDS:
        print(f"DTB {board}: {sha256(KBUILD / QCOM / f'{built_dtb(board)}.dtb')}")
        print(f"    overlays: {', '.join(overlays(board)) or 'none'}")


def compile_kernel():
    """Build the kernel and its modules, and collect the modules in STAGE without debug symbols."""
    make("Image.gz", "modules")
    delete(STAGE)
    make(f"INSTALL_MOD_PATH={STAGE}", "INSTALL_MOD_STRIP=1", "modules_install")


def package():
    """Put kernel, device trees and modules in a tarball with the same paths as on the stick."""
    kver = (KBUILD / "include/config/kernel.release").read_text().strip()  # such as 7.3.9-msm8916-nobara
    if not kver.endswith(LOCALVER):
        die(f"unexpected kernel release {kver}")
    root = OUT / "root"
    delete(root)
    DIST.mkdir(parents=True, exist_ok=True)

    # boot/: the kernel and the device trees
    vmlinuz = root / f"boot/vmlinuz-{kver}"
    copy_file(KBUILD / "arch/arm64/boot/Image.gz", vmlinuz)
    run("gzip", "-t", vmlinuz)
    if vmlinuz.stat().st_size >= MAX_KERNEL_SIZE:
        die("kernel too large for the 64 MB boot partition")
    for board in BOARDS:
        copy_file(KBUILD / QCOM / f"{built_dtb(board)}.dtb", root / f"boot/dtbs/qcom/{board}-{kver}.dtb")

    # usr/lib/modules/: depmod writes the index that says which module needs which. Wi-Fi does not
    # work without it, so check one dependency that must be there.
    run("depmod", "-b", STAGE, kver)
    needed = output("modprobe", "-d", STAGE, "-S", kver, "--show-depends", "qcom_wcnss_pil")
    if "/mdt_loader.ko" not in needed:
        die("Wi-Fi module dependencies are missing")
    # "build" and "source" are links to directories on the build machine
    shutil.copytree(STAGE / "lib/modules" / kver, root / "usr/lib/modules" / kver, symlinks=True,
                    ignore=shutil.ignore_patterns("build", "source"))
    for path in [root, *root.rglob("*")]:
        path.chmod(0o755 if path.is_dir() else 0o644)

    # Kernel and modules are already compressed, so the fastest gzip level is enough
    for old in DIST.glob("*.tar.gz"):
        old.unlink()
    run("tar", "-C", root, "--sort=name", "--owner=0", "--group=0", "--numeric-owner",
        "--use-compress-program=gzip -1n", "-cf", DIST / f"linux-{kver}-{PKGREV}.tar.gz", "boot", "usr")

    # for reference: the config, the symbol table and where the source came from
    copy_file(KBUILD / ".config", DIST / f"config-{kver}")
    if (KBUILD / "System.map").exists():
        copy_file(KBUILD / "System.map", DIST / f"System.map-{kver}")
    commit = output("git", "-C", SRC, "rev-parse", "HEAD")
    (DIST / "SOURCE").write_text(f"Source: {KERNEL_REPO}\nRef:    {KERNEL_REF} ({commit})\nStable: {STABLE or 'none'}\n")
    write_checksums(DIST)


if __name__ == "__main__":
    run_step({"fetch": fetch, "patch": patch, "configure": configure, "dtb": dtb,
              "compile": compile_kernel, "package": package})

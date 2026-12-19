"""Small helpers shared by the build scripts. Standard library only.

The scripts mostly start other programs (make, tar, mke2fs, ...). These helpers do that so that a
failing program always stops the script with a message that says which command failed.
"""
import hashlib
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

# The repository's top directory: this file is in <top>/scripts/
TOP = Path(__file__).resolve().parent.parent

# Print each line at once, so our messages and the programs' output stay in order in the CI log
sys.stdout.reconfigure(line_buffering=True)


def die(message):
    """Stop the script with an error message and exit code 1."""
    sys.exit(f"ERROR: {message}")


# --- starting programs ---------------------------------------------------------------------------
# Every argument is passed on as it is. There is no shell in between, so spaces, quotes and * in an
# argument have no special meaning.

def run(*command, **options):
    """Run a program and show its output. A failure raises CalledProcessError (see main_guard)."""
    return subprocess.run([str(part) for part in command], check=True, **options)


def output(*command, **options):
    """Run a program and return what it printed, as text without the final newline."""
    return run(*command, stdout=subprocess.PIPE, text=True, **options).stdout.rstrip("\n")


def succeeds(*command):
    """Run a program silently and return True if it worked. For yes/no questions."""
    command = [str(part) for part in command]
    return subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


def main_guard(function, *args):
    """Call function(*args); turn a failed program into a short error instead of a traceback."""
    try:
        function(*args)
    except subprocess.CalledProcessError as error:
        die(f"exit code {error.returncode} from: {' '.join(error.cmd)}")


def run_step(steps):
    """Run the step named on the command line. `steps` maps each name to its function."""
    if len(sys.argv) != 2 or sys.argv[1] not in steps:
        die(f"usage: {sys.argv[0]} {'|'.join(steps)}")
    main_guard(steps[sys.argv[1]])


# --- settings ------------------------------------------------------------------------------------

def setting(name, default, pattern=None):
    """Read a setting from the environment variable `name`.

    The workflows pass their inputs this way. An empty variable counts as not set. With a pattern
    (a regular expression), the whole value must match it.
    """
    value = os.environ.get(name) or default
    if pattern and not re.fullmatch(pattern, value):
        die(f"bad {name}: {value!r}")
    return value


# --- files ---------------------------------------------------------------------------------------

def copy_file(source, target, mode=0o644):
    """Copy a file, create the target's directory if needed, and set the mode."""
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    target.chmod(mode)


def delete(path):
    """Delete a file, a link, or a directory with everything in it. Missing is fine."""
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def sha256(path):
    """Return the SHA-256 checksum of a file."""
    with open(path, "rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def write_checksums(directory):
    """Write SHA256SUMS for all files in a directory, in the format `sha256sum -c` reads."""
    sums = directory / "SHA256SUMS"
    sums.unlink(missing_ok=True)
    files = sorted(path for path in directory.iterdir() if path.is_file())
    sums.write_text("".join(f"{sha256(path)}  {path.name}\n" for path in files))
    for path in files:
        print(f"{path.stat().st_size:>12}  {path.name}")
    print(sums.read_text(), end="")

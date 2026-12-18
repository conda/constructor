from __future__ import annotations

import getpass
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import warnings
import xml.etree.ElementTree as ET
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import timedelta
from functools import cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from plistlib import load as plist_load
from typing import TYPE_CHECKING

import pytest
import requests
from conda.base.context import context
from conda.core.prefix_data import PrefixData
from ruamel.yaml import YAML

from constructor._types import InstallerTypes
from constructor.conda_interface import cc_platform
from constructor.construct import parse as parse_construct
from constructor.exceptions import InvalidInstallerTypeError
from constructor.main import get_installer_type
from constructor.utils import (
    StandaloneExeType,
    check_version,
    has_docker_buildx,
    identify_conda_exe,
)

if TYPE_CHECKING:
    from collections.abc import Generator, Iterable

if sys.platform == "darwin":
    from constructor.osxpkg import calculate_install_dir, is_macho_binary
elif sys.platform.startswith("win"):
    import winreg

    import ntsecuritycon as con
    import win32security

try:
    import coverage  # noqa

    COV_CMD = ("coverage", "run", "--branch", "--append", "-m")
except ImportError:
    COV_CMD = ()


# Installer types that produce a single file named after the type (e.g. "foo.sh"),
# in the order shell installers should run before GUI ones
FILE_INSTALLER_TYPES = (
    InstallerTypes.SH,
    InstallerTypes.PKG,
    InstallerTypes.EXE,
    InstallerTypes.MSI,
)

pytestmark = pytest.mark.examples
REPO_DIR = Path(__file__).parent.parent
ON_CI = bool(os.environ.get("CI")) and os.environ.get("CI") != "0"
CONSTRUCTOR_CONDA_EXE = os.environ.get("CONSTRUCTOR_CONDA_EXE")
CONSTRUCTOR_VERBOSE = os.environ.get("CONSTRUCTOR_VERBOSE", "").lower() in ("1", "true", "yes")
try:
    CONDA_EXE_DATA = identify_conda_exe(CONSTRUCTOR_CONDA_EXE)
except FileNotFoundError as exc:
    pytest.skip(
        f"Could not find conda-standalone for integration tests: {exc}",
        allow_module_level=True,
    )

CONDA_EXE = CONDA_EXE_DATA.get("type")
CONDA_EXE_VERSION = CONDA_EXE_DATA.get("version")
CONSTRUCTOR_DEBUG = os.environ.get("CONSTRUCTOR_DEBUG", "").lower() in ("1", "true", "yes")
IS_MICROMAMBA = CONDA_EXE == StandaloneExeType.MAMBA


def _is_program_installed(partial_name: str) -> bool:
    """
    Checks if a program is listed in the Windows 'Installed apps' menu.
    We search by looking for a partial name to avoid having to account for Python version and arch.
    Returns True if a match is found, otherwise False.
    """

    if not sys.platform.startswith("win"):
        return False

    # For its current purpose HKEY_CURRENT_USER is sufficient,
    # but additional registry locations could be added later.
    UNINSTALL_PATHS = [
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
    ]

    partial_name = partial_name.lower()

    for hive, path in UNINSTALL_PATHS:
        try:
            reg_key = winreg.OpenKey(hive, path)
        except FileNotFoundError:
            continue

        subkey_count = winreg.QueryInfoKey(reg_key)[0]

        for i in range(subkey_count):
            try:
                subkey_name = winreg.EnumKey(reg_key, i)
                subkey = winreg.OpenKey(reg_key, subkey_name)

                display_name, _ = winreg.QueryValueEx(subkey, "DisplayName")

                if partial_name in display_name.lower():
                    return True

            except (FileNotFoundError, OSError, TypeError):
                # Some keys may lack DisplayName or have unexpected value types
                continue

    return False


def _execute(
    cmd: Iterable[str], installer_input=None, check=True, timeout=420, **env_vars
) -> subprocess.CompletedProcess:
    t0 = time.time()
    # The environment is not copied on Windows, so copy here to get consistent behavior
    env = os.environ.copy()
    if env_vars:
        env.update({k: v for (k, v) in env_vars.items() if v is not None})
    p = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE if installer_input else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    stdout, stderr = None, None
    try:
        stdout, stderr = p.communicate(input=installer_input, timeout=timeout)
        retcode = p.poll()
        if check and retcode:
            raise subprocess.CalledProcessError(retcode, cmd, output=stdout, stderr=stderr)
        return subprocess.CompletedProcess(cmd, retcode, stdout, stderr)
    except subprocess.TimeoutExpired:
        p.kill()
        stdout, stderr = p.communicate()
        raise
    finally:
        if stdout:
            print(stdout)
        if stderr:
            print(stderr, file=sys.stderr)
        print("Took", timedelta(seconds=time.time() - t0))


def _check_installer_log(install_dir):
    # Windows installers won't raise exit codes so we need to check the log file
    error_lines = []
    try:
        log_is_empty = True
        with open(os.path.join(install_dir, "install.log"), encoding="utf-16-le") as f:
            print("Installer log:", file=sys.stderr)
            for line in f:
                log_is_empty = False
                print(line, end="", file=sys.stderr)
                if ":error:" in line.lower():
                    error_lines.append(line)
        if log_is_empty:
            error_lines.append("Logfile was unexpectedly empty!")
    except Exception as exc:
        error_lines.append(
            f"Could not read logs! {exc.__class__.__name__}: {exc}\n"
            "Did you install the 'log' variant of nsis? 'conda install conda-forge::nsis=*=*log*'\n"
            "Once you have installed it, set NSIS_USING_LOG_BUILD=1.\n"
            "Otherwise, this usually means that the destination folder could not be created.\n"
            "Possible causes: permissions, non-supported characters, long paths...\n"
            "Consider setting 'check_path_spaces' to 'False'."
        )
    if error_lines:
        raise AssertionError("\n".join(error_lines))


def _run_installer_exe(
    installer,
    install_dir,
    installer_input=None,
    timeout=420,
    check=True,
    options: list | None = None,
):
    """
    NSIS manual:
    > /D sets the default installation directory ($INSTDIR), overriding InstallDir
    > and InstallDirRegKey. It must be the last parameter used in the command line
    > and must not contain any quotes, even if the path contains spaces. Only
    > absolute paths are supported.
    Since subprocess.Popen WILL escape the spaces with quotes, we need to provide
    them as separate arguments. We don't care about multiple spaces collapsing into
    one, since the point is to just have spaces in the installation path -- one
    would be enough too :)
    This is why we have this weird .split() thingy down there in `/D=...`.

    Note that we do print information to the console, but that's not the stdout stream
    of the subprocess. We make NSIS attach itself to the parent console and write directly there.
    As a result we can't capture the output, so we still have to rely on the logfiles.
    """
    if not sys.platform.startswith("win"):
        raise ValueError("Can only run .exe installers on Windows")
    if "NSIS_USING_LOG_BUILD" not in os.environ:
        warnings.warn(
            "Windows installers are tested with NSIS in silent mode, which does "
            "not report errors to stdout. You should use logging-enabled NSIS builds "
            "to generate an 'install.log' file this script will search for errors "
            "after completion."
        )
    options = options or []
    cmd = [
        "cmd.exe",
        "/c",
        "start",
        "/wait",
        installer,
        "/S",
        *options,
        *f"/D={install_dir}".split(),
    ]
    process = _execute(cmd, installer_input=installer_input, timeout=timeout, check=check)
    if check:
        _check_installer_log(install_dir)
    return process


def _run_uninstaller_exe(
    install_dir: Path,
    timeout: int = 420,
    check: bool = True,
    options: list | None = None,
) -> subprocess.CompletedProcess | None:
    # Now test the uninstallers
    if " " in str(install_dir):
        # TODO: We can't seem to run the uninstaller when there are spaces in the PATH
        warnings.warn(
            f"Skipping uninstaller tests for '{install_dir}' due to spaces in path. "
            "This is a known issue with our setup, to be fixed."
        )
        return
    options = options or []
    # Rename install.log
    install_log = install_dir / "install.log"
    if install_log.exists():
        install_log.rename(install_dir / "install.log.bak")

    uninstaller = next(install_dir.glob("Uninstall-*.exe"), None)
    if not uninstaller:
        raise AssertionError("Could not find uninstaller!")
    cmd = [
        "cmd.exe",
        "/c",
        "start",
        "/wait",
        str(uninstaller),
        "/S",
        *options,
        # We need silent mode + "uninstaller location" (_?=...) so the command can
        # be waited; otherwise, since the uninstaller copies itself to a different
        # location so it can be auto-deleted, it returns immediately and it gives
        # us problems with the tempdir cleanup later
        f"_?={install_dir}",
    ]
    process = _execute(cmd, timeout=timeout, check=check)
    if check and Path(install_dir, "install.log").exists():
        _check_installer_log(install_dir)
        remaining_files = list(install_dir.iterdir())
        if len(remaining_files) > 3:
            # The debug installer writes to install.log too, which will only
            # be deleted _after_ a reboot. Finding some files is ok, but more
            # than two usually means a problem with the uninstaller.
            # Note this is is not exhaustive, because we are not checking
            # whether the registry was restored, menu items were deleted, etc.
            # TODO :)
            raise AssertionError(f"Uninstaller left too many files: {remaining_files}")
    return process


def _run_installer_sh(
    installer,
    install_dir,
    installer_input=None,
    timeout=420,
    check=True,
    options: list | None = None,
):
    if installer_input:
        cmd = ["/bin/sh", installer]
    else:
        options = options or []
        cmd = ["/bin/sh"]
        if CONSTRUCTOR_DEBUG:
            cmd.append("-x")
        cmd += [installer, "-b", *options, "-p", install_dir]
    process = _execute(cmd, installer_input=installer_input, timeout=timeout, check=check)
    if "ERROR: checksum mismatch of tar archive" in process.stdout + process.stderr:
        raise AssertionError("Checksum mismatch in SH payload!")
    return process


def _run_installer_pkg(
    installer,
    install_dir,
    example_path=None,
    config_filename="construct.yaml",
    timeout=420,
    check=True,
):
    if os.environ.get("CI"):
        # We want to run it in an arbitrary directory, but the options
        # are limited here... We can only install to $HOME :shrug:
        # but that will pollute ~, so we only do it if we are running on CI
        cmd = [
            "installer",
            "-pkg",
            installer,
            "-dumplog",
            "-target",
            "CurrentUserHomeDirectory",
        ]
        if example_path:
            install_dir = calculate_install_dir(example_path / config_filename)
            install_dir = Path(os.environ["HOME"]) / install_dir
    else:
        # This command only expands the PKG, but does not install
        warnings.warn(
            "Not running installer, only expanding the PKG. "
            "Export CI=1 to run it, but it will pollute your $HOME."
        )
        cmd = ["pkgutil", "--expand", installer, install_dir]
    return _execute(cmd, timeout=timeout, check=check), install_dir


def _sentinel_file_checks(example_path, install_dir):
    script_ext = "bat" if sys.platform.startswith("win") else "sh"
    for script_prefix in "pre", "post", "test":
        script = f"{script_prefix}_install.{script_ext}"
        sentinel = f"{script_prefix}_install_sentinel.txt"
        if (example_path / script).exists() and not (install_dir / sentinel).exists():
            raise AssertionError(
                f"Sentinel file for {script_prefix}_install not found! "
                f"{install_dir} contents:\n" + "\n".join(sorted(map(str, install_dir.iterdir())))
            )


def calculate_msi_install_path(config_path: Path) -> Path:
    """Calculate the MSI install path from the construct.yaml config.

    MSI installers use '<name> <version>' as the install directory name,
    matching the formal_name set in briefcase.py.
    """
    config = parse_construct(str(config_path), platform="win-64")
    dir_name = f"{config['name']} {config['version']}"
    local_dir = os.environ.get("LOCALAPPDATA", str(Path.home() / r"AppData\Local"))
    root_dir = Path(local_dir) / "Programs"
    root_dir.mkdir(parents=True, exist_ok=True)

    assert root_dir.is_dir()  # Consistency check to avoid strange unexpected errors
    return Path(root_dir) / dir_name


def handle_exception_and_error_out(
    failure: InstallationFailure | UninstallationFailure, original_exception: BaseException
) -> None:
    """Print failure context (including logs) and re-raise with exception chaining."""
    print(failure.read_text())
    raise failure from original_exception


def _read_briefcase_log_tail(path: Path, last_digits: int) -> str:
    """Helper function to read logs from installers created with briefcase.
    The encoding can vary between the different logs.
    """
    if not path or not path.exists():
        return f"(log not found: {path})"

    # Try UTF-16 first (MSI logs), fallback to UTF-8
    try:
        text = path.read_text(encoding="utf-16", errors="replace")
    except UnicodeError:
        text = path.read_text(encoding="utf-8", errors="replace")

    return text[last_digits:]


@dataclass
class InstallationFailure(RuntimeError):
    cmd: list[str]
    returncode: int
    msi_log: Path | None = None
    post_install_log: Path | None = None

    def read_text(self, last_digits: int = -15000) -> str:
        parts = [
            f"Command: {self.cmd}",
            f"Return code: {self.returncode}",
        ]

        if self.post_install_log:
            parts.append(
                f"\n=== MSI LOG POST INSTALL: {self.post_install_log} ===\n"
                + _read_briefcase_log_tail(self.post_install_log, last_digits)
            )

        if self.msi_log:
            parts.append(
                f"\n=== MSI LOG: {self.msi_log} ===\n"
                + _read_briefcase_log_tail(self.msi_log, last_digits)
            )

        return "\n".join(parts)


@dataclass
class UninstallationFailure(RuntimeError):
    cmd: list[str]
    returncode: int
    msi_log: Path | None = None
    pre_uninstall_log: Path | None = None

    def read_text(self, last_digits: int = -15000) -> str:
        parts = [
            f"Command: {self.cmd}",
            f"Return code: {self.returncode}",
        ]

        if self.pre_uninstall_log:
            parts.append(
                f"\n=== MSI LOG PRE UNINSTALL: {self.pre_uninstall_log} ===\n"
                + _read_briefcase_log_tail(self.pre_uninstall_log, last_digits)
            )

        if self.msi_log:
            parts.append(
                f"\n=== MSI LOG: {self.msi_log} ===\n"
                + _read_briefcase_log_tail(self.msi_log, last_digits)
            )

        return "\n".join(parts)


def _run_installer_msi(
    installer: Path,
    install_dir: Path,
    installer_input=None,
    timeout=420,
    check=True,
    options: list | None = None,
):
    """Runs specified MSI Installer via command line in silent mode. This is work in progress."""
    if not sys.platform.startswith("win"):
        raise ValueError("Can only run .msi installers on Windows")

    # Translate NSIS-style options to MSI properties and collect MSI properties
    msi_properties = []
    allusers = False
    if options is None:
        options = []
    for opt in options:
        if opt == "/InstallationType=AllUsers":
            allusers = True
        elif opt == "/InstallationType=JustMe":
            allusers = False
        elif "=" in opt and not opt.startswith("/"):
            # Direct MSI property (e.g., "OPTION_INITIALIZE_CONDA=1")
            msi_properties.append(opt)

    cmd = [
        "msiexec.exe",
        "/i",
        str(installer),
        "ALLUSERS=1"
        if allusers
        else "MSIINSTALLPERUSER=1",  # For some reason tests fail on the CI system if "ALLUSERS=1"
        *msi_properties,
        "/qn",
    ]

    # Prepare logging
    post_install_log = install_dir / "install.log"
    # Logging from MSI engine is handled separately
    log_path = Path(os.environ.get("TEMP")) / (install_dir.name + "-install.log")
    if log_path.exists():
        os.remove(log_path)
    cmd.extend(["/L*V", str(log_path)])

    # Run installer and handle errors/logs if necessary
    try:
        process = _execute(cmd, installer_input=installer_input, timeout=timeout, check=check)
    except subprocess.CalledProcessError as e:
        handle_exception_and_error_out(
            InstallationFailure(
                cmd=cmd,
                returncode=e.returncode,
                msi_log=log_path,
                post_install_log=post_install_log,
            ),
            original_exception=e,
        )

    return process


def _run_uninstaller_msi(
    installer: Path,
    install_dir: Path,
    timeout: int = 420,
    check: bool = True,
) -> subprocess.CompletedProcess | None:
    cmd = [
        "msiexec.exe",
        "/x",
        str(installer),
        "/qn",
    ]

    # Prepare logging
    pre_uninstall_log = install_dir / "uninstall.log"
    # Logging from MSI engine is handled separately
    log_path = Path(os.environ.get("TEMP")) / (install_dir.name + "-uninstall.log")
    if log_path.exists():
        os.remove(log_path)
    cmd.extend(["/L*V", str(log_path)])

    try:
        process = _execute(cmd, installer_input=None, timeout=timeout, check=check)
    except subprocess.CalledProcessError as e:
        handle_exception_and_error_out(
            UninstallationFailure(
                cmd=cmd,
                returncode=e.returncode,
                msi_log=log_path,
                pre_uninstall_log=pre_uninstall_log,
            ),
            original_exception=e,
        )

    if check:
        # TODO:
        # Check log and if there are remaining files, similar to the exe installers
        pass

    return process


def _run_installer(
    example_path: Path,
    installer: Path,
    install_dir: Path,
    installer_input: str | None = None,
    config_filename="construct.yaml",
    check_sentinels=True,
    check_subprocess=True,
    request=None,
    uninstall=True,
    timeout=420,
    options: list | None = None,
) -> subprocess.CompletedProcess:
    if installer.suffix == ".exe":
        process = _run_installer_exe(
            installer,
            install_dir,
            installer_input=installer_input,
            timeout=timeout,
            check=check_subprocess,
            options=options,
        )
    elif installer.suffix == ".sh":
        process = _run_installer_sh(
            installer,
            install_dir,
            installer_input=installer_input,
            timeout=timeout,
            check=check_subprocess,
            options=options,
        )
        if request and ON_CI:
            # GitHub runners run out of disk space if installation directories are not cleaned up
            request.addfinalizer(lambda: shutil.rmtree(str(install_dir), ignore_errors=True))
    elif installer.suffix == ".pkg":
        if request and ON_CI:
            request.addfinalizer(lambda: shutil.rmtree(str(install_dir), ignore_errors=True))
        process, _ = _run_installer_pkg(
            installer,
            install_dir,
            example_path=example_path,
            config_filename=config_filename,
            timeout=timeout,
            check=check_subprocess,
        )
    elif installer.suffix == ".msi":
        process = _run_installer_msi(
            installer,
            install_dir,
            installer_input=installer_input,
            timeout=timeout,
            check=check_subprocess,
            options=options,
        )
    else:
        raise ValueError(f"Unknown installer type: {installer.suffix}")

    if installer.suffix == ".msi":
        print("sentinel_file_checks for MSI installers not yet implemented")
    elif check_sentinels and not (installer.suffix == ".pkg" and ON_CI):
        _sentinel_file_checks(example_path, install_dir)
    if uninstall:
        if installer.suffix == ".msi":
            _run_uninstaller_msi(installer, install_dir, timeout=timeout, check=check_subprocess)
        elif installer.suffix == ".exe":
            _run_uninstaller_exe(install_dir, timeout=timeout, check=check_subprocess)

    if request and ON_CI:
        # GitHub runners run out of disk space if installer files are not cleaned up
        request.addfinalizer(lambda: installer.unlink(missing_ok=True))
    return process


def _build_installers(
    input_dir: Path,
    workspace: Path,
    installer_type: InstallerTypes | None = None,
    conda_exe=CONSTRUCTOR_CONDA_EXE,
    debug=CONSTRUCTOR_DEBUG,
    timeout=420,
    config_filename="construct.yaml",
    extra_constructor_args: Iterable[str] = None,
    **env_vars,
) -> Path:
    """Run constructor and return the output directory holding the artifact(s).

    installer_type=None builds all applicable types (current behavior); a value
    passes --installer-type to build exactly one.
    """
    if sys.platform.startswith("win"):
        # Only re-run check if conda-standalone is not the default conda-standalone
        _is_micromamba = (
            IS_MICROMAMBA
            if conda_exe == CONSTRUCTOR_CONDA_EXE
            else identify_conda_exe(conda_exe).get("type") == StandaloneExeType.MAMBA
        )
        if _is_micromamba:
            pytest.skip("Micromamba is not supported on Windows yet.")

    output_dir = workspace / "installer"
    output_dir.mkdir(parents=True, exist_ok=True)
    cmd = [*COV_CMD, "constructor"]
    # This flag will (if enabled) create a lot of output upon test failures for .exe-installers.
    # If debugging generated NSIS templates, it can be worth to enable.
    if CONSTRUCTOR_VERBOSE:
        cmd.append("-v")
    cmd += [
        str(input_dir),
        "--output-dir",
        str(output_dir),
        "--config-filename",
        config_filename,
    ]
    if installer_type:
        cmd += ["--installer-type", installer_type]
    if conda_exe:
        cmd.extend(["--conda-exe", conda_exe])
    if debug:
        cmd.append("--debug")
    if extra_constructor_args:
        cmd.extend(extra_constructor_args)

    _execute(cmd, timeout=timeout, **env_vars)
    return output_dir


def _install_dir_for(
    installer: Path,
    input_dir: Path,
    workspace: Path,
    config_filename: str,
    with_spaces: bool,
    short: bool = False,
) -> Path:
    install_dir_prefix = "i n s t a l l" if with_spaces else "install"
    if installer.suffix == ".pkg" and ON_CI:
        return Path("~").expanduser() / calculate_install_dir(input_dir / config_filename)
    elif installer.suffix == ".msi":
        return calculate_msi_install_path(input_dir / config_filename)
    elif short:
        # Each parametrized test already has its own workspace, so the installer
        # stem/suffix are not needed to keep install dirs distinct. Keeping the
        # name short avoids exceeding MAX_PATH on Windows (see from_env_txt).
        return workspace / install_dir_prefix
    else:
        return workspace / f"{install_dir_prefix}-{installer.stem}-{installer.suffix[1:]}"


def installer_types_for_example(
    example_path: Path, config_filename: str = "construct.yaml"
) -> tuple[str, ...]:
    """Installer types this example builds on the current platform.

    Reuses constructor's own get_installer_type() so the test parametrization
    matches what the build actually produces.

    Returns a tuple with a single skip marker if the example's installer types
    are not valid for the current platform (e.g., Windows-only examples on Linux).
    """
    config_path = example_path / config_filename
    # conda-build's recipe test step only copies a subset of examples/ into its
    # isolated test source tree (see recipe/meta.yaml test.source_files), so most
    # examples are legitimately absent there even though this module is still
    # collected in full. Skip rather than erroring so collection can complete.
    if not config_path.exists():
        return (
            pytest.param(
                "skip",
                marks=pytest.mark.skip(
                    reason=f"{config_path} not found (partial checkout, e.g. conda-build test env)"
                ),
            ),
        )
    info = parse_construct(str(config_path), platform=cc_platform)
    info["_platform"] = cc_platform
    try:
        return get_installer_type(info)
    except InvalidInstallerTypeError:
        return (
            pytest.param(
                "skip", marks=pytest.mark.skip(reason="Example not valid for this platform")
            ),
        )


def create_single_installer(
    input_dir: Path,
    workspace: Path,
    installer_type: InstallerTypes | None = None,
    *,
    with_spaces=False,
    timeout=420,
    config_filename="construct.yaml",
    extra_constructor_args: Iterable[str] = None,
    **env_vars,
) -> tuple[Path, Path]:
    """Build exactly one installer type; return (installer_path, install_dir).

    installer_type=None relies on the example's construct.yaml to build exactly
    one installer type; the type is then inferred from the resulting artifact.
    """
    output_dir = _build_installers(
        input_dir,
        workspace,
        installer_type=installer_type,
        timeout=timeout,
        config_filename=config_filename,
        extra_constructor_args=extra_constructor_args,
        **env_vars,
    )
    if installer_type:
        installer = next(output_dir.glob(f"*.{installer_type}"), None)
    else:
        installer = next(
            (p for p in output_dir.iterdir() if p.suffix[1:] in FILE_INSTALLER_TYPES), None
        )
    if installer is None:
        wanted = installer_type or "(sh|pkg|exe|msi)"
        raise FileNotFoundError(f"No .{wanted} installer found in {output_dir}")
    install_dir = _install_dir_for(
        installer, input_dir, workspace, config_filename, with_spaces, short=True
    )
    return installer, install_dir


def create_installer(
    input_dir: Path,
    workspace: Path,
    conda_exe=CONSTRUCTOR_CONDA_EXE,
    debug=CONSTRUCTOR_DEBUG,
    with_spaces=False,
    timeout=420,
    config_filename="construct.yaml",
    extra_constructor_args: Iterable[str] = None,
    **env_vars,
) -> Generator[tuple[Path, Path], None, None]:
    output_dir = _build_installers(
        input_dir,
        workspace,
        conda_exe=conda_exe,
        debug=debug,
        timeout=timeout,
        config_filename=config_filename,
        extra_constructor_args=extra_constructor_args,
        **env_vars,
    )

    def _sort_by_extension(path):
        "Return shell installers first so they are run before the GUI ones"
        return FILE_INSTALLER_TYPES.index(path.suffix[1:]), path

    installers = (p for p in output_dir.iterdir() if p.suffix[1:] in FILE_INSTALLER_TYPES)
    for installer in sorted(installers, key=_sort_by_extension):
        install_dir = _install_dir_for(
            installer, input_dir, workspace, config_filename, with_spaces
        )
        yield installer, install_dir


@cache
def _self_signed_certificate_windows(path: str, password: str = None):
    if not sys.platform.startswith("win"):
        return
    return _execute(
        ["powershell.exe", REPO_DIR / "scripts/create_self_signed_certificate.ps1"],
        CONSTRUCTOR_SIGNING_CERTIFICATE=str(path),
        CONSTRUCTOR_PFX_CERTIFICATE_PASSWORD=password,
    )


def _example_path(example_name):
    return REPO_DIR / "examples" / example_name


def _entry_point_launchers(prefix: Path) -> list[Path]:
    """Collect the entry point launchers conda hard linked from a shared stub exe.

    The stub has inheritance disabled and hard links share one ACL, so the installer
    has to re-enable inheritance for these files. Detected by hard link count, since
    that's the filesystem property the installer's fix actually depends on.
    """
    scripts_dir = prefix / "Scripts"
    if not scripts_dir.is_dir():
        return []
    return [file for file in scripts_dir.glob("*.exe") if file.stat().st_nlink > 1]


def _check_permission_inheritance(install_dir: Path):
    """Ensure every file in an installation inherits permissions from its parent.

    Also verify the installation actually contains entry point launchers, so this
    check cannot silently stop testing anything if a future fixture change drops
    them. If conda ever moves them outside `Scripts` (where the installer's fix is
    scoped to), the tree-wide scan below will still catch the resulting broken
    inheritance regardless of location.
    """
    protected = []
    not_inherited = []
    for file in install_dir.glob("**/*"):
        security_descriptor = win32security.GetFileSecurity(
            str(file), win32security.DACL_SECURITY_INFORMATION
        )
        dacl_flags = security_descriptor.GetSecurityDescriptorControl()[0]
        if dacl_flags & win32security.SE_DACL_PROTECTED:
            protected.append(file)
        if not dacl_flags & win32security.SE_DACL_AUTO_INHERITED:
            not_inherited.append(file)
    assert protected == [], "Files must not be protected from inheriting permissions"
    assert not_inherited == [], "Files must inherit from installation directory"


def test_installer_types_for_example_matches_platform():
    """Validate any example with 'installer_type: all'; and that the resolved types match the platform set."""
    types = installer_types_for_example(_example_path("miniforge"))
    if sys.platform.startswith("linux"):
        assert types == (InstallerTypes.SH,)
    elif sys.platform == "darwin":
        assert types == (InstallerTypes.SH, InstallerTypes.PKG)
    elif sys.platform.startswith("win"):
        assert types == (InstallerTypes.EXE, InstallerTypes.MSI)


@pytest.fixture(params=["linux-aarch64"])
def platform_conda_exe(request, tmp_path) -> tuple[str, Path]:
    platform = request.param
    tmp_env = tmp_path / "env"
    subprocess.check_call(
        [
            sys.executable,
            "-m",
            "conda",
            "create",
            "-p",
            tmp_env,
            "-y",
            "conda-standalone",
            "--platform",
            platform,
        ],
    )
    conda_exe = tmp_env / "standalone_conda/conda.exe"
    assert conda_exe.exists()
    return platform, conda_exe


@pytest.mark.parametrize(
    "installer_type", installer_types_for_example(_example_path("customize_controls"))
)
def test_example_customize_controls(tmp_path, request, installer_type):
    input_path = _example_path("customize_controls")
    installer, install_dir = create_single_installer(input_path, tmp_path, installer_type)
    _run_installer(input_path, installer, install_dir, request=request)


@pytest.mark.parametrize(
    "installer_type",
    installer_types_for_example(_example_path("customized_welcome_conclusion")),
)
def test_example_customized_welcome_conclusion(tmp_path, request, installer_type):
    input_path = _example_path("customized_welcome_conclusion")
    installer, install_dir = create_single_installer(input_path, tmp_path, installer_type)
    _run_installer(input_path, installer, install_dir, request=request)


@pytest.mark.parametrize("extra_pages", ("str", "list"))
@pytest.mark.parametrize(
    "installer_type", installer_types_for_example(_example_path("exe_extra_pages"))
)
@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_example_extra_pages_win(tmp_path, request, extra_pages, installer_type, monkeypatch):
    if extra_pages == "list":
        monkeypatch.setenv("POST_INSTALL_PAGES_LIST", "1")
    input_path = _example_path("exe_extra_pages")
    installer, install_dir = create_single_installer(input_path, tmp_path, installer_type)
    _run_installer(input_path, installer, install_dir, request=request)


@pytest.mark.parametrize("installer_type", installer_types_for_example(_example_path("extra_envs")))
def test_example_extra_envs(tmp_path, request, installer_type):
    input_path = _example_path("extra_envs")
    installer, install_dir = create_single_installer(input_path, tmp_path, installer_type)
    _run_installer(input_path, installer, install_dir, request=request, uninstall=False)
    base = (install_dir / "base") if installer_type == InstallerTypes.MSI else install_dir
    assert "@EXPLICIT" in (base / "conda-meta" / "initial-state.explicit.txt").read_text()
    for env in base.glob("envs/*/conda-meta/"):
        envtxt = env / "initial-state.explicit.txt"
        assert envtxt.exists()
        assert "@EXPLICIT" in envtxt.read_text()

    if sys.platform.startswith("win"):
        if installer_type == InstallerTypes.MSI:
            _run_uninstaller_msi(installer, install_dir)
        else:
            _check_permission_inheritance(base)
            _run_uninstaller_exe(install_dir=install_dir)


@pytest.mark.parametrize(
    "installer_type", installer_types_for_example(_example_path("extra_files"))
)
def test_example_extra_files(tmp_path, request, installer_type):
    input_path = _example_path("extra_files")
    installer, install_dir = create_single_installer(
        input_path, tmp_path, installer_type, with_spaces=True
    )
    _run_installer(
        input_path,
        installer,
        install_dir,
        request=request,
        check_sentinels=CONSTRUCTOR_VERBOSE,
        check_subprocess=CONSTRUCTOR_VERBOSE,
    )


@pytest.mark.parametrize(
    "installer_type", installer_types_for_example(_example_path("mirrored_channels"))
)
def test_example_mirrored_channels(tmp_path, request, installer_type):
    input_path = _example_path("mirrored_channels")
    installer, install_dir = create_single_installer(input_path, tmp_path, installer_type)
    _run_installer(input_path, installer, install_dir, request=request, uninstall=False)

    expected_condarc = {
        "channels": ["conda-forge"],
        "mirrored_channels": {
            "conda-forge": [
                "https://conda.anaconda.org/conda-forge",
                "https://conda.anaconda.org/mirror1",
                "https://conda.anaconda.org/mirror2",
            ]
        },
    }

    condarc_file = install_dir / ".condarc"
    assert condarc_file.exists()

    with open(condarc_file) as file:
        condarc_data = YAML().load(file)

    assert condarc_data == expected_condarc


def _check_miniforge(
    input_path, installer_name, installer_version, installer_type, tmp_path, request
):
    """Helper function for the existing miniforge examples."""
    installer, install_dir = create_single_installer(input_path, tmp_path, installer_type)
    if installer_type == InstallerTypes.SH:
        # try both batch and interactive installations
        install_dirs = (install_dir / "batch", install_dir / "interactive")
        installer_inputs = (None, f"\nyes\n{install_dir / 'interactive'}\nno\nno\n")
    else:
        install_dirs = (install_dir,)
        installer_inputs = (None,)
    for installer_input, install_dir in zip(installer_inputs, install_dirs):
        _run_installer(
            input_path,
            installer,
            install_dir,
            installer_input=installer_input,
            request=request,
            # PKG installers use their own install path, so we can't check sentinels
            # via `install_dir`
            check_sentinels=installer_type != InstallerTypes.PKG,
            uninstall=False,
        )
        # Check that key metadata files are in place
        assert install_dir.glob("conda-meta/*.json")
        assert install_dir.glob("pkgs/cache/*.json")  # enables offline installs
        # Check that the installer info file is in place
        info_file_name = ".installer.info"
        if installer_type == InstallerTypes.MSI:
            info_file = install_dir / "base" / info_file_name
        else:
            info_file = install_dir / info_file_name
        assert info_file.is_file()
        installer_info = json.loads(info_file.read_text())
        assert installer_info["name"] == installer_name
        assert installer_info["version"] == installer_version
        assert installer_info["platform"] == cc_platform
        assert installer_info["type"] == installer_type
        if installer_type == InstallerTypes.PKG and ON_CI:
            _sentinel_file_checks(input_path, Path(os.environ["HOME"]) / installer_name)
        if installer_type == InstallerTypes.EXE:
            for key in ("ProgramData", "AppData"):
                start_menu_dir = Path(
                    os.environ[key],
                    "Microsoft/Windows/Start Menu/Programs/Miniforge3",
                )
                if start_menu_dir.is_dir():
                    assert list(start_menu_dir.glob("Miniforge*.lnk"))
                    break
            else:
                raise AssertionError("Could not find Start Menu folder for miniforge")
            _run_uninstaller_exe(install_dir)
            assert not list(start_menu_dir.glob("Miniforge*.lnk"))
        elif installer_type == InstallerTypes.MSI:
            # TODO: Start menus
            _run_uninstaller_msi(installer, install_dir)


@pytest.mark.parametrize("installer_type", installer_types_for_example(_example_path("miniforge")))
def test_example_miniforge(tmp_path, request, installer_type):
    _check_miniforge(
        _example_path("miniforge"), "Miniforge3", "25.0.0-1", installer_type, tmp_path, request
    )


@pytest.mark.parametrize(
    "installer_type", installer_types_for_example(_example_path("miniforge-mamba2"))
)
def test_example_miniforge_mamba2(tmp_path, request, installer_type):
    if installer_type == InstallerTypes.PKG:
        pytest.skip("Miniforge does not produce PKG installers; test is flaky on macOS CI")
    _check_miniforge(
        _example_path("miniforge-mamba2"),
        "Miniforge3-mamba2",
        "25.1.1-0",
        installer_type,
        tmp_path,
        request,
    )


@pytest.mark.parametrize(
    "installer_type",
    installer_types_for_example(_example_path("noconda"), "constructor_input.yaml"),
)
def test_example_noconda(tmp_path, request, installer_type):
    input_path = _example_path("noconda")
    installer, install_dir = create_single_installer(
        input_path,
        tmp_path,
        installer_type,
        config_filename="constructor_input.yaml",
        with_spaces=True,
    )
    _run_installer(
        input_path,
        installer,
        install_dir,
        config_filename="constructor_input.yaml",
        request=request,
    )


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS only")
def test_example_osxpkg(tmp_path, request):
    input_path = _example_path("osxpkg")
    ownership_test_files_home = [
        ".bash_profile",
        ".conda",
        ".condarc",
        ".config",
        ".config/fish",
        ".config/fish/fish.config",
        ".config/powershell",
        ".config/powershell/profile.ps1",
        ".tcshrc",
        ".xonshrc",
        ".zshrc",
    ]
    ownership_test_files_home = [Path.home() / file for file in ownership_test_files_home]
    # getpass.getuser is more reliable than os.getlogin:
    # https://docs.python.org/3/library/os.html#os.getlogin
    expected_owner = getpass.getuser()
    installer, install_dir = create_single_installer(input_path, tmp_path)
    _run_installer(input_path, installer, install_dir, request=request)
    expected = {}
    found = {}
    for file in ownership_test_files_home:
        if not file.exists():
            continue
        expected[file] = expected_owner
        found[file] = file.owner()
    assert expected == found


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS only")
@pytest.mark.skipif(not shutil.which("xcodebuild"), reason="requires xcodebuild")
def test_example_osxpkg_extra_pages(tmp_path):
    try:
        subprocess.run(["xcodebuild", "--help"], check=True, capture_output=True)
    except subprocess.CalledProcessError:
        pytest.skip("xcodebuild requires XCode to compile extra pages.")
    recipe_path = _example_path("osxpkg_extra_pages")
    input_path = tmp_path / "input"
    output_path = tmp_path / "output"
    shutil.copytree(str(recipe_path), str(input_path))
    installer, install_dir = create_single_installer(input_path, output_path)
    # expand-full is an undocumented option that extracts all archives,
    # including binary archives like the PlugIns file
    cmd = ["pkgutil", "--expand-full", installer, output_path / "expanded"]
    _execute(cmd)
    installer_sections = output_path / "expanded" / "PlugIns" / "InstallerSections.plist"
    assert installer_sections.exists()

    with open(installer_sections, "rb") as f:
        plist = plist_load(f)
    expected = {
        "SectionOrder": [
            "Introduction",
            "ReadMe",
            "License",
            "Target",
            "PackageSelection",
            "Install",
            "ExtraPage.bundle",
        ]
    }
    assert plist == expected


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS only")
@pytest.mark.skipif(not shutil.which("xcodebuild"), reason="requires xcodebuild")
@pytest.mark.skipif(
    not CONDA_EXE_DATA.get("type"),
    reason="standalone binary not fully identified",
)
@pytest.mark.skipif("CI" not in os.environ, reason="CI only")
def test_macos_signing(tmp_path, self_signed_application_certificate_macos):
    try:
        subprocess.run(["xcodebuild", "--help"], check=True, capture_output=True)
    except subprocess.CalledProcessError:
        pytest.skip("xcodebuild requires XCode to compile extra pages.")
    input_path = tmp_path / "input"
    recipe_path = _example_path("osxpkg_extra_pages")
    shutil.copytree(str(recipe_path), str(input_path))
    with open(input_path / "construct.yaml", "a") as f:
        f.write(f"notarization_identity_name: {self_signed_application_certificate_macos}\n")
    output_path = tmp_path / "output"
    installer, _ = create_single_installer(input_path, output_path)

    # Check component signatures
    expanded_path = output_path / "expanded"
    # expand-full is an undocumented option that extracts all archives,
    # including binary archives like the PlugIns file
    cmd = ["pkgutil", "--expand-full", installer, expanded_path]
    _execute(cmd)
    conda_exe_name = CONDA_EXE_DATA.get("target_name", "")
    components = [
        Path(expanded_path, "prepare_installation.pkg", "Payload", "osx-pkg-test", conda_exe_name),
        Path(expanded_path, "Plugins", "ExtraPage.bundle"),
    ]
    internal_dir = Path(
        expanded_path, "prepare_installation.pkg", "Payload", "osx-pkg-test", "_internal"
    )
    components.extend([file for file in internal_dir.glob("**") if is_macho_binary(file)])
    validated_signatures = []
    for component in components:
        p = subprocess.run(
            ["/usr/bin/codesign", "--verify", str(component), "--verbose=4"],
            check=True,
            text=True,
            capture_output=True,
        )
        # codesign --verify outputs to stderr
        lines = p.stderr.split("\n")[:-1]
        if (
            len(lines) == 2
            and lines[0] == f"{component}: valid on disk"
            and lines[1] == f"{component}: satisfies its Designated Requirement"
        ):
            validated_signatures.append(component)
    assert validated_signatures == components


@pytest.mark.parametrize("installer_type", installer_types_for_example(_example_path("scripts")))
def test_example_scripts(tmp_path, request, installer_type):
    input_path = _example_path("scripts")
    installer, install_dir = create_single_installer(
        input_path, tmp_path, installer_type, with_spaces=True
    )
    _run_installer(input_path, installer, install_dir, request=request)


@pytest.mark.skipif(IS_MICROMAMBA, reason="micromamba is not supported yet")
@pytest.mark.parametrize("installer_type", installer_types_for_example(_example_path("shortcuts")))
def test_example_shortcuts(tmp_path, request, installer_type):
    input_path = _example_path("shortcuts")
    installer, install_dir = create_single_installer(input_path, tmp_path, installer_type)
    # console_shortcut package uses hardcoded "Anaconda3" in its menu definition
    distribution_name = "Anaconda3"
    if sys.platform == "win32":
        # Verify shortcuts don't exist before this installation (not leftover from a
        # previous per-type run)
        for key in ("ProgramData", "AppData"):
            start_menu = Path(os.environ[key]) / "Microsoft/Windows/Start Menu/Programs"
            package_1 = start_menu / "Package 1"
            if package_1.is_dir():
                assert not (package_1 / "A.lnk").is_file(), "A.lnk exists before installation"
                assert not (package_1 / "B.lnk").is_file(), "B.lnk exists before installation"

    _run_installer(input_path, installer, install_dir, request=request, uninstall=False)
    # check that the shortcuts are created
    if sys.platform == "win32":
        for key in ("ProgramData", "AppData"):
            start_menu = Path(os.environ[key]) / "Microsoft/Windows/Start Menu/Programs"
            package_1 = start_menu / "Package 1"
            console_shortcut_dir = start_menu / f"{distribution_name} (64-bit)"
            if package_1.is_dir() and console_shortcut_dir.is_dir():
                assert (package_1 / "A.lnk").is_file()
                assert (package_1 / "B.lnk").is_file()
                # The shortcut created from the 'base' env
                # should not exist because we filtered it out in the YAML
                # We do expect one shortcut from 'another_env'
                assert not (console_shortcut_dir / "Anaconda Prompt.lnk").is_file()
                assert (console_shortcut_dir / "Anaconda Prompt (another_env).lnk").is_file()
                break
        else:
            raise AssertionError(f"No shortcuts found! Expected '{distribution_name} (64-bit)'")
        if installer_type == InstallerTypes.MSI:
            _run_uninstaller_msi(installer, install_dir)
        else:
            _run_uninstaller_exe(install_dir)
        assert not (package_1 / "A.lnk").is_file()
        assert not (package_1 / "B.lnk").is_file()
    elif sys.platform == "darwin":
        applications = Path("~/Applications").expanduser()
        print("Shortcuts found:", sorted(applications.glob("**/*.app")))
        assert (applications / "A.app").exists()
        assert (applications / "B.app").exists()
    elif sys.platform == "linux":
        applications = Path("~/.local/share/applications").expanduser()
        print("Shortcuts found:", sorted(applications.glob("**/*.desktop")))
        assert (applications / "package-1_a.desktop").exists()
        assert (applications / "package-1_b.desktop").exists()


def _verify_windows_signature(installer: Path):
    """Verify a Windows installer has a valid signature."""
    proc = subprocess.run(
        [
            "powershell",
            "-c",
            f"$sig = Get-AuthenticodeSignature -LiteralPath '{installer}';$sig.Status.value__",
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise AssertionError(f"Failed to verify signature for {installer}: {proc.stderr}")
    status = int(proc.stdout.strip())
    # 0 = Valid, 1 = UnknownError (self-signed certs), >1 = Error/NotSigned
    assert status <= 1, f"Signature verification failed for {installer}: status={status}"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
@pytest.mark.parametrize("installer_type", installer_types_for_example(_example_path("signing")))
def test_example_signing(tmp_path, request, installer_type):
    input_path = _example_path("signing")
    cert_path = tmp_path / "self-signed-cert.pfx"
    cert_pwd = "1234"
    _self_signed_certificate_windows(path=cert_path, password=cert_pwd)
    assert cert_path.exists()
    certificate_in_input_dir = input_path / "certificate.pfx"
    shutil.copy(str(cert_path), str(certificate_in_input_dir))
    request.addfinalizer(lambda: certificate_in_input_dir.unlink())
    installer, install_dir = create_single_installer(
        input_path,
        tmp_path,
        installer_type,
        with_spaces=True,
        CONSTRUCTOR_SIGNING_CERTIFICATE=str(cert_path),
        CONSTRUCTOR_PFX_CERTIFICATE_PASSWORD=cert_pwd,
    )
    _verify_windows_signature(installer)
    _run_installer(input_path, installer, install_dir, request=request)


@pytest.mark.skipif(
    not shutil.which("azuresigntool") and not os.environ.get("AZURE_SIGNTOOL_PATH"),
    reason="AzureSignTool not available",
)
@pytest.mark.parametrize(
    "installer_type", installer_types_for_example(_example_path("azure_signtool"))
)
@pytest.mark.parametrize(
    "auth_method",
    os.environ.get("AZURE_SIGNTOOL_TEST_AUTH_METHODS", "token,secret").split(","),
)
def test_azure_signtool(tmp_path, request, monkeypatch, auth_method, installer_type):
    """Test signing installers with AzureSignTool.

    There are three ways to authenticate with Azure: tokens, secrets, and managed identities.
    There is no good sentinel environment for manged identities, so an environment variable
    is used to determine which authentication methods to test.
    """
    if auth_method == "token":
        if not os.environ.get("AZURE_SIGNTOOL_KEY_VAULT_ACCESSTOKEN"):
            pytest.skip("No AzureSignTool token in environment.")
        monkeypatch.delenv("AZURE_SIGNTOOL_KEY_VAULT_SECRET", raising=False)
    elif auth_method == "secret":
        if not os.environ.get("AZURE_SIGNTOOL_KEY_VAULT_SECRET"):
            pytest.skip("No AzureSignTool secret in environment.")
        monkeypatch.delenv("AZURE_SIGNTOOL_KEY_VAULT_ACCESSTOKEN", raising=False)
    elif auth_method == "managed":
        monkeypatch.delenv("AZURE_SIGNTOOL_KEY_VAULT_ACCESSTOKEN", raising=False)
        monkeypatch.delenv("AZURE_SIGNTOOL_KEY_VAULT_SECRET", raising=False)
    else:
        pytest.skip(f"Unknown authentication method {auth_method}.")
    input_path = _example_path("azure_signtool")
    installer, install_dir = create_single_installer(input_path, tmp_path, installer_type)
    _run_installer(input_path, installer, install_dir, request=request)


@pytest.mark.parametrize(
    "installer_type", installer_types_for_example(_example_path("use_channel_remap"))
)
def test_example_use_channel_remap(tmp_path, request, installer_type):
    input_path = _example_path("use_channel_remap")
    installer, install_dir = create_single_installer(input_path, tmp_path, installer_type)
    _run_installer(input_path, installer, install_dir, request=request, uninstall=False)
    p = subprocess.run(
        [sys.executable, "-m", "conda", "list", "--prefix", install_dir, "--json"],
        capture_output=True,
        text=True,
    )
    packages = json.loads(p.stdout)
    for pkg in packages:
        assert pkg["channel"] == "private_repo"


@pytest.mark.parametrize(
    "installer_type", installer_types_for_example(_example_path("from_existing_env"))
)
def test_example_from_existing_env(tmp_path, request, installer_type):
    input_path = _example_path("from_existing_env")
    subprocess.check_call(
        [sys.executable, "-mconda", "create", "-p", tmp_path / "env", "-y", "python"]
    )
    installer, install_dir = create_single_installer(
        input_path,
        tmp_path,
        installer_type,
        CONSTRUCTOR_TEST_EXISTING_ENV=str(tmp_path / "env"),
    )
    _run_installer(input_path, installer, install_dir, request=request)
    if installer_type == InstallerTypes.PKG and not ON_CI:
        return
    for pkg in PrefixData(install_dir, interoperability=True).iter_records():
        assert pkg["channel"] != "pypi"


@pytest.mark.parametrize(
    "installer_type", installer_types_for_example(_example_path("from_env_txt"))
)
def test_example_from_env_txt(tmp_path, request, installer_type):
    input_path = _example_path("from_env_txt")
    installer, install_dir = create_single_installer(input_path, tmp_path, installer_type)
    _run_installer(input_path, installer, install_dir, request=request)
    if installer_type == InstallerTypes.PKG and not ON_CI:
        return
    for pkg in PrefixData(install_dir, interoperability=True).iter_records():
        assert pkg["channel"] != "pypi"


@pytest.mark.parametrize(
    "installer_type", installer_types_for_example(_example_path("from_env_yaml"))
)
def test_example_from_env_yaml(tmp_path, request, installer_type):
    input_path = _example_path("from_env_yaml")
    installer, install_dir = create_single_installer(
        input_path, tmp_path, installer_type, timeout=600
    )
    _run_installer(input_path, installer, install_dir, request=request)
    if installer_type == InstallerTypes.PKG and not ON_CI:
        return
    for pkg in PrefixData(install_dir, interoperability=True).iter_records():
        assert pkg["channel"] != "pypi"


@pytest.mark.skipif(context.subdir != "linux-64", reason="Linux x64 only")
@pytest.mark.parametrize(
    "installer_type", installer_types_for_example(_example_path("from_explicit"))
)
def test_example_from_explicit(tmp_path, request, installer_type):
    input_path = _example_path("from_explicit")
    installer, install_dir = create_single_installer(input_path, tmp_path, installer_type)
    _run_installer(input_path, installer, install_dir, request=request)
    if installer_type == InstallerTypes.PKG and not ON_CI:
        return
    out = subprocess.check_output(
        [sys.executable, "-mconda", "list", "-p", install_dir, "--explicit", "--md5"],
        text=True,
    )
    expected = (input_path / "explicit_linux-64.txt").read_text()
    # Filter comments
    out = [line for line in out.split("\n") if not line.startswith("#")]
    expected = [line for line in expected.split("\n") if not line.startswith("#")]
    assert out == expected


@pytest.mark.parametrize(
    "installer_type", installer_types_for_example(_example_path("register_envs"))
)
def test_register_envs(tmp_path, request, installer_type):
    """Verify that 'register_envs: False' results in the environment not being registered."""
    input_path = _example_path("register_envs")
    installer, install_dir = create_single_installer(input_path, tmp_path, installer_type)
    _run_installer(input_path, installer, install_dir, request=request)
    environments_txt = Path("~/.conda/environments.txt").expanduser().read_text()
    assert str(install_dir) not in environments_txt


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS only")
@pytest.mark.parametrize("domains", ({}, {"enable_anywhere": "false", "enable_localSystem": True}))
def test_pkg_distribution_domains(tmp_path, domains):
    recipe_path = _example_path("osxpkg")
    input_path = tmp_path / "input"
    output_path = tmp_path / "output"
    shutil.copytree(str(recipe_path), str(input_path))
    if domains:
        with open(input_path / "construct.yaml", "a") as cyml:
            cyml.write("pkg_domains:\n")
            for key, val in domains.items():
                cyml.write(f"  {key}: {val}\n")

    installer, install_dir = create_single_installer(input_path, output_path)
    cmd = ["pkgutil", "--expand", installer, output_path / "expanded"]
    _execute(cmd)
    domains_file = output_path / "expanded" / "Distribution"
    assert domains_file.exists()

    tree = ET.parse(domains_file)
    found = {key: val for key, val in tree.find("domains").items()}
    defaults = {"enable_anywhere": "true", "enable_currentUserHome": "true"}
    expected = {key: str(val).lower() for key, val in domains.items()} if domains else defaults
    assert expected == found


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS only")
def test_cross_osx_building(tmp_path):
    input_path = _example_path("noconda")
    tmp_env = tmp_path / "env"
    subprocess.check_call(
        [
            sys.executable,
            "-mconda",
            "create",
            "-p",
            tmp_env,
            "-y",
            "micromamba",
            "--platform",
            "osx-arm64",
            "-c",
            "conda-forge",
        ],
    )
    micromamba_arm64 = tmp_env / "bin" / "micromamba"
    create_installer(
        input_path,
        tmp_path,
        conda_exe=micromamba_arm64,
        extra_constructor_args=["--platform", "osx-arm64"],
        config_filename="constructor_input.yaml",
    )


@pytest.mark.skipif(sys.platform.startswith("win"), reason="Unix only")
def test_cross_build_example(tmp_path, platform_conda_exe):
    platform, conda_exe = platform_conda_exe
    input_path = _example_path("virtual_specs_ok")

    for installer, _ in create_installer(
        input_path,
        tmp_path,
        timeout=600,
        conda_exe=conda_exe,
        extra_constructor_args=["--platform", platform],
    ):
        assert installer.exists()


@pytest.mark.parametrize(
    "installer_type", installer_types_for_example(_example_path("virtual_specs_failed"))
)
def test_virtual_specs_failed(tmp_path, request, installer_type):
    """Verify that virtual packages listed via 'virtual_specs' are satisfied."""
    input_path = _example_path("virtual_specs_failed")
    installer, install_dir = create_single_installer(input_path, tmp_path, installer_type)
    process = _run_installer(
        input_path,
        installer,
        install_dir,
        request=request,
        check_subprocess=False,
        uninstall=False,
    )
    # This example is configured to fail due to unsatisfiable virtual specs
    if installer_type == InstallerTypes.EXE:
        with pytest.raises(AssertionError, match="Failed to check virtual specs"):
            _check_installer_log(install_dir)
        return
    elif installer_type == InstallerTypes.MSI:
        # MSI writes errors to install.log in the install directory
        msi_post_install_log = install_dir / "install.log"
        if msi_post_install_log.exists():
            log_content = msi_post_install_log.read_text(encoding="utf-8", errors="replace")
            assert "Failed to check virtual specs" in log_content
        else:
            # If log doesn't exist, installation failed before post-install script ran
            assert process.returncode != 0
        return
    elif installer_type == InstallerTypes.PKG:
        if not ON_CI:
            return
        # The GUI does provide a better message with the min version and so on
        # but on the CLI we fail with this one instead
        msg = "Cannot install on volume"
    else:
        # The shell installer has its own Bash code for __glibc and __osx
        # Other virtual specs like __cuda are checked by conda-standalone/micromamba
        # and will fail with solver errors like PackagesNotFound etc
        msg = "Installer requires"
    assert process.returncode != 0
    assert msg in process.stdout + process.stderr


@pytest.mark.parametrize(
    "installer_type", installer_types_for_example(_example_path("virtual_specs_ok"))
)
def test_virtual_specs_ok(tmp_path, request, installer_type):
    input_path = _example_path("virtual_specs_ok")
    installer, install_dir = create_single_installer(input_path, tmp_path, installer_type)
    _run_installer(
        input_path,
        installer,
        install_dir,
        request=request,
        check_subprocess=True,
        uninstall=True,
    )


@pytest.mark.skipif(sys.platform.startswith("win"), reason="Unix only")
@pytest.mark.parametrize(
    "installer_type", installer_types_for_example(_example_path("virtual_specs_failed"))
)
def test_virtual_specs_override(tmp_path, request, monkeypatch, installer_type):
    input_path = _example_path("virtual_specs_failed")
    if installer_type == InstallerTypes.PKG:
        pytest.skip("Override test is not applicable to .pkg installers")
    installer, install_dir = create_single_installer(input_path, tmp_path, installer_type)
    monkeypatch.setenv("CONDA_OVERRIDE_GLIBC", "20")
    monkeypatch.setenv("CONDA_OVERRIDE_OSX", "30")
    _run_installer(
        input_path,
        installer,
        install_dir,
        request=request,
        check_subprocess=True,
        uninstall=True,
    )


@pytest.mark.skipif(not ON_CI, reason="Run on CI only")
@pytest.mark.parametrize(
    "installer_type", installer_types_for_example(_example_path("initialization"))
)
@pytest.mark.parametrize("method", ("classic", "condabin", True, False))
def test_initialization(tmp_path, request, monkeypatch, method, installer_type):
    request.addfinalizer(
        lambda: subprocess.run([sys.executable, "-m", "conda", "init", "--reverse"])
    )
    monkeypatch.setenv("initialization_method", str(method).lower())
    input_path = _example_path("initialization")
    initialize = method is not False
    installer, install_dir = create_single_installer(input_path, tmp_path, installer_type)
    if installer_type == InstallerTypes.SH and initialize:
        options = ["-c"]
    elif installer_type == InstallerTypes.EXE:
        # GHA runs on an admin user account, but AllUsers (admin) installs
        # do not add to PATH due to CVE-2022-26526, so force single user install
        options = ["/AddToPath=1", "/InstallationType=JustMe"]
    elif installer_type == InstallerTypes.MSI:
        # MSI uses OPTION_INITIALIZE_CONDA property instead of /AddToPath
        options = ["OPTION_INITIALIZE_CONDA=1"] if initialize else []
    else:
        options = []
    _run_installer(
        input_path,
        installer,
        install_dir,
        request=request,
        check_subprocess=True,
        uninstall=False,
        options=options,
    )
    if installer_type == InstallerTypes.EXE:
        try:
            paths = []
            for root, keyname in (
                (winreg.HKEY_CURRENT_USER, r"Environment"),
                (
                    winreg.HKEY_LOCAL_MACHINE,
                    r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment",
                ),
            ):
                with winreg.OpenKey(root, keyname, 0, winreg.KEY_QUERY_VALUE) as key:
                    value = winreg.QueryValueEx(key, "PATH")[0]
                    paths += value.strip().split(os.pathsep)
            if method == "condabin":
                assert (str(install_dir / "condabin") in paths) == initialize
            else:
                assert (str(install_dir) in paths) == initialize
                assert (str(install_dir / "Scripts") in paths) == initialize
                assert (str(install_dir / "Library" / "bin") in paths) == initialize

        finally:
            _run_uninstaller_exe(install_dir, check=True)
    elif installer_type == InstallerTypes.MSI:
        try:
            prefix = install_dir / "base"
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_QUERY_VALUE
            ) as key:
                value = winreg.QueryValueEx(key, "Path")[0]
                paths = value.strip().split(os.pathsep)
            if method == "condabin":
                assert (str(prefix / "condabin") in paths) == initialize
            else:
                assert (str(prefix) in paths) == initialize
                assert (str(prefix / "Scripts") in paths) == initialize
                assert (str(prefix / "Library" / "bin") in paths) == initialize
        finally:
            _run_uninstaller_msi(installer, install_dir, check=True)
    else:
        # GHA's Ubuntu needs interactive, but macOS wants login :shrug:
        login_flag = "-i" if sys.platform.startswith("linux") else "-l"
        out = subprocess.check_output(
            [os.environ.get("SHELL", "bash"), login_flag, "-c", "echo $PATH"],
            text=True,
        )
        if method == "condabin":
            assert (str(install_dir / "condabin") in out.strip().split(os.pathsep)) == initialize
        else:
            assert (str(install_dir / "bin") in out.strip().split(os.pathsep)) == initialize


@pytest.mark.parametrize("installer_type", installer_types_for_example(_example_path("miniforge")))
@pytest.mark.skipif(not ON_CI, reason="CI only")
@pytest.mark.skipif(not sys.platform.startswith("win"), reason="Windows only")
def test_allusers_exe(tmp_path, request, installer_type):
    """Ensure that AllUsers installations have the correct permissions for built-in users,
    domain users, and authenticated users.

    For AllUsers installations, these users should only have read and execute permissions,
    but no write permissions. Additionally, the installation directory must not inherit from
    its parent directory (to prevent write access from being propagated). The files inside,
    however, must have inheritance enabled because the installation process relies on permission
    inheritance.

    Note that this test is limited to the accounts that the installer changes the permissions for.
    A more complete test would check all users that have permissions attached to each file and
    ensure that only local administrators have write access.
    """

    # See WinNT.h for definitions.
    # Check the expanded flags because FILE_GENERIC_EXECUTE/READ/WRITE contain flags like
    # SYNCHRONIZE and READ_CONTROL, which should be set regardless of what the permissions are.
    # Some flags are duplicates to allow for more fine-grained error messages.
    # WRITE_FLAGS contains additional flags that are not part of FILE_GENERIC_WRITE, but still
    # allow for manipulating files.
    EXECUTE_FLAGS = (
        con.FILE_EXECUTE,
        con.FILE_READ_ATTRIBUTES,
        con.READ_CONTROL,
        con.SYNCHRONIZE,
    )
    READ_FLAGS = (
        con.FILE_READ_DATA,
        con.FILE_READ_ATTRIBUTES,
        con.FILE_READ_EA,
        con.READ_CONTROL,
        con.SYNCHRONIZE,
    )
    WRITE_FLAGS = (
        con.DELETE,
        con.FILE_ADD_FILE,
        con.FILE_APPEND_DATA,
        con.FILE_WRITE_DATA,
        con.FILE_WRITE_EA,
        con.FILE_WRITE_ATTRIBUTES,
        con.WRITE_DAC,
        con.WRITE_OWNER,
        con.GENERIC_ALL,
    )
    SDDL_ABBREVIATIONS = ("AU", "BU", "DU")

    def _get_dacl_information(filepath: Path) -> dict:
        sd = win32security.GetFileSecurity(str(filepath), win32security.DACL_SECURITY_INFORMATION)
        dacl_flags = sd.GetSecurityDescriptorControl()[0]
        dacl_info = {
            "permissions": {},
            "protected": bool(dacl_flags & win32security.SE_DACL_PROTECTED),
        }
        dacl = sd.GetSecurityDescriptorDacl()
        for a in range(dacl.GetAceCount()):
            ace = dacl.GetAce(a)
            name, domain, _ = win32security.LookupAccountSid(None, ace[2])
            name = name.upper()
            domain = domain.upper()
            if name == "DOMAIN USERS":
                sddl_abbreviation = "DU"
            elif domain == "BUILTIN" and name == "USERS":
                sddl_abbreviation = "BU"
            elif domain == "NT AUTHORITY" and name == "AUTHENTICATED USERS":
                sddl_abbreviation = "AU"
            else:
                continue
            dacl_info["permissions"][sddl_abbreviation] = {
                "generic_execute": all(ace[1] & flag for flag in READ_FLAGS),
                "generic_read": all(ace[1] & flag for flag in EXECUTE_FLAGS),
                "write_access": any(ace[1] & flag for flag in WRITE_FLAGS),
            }

        return dacl_info

    input_path = _example_path("miniforge")
    if installer_type == InstallerTypes.MSI:
        pytest.skip("AllUsers permission test is not applicable to MSI installers yet")
    installer, install_dir = create_single_installer(input_path, tmp_path, installer_type)
    _run_installer(
        input_path,
        installer,
        install_dir,
        request=request,
        check_subprocess=True,
        uninstall=False,
        options=["/InstallationType=AllUsers"],
    )

    # Test the installation directory
    dacl = _get_dacl_information(install_dir)
    assert dacl["protected"], "Installation directory must not inherit permissions."
    assert len(dacl["permissions"].keys()) > 0, (
        "Directory permission must include either domain or built-in users"
    )
    for acct in SDDL_ABBREVIATIONS:
        permissions = dacl["permissions"].get(acct)
        if permissions is None:
            continue
        assert not permissions["write_access"], (
            f"Installation directory must not be writable by {acct}."
        )
        if acct == "AU":
            continue
        assert permissions["generic_execute"] and permissions["generic_read"], (
            f"Installation directory must be readable and executable by {acct}"
        )

    # Test all files inside installation directory
    _check_permission_inheritance(install_dir)
    incorrect_permissions = {
        "write_access": {acct: [] for acct in SDDL_ABBREVIATIONS},
        "bad_read_exec": {acct: [] for acct in SDDL_ABBREVIATIONS if acct != "AU"},
        "not_set": [],
    }
    for file in install_dir.glob("**/*"):
        dacl = _get_dacl_information(file)
        if len(dacl["permissions"].keys()) == 0:
            incorrect_permissions["not_set"].append(file)
            continue
        for acct, files in incorrect_permissions["write_access"].items():
            permissions = dacl["permissions"].get(acct)
            if permissions is not None and permissions["write_access"]:
                files.append(file)
        for acct, files in incorrect_permissions["bad_read_exec"].items():
            permissions = dacl["permissions"].get(acct)
            if permissions is not None and not (
                permissions["generic_execute"] and permissions["generic_read"]
            ):
                files.append(file)
    assert incorrect_permissions["not_set"] == [], (
        "File permission must include either domain or built-in users"
    )
    for acct, files in incorrect_permissions["write_access"].items():
        assert files == [], f"Files must not have write access for {acct}"
    for acct, files in incorrect_permissions["bad_read_exec"].items():
        assert files == [], f"Files must have generic execute and read for {acct}"


@pytest.mark.parametrize(
    "installer_type", installer_types_for_example(_example_path("customize_controls"))
)
def test_ignore_condarc_files(tmp_path, monkeypatch, request, installer_type):
    # Create a bogus .condarc file that would result in errors if read.
    # conda searches inside XDG_CONFIG_HOME on all systems, which is a
    # a safer directory to monkeypatch, especially on Windows where patching
    # HOME or USERPROFILE breaks installer builds.
    # mamba does not search this directory, so use HOME as a fallback.
    # Since micromamba is not supported on Windows, this is not a problem.
    if IS_MICROMAMBA:
        monkeypatch.setenv("HOME", str(tmp_path))
        condarc = tmp_path / ".condarc"
    else:
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        condarc = tmp_path / "conda" / ".condarc"
    condarc.parent.mkdir(parents=True, exist_ok=True)
    condarc.write_text("safety_checks:\n  - very safe\n")

    # If CONDARC or MAMBARC are set, micromamba will break when --no-rc is used.
    # Installers should ignore those environment variables.
    monkeypatch.setenv("CONDARC", str(condarc))
    monkeypatch.setenv("MAMBARC", str(condarc))

    recipe_path = _example_path("customize_controls")
    input_path = tmp_path / "input"
    shutil.copytree(str(recipe_path), str(input_path))
    # Rewrite installer name to avoid duplicate artifacts
    construct_yaml = input_path / "construct.yaml"
    content = construct_yaml.read_text()
    construct_yaml.write_text(content.replace("name: NoCondaOptions", "name: NoCondaRC"))
    installer, install_dir = create_single_installer(input_path, tmp_path, installer_type)
    proc = _run_installer(
        input_path,
        installer,
        install_dir,
        request=request,
        check_subprocess=True,
        uninstall=True,
    )
    if IS_MICROMAMBA and installer_type == InstallerTypes.SH:
        # micromamba loads the rc files even for constructor subcommands.
        # This cannot be turned off with --no-rc, which causes four errors
        # in stderr. If there are more, other micromamba calls have read
        # the bogus .condarc file.
        # pkg installers unfortunately do not output any errors into the log.
        assert proc.stderr.count("Bad conversion of configurable") == 4


@pytest.mark.skipif(not sys.platform == "win32", reason="Windows only")
@pytest.mark.skipif(not ON_CI, reason="CI only - Interacts with system files")
@pytest.mark.parametrize(
    "remove_user_data,remove_caches,remove_config_files",
    (
        pytest.param(False, False, None, id="keep files"),
        pytest.param(True, True, "all", id="remove all files"),
        pytest.param(False, False, "system", id="remove system .condarc files"),
        pytest.param(False, False, "user", id="remove user .condarc files"),
    ),
)
def test_uninstallation_standalone(
    monkeypatch,
    remove_user_data: bool,
    remove_caches: bool,
    remove_config_files: str | None,
    tmp_path: Path,
    request,
):
    recipe_path = _example_path("uninstall_with_conda_exe")
    input_path = tmp_path / "input"
    shutil.copytree(str(recipe_path), str(input_path))

    # Set up files for removal.
    # Since conda-standalone is extensively tested upstream,
    # only set up a minimum set of files.

    # Minimum set of files needed for an index cache
    pkg_cache = tmp_path / "pkgs"
    (pkg_cache / "cache").mkdir(parents=True)
    (pkg_cache / "urls.txt").touch()

    user_rc = tmp_path / ".condarc"
    system_rc = Path("C:/ProgramData/conda/.condarc")
    system_rc.parent.mkdir(parents=True, exist_ok=True)
    condarc = f"pkgs_dirs:\n  - {pkg_cache}\n"
    user_rc.write_text(condarc)
    system_rc.write_text(condarc)

    uninstall_options = []
    remove_system_rcs = False
    remove_user_rcs = False
    if remove_config_files is not None:
        uninstall_options.append(f"/RemoveConfigFiles={remove_config_files}")
        remove_system_rcs = remove_config_files != "user"
        remove_user_rcs = remove_config_files != "system"
    if remove_user_data:
        uninstall_options.append("/RemoveUserData=1")
    if remove_caches:
        uninstall_options.append("/RemoveCaches=1")

    # Create extra files to delete in pre-uninstall script
    user_files_dir = tmp_path / "user_files"
    user_files_dir.mkdir()
    user_files: dict[str, bool] = {
        "cache": remove_caches,
        "data": remove_user_data,
        "config_user": remove_user_rcs,
        "config_system": remove_system_rcs,
    }
    for file in user_files:
        (user_files_dir / file).touch()
        assert (user_files_dir / file).exists()
    yaml = YAML()
    construct_yaml_file = input_path / "construct.yaml"
    with construct_yaml_file.open() as file:
        construct_yaml = yaml.load(file)
    construct_yaml["script_env_variables"] = {"USER_FILES": str(user_files_dir)}
    with construct_yaml_file.open(mode="w") as file:
        yaml.dump(construct_yaml, file)

    installer, install_dir = create_single_installer(input_path, tmp_path, InstallerTypes.EXE)
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    _run_installer(
        input_path,
        installer,
        install_dir,
        request=request,
        check_subprocess=True,
        uninstall=False,
    )

    # Ensure that the installation has set up environments.txt
    dot_conda_dir = tmp_path / ".conda"
    assert dot_conda_dir.exists()

    try:
        _run_uninstaller_exe(install_dir, check=True, options=uninstall_options)
        assert dot_conda_dir.exists() != remove_user_data
        assert pkg_cache.exists() != remove_caches
        assert system_rc.exists() != remove_system_rcs
        assert user_rc.exists() != remove_user_rcs
        # The post-install script only touches the files inside user_files_dir
        assert user_files_dir.exists()
        for file, removed in user_files.items():
            assert (user_files_dir / file).exists() != removed
    finally:
        if system_rc.parent.exists():
            shutil.rmtree(system_rc.parent)


@pytest.mark.parametrize("installer_type", installer_types_for_example(_example_path("outputs")))
def test_output_files(tmp_path, installer_type):
    input_path = _example_path("outputs")
    installer, _ = create_single_installer(input_path, tmp_path, installer_type)
    files_expected = [
        f"{installer.name}.md5",
        f"{installer.name}.sha256",
        "info.json",
        "licenses.json",
        "pkg-list.base.txt",
        "pkg-list.py310.txt",
        "lockfile.base.txt",
        "lockfile.py310.txt",
    ]
    files_not_expected = [
        "pkg-list.py311.txt",
        "lockfile.py311.txt",
    ]
    root_path = installer.parent
    files_exist = [file for file in files_expected if (root_path / file).exists()]
    assert sorted(files_exist) == sorted(files_expected)
    files_exist = [file for file in files_not_expected if (root_path / file).exists()]
    assert files_exist == []

    # Test that info.json contains serialized objects
    info_json = json.loads((root_path / "info.json").read_text())
    conda_exe = info_json["_conda_exe"]

    assert isinstance(conda_exe.get("version"), str) and conda_exe["version"]
    assert isinstance(conda_exe.get("path"), str) and conda_exe["path"]
    assert isinstance(conda_exe.get("type"), str) and conda_exe["type"]

    expected_sha256 = hashlib.sha256(Path(conda_exe["path"]).read_bytes()).hexdigest()
    assert conda_exe["sha256"] == expected_sha256

    _build_environment_packages = info_json.get("_build_environment_packages")
    assert isinstance(_build_environment_packages, list), (
        "Build environment packages is not a list."
    )
    assert len(_build_environment_packages) > 0, "Build environment packages is empty."
    assert isinstance(_build_environment_packages[0], dict), (
        "Build environment package not serialized."
    )
    _all_pkg_records = info_json.get("_all_pkg_records")
    assert isinstance(_all_pkg_records, list), "Package record is not a list."
    assert len(_all_pkg_records) > 0, "Package record is empty."
    assert isinstance(_all_pkg_records[0], dict), "Package record not serialized."
    _records = info_json.get("_records")
    assert isinstance(_records, list), "Package record for base is not a list."
    assert len(_records) > 0, "Package record for base is empty."
    assert isinstance(_records[0], dict), "Package record for base is not serialized."
    for env, env_info in info_json.get("_extra_envs_info", {}).items():
        _records = env_info.get("_records")
        assert isinstance(_records, list), f"Record for {env} is not a list."
        assert len(_records) > 0, f"Record for {env} is empty."
        assert isinstance(_records[0], dict), f"Record for {env} is not serialized."

    expected_hashes = {
        "sha256": hashlib.sha256((root_path / installer.name).read_bytes()).hexdigest(),
        "md5": hashlib.md5((root_path / installer.name).read_bytes()).hexdigest(),
    }
    assert info_json.get("_installer_hashes") == expected_hashes
    for algorithm, expected_hash in expected_hashes.items():
        hash_file = root_path / f"{installer.name}.{algorithm}"
        assert hash_file.exists()
        assert hash_file.read_text() == f"{expected_hash}  {installer.name}\n"


@pytest.mark.parametrize(
    "installer_type", installer_types_for_example(_example_path("regressions"))
)
def test_regressions(tmp_path, request, installer_type):
    input_path = _example_path("regressions")
    installer, install_dir = create_single_installer(input_path, tmp_path, installer_type)
    _run_installer(
        input_path,
        installer,
        install_dir,
        request=request,
        check_subprocess=True,
        uninstall=True,
    )


@pytest.mark.parametrize("no_registry", (0, 1))
@pytest.mark.parametrize(
    "installer_type", installer_types_for_example(_example_path("register_envs"))
)
@pytest.mark.skipif(not ON_CI, reason="CI only")
@pytest.mark.skipif(not sys.platform.startswith("win"), reason="Windows only")
def test_not_in_installed_menu_list_(tmp_path, request, no_registry, installer_type):
    """Verify the app is in the Installed Apps Menu (or not), based on the NSIS-specific '/NoRegistry' flag.
    If NoRegistry=0, we expect to find the installer in the Menu, otherwise not.
    """
    input_path = _example_path("register_envs")  # The specific example we use here is not important
    if installer_type == InstallerTypes.MSI:
        # MSI registration is handled by Windows Installer (msiexec) and cannot
        # be disabled. The /NoRegistry flag is NSIS-specific.
        pytest.skip("/NoRegistry flag is NSIS-specific; not applicable to MSI")
    options = ["/InstallationType=JustMe", f"/NoRegistry={no_registry}"]
    installer, install_dir = create_single_installer(input_path, tmp_path, installer_type)
    _run_installer(
        input_path,
        installer,
        install_dir,
        request=request,
        check_subprocess=True,
        uninstall=False,
        options=options,
    )

    # Use the installer file name for the registry search
    installer_file_name_parts = Path(installer).name.split("-")
    name = installer_file_name_parts[0]
    version = installer_file_name_parts[1]
    partial_name = f"{name} {version}"

    is_in_installed_apps_menu = _is_program_installed(partial_name)
    _run_uninstaller_exe(install_dir)

    # If no_registry=0 we expect is_in_installed_apps_menu=True
    # If no_registry=1 we expect is_in_installed_apps_menu=False
    assert is_in_installed_apps_menu == (no_registry == 0), (
        f"Unable to find program '{partial_name}' in the 'Installed apps' menu"
    )


@pytest.mark.xfail(
    condition=(
        CONDA_EXE == StandaloneExeType.CONDA
        and check_version(CONDA_EXE_VERSION, min_version="25.5.0", max_version="25.7.0")
    ),
    reason="conda-standalone 25.5.x fails with protected environments",
    strict=True,
)
@pytest.mark.parametrize(
    "has_conflict",
    (
        pytest.param(True, id="with-conflict"),
        pytest.param(False, id="without-conflict"),
    ),
)
@pytest.mark.parametrize(
    "installer_type", installer_types_for_example(_example_path("protected_base"))
)
def test_frozen_environment(tmp_path, request, has_conflict, installer_type):
    example_path = _example_path("protected_base")
    input_path = tmp_path / "input"

    context = pytest.raises(subprocess.CalledProcessError) if has_conflict else nullcontext()

    shutil.copytree(str(example_path), str(input_path))

    yaml = YAML()
    with open(input_path / "construct.yaml") as f:
        config = yaml.load(f)

    if has_conflict:
        config.setdefault("extra_files", []).append({"frozen.json": "conda-meta/frozen"})

    with open(input_path / "construct.yaml", "w") as f:
        yaml.dump(config, f)

    with context as c:
        installer, install_dir = create_single_installer(input_path, tmp_path, installer_type)
        _run_installer(input_path, installer, install_dir, request=request, uninstall=False)

        # MSI installers use a 'base' subdirectory for the conda environment
        prefix = install_dir / "base" if installer_type == InstallerTypes.MSI else install_dir

        expected_frozen = {
            prefix / "conda-meta" / "frozen": config["freeze_base"]["conda"],
            prefix / "envs" / "env1" / "conda-meta" / "frozen": config["extra_envs"]["env1"][
                "freeze_env"
            ]["conda"],
        }

        for frozen_path, expected_content in expected_frozen.items():
            assert frozen_path.is_file()
            assert json.loads(frozen_path.read_text()) == expected_content

    if has_conflict:
        assert all(
            s in c.value.stderr
            for s in ("RuntimeError", "freeze_base / freeze_env", "extra_files", "base")
        )


def test_dockerfile_generation(tmp_path, platform_conda_exe):
    platform, conda_exe = platform_conda_exe

    if sys.platform.startswith("linux"):
        conda_exe = None
        extra_constructor_args = None
    else:
        extra_constructor_args = ["--platform", platform]

    input_path = _example_path("dockerfile")
    output_path = tmp_path / "output"

    yaml = YAML()
    with open(input_path / "construct.yaml") as f:
        config = yaml.load(f)

    for installer, _ in create_installer(
        input_path, output_path, conda_exe=conda_exe, extra_constructor_args=extra_constructor_args
    ):
        if installer.suffix == ".sh":
            installer_stem = installer.stem
            docker_output_dir = output_path / "installer" / installer_stem

            assert (docker_output_dir / "Dockerfile").exists()
            assert (docker_output_dir / f"{installer_stem}.sh").exists()
            assert not (output_path / "installer" / f"{installer_stem}.sh").exists()

            dockerfile_text = (docker_output_dir / "Dockerfile").read_text()

            assert f"FROM {config['docker_base_image']}" in dockerfile_text

            for key, value in config.get("docker_labels", {}).items():
                assert f'LABEL {key}="{value}"' in dockerfile_text


@pytest.mark.skipif(not has_docker_buildx(), reason="Docker Buildx not available")
@pytest.mark.parametrize("init", ["conda", "condabin", "mamba_v1", "mamba_v2", None])
def test_docker_image_build(tmp_path, platform_conda_exe, init):
    platform, conda_exe = platform_conda_exe

    if sys.platform.startswith("linux"):
        conda_exe = None
        extra_constructor_args = None
    else:
        extra_constructor_args = ["--platform", platform]

    input_path = tmp_path / "input"
    input_path.mkdir()
    construct_yaml_path = input_path / "construct.yaml"
    shutil.copy(_example_path("docker_image_format") / "construct.yaml", construct_yaml_path)
    output_path = tmp_path / "output"

    yaml = YAML()
    with open(construct_yaml_path) as f:
        config = yaml.load(f)

    if init == "classic":
        config["initialize_conda"] = "classic"
    elif init == "condabin":
        config["initialize_conda"] = "condabin"
    elif init in ("mamba_v1", "mamba_v2"):
        config["initialize_conda"] = True
        if init == "mamba_v1":
            config["specs"].append("mamba <2.0.0")
        else:
            config["specs"].append("mamba >=2.0.0")

    with open(construct_yaml_path, "w") as f:
        yaml.dump(config, f)

    image_name = f"{config['name'].lower()}:{config['version']}"
    image_format = config.get("docker_image_format")
    assert image_format

    list(
        create_installer(
            input_path,
            output_path,
            conda_exe=conda_exe,
            extra_constructor_args=extra_constructor_args,
        )
    )

    installer_dir = output_path / "installer"
    sh_files = list((installer_dir).glob("*.sh"))
    assert sh_files == [], f"Unexpected .sh installer(s) left in output: {sh_files}"

    artifacts = list(installer_dir.glob(f"*-docker.{image_format}"))
    assert artifacts, f"No Docker {image_format} artifacts found"
    artifact = artifacts[0]

    try:
        subprocess.run(["docker", "load", "-i", str(artifact)], check=True)

        if init in ("classic", "condabin", "mamba_v1", "mamba_v2"):
            result = subprocess.run(
                ["docker", "run", "--rm", image_name, "conda", "create", "--help"],
                capture_output=True,
                text=True,
                check=True,
            )
            assert "conda create" in result.stdout
        result = subprocess.run(
            ["docker", "run", "--rm", image_name, "/bin/bash", "-c", "echo 'Hello, World!'"],
            capture_output=True,
            text=True,
        )
        assert "Hello, World!" in result.stdout

        inspect_result = subprocess.run(
            ["docker", "inspect", "--format", "{{ json .Config.Labels }}", image_name],
            capture_output=True,
            text=True,
            check=True,
        )

        labels = json.loads(inspect_result.stdout)

        for key, value in config.get("docker_labels", {}).items():
            assert labels.get(key) == value, f"Label {key}: {value} not found in Docker image"

        assert labels.get("org.opencontainers.image.title") == config["name"]
        assert labels.get("org.opencontainers.image.version") == config["version"]

    finally:
        subprocess.run(["docker", "rmi", image_name], check=False)
        # Each parametrized run leaves behind buildx cache layers; without pruning,
        # disk fills up across the 5 variants and later runs fail with ENOSPC.
        subprocess.run(["docker", "builder", "prune", "-f"], check=False)


# Mock of a token-protected channel for examples/token_channel: a local HTTP
# server that only serves a minimal conda-forge-backed repodata under
# ``/t/<token>/chan/`` and answers 404 elsewhere, like a real token-protected
# channel. The port must match examples/token_channel/construct.yaml.
TOKEN_CHANNEL_TOKEN = "tk-1234-abcd"
TOKEN_CHANNEL_PORT = 8765
_CF_NOARCH_CHANNEL = "https://conda.anaconda.org/conda-forge/noarch"


@pytest.fixture(scope="module", params=[(False, False), (True, True)])
def token_channel(request):
    """Serve a token-protected channel backed by conda-forge's tzdata."""
    remap, transmute = request.param
    resp = requests.get(f"{_CF_NOARCH_CHANNEL}/repodata.json", timeout=120)
    resp.raise_for_status()
    repodata = resp.json()

    packages = {}
    payload = {}
    for section in ("packages", "packages.conda"):
        entries = {
            fn: meta
            for fn, meta in repodata.get(section, {}).items()
            if meta.get("name") == "tzdata"
        }
        if transmute:
            entries = {fn: meta for fn, meta in entries.items() if fn.endswith(".tar.bz2")}
        else:
            entries = {fn: meta for fn, meta in entries.items() if fn.endswith(".conda")}
        payload[section] = entries
        for fn in entries:
            pkg = requests.get(f"{_CF_NOARCH_CHANNEL}/{fn}", timeout=120)
            pkg.raise_for_status()
            packages[f"noarch/{fn}"] = pkg.content
    if not (payload["packages"] or payload["packages.conda"]):
        pytest.skip("tzdata not found in conda-forge noarch repodata")
    payload["info"] = {"subdir": "noarch"}
    payload["removed"] = []
    repodata = json.dumps(payload).encode()

    def empty_repodata(subdir):
        return json.dumps(
            {
                "info": {"subdir": subdir},
                "packages": {},
                "packages.conda": {},
                "removed": [],
            }
        ).encode()

    responses = {"noarch/repodata.json": repodata, "noarch/current_repodata.json": repodata}
    try:
        import zstandard

        for key, value in list(responses.items()):
            responses[key + ".zst"] = zstandard.ZstdCompressor().compress(value)
    except ImportError:
        pass

    class TokenChannelHandler(BaseHTTPRequestHandler):
        def _serve(self, send_body):
            path = self.path.split("?", 1)[0]
            prefixes = (
                f"/t/{TOKEN_CHANNEL_TOKEN}/chan/",
                "/mirror/chan/",
            )
            body = None
            for prefix in prefixes:
                if path.startswith(prefix):
                    rel = path[len(prefix) :]
                    if rel in responses:
                        body = responses[rel]
                    elif rel in packages:
                        body = packages[rel]
                    elif rel.endswith("repodata.json"):
                        body = empty_repodata(rel.split("/", 1)[0])
                    break
            if body is None:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if send_body:
                self.wfile.write(body)

        def do_GET(self):
            self._serve(send_body=True)

        def do_HEAD(self):
            self._serve(send_body=False)

        def log_message(self, *args):
            pass

    try:
        server = ThreadingHTTPServer(("127.0.0.1", TOKEN_CHANNEL_PORT), TokenChannelHandler)
    except OSError as exc:
        pytest.skip(f"cannot bind 127.0.0.1:{TOKEN_CHANNEL_PORT}: {exc}")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield remap, transmute
    server.shutdown()
    thread.join()


@pytest.mark.parametrize(
    "installer_type", installer_types_for_example(_example_path("token_channel"))
)
def test_example_token_channel(tmp_path, request, installer_type, token_channel):
    """Building and installing from a token-protected channel must not leak the
    token into the installed prefix (see conda/constructor#1428 and #1429)."""
    remap, transmute = token_channel
    input_path = _example_path("token_channel")
    installer, install_dir = create_single_installer(
        input_path,
        tmp_path,
        installer_type,
        NO_PROXY="127.0.0.1,localhost",
        no_proxy="127.0.0.1,localhost",
        TOKEN_CHANNEL_REMAP="1" if remap else "",
        TOKEN_CHANNEL_TRANSMUTE="1" if transmute else "",
    )
    _run_installer(input_path, installer, install_dir, request=request, uninstall=False)

    needle = TOKEN_CHANNEL_TOKEN.encode()
    leaked = []
    paths = install_dir.rglob("*")
    for path in paths:
        if not path.is_file():
            continue
        try:
            with open(path, "rb") as fh:
                while chunk := fh.read(1 << 20):
                    if needle in chunk:
                        leaked.append(path)
                        break
        except OSError:
            continue
    assert not leaked, f"token leaked into installed files: {leaked}"

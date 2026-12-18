# (c) 2016 Anaconda, Inc. / https://anaconda.com
# All Rights Reserved
#
# constructor is distributed under the terms of the BSD 3-clause license.
# Consult LICENSE.txt or http://opensource.org/licenses/BSD-3-Clause.
"""
Miscellaneous utilities to support other parts of the library.
"""

from __future__ import annotations

import hashlib
import logging
import math
import re
import shutil
import subprocess
import sys
import warnings
from contextlib import contextmanager
from enum import StrEnum
from io import StringIO
from os import environ, unlink
from os.path import isdir, isfile, islink
from pathlib import Path
from shutil import rmtree
from subprocess import CalledProcessError, check_call, check_output
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from conda.common.url import remove_auth, split_anaconda_token
from conda.models.version import VersionOrder
from ruamel.yaml import YAML

DEFAULT_REVERSE_DOMAIN_ID = "io.continuum"

logger = logging.getLogger(__name__)
yaml = YAML(typ="rt")
yaml.default_flow_style = False
yaml.indent(mapping=2, sequence=4, offset=2)


# Taken from meta.yaml
MINIMUM_CONDA_STANDALONE = VersionOrder("24.11.0")


class StandaloneExeType(StrEnum):
    CONDA = "conda"
    MAMBA = "mamba"


if TYPE_CHECKING:
    from typing import NotRequired, TypedDict

    class StandaloneExe(TypedDict):
        has_windows_subcommand: NotRequired[bool]
        path: Path
        sha256: str
        supports_logging: bool
        target_name: str
        type: NotRequired[StandaloneExeType]
        version: NotRequired[VersionOrder]


def explained_check_call(args):
    """
    Execute a system process and debug the invocation
    """
    logger.debug("Executing: %s", " ".join(map(str, args)))
    return check_call(args)


def filename_dist(dist):
    """Return the filename of a distribution."""
    if hasattr(dist, "to_filename"):
        return dist.to_filename()
    else:
        return dist


def yaml_to_string(data):
    blob = StringIO()
    yaml.dump(data, blob)
    return blob.getvalue()


def fill_template(data, d, exceptions=[]):
    warnings.warn(
        "This function is deprecated and will be removed. Use '.jinja.render_template' instead.",
        DeprecationWarning,
    )
    pat = re.compile(r"__(\w+)__")

    def replace(match):
        key = match.group(1)
        return key if key in exceptions else d[key]

    return pat.sub(replace, data)


def hash_files(paths: list[Path], algorithms: list[str] | str) -> dict[str, str]:
    """
    Calculate one or more hashes for the given files in a single pass.

    Parameters
    ----------
    paths
        An iterable of paths to hash.
    algorithms
        An iterable of hashlib algorithm names, such as ``md5`` or ``sha256``

    Returns
    -------
    dict[str, str]
        A mapping of algorithm names to digest values.
    """
    if isinstance(algorithms, str):
        algorithms = [algorithms]

    algorithms = set(algorithms)
    invalid = algorithms.difference(hashlib.algorithms_available)
    if invalid:
        invalid_algo = "algorithm" if len(invalid) == 1 else "algorithms"
        raise ValueError(f"Invalid {invalid_algo}: {', '.join(sorted(invalid))}")

    BUFFER_SIZE = 65536

    hashes = {algo: hashlib.new(algo) for algo in algorithms}

    for path in paths:
        with open(path, "rb") as f:
            while True:
                chunk = f.read(BUFFER_SIZE)
                if not chunk:
                    break

                for filehash in hashes.values():
                    filehash.update(chunk)

    return {algorithm: filehash.hexdigest() for algorithm, filehash in hashes.items()}


def make_VIProductVersion(version):
    """
    always create a version of the form X.X.X.X
    """
    pat = re.compile(r"\d+$")
    res = []
    for part in version.split("."):
        if pat.match(part):
            res.append(part)
    while len(res) < 4:
        res.append("0")
    return ".".join(res[:4])


def read_ascii_only(path):
    with open(path) as fi:
        data = fi.read()
    for c in data:
        if ord(c) > 127:
            sys.exit("Error: unexpected non-ASCII character '%s' in: %s" % (c, path))
    return data


if_pat = re.compile(
    r"^#if ([ \S]+)$\n(.*?)(^#else\s*$\n(.*?))?^#endif\s*$\n",
    re.M | re.S,
)


def preprocess(data, namespace):
    warnings.warn(
        "This function is deprecated and will be removed. Use '.jinja.render_template' instead.",
        DeprecationWarning,
    )

    def if_repl(match):
        cond = match.group(1).strip()
        if eval(cond, namespace, {}):
            return match.group(2)
        else:
            return match.group(4) or ""

    return if_pat.sub(if_repl, data)


def get_condarc_content(info) -> str | None:
    """
    Get the condarc content string from the info dict.

    Returns the condarc content as a YAML string, or None if no condarc should be written.
    Handles both the new 'condarc' key (direct content) and the legacy 'write_condarc'
    approach (building from channel settings).
    """
    from .conda_interface import MatchSpec  # prevent circular import

    condarc = info.get("condarc")
    if condarc is None:
        # The legacy approach
        write_condarc = info.get("write_condarc")
        default_channels = info.get("conda_default_channels")
        channel_alias = info.get("conda_channel_alias")
        channels = info.get("channels")
        mirrored_channels = info.get("mirrored_channels")
        if not (
            write_condarc and (default_channels or channels or channel_alias or mirrored_channels)
        ):
            return None
        condarc = {}
        if default_channels:
            condarc["default_channels"] = default_channels
        if channels:
            condarc["channels"] = channels
        if channel_alias:
            condarc["channel_alias"] = channel_alias
        if mirrored_channels:
            if "mamba" in {MatchSpec(spec).name for spec in info.get("specs", ())}:
                condarc["mirrored_channels"] = mirrored_channels
            else:
                logger.warning(
                    "The 'mirrored_channels' key is only supported by mamba. "
                    "It will not be included in the installer."
                )
    if isinstance(condarc, dict):
        condarc = yaml_to_string(condarc)
    return condarc


def ensure_transmuted_ext(info, url):
    """
    If transmuting, micromamba won't find the dist in the preconda tarball
    unless it has the (correct and transmuted) extension. Otherwise, the command
    `micromamba constructor --extract-tarballs` fails.
    Unfortunately this means the `urls` file might end up containing
    fake URLs, since those .conda archives might not really exist online,
    and they were only created locally.
    """
    if (
        info.get("transmute_file_type") == ".conda"
        and info.get("_conda_exe", {}).get("type") == StandaloneExeType.MAMBA
    ):
        if url.lower().endswith(".tar.bz2"):
            url = url[:-8] + ".conda"
    return url


def get_final_url(info, url):
    mapping = info.get("channels_remap", [])
    if not url.lower().endswith((".tar.bz2", ".conda", "/")):
        url += "/"
        added_slash = True
    else:
        added_slash = False
    for entry in mapping:
        src = entry["src"]
        dst = entry["dest"]
        # Treat http:// and https:// as equivalent
        if src.startswith("http"):
            srcs = tuple(
                dict.fromkeys(
                    [src.replace("http://", "https://"), src.replace("https://", "http://")]
                )
            )
        else:
            srcs = (src,)
        if url.startswith(srcs):
            new_url = url
            for src in srcs:
                new_url = new_url.replace(src, dst)
            if url.endswith(".tar.bz2"):
                logger.warning(
                    "You need to make the package %s available at %s",
                    url.rsplit("/", 1)[1],
                    new_url,
                )
            if added_slash:
                new_url = new_url[:-1]
            return new_url
    return remove_credentials(url)


def remove_credentials(url: str) -> str:
    """Remove the user, password and anaconda.org token from a URL.

    The result still locates the same file, so it can be stored and compared.
    The ``<TOKEN>`` placeholder that conda writes to the package cache counts
    as a token.
    """
    url = url.replace("/t/<TOKEN>", "", 1)
    return remove_auth(split_anaconda_token(url)[0])


def strip_channel_credentials(config: dict) -> None:
    """Remove the credentials from the channels and remaps of a config, in place."""
    if "channels" in config:
        config["channels"] = [remove_credentials(channel) for channel in config["channels"]]
    if "channels_remap" in config:
        config["channels_remap"] = [
            {"src": remove_credentials(remap["src"]), "dest": remove_credentials(remap["dest"])}
            for remap in config["channels_remap"]
        ]


def get_channels_and_remaps(info: dict) -> tuple[list[str], dict[str, str]]:
    """Return the channels used by the installer and the channel remappings.

    The channels include the sources of ``channels_remap``, the channels of the
    base environment and of every extra environment.
    """
    extra_envs = list(info.get("extra_envs", {}).values())
    remaps = {}
    channels = []
    for config in [info, *extra_envs]:
        for remap in config.get("channels_remap", ()):
            src = remap["src"].rstrip("/")
            remaps[src] = remap["dest"].rstrip("/")
            channels.append(src)
    channels += list(info.get("channels", ()))
    channels += list(info.get("conda_default_channels", ()))
    for env_config in extra_envs:
        channels += list(env_config.get("channels", ()))
    return [channel.rstrip("/") for channel in channels], remaps


def get_final_channels(info):
    mapped_channels = []
    for channel in info.get("channels", []):
        url = get_final_url(info, channel)
        if url.startswith("file://"):
            logger.warning(
                "local channel %s does not have a remap. It will not be included in the installer",
                url,
            )
            continue
        mapped_channels.append(url)
    return mapped_channels


def rm_rf(path):
    """
    try to delete path, but never fail
    """
    try:
        if islink(path) or isfile(path):
            # Note that we have to check if the destination is a link because
            # exists('/path/to/dead-link') will return False, although
            # islink('/path/to/dead-link') is True.
            unlink(path)
        elif isdir(path):
            rmtree(path)
    except OSError:
        pass


def yield_lines(path):
    for line in open(path):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        yield line


def shortcuts_flags(info, exe_type: StandaloneExeType | None = None) -> str:
    if exe_type is None:
        # Fallback in case exe_type is not passed.
        # This will not work if info is only an extra environment
        exe_type = info.get("_conda_exe", {}).get("type")
    menu_packages = info.get("menu_packages")
    if menu_packages is None:
        # not set: we create all shortcuts (default behaviour)
        return ""
    if menu_packages:
        if exe_type == StandaloneExeType.MAMBA:
            logger.warning(
                "Micromamba does not support '--shortcuts-only'. Will install all shortcuts."
            )
            return ""
        # set and populated: we only create shortcuts for some
        # NOTE: This syntax requires conda 23.11 or above
        return " ".join([f"--shortcuts-only={pkg.strip()}" for pkg in menu_packages])
    # set but empty: disable all shortcuts
    return "--no-shortcuts"


def approx_size_kb(info, which="pkgs"):
    valid = ("pkgs", "tarballs", "total")
    assert which in valid, f"'which' must be one of {valid}"
    size_pkgs = info.get("_approx_pkgs_size", 0)
    size_tarballs = info.get("_approx_tarballs_size", 0)
    if which == "pkgs":
        size_bytes = size_pkgs
    elif which == "tarballs":
        size_bytes = size_tarballs
    else:
        size_bytes = size_pkgs + size_tarballs

    # division by 10^3 instead of 2^10 is deliberate here. gives us more room
    return int(math.ceil(size_bytes / 1000))


def copy_conda_exe(
    target_directory: str | Path,
    conda_exe: StandaloneExe,
) -> list[Path]:
    shutil.copyfile(conda_exe["path"], Path(target_directory, conda_exe["target_name"]))
    if (internal_dir := conda_exe["path"].parent / "_internal").is_dir():
        # onedir conda-standalone variant, copy that too
        shutil.copytree(internal_dir, Path(target_directory, "_internal"), dirs_exist_ok=True)
        return sorted([p for p in Path(target_directory, "_internal").glob("**/*") if p.is_file()])
    return []


def identify_conda_exe(conda_exe: Path | str | None = None) -> StandaloneExe:
    if isinstance(conda_exe, str):
        conda_exe = Path(conda_exe)
    conda_exe = conda_exe or Path(sys.prefix, "standalone_conda", "conda.exe").resolve()
    if not conda_exe.is_file():
        raise FileNotFoundError(f"Conda executable {conda_exe} does not exist.")
    conda_exe_data: StandaloneExe = {
        "path": conda_exe,
        "sha256": hash_files([conda_exe], "sha256")["sha256"],
        "supports_logging": False,
        "target_name": conda_exe.name,
    }

    try:
        output_version = check_output([conda_exe, "--version"], text=True)
        output_version = output_version.strip()
        fields = output_version.split()
        ext = ".exe" if sys.platform == "win32" else ""
        if "conda" in fields:
            conda_exe_data["target_name"] = f"_conda{ext}"
            conda_exe_data["type"] = StandaloneExeType.CONDA
            conda_exe_data["version"] = VersionOrder(fields[1])
            if conda_exe_data["version"] < MINIMUM_CONDA_STANDALONE:
                raise RuntimeError(
                    f"conda-standalone must be at least {MINIMUM_CONDA_STANDALONE} "
                    f"(is {conda_exe_data['version']})."
                )
        else:
            # micromamba only returns the version number
            output_help = check_output([conda_exe, "--help"], text=True)
            if "mamba" in output_help:
                conda_exe_data["target_name"] = f"micromamba{ext}"
                conda_exe_data["type"] = StandaloneExeType.MAMBA
                conda_exe_data["version"] = VersionOrder(output_version)
    except (CalledProcessError, OSError) as exc:
        logger.debug("Exception while identifying binary", exc_info=exc)
        logger.warning("Could not identify standalone binary: %s", exc)
        return conda_exe_data

    if sys.platform != "win32" or conda_exe_data.get("type") == StandaloneExeType.MAMBA:
        return conda_exe_data

    # Check logging
    with TemporaryDirectory() as tmpdir:
        logfile = Path(tmpdir, "conda.log")
        subprocess.run([conda_exe, "--version", f"--log-file={logfile}"])
        conda_exe_data["supports_logging"] = logfile.exists()

    # Check if Windows needs Python
    results = subprocess.run(
        [conda_exe, "constructor", "windows", "--help"],
        capture_output=True,
        check=False,
    )
    # Argparse uses return code 2 if a subcommand does not exist
    # If the windows subcommand does not exist, python.exe is still
    # required in the base environment.
    conda_exe_data["has_windows_subcommand"] = results.returncode != 2

    return conda_exe_data


def check_version(
    exe_version: str | VersionOrder | None = None,
    min_version: str | None = None,
    max_version: str | None = None,
) -> bool:
    """Check if a version is within a version range.

    The minimum version is assumed to be inclusive, the maximum version is not inclusive.
    """
    if not exe_version:
        return False
    if isinstance(exe_version, str):
        exe_version = VersionOrder(exe_version)
    if min_version and exe_version < VersionOrder(min_version):
        return False
    if max_version and exe_version >= VersionOrder(max_version):
        return False
    return True


def win_str_esc(s, newlines=True):
    s = str(s)
    maps = [("$", "$$"), ('"', '$\\"'), ("\t", "$\\t")]
    if newlines:
        maps.extend([("\n", "$\\n"), ("\r", "$\\r")])
    for a, b in maps:
        s = s.replace(a, b)
    return '"%s"' % s


def bat_env_var_esc(s: str) -> str:
    """Escape a string for use in a Windows batch file SET command.

    For use with: set "VAR=<escaped_value>"

    Single quotes are allowed (they're literal in batch).
    Double quotes are NOT supported - validate before calling this function.
    """
    # ^ and % need special handling: ^ must be first (it's the escape char),
    # and % uses %% not ^%
    s = s.replace("^", "^^")
    s = s.replace("%", "%%")
    for c in ("!", "&", "<", ">", "|"):
        s = s.replace(c, f"^{c}")
    return s


def bat_echo_esc(s: str) -> str:
    """Escape a string for use in a Windows batch file ECHO command.

    Escapes special shell characters that would otherwise be interpreted
    as redirections or command separators.
    """
    # ^ must be escaped first since it's the escape character
    s = s.replace("^", "^^")
    for c in ("&", "<", ">", "|"):
        s = s.replace(c, f"^{c}")
    return s


@contextmanager
def env_vars(var_map, callback=None):
    """Set environment variables temporarily, restoring the previous values on exit.

    Variables that were not set before are removed again. When given, ``callback`` is called once
    after the variables are set and once after they are restored; that is how the cached parts of
    conda's context notice the change and then return to the values they had before.
    """
    saved_vars = {name: environ.get(name) for name in var_map}
    environ.update(var_map)
    try:
        if callback is not None:
            callback()
        yield
    finally:
        for name, value in saved_vars.items():
            if value is None:
                environ.pop(name, None)
            else:
                environ[name] = value
        if callback is not None:
            callback()


def check_required_env_vars(env_vars):
    missing_vars = {var for var in env_vars if var not in environ}
    if missing_vars:
        raise RuntimeError(f"Missing required environment variables {', '.join(missing_vars)}.")


def parse_virtual_specs(info) -> dict:
    from .conda_interface import MatchSpec  # prevent circular import

    specs = {"__osx": {}, "__glibc": {}}
    for spec in info.get("virtual_specs", ()):
        spec = MatchSpec(spec)
        if spec.name not in ("__osx", "__glibc"):
            continue
        if not spec.version:
            continue
        if "|" in spec.version.spec_str:
            raise ValueError("Can't process `|`-joined versions. Only `,` is allowed.")
        versions = spec.version.tup if "," in spec.version.spec_str else (spec.version,)
        for version in versions:
            operator = version.operator_func.__name__
            if operator == "ge":
                specs[spec.name]["min"] = str(version.matcher_vo)
            elif operator == "lt" and spec.name == "__osx":
                specs[spec.name]["before"] = str(version.matcher_vo)
            else:
                raise ValueError(
                    f"Invalid version operator for {spec}. "
                    "__osx only supports `<` or `>=`; __glibc only supports `>=`."
                )
    return specs


def has_docker_buildx() -> bool:
    try:
        subprocess.run(
            ["docker", "buildx", "version"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
        )
        return True
    except (subprocess.CalledProcessError, OSError):
        return False

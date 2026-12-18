# (c) 2016 Anaconda, Inc. / https://anaconda.com
# All Rights Reserved
#
# constructor is distributed under the terms of the BSD 3-clause license.
# Consult LICENSE.txt or http://opensource.org/licenses/BSD-3-Clause.
"""
fcp (fetch conda packages) module
"""

from __future__ import annotations

import logging
import os
import shutil
import sys
import tempfile
from collections import defaultdict
from itertools import groupby
from os.path import abspath, basename, expanduser, isdir, join
from pathlib import Path
from subprocess import check_call
from typing import TYPE_CHECKING

from constructor.utils import (
    env_vars,
    filename_dist,
    get_channels_and_remaps,
    hash_files,
    remove_credentials,
    strip_channel_credentials,
)

from .conda_interface import (
    PackageCacheData,
    PrefixData,
    PrefixGraph,
    ProgressiveFetchExtract,
    Solver,
    SubdirData,
    VersionOrder,
    all_channel_urls,
    cc_platform,
    conda_context,
    conda_replace_context_default,
    get_repodata,
    locate_prefix_by_name,
    read_paths_json,
    trim_repodata,
)

if TYPE_CHECKING:
    from collections.abc import Iterable
    from typing import Literal

    from conda.models.records import PackageRecord

    from .conda_interface import PackageCacheRecord

logger = logging.getLogger(__name__)


def getsize(filename):
    """Return the size of a file, reported by os.lstat as opposed to os.stat."""
    # Symlinks might be reported as "not found" if they are provided by a
    # package's dependencies
    # We use lstat to obtain the size of the symlink, as opposed to the
    # size of the file it points to
    # From the docstring of the os.lstat function
    #    > On platforms that do not support symbolic links, this is an
    #    > alias for stat().
    # https://github.com/conda/constructor/issues/311
    # https://docs.python.org/3/library/os.html
    return os.lstat(filename).st_size


def warn_menu_packages_missing(precs, menu_packages):
    if not menu_packages:
        return
    all_names = {prec.name for prec in precs}
    for name in menu_packages:
        if name not in all_names:
            logger.warning("no such package (in menu_packages): %s", name)


def check_duplicates(precs):
    prec_groups = {key: tuple(value) for key, value in groupby(precs, lambda prec: prec.name)}

    for name, precs in prec_groups.items():
        filenames = sorted(prec.fn for prec in precs)
        if len(filenames) > 1:
            sys.exit(f"Error: {name} listed multiple times: {' , '.join(filenames)}")


def exclude_packages(precs, exclude=(), error_on_absence=True):
    for name in exclude:
        for bad_char in " =<>*":
            if bad_char in name:
                sys.exit("Error: did not expect '%s' in package name: %s" % (bad_char, name))

    if error_on_absence:
        unknown_precs = set(exclude).difference(prec.name for prec in precs)
        if unknown_precs:
            sys.exit(f"Error: no package(s) named {', '.join(unknown_precs)} to remove")

    return [prec for prec in precs if prec.name not in exclude]


def _find_out_of_date_precs(precs, channel_urls, platform):
    out_of_date_package_records = {}
    for prec in precs:
        all_versions = SubdirData.query_all(prec.name, channels=channel_urls, subdirs=[platform])
        if all_versions:
            most_recent = max(
                all_versions,
                key=lambda package_version: (
                    VersionOrder(package_version.version),
                    package_version.build_number,
                ),
            )
            prec_version = VersionOrder(prec.version)
            latest_version = VersionOrder(most_recent.version)
            if prec_version < latest_version or (
                prec_version == latest_version and prec.build_number < most_recent.build_number
            ):
                out_of_date_package_records[prec.name] = most_recent
    return out_of_date_package_records


def _show(name, version, platform, download_dir, precs, more_recent_versions={}):
    logger.debug(
        """
name: %(name)s
version: %(version)s
cache download location: %(download_dir)s
platform: %(platform)s""",
        dict(
            name=name,
            version=version,
            platform=platform,
            download_dir=download_dir,
        ),
    )
    logger.debug("number of packages: %d", len(precs))
    for prec in precs:
        more_recent_version = more_recent_versions.get(prec.name, None)
        if more_recent_version:
            logger.debug("    %s (latest: %s)", prec.fn, more_recent_version)
        else:
            logger.debug("    %s", prec.fn)


def _select_fetched_records(pc_recs: PackageCacheRecord, precs: PackageRecord):
    """Select the cache records that belong to the solved packages.

    The constructor cache is shared between builds, so it may hold records for
    the same package downloaded from another channel. The urls of the selected
    records end up in the installer, so they must come from the channels that
    were actually used. The solved package and the cached record are matched on
    the credential-free URL, because the cached record may carry the credentials
    (or the ``<TOKEN>`` placeholder) while the packages in the cache are the
    same file either way.
    """
    url_by_fn = {p.fn: remove_credentials(p.url) for p in precs if getattr(p, "url", None)}
    pc_by_fn = {}
    pc_by_fn_url = {}
    for record in pc_recs:
        pc_by_fn.setdefault(record.fn, record)
        if getattr(record, "url", None):
            pc_by_fn_url.setdefault((record.fn, remove_credentials(record.url)), record)
    selected = []
    matched = set()
    for prec in precs:
        if prec.fn in matched:
            continue
        record = None
        if prec.fn in url_by_fn:
            record = pc_by_fn_url.get((prec.fn, url_by_fn[prec.fn]))
        if record is None:
            # fall back to the filename for records that could not be matched by URL
            record = pc_by_fn.get(prec.fn)
        if record is not None:
            selected.append(record)
            matched.add(prec.fn)
    return selected


def _fetch(download_dir, precs):
    assert conda_context.pkgs_dirs[0] == download_dir
    pc = PackageCacheData.first_writable()
    assert pc.pkgs_dir == download_dir
    assert pc.is_writable, f"{download_dir} does not exist or is not writable"

    ProgressiveFetchExtract(precs).execute()

    return list(dict.fromkeys(PrefixGraph(pc.iter_records()).graph))


def check_duplicates_files(
    pc_recs: Iterable[PackageCacheRecord],
    platform: str,
    duplicate_files: Literal["error", "warn", "skip"] = "error",
    env_prefixes: dict[PackageCacheRecord, str] | None = None,
) -> tuple[int, int, int]:
    """
    Check for duplicate files across packages and compute size/path metrics.

    Iterates through all files in the provided package cache records to:
    1. Detect duplicate files (same path in multiple packages)
    2. Compute approximate tarball and extracted sizes
    3. Track the longest relative file path (for MAX_PATH validation on Windows)

    Args:
        pc_recs: Package cache records to check.
        platform: Target platform string (e.g., "win-64", "linux-64").
        duplicate_files: How to handle duplicates - "error", "warn", or "skip".
        env_prefixes: Optional dict mapping PackageCacheRecord -> path prefix string.
            Used to account for extra_envs paths which are installed under
            "envs/<name>/" rather than the base install directory. Records not
            in this dict are assumed to be in the base environment (no prefix).
            A trailing separator is added automatically if missing.

    Returns:
        Tuple of (approx_tarball_size, approx_extracted_size, max_relative_path_length)
    """
    assert duplicate_files in ("warn", "skip", "error")
    if env_prefixes is None:
        env_prefixes = {}
    for env, prefix in env_prefixes.items():
        if prefix and not prefix.endswith("/"):
            env_prefixes[env] += "/"

    map_members_scase = defaultdict(set)
    map_members_icase = defaultdict(lambda: {"files": set(), "fns": set()})

    # Keep a min, 50MB buffer size
    total_tarball_size = 52428800
    total_extracted_pkgs_size = 52428800
    max_relative_path_length = 0

    for pc_rec in pc_recs:
        fn = pc_rec.fn
        extracted_package_dir = pc_rec.extracted_package_dir

        total_tarball_size += int(pc_rec.get("size", 0))

        paths_data = read_paths_json(extracted_package_dir).paths
        env_prefix_len = len(env_prefixes.get(pc_rec, ""))
        # Before linking, conda extracts each package into the package cache at
        # $INSTDIR/pkgs/<name-version-build>/<short_path>. This intermediate path is
        # longer than the final linked path (env_prefix + short_path) and is what
        # actually overflows MAX_PATH, so it must drive the length check.
        pkgs_prefix_len = len("pkgs/") + len(basename(extracted_package_dir)) + len("/")
        for path_data in paths_data:
            short_path = path_data.path
            max_relative_path_length = max(
                max_relative_path_length,
                env_prefix_len + len(short_path),
                pkgs_prefix_len + len(short_path),
            )
            try:
                size = path_data.size_in_bytes or getsize(join(extracted_package_dir, short_path))
            except AttributeError:
                size = getsize(join(extracted_package_dir, short_path))
            total_extracted_pkgs_size += size

            map_members_scase[short_path].add(fn)

            short_path_lower = short_path.lower()
            map_members_icase[short_path_lower]["files"].add(short_path)
            map_members_icase[short_path_lower]["fns"].add(fn)

    if duplicate_files == "skip":
        return total_tarball_size, total_extracted_pkgs_size, max_relative_path_length

    logger.info("Checking for duplicate files ...")
    for member in map_members_scase:
        fns = map_members_scase[member]
        if len(fns) > 1:
            msg_str = "File '%s' found in multiple packages: %s" % (member, ", ".join(fns))
            if duplicate_files == "warn":
                logger.warning(msg_str)
            else:
                sys.exit(f"Error: {msg_str}")

    for member in map_members_icase:
        # Some filesystems are not case sensitive by default (e.g HFS)
        # Throw warning on linux and error out on macOS/windows
        fns = map_members_icase[member]["fns"]
        files = list(map_members_icase[member]["files"])
        msg_str = "Files %s found in the package(s): %s" % (str(files)[1:-1], ", ".join(fns))
        if len(files) > 1:
            msg_str = "Files %s found in the package(s): %s" % (str(files)[1:-1], ", ".join(fns))
            if duplicate_files == "warn" or platform.startswith("linux"):
                logger.warning(msg_str)
            else:
                sys.exit(f"Error: {msg_str}")

    return total_tarball_size, total_extracted_pkgs_size, max_relative_path_length


def _precs_from_environment(environment, input_dir):
    if not isdir(environment) and ("/" in environment or "\\" in environment):
        env2 = join(input_dir, environment)
        if isdir(env2):
            environment = env2
    if isdir(environment):
        environment = abspath(join(input_dir, expanduser(environment)))
    else:
        environment = locate_prefix_by_name(environment)
    pdata = PrefixData(environment)
    pdata.load()
    return list(pdata.iter_records_sorted())


def _solve_precs(
    name,
    version,
    download_dir,
    platform,
    channel_urls=(),
    channels_remap=(),
    specs=(),
    exclude=(),
    menu_packages=None,
    environment=None,
    environment_file=None,
    verbose=True,
    conda_exe: Path | None = None,
    extra_env=False,
    input_dir="",
    base_needs_python=False,
):
    if not extra_env and base_needs_python:
        specs = (*specs, "python")
    if environment:
        logger.debug("specs: <from existing environment '%s'>", environment)
    elif environment_file:
        logger.debug("specs: <from environment file '%s'>", environment_file)
    else:
        logger.debug("specs: %s", specs)

    # Append channels_remap srcs to channel_urls
    channel_urls = (*channel_urls, *(x["src"] for x in channels_remap))

    if environment_file or environment:
        # set conda to be the user's conda (what is in the environment)
        # for purpose of getting & building environments, rather
        # than the standalone conda (conda_exe). Fallback to the
        # standalone, if needed
        user_conda = os.environ.get("CONDA_EXE", "")
        if not user_conda:
            if cc_platform == platform and conda_exe:
                # We can use the standalone conda for native platforms if there is no
                # conda to be installed in the environment.
                user_conda = conda_exe
            else:
                # We need a conda for the native platform in order to do environment
                # based installations.
                sys.exit("CONDA_EXE env variable is empty. Need to activate a conda env.")
        else:
            user_conda = Path(user_conda).resolve(strict=True)
    # make the environment, if needed
    if environment_file:
        environment = tempfile.mkdtemp()
        new_env = os.environ.copy()
        new_env["CONDA_SUBDIR"] = platform
        # use conda env for yaml, and standard conda create otherwise
        subcommand = (
            ["env", "create"]
            if environment_file.endswith((".yml", ".yaml"))
            else ["create", "--yes"]
        )
        if channel_urls:
            logger.warning(
                "Channels passed in construct.yaml won't be used during environment creation."
            )
        check_call(
            [
                str(user_conda),
                *subcommand,
                "--file",
                environment_file,
                "--prefix",
                environment,
                "--quiet",
            ],
            universal_newlines=True,
            env=new_env,
        )

    # obtain the package records
    if environment:
        precs = _precs_from_environment(environment, input_dir)
    else:
        solver = Solver(
            # The Solver class doesn't do well with `None` as a prefix right now
            prefix="/constructor/no-environment",
            channels=channel_urls,
            subdirs=(platform, "noarch"),
            specs_to_add=specs,
        )
        # the records are already returned in topological sort
        precs = list(solver.solve_final_state())

    python_prec = next((prec for prec in precs if prec.name == "python"), None)
    if python_prec:
        precs.remove(python_prec)
        precs.insert(0, python_prec)
    elif not extra_env and base_needs_python:
        # the base environment may require python; this has been addressed
        # at the beginning of _main() but we can still get here through the
        # environment_file option
        sys.exit("python MUST be part of the base environment")

    warn_menu_packages_missing(precs, menu_packages)
    check_duplicates(precs)

    precs = exclude_packages(precs, exclude, error_on_absence=not extra_env)
    if verbose:
        more_recent_versions = _find_out_of_date_precs(precs, channel_urls, platform)
        _show(name, version, platform, download_dir, precs, more_recent_versions)

    if environment_file:
        # Windows has issues with deleting some stuff if still in use;
        # since this is a temporary directory, it's okay-ish to ignore errors
        shutil.rmtree(environment, ignore_errors=True)

    return precs


def _without_credentials(records):
    """Return copies of ``records`` with credentials removed from their URLs.

    Packages are already downloaded at this point, so the records only describe
    the installer contents. Tokens and passwords must not end up in them.
    """
    return [
        type(rec).from_objects(rec, url=remove_credentials(rec.url)) if rec.get("url") else rec
        for rec in records
    ]


def _collect_repodata(info: dict, used_packages: Iterable[str]) -> dict[str, dict]:
    """Fetch the repodata of the channels used by the installer.

    Channels may only be reachable with their credentials, so this must run
    before the credentials are stripped from ``info``. The repodata is trimmed
    to the packages in the installer and keyed by the credential-free channel
    URL, which is the URL the installer uses.
    """
    channels, _ = get_channels_and_remaps(info)
    _platforms = info["_platform"], "noarch"
    repodata = {}
    for url in all_channel_urls(channels, subdirs=_platforms):
        public_url = remove_credentials(url)
        if public_url in repodata:
            continue
        used_repodata = trim_repodata(get_repodata(url), used_packages, info)
        # the fetched repodata may reference the channel with its credentials
        used_repodata["_url"] = public_url
        repodata[public_url] = used_repodata
    return repodata


def _fetch_precs(precs, download_dir, transmute_file_type=""):
    pc_recs = _fetch(download_dir, precs)
    pc_recs = _without_credentials(_select_fetched_records(pc_recs, precs))
    _urls = [(pc_rec.url, pc_rec.md5) for pc_rec in pc_recs]
    has_conda = any(pc_rec.name == "conda" for pc_rec in pc_recs)

    dists = list(prec.fn for prec in precs)

    if transmute_file_type != "":
        new_dists = []
        import conda_package_handling.api

        for dist in dists:
            if dist.endswith(transmute_file_type):
                new_dists.append(dist)
            elif dist.endswith(".tar.bz2"):
                dist = filename_dist(dist)
                new_file_name = "%s%s" % (dist[:-8], transmute_file_type)
                new_dists.append(new_file_name)
                new_file_name = join(download_dir, new_file_name)
                if not os.path.exists(new_file_name):
                    logger.info("transmuting %s", dist)
                    conda_package_handling.api.transmute(
                        os.path.join(download_dir, dist),
                        transmute_file_type,
                        out_folder=download_dir,
                    )
                # The installer ships the transmuted archive, so its URL and checksum
                # must identify that archive rather than the downloaded .tar.bz2.
                for index, (url, md5) in enumerate(_urls):
                    if basename(url) == dist:
                        _urls[index] = (
                            url[: -len(".tar.bz2")] + transmute_file_type,
                            hash_files([new_file_name], ["md5"])["md5"],
                        )
                        break
            else:
                new_dists.append(dist)
        dists = new_dists

    return pc_recs, _urls, dists, has_conda


def _main(
    name,
    version,
    download_dir,
    platform,
    channel_urls=(),
    channels_remap=(),
    specs=(),
    exclude=(),
    menu_packages=None,
    ignore_duplicate_files=True,
    environment=None,
    environment_file=None,
    verbose=True,
    dry_run=False,
    conda_exe: Path | None = None,
    transmute_file_type="",
    extra_envs=None,
    check_path_spaces=True,
    input_dir="",
    base_needs_python=False,
):
    precs = _solve_precs(
        name,
        version,
        download_dir,
        platform,
        channel_urls=channel_urls,
        channels_remap=channels_remap,
        specs=specs,
        exclude=exclude,
        menu_packages=menu_packages,
        environment=environment,
        environment_file=environment_file,
        verbose=verbose,
        conda_exe=conda_exe,
        input_dir=input_dir,
        base_needs_python=base_needs_python,
    )
    extra_envs = extra_envs or {}
    conda_in_base: PackageCacheRecord = next((prec for prec in precs if prec.name == "conda"), None)
    if conda_in_base:
        if not check_path_spaces and platform.startswith(("linux-", "osx-")):
            raise RuntimeError(
                "'check_path_spaces=False' cannot be used on Linux and macOS installers "
                "if 'conda' is present in the 'base' environment."
            )
    elif extra_envs:
        raise RuntimeError(
            "conda needs to be present in 'base' environment for 'extra_envs' to work"
        )

    extra_envs_precs = {}
    for env_name, env_config in extra_envs.items():
        logger.debug("Solving extra environment: %s", env_name)
        extra_envs_precs[env_name] = _solve_precs(
            f"{name}/envs/{env_name}",
            version,
            download_dir,
            platform,
            channel_urls=env_config.get("channels", channel_urls),
            channels_remap=env_config.get("channels_remap", channels_remap),
            specs=env_config.get("specs", ()),
            exclude=env_config.get("exclude", exclude),
            menu_packages=env_config.get("menu_packages"),
            environment=env_config.get("environment"),
            environment_file=env_config.get("environment_file"),
            verbose=verbose,
            conda_exe=conda_exe,
            extra_env=True,
            input_dir=input_dir,
        )
    if dry_run:
        return None, None, None, None, None, None, None, None, None
    pc_recs, _urls, dists, has_conda = _fetch_precs(
        precs, download_dir, transmute_file_type=transmute_file_type
    )
    precs = _without_credentials(precs)
    all_pc_recs = pc_recs.copy()

    extra_envs_data = {}
    env_prefixes = {}  # Maps pc_rec -> "envs/<name>/" prefix for max path calculation
    for env_name, env_precs in extra_envs_precs.items():
        env_pc_recs, env_urls, env_dists, _ = _fetch_precs(
            env_precs, download_dir, transmute_file_type=transmute_file_type
        )
        extra_envs_data[env_name] = {
            "_urls": env_urls,
            "_dists": env_dists,
            "_records": _without_credentials(env_precs),
        }
        env_prefix = f"envs/{env_name}/"
        for pc_rec in env_pc_recs:
            existing_prefix = env_prefixes.get(pc_rec, "")
            if len(env_prefix) > len(existing_prefix):
                env_prefixes[pc_rec] = env_prefix
        all_pc_recs += env_pc_recs

    duplicate_files = "warn" if ignore_duplicate_files else "error"
    if extra_envs_data:  # this can cause false positives
        logger.info("Skipping duplicate files checks because `extra_envs` in use")
        duplicate_files = "skip"

    all_pc_recs = list({rec: None for rec in all_pc_recs})  # deduplicate
    # Pass all_pc_recs (base + extra_envs) to check_duplicates_files:
    # - When extra_envs exists, duplicate_files="skip" so only sizes and max path are computed
    # - When no extra_envs, all_pc_recs == pc_recs
    # - env_prefixes dict ensures max path accounts for "envs/<name>/" prefix in extra_envs
    approx_tarballs_size, approx_pkgs_size, max_relative_path_length = check_duplicates_files(
        all_pc_recs, platform, duplicate_files=duplicate_files, env_prefixes=env_prefixes
    )

    return (
        all_pc_recs,
        precs,
        _urls,
        dists,
        approx_tarballs_size,
        approx_pkgs_size,
        has_conda,
        extra_envs_data,
        max_relative_path_length,
    )


def main(info, verbose=True, dry_run=False, conda_exe: Path | None = None):
    name = info["name"]
    input_dir = info["_input_dir"]
    version = info["version"]
    download_dir = info["_download_dir"]
    platform = info["_platform"]
    channel_urls = all_channel_urls(info.get("channels", ()), subdirs=[platform, "noarch"])
    channels_remap = info.get("channels_remap", ())
    specs = info.get("specs", ())
    exclude = info.get("exclude", ())
    menu_packages = info.get("menu_packages")
    ignore_duplicate_files = info.get("ignore_duplicate_files", True)
    environment = info.get("environment", None)
    environment_file = info.get("environment_file", None)
    transmute_file_type = info.get("transmute_file_type", "")
    extra_envs = info.get("extra_envs", {})
    check_path_spaces = info.get("check_path_spaces", True)
    if "has_windows_subcommand" in info.get("_conda_exe", {}):
        base_needs_python = not info["_conda_exe"]["has_windows_subcommand"]
    else:
        base_needs_python = False

    if not channel_urls and not channels_remap and not (environment or environment_file):
        sys.exit("Error: at least one entry in 'channels' or 'channels_remap' is required")

    # We need to preserve the configuration for proxy servers and ssl, otherwise if constructor is
    # running in a host that sits behind proxy (usually in a company / corporate environment) it
    # will have this settings reset with the call to conda_replace_context_default
    # We can pass ssl_verify via env var, but proxy_servers is a mapping so we need to do it by hand
    # See: https://github.com/conda/constructor/issues/304
    proxy_servers = conda_context.proxy_servers
    _ssl_verify = conda_context.ssl_verify
    with env_vars(
        {
            "CONDA_PKGS_DIRS": download_dir,
            "CONDA_SSL_VERIFY": str(conda_context.ssl_verify),
        },
        conda_replace_context_default,
    ):
        # Restoring the state for "proxy_servers" to what it was before
        conda_context.proxy_servers = proxy_servers
        assert conda_context.ssl_verify == _ssl_verify
        assert conda_context.pkgs_dirs and conda_context.pkgs_dirs[0] == download_dir

        (
            pkg_records,
            _base_env_records,
            _base_env_urls,
            _base_env_dists,
            approx_tarballs_size,
            approx_pkgs_size,
            has_conda,
            extra_envs_info,
            max_relative_path_length,
        ) = _main(
            name,
            version,
            download_dir,
            platform,
            channel_urls,
            channels_remap,
            specs,
            exclude,
            menu_packages,
            ignore_duplicate_files,
            environment,
            environment_file,
            verbose,
            dry_run,
            conda_exe,
            transmute_file_type,
            extra_envs,
            check_path_spaces,
            input_dir,
            base_needs_python,
        )

        if not dry_run:
            # The repodata of the channels is fetched here, while the channel
            # credentials are still available. The repodata is trimmed and its
            # URLs stripped, so that no credentials are exposed later.
            used_packages = set(_base_env_dists)
            for env_info in extra_envs_info.values():
                used_packages.update(env_info["_dists"])
            info["_repodata"] = _collect_repodata(info, used_packages)

    # channels and channels_remap are expected to be already existing in the
    # info dictionary as part of the input. The channel information at this stage
    # might have credentials in them. Remove them here to avoid leaking them in
    # the installer later in the process.
    for config in [info, *info.get("extra_envs", {}).values()]:
        strip_channel_credentials(config)
    info["_all_pkg_records"] = pkg_records  # full PackageRecord objects
    info["_urls"] = _base_env_urls  # needed to mock the repodata cache
    info["_dists"] = _base_env_dists  # needed to tell conda what to install
    info["_records"] = _base_env_records  # needed to generate optional lockfile
    info["_approx_tarballs_size"] = approx_tarballs_size
    info["_approx_pkgs_size"] = approx_pkgs_size
    info["_has_conda"] = has_conda
    # contains {env_name: [_dists, _urls, _records]} for each extra environment
    info["_extra_envs_info"] = extra_envs_info
    info["_max_relative_path_length"] = max_relative_path_length

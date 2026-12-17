"""
Collects all imports needed from conda in a single module. If something
from conda is needed elsewhere in the code, it needs to be imported here
first. Then the other module can import from this one.
"""

import datetime
import json
import os
import sys
from copy import deepcopy
from os.path import join

from conda.gateways.disk import mkdir_p_sudo_safe

from constructor.utils import hash_files, remove_credentials

NAV_APPS = [
    "glueviz",
    "jupyterlab",
    "notebook",
    "orange3",
    "qtconsole",
    "rstudio",
    "spyder",
    "vscode",
]
SUPPORTED_PLATFORMS = [
    "linux-64",
    "linux-aarch64",
    "linux-ppc64le",
    "linux-s390x",
    "linux-riscv64",
    "win-64",
    "win-arm64",
    "osx-64",
    "osx-arm64",
]

try:
    from conda import __version__ as CONDA_INTERFACE_VERSION  # noqa

    conda_interface_type = "conda"
except ImportError:
    raise RuntimeError(
        "Conda must be installed for python interpreter\nwith sys.prefix: %s" % sys.prefix
    )

if conda_interface_type == "conda":
    # This import path has been stable since 2016

    from conda.api import SubdirData  # noqa
    from conda.base.context import context as _conda_context
    from conda.base.context import locate_prefix_by_name as _locate_prefix_by_name
    from conda.base.context import replace_context_default as _conda_replace_context_default
    from conda.common.url import remove_auth as _remove_auth
    from conda.common.url import split_anaconda_token as _split_anaconda_token
    from conda.core.package_cache_data import PackageCacheData as _PackageCacheData
    from conda.core.package_cache_data import ProgressiveFetchExtract as _ProgressiveFetchExtract
    from conda.core.prefix_data import PrefixData as _PrefixData
    from conda.core.subdir_data import SubdirData as _SubdirData
    from conda.exports import MatchSpec as _MatchSpec
    from conda.exports import default_prefix as _default_prefix
    from conda.exports import download as _download
    from conda.gateways.disk.read import read_paths_json as _read_paths_json
    from conda.models.channel import all_channel_urls as _all_channel_urls, Channel
    from conda.models.dist import Dist as _Dist
    from conda.models.prefix_graph import PrefixGraph as _PrefixGraph
    from conda.models.version import VersionOrder  # noqa

    try:
        from conda.models.records import PackageCacheRecord as _PackageCacheRecord
    except ImportError:
        from conda.models.package_cache_record import PackageCacheRecord as _PackageCacheRecord
    try:
        from conda.base.context import context

        _Solver = context.plugin_manager.get_cached_solver_backend()
    except (ImportError, AttributeError):
        from conda.core.solve import Solver as _Solver

    # used by fcp.py
    PackageCacheData = _PackageCacheData
    PrefixGraph = _PrefixGraph
    ProgressiveFetchExtract = _ProgressiveFetchExtract
    Solver, read_paths_json = _Solver, _read_paths_json
    all_channel_urls = _all_channel_urls
    conda_context = _conda_context
    conda_replace_context_default = _conda_replace_context_default
    download, PackageCacheRecord = _download, _PackageCacheRecord
    locate_prefix_by_name = _locate_prefix_by_name
    remove_auth, split_anaconda_token = _remove_auth, _split_anaconda_token

    # used by preconda.py
    Dist, MatchSpec, PrefixData, default_prefix = _Dist, _MatchSpec, _PrefixData, _default_prefix

    cc_platform = conda_context.subdir

    from conda.exports import cache_fn_url as _cache_fn_url

    distro = None
    if sys.platform.startswith("linux"):
        try:
            import distro  # noqa: F401  # re-exported for use in preconda.py
        except ImportError:
            pass

    def get_repodata(url):
        subdir_data = _SubdirData(Channel(url))
        raw_repodata_str, _ = subdir_data.repo_fetch.fetch_latest()

        # noarch-only repos are valid. if the native subdir is not present,
        # we might get an empty repodata back. In that case, we need to add the minimal
        # info to make it valid for the rest of constructor.
        if not raw_repodata_str or raw_repodata_str == r"{}":
            full_repodata = {
                "_url": url,
                "info": {"subdir": url.rstrip("/").split("/")[-1]},
                "packages": {},
                "packages.conda": {},
                "removed": [],
            }
        elif isinstance(raw_repodata_str, dict):
            # conda 26.x+ may return an already-parsed dict from fetch_latest()
            full_repodata = raw_repodata_str
        else:
            full_repodata = json.loads(raw_repodata_str)

        return full_repodata

    def trim_repodata(full_repodata, used_packages, info):
        """Return the part of ``full_repodata`` that the installer needs."""
        used_repodata = {
            k: full_repodata[k]
            for k in set(full_repodata.keys()) - {"packages", "packages.conda", "removed"}
        }
        used_repodata["packages.conda"] = {}
        used_repodata["removed"] = []
        used_repodata["packages"] = {
            k: v for k, v in full_repodata["packages"].items() if v["name"] in NAV_APPS
        }

        # Minify the included repodata
        for package in used_packages:
            key = "packages.conda" if package.endswith(".conda") else "packages"
            if package in full_repodata.get(key, {}):
                used_repodata[key][package] = deepcopy(full_repodata[key][package])
                continue
            # If we're transcoding packages, fix-up the metadata
            if package.endswith(".conda"):
                original_package = package[: -len(".conda")] + ".tar.bz2"
                original_key = "packages"
            elif package.endswith(".tar.bz2"):
                original_package = package[: -len(".tar.bz2")] + ".conda"
                original_key = "packages.conda"
            else:
                raise NotImplementedError("Package type is unknown for: %s" % package)
            if original_package in full_repodata.get(original_key, {}):
                data = deepcopy(full_repodata[original_key][original_package])
                pkg_fn = join(info["_download_dir"], package)
                data["size"] = os.stat(pkg_fn).st_size
                hashes = hash_files([pkg_fn], ["sha256", "md5"])
                data["sha256"] = hashes["sha256"]
                data["md5"] = hashes["md5"]
                used_repodata[key][package] = data

        # The cache metadata may reference the channel with its credentials:
        # conda stores the URL it fetched the repodata from, and it can be a
        # token-protected one. The other metadata (the HTTP headers of the
        # response) does not carry credentials.
        if used_repodata.get("_url"):
            used_repodata["_url"] = remove_credentials(used_repodata["_url"])
        for packages in (used_repodata["packages"], used_repodata["packages.conda"]):
            for data in packages.values():
                if data.get("url"):
                    data["url"] = remove_credentials(data["url"])

        return used_repodata

    def write_repodata(cache_dir, url, used_repodata):
        # Avoid mutating the input dict
        write_repodata = used_repodata.copy()

        # In conda <23.1, the first line of the JSON should contain cache metadata
        # Choose an arbitrary old, expired date, so that conda will want to
        # immediately update it when not being run in offline mode
        repodata_url = write_repodata.pop("_url", url).rstrip("/")
        write_repodata.pop("_mod", None)
        repodata = json.dumps(write_repodata, indent=2)
        mod_time = "Mon, 07 Jan 2019 15:22:15 GMT"
        repodata_header = json.dumps(
            {
                "_mod": mod_time,
                "_url": repodata_url,
            }
        )
        repodata = repodata_header[:-1] + "," + repodata[1:]
        repodata_filepath = join(cache_dir, _cache_fn_url(repodata_url))
        with open(repodata_filepath, "w") as fh:
            fh.write(repodata)

        # set the modification time to mod_time. needed for mamba
        mod_time_datetime = datetime.datetime.strptime(mod_time, "%a, %d %b %Y %H:%M:%S %Z")
        mod_time_s = int(mod_time_datetime.timestamp())
        os.utime(repodata_filepath, times=(mod_time_s, mod_time_s))

        # TODO: write the state.json file, for conda >23.1
        # Maybe it's not needed anymore.

    def write_cache_dir():
        cache_dir = join(PackageCacheData.first_writable().pkgs_dir, "cache")
        mkdir_p_sudo_safe(cache_dir)
        return cache_dir

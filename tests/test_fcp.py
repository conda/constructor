from __future__ import annotations

import json
from contextlib import nullcontext

import pytest
from conda.models.records import PackageRecord

from constructor.conda_interface import PackageCacheRecord
from constructor.fcp import (
    _fetch_precs,
    _select_fetched_records,
    check_duplicates,
    check_duplicates_files,
    exclude_packages,
)
from constructor.fcp import main as fcp_main


class GenericObject:
    """We use this for testing the check_duplicates function"""

    def __init__(self, name):
        self.name = name
        self.fn = "filename.txt"

    def __eq__(self, other):
        return self.name == other.name


@pytest.mark.parametrize(
    "values,expected_fails",
    (
        ((GenericObject("NameOne"), GenericObject("NameTwo"), GenericObject("NameTwo")), 1),
        ((GenericObject("NameOne"), GenericObject("NameTwo")), 0),
        ((GenericObject("NameOne"), GenericObject("NameTwo"), GenericObject("NameThree")), 0),
    ),
)
def test_check_duplicates(values: tuple[..., GenericObject], expected_fails: int):
    if expected_fails:
        context = pytest.raises(SystemExit)
    else:
        context = nullcontext()

    with context:
        check_duplicates(values)


@pytest.mark.parametrize(
    "values,expected_value",
    (
        (
            (
                (GenericObject("NameOne"), GenericObject("NameTwo"), GenericObject("NameThree")),
                ("NameThree",),
            ),
            [GenericObject("NameOne"), GenericObject("NameTwo")],
        ),
        (
            (
                (GenericObject("NameOne"), GenericObject("NameTwo"), GenericObject("NameThree")),
                ("Not in list",),
            ),
            False,
        ),
    ),
)
def test_exclude_packages(values: tuple[..., GenericObject], expected_value):
    if expected_value is False:
        context = pytest.raises(SystemExit)
    else:
        context = nullcontext()

    with context:
        packages = exclude_packages(*values)
        assert packages == expected_value


class MockPathData:
    """Represents a file path entry."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.size_in_bytes = 1  # must be non-zero to avoid filesystem access


class MockPathsJson:
    """Wraps a list of MockPathData entries."""

    def __init__(self, paths: list[str]) -> None:
        self.paths = [MockPathData(p) for p in paths]


class MockPackageCacheRecord:
    """Represents a package record."""

    def __init__(self, fn: str, extracted_package_dir: str, paths: list[str]) -> None:
        self.fn = fn
        self.extracted_package_dir = extracted_package_dir
        self._paths = paths

    def get(self, key: str, default: object = None) -> object:
        return default


def test_check_duplicates_files_returns_max_path_length(mocker):
    """Verify function returns max path length as third tuple element."""
    pc_rec1 = MockPackageCacheRecord(
        fn="pkg1-1.0.tar.bz2",
        extracted_package_dir="/cache/pkg1",  # basename "pkg1" (4)
        paths=["lib/short.py"],  # 12 chars
    )
    pc_rec2 = MockPackageCacheRecord(
        fn="pkg2-1.0.tar.bz2",
        extracted_package_dir="/cache/pkg2",  # basename "pkg2" (4)
        paths=["lib/python3.10/site-packages/longer.py"],  # 38 chars
    )

    def read_paths_side_effect(extracted_dir):
        if extracted_dir == "/cache/pkg1":
            return MockPathsJson(pc_rec1._paths)
        return MockPathsJson(pc_rec2._paths)

    mock_read_paths = mocker.patch("constructor.fcp.read_paths_json")
    mock_read_paths.side_effect = read_paths_side_effect

    result = check_duplicates_files([pc_rec1, pc_rec2], "win-64", duplicate_files="skip")

    assert len(result) == 3
    _, _, max_path_len = result
    # Longest is the pkgs-cache path for pkg2:
    # "pkgs/" (5) + "pkg2" (4) + "/" (1) + 38 = 48
    assert max_path_len == 48


def test_check_duplicates_files_accounts_for_pkgs_cache_path(mocker):
    """Max path length must account for the pkgs\\<pkgdir>\\ extraction prefix.

    Conda extracts each package into $INSTDIR\\pkgs\\<name-version-build>\\ before
    linking files to their final location. That intermediate path is longer than
    the final linked path and is what actually overflows MAX_PATH.
    """
    pc_rec = MockPackageCacheRecord(
        fn="madeuppkg-1.2.3.tar.bz2",
        # basename is the folder name used inside $INSTDIR\pkgs\
        extracted_package_dir="/cache/madeuppkg-1.2.3-h4567890_0",  # basename: 24 chars
        paths=["lib/x.py"],  # 8 chars, final linked path in base env
    )

    mock_read_paths = mocker.patch("constructor.fcp.read_paths_json")
    mock_read_paths.return_value = MockPathsJson(pc_rec._paths)

    result = check_duplicates_files([pc_rec], "win-64", duplicate_files="skip")

    # "pkgs/" (5) + "madeuppkg-1.2.3-h4567890_0" (26) + "/" (1) + "lib/x.py" (8) = 40
    assert result[2] == 40


def test_check_duplicates_files_long_env_name_beats_pkgs_path(mocker):
    """A long extra_envs name can make the linked path exceed the pkgs-cache path.

    The extraction path (pkgs/<pkgdir>/) and the final linked path
    (envs/<envname>/) are independent; whichever is longer for a given file must
    win. Here the env name is long enough that the linked path dominates.
    """
    pc_rec = MockPackageCacheRecord(
        fn="p-1.tar.bz2",
        extracted_package_dir="/cache/p-1-0",  # short basename "p-1-0" (5)
        paths=["lib/x.py"],  # 8 chars
    )

    mock_read_paths = mocker.patch("constructor.fcp.read_paths_json")
    mock_read_paths.return_value = MockPathsJson(pc_rec._paths)

    env_prefixes = {pc_rec: "envs/a-very-long-environment-name/"}  # 34 chars
    result = check_duplicates_files(
        [pc_rec], "win-64", duplicate_files="skip", env_prefixes=env_prefixes
    )

    # linked: "envs/a-very-long-environment-name/" (34) + "lib/x.py" (8) = 42
    # pkgs:   "pkgs/" (5) + "p-1-0" (5) + "/" (1) + "lib/x.py" (8) = 19
    # max is the linked path
    assert result[2] == 42


def test_check_duplicates_files_empty_packages(mocker):
    """Verify returns 0 when no packages provided."""
    mock_read_paths = mocker.patch("constructor.fcp.read_paths_json")

    result = check_duplicates_files([], "win-64", duplicate_files="skip")

    assert len(result) == 3
    assert result[2] == 0
    mock_read_paths.assert_not_called()


def test_check_duplicates_files_with_env_prefixes(mocker):
    """Verify env_prefixes adds prefix length to max path calculation."""
    pc_rec_base = MockPackageCacheRecord(
        fn="base-pkg-1.0.tar.bz2",
        extracted_package_dir="/cache/base-pkg",
        paths=["lib/short.py"],  # 12 chars, no prefix -> 12
    )
    pc_rec_env = MockPackageCacheRecord(
        fn="env-pkg-1.0.tar.bz2",
        extracted_package_dir="/cache/env-pkg",
        paths=["lib/short.py"],  # 12 chars, with "envs/myenv/" prefix (11) -> 23
    )

    def read_paths_side_effect(extracted_dir):
        if extracted_dir == "/cache/base-pkg":
            return MockPathsJson(pc_rec_base._paths)
        return MockPathsJson(pc_rec_env._paths)

    mock_read_paths = mocker.patch("constructor.fcp.read_paths_json")
    mock_read_paths.side_effect = read_paths_side_effect

    env_prefixes = {pc_rec_env: "envs/myenv/"}
    result = check_duplicates_files(
        [pc_rec_base, pc_rec_env], "win-64", duplicate_files="skip", env_prefixes=env_prefixes
    )

    assert len(result) == 3
    _, _, max_path_len = result
    # The pkgs-cache extraction path dominates the final linked path:
    # base-pkg: "pkgs/" (5) + "base-pkg" (8) + "/" (1) + "lib/short.py" (12) = 26
    # env-pkg:  "pkgs/" (5) + "env-pkg" (7) + "/" (1) + "lib/short.py" (12) = 25
    #           (final linked path "envs/myenv/" (11) + 12 = 23 is shorter)
    assert max_path_len == 26


def test_check_duplicates_files_env_prefix_normalizes_trailing_slash(mocker):
    """Verify env_prefixes without trailing slash are normalized."""
    pc_rec = MockPackageCacheRecord(
        fn="pkg-1.0.tar.bz2",
        extracted_package_dir="/cache/pkg",
        paths=["lib/file.py"],  # 11 chars
    )

    mock_read_paths = mocker.patch("constructor.fcp.read_paths_json")
    mock_read_paths.return_value = MockPathsJson(pc_rec._paths)

    # Missing trailing slash should be normalized (not raise error)
    env_prefixes = {pc_rec: "envs/myenv"}  # 10 chars, will become 11 with trailing /
    result = check_duplicates_files(
        [pc_rec], "win-64", duplicate_files="skip", env_prefixes=env_prefixes
    )

    # "envs/myenv/" (11) + "lib/file.py" (11) = 22
    assert result[2] == 22


def _to_plain(value: object) -> object:
    if hasattr(value, "dump"):
        return value.dump()
    if isinstance(value, dict):
        return {key: _to_plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_plain(item) for item in value]
    return value


@pytest.mark.parametrize(
    "channel",
    (
        "https://user:secret@repo.example.com/channel",
        "https://repo.example.com/t/secret/channel",
    ),
)
def test_main_info_has_no_credentials(tmp_path, mocker, channel):
    """Values added to ``info`` by ``fcp.main`` must not contain channel credentials."""
    platform = "linux-64"

    def make_records(name):
        fn = f"{name}-1.0-0.tar.bz2"
        prec = PackageRecord(
            name=name,
            version="1.0",
            build="0",
            build_number=0,
            channel=channel,
            subdir=platform,
            fn=fn,
            url=f"{channel}/{platform}/{fn}",
            md5="0" * 32,
        )
        pc_rec = PackageCacheRecord.from_objects(
            prec,
            package_tarball_full_path=str(tmp_path / fn),
            extracted_package_dir=str(tmp_path / fn[: -len(".tar.bz2")]),
        )
        return prec, pc_rec

    records = dict(make_records(name) for name in ("conda", "extra"))
    mocker.patch(
        "constructor.fcp._solve_precs",
        side_effect=lambda name, *args, **kwargs: [
            next(
                prec for prec in records if prec.name == ("extra" if "/envs/" in name else "conda")
            )
        ],
    )
    mocker.patch("constructor.fcp._fetch", side_effect=lambda _, precs: [records[p] for p in precs])
    mocker.patch("constructor.fcp.check_duplicates_files", return_value=(0, 0, 0))
    mocker.patch(
        "constructor.fcp.get_repodata",
        return_value={"packages": {}, "packages.conda": {}, "removed": []},
    )

    info = {
        "name": "test",
        "version": "1.0",
        "channels": [channel],
        "extra_envs": {"extra": {"specs": ["extra"]}},
        "_input_dir": str(tmp_path),
        "_download_dir": str(tmp_path),
        "_platform": platform,
    }
    fcp_main(info)

    leaked = sorted(
        key for key in set(info) if "secret" in json.dumps(_to_plain(info[key]), default=str)
    )
    assert not leaked


def test_fetch_precs_updates_urls_for_transmuted_package(tmp_path, mocker):
    """The URL and hash must identify the transmuted archive in the installer."""
    fn = "tzdata-2022f-h191b570_0.tar.bz2"
    transmuted_fn = "tzdata-2022f-h191b570_0.conda"
    prec = PackageRecord(
        name="tzdata",
        version="2022f",
        build="h191b570_0",
        build_number=0,
        channel="https://example.com/channel",
        subdir="noarch",
        fn=fn,
        url=f"https://example.com/channel/noarch/{fn}",
        md5="0" * 32,
    )
    pc_rec = PackageCacheRecord.from_objects(
        prec,
        package_tarball_full_path=str(tmp_path / fn),
        extracted_package_dir=str(tmp_path / fn[: -len(".tar.bz2")]),
    )
    mocker.patch("constructor.fcp._fetch", return_value=[pc_rec])
    mocker.patch("constructor.fcp.hash_files", return_value={"md5": "1" * 32})
    mocker.patch("constructor.fcp.os.path.exists", return_value=False)

    _, urls, dists, _ = _fetch_precs([prec], str(tmp_path), transmute_file_type=".conda")

    assert dists == [transmuted_fn]
    assert urls == [(f"https://example.com/channel/noarch/{transmuted_fn}", "1" * 32)]


def test_select_fetched_records_returns_only_solved_channel():
    """The constructor cache is shared; records from other channels must not leak in."""
    fn = "tzdata-2026e-h5d301ff_0.conda"
    kwargs = dict(
        name="tzdata",
        version="2026e",
        build="h5d301ff_0",
        build_number=0,
        subdir="noarch",
        fn=fn,
        md5="0" * 32,
    )
    prec = PackageRecord(
        channel="https://example.com/t/tk-secret/chan",
        url=f"https://example.com/t/tk-secret/chan/noarch/{fn}",
        **kwargs,
    )
    # the cache holds the same package downloaded from another channel
    foreign = PackageRecord(
        channel="https://conda.anaconda.org/conda-forge",
        url=f"https://conda.anaconda.org/conda-forge/noarch/{fn}",
        **kwargs,
    )
    token_masked = PackageRecord(
        channel="https://example.com/chan",
        url=f"https://example.com/t/<TOKEN>/chan/noarch/{fn}",
        **kwargs,
    )
    selected = _select_fetched_records([foreign, token_masked], [prec])
    assert [record.url for record in selected] == [token_masked.url]


def test_select_fetched_records_falls_back_to_fn():
    fn = "tzdata-2026e-h5d301ff_0.conda"
    kwargs = dict(
        name="tzdata",
        version="2026e",
        build="h5d301ff_0",
        build_number=0,
        subdir="noarch",
        fn=fn,
        md5="0" * 32,
    )
    prec = PackageRecord(channel="https://example.com/chan", url=None, **kwargs)
    record = PackageRecord(
        channel="https://conda.anaconda.org/conda-forge",
        url=f"https://conda.anaconda.org/conda-forge/noarch/{fn}",
        **kwargs,
    )
    assert _select_fetched_records([record], [prec]) == [record]

import json
import sys

import pytest

from constructor import preconda
from constructor.preconda import (
    system_info,
    write_condarc,
    write_files,
    write_repodata_record,
)

CLEAN_URL = "https://repo.example.com/main/linux-64/foo-1.0-0.conda"
MD5 = "0123456789abcdef0123456789abcdef"

credential_urls = pytest.mark.parametrize(
    "url",
    [
        CLEAN_URL,
        "https://user:secret@repo.example.com/main/linux-64/foo-1.0-0.conda",
        "https://repo.example.com/t/tk-abc123/main/linux-64/foo-1.0-0.conda",
        "https://user:secret@repo.example.com/t/tk-abc123/main/linux-64/foo-1.0-0.conda",
    ],
    ids=["clean", "basic-auth", "token", "basic-auth-and-token"],
)


def test_write_condarc_with_condarc_dict(tmp_path):
    """Test that write_condarc creates .condarc file when condarc is a dict."""
    info = {"condarc": {"channels": ["conda-forge"], "ssl_verify": False}}
    write_condarc(info, str(tmp_path))

    condarc_file = tmp_path / ".condarc"
    assert condarc_file.exists()
    content = condarc_file.read_text()
    assert "channels:" in content
    assert "conda-forge" in content
    assert "ssl_verify:" in content


def test_write_condarc_with_condarc_string(tmp_path):
    """Test that write_condarc creates .condarc file when condarc is a string."""
    info = {"condarc": "channels:\n  - my-channel\nssl_verify: false\n"}
    write_condarc(info, str(tmp_path))

    condarc_file = tmp_path / ".condarc"
    assert condarc_file.exists()
    content = condarc_file.read_text()
    assert "channels:" in content
    assert "my-channel" in content
    assert "ssl_verify:" in content


def test_write_condarc_with_write_condarc_flag(tmp_path):
    """Test legacy write_condarc=True approach."""
    info = {
        "write_condarc": True,
        "channels": ["defaults"],
    }
    write_condarc(info, str(tmp_path))

    condarc_file = tmp_path / ".condarc"
    assert condarc_file.exists()
    assert "defaults" in condarc_file.read_text()


def test_write_condarc_no_content_no_file(tmp_path):
    """Test that write_condarc does nothing when no condarc is configured."""
    info = {}
    write_condarc(info, str(tmp_path))

    condarc_file = tmp_path / ".condarc"
    assert not condarc_file.exists()


def test_write_condarc_write_condarc_without_channels(tmp_path):
    """Test that write_condarc does nothing when write_condarc=True but no channels."""
    info = {"write_condarc": True}
    write_condarc(info, str(tmp_path))

    condarc_file = tmp_path / ".condarc"
    assert not condarc_file.exists()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux-only distro info")
def test_system_info_includes_linux_distro():
    """system_info() should report actual distro info on Linux. Previously conda_distro was imported from
    the now-removed conda._vendor.distro, so the import silently failed and
    'extra' was never set (see GitHub issue 1315)."""
    import distro

    info = system_info()

    assert info["extra"] == (distro.id(), distro.version(), distro.codename())


@credential_urls
def test_write_repodata_record_strips_credentials(tmp_path, url):
    """Ensure that credentials are always stripped from repodata_record.json"""
    download_dir = tmp_path / "download"
    record_dir = download_dir / "foo-1.0-0" / "info"
    record_dir.mkdir(parents=True)
    channel = url.rsplit("/", 2)[0]
    (record_dir / "repodata_record.json").write_text(json.dumps({"url": url, "channel": channel}))
    info = {"_dists": ["foo-1.0-0.conda"], "_download_dir": str(download_dir)}
    dst_dir = tmp_path / "pkgs"

    write_repodata_record(info, str(dst_dir))

    record = json.loads((dst_dir / "foo-1.0-0" / "info" / "repodata_record.json").read_text())
    assert record["url"] == CLEAN_URL
    assert record["channel"] == "https://repo.example.com/main"


@credential_urls
def test_write_files_urls_strips_credentials(tmp_path, mocker, url):
    """Ensure that credentials are always stripped from urls and urls.txt"""
    # Avoid network access and the download dir; only the urls files matter here.
    mocker.patch.object(preconda, "write_index_cache")
    mocker.patch.object(preconda, "write_repodata_record")
    info = {
        "name": "test",
        "version": "1.0",
        "_platform": "linux-64",
        "_urls": [(url, MD5)],
        "_dists": ["foo-1.0-0.conda"],
    }

    write_files(info, str(tmp_path))

    assert (tmp_path / "pkgs" / "urls").read_text() == f"{CLEAN_URL}#{MD5}\n"
    assert (tmp_path / "pkgs" / "urls.txt").read_text() == f"{CLEAN_URL}\n"


def test_write_repodata_record_uses_remapped_transmuted_package(tmp_path):
    """The cache record must describe the archive included in the installer."""
    download_dir = tmp_path / "download"
    record_dir = download_dir / "tzdata-1.0-0" / "info"
    record_dir.mkdir(parents=True)
    original_url = "http://127.0.0.1:8765/chan/noarch/tzdata-1.0-0.tar.bz2"
    record = {
        "url": original_url,
        "channel": "http://127.0.0.1:8765/chan/noarch",
        "fn": "tzdata-1.0-0.tar.bz2",
    }
    (record_dir / "repodata_record.json").write_text(json.dumps(record))
    archive = download_dir / "tzdata-1.0-0.conda"
    archive.write_bytes(b"transmuted package")
    info = {
        "_dists": ["tzdata-1.0-0.conda"],
        "_download_dir": str(download_dir),
        "channels_remap": [
            {
                "src": "http://127.0.0.1:8765/chan",
                "dest": "http://127.0.0.1:8765/mirror/chan",
            }
        ],
    }

    write_repodata_record(info, str(tmp_path / "pkgs"))

    written = json.loads(
        (tmp_path / "pkgs" / "tzdata-1.0-0" / "info" / "repodata_record.json").read_text()
    )
    assert written["fn"] == "tzdata-1.0-0.conda"
    assert written["url"] == ("http://127.0.0.1:8765/mirror/chan/noarch/tzdata-1.0-0.conda")
    assert written["channel"] == "http://127.0.0.1:8765/mirror/chan/noarch"
    assert written["size"] == archive.stat().st_size
    assert written["md5"] != record.get("md5")


@pytest.mark.parametrize(
    ("original_fn", "cached_fn", "cached_loc"),
    [
        ("tzdata-1.0-0.tar.bz2", "tzdata-1.0-0.conda", "packages.conda"),
        ("tzdata-1.0-0.conda", "tzdata-1.0-0.tar.bz2", "packages"),
    ],
)
def test_write_index_cache_remapped_transmuted_package(
    tmp_path, original_fn, cached_fn, cached_loc
):
    """A transmuted package must be copied to the remapped channel under its new name."""
    src = "file:///tmp/channel"
    dst = "https://mirror.example.com/main"
    info = {
        "_platform": "linux-64",
        "channels_remap": [{"src": src, "dest": dst}],
        "_urls": [(f"{src}/noarch/{original_fn}", MD5)],
        "_dists": [cached_fn],
        "_repodata": {
            f"{src}/noarch": {
                "_url": f"{src}/noarch",
                "info": {"subdir": "noarch"},
                "packages": {},
                "packages.conda": {},
                "removed": [],
            }
        },
    }
    info["_repodata"][f"{src}/noarch"][cached_loc][cached_fn] = {"name": "tzdata"}

    preconda.write_index_cache(info, str(tmp_path))

    cache_files = list((tmp_path / "cache").glob("*.json"))
    assert len(cache_files) == 1
    cache = json.loads(cache_files[0].read_text())
    assert cache[cached_loc] == {cached_fn: {"name": "tzdata"}}
    other_loc = "packages" if cached_loc == "packages.conda" else "packages.conda"
    assert cache[other_loc] == {}


def test_write_repodata_record_masked_token_url(tmp_path):
    """conda 26.11 masks tokens as '<TOKEN>' in repodata_record.json; that must not crash.

    See conda/constructor#1428. The anaconda-token segment in the URL must be
    removed without corrupting the remaining URL.
    """
    download_dir = tmp_path / "download"
    record_dir = download_dir / "foo-1.0-0" / "info"
    record_dir.mkdir(parents=True)
    url = "http://127.0.0.1:8765/t/<TOKEN>/chan/noarch/foo-1.0-0.conda"
    channel = "http://127.0.0.1:8765/t/<TOKEN>/chan"
    (record_dir / "repodata_record.json").write_text(json.dumps({"url": url, "channel": channel}))
    info = {"_dists": ["foo-1.0-0.conda"], "_download_dir": str(download_dir)}
    dst_dir = tmp_path / "pkgs"

    write_repodata_record(info, str(dst_dir))

    record = json.loads((dst_dir / "foo-1.0-0" / "info" / "repodata_record.json").read_text())
    assert record["url"] == "http://127.0.0.1:8765/chan/noarch/foo-1.0-0.conda"
    assert record["channel"] == "http://127.0.0.1:8765/chan"


def test_trim_repodata_strips_credentials_from_metadata(tmp_path):
    """The repodata cache metadata may reference the channel with its credentials.

    Only the URL is stripped, the other metadata (the HTTP headers of the
    response) is kept as it is.
    """
    from constructor.conda_interface import trim_repodata

    full_repodata = {
        "_url": "https://repo.example.com/t/tk-secret/main/noarch",
        "_mod": "Mon, 07 Jan 2019 15:22:15 GMT",
        "_etag": '"83832fb57d1847192eced1bedf1b6a5e"',
        "_cache_control": "public, max-age=1200",
        "info": {"subdir": "noarch"},
        "packages": {
            # only the applications are kept in the trimmed repodata
            "notebook-1.0-0.tar.bz2": {
                "name": "notebook",
                "url": "https://repo.example.com/t/tk-secret/main/noarch/notebook-1.0-0.tar.bz2",
            },
        },
        "packages.conda": {
            "bar-1.0-0.conda": {
                "name": "bar",
                "url": "https://repo.example.com/t/tk-secret/main/noarch/bar-1.0-0.conda",
            },
        },
        "removed": [],
    }

    trimmed = trim_repodata(full_repodata, ["bar-1.0-0.conda"], {"_download_dir": str(tmp_path)})

    assert trimmed["_url"] == "https://repo.example.com/main/noarch"
    assert trimmed["_mod"] == "Mon, 07 Jan 2019 15:22:15 GMT"
    assert trimmed["_etag"] == '"83832fb57d1847192eced1bedf1b6a5e"'
    assert trimmed["_cache_control"] == "public, max-age=1200"
    assert trimmed["packages"]["notebook-1.0-0.tar.bz2"]["url"] == (
        "https://repo.example.com/main/noarch/notebook-1.0-0.tar.bz2"
    )
    assert trimmed["packages.conda"]["bar-1.0-0.conda"]["url"] == (
        "https://repo.example.com/main/noarch/bar-1.0-0.conda"
    )


def test_repodata_is_fetched_with_credentials(tmp_path, mocker):
    """The repodata of the channels must be fetched while the channel credentials
    are available, otherwise the request hits a 404 (conda/constructor#1429).

    The collected repodata is keyed by the credential-free channel URL, so that
    no credentials are needed (nor stored) later on.
    """
    from conda.models.records import PackageRecord

    from constructor.conda_interface import PackageCacheRecord
    from constructor.fcp import main as fcp_main

    channel = "https://repo.example.com/t/tk-secret/main"
    platform = "linux-64"
    fn = "conda-1.0-0.conda"
    url = f"{channel}/{platform}/{fn}"

    prec = PackageRecord(
        name="conda",
        version="1.0",
        build="0",
        build_number=0,
        channel=channel,
        subdir=platform,
        fn=fn,
        url=url,
        md5="0" * 32,
    )
    pc_rec = PackageCacheRecord.from_objects(
        prec,
        package_tarball_full_path=str(tmp_path / fn),
        extracted_package_dir=str(tmp_path / fn[: -len(".conda")]),
    )

    mocker.patch("constructor.fcp._solve_precs", return_value=[prec])
    mocker.patch("constructor.fcp._fetch", return_value=[pc_rec])
    mocker.patch("constructor.fcp.check_duplicates_files", return_value=(0, 0, 0))

    fetched = []

    def fake_get_repodata(url):
        fetched.append(url)
        if "tk-secret" not in url:
            raise RuntimeError(f"repodata requested without token: {url}")
        return {
            "_url": url,
            "info": {"subdir": url.rstrip("/").rsplit("/", 1)[-1]},
            "packages": {},
            "packages.conda": {fn: {"name": "conda"}},
            "removed": [],
        }

    mocker.patch("constructor.fcp.get_repodata", side_effect=fake_get_repodata)

    info = {
        "name": "test",
        "version": "1.0",
        "channels": [channel],
        "_input_dir": str(tmp_path),
        "_download_dir": str(tmp_path),
        "_platform": platform,
    }
    fcp_main(info)

    assert any("tk-secret" in url for url in fetched)
    # the collected repodata is keyed by the credential-free channel URL
    assert set(info["_repodata"]) == {
        "https://repo.example.com/main/linux-64",
        "https://repo.example.com/main/noarch",
    }
    for repodata in info["_repodata"].values():
        assert "tk-secret" not in json.dumps(repodata)

    # the index cache is written from the collected repodata
    out_dir = tmp_path / "out"
    preconda.write_index_cache(info, str(out_dir))
    cache_files = list((out_dir / "cache").glob("*.json"))
    assert cache_files
    for cache_file in cache_files:
        assert "tk-secret" not in cache_file.read_text()

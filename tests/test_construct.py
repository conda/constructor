from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from constructor.conda_interface import SUPPORTED_PLATFORMS, cc_platform
from constructor.construct import ns_platform, select_lines
from constructor.construct import parse as construct_parse
from constructor.construct import render as construct_render
from constructor.construct import verify as construct_verify

if TYPE_CHECKING:
    from pathlib import Path


CONSTRUCT_YAML = """\
name: Installer
version: 1.0.0
specs:
  - python
  - miniforge_console_shortcut  # [win]
"""

CONSTRUCT_YAML_JINJA = """\
name: Installer
version: 1.0.0
specs:
  - python
{%- if os.environ.get("__CONSTRUCTOR_INCLUDE_CONDA__") %}
  - conda
{%- endif %}
"""

CONSTRUCY_YAML_BROKEN = """\
name: Installer
version: 1.0.0
specs
"""


@pytest.fixture
def construct_yaml_file(tmp_path: Path) -> str:
    file_path = tmp_path / "construct.yaml"
    file_path.write_text(CONSTRUCT_YAML)
    return str(file_path)


@pytest.fixture
def construct_yaml_file_jinja(tmp_path: Path) -> str:
    file_path = tmp_path / "construct.yaml"
    file_path.write_text(CONSTRUCT_YAML_JINJA)
    return str(file_path)


@pytest.mark.parametrize("platform", ("linux-64", "win-64"))
def test_render(platform: str, construct_yaml_file: Path):
    rendered = construct_render(construct_yaml_file, platform)
    rendered_lines = rendered.splitlines()
    expected = CONSTRUCT_YAML.splitlines()[:-1]
    if platform == "win-64":
        expected.append("  - miniforge_console_shortcut")
    assert rendered_lines == expected


@pytest.mark.parametrize("platform", ("linux-64", "win-64"))
def test_parse(platform: str, construct_yaml_file: Path):
    parsed = construct_parse(construct_yaml_file, platform)
    assert parsed["name"] == "Installer"
    assert parsed["version"] == "1.0.0"
    expected_specs = [
        "python",
        *(("miniforge_console_shortcut",) if platform == "win-64" else ()),
    ]
    assert parsed["specs"] == expected_specs


@pytest.mark.parametrize("include_conda", (True, False))
def test_render_jinja(
    include_conda: bool, construct_yaml_file_jinja: Path, monkeypatch: pytest.MonkeyPatch
):
    if include_conda:
        monkeypatch.setenv("__CONSTRUCTOR_INCLUDE_CONDA__", "1")
    rendered = construct_render(construct_yaml_file_jinja, cc_platform)
    rendered_lines = rendered.splitlines()
    expected = CONSTRUCT_YAML_JINJA.splitlines()[:-3]
    if include_conda:
        expected.append("  - conda")
    assert rendered_lines == expected


@pytest.mark.parametrize("include_conda", (True, False))
def test_parse_jinja(
    include_conda: bool, construct_yaml_file_jinja: Path, monkeypatch: pytest.MonkeyPatch
):
    if include_conda:
        monkeypatch.setenv("__CONSTRUCTOR_INCLUDE_CONDA__", "1")
    parsed = construct_parse(construct_yaml_file_jinja, cc_platform)
    assert parsed["name"] == "Installer"
    assert parsed["version"] == "1.0.0"
    expected_specs = [
        "python",
        *(("conda",) if include_conda else ()),
    ]
    assert parsed["specs"] == expected_specs


def test_parse_error(tmp_path):
    construct_yaml_file = tmp_path / "construct.yaml"
    construct_yaml_file.write_text(CONSTRUCY_YAML_BROKEN)
    with pytest.raises(SystemExit) as exc:
        construct_parse(construct_yaml_file, cc_platform)
    assert exc.value.code != 0
    assert "Unable to parse" in str(exc.getrepr())


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"conclusion_links": None, "uninstall_conclusion_text": None},
        {"conclusion_links": []},
        {"conclusion_links": [{"title": "Docs", "url": "https://example.com/[ProductName]"}]},
        {
            "conclusion_links": [
                {"title": f"Link {index}", "url": f"https://example.com/{index}"}
                for index in range(5)
            ]
        },
        {"conclusion_links": [{"title": "Local guide", "url": "file:///C:/guide.html"}]},
        {"uninstall_conclusion_text": "[ProductName] has been removed.\nThank you."},
        {"uninstall_conclusion_text": ""},
    ],
)
def test_verify_completion_options(options):
    construct_verify({"name": "Installer", "version": "1.0.0", **options})


@pytest.mark.parametrize(
    "links",
    [
        [{"title": "Docs", "url": "https://example.com"}] * 6,
        "https://example.com",
        {"title": "Docs", "url": "https://example.com"},
        1,
        True,
        ["https://example.com"],
        [1],
        [None],
        [[]],
        [{}],
        [{"url": "https://example.com"}],
        [{"title": "Docs"}],
        [{"title": "", "url": "https://example.com"}],
        [{"title": "Docs", "url": ""}],
        [{"title": "Docs", "url": "https://example.com", "extra": "unsupported"}],
    ],
)
def test_verify_invalid_conclusion_links(links):
    with pytest.raises(SystemExit, match="conclusion_links"):
        construct_verify({"name": "Installer", "version": "1.0.0", "conclusion_links": links})


@pytest.mark.parametrize("field", ["title", "url"])
@pytest.mark.parametrize("value", [None, 1, True, [], {}])
def test_verify_invalid_conclusion_link_value(field, value):
    link = {"title": "Docs", "url": "https://example.com", field: value}
    with pytest.raises(SystemExit, match="conclusion_links"):
        construct_verify({"name": "Installer", "version": "1.0.0", "conclusion_links": [link]})


@pytest.mark.parametrize("text", [1, True, [], {}])
def test_verify_invalid_uninstall_conclusion_text(text):
    with pytest.raises(SystemExit, match="uninstall_conclusion_text"):
        construct_verify(
            {"name": "Installer", "version": "1.0.0", "uninstall_conclusion_text": text}
        )


NS_PLATFORM_TRUE_FLAGS = {
    "linux-64": {"linux", "linux64", "x86", "x86_64", "unix"},
    "linux-aarch64": {"linux", "aarch64", "unix"},
    "linux-ppc64le": {"linux", "ppc64le", "unix"},
    "linux-s390x": {"linux", "s390x", "unix"},
    "linux-riscv64": {"linux", "riscv64", "unix"},
    "win-64": {"x86", "x86_64", "win", "win64"},
    "win-arm64": {"win", "arm64", "win_arm64"},
    "osx-64": {"x86", "x86_64", "osx", "unix"},
    "osx-arm64": {"arm64", "osx", "unix"},
}


@pytest.mark.parametrize("platform", SUPPORTED_PLATFORMS)
def test_ns_platform(platform):
    result = ns_platform(platform)
    assert result
    true_flags = NS_PLATFORM_TRUE_FLAGS[platform]
    for flag, value in result.items():
        assert value is (flag in true_flags), f"{platform}: expected {flag}={flag in true_flags}"


@pytest.mark.parametrize(
    "selector, warns",
    [("win_arm64", True), ("win and arm64", False), ("not win_arm64", True)],
)
def test_deprecated_selector_warns(selector, warns, caplog):
    result = select_lines(f"key: value  # [{selector}]", ns_platform("win-arm64"))
    assert ("value" in result) is (selector != "not win_arm64")
    assert ("'win_arm64' selector is deprecated" in caplog.text) is warns


@pytest.mark.parametrize("platform", SUPPORTED_PLATFORMS)
def test_deprecated_selector_warns_once(platform, caplog):
    data = "a: 1  # [win_arm64]\nb: 2  # [not win_arm64]\nc: 3  # [win_arm64 or osx]\n"
    select_lines(data, ns_platform(platform))
    assert caplog.text.count("'win_arm64' selector is deprecated") == 1

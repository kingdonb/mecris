"""uv.lock must install from wheels on the Python that .python-version pins.

The local MCP server is launched with `uv run --project`, which builds its
environment from uv.lock on the interpreter named in .python-version. CI
installs from requirements.txt instead, so it never exercises the lock. When
.python-version moved to 3.14 (#338) the lock still pinned pydantic-core
2.33.2, which ships no cp314 wheel; uv fell back to a source build, PyO3
refused the interpreter, and the server did not start.

This test reads the two files and fails when a locked package that ships
wheels has none for the pinned interpreter. Packages that ship only an sdist
are left alone: they build from source on every Python.
"""

import re
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def pinned_python() -> tuple[int, int]:
    text = (REPO_ROOT / ".python-version").read_text().strip()
    major, minor = text.split(".")[:2]
    return int(major), int(minor)


def wheel_supports(filename: str, python: tuple[int, int]) -> bool:
    """True when a wheel filename's tags allow CPython `python`."""
    major, minor = python
    # {name}-{version}(-{build})?-{python tag}-{abi tag}-{platform tag}.whl
    parts = filename.removesuffix(".whl").split("-")
    python_tags, abi_tags = parts[-3].split("."), parts[-2].split(".")
    for tag in python_tags:
        if tag in (f"py{major}", f"py{major}{minor}"):
            return True
        match = re.fullmatch(r"cp(\d)(\d+)", tag)
        if not match:
            continue
        tag_version = (int(match[1]), int(match[2]))
        # A free-threaded build (abi cp314t) does not load on the regular one.
        if tag_version == python and {f"cp{major}{minor}", "abi3", "none"} & set(abi_tags):
            return True
        # abi3 wheels are forward compatible from the version they name.
        if "abi3" in abi_tags and tag_version <= python:
            return True
    return False


def packages_without_wheel(lock: dict, python: tuple[int, int]) -> list[str]:
    missing = []
    for package in lock["package"]:
        wheels = [w["url"].rsplit("/", 1)[-1] for w in package.get("wheels", [])]
        if wheels and not any(wheel_supports(w, python) for w in wheels):
            missing.append(f'{package["name"]}=={package["version"]}')
    return missing


def test_wheel_supports_reads_the_tags():
    assert wheel_supports("pydantic_core-2.50.5-cp314-cp314-macosx_11_0_arm64.whl", (3, 14))
    assert not wheel_supports("pydantic_core-2.33.2-cp313-cp313-macosx_11_0_arm64.whl", (3, 14))
    assert wheel_supports("cryptography-46.0.0-cp311-abi3-macosx_10_9_universal2.whl", (3, 14))
    assert not wheel_supports("cryptography-46.0.0-cp315-abi3-macosx_10_9_universal2.whl", (3, 14))
    assert wheel_supports("requests-2.32.5-py3-none-any.whl", (3, 14))
    assert wheel_supports("six-1.17.0-py2.py3-none-any.whl", (3, 14))
    assert not wheel_supports("pydantic_core-2.50.5-cp314-cp314t-macosx_11_0_arm64.whl", (3, 14))


def test_every_locked_package_with_wheels_has_one_for_the_pinned_python():
    python = pinned_python()
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text())
    missing = packages_without_wheel(lock, python)
    assert not missing, (
        f"uv.lock pins packages with no wheel for Python {python[0]}.{python[1]} "
        f"(.python-version): {', '.join(missing)}. "
        "Run `uv lock --upgrade-package <name>` for each, or hold .python-version back."
    )

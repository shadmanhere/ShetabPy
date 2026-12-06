"""Unit tests for versioned AI skills scaffolding and updates."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

from shetabpy.cli.skills import (
    SKILLS_MANIFEST_NAME,
    build_skill_files,
    inspect_skills_status,
    install_or_update_skills,
)
from shetabpy.exceptions import ShetabError


def test_build_skill_files_frontmatter_links_and_portability() -> None:
    files = build_skill_files("0.1.0")
    assert "shetabpy/SKILL.md" in files
    skill_md = files["shetabpy/SKILL.md"]
    assert skill_md.startswith("---\n")
    assert "name: shetabpy" in skill_md
    assert 'framework_version: "0.1.0"' in skill_md

    # Every referenced markdown file inside SKILL.md must exist in the bundle.
    for match in re.findall(r"\./(references/[a-z0-9-]+\.md)", skill_md):
        assert f"shetabpy/{match}" in files

    # No host absolute paths in any generated skill file.
    abs_pattern = re.compile(r"(?:(?<![A-Za-z0-9_+.-])[A-Za-z]:(?:\\|/(?!/))|/Users/|/home/)")
    for content in files.values():
        assert not abs_pattern.search(content)

    files_v02 = build_skill_files("0.2.0")
    assert "shetabpy/references/multi-mode-rendering.md" in files_v02
    assert "multi-mode rendering" in files_v02["shetabpy/SKILL.md"].lower()
    for match in re.findall(r"\./(references/[a-z0-9-]+\.md)", files_v02["shetabpy/SKILL.md"]):
        assert f"shetabpy/{match}" in files_v02
    for content in files_v02.values():
        assert not abs_pattern.search(content)

    files_v03 = build_skill_files("0.3.0")
    skill_v03 = files_v03["shetabpy/SKILL.md"]
    assert 'framework_version: "0.3.0"' in skill_v03
    assert "@Cache" in skill_v03
    assert "UploadedFile" in skill_v03
    assert "@Transactional" in skill_v03
    for match in re.findall(r"\./(references/[a-z0-9-]+\.md)", skill_v03):
        assert f"shetabpy/{match}" in files_v03
    for content in files_v03.values():
        assert not abs_pattern.search(content)


def test_install_inspect_and_idempotent_update(tmp_path: Path) -> None:
    initial_status = inspect_skills_status(tmp_path, target_version="0.1.0")
    assert initial_status.state == "missing"
    assert initial_status.installed_version is None

    installed = install_or_update_skills(tmp_path, target_version="0.1.0")
    assert installed.action == "installed"
    assert installed.previous_version is None
    assert installed.current_version == "0.1.0"
    assert Path(".agents/skills/shetabpy/SKILL.md") in installed.written_files

    manifest_path = tmp_path / ".agents" / "skills" / SKILLS_MANIFEST_NAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["shetabpy_version"] == "0.1.0"
    for rel, digest in manifest["files"].items():
        actual = hashlib.sha256((tmp_path / ".agents" / "skills" / rel).read_bytes()).hexdigest()
        assert actual == digest

    after_status = inspect_skills_status(tmp_path, target_version="0.1.0")
    assert after_status.state == "up_to_date"
    assert after_status.installed_version == "0.1.0"

    noop = install_or_update_skills(tmp_path, target_version="0.1.0")
    assert noop.action == "up_to_date"
    assert noop.written_files == ()


def test_upgrade_from_old_version_prunes_deprecated_and_preserves_custom_skills(
    tmp_path: Path,
) -> None:
    install_or_update_skills(tmp_path, target_version="0.1.0")

    skills_root = tmp_path / ".agents" / "skills"
    # Simulate a deprecated managed file from the older release.
    deprecated_rel = "shetabpy/references/deprecated-guide.md"
    deprecated_file = skills_root / deprecated_rel
    deprecated_file.write_bytes(b"# Old guide\n")
    manifest_path = skills_root / SKILLS_MANIFEST_NAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["files"][deprecated_rel] = hashlib.sha256(b"# Old guide\n").hexdigest()
    manifest_path.write_bytes(json.dumps(manifest, indent=2).encode("utf-8"))

    # Add a user-authored custom skill that must remain untouched.
    custom_skill = skills_root / "custom-helper" / "SKILL.md"
    custom_skill.parent.mkdir(parents=True)
    custom_skill.write_text("---\nname: custom-helper\n---\nKeep me.\n", encoding="utf-8")

    status = inspect_skills_status(tmp_path, target_version="0.2.0")
    assert status.state == "outdated"
    assert status.installed_version == "0.1.0"

    updated = install_or_update_skills(tmp_path, target_version="0.2.0")
    assert updated.action == "updated"
    assert updated.previous_version == "0.1.0"
    assert updated.current_version == "0.2.0"
    assert Path(".agents/skills/shetabpy/references/deprecated-guide.md") in updated.removed_files
    assert not deprecated_file.exists()
    assert custom_skill.read_text(encoding="utf-8") == "---\nname: custom-helper\n---\nKeep me.\n"
    assert 'framework_version: "0.2.0"' in (skills_root / "shetabpy" / "SKILL.md").read_text(
        encoding="utf-8"
    )


def test_modified_and_unmanaged_skill_protection_requires_force(tmp_path: Path) -> None:
    install_or_update_skills(tmp_path, target_version="0.1.0")
    skill_md = tmp_path / ".agents" / "skills" / "shetabpy" / "SKILL.md"
    skill_md.write_text("# User edited\n", encoding="utf-8")

    mod_status = inspect_skills_status(tmp_path, target_version="0.1.0")
    assert mod_status.state == "modified"
    assert Path(".agents/skills/shetabpy/SKILL.md") in mod_status.modified_files

    with pytest.raises(ShetabError, match="locally modified"):
        install_or_update_skills(tmp_path, target_version="0.2.0", force=False)

    restored = install_or_update_skills(tmp_path, target_version="0.2.0", force=True)
    assert restored.action == "updated"
    assert 'framework_version: "0.2.0"' in skill_md.read_text(encoding="utf-8")

    # Unmanaged existing file (no manifest) also requires --force.
    unmanaged_root = tmp_path / "unmanaged"
    unmanaged_skill = unmanaged_root / ".agents" / "skills" / "shetabpy" / "SKILL.md"
    unmanaged_skill.parent.mkdir(parents=True)
    unmanaged_skill.write_text("# Hand-written\n", encoding="utf-8")

    with pytest.raises(ShetabError, match="Unmanaged skill"):
        install_or_update_skills(unmanaged_root, force=False)

    adopted = install_or_update_skills(unmanaged_root, force=True)
    assert adopted.action == "installed"


def test_custom_dir_and_path_validation(tmp_path: Path) -> None:
    res = install_or_update_skills(tmp_path, dir_arg=".claude/skills", target_version="0.1.0")
    assert res.skills_dir == Path(".claude/skills")
    assert (tmp_path / ".claude" / "skills" / "shetabpy" / "SKILL.md").is_file()

    with pytest.raises(ShetabError, match="project-relative"):
        inspect_skills_status(tmp_path, dir_arg=str(tmp_path / "abs"))
    with pytest.raises(ShetabError, match="inside the project root"):
        inspect_skills_status(tmp_path, dir_arg="../escape")

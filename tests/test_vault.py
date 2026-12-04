import pytest

from obsidian_mcp.search import SearchIndex
from obsidian_mcp.vault import Vault, VaultError, content_version


@pytest.fixture
def vault(vault_dir):
    return Vault(vault_dir)


@pytest.mark.parametrize(
    "bad",
    [
        "../outside.md",
        "Projects/../../x.md",
        "~/notes.md",
        "C:/x.md",
        ".obsidian/app.json",
        "Projects/.hidden.md",
        "image.png",
        "bad:name.md",
        "what?.md",
        "[[link]].md",
        "folder /x.md",
        "dots./x.md",
        "CON.md",
    ],
)
def test_rejects_unsafe_paths(vault, bad):
    with pytest.raises(VaultError):
        vault.resolve(bad, note=True)


def test_absolute_paths_stay_inside_vault(vault):
    rel, full = vault.resolve("/etc/passwd", note=True)
    assert rel == "etc/passwd.md" and full.is_relative_to(vault.root)


def test_symlink_escape_rejected(vault, vault_dir, tmp_path):
    outside = tmp_path / "secret"
    outside.mkdir()
    (outside / "s.md").write_text("secret")
    (vault_dir / "link").symlink_to(outside)
    with pytest.raises(VaultError):
        vault.read("link/s.md")


def test_md_extension_added(vault):
    assert vault.read("Welcome")["path"] == "Welcome.md"


def test_list_skips_hidden(vault):
    paths = {n.path for n in vault.list_notes()}
    assert paths == {"Welcome.md", "Projects/Garden Plan.md", "Daily/2026-12-01.md"}
    assert {n.path for n in vault.list_notes("Projects")} == {"Projects/Garden Plan.md"}


def test_create_then_conflict_on_existing(vault):
    res = vault.create("Ideas/New Idea", "# New idea\n")
    assert res["path"] == "Ideas/New Idea.md"
    with pytest.raises(VaultError, match="already exists"):
        vault.create("Ideas/New Idea.md", "again")


def test_update_requires_current_version(vault, vault_dir):
    note = vault.read("Welcome.md")
    new = note["content"].replace("daily logs", "daily logs and recipes")
    res = vault.update("Welcome.md", new, note["version"])
    assert res["updated"] and res["version"] == content_version(new)
    # stale version now conflicts
    with pytest.raises(VaultError, match="Conflict"):
        vault.update("Welcome.md", new + "x", note["version"])


def test_update_detects_external_change(vault, vault_dir):
    note = vault.read("Welcome.md")
    (vault_dir / "Welcome.md").write_text(note["content"] + "\nEdited on phone.\n")
    with pytest.raises(VaultError, match="Conflict"):
        vault.update("Welcome.md", note["content"] + "\nAI edit\n", note["version"])


def test_shrink_guard(vault):
    long = "# Long\n\n" + "A sentence about the garden. " * 40
    vault.create("Long.md", long)
    v = vault.read("Long.md")["version"]
    with pytest.raises(VaultError, match="less than half"):
        vault.update("Long.md", "# Long\n\nShort.\n", v)
    assert vault.update("Long.md", "# Long\n\nShort.\n", v, allow_major_shrink=True)["updated"]


def test_update_noop(vault):
    note = vault.read("Welcome.md")
    assert vault.update("Welcome.md", note["content"], note["version"])["updated"] is False


def test_atomic_write_leaves_no_temp_files(vault, vault_dir):
    vault.create("Projects/Tmp.md", "x")
    assert not [p for p in vault_dir.rglob(".mcp-tmp-*")]


def test_update_keeps_file_permissions(vault, vault_dir):
    f = vault_dir / "Welcome.md"
    f.chmod(0o644)
    note = vault.read("Welcome.md")
    vault.update("Welcome.md", note["content"] + "\nMore.\n", note["version"])
    assert f.stat().st_mode & 0o777 == 0o644
    vault.create("Fresh.md", "x")
    assert (vault_dir / "Fresh.md").stat().st_mode & 0o777 != 0o600


def test_delete_removes_file_and_empty_folder(vault, vault_dir):
    vault.create("Scratch/Only.md", "x")
    assert vault.delete("Scratch/Only")["deleted"]
    assert not (vault_dir / "Scratch").exists()
    with pytest.raises(VaultError, match="not found"):
        vault.delete("Scratch/Only.md")


def test_size_limit(vault_dir):
    small = Vault(vault_dir, max_note_bytes=10)
    with pytest.raises(VaultError, match="limit"):
        small.create("Big.md", "x" * 11)


def test_search(vault, vault_dir):
    index = SearchIndex(vault)
    hits = index.search("tomatoes basil")
    assert {h["path"] for h in hits} == {"Projects/Garden Plan.md", "Daily/2026-12-01.md"}
    assert all("tomatoes" in h["snippet"].lower() for h in hits)
    assert index.search("garden plan")[0]["path"] == "Projects/Garden Plan.md"  # title boost
    # picks up changes made behind its back (e.g. by Obsidian Sync)
    (vault_dir / "Daily" / "2026-12-02.md").write_text("Harvested zucchini.")
    assert [h["path"] for h in index.search("zucchini")] == ["Daily/2026-12-02.md"]
    (vault_dir / "Daily" / "2026-12-02.md").unlink()
    assert index.search("zucchini") == []
    assert [h["path"] for h in index.search("garden", folder="Daily")] == []

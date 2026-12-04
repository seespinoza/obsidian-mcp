"""End-to-end tests through a real MCP client (in-memory transport) and a fake `ob`."""

import asyncio
import os
import stat
import sys
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from obsidian_mcp.config import Settings
from obsidian_mcp.server import build_server
from obsidian_mcp.sync import MANAGED_MARKER, SyncError, SyncManager

FAKE_OB = Path(__file__).parent / "fake_ob.py"


@pytest.fixture
def fake_ob(tmp_path, monkeypatch):
    wrapper = tmp_path / "ob"
    wrapper.write_text(f"#!/bin/sh\nexec {sys.executable} {FAKE_OB} \"$@\"\n")
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("OBSIDIAN_AUTH_TOKEN", "test-token")
    return str(wrapper)


def local_settings(vault_dir, **kw) -> Settings:
    return Settings(_env_file=None, vault_dir=vault_dir, **kw)


async def call(client, name, **args):
    return (await client.call_tool(name, args)).data


async def test_tools_listed_with_annotations(vault_dir):
    async with Client(build_server(local_settings(vault_dir))) as c:
        tools = {t.name: t for t in await c.list_tools()}
    assert set(tools) == {"read_note", "create_note", "update_note", "delete_note"}
    assert tools["read_note"].annotations.read_only_hint is True
    assert tools["update_note"].annotations.destructive_hint is True
    assert tools["delete_note"].annotations.destructive_hint is True


async def test_crud_roundtrip(vault_dir):
    async with Client(build_server(local_settings(vault_dir))) as c:
        listing = await call(c, "read_note")
        assert listing["mode"] == "list" and listing["count"] == 3

        found = await call(c, "read_note", query="compost")
        assert [r["path"] for r in found["results"]] == ["Projects/Garden Plan.md"]

        created = await call(c, "create_note", path="Ideas/Pond", content="# Pond\n\nA small pond.\n")
        assert created["path"] == "Ideas/Pond.md"

        note = await call(c, "read_note", path="Ideas/Pond")
        assert note["mode"] == "note" and "small pond" in note["content"]

        new = "# Pond\n\nA small pond near the shed, with frogs.\n"
        upd = await call(c, "update_note", path="Ideas/Pond.md", content=new, version=note["version"])
        assert upd["updated"] is True
        assert (vault_dir / "Ideas" / "Pond.md").read_text() == new

        with pytest.raises(ToolError, match="Conflict"):
            await c.call_tool("update_note", {"path": "Ideas/Pond.md", "content": "x" * 50,
                                              "version": note["version"]})

        assert (await call(c, "delete_note", path="Ideas/Pond.md"))["deleted"] is True
        with pytest.raises(ToolError, match="not found"):
            await c.call_tool("read_note", {"path": "Ideas/Pond.md"})


async def test_unsafe_paths_rejected_through_tools(vault_dir):
    async with Client(build_server(local_settings(vault_dir))) as c:
        for p in ["../x.md", ".obsidian/app.json", "../../etc/passwd"]:
            with pytest.raises(ToolError):
                await c.call_tool("create_note", {"path": p, "content": "x"})
            with pytest.raises(ToolError):
                await c.call_tool("read_note", {"path": p})


async def test_sync_flow_ready_and_flush(tmp_path, fake_ob):
    s = local_settings(tmp_path / "vault", obsidian_sync_enabled=True, obsidian_vault="Test",
                       ob_bin=fake_ob, ob_state_dir=tmp_path / "state")
    mcp = build_server(s)
    async with Client(mcp) as c:
        for _ in range(50):  # wait for the initial "Fully synced"
            try:
                listing = await call(c, "read_note")
                break
            except ToolError as exc:
                assert "still syncing" in str(exc)
                await asyncio.sleep(0.1)
        assert [n["path"] for n in listing["notes"]] == ["Remote.md"]
        await call(c, "create_note", path="From AI.md", content="# From AI\n")
    assert (tmp_path / "vault" / "From AI.md").exists()
    assert (tmp_path / "vault" / MANAGED_MARKER).exists()


async def test_sync_manager_waits_for_upload_before_stopping(tmp_path, fake_ob):
    os.environ["FAKE_OB_DELAY"] = "0.5"
    try:
        s = local_settings(tmp_path / "vault", obsidian_sync_enabled=True, obsidian_vault="T",
                           ob_bin=fake_ob, ob_state_dir=tmp_path / "state")
        m = SyncManager(s)
        await m.start()
        for _ in range(50):
            if m.ready:
                break
            await asyncio.sleep(0.1)
        assert m.ready and m.idle
        (tmp_path / "vault" / "New.md").write_text("x")
        m.notify_write()
        assert not m.idle
        await m.stop()
        assert m.idle, "stop() returned before the fake upload finished"
    finally:
        os.environ.pop("FAKE_OB_DELAY", None)


async def test_refuses_to_wipe_unmanaged_folder(tmp_path, fake_ob):
    real = tmp_path / "MyRealVault"
    real.mkdir()
    (real / "Precious.md").write_text("do not delete")
    m = SyncManager(local_settings(real, obsidian_sync_enabled=True, obsidian_vault="T",
                                   ob_bin=fake_ob, ob_state_dir=tmp_path / "state"))
    with pytest.raises(SyncError, match="not created by obsidian-mcp"):
        await m.start()
    assert (real / "Precious.md").read_text() == "do not delete"


async def test_setup_failure_is_reported(tmp_path, fake_ob, monkeypatch):
    monkeypatch.setenv("FAKE_OB_FAIL_SETUP", "1")
    m = SyncManager(local_settings(tmp_path / "v", obsidian_sync_enabled=True,
                                   obsidian_vault="nope", ob_bin=fake_ob,
                                   ob_state_dir=tmp_path / "state"))
    with pytest.raises(SyncError, match="not found"):
        await m.start()


def test_auth_required_in_production(vault_dir):
    with pytest.raises(RuntimeError, match="GITHUB_CLIENT_ID"):
        build_server(local_settings(vault_dir, require_auth=True))


def test_setup_mode_when_auth_required_but_missing(vault_dir):
    from starlette.testclient import TestClient

    from obsidian_mcp.server import create_app

    client = TestClient(create_app(local_settings(vault_dir, require_auth=True)))
    assert client.get("/livez").status_code == 200
    r = client.get("/health")
    assert r.status_code == 503 and "GITHUB_CLIENT_ID" in r.json()["error"]
    assert client.post("/mcp", json={}).status_code == 503  # no tools without auth


def test_auth_misconfig_lists_missing(vault_dir):
    with pytest.raises(RuntimeError, match="JWT_SIGNING_KEY"):
        build_server(local_settings(vault_dir, github_client_id="abc"))


def test_allowed_users_check():
    from types import SimpleNamespace

    from obsidian_mcp.server import allowed_users_check

    check = allowed_users_check({"octocat"})
    ctx = lambda claims: SimpleNamespace(token=SimpleNamespace(claims=claims) if claims is not None else None)  # noqa: E731
    assert check(ctx({"login": "OctoCat"})) is True
    assert check(ctx({"login": "someone-else"})) is False
    assert check(ctx({})) is False
    assert check(ctx(None)) is False

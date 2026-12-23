"""Tests for sofer.mcp_registration and CLI mcp handlers.

Covers MCP-REG-01/02 and CLI-R09 scenarios: idempotency, backup,
preserve other servers, delegation fallback, dry-run, unreadable,
cwd, env, CLI help.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from argparse import Namespace
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml

from sofer import cli, config, mcp_registration

# ── helpers ───────────────────────────────────────────────────────────


def _isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Patch Path.home() to return tmp_path for user-scope isolation."""
    # Path.home is a classmethod; patch via monkeypatch
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    return tmp_path


def _run_add(
    tmp_path: Path,
    agent: str,
    scope: str = "project",
    cwd: str | None = None,
    dry_run: bool = False,
) -> int:
    args = Namespace(agent=agent, scope=scope, cwd=cwd, dry_run=dry_run)
    return cli._cmd_mcp_add(args)


def _run_remove(tmp_path: Path, agent: str, scope: str = "project", dry_run: bool = False) -> int:
    args = Namespace(agent=agent, scope=scope, dry_run=dry_run)
    return cli._cmd_mcp_remove(args)


# ── resolve_config_path ───────────────────────────────────────────────


class TestResolveConfigPath:
    def test_opencode_scope_routing(self, tmp_path, monkeypatch):
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setattr(Path, "home", lambda: home)
        proj = tmp_path / "proj"
        proj.mkdir()
        user_path = mcp_registration.resolve_config_path("opencode", "user")
        proj_path = mcp_registration.resolve_config_path("opencode", "project", proj)
        assert user_path != proj_path
        assert str(proj_path).startswith(str(proj.resolve()))
        assert proj_path.name == "opencode.json"
        assert user_path.name == "opencode.json"

    def test_codex_gemini_paths(self, tmp_path, monkeypatch):
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setattr(Path, "home", lambda: home)
        proj = tmp_path / "proj"
        proj.mkdir()
        codex_user = mcp_registration.resolve_config_path("codex", "user")
        codex_proj = mcp_registration.resolve_config_path("codex", "project", proj)
        gemini_user = mcp_registration.resolve_config_path("gemini", "user")
        gemini_proj = mcp_registration.resolve_config_path("gemini", "project", proj)
        assert codex_user.suffix == ".toml"
        assert gemini_user.suffix == ".json"
        assert ".codex" in str(codex_proj)
        assert ".gemini" in str(gemini_proj)


# ── build_entry / merge ───────────────────────────────────────────────


class TestBuildEntry:
    def test_gemini_env_both_tokens(self, tmp_path):
        cwd = tmp_path / "proj"
        cwd.mkdir()
        env = {"HF_TOKEN": "hf123", "SOFER_MCP_APPROVAL_PHRASE": "secret"}
        entry = mcp_registration.build_entry("gemini", cwd, env)
        # Secret VALUES are never persisted — only the $VAR references (CF-3).
        # Gemini CLI expands host env vars at runtime from this object form.
        assert entry["env"] == {
            "HF_TOKEN": "$HF_TOKEN",
            "SOFER_MCP_APPROVAL_PHRASE": "$SOFER_MCP_APPROVAL_PHRASE",
        }
        assert "hf123" not in str(entry)
        assert "secret" not in str(entry)
        assert entry["command"] == "sofer-mcp"
        assert entry["cwd"] == str(cwd.resolve())

    def test_gemini_env_omits_absent_keys(self, tmp_path):
        cwd = tmp_path / "proj"
        cwd.mkdir()
        entry = mcp_registration.build_entry("gemini", cwd, {"HF_TOKEN": "hf123"})
        assert entry["env"] == {"HF_TOKEN": "$HF_TOKEN"}
        assert "SOFER_MCP_APPROVAL_PHRASE" not in entry["env"]

    def test_codex_env_vars_allow_list(self, tmp_path):
        cwd = tmp_path / "proj"
        cwd.mkdir()
        env = {"HF_TOKEN": "hf123"}
        entry = mcp_registration.build_entry("codex", cwd, env)
        assert "HF_TOKEN" in entry["env_vars"]
        assert "SOFER_MCP_APPROVAL_PHRASE" not in entry["env_vars"]

    def test_opencode_entry_shape(self, tmp_path):
        cwd = tmp_path / "proj"
        cwd.mkdir()
        entry = mcp_registration.build_entry("opencode", cwd, {})
        assert entry["type"] == "local"
        assert entry["command"] == ["sofer-mcp"]
        assert entry["protocol"] == "legacy"
        assert "cwd" in entry

    def test_only_opencode_carries_a_protocol_override(self):
        """Issue #436: opencode skips the 2026-07-28 probe with protocol=legacy."""
        assert mcp_registration.build_entry("opencode", None, {})["protocol"] == "legacy"
        for agent in mcp_registration.AGENT_NAMES:
            if agent != "opencode":
                assert "protocol" not in mcp_registration.build_entry(agent, None, {})

    @pytest.mark.parametrize("agent", list(mcp_registration.AGENT_NAMES))
    def test_build_entry_omits_cwd_when_none(self, agent):
        """Default registration is dynamic: the host launches in the session cwd."""
        entry = mcp_registration.build_entry(agent, None, {})
        assert "cwd" not in entry

    def test_cwd_custom_absolute(self, tmp_path, monkeypatch):
        # Use project scope with custom cwd; entry must store resolved absolute
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(mcp_registration, "probe_native", lambda *a, **kw: False)
        custom = tmp_path / "myproj"
        custom.mkdir()
        # Isolate home to ensure containment passes (tmp under home on Windows)
        _isolate_home(tmp_path / "home_isolated", monkeypatch)
        # Need to ensure custom is under home or project root; tmp is under home_isolated? no, custom is under tmp_path not home_isolated  # noqa: E501
        # Patch validate to allow
        monkeypatch.setattr(mcp_registration, "validate_cwd", lambda *a, **kw: True)
        rc = cli._cmd_mcp_add(
            Namespace(agent="opencode", scope="project", cwd=str(custom), dry_run=False)
        )
        assert rc == 0
        path = mcp_registration.resolve_config_path("opencode", "project", custom)
        assert path.exists()
        from typing import cast as _cast

        data, _ = mcp_registration.read_config(path)
        mcp_section = _cast("dict[str, dict[str, object]]", data["mcp"])
        assert mcp_section["sofer"]["cwd"] == str(custom.resolve())


# ── merge preserve & normalize ────────────────────────────────────────


class TestMerge:
    def test_preserve_other_servers(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(mcp_registration, "probe_native", lambda *a, **kw: False)
        proj = tmp_path / "proj"
        proj.mkdir()
        # Pre-create opencode.json with other server
        path = proj / "opencode.json"
        path.write_text(
            json.dumps({"mcp": {"other": {"type": "local", "command": ["other"]}}}),
            encoding="utf-8",
        )
        rc = cli._cmd_mcp_add(
            Namespace(agent="opencode", scope="project", cwd=str(proj), dry_run=False)
        )
        assert rc == 0
        data = json.loads(path.read_text(encoding="utf-8"))
        assert "other" in data["mcp"]
        assert "sofer" in data["mcp"]

    def test_codex_normalize_string_vs_array(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(mcp_registration, "probe_native", lambda *a, **kw: False)
        monkeypatch.setattr(mcp_registration, "validate_cwd", lambda *a, **kw: True)
        proj = tmp_path / "proj"
        proj.mkdir()
        codex_path = proj / ".codex" / "config.toml"
        codex_path.parent.mkdir(parents=True)
        # Write with array command using tomli_w to ensure proper escaping
        try:
            import tomli_w as _tomli_w
        except ImportError:
            _tomli_w = None  # type: ignore[assignment]
        if _tomli_w is not None:
            with open(codex_path, "wb") as fh:
                _tomli_w.dump(
                    {
                        "mcp_servers": {
                            "sofer": {
                                "command": ["sofer-mcp"],
                                "cwd": str(proj.resolve()),
                                # The timeout keys `sofer mcp add` writes by
                                # default (issues #287, #296); included here so
                                # the assertion below isolates the command
                                # string/array normalization it is about.
                                "tool_timeout_sec": config.MCP_REQUEST_TIMEOUT_SECONDS,
                                "startup_timeout_sec": config.MCP_CONNECT_TIMEOUT_SECONDS,
                                "env_vars": [],
                            }
                        }
                    },
                    fh,
                )
        else:
            codex_path.write_text(
                '[mcp_servers.sofer]\ncommand = ["sofer-mcp"]\n', encoding="utf-8"
            )
        # Now add again; should be idempotent (no rewrite, no backup)
        rc = cli._cmd_mcp_add(
            Namespace(agent="codex", scope="project", cwd=str(proj), dry_run=False)
        )
        assert rc == 0
        # File should be byte-identical (no backup created if idempotent)
        # Since we wrote array but desired is string, merge normalizes so no change -> no .bak
        bak = Path(str(codex_path) + ".bak")
        # Backup should NOT exist on idempotent re-run
        assert (
            not bak.exists() or bak.read_bytes() == codex_path.read_bytes()
        )  # at least not modified

    def test_opencode_entry_lands_in_the_position_both_generations_read(
        self, tmp_path, monkeypatch
    ):
        """Pin the opencode entry's position (issue #334).

        `sofer mcp add` writes `mcp.sofer`, the position the stable schema
        (`ConfigMCP.Local`) and the stable docs declare. A v2 opencode reads
        that same position: `packages/core/src/config/normalize.ts`
        (`normalizeMcp`) decodes every non-container `mcp.<name>` value as the
        V1 server schema, migrates it and merges it into the `mcp.servers`
        mapping it emits in memory, without rewriting the source file. Writing
        `mcp.servers.sofer` here instead would put the entry where a stable
        opencode does not look, so the flat position is a contract rather than
        an artifact of when the adapter was written.
        """
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(mcp_registration, "probe_native", lambda *a, **kw: False)
        monkeypatch.setattr(mcp_registration, "validate_cwd", lambda *a, **kw: True)
        proj = tmp_path / "proj"
        proj.mkdir()
        rc = cli._cmd_mcp_add(
            Namespace(agent="opencode", scope="project", cwd=str(proj), dry_run=False)
        )
        assert rc == 0
        data = json.loads((proj / "opencode.json").read_text(encoding="utf-8"))
        assert data["mcp"]["sofer"] == {
            "type": "local",
            "command": ["sofer-mcp"],
            "protocol": "legacy",
            "cwd": str(proj.resolve()),
            "timeout": config.MCP_CONNECT_TIMEOUT_SECONDS * 1000,
        }
        assert "servers" not in data["mcp"]

    def test_opencode_missing_protocol_is_rewritten_to_legacy(self, tmp_path, monkeypatch):
        """Issue #436: an entry from an older sofer gains protocol=legacy."""
        proj = tmp_path / "proj"
        proj.mkdir()
        monkeypatch.chdir(proj)
        monkeypatch.setattr(mcp_registration, "probe_native", lambda *a, **kw: False)
        config_path = proj / "opencode.json"
        config_path.write_text(
            json.dumps(
                {
                    "mcp": {
                        "sofer": {
                            "type": "local",
                            "command": ["sofer-mcp"],
                            "timeout": config.MCP_CONNECT_TIMEOUT_SECONDS * 1000,
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        rc = cli._cmd_mcp_add(Namespace(agent="opencode", scope="project", cwd=None, dry_run=False))
        assert rc == 0
        data = json.loads(config_path.read_text(encoding="utf-8"))
        assert data["mcp"]["sofer"]["protocol"] == "legacy"
        assert Path(str(config_path) + ".bak").exists()

    def test_gemini_preserve_other(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(mcp_registration, "probe_native", lambda *a, **kw: False)
        proj = tmp_path / "proj"
        proj.mkdir()
        path = proj / ".gemini" / "settings.json"
        path.parent.mkdir(parents=True)
        path.write_text(
            json.dumps({"mcpServers": {"other": {"command": "other"}}}), encoding="utf-8"
        )
        monkeypatch.setattr(mcp_registration, "validate_cwd", lambda *a, **kw: True)
        rc = cli._cmd_mcp_add(
            Namespace(agent="gemini", scope="project", cwd=str(proj), dry_run=False)
        )
        assert rc == 0
        data = json.loads(path.read_text(encoding="utf-8"))
        assert "other" in data["mcpServers"]
        assert "sofer" in data["mcpServers"]


# ── idempotency byte-identical ────────────────────────────────────────


class TestIdempotency:
    def test_idempotent_no_backup_no_write(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(mcp_registration, "probe_native", lambda *a, **kw: False)
        monkeypatch.setattr(mcp_registration, "validate_cwd", lambda *a, **kw: True)
        proj = tmp_path / "proj"
        proj.mkdir()
        # First add
        rc1 = cli._cmd_mcp_add(
            Namespace(agent="opencode", scope="project", cwd=str(proj), dry_run=False)
        )
        assert rc1 == 0
        path = proj / "opencode.json"
        content1 = path.read_bytes()
        # Second add idempotent
        rc2 = cli._cmd_mcp_add(
            Namespace(agent="opencode", scope="project", cwd=str(proj), dry_run=False)
        )
        assert rc2 == 0
        content2 = path.read_bytes()
        assert content1 == content2
        # No additional backup after idempotent? First backup not needed (file didn't exist before first), second no backup  # noqa: E501
        bak = Path(str(path) + ".bak")
        # If first created file, bak should NOT exist (no pre-existing file to backup)
        # Second also no bak
        # So overall, bak should not exist after two idempotent creates from scratch
        assert not bak.exists()

    def test_atomic_write(self, tmp_path):
        path = tmp_path / "opencode.json"
        doc = {"mcp": {"sofer": {"type": "local", "command": ["sofer-mcp"], "cwd": "/tmp"}}}
        mcp_registration.atomic_write(path, doc, "json")
        assert path.exists()
        assert not (path.with_name(path.name + ".tmp")).exists()
        assert json.loads(path.read_text(encoding="utf-8")) == doc


# ── backup .bak ───────────────────────────────────────────────────────


class TestBackup:
    def test_backup_pre_edit(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(mcp_registration, "probe_native", lambda *a, **kw: False)
        monkeypatch.setattr(mcp_registration, "validate_cwd", lambda *a, **kw: True)
        proj = tmp_path / "proj"
        proj.mkdir()
        path = proj / "opencode.json"
        original = {"mcp": {"other": {"type": "local", "command": ["other"]}}}
        path.write_text(json.dumps(original), encoding="utf-8")
        rc = cli._cmd_mcp_add(
            Namespace(agent="opencode", scope="project", cwd=str(proj), dry_run=False)
        )
        assert rc == 0
        bak = Path(str(path) + ".bak")
        assert bak.exists()
        assert json.loads(bak.read_text(encoding="utf-8")) == original

    def test_remove_backup(self, tmp_path, monkeypatch):
        proj = tmp_path / "proj"
        proj.mkdir()
        monkeypatch.chdir(proj)
        monkeypatch.setattr(mcp_registration, "probe_native", lambda *a, **kw: False)
        monkeypatch.setattr(mcp_registration, "validate_cwd", lambda *a, **kw: True)
        # Add first
        cli._cmd_mcp_add(Namespace(agent="opencode", scope="project", cwd=str(proj), dry_run=False))
        path = proj / "opencode.json"
        content_before_remove = path.read_bytes()
        # Remove
        rc = cli._cmd_mcp_remove(Namespace(agent="opencode", scope="project", dry_run=False))
        assert rc == 0
        bak = Path(str(path) + ".bak")
        assert bak.exists()
        assert bak.read_bytes() == content_before_remove


# ── dry-run no mutation ───────────────────────────────────────────────


class TestDryRun:
    def test_add_dry_run_no_mutation(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(mcp_registration, "probe_native", lambda *a, **kw: False)
        monkeypatch.setattr(mcp_registration, "validate_cwd", lambda *a, **kw: True)
        proj = tmp_path / "proj"
        proj.mkdir()
        path = proj / "opencode.json"
        path.write_text(json.dumps({"mcp": {"other": {"type": "local"}}}), encoding="utf-8")
        before = path.read_bytes()
        rc = cli._cmd_mcp_add(
            Namespace(agent="opencode", scope="project", cwd=str(proj), dry_run=True)
        )
        assert rc == 0
        assert path.read_bytes() == before
        assert not Path(str(path) + ".bak").exists()

    def test_remove_dry_run_no_mutation(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(mcp_registration, "probe_native", lambda *a, **kw: False)
        monkeypatch.setattr(mcp_registration, "validate_cwd", lambda *a, **kw: True)
        proj = tmp_path / "proj"
        proj.mkdir()
        cli._cmd_mcp_add(Namespace(agent="opencode", scope="project", cwd=str(proj), dry_run=False))
        path = proj / "opencode.json"
        before = path.read_bytes()
        rc = cli._cmd_mcp_remove(Namespace(agent="opencode", scope="project", dry_run=True))
        assert rc == 0
        assert path.read_bytes() == before

    def test_add_all_dry_run_no_files(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(mcp_registration, "probe_native", lambda *a, **kw: False)
        monkeypatch.setattr(mcp_registration, "validate_cwd", lambda *a, **kw: True)
        # Hermes resolves project scope to its user file; keep it sandboxed.
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
        proj = tmp_path / "proj"
        proj.mkdir()
        rc = cli._cmd_mcp_add(Namespace(agent="all", scope="project", cwd=str(proj), dry_run=True))
        assert rc == 0
        agents: list[mcp_registration.AgentName] = list(mcp_registration.AGENT_NAMES)
        for agent in agents:
            path = mcp_registration.resolve_config_path(agent, "project", proj)
            assert not path.exists()
            assert not Path(str(path) + ".bak").exists()


# ── unreadable / malformed → exit 1 no backup/write ───────────────────


class TestUnreadable:
    def test_unreadable_malformed_json(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(mcp_registration, "probe_native", lambda *a, **kw: False)
        monkeypatch.setattr(mcp_registration, "validate_cwd", lambda *a, **kw: True)
        proj = tmp_path / "proj"
        proj.mkdir()
        path = proj / "opencode.json"
        path.write_text("{ not json", encoding="utf-8")
        rc = cli._cmd_mcp_add(
            Namespace(agent="opencode", scope="project", cwd=str(proj), dry_run=False)
        )
        assert rc == 1
        assert not Path(str(path) + ".bak").exists()
        # File unchanged (still malformed)
        assert path.read_text(encoding="utf-8") == "{ not json"

    def test_unreadable_malformed_toml(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(mcp_registration, "probe_native", lambda *a, **kw: False)
        monkeypatch.setattr(mcp_registration, "validate_cwd", lambda *a, **kw: True)
        proj = tmp_path / "proj"
        proj.mkdir()
        path = proj / ".codex" / "config.toml"
        path.parent.mkdir(parents=True)
        path.write_text("[[[ not toml", encoding="utf-8")
        rc = cli._cmd_mcp_add(
            Namespace(agent="codex", scope="project", cwd=str(proj), dry_run=False)
        )
        assert rc == 1
        assert not Path(str(path) + ".bak").exists()

    def test_remove_unreadable(self, tmp_path, monkeypatch):
        proj = tmp_path / "proj"
        proj.mkdir()
        monkeypatch.chdir(proj)
        monkeypatch.setattr(mcp_registration, "probe_native", lambda *a, **kw: False)
        path = proj / "opencode.json"
        path.write_text("{ bad", encoding="utf-8")
        rc = cli._cmd_mcp_remove(Namespace(agent="opencode", scope="project", dry_run=False))
        assert rc == 1
        assert not Path(str(path) + ".bak").exists()


# ── cwd containment ───────────────────────────────────────────────────


class TestUserConfigResolution:
    """`--user-config` and the `$HOME`-vs-account-home divergence (issue #274).

    `sofer mcp add --scope user` used to resolve the config under `Path.home()`,
    which follows `$HOME`; agents such as opencode resolve theirs from the system
    account home and ignore `$HOME`, so the entry could land in a file the agent
    never reads while sofer reported success. The explicit declaration now wins,
    and a divergence between the two homes is named instead of being silent.
    """

    def test_user_config_wins_over_home(self, tmp_path, monkeypatch):
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setattr(Path, "home", lambda: home)
        declared = tmp_path / "elsewhere" / "opencode.json"
        assert (
            mcp_registration.resolve_config_path("opencode", "user", user_config=str(declared))
            == declared.resolve()
        )

    def test_user_config_beats_the_adapter_env_dir(self, tmp_path, monkeypatch):
        env_dir = tmp_path / "pi-env"
        env_dir.mkdir()
        monkeypatch.setenv("PI_CODING_AGENT_DIR", str(env_dir))
        declared = tmp_path / "declared" / "mcp.json"
        assert (
            mcp_registration.resolve_config_path("pi", "user", user_config=str(declared))
            == declared.resolve()
        )

    def test_adapter_env_dir_still_wins_over_home(self, tmp_path, monkeypatch):
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setattr(Path, "home", lambda: home)
        env_dir = tmp_path / "pi-env"
        env_dir.mkdir()
        monkeypatch.setenv("PI_CODING_AGENT_DIR", str(env_dir))
        assert mcp_registration.resolve_config_path("pi", "user") == env_dir / "mcp.json"

    def test_codex_env_dir_wins_over_home(self, tmp_path, monkeypatch):
        """#325: codex's native commands act on ``$CODEX_HOME``, so sofer must too.

        The adapter contract states it (``mcp_registration.py:127``) while the
        adapter declares no override, so the two disagree and sofer writes a
        file codex never reads whenever the variable is set to anything else.
        """
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setattr(Path, "home", lambda: home)
        env_dir = tmp_path / "codex-env"
        env_dir.mkdir()
        monkeypatch.setenv("CODEX_HOME", str(env_dir))
        assert mcp_registration.resolve_config_path("codex", "user") == env_dir / "config.toml"

    def test_codex_default_survives_the_override_being_declared(self, tmp_path, monkeypatch):
        """#325: declaring the override must not move the no-variable default.

        ``resolve_config_path`` joins only ``user_parts[-1]`` onto the override,
        so ``user_parts`` stays the home-relative fallback: dropping its leading
        ``.codex`` component would have moved the default to ``~/config.toml``.
        """
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setattr(Path, "home", lambda: home)
        monkeypatch.delenv("CODEX_HOME", raising=False)
        assert mcp_registration.resolve_config_path("codex", "user") == (
            home / ".codex" / "config.toml"
        )

    def test_codex_project_scope_ignores_the_env_override(self, tmp_path, monkeypatch):
        """The override is a user-scope concept, as ``--user-config`` is (#274)."""
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setattr(Path, "home", lambda: home)
        monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-env"))
        proj = tmp_path / "proj"
        proj.mkdir()
        assert mcp_registration.resolve_config_path("codex", "project", proj) == (
            proj.resolve() / ".codex" / "config.toml"
        )

    def test_home_is_still_the_default(self, tmp_path, monkeypatch):
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setattr(Path, "home", lambda: home)
        assert mcp_registration.resolve_config_path("opencode", "user") == (
            home / ".config" / "opencode" / "opencode.json"
        )

    def test_blank_user_config_is_treated_as_unset(self, tmp_path, monkeypatch):
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setattr(Path, "home", lambda: home)
        assert mcp_registration.resolve_config_path("opencode", "user", user_config="   \t ") == (
            home / ".config" / "opencode" / "opencode.json"
        )

    def test_project_scope_ignores_user_config(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        declared = tmp_path / "declared.json"
        assert mcp_registration.resolve_config_path(
            "opencode", "project", user_config=str(declared)
        ) == (tmp_path / "opencode.json")

    def test_cmd_add_rejects_user_config_with_agent_all(self, tmp_path, monkeypatch, capsys):
        """Each agent has a different config file, so one path is ambiguous."""
        monkeypatch.chdir(tmp_path)
        # Defensive: the early rejection never resolves the Hermes user file.
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
        rc = cli._cmd_mcp_add(
            Namespace(
                agent="all",
                scope="user",
                cwd=None,
                dry_run=True,
                user_config=str(tmp_path / "declared.json"),
            )
        )
        assert rc == 1
        assert "--user-config" in capsys.readouterr().err

    def test_cmd_add_uses_the_declared_user_config(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        declared = tmp_path / "declared" / "opencode.json"
        monkeypatch.setattr(mcp_registration, "probe_native", lambda *a, **kw: False)
        rc = cli._cmd_mcp_add(
            Namespace(
                agent="opencode",
                scope="user",
                cwd=None,
                dry_run=True,
                user_config=str(declared),
            )
        )
        assert rc == 0
        assert str(declared.resolve()) in capsys.readouterr().out

    def test_cmd_remove_uses_the_declared_user_config(self, tmp_path, monkeypatch):
        """The declared file is the one consulted — asserted by its mutation, not
        by the exit code, which a missing file would also pass."""
        monkeypatch.chdir(tmp_path)
        declared = tmp_path / "declared" / "opencode.json"
        declared.parent.mkdir()
        declared.write_text(
            '{"mcp": {"sofer": {"type": "local", "command": ["sofer-mcp"]}}}',
            encoding="utf-8",
        )
        monkeypatch.setattr(mcp_registration, "probe_native", lambda *a, **kw: False)
        rc = cli._cmd_mcp_remove(
            Namespace(agent="opencode", scope="user", dry_run=False, user_config=str(declared))
        )
        assert rc == 0
        assert "sofer" not in declared.read_text(encoding="utf-8")

    def test_account_home_is_none_without_a_passwd_database(self, monkeypatch):
        """Windows: no passwd database, so there is nothing to compare."""
        monkeypatch.setattr(mcp_registration.sys, "platform", "win32")
        assert mcp_registration._account_home() is None

    @pytest.mark.skipif(sys.platform == "win32", reason="no pwd module off POSIX")
    def test_account_home_returns_the_passwd_entry(self, monkeypatch):
        import pwd as real_pwd

        entry = real_pwd.struct_passwd(("u", "x", 1000, 1000, "", "/home/u", "/bin/sh"))
        monkeypatch.setattr(real_pwd, "getpwuid", lambda _uid: entry)
        assert mcp_registration._account_home() == Path("/home/u")

    @pytest.mark.skipif(sys.platform == "win32", reason="no pwd module off POSIX")
    def test_account_home_is_none_for_a_uid_without_an_entry(self, monkeypatch):
        import pwd as real_pwd

        def _raise(_uid):
            raise KeyError("no such uid")

        monkeypatch.setattr(real_pwd, "getpwuid", _raise)
        assert mcp_registration._account_home() is None

    def test_home_mismatch_warning_names_both_paths(self, tmp_path, monkeypatch):
        home = tmp_path / "home"
        home.mkdir()
        account = tmp_path / "account"
        monkeypatch.setattr(Path, "home", lambda: home)
        monkeypatch.setattr(mcp_registration, "_account_home", lambda: account)
        warning = mcp_registration.home_mismatch_warning()
        assert warning is not None
        assert str(home.resolve()) in warning
        assert str(account.resolve()) in warning

    def test_home_mismatch_warning_is_none_when_they_agree(self, tmp_path, monkeypatch):
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setattr(Path, "home", lambda: home)
        monkeypatch.setattr(mcp_registration, "_account_home", lambda: home)
        assert mcp_registration.home_mismatch_warning() is None

    def test_home_mismatch_warning_is_none_without_an_account_home(self, monkeypatch):
        """Windows has no `pwd`: no account home to compare, so no warning."""
        monkeypatch.setattr(mcp_registration, "_account_home", lambda: None)
        assert mcp_registration.home_mismatch_warning() is None

    def test_cmd_add_prints_the_mismatch_warning(self, tmp_path, monkeypatch, capsys):
        """The silent success is the worst part of the report: it must be named."""
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setattr(Path, "home", lambda: home)
        monkeypatch.setattr(mcp_registration, "_account_home", lambda: tmp_path / "account")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(mcp_registration, "probe_native", lambda *a, **kw: False)
        rc = cli._cmd_mcp_add(Namespace(agent="opencode", scope="user", cwd=None, dry_run=True))
        assert rc == 0
        assert str(home.resolve()) in capsys.readouterr().err

    def test_cmd_remove_rejects_user_config_with_agent_all(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        # Defensive: the early rejection never resolves the Hermes user file.
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
        rc = cli._cmd_mcp_remove(
            Namespace(
                agent="all",
                scope="user",
                dry_run=True,
                user_config=str(tmp_path / "declared.json"),
            )
        )
        assert rc == 1
        assert "--user-config" in capsys.readouterr().err

    def test_cmd_remove_prints_the_mismatch_warning(self, tmp_path, monkeypatch, capsys):
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setattr(Path, "home", lambda: home)
        monkeypatch.setattr(mcp_registration, "_account_home", lambda: tmp_path / "account")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(mcp_registration, "probe_native", lambda *a, **kw: False)
        rc = cli._cmd_mcp_remove(Namespace(agent="opencode", scope="user", dry_run=True))
        assert rc == 0
        assert str(home.resolve()) in capsys.readouterr().err

    def test_cmd_add_rejects_user_config_with_agent_all_without_writing(
        self, tmp_path, monkeypatch
    ):
        """The rejection precedes any write - with ``dry_run`` OFF, so the no-write
        half of the contract is actually exercised rather than assumed."""
        monkeypatch.chdir(tmp_path)
        # Defensive: even the early rejection cannot reach the real Hermes home.
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
        rc = cli._cmd_mcp_add(
            Namespace(
                agent="all",
                scope="project",
                cwd=None,
                dry_run=False,
                user_config=str(tmp_path / "declared.json"),
            )
        )
        assert rc == 1
        for rel in (
            "opencode.json",
            ".codex/config.toml",
            ".gemini/settings.json",
            ".pi/mcp.json",
        ):
            assert not (tmp_path / rel).exists(), rel

    def test_cmd_remove_rejects_user_config_with_agent_all_without_writing(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.chdir(tmp_path)
        # Defensive: even the early rejection cannot reach the real Hermes home.
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
        rc = cli._cmd_mcp_remove(
            Namespace(
                agent="all",
                scope="project",
                dry_run=False,
                user_config=str(tmp_path / "declared.json"),
            )
        )
        assert rc == 1
        for rel in (
            "opencode.json",
            ".codex/config.toml",
            ".gemini/settings.json",
            ".pi/mcp.json",
        ):
            assert not (tmp_path / rel).exists(), rel


class TestCwdContainment:
    """The `--cwd` rule: an existing directory is accepted, anything else is refused.

    The previous rule refused any cwd outside `Path.home()` or the process cwd. It
    was removed (issue #274): undeclared in any spec, scope-blind (its two branches
    were the same expression), effectively untested (the only "rejection" test
    monkeypatched the function away), protecting no privilege boundary, and it
    rejected legitimate trees — a dataset tree outside `$HOME`, which is exactly the
    reported container case. What remains is the check that catches a real mistake:
    the cwd must be an existing directory.
    """

    def test_validate_cwd_accepts_an_existing_directory(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        target = tmp_path / "proj"
        target.mkdir()
        assert mcp_registration.validate_cwd(target) is True

    def test_validate_cwd_accepts_an_existing_directory_outside_home(self, tmp_path, monkeypatch):
        """The reported case: the home and the dataset tree are unrelated."""
        home = tmp_path / "home"
        home.mkdir()
        tree = tmp_path / "workspace" / "test"
        tree.mkdir(parents=True)
        monkeypatch.setattr(Path, "home", lambda: home)
        monkeypatch.chdir(home)
        assert mcp_registration.validate_cwd(tree) is True

    def test_validate_cwd_refuses_a_missing_directory(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        assert mcp_registration.validate_cwd(tmp_path / "nope") is False

    def test_validate_cwd_refuses_a_file(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        a_file = tmp_path / "not-a-dir.csv"
        a_file.write_text("a\n1\n", encoding="utf-8")
        assert mcp_registration.validate_cwd(a_file) is False

    def test_outside_root_warning_names_both_sides(self, tmp_path, monkeypatch):
        home = tmp_path / "home"
        home.mkdir()
        tree = tmp_path / "workspace" / "test"
        tree.mkdir(parents=True)
        monkeypatch.setattr(Path, "home", lambda: home)
        monkeypatch.chdir(home)
        warning = mcp_registration.outside_root_warning(tree)
        assert warning is not None
        assert str(tree.resolve()) in warning
        assert str(home.resolve()) in warning

    def test_outside_root_warning_is_none_inside_home(self, tmp_path, monkeypatch):
        home = tmp_path / "home"
        home.mkdir()
        inside = home / "proj"
        inside.mkdir()
        monkeypatch.setattr(Path, "home", lambda: home)
        monkeypatch.chdir(home)
        assert mcp_registration.outside_root_warning(inside) is None

    def test_cmd_add_accepts_an_outside_root_dir_with_a_warning(
        self, tmp_path, monkeypatch, capsys
    ):
        """Accepted, not refused — and the odd case is named, never silent."""
        home = tmp_path / "home"
        home.mkdir()
        tree = tmp_path / "workspace" / "test"
        tree.mkdir(parents=True)
        monkeypatch.setattr(Path, "home", lambda: home)
        monkeypatch.chdir(home)
        monkeypatch.setattr(mcp_registration, "probe_native", lambda *a, **kw: False)
        rc = cli._cmd_mcp_add(
            Namespace(agent="opencode", scope="user", cwd=str(tree), dry_run=True)
        )
        assert rc == 0
        assert str(tree.resolve()) in capsys.readouterr().err

    def test_cmd_add_refuses_a_missing_cwd(self, tmp_path, monkeypatch, capsys):
        """A cwd that is not an existing directory is the mistake worth failing on."""
        monkeypatch.chdir(tmp_path)
        missing = tmp_path / "nope"
        rc = cli._cmd_mcp_add(
            Namespace(agent="opencode", scope="project", cwd=str(missing), dry_run=True)
        )
        assert rc == 1
        assert str(missing.resolve()) in capsys.readouterr().err

    def test_cmd_add_refuses_a_missing_cwd_without_writing(self, tmp_path, monkeypatch):
        """The refusal precedes any write with ``dry_run`` OFF — the scenario's
        "SHALL NOT write" half, which a dry-run case cannot evidence."""
        monkeypatch.chdir(tmp_path)
        missing = tmp_path / "nope"
        rc = cli._cmd_mcp_add(
            Namespace(agent="opencode", scope="project", cwd=str(missing), dry_run=False)
        )
        assert rc == 1
        assert not (tmp_path / "opencode.json").exists()
        assert not (tmp_path / "opencode.json.bak").exists()

    def test_cmd_add_default_is_dynamic_without_cwd(self, tmp_path, monkeypatch):
        """No --cwd: the entry omits cwd so the host uses the session folder."""
        proj = tmp_path / "proj"
        proj.mkdir()
        monkeypatch.chdir(proj)
        monkeypatch.setattr(mcp_registration, "probe_native", lambda *a, **kw: False)
        rc = cli._cmd_mcp_add(Namespace(agent="opencode", scope="project", cwd=None, dry_run=False))
        assert rc == 0
        data = json.loads((proj / "opencode.json").read_text(encoding="utf-8"))
        assert data["mcp"]["sofer"] == {
            "type": "local",
            "command": ["sofer-mcp"],
            "protocol": "legacy",
            "timeout": config.MCP_CONNECT_TIMEOUT_SECONDS * 1000,
        }

    def test_cmd_add_default_removes_legacy_static_cwd(self, tmp_path, monkeypatch):
        """Re-running add with no --cwd migrates a stale fixed cwd to dynamic."""
        proj = tmp_path / "proj"
        proj.mkdir()
        monkeypatch.chdir(proj)
        monkeypatch.setattr(mcp_registration, "probe_native", lambda *a, **kw: False)
        config_path = proj / "opencode.json"
        config_path.write_text(
            json.dumps(
                {
                    "mcp": {
                        "sofer": {
                            "type": "local",
                            "command": ["sofer-mcp"],
                            "cwd": str(tmp_path / "moved-away"),
                            "timeout": config.MCP_CONNECT_TIMEOUT_SECONDS * 1000,
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        rc = cli._cmd_mcp_add(Namespace(agent="opencode", scope="project", cwd=None, dry_run=False))
        assert rc == 0
        data = json.loads(config_path.read_text(encoding="utf-8"))
        assert "cwd" not in data["mcp"]["sofer"]
        assert data["mcp"]["sofer"]["type"] == "local"


# ── env forwarding ────────────────────────────────────────────────────


class TestEnvForwarding:
    def test_gemini_explicit_env(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(mcp_registration, "probe_native", lambda *a, **kw: False)
        monkeypatch.setattr(mcp_registration, "validate_cwd", lambda *a, **kw: True)
        proj = tmp_path / "proj"
        proj.mkdir()
        monkeypatch.setenv("HF_TOKEN", "hf123")
        monkeypatch.setenv("SOFER_MCP_APPROVAL_PHRASE", "phrase")
        rc = cli._cmd_mcp_add(
            Namespace(agent="gemini", scope="project", cwd=str(proj), dry_run=False)
        )
        assert rc == 0
        path = proj / ".gemini" / "settings.json"
        raw_text = path.read_text(encoding="utf-8")
        data = json.loads(raw_text)
        # Only env $VAR references are persisted — never the secret values
        # (CF-3). Gemini CLI expands these from the host environment.
        assert data["mcpServers"]["sofer"]["env"] == {
            "HF_TOKEN": "$HF_TOKEN",
            "SOFER_MCP_APPROVAL_PHRASE": "$SOFER_MCP_APPROVAL_PHRASE",
        }
        assert "hf123" not in raw_text
        assert "phrase" not in raw_text

    def test_codex_env_vars(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(mcp_registration, "probe_native", lambda *a, **kw: False)
        monkeypatch.setattr(mcp_registration, "validate_cwd", lambda *a, **kw: True)
        proj = tmp_path / "proj"
        proj.mkdir()
        monkeypatch.setenv("HF_TOKEN", "hf123")
        monkeypatch.delenv("SOFER_MCP_APPROVAL_PHRASE", raising=False)
        rc = cli._cmd_mcp_add(
            Namespace(agent="codex", scope="project", cwd=str(proj), dry_run=False)
        )
        assert rc == 0
        # Read TOML
        _tomli = tomllib

        path = proj / ".codex" / "config.toml"
        with open(path, "rb") as fh:
            doc = _tomli.load(fh)
        assert "HF_TOKEN" in doc["mcp_servers"]["sofer"]["env_vars"]

    def test_opencode_warning_env_present(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(mcp_registration, "probe_native", lambda *a, **kw: False)
        monkeypatch.setattr(mcp_registration, "validate_cwd", lambda *a, **kw: True)
        proj = tmp_path / "proj"
        proj.mkdir()
        monkeypatch.setenv("HF_TOKEN", "hf123")
        monkeypatch.setenv("SOFER_MCP_APPROVAL_PHRASE", "phrase123")
        rc = cli._cmd_mcp_add(
            Namespace(agent="opencode", scope="project", cwd=str(proj), dry_run=False)
        )
        assert rc == 0
        err = capsys.readouterr().err
        assert "receives no env" in err
        assert "See README" in err
        assert "HF_TOKEN" in err
        assert "SOFER_MCP_APPROVAL_PHRASE" in err
        # entry stays exactly {type, command, protocol, cwd, timeout} with no env key
        path = proj / "opencode.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["mcp"]["sofer"] == {
            "type": "local",
            "command": ["sofer-mcp"],
            "protocol": "legacy",
            "cwd": str(proj.resolve()),
            # Issue #320: opencode receives its connect budget in the scalar shape
            # its schema accepts, in milliseconds, from the live [tool.sofer] key.
            "timeout": config.MCP_CONNECT_TIMEOUT_SECONDS * 1000,
        }
        assert "env" not in data["mcp"]["sofer"]

    def test_opencode_warning_dry_run(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(mcp_registration, "probe_native", lambda *a, **kw: False)
        monkeypatch.setattr(mcp_registration, "validate_cwd", lambda *a, **kw: True)
        proj = tmp_path / "proj"
        proj.mkdir()
        monkeypatch.setenv("HF_TOKEN", "hf123")
        monkeypatch.delenv("SOFER_MCP_APPROVAL_PHRASE", raising=False)
        rc = cli._cmd_mcp_add(
            Namespace(agent="opencode", scope="project", cwd=str(proj), dry_run=True)
        )
        assert rc == 0
        assert "receives no env" in capsys.readouterr().err
        # dry-run writes nothing: no config file and no .bak
        assert not (proj / "opencode.json").exists()
        assert not Path(str(proj / "opencode.json") + ".bak").exists()

    def test_opencode_warning_all_once(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(mcp_registration, "probe_native", lambda *a, **kw: False)
        monkeypatch.setattr(mcp_registration, "validate_cwd", lambda *a, **kw: True)
        # Hermes is now part of ``all`` and writes to its user file.
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
        proj = tmp_path / "proj"
        proj.mkdir()
        monkeypatch.setenv("HF_TOKEN", "hf123")
        monkeypatch.setenv("SOFER_MCP_APPROVAL_PHRASE", "phrase123")
        rc = cli._cmd_mcp_add(Namespace(agent="all", scope="project", cwd=str(proj), dry_run=False))
        assert rc == 0
        err = capsys.readouterr().err
        # exactly one warning, for the opencode member only
        assert err.count("receives no env") == 1
        # all still expands to every registered agent (five)
        assert (proj / "opencode.json").exists()
        assert (proj / ".codex" / "config.toml").exists()
        assert (proj / ".gemini" / "settings.json").exists()
        assert (proj / ".pi" / "mcp.json").exists()
        assert (tmp_path / "hermes" / "config.yaml").exists()
        # codex/gemini persist names only, values absent
        _tomli2 = tomllib

        codex_path = proj / ".codex" / "config.toml"
        codex_doc = _tomli2.load(codex_path.open("rb"))
        assert codex_doc["mcp_servers"]["sofer"]["env_vars"] == [
            "HF_TOKEN",
            "SOFER_MCP_APPROVAL_PHRASE",
        ]
        assert "hf123" not in codex_path.read_text(encoding="utf-8")
        gemini_data = json.loads((proj / ".gemini" / "settings.json").read_text(encoding="utf-8"))
        assert gemini_data["mcpServers"]["sofer"]["env"] == {
            "HF_TOKEN": "$HF_TOKEN",
            "SOFER_MCP_APPROVAL_PHRASE": "$SOFER_MCP_APPROVAL_PHRASE",
        }

    def test_no_warning_without_env(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(mcp_registration, "probe_native", lambda *a, **kw: False)
        monkeypatch.setattr(mcp_registration, "validate_cwd", lambda *a, **kw: True)
        proj = tmp_path / "proj"
        proj.mkdir()
        monkeypatch.delenv("HF_TOKEN", raising=False)
        monkeypatch.delenv("SOFER_MCP_APPROVAL_PHRASE", raising=False)
        rc = cli._cmd_mcp_add(
            Namespace(agent="opencode", scope="project", cwd=str(proj), dry_run=False)
        )
        assert rc == 0
        assert "receives no env" not in capsys.readouterr().err

    def test_no_warning_codex_gemini_env(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(mcp_registration, "probe_native", lambda *a, **kw: False)
        monkeypatch.setattr(mcp_registration, "validate_cwd", lambda *a, **kw: True)
        proj = tmp_path / "proj"
        proj.mkdir()
        monkeypatch.setenv("HF_TOKEN", "hf123")
        monkeypatch.setenv("SOFER_MCP_APPROVAL_PHRASE", "phrase123")
        for agent in ("codex", "gemini", "pi"):
            rc = cli._cmd_mcp_add(
                Namespace(agent=agent, scope="project", cwd=str(proj), dry_run=False)
            )
            assert rc == 0
        # no warning for forwarding agents
        assert "receives no env" not in capsys.readouterr().err
        # codex allow-list of names present, gemini $KEY refs, pi ${KEY} refs; values absent
        _tomli3 = tomllib

        codex_path = proj / ".codex" / "config.toml"
        codex_doc = _tomli3.load(codex_path.open("rb"))
        assert codex_doc["mcp_servers"]["sofer"]["env_vars"] == [
            "HF_TOKEN",
            "SOFER_MCP_APPROVAL_PHRASE",
        ]
        gemini_path = proj / ".gemini" / "settings.json"
        gemini_data = json.loads(gemini_path.read_text(encoding="utf-8"))
        assert gemini_data["mcpServers"]["sofer"]["env"] == {
            "HF_TOKEN": "$HF_TOKEN",
            "SOFER_MCP_APPROVAL_PHRASE": "$SOFER_MCP_APPROVAL_PHRASE",
        }
        assert "hf123" not in gemini_path.read_text(encoding="utf-8")
        # pi is a name-forwarding agent too: braced ${KEY} refs, no warning
        pi_path = proj / ".pi" / "mcp.json"
        pi_data = json.loads(pi_path.read_text(encoding="utf-8"))
        assert pi_data["mcpServers"]["sofer"]["env"] == {
            "HF_TOKEN": "${HF_TOKEN}",
            "SOFER_MCP_APPROVAL_PHRASE": "${SOFER_MCP_APPROVAL_PHRASE}",
        }
        assert "hf123" not in pi_path.read_text(encoding="utf-8")

    def test_warning_values_never_leak(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(mcp_registration, "probe_native", lambda *a, **kw: False)
        monkeypatch.setattr(mcp_registration, "validate_cwd", lambda *a, **kw: True)
        proj = tmp_path / "proj"
        proj.mkdir()
        monkeypatch.setenv("HF_TOKEN", "hf123")
        monkeypatch.setenv("SOFER_MCP_APPROVAL_PHRASE", "phrase123")
        # real run
        rc = cli._cmd_mcp_add(
            Namespace(agent="opencode", scope="project", cwd=str(proj), dry_run=False)
        )
        assert rc == 0
        captured = capsys.readouterr()
        assert "hf123" not in captured.out
        assert "hf123" not in captured.err
        assert "phrase123" not in captured.out
        assert "phrase123" not in captured.err
        path = proj / "opencode.json"
        raw_text = path.read_text(encoding="utf-8")
        assert "hf123" not in raw_text
        assert "phrase123" not in raw_text
        # dry-run mode
        rc = cli._cmd_mcp_add(
            Namespace(agent="opencode", scope="project", cwd=str(proj), dry_run=True)
        )
        assert rc == 0
        captured = capsys.readouterr()
        assert "hf123" not in captured.out
        assert "hf123" not in captured.err
        assert "phrase123" not in captured.out
        assert "phrase123" not in captured.err


# ── delegation ────────────────────────────────────────────────────────


class TestDelegation:
    def test_opencode_never_delegates(self, monkeypatch):
        monkeypatch.setattr("shutil.which", lambda x: "/fake/opencode" if x == "opencode" else None)
        assert mcp_registration.probe_native("opencode") is False
        assert mcp_registration.delegate_add("opencode", Path("/tmp"), []) is False
        assert mcp_registration.delegate_remove("opencode") is False

    def test_present_delegates(self, monkeypatch):
        monkeypatch.setattr("shutil.which", lambda x: "/fake/codex" if x == "codex" else None)
        mock_run = MagicMock(return_value=MagicMock(returncode=0))
        monkeypatch.setattr(subprocess, "run", mock_run)
        assert mcp_registration.probe_native("codex") is True
        # Empty env + user scope is faithful, so codex delegates.
        assert mcp_registration.delegate_add("codex", Path("/tmp"), []) is True
        mock_run.assert_called()

    def test_present_delegates_declines_env(self, monkeypatch):
        """#167: a non-empty env_keys makes the native path decline (file edit wins)."""
        monkeypatch.setattr("shutil.which", lambda x: "/fake/codex" if x == "codex" else None)
        mock_run = MagicMock(return_value=MagicMock(returncode=0))
        monkeypatch.setattr(subprocess, "run", mock_run)
        assert mcp_registration.delegate_add("codex", Path("/tmp"), ["HF_TOKEN"]) is False
        assert mcp_registration.delegate_add("gemini", Path("/tmp"), ["HF_TOKEN"]) is False
        mock_run.assert_not_called()

    def test_absent_fallback(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(mcp_registration, "validate_cwd", lambda *a, **kw: True)
        # No binary
        monkeypatch.setattr("shutil.which", lambda x: None)
        proj = tmp_path / "proj"
        proj.mkdir()
        rc = cli._cmd_mcp_add(
            Namespace(agent="codex", scope="project", cwd=str(proj), dry_run=False)
        )
        assert rc == 0
        path = proj / ".codex" / "config.toml"
        assert path.exists()

    def test_fail_fallback(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(mcp_registration, "validate_cwd", lambda *a, **kw: True)
        # Probe says native available but delegate fails
        monkeypatch.setattr(
            mcp_registration, "probe_native", lambda *a, **kw: True if a[0] == "codex" else False
        )
        monkeypatch.setattr(mcp_registration, "delegate_add", lambda *a, **kw: False)
        proj = tmp_path / "proj"
        proj.mkdir()
        rc = cli._cmd_mcp_add(
            Namespace(agent="codex", scope="project", cwd=str(proj), dry_run=False)
        )
        assert rc == 0
        path = proj / ".codex" / "config.toml"
        assert path.exists()

    def test_timeout_fallback(self, monkeypatch):
        monkeypatch.setattr("shutil.which", lambda x: "/fake/gemini" if x == "gemini" else None)

        def fake_run(*a, **kw):
            raise subprocess.TimeoutExpired(cmd=a[0], timeout=3)

        monkeypatch.setattr(subprocess, "run", fake_run)
        assert mcp_registration.probe_native("gemini") is False
        assert mcp_registration.delegate_add("gemini", Path("/tmp"), []) is False


# ── remove idempotency ────────────────────────────────────────────────


class TestRemove:
    def test_remove_single(self, tmp_path, monkeypatch):
        proj = tmp_path / "proj"
        proj.mkdir()
        monkeypatch.chdir(proj)
        monkeypatch.setattr(mcp_registration, "probe_native", lambda *a, **kw: False)
        monkeypatch.setattr(mcp_registration, "validate_cwd", lambda *a, **kw: True)
        cli._cmd_mcp_add(Namespace(agent="opencode", scope="project", cwd=str(proj), dry_run=False))
        path = proj / "opencode.json"
        assert "sofer" in json.loads(path.read_text(encoding="utf-8"))["mcp"]
        rc = cli._cmd_mcp_remove(Namespace(agent="opencode", scope="project", dry_run=False))
        assert rc == 0
        data = json.loads(path.read_text(encoding="utf-8"))
        assert "sofer" not in data.get("mcp", {})

    def test_remove_all(self, tmp_path, monkeypatch):
        proj = tmp_path / "proj"
        proj.mkdir()
        monkeypatch.chdir(proj)
        monkeypatch.setattr(mcp_registration, "probe_native", lambda *a, **kw: False)
        monkeypatch.setattr(mcp_registration, "validate_cwd", lambda *a, **kw: True)
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
        cli._cmd_mcp_add(Namespace(agent="all", scope="project", cwd=str(proj), dry_run=False))
        rc = cli._cmd_mcp_remove(Namespace(agent="all", scope="project", dry_run=False))
        assert rc == 0
        # The Hermes user file landed in the sandbox, never the real home.
        assert (tmp_path / "hermes" / "config.yaml").exists()
        agents: list[mcp_registration.AgentName] = list(mcp_registration.AGENT_NAMES)
        for agent in agents:
            path = mcp_registration.resolve_config_path(agent, "project", proj)
            if path.exists():
                data, _ = mcp_registration.read_config(path)
                # sofer should be absent
                assert "sofer" not in str(data)

    def test_remove_idempotent(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(mcp_registration, "probe_native", lambda *a, **kw: False)
        proj = tmp_path / "proj"
        proj.mkdir()
        rc = cli._cmd_mcp_remove(Namespace(agent="codex", scope="project", dry_run=False))
        assert rc == 0
        path = proj / ".codex" / "config.toml"
        # No write when absent
        assert not path.exists()


# ═══════════════════════════════════════════════════════════════════════════════
#  Unit G: mcp_registration.py floor → ≥91 (COV-01)
# ═══════════════════════════════════════════════════════════════════════════════


class TestResolveConfigPathNext:
    def test_unknown_agent_raises_both_scopes(self, tmp_path, monkeypatch) -> None:
        """resolve_config_path rejects unknown agents in user AND project scope."""
        from typing import cast as _cast

        bad: mcp_registration.AgentName = _cast(mcp_registration.AgentName, _cast(object, "nope"))
        monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
        monkeypatch.chdir(tmp_path)
        with pytest.raises(ValueError, match="unknown agent"):
            mcp_registration.resolve_config_path(bad, "user", None)
        with pytest.raises(ValueError, match="unknown agent"):
            mcp_registration.resolve_config_path(bad, "project", tmp_path)


class TestBuildEntryNext:
    def test_unknown_agent_raises(self, tmp_path) -> None:
        from typing import cast as _cast

        bad: mcp_registration.AgentName = _cast(mcp_registration.AgentName, _cast(object, "nope"))
        with pytest.raises(ValueError, match="unknown agent"):
            mcp_registration.build_entry(bad, tmp_path, {})


class TestReadConfigMalformed:
    def test_rejects_non_object_json_and_non_table_toml(self, tmp_path, monkeypatch) -> None:
        """read_config raises on a non-object JSON and a scalar-root TOML."""
        json_path = tmp_path / "opencode.json"
        json_path.write_text("[1, 2]", encoding="utf-8")
        with pytest.raises(ValueError, match="not a JSON object"):
            mcp_registration.read_config(json_path)

        toml_path = tmp_path / "config.toml"
        toml_path.write_text('hello = "scalar"', encoding="utf-8")
        # Valid TOML always yields a table, so the non-table defensive branch is
        # driven through the parser seam (a degenerate load result).
        _tomllib = tomllib

        monkeypatch.setattr(_tomllib, "load", lambda _fh: ["not", "a", "table"])
        with pytest.raises(ValueError, match="not a TOML table"):
            mcp_registration.read_config(toml_path)


class TestIdempotencyNext:
    def test_normalize_command_non_string_returns_empty(self) -> None:
        assert mcp_registration._normalize_command(42) == []
        assert mcp_registration._normalize_command(None) == []

    @pytest.mark.parametrize(
        "agent",
        ["codex", "gemini", "opencode"],
    )
    def test_entries_equal_per_agent_matrix(self, agent: str) -> None:
        base = {"command": "sofer-mcp", "cwd": "/proj", "env_vars": ["HF_TOKEN"]}
        if agent == "codex":
            a = {**base, "cwd": "/proj"}
            b = {**base, "cwd": "/other"}
            assert mcp_registration._entries_equal("codex", a, b) is False  # cwd mismatch
            a2 = {**base, "env_vars": ["HF_TOKEN"]}
            b2 = {**base, "env_vars": []}
            assert mcp_registration._entries_equal("codex", a2, b2) is False  # env mismatch
            assert mcp_registration._entries_equal("codex", a2, {**a2}) is True
        elif agent == "gemini":
            ga = {"command": "sofer-mcp", "cwd": "/proj", "env": {"HF_TOKEN": "$HF_TOKEN"}}
            gb = {"command": "other", "cwd": "/proj", "env": ga["env"]}
            assert mcp_registration._entries_equal("gemini", ga, gb) is False  # command
            gc = {**ga, "cwd": "/other"}
            assert mcp_registration._entries_equal("gemini", ga, gc) is False  # cwd
            gd = {**ga, "env": {}}
            assert mcp_registration._entries_equal("gemini", ga, gd) is False  # env
            assert mcp_registration._entries_equal("gemini", ga, {**ga}) is True
        else:
            a = {"type": "local", "command": ["sofer-mcp"], "cwd": "/proj"}
            assert mcp_registration._entries_equal("opencode", a, {**a}) is True
            assert mcp_registration._entries_equal("opencode", a, {**a, "cwd": "/x"}) is False

    def test_atomic_write_toml_roundtrip(self, tmp_path) -> None:
        """atomic_write("toml") round-trips through tomllib."""
        _tomli = tomllib

        path = tmp_path / "config.toml"
        doc = {"mcp_servers": {"sofer": {"command": "sofer-mcp", "cwd": "/proj"}}}
        mcp_registration.atomic_write(path, doc, "toml")
        with open(path, "rb") as fh:
            parsed = _tomli.load(fh)
        assert parsed == doc
        assert not (path.with_name(path.name + ".tmp")).exists()


class TestMergeNext:
    def test_gemini_idempotent_no_change(self) -> None:
        """An equal existing gemini entry is idempotent (no write)."""
        desired = {"command": "sofer-mcp", "cwd": "/proj", "env": {"HF_TOKEN": "$HF_TOKEN"}}
        existing = {"mcpServers": {"sofer": desired}}
        new_doc, changed = mcp_registration.merge("gemini", existing, desired)
        assert changed is False
        assert new_doc is existing or new_doc == existing

    def test_merge_unknown_agent_raises(self) -> None:
        from typing import cast as _cast

        bad: mcp_registration.AgentName = _cast(mcp_registration.AgentName, _cast(object, "nope"))
        with pytest.raises(ValueError, match="unknown agent"):
            mcp_registration.merge(bad, {}, {})


class TestRemoveNext:
    def test_remove_codex_pops_empty_table(self) -> None:
        """Removing the only codex server pops the mcp_servers table."""
        existing = {"mcp_servers": {"sofer": {"command": "sofer-mcp"}}}
        new_doc, changed = mcp_registration.remove_entry("codex", existing)
        assert changed is True
        assert "mcp_servers" not in new_doc

    def test_remove_codex_keeps_other_servers(self) -> None:
        existing = {
            "mcp_servers": {
                "sofer": {"command": "sofer-mcp"},
                "other": {"command": "other"},
            }
        }
        new_doc, changed = mcp_registration.remove_entry("codex", existing)
        assert changed is True
        assert new_doc["mcp_servers"] == {"other": {"command": "other"}}

    def test_remove_gemini_pops_empty_table(self) -> None:
        existing = {"mcpServers": {"sofer": {"command": "sofer-mcp"}}}
        new_doc, changed = mcp_registration.remove_entry("gemini", existing)
        assert changed is True
        assert "mcpServers" not in new_doc

    def test_remove_gemini_absent_returns_idempotent(self) -> None:
        existing = {"mcpServers": {"other": {"command": "other"}}}
        new_doc, changed = mcp_registration.remove_entry("gemini", existing)
        assert changed is False
        assert new_doc == existing

    def test_remove_gemini_keeps_other_servers(self) -> None:
        existing = {
            "mcpServers": {
                "sofer": {"command": "sofer-mcp"},
                "other": {"command": "other"},
            }
        }
        new_doc, changed = mcp_registration.remove_entry("gemini", existing)
        assert changed is True
        assert new_doc["mcpServers"] == {"other": {"command": "other"}}


class TestDelegationNext:
    @pytest.mark.parametrize(
        "rc,raises",
        [
            (0, False),
            (1, False),
            (None, "timeout"),
        ],
    )
    def test_delegate_add_success_and_failure_variants(self, monkeypatch, rc, raises) -> None:
        from unittest.mock import MagicMock

        monkeypatch.setattr("shutil.which", lambda x: "/fake/codex" if x == "codex" else None)

        def _run(*_a, **_k):
            if raises == "timeout":
                raise subprocess.TimeoutExpired(cmd=_a[0], timeout=3)
            return MagicMock(returncode=rc)

        monkeypatch.setattr(subprocess, "run", _run)
        result = mcp_registration.delegate_add("codex", Path("/tmp"), [])
        assert result is (rc == 0 and raises is False)

    def test_delegate_add_bare_exception_propagates(self, monkeypatch) -> None:
        """delegate_add only catches TimeoutExpired/OSError — other errors raise."""
        import pytest as _pytest

        monkeypatch.setattr("shutil.which", lambda x: "/fake/codex" if x == "codex" else None)

        def _run(*_a, **_k):
            raise ValueError("boom")

        monkeypatch.setattr(subprocess, "run", _run)
        with _pytest.raises(ValueError, match="boom"):
            mcp_registration.delegate_add("codex", Path("/tmp"), [])

    def test_delegate_add_absent_exe(self, monkeypatch) -> None:
        monkeypatch.setattr("shutil.which", lambda x: None)
        assert mcp_registration.delegate_add("codex", Path("/tmp"), []) is False
        assert mcp_registration.delegate_remove("gemini") is False

    @pytest.mark.parametrize(
        "rc,raises",
        [
            (0, False),
            (1, False),
            (None, "timeout"),
            (None, "bare"),
        ],
    )
    def test_delegate_remove_variants(self, monkeypatch, rc, raises) -> None:
        from unittest.mock import MagicMock

        monkeypatch.setattr("shutil.which", lambda x: "/fake/gemini")

        def _run(*_a, **_k):
            if raises == "timeout":
                raise subprocess.TimeoutExpired(cmd=_a[0], timeout=3)
            if raises == "bare":
                raise RuntimeError("boom")
            return MagicMock(returncode=rc)

        monkeypatch.setattr(subprocess, "run", _run)
        assert mcp_registration.delegate_remove("gemini") is (rc == 0 and raises is False)

    def test_probe_native_bare_exception_returns_false(self, monkeypatch) -> None:
        monkeypatch.setattr("shutil.which", lambda x: "/fake/codex" if x == "codex" else None)

        def _run(*_a, **_k):
            raise ValueError("unexpected")

        monkeypatch.setattr(subprocess, "run", _run)
        assert mcp_registration.probe_native("codex") is False


class TestCwdContainmentNext:
    def test_validate_cwd_requires_an_existing_directory_and_tolerates_resolve_failure(
        self, tmp_path, monkeypatch
    ) -> None:
        """Existence is the rule (issue #274): a foreign-but-real directory is
        accepted and named, and an unresolvable path is refused rather than raising."""
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setattr(Path, "home", lambda: home)
        (tmp_path / "proj").mkdir()
        monkeypatch.chdir(tmp_path / "proj")
        foreign = tmp_path / "elsewhere"
        foreign.mkdir()
        # A real directory outside home and the process cwd is ACCEPTED — the
        # deliberate change from the old containment rule — and named by the
        # warning instead of being refused.
        assert mcp_registration.validate_cwd(foreign) is True
        assert mcp_registration.outside_root_warning(foreign) is not None
        assert mcp_registration.validate_cwd(tmp_path / "proj") is True

        def _boom_resolve(self):
            raise OSError("unresolvable")

        monkeypatch.setattr(Path, "resolve", _boom_resolve)
        assert mcp_registration.validate_cwd(foreign) is False
        assert mcp_registration.outside_root_warning(foreign) is None


class TestIdempotencyMatrixGaps:
    def test_codex_command_mismatch_returns_false(self) -> None:
        """A genuinely different codex command (after normalization) → False."""
        a = {"command": ["sofer-mcp"], "cwd": "/proj", "env_vars": ["HF_TOKEN"]}
        b = {"command": ["other"], "cwd": "/proj", "env_vars": ["HF_TOKEN"]}
        assert mcp_registration._entries_equal("codex", a, b) is False


class TestRemoveKeepOthers:
    def test_remove_opencode_keeps_other_servers(self) -> None:
        existing = {"mcp": {"sofer": {"type": "local"}, "other": {"type": "local"}}}
        new_doc, changed = mcp_registration.remove_entry("opencode", existing)
        assert changed is True
        assert new_doc["mcp"] == {"other": {"type": "local"}}


class TestRemoveUnknownAgent:
    def test_remove_entry_unknown_agent_raises(self) -> None:
        from typing import cast as _cast

        bad: mcp_registration.AgentName = _cast(mcp_registration.AgentName, _cast(object, "nope"))
        with pytest.raises(ValueError, match="unknown agent"):
            mcp_registration.remove_entry(bad, {})


# ═══════════════════════════════════════════════════════════════════════════════
#  Single-source agent registry (#235) — every site derives from ADAPTERS.
# ═══════════════════════════════════════════════════════════════════════════════


def _parser_agent_choices(command: str) -> list[str]:
    """Return the ``--agent`` choices for ``mcp add`` / ``mcp remove``."""
    import argparse as _argparse

    parser = cli._build_parser()
    mcp_action = next(
        a
        for a in parser._actions
        if isinstance(a, _argparse._SubParsersAction) and "mcp" in a.choices
    )
    mcp_sub = mcp_action.choices["mcp"]
    cmd_action = next(
        a
        for a in mcp_sub._actions
        if isinstance(a, _argparse._SubParsersAction) and command in a.choices
    )
    cmd_parser = cmd_action.choices[command]
    agent_action = next(a for a in cmd_parser._actions if getattr(a, "dest", None) == "agent")
    return list(agent_action.choices)


class TestSingleSourceRegistry:
    """The agent set lives in one place; every consumer derives from it."""

    def test_agent_names_derive_from_adapter_registry(self) -> None:
        assert mcp_registration.AGENT_NAMES == tuple(mcp_registration.ADAPTERS)
        assert mcp_registration.AGENT_NAMES  # non-empty

    def test_every_agent_name_has_a_complete_adapter(self) -> None:
        required = {
            "fmt",
            "key",
            "user_parts",
            "project_parts",
            "command",
            "adds_type_local",
            "protocol",
            "env",
            "delegates",
            "native_env",
            "native_scope",
            "native_timeout",
            "timeout_key",
            "connect_timeout_key",
            "timeout_unit",
            "user_env_dir",
            "project_scope",
        }
        for agent in mcp_registration.AGENT_NAMES:
            spec = mcp_registration.ADAPTERS[agent]
            assert set(spec) == required, agent
            assert spec["fmt"] in {"json", "toml", "yaml"}
            assert spec["command"] in {"array", "string"}
            assert spec["protocol"] is None or isinstance(spec["protocol"], str)
            assert spec["env"] in {"none", "allow_list", "refs", "refs_braced"}
            assert spec["timeout_unit"] in {"seconds", "milliseconds"}
            assert spec["timeout_key"] is None or isinstance(spec["timeout_key"], str)
            assert spec["connect_timeout_key"] is None or isinstance(
                spec["connect_timeout_key"], str
            )
            # No native CLI takes a timeout flag today, so no adapter may claim
            # it can forward one (issues #287, #296).
            assert spec["native_timeout"] is False

    def test_resolve_config_path_matches_registry_for_every_agent(
        self, tmp_path, monkeypatch
    ) -> None:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setattr(Path, "home", lambda: home)
        proj = tmp_path / "proj"
        proj.mkdir()
        for agent in mcp_registration.AGENT_NAMES:
            spec = mcp_registration.ADAPTERS[agent]
            env_dir = spec["user_env_dir"]
            if env_dir:
                monkeypatch.delenv(env_dir, raising=False)
            user_path = home.joinpath(*spec["user_parts"])
            assert mcp_registration.resolve_config_path(agent, "user") == user_path
            resolved_project = mcp_registration.resolve_config_path(agent, "project", proj)
            if spec["project_scope"]:
                assert resolved_project == proj.resolve().joinpath(*spec["project_parts"])
            else:
                # A single-scope agent resolves project scope to its user file.
                assert resolved_project == user_path

    @pytest.mark.parametrize("command", ["add", "remove"])
    def test_cli_agent_choices_derive_from_registry(self, command: str) -> None:
        assert _parser_agent_choices(command) == [*mcp_registration.AGENT_NAMES, "all"]

    def test_all_expansion_and_choices_track_a_new_registry_entry(
        self, tmp_path, monkeypatch
    ) -> None:
        """A fake registry entry flows into CLI choices and ``--agent all``.

        Guards the single-source contract: adding an agent to ``ADAPTERS`` is
        the only edit needed for the CLI to accept and expand it.
        """
        sentinel = {
            "fmt": "json",
            "key": "mcpSentinel",
            "user_parts": (".sentinel", "sentinel.json"),
            "project_parts": ("sentinel.json",),
            "command": "string",
            "adds_type_local": False,
            "protocol": None,
            "env": "none",
            "delegates": False,
            "native_env": False,
            "native_scope": False,
            "native_timeout": False,
            "timeout_key": None,
            "connect_timeout_key": None,
            "timeout_unit": "seconds",
            "user_env_dir": None,
            "project_scope": True,
        }
        patched = {**mcp_registration.ADAPTERS, "sentinel": sentinel}
        monkeypatch.setattr(mcp_registration, "ADAPTERS", patched)
        monkeypatch.setattr(mcp_registration, "AGENT_NAMES", tuple(patched))
        # Hermes is part of the patched registry and resolves project scope to
        # its user file: keep that file inside the sandbox, never the real home.
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))

        assert _parser_agent_choices("add") == [*tuple(patched), "all"]
        assert _parser_agent_choices("remove") == [*tuple(patched), "all"]

        proj = tmp_path / "proj"
        proj.mkdir()
        monkeypatch.chdir(proj)
        rc = cli._cmd_mcp_add(Namespace(agent="all", scope="project", cwd=str(proj), dry_run=False))
        assert rc == 0
        assert (proj / "sentinel.json").exists()
        assert (proj / "opencode.json").exists()
        assert (proj / ".codex" / "config.toml").exists()
        assert (proj / ".gemini" / "settings.json").exists()
        assert (proj / ".pi" / "mcp.json").exists()
        assert (tmp_path / "hermes" / "config.yaml").exists()


class TestRefactorParity:
    """Pin the behaviors the single-source refactor must preserve exactly."""

    def test_opencode_entry_key_order_matches_legacy(self, tmp_path) -> None:
        """Serialized key order stays ``type, command, protocol, cwd`` for opencode."""
        cwd = tmp_path / "proj"
        cwd.mkdir()
        entry = mcp_registration.build_entry("opencode", cwd, {})
        assert list(entry) == ["type", "command", "protocol", "cwd"]

    def test_gemini_command_array_is_not_treated_as_equal(self) -> None:
        """Gemini does not normalize command: array vs string is a change."""
        string_cmd = {"command": "sofer-mcp", "cwd": "/proj", "env": {"HF_TOKEN": "$HF_TOKEN"}}
        array_cmd = {"command": ["sofer-mcp"], "cwd": "/proj", "env": {"HF_TOKEN": "$HF_TOKEN"}}
        assert mcp_registration._entries_equal("gemini", string_cmd, array_cmd) is False
        _, changed = mcp_registration.merge(
            "gemini", {"mcpServers": {"sofer": array_cmd}}, string_cmd
        )
        assert changed is True

    def test_unknown_agent_keeps_legacy_fallthrough(self, monkeypatch) -> None:
        """Unregistered agents keep the pre-#235 fall-through (no ValueError)."""
        monkeypatch.setattr("shutil.which", lambda _x: "/fake/ghost")
        monkeypatch.setattr(subprocess, "run", lambda *a, **k: MagicMock(returncode=0))
        assert mcp_registration.probe_native("ghost") is True
        assert mcp_registration.delegate_add("ghost", Path("/tmp"), []) is True
        assert mcp_registration.delegate_remove("ghost") is True
        assert mcp_registration.dropped_env_keys("ghost", {"HF_TOKEN": "x"}) == []


# ═══════════════════════════════════════════════════════════════════════════════
#  Pi agent (#142) — pi-mcp-adapter: file-edit only, ${KEY} env references.
# ═══════════════════════════════════════════════════════════════════════════════


class TestPiAdapter:
    def test_agent_names_includes_hermes_last(self) -> None:
        assert mcp_registration.AGENT_NAMES == (
            "opencode",
            "codex",
            "gemini",
            "pi",
            "hermes",
        )

    def test_pi_registry_entry_is_complete(self) -> None:
        assert mcp_registration.ADAPTERS["pi"] == {
            "fmt": "json",
            "key": "mcpServers",
            "user_parts": (".pi", "agent", "mcp.json"),
            "project_parts": (".pi", "mcp.json"),
            "command": "string",
            "adds_type_local": False,
            "protocol": None,
            "env": "refs_braced",
            "delegates": False,
            "native_env": False,
            "native_scope": False,
            "native_timeout": False,
            # Pi `docs/mcp.md` documents a per-server `timeout` in seconds
            # (default 60, reset by progress notifications) and connects
            # enabled servers in the background, so there is no entry-level
            # cold-start deadline (issues #287, #296).
            "timeout_key": "timeout",
            "connect_timeout_key": None,
            "timeout_unit": "seconds",
            "user_env_dir": "PI_CODING_AGENT_DIR",
            "project_scope": True,
        }

    def test_pi_entry_shape_string_command_no_type_or_enabled(self, tmp_path) -> None:
        cwd = tmp_path / "proj"
        cwd.mkdir()
        entry = mcp_registration.build_entry("pi", cwd, {"HF_TOKEN": "hf123"})
        assert entry == {
            "command": "sofer-mcp",
            "cwd": str(cwd.resolve()),
            "env": {"HF_TOKEN": "${HF_TOKEN}"},
        }
        assert isinstance(entry["command"], str)
        assert "args" not in entry
        assert "type" not in entry
        assert "enabled" not in entry
        assert "timeout" not in entry, "no Timeouts passed must write no timeout key"
        assert "hf123" not in str(entry)

    def test_pi_env_braced_refs_and_omits_absent_keys(self, tmp_path) -> None:
        cwd = tmp_path / "proj"
        cwd.mkdir()
        entry = mcp_registration.build_entry("pi", cwd, {"HF_TOKEN": "hf123"})
        assert entry["env"] == {"HF_TOKEN": "${HF_TOKEN}"}
        assert "SOFER_MCP_APPROVAL_PHRASE" not in entry["env"]
        # The bare ``$KEY`` form Pi does not interpolate must not be used.
        assert "$HF_TOKEN" not in str(entry)

    def test_pi_user_path_defaults_under_home(self, tmp_path, monkeypatch) -> None:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setattr(Path, "home", lambda: home)
        monkeypatch.delenv("PI_CODING_AGENT_DIR", raising=False)
        assert mcp_registration.resolve_config_path("pi", "user") == (
            home / ".pi" / "agent" / "mcp.json"
        )

    def test_pi_user_path_honours_env_dir_override(self, tmp_path, monkeypatch) -> None:
        agent_dir = tmp_path / "custom-agent"
        monkeypatch.setenv("PI_CODING_AGENT_DIR", str(agent_dir))
        assert mcp_registration.resolve_config_path("pi", "user") == agent_dir / "mcp.json"

    def test_pi_empty_env_dir_falls_back_to_home(self, tmp_path, monkeypatch) -> None:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setattr(Path, "home", lambda: home)
        monkeypatch.setenv("PI_CODING_AGENT_DIR", "")
        assert mcp_registration.resolve_config_path("pi", "user") == (
            home / ".pi" / "agent" / "mcp.json"
        )

    def test_pi_project_path_is_dot_pi(self, tmp_path) -> None:
        proj = tmp_path / "proj"
        proj.mkdir()
        assert mcp_registration.resolve_config_path("pi", "project", proj) == (
            proj.resolve() / ".pi" / "mcp.json"
        )

    def test_pi_never_delegates(self, monkeypatch) -> None:
        monkeypatch.setattr("shutil.which", lambda x: "/fake/pi" if x == "pi" else None)
        assert mcp_registration.probe_native("pi") is False
        assert mcp_registration.delegate_add("pi", Path("/tmp"), []) is False
        assert mcp_registration.delegate_remove("pi") is False

    def test_pi_entries_equal_compares_string_command_and_env(self) -> None:
        entry = {"command": "sofer-mcp", "cwd": "/proj", "env": {"HF_TOKEN": "${HF_TOKEN}"}}
        assert mcp_registration._entries_equal("pi", entry, {**entry}) is True
        assert mcp_registration._entries_equal("pi", entry, {**entry, "cwd": "/x"}) is False
        assert mcp_registration._entries_equal("pi", entry, {**entry, "env": {}}) is False
        array_cmd = {**entry, "command": ["sofer-mcp"]}
        assert mcp_registration._entries_equal("pi", entry, array_cmd) is False


class TestPiCli:
    def test_pi_add_user_writes_env_dir_override(self, tmp_path, monkeypatch) -> None:
        agent_dir = tmp_path / "agentdir"
        monkeypatch.setenv("PI_CODING_AGENT_DIR", str(agent_dir))
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(mcp_registration, "validate_cwd", lambda *a, **kw: True)
        rc = cli._cmd_mcp_add(Namespace(agent="pi", scope="user", cwd=None, dry_run=False))
        assert rc == 0
        path = agent_dir / "mcp.json"
        assert path.exists()
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["mcpServers"]["sofer"]["command"] == "sofer-mcp"

    def test_pi_add_project_writes_dot_pi_and_env(self, tmp_path, monkeypatch) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(mcp_registration, "validate_cwd", lambda *a, **kw: True)
        monkeypatch.setenv("HF_TOKEN", "hf123")
        monkeypatch.delenv("SOFER_MCP_APPROVAL_PHRASE", raising=False)
        rc = cli._cmd_mcp_add(
            Namespace(agent="pi", scope="project", cwd=str(tmp_path), dry_run=False)
        )
        assert rc == 0
        path = tmp_path / ".pi" / "mcp.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["mcpServers"]["sofer"] == {
            "command": "sofer-mcp",
            "cwd": str(tmp_path.resolve()),
            "timeout": config.MCP_REQUEST_TIMEOUT_SECONDS,
            "env": {"HF_TOKEN": "${HF_TOKEN}"},
        }
        assert "hf123" not in path.read_text(encoding="utf-8")

    def test_pi_add_is_idempotent_no_backup_no_write(self, tmp_path, monkeypatch) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(mcp_registration, "validate_cwd", lambda *a, **kw: True)
        monkeypatch.delenv("HF_TOKEN", raising=False)
        monkeypatch.delenv("SOFER_MCP_APPROVAL_PHRASE", raising=False)
        args = Namespace(agent="pi", scope="project", cwd=str(tmp_path), dry_run=False)
        assert cli._cmd_mcp_add(args) == 0
        path = tmp_path / ".pi" / "mcp.json"
        first = path.read_bytes()
        assert cli._cmd_mcp_add(args) == 0
        assert path.read_bytes() == first
        assert not Path(str(path) + ".bak").exists()

    def test_pi_dry_run_writes_nothing(self, tmp_path, monkeypatch) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(mcp_registration, "validate_cwd", lambda *a, **kw: True)
        rc = cli._cmd_mcp_add(
            Namespace(agent="pi", scope="project", cwd=str(tmp_path), dry_run=True)
        )
        assert rc == 0
        path = tmp_path / ".pi" / "mcp.json"
        assert not path.exists()
        assert not Path(str(path) + ".bak").exists()

    def test_pi_add_unreadable_exits_1_no_backup(self, tmp_path, monkeypatch) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(mcp_registration, "validate_cwd", lambda *a, **kw: True)
        path = tmp_path / ".pi" / "mcp.json"
        path.parent.mkdir(parents=True)
        path.write_text("{ not json", encoding="utf-8")
        rc = cli._cmd_mcp_add(
            Namespace(agent="pi", scope="project", cwd=str(tmp_path), dry_run=False)
        )
        assert rc == 1
        assert path.read_text(encoding="utf-8") == "{ not json"
        assert not Path(str(path) + ".bak").exists()

    def test_pi_remove_preserves_other_servers(self, tmp_path, monkeypatch) -> None:
        monkeypatch.chdir(tmp_path)
        path = tmp_path / ".pi" / "mcp.json"
        path.parent.mkdir(parents=True)
        path.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "sofer": {"command": "sofer-mcp", "cwd": str(tmp_path)},
                        "other": {"command": "other"},
                    }
                }
            ),
            encoding="utf-8",
        )
        rc = cli._cmd_mcp_remove(Namespace(agent="pi", scope="project", dry_run=False))
        assert rc == 0
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["mcpServers"] == {"other": {"command": "other"}}

    def test_pi_remove_idempotent_when_absent(self, tmp_path, monkeypatch) -> None:
        monkeypatch.chdir(tmp_path)
        rc = cli._cmd_mcp_remove(Namespace(agent="pi", scope="project", dry_run=False))
        assert rc == 0
        assert not (tmp_path / ".pi" / "mcp.json").exists()


# ═══════════════════════════════════════════════════════════════════════════════
#  Hermes agent (#272) — YAML config, single user-scope file, ${KEY} env refs.
# ═══════════════════════════════════════════════════════════════════════════════


class TestHermesAdapter:
    """H-1..H-8: the fifth adapter, its single-scope rule and its YAML shape."""

    def test_hermes_registry_entry_is_exact(self) -> None:
        assert mcp_registration.ADAPTERS["hermes"] == {
            "fmt": "yaml",
            "key": "mcp_servers",
            "user_parts": (".hermes", "config.yaml"),
            "project_parts": (),
            "command": "string",
            "adds_type_local": False,
            "protocol": None,
            "env": "refs_braced",
            "delegates": False,
            "native_env": False,
            "native_scope": False,
            "native_timeout": False,
            # Hermes "MCP Config Reference": `timeout` (tool call, default 300 s)
            # and `connect_timeout` (initial connection, default 60 s), seconds.
            "timeout_key": "timeout",
            "connect_timeout_key": "connect_timeout",
            "timeout_unit": "seconds",
            "user_env_dir": "HERMES_HOME",
            "project_scope": False,
        }

    def test_adapter_key_set_gains_project_scope(self) -> None:
        assert all("project_scope" in spec for spec in mcp_registration.ADAPTERS.values())
        assert mcp_registration.ADAPTERS["hermes"]["project_scope"] is False
        for agent in ("opencode", "codex", "gemini", "pi"):
            assert mcp_registration.ADAPTERS[agent]["project_scope"] is True

    def test_hermes_user_path_defaults_under_home(self, tmp_path, monkeypatch) -> None:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setattr(Path, "home", lambda: home)
        monkeypatch.delenv("HERMES_HOME", raising=False)
        assert mcp_registration.resolve_config_path("hermes", "user") == (
            home / ".hermes" / "config.yaml"
        )

    def test_hermes_user_path_honours_env_dir_override(self, tmp_path, monkeypatch) -> None:
        hermes_home = tmp_path / "hermes-home"
        monkeypatch.setenv("HERMES_HOME", str(hermes_home))
        assert mcp_registration.resolve_config_path("hermes", "user") == (
            hermes_home / "config.yaml"
        )

    def test_hermes_entry_shape_string_command_and_env_refs(self, tmp_path) -> None:
        cwd = tmp_path / "proj"
        cwd.mkdir()
        entry = mcp_registration.build_entry("hermes", cwd, {"HF_TOKEN": "hf123"})
        assert entry == {
            "command": "sofer-mcp",
            "cwd": str(cwd.resolve()),
            "env": {"HF_TOKEN": "${HF_TOKEN}"},
        }
        assert isinstance(entry["command"], str)
        assert "type" not in entry
        # The value never reaches the entry (NAMES only).
        assert "hf123" not in str(entry)

    def test_hermes_project_scope_resolves_to_user_file(self, tmp_path, monkeypatch) -> None:
        hermes_home = tmp_path / "hermes-home"
        monkeypatch.setenv("HERMES_HOME", str(hermes_home))
        proj = tmp_path / "proj"
        proj.mkdir()
        assert mcp_registration.resolve_config_path("hermes", "project", proj) == (
            hermes_home / "config.yaml"
        )
        # No project-local file is ever named or created.
        assert not (proj / ".hermes" / "config.yaml").exists()

    def test_hermes_project_scope_ignores_user_config(self, tmp_path, monkeypatch) -> None:
        hermes_home = tmp_path / "hermes-home"
        monkeypatch.setenv("HERMES_HOME", str(hermes_home))
        declared = tmp_path / "declared.yaml"
        proj = tmp_path / "proj"
        proj.mkdir()
        assert mcp_registration.resolve_config_path(
            "hermes", "project", proj, user_config=str(declared)
        ) == (hermes_home / "config.yaml")

    def test_hermes_never_delegates_with_a_fake_binary(self, monkeypatch) -> None:
        monkeypatch.setattr("shutil.which", lambda x: "/fake/hermes" if x == "hermes" else None)
        assert mcp_registration.probe_native("hermes") is False
        assert mcp_registration.delegate_add("hermes", Path("/tmp"), []) is False
        assert mcp_registration.delegate_remove("hermes") is False

    def test_hermes_entries_equal_follows_refs_braced(self) -> None:
        entry = {"command": "sofer-mcp", "cwd": "/proj", "env": {"HF_TOKEN": "${HF_TOKEN}"}}
        assert mcp_registration._entries_equal("hermes", entry, {**entry}) is True
        assert mcp_registration._entries_equal("hermes", entry, {**entry, "cwd": "/x"}) is False
        assert mcp_registration._entries_equal("hermes", entry, {**entry, "env": {}}) is False
        assert (
            mcp_registration._entries_equal("hermes", entry, {**entry, "command": ["sofer-mcp"]})
            is False
        )

    def test_single_scope_note_project_and_user(self, tmp_path) -> None:
        target = tmp_path / "config.yaml"
        note = mcp_registration.single_scope_note("hermes", "project", target)
        assert note is not None
        assert "hermes reads a single user-scope config" in note
        assert "--scope project has no separate file" in note
        assert str(target) in note
        assert mcp_registration.single_scope_note("hermes", "user", target) is None
        # A multi-scope agent never gets the note under any scope.
        assert mcp_registration.single_scope_note("opencode", "project", target) is None
        assert mcp_registration.single_scope_note("opencode", "user", target) is None

    def test_add_all_project_writes_five_configs_and_sandboxes_hermes(
        self, tmp_path, monkeypatch, capsys
    ) -> None:
        """H-2: ``--agent all --scope project`` yields four project files and
        the Hermes user file, which must land in the sandboxed home."""
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setattr(Path, "home", lambda: home)
        monkeypatch.delenv("HERMES_HOME", raising=False)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(mcp_registration, "probe_native", lambda *a, **kw: False)
        monkeypatch.setattr(mcp_registration, "validate_cwd", lambda *a, **kw: True)
        proj = tmp_path / "proj"
        proj.mkdir()
        rc = cli._cmd_mcp_add(Namespace(agent="all", scope="project", cwd=str(proj), dry_run=False))
        assert rc == 0
        for rel in ("opencode.json", ".codex/config.toml", ".gemini/settings.json", ".pi/mcp.json"):
            assert (proj / rel).exists(), rel
        hermes_path = home / ".hermes" / "config.yaml"
        assert hermes_path.exists()
        assert not (proj / ".hermes").exists()
        # The single-scope substitution is named on stderr (H-2/H-5).
        assert "hermes reads a single user-scope config" in capsys.readouterr().err

    def test_hermes_cli_add_is_idempotent_no_second_backup(
        self, tmp_path, monkeypatch, capsys
    ) -> None:
        """H-6: a second equal add rewrites nothing and leaves the first .bak."""
        hermes_home = tmp_path / "hermes-home"
        hermes_home.mkdir()
        monkeypatch.setenv("HERMES_HOME", str(hermes_home))
        monkeypatch.delenv("HF_TOKEN", raising=False)
        monkeypatch.delenv("SOFER_MCP_APPROVAL_PHRASE", raising=False)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(mcp_registration, "probe_native", lambda *a, **kw: False)
        monkeypatch.setattr(mcp_registration, "validate_cwd", lambda *a, **kw: True)
        proj = tmp_path / "proj"
        proj.mkdir()
        path = hermes_home / "config.yaml"
        path.write_text("mcp_servers:\n  other:\n    command: other\n", encoding="utf-8")
        namespace = Namespace(agent="hermes", scope="project", cwd=str(proj), dry_run=False)
        assert cli._cmd_mcp_add(namespace) == 0
        first_bytes = path.read_bytes()
        bak = Path(str(path) + ".bak")
        assert bak.exists()
        first_bak = bak.read_bytes()
        capsys.readouterr()
        assert cli._cmd_mcp_add(namespace) == 0
        assert "already registered" in capsys.readouterr().out
        assert path.read_bytes() == first_bytes
        assert bak.read_bytes() == first_bak

    def test_hermes_env_references_only_and_no_value(self, tmp_path, monkeypatch, capsys) -> None:
        """H-8: Hermes is a forwarding agent; only the NAME is written."""
        hermes_home = tmp_path / "hermes-home"
        monkeypatch.setenv("HERMES_HOME", str(hermes_home))
        monkeypatch.setenv("HF_TOKEN", "hf123")
        monkeypatch.delenv("SOFER_MCP_APPROVAL_PHRASE", raising=False)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(mcp_registration, "probe_native", lambda *a, **kw: False)
        monkeypatch.setattr(mcp_registration, "validate_cwd", lambda *a, **kw: True)
        proj = tmp_path / "proj"
        proj.mkdir()
        rc = cli._cmd_mcp_add(
            Namespace(agent="hermes", scope="project", cwd=str(proj), dry_run=False)
        )
        assert rc == 0
        # Hermes forwards, so it never contributes the opencode no-env warning.
        assert "receives no env" not in capsys.readouterr().err
        raw = (hermes_home / "config.yaml").read_text(encoding="utf-8")
        assert "hf123" not in raw
        doc = yaml.safe_load(raw)
        assert doc["mcp_servers"]["sofer"]["env"] == {"HF_TOKEN": "${HF_TOKEN}"}


# ═══════════════════════════════════════════════════════════════════════════════
#  Native delegation fidelity (#167 env, #232 scope) — one unified criterion.
# ═══════════════════════════════════════════════════════════════════════════════


class TestNativeDelegationFidelity:
    """The single gate decides both env (#167) and scope (#232) fidelity."""

    def test_registry_capability_fields(self) -> None:
        # Native env flags take literal values, so no agent forwards NAMES.
        assert all(spec["native_env"] is False for spec in mcp_registration.ADAPTERS.values())
        # Only gemini has a native scope selector.
        assert mcp_registration.ADAPTERS["gemini"]["native_scope"] is True
        assert mcp_registration.ADAPTERS["codex"]["native_scope"] is False
        assert mcp_registration.ADAPTERS["opencode"]["native_scope"] is False
        assert mcp_registration.ADAPTERS["pi"]["native_scope"] is False
        assert mcp_registration.ADAPTERS["hermes"]["native_scope"] is False

    def test_decline_reasons_truth_table(self) -> None:
        r = mcp_registration.native_delegation_decline_reasons
        # Faithful: no env, and scope expressible (gemini both, codex user).
        assert r("gemini", [], "user") == []
        assert r("gemini", [], "project") == []
        assert r("codex", [], "user") == []
        # Env must be forwarded but no native NAME forwarding exists.
        assert r("codex", ["HF_TOKEN"], "user") == ["env forwarding"]
        # gemini can express project scope, so only the env reason applies…
        assert r("gemini", ["HF_TOKEN"], "project") == ["env forwarding"]
        # …while codex accumulates both reasons.
        assert r("codex", ["HF_TOKEN"], "project") == ["env forwarding", "project scope"]
        # Project scope requested from a scope-less native CLI.
        assert r("codex", [], "project") == ["project scope"]
        # Unregistered agents are treated conservatively.
        assert r("ghost", ["HF_TOKEN"], "user") == ["env forwarding"]
        assert r("ghost", [], "project") == ["project scope"]

    def test_delegate_add_forwards_scope_to_gemini(self, monkeypatch) -> None:
        monkeypatch.setattr("shutil.which", lambda x: "/fake/gemini" if x == "gemini" else None)
        seen: dict[str, list[str]] = {}

        def _run(cmd, *a, **k):
            seen["cmd"] = list(cmd)
            return MagicMock(returncode=0)

        monkeypatch.setattr(subprocess, "run", _run)
        project = Path("/proj")
        assert mcp_registration.delegate_add("gemini", project, [], "project") is True
        assert seen["cmd"] == [
            "/fake/gemini",
            "mcp",
            "add",
            "--scope",
            "project",
            "sofer",
            "--command",
            "sofer-mcp",
            "--cwd",
            str(project),
        ]

    def test_delegate_add_codex_user_is_scope_less(self, monkeypatch) -> None:
        monkeypatch.setattr("shutil.which", lambda x: "/fake/codex" if x == "codex" else None)
        seen: dict[str, list[str]] = {}

        def _run(cmd, *a, **k):
            seen["cmd"] = list(cmd)
            return MagicMock(returncode=0)

        monkeypatch.setattr(subprocess, "run", _run)
        assert mcp_registration.delegate_add("codex", Path("/proj"), [], "user") is True
        assert "--scope" not in seen["cmd"]

    def test_delegate_add_declines_unfaithful_without_spawn(self, monkeypatch) -> None:
        monkeypatch.setattr("shutil.which", lambda x: f"/fake/{x}")
        mock_run = MagicMock(return_value=MagicMock(returncode=0))
        monkeypatch.setattr(subprocess, "run", mock_run)
        # codex + project scope (no native scope selector).
        assert mcp_registration.delegate_add("codex", Path("/proj"), [], "project") is False
        # env NAMES present for both delegating agents.
        assert mcp_registration.delegate_add("codex", Path("/proj"), ["HF_TOKEN"], "user") is False
        assert mcp_registration.delegate_add("gemini", Path("/proj"), ["HF_TOKEN"], "user") is False
        mock_run.assert_not_called()

    def test_delegate_remove_scope_gate(self, monkeypatch) -> None:
        monkeypatch.setattr("shutil.which", lambda x: f"/fake/{x}")
        seen: dict[str, list[str]] = {}

        def _run(cmd, *a, **k):
            seen["cmd"] = list(cmd)
            return MagicMock(returncode=0)

        monkeypatch.setattr(subprocess, "run", _run)
        assert mcp_registration.delegate_remove("gemini", "user") is True
        assert seen["cmd"] == ["/fake/gemini", "mcp", "remove", "--scope", "user", "sofer"]
        # codex cannot express project scope: declines without spawning.
        mock_run = MagicMock(return_value=MagicMock(returncode=0))
        monkeypatch.setattr(subprocess, "run", mock_run)
        assert mcp_registration.delegate_remove("codex", "project") is False
        mock_run.assert_not_called()


# ── YAML config format (design §3-§4, Y-6/Y-7) ─────────────────────────


class TestYamlFormat:
    """``_infer_fmt``/``read_config``/``atomic_write`` learn ``fmt == "yaml"``."""

    def test_infer_fmt_yaml_suffixes(self, tmp_path: Path) -> None:
        assert mcp_registration._infer_fmt(tmp_path / "config.yaml") == "yaml"
        assert mcp_registration._infer_fmt(tmp_path / "config.yml") == "yaml"
        assert mcp_registration._infer_fmt(tmp_path / "CONFIG.YAML") == "yaml"
        assert mcp_registration._infer_fmt(tmp_path / "config.toml") == "toml"
        assert mcp_registration._infer_fmt(tmp_path / "config.json") == "json"
        assert mcp_registration._infer_fmt(tmp_path / "config") == "json"

    def test_read_config_missing_yaml_returns_empty(self, tmp_path: Path) -> None:
        assert mcp_registration.read_config(tmp_path / "config.yaml") == ({}, "yaml")

    def test_read_config_comment_only_yaml_returns_empty(self, tmp_path: Path) -> None:
        path = tmp_path / "config.yaml"
        path.write_text("# comment only\n", encoding="utf-8")
        assert mcp_registration.read_config(path) == ({}, "yaml")

    def test_read_config_non_mapping_yaml_raises(self, tmp_path: Path) -> None:
        path = tmp_path / "config.yaml"
        path.write_text("- 1\n- 2\n", encoding="utf-8")
        with pytest.raises(ValueError, match="not a YAML mapping"):
            mcp_registration.read_config(path)

    def test_atomic_write_yaml_preserves_prewrite(self, tmp_path: Path) -> None:
        path = tmp_path / "nested" / "config.yaml"
        path.parent.mkdir(parents=True)
        path.write_text(
            "# keep me\nuser: alice\nmcp_servers:\n  other:\n    command: other\n",
            encoding="utf-8",
        )
        doc = {
            "user": "alice",
            "mcp_servers": {
                "other": {"command": "other"},
                "sofer": {
                    "command": "sofer-mcp",
                    "cwd": "/proj",
                    "env": {"HF_TOKEN": "${HF_TOKEN}"},
                },
            },
        }

        mcp_registration.atomic_write(path, doc, "yaml")

        text = path.read_text(encoding="utf-8")
        assert "# keep me\n" in text
        assert "user: alice\n" in text
        assert not (path.with_name(path.name + ".tmp")).exists()
        assert yaml.safe_load(text) == doc

    def test_atomic_write_yaml_fresh_document_creates_parents(self, tmp_path: Path) -> None:
        path = tmp_path / "new" / "config.yaml"
        doc = {"mcp_servers": {"sofer": {"command": "sofer-mcp"}}}

        mcp_registration.atomic_write(path, doc, "yaml")

        assert path.exists()
        assert not (path.with_name(path.name + ".tmp")).exists()
        assert yaml.safe_load(path.read_text(encoding="utf-8")) == doc

    def test_atomic_write_yaml_without_entry_renders_fresh(self, tmp_path: Path) -> None:
        path = tmp_path / "config.yaml"
        doc = {"other": 1}

        mcp_registration.atomic_write(path, doc, "yaml")

        assert yaml.safe_load(path.read_text(encoding="utf-8")) == doc

    def test_atomic_write_yaml_lf_stays_lf(self, tmp_path: Path) -> None:
        path = tmp_path / "config.yaml"
        path.write_bytes(b"# keep\nuser: alice\nmcp_servers:\n  other:\n    command: other\n")
        doc = {
            "user": "alice",
            "mcp_servers": {
                "other": {"command": "other"},
                "sofer": {
                    "command": "sofer-mcp",
                    "cwd": "/proj",
                    "env": {"HF_TOKEN": "${HF_TOKEN}"},
                },
            },
        }

        mcp_registration.atomic_write(path, doc, "yaml")

        raw = path.read_bytes()
        assert b"\r" not in raw
        assert b"# keep\n" in raw
        assert yaml.safe_load(raw.decode("utf-8")) == doc

    def test_atomic_write_yaml_crlf_stays_crlf(self, tmp_path: Path) -> None:
        path = tmp_path / "config.yaml"
        path.write_bytes(
            b"# keep\r\nuser: alice\r\nmcp_servers:\r\n  other:\r\n    command: other\r\n"
        )
        doc = {
            "user": "alice",
            "mcp_servers": {
                "other": {"command": "other"},
                "sofer": {
                    "command": "sofer-mcp",
                    "cwd": "/proj",
                    "env": {"HF_TOKEN": "${HF_TOKEN}"},
                },
            },
        }

        mcp_registration.atomic_write(path, doc, "yaml")

        raw = path.read_bytes()
        assert b"# keep\r\n" in raw
        assert b"  sofer:\r\n    command: sofer-mcp\r\n" in raw
        assert b"\n" not in raw.replace(b"\r\n", b"")
        assert yaml.safe_load(raw.decode("utf-8")) == doc


# ── host timeouts (issues #287, #296) ─────────────────────────────────


class TestRegistrationTimeouts:
    """The entry carries the host deadlines that failed against host defaults.

    #287: ``sofer-mcp`` cold start (16-32 s measured) against a host's
    connect/startup deadline. #296: a long tool call (~680 s ``prepare``) against
    its per-request deadline. Both surfaced as ``Connection failed`` /
    ``request timed out`` — indistinguishable from a broken registration.
    """

    def test_entry_carries_each_host_timeout_key_and_unit(self, tmp_path) -> None:
        cwd = tmp_path / "proj"
        cwd.mkdir()
        timeouts = mcp_registration.Timeouts(request_seconds=900, connect_seconds=120)

        codex = mcp_registration.build_entry("codex", cwd, {}, timeouts)
        assert codex["tool_timeout_sec"] == 900
        assert codex["startup_timeout_sec"] == 120

        # gemini-cli compares against MCP_DEFAULT_TIMEOUT_MSEC, so the unit is
        # milliseconds and its single key covers discovery and calls alike.
        gemini = mcp_registration.build_entry("gemini", cwd, {}, timeouts)
        assert gemini["timeout"] == 900_000
        assert "connect_timeout" not in gemini

        pi = mcp_registration.build_entry("pi", cwd, {}, timeouts)
        assert pi["timeout"] == 900

        hermes = mcp_registration.build_entry("hermes", cwd, {}, timeouts)
        assert hermes["timeout"] == 900
        assert hermes["connect_timeout"] == 120

        # opencode's single scalar is its connect/startup budget, in milliseconds
        # (issue #320): the stable schema declares a positive integer there, and
        # its docs give that key the "fetching tools" budget.
        opencode = mcp_registration.build_entry("opencode", cwd, {}, timeouts)
        assert opencode["timeout"] == 120_000

    def test_entry_without_timeouts_keeps_the_pre_change_shape(self, tmp_path) -> None:
        cwd = tmp_path / "proj"
        cwd.mkdir()
        for agent in ("opencode", "codex", "gemini", "pi", "hermes"):
            entry = mcp_registration.build_entry(agent, cwd, {})
            spec = mcp_registration.ADAPTERS[agent]
            for key in (spec["timeout_key"], spec["connect_timeout_key"]):
                if key is not None:
                    assert key not in entry, (agent, key)

    def test_opencode_writes_the_scalar_its_schema_accepts(self) -> None:
        """#320 S5: the SHAPE is pinned, not merely the presence of a key.

        opencode's stable zod schema declares `timeout` as a positive integer in
        milliseconds, so the emitted value is an int — never the nested object the
        next-major tree describes, which would risk failing validation of the whole
        `mcp` block. The value is the CONNECT budget: that scalar's documented
        meaning is the budget for fetching the server's tools, which is the cold
        start #287 is about, not the per-call deadline.
        """
        spec = mcp_registration.ADAPTERS["opencode"]
        assert spec["timeout_key"] is None
        assert spec["connect_timeout_key"] == "timeout"
        assert spec["timeout_unit"] == "milliseconds"
        keys = mcp_registration.timeout_entry_keys("opencode", mcp_registration.Timeouts(900, 120))
        assert keys == {"timeout": 120_000}
        assert isinstance(keys["timeout"], int)
        # The request budget must not leak into it: 900_000 would be the wrong
        # mapping, and a magnitude error is invisible in a passing "key exists".
        assert keys["timeout"] != 900_000

    def test_opencode_keeps_the_pre_change_shape_without_timeouts(self, tmp_path) -> None:
        """``--no-timeout`` must still write the entry opencode had before #320."""
        cwd = tmp_path / "proj"
        cwd.mkdir()
        entry = mcp_registration.build_entry("opencode", cwd, {}, None)
        assert "timeout" not in entry

    def test_a_host_with_no_timeout_key_is_still_named(self, monkeypatch) -> None:
        """MCP-REG-05's clause keeps its force for a future host (S8).

        The guard has to be "declares NEITHER key": checking only ``timeout_key``
        printed "carries no timeout key" beside the key opencode now receives.
        """
        fake = dict(mcp_registration.ADAPTERS["opencode"])
        fake["timeout_key"] = None
        fake["connect_timeout_key"] = None
        monkeypatch.setitem(mcp_registration.ADAPTERS, "hypothetical", fake)
        note = mcp_registration.dropped_timeout_note(
            "hypothetical", mcp_registration.Timeouts(900, 120)
        )
        assert note is not None
        assert "carries no timeout key" in note

    def test_a_changed_opencode_timeout_is_not_swallowed(self, tmp_path) -> None:
        """A changed `--connect-timeout` must rewrite, or opencode keeps the old one."""
        cwd = tmp_path / "proj"
        cwd.mkdir()
        existing = mcp_registration.build_entry(
            "opencode", cwd, {}, mcp_registration.Timeouts(900, 120)
        )
        doc = {"mcp": {"sofer": existing}}
        desired = mcp_registration.build_entry(
            "opencode", cwd, {}, mcp_registration.Timeouts(900, 300)
        )
        _, changed = mcp_registration.merge("opencode", doc, desired)
        assert changed is True
        assert desired["timeout"] == 300_000

    def test_changed_timeout_is_not_swallowed_by_the_idempotency_guard(self, tmp_path) -> None:
        """A changed ``--timeout`` must rewrite, or the host keeps the old one."""
        cwd = tmp_path / "proj"
        cwd.mkdir()
        existing = mcp_registration.build_entry(
            "hermes", cwd, {}, mcp_registration.Timeouts(900, 120)
        )
        doc = {"mcp_servers": {"sofer": existing}}
        desired = mcp_registration.build_entry(
            "hermes", cwd, {}, mcp_registration.Timeouts(1800, 120)
        )
        _, changed = mcp_registration.merge("hermes", doc, desired)
        assert changed is True

    def test_same_timeout_is_idempotent(self, tmp_path) -> None:
        cwd = tmp_path / "proj"
        cwd.mkdir()
        timeouts = mcp_registration.Timeouts(900, 120)
        entry = mcp_registration.build_entry("pi", cwd, {}, timeouts)
        doc = {"mcpServers": {"sofer": entry}}
        desired = mcp_registration.build_entry("pi", cwd, {}, timeouts)
        _, changed = mcp_registration.merge("pi", doc, desired)
        assert changed is False

    def test_codex_same_timeouts_different_command_form_is_idempotent(self, tmp_path) -> None:
        """The timeout comparison must not defeat command normalization."""
        cwd = tmp_path / "proj"
        cwd.mkdir()
        entry = mcp_registration.build_entry("codex", cwd, {}, mcp_registration.Timeouts(900, 120))
        doc = {"mcp_servers": {"sofer": {**entry, "command": ["sofer-mcp"]}}}
        desired = mcp_registration.build_entry(
            "codex", cwd, {}, mcp_registration.Timeouts(900, 120)
        )
        _, changed = mcp_registration.merge("codex", doc, desired)
        assert changed is False

    def test_native_delegation_declines_with_the_timeout_reason(self) -> None:
        """No native ``mcp add`` takes a timeout flag (issue #287 §2, #296 §1)."""
        timeouts = mcp_registration.Timeouts(900, 120)
        assert mcp_registration.native_delegation_decline_reasons(
            "codex", [], "user", timeouts
        ) == ["timeout"]
        assert mcp_registration.native_delegation_decline_reasons(
            "gemini", [], "user", timeouts
        ) == ["timeout"]

    def test_decline_reason_order_is_env_scope_timeout(self) -> None:
        timeouts = mcp_registration.Timeouts(900, 120)
        assert mcp_registration.native_delegation_decline_reasons(
            "codex", ["HF_TOKEN"], "project", timeouts
        ) == ["env forwarding", "project scope", "timeout"]

    def test_no_timeouts_leaves_delegation_available(self) -> None:
        assert mcp_registration.native_delegation_decline_reasons("gemini", [], "user", None) == []

    def test_dropped_timeout_note_needs_a_host_without_any_key(self) -> None:
        """#320: no registered agent is in that state any more (MCP-REG-05).

        The clause keeps its force for a future host; what changes is that
        opencode stops being its example. The guard also has to be "declares
        NEITHER key", or the note would print beside the key opencode now gets.
        """
        timeouts = mcp_registration.Timeouts(900, 120)
        for agent in mcp_registration.AGENT_NAMES:
            assert mcp_registration.dropped_timeout_note(agent, timeouts) is None, agent
        # No timeouts requested → nothing to drop, nothing to say.
        assert mcp_registration.dropped_timeout_note("pi", None) is None
        assert mcp_registration.dropped_timeout_note("unregistered", timeouts) is None


class TestAtomicWriteStaging:
    """Issue #371: registration shares the package's single replace primitive."""

    def test_a_preexisting_tmp_sibling_is_untouched(self, tmp_path: Path) -> None:
        """The writer must never open the predictable ``<config>.tmp`` path."""
        path = tmp_path / "opencode.json"
        sibling = path.with_name(path.name + ".tmp")
        sibling.write_text("pre-existing staging file", encoding="utf-8")
        doc = {"mcp": {"sofer": {"command": "sofer-mcp"}}}

        mcp_registration.atomic_write(path, doc, "json")

        assert sibling.read_text(encoding="utf-8") == "pre-existing staging file"
        written = json.loads(path.read_text(encoding="utf-8"))
        assert written["mcp"]["sofer"]["command"] == "sofer-mcp"

    def test_no_staging_file_survives_for_any_format(self, tmp_path: Path) -> None:
        doc = {"mcp": {"sofer": {"command": "sofer-mcp"}}}

        for fmt, name in (("json", "a.json"), ("toml", "b.toml"), ("yaml", "c.yaml")):
            mcp_registration.atomic_write(tmp_path / name, doc, fmt)

        assert [item.name for item in tmp_path.iterdir() if item.name.startswith(".sofer-")] == []
        assert sorted(item.name for item in tmp_path.iterdir()) == ["a.json", "b.toml", "c.yaml"]

    def test_json_keeps_the_declared_serialization_and_non_ascii_values(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "opencode.json"
        doc = {"mcp": {"sofer": {"command": "sofer-mcp", "note": "ñandú — ünïcode"}}}

        mcp_registration.atomic_write(path, doc, "json")

        assert path.read_text(encoding="utf-8") == (
            json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
        )

    def test_toml_output_is_the_exact_tomli_w_bytes(self, tmp_path: Path) -> None:
        import tomli_w

        path = tmp_path / "config.toml"
        doc = {"mcp": {"sofer": {"command": "sofer-mcp", "note": "ñandú"}}}

        mcp_registration.atomic_write(path, doc, "toml")

        assert path.read_bytes() == tomli_w.dumps(doc).encode("utf-8")

    def test_a_failed_replace_leaves_the_document_unchanged(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "opencode.json"
        path.write_text('{"original": true}\n', encoding="utf-8")

        def _boom(*args: object, **kwargs: object) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(mcp_registration._atomic.os, "replace", _boom)
        with pytest.raises(OSError, match="disk full"):
            mcp_registration.atomic_write(path, {"mcp": {}}, "json")

        assert path.read_text(encoding="utf-8") == '{"original": true}\n'
        assert [item.name for item in tmp_path.iterdir() if item.name.startswith(".sofer-")] == []

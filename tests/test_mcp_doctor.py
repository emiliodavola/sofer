"""``sofer mcp doctor`` — the launch measurement and its report (issue #322).

What these pin, in the order the command uses them:

- entry-point resolution, and the module fallback when ``sofer-mcp`` is not on
  ``PATH`` (issue #322 §"Proposed solution" 3);
- the measurement itself, whose transport is injected so that no test spawns a
  subprocess to prove a code path — plus one *real* spawn, so the injected
  transport is not the only one ever exercised;
- the per-agent rows: the key that carries the cold-start deadline, the value
  ``sofer mcp add`` writes there in the adapter's own unit, and opencode's
  documented "carries no timeout key" note (MCP-REG-05) instead of a fabricated
  value;
- the verdict, and the informational exit code: a slow machine is not a broken
  registration, so only "nothing could be measured" fails (decision D1);
- the ``--json`` payload, which is CLI-R10's stable-key object and never a
  Python ``repr``.

The row model is the whole point of the first draft being wrong: an agent's
cold-start deadline is ``connect_timeout_key or timeout_key`` — pi and gemini
declare a *single* ``timeout`` that receives the request value — and gemini's
unit is milliseconds, so a row cannot carry one value with one implicit unit.
Every assertion that depends on the configured budgets reads ``sofer.config``
rather than a literal, so a configured change cannot make these tests lie
(AGENTS.md rule 1).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import tomli_w
import yaml
from conftest import PROCESS_TIMEOUT_SECONDS, run_cli

from sofer import cli, config, mcp_doctor, mcp_registration


def _entry_point() -> mcp_doctor.EntryPoint:
    """The console-script entry point, as resolution would return it."""
    return mcp_doctor.EntryPoint(label="sofer-mcp", command=("sofer-mcp",))


def _timeouts() -> mcp_registration.Timeouts:
    """The deadlines ``mcp add`` defaults to, from the live ``[tool.sofer]`` keys."""
    return mcp_registration.Timeouts(
        request_seconds=config.MCP_REQUEST_TIMEOUT_SECONDS,
        connect_seconds=config.MCP_CONNECT_TIMEOUT_SECONDS,
    )


def _ok_measurement(elapsed_ms: int = 1800) -> mcp_doctor.Measurement:
    """A successful measurement of *elapsed_ms*."""
    return mcp_doctor.Measurement(
        entry_point="sofer-mcp", elapsed_ms=elapsed_ms, ok=True, error=None
    )


def _report(
    agents: tuple[str, ...],
    elapsed_ms: int = 1800,
    registrations: tuple[mcp_doctor.RegistrationCheck, ...] = (),
) -> mcp_doctor.Report:
    """A report over *agents* from a successful measurement."""
    return mcp_doctor.build_report(
        agents,
        measurement=_ok_measurement(elapsed_ms),
        timeouts=_timeouts(),
        budget_seconds=config.MCP_CONNECT_TIMEOUT_SECONDS,
        registrations=registrations,
    )


def _opencode_entry(
    cwd: str,
    command: Any = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A valid opencode ``mcp.sofer`` entry, with optional overrides."""
    entry: dict[str, Any] = {
        "type": "local",
        "command": [sys.executable] if command is None else command,
        "protocol": "legacy",
        "cwd": cwd,
    }
    if extra:
        entry.update(extra)
    return entry


def _write_json_config(path: Path, entry: Any, nested: bool = False) -> Path:
    """Write an opencode config with the given ``sofer`` entry."""
    if nested:
        doc: dict[str, Any] = {"mcp": {"servers": {"sofer": entry}}}
    else:
        doc = {"mcp": {"sofer": entry}}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def _write_agent_config(agent: str, path: Path, entry: dict[str, Any]) -> Path:
    """Write *entry* in the adapter's own format/key for *agent*."""
    key = mcp_registration.ADAPTERS[agent]["key"]
    fmt = mcp_registration.ADAPTERS[agent]["fmt"]
    path.parent.mkdir(parents=True, exist_ok=True)
    if fmt == "json":
        path.write_text(json.dumps({key: {"sofer": entry}}), encoding="utf-8")
    elif fmt == "toml":
        path.write_text(tomli_w.dumps({key: {"sofer": entry}}), encoding="utf-8")
    else:
        path.write_text(yaml.safe_dump({key: {"sofer": entry}}), encoding="utf-8")
    return path


class TestEntryPointResolution:
    """``sofer-mcp`` when it is on ``PATH``, the module entry point when it is not."""

    def test_prefers_the_console_script(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(mcp_doctor.shutil, "which", lambda _name: "/usr/bin/sofer-mcp")
        resolved = mcp_doctor.resolve_entry_point()
        assert resolved.label == "sofer-mcp"
        assert any("sofer-mcp" in part for part in resolved.command)

    def test_falls_back_to_the_module_entry_point(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Issue #322 §"Proposed solution" 3: an uninstalled checkout still measures."""
        monkeypatch.setattr(mcp_doctor.shutil, "which", lambda _name: None)
        resolved = mcp_doctor.resolve_entry_point()
        assert resolved.label != "sofer-mcp"
        assert mcp_doctor.MODULE_ENTRY_POINT[0] in resolved.command

    def test_the_fallback_names_the_module_it_runs(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(mcp_doctor.shutil, "which", lambda _name: None)
        resolved = mcp_doctor.resolve_entry_point()
        assert "sofer.mcp_server" in " ".join(resolved.command)


class TestMeasurement:
    """The round trip, its unit, its failure modes, and the child's cleanup."""

    def test_the_round_trip_is_reported_in_milliseconds(self) -> None:
        measurement = mcp_doctor.measure(
            _entry_point(), timeout_seconds=1.0, round_trip=lambda *_a: 1.5
        )
        assert measurement.elapsed_ms == 1500
        assert measurement.ok is True
        assert measurement.error is None

    def test_a_timeout_is_a_failure_that_names_the_budget(self) -> None:
        def _boom(*_args: Any) -> float:
            raise subprocess.TimeoutExpired(cmd="sofer-mcp", timeout=2)

        measurement = mcp_doctor.measure(_entry_point(), timeout_seconds=2.0, round_trip=_boom)
        assert measurement.ok is False
        assert measurement.error is not None
        assert "2" in measurement.error

    def test_a_start_failure_names_the_entry_point_it_tried(self) -> None:
        def _boom(*_args: Any) -> float:
            raise FileNotFoundError("no such executable")

        measurement = mcp_doctor.measure(_entry_point(), timeout_seconds=1.0, round_trip=_boom)
        assert measurement.ok is False
        assert "sofer-mcp" in (measurement.error or "")

    def test_the_measurement_records_which_entry_point_ran(self) -> None:
        measurement = mcp_doctor.measure(
            mcp_doctor.EntryPoint(label="python -m sofer.mcp_server", command=("python",)),
            timeout_seconds=1.0,
            round_trip=lambda *_a: 0.5,
        )
        assert measurement.entry_point == "python -m sofer.mcp_server"


class TestAgentRows:
    """The cold-start key, the value written there, and the unit it is in."""

    def test_codex_reports_its_startup_key_and_seconds(self) -> None:
        rows = mcp_doctor.agent_rows(("codex",), _timeouts())
        assert rows[0].key == mcp_registration.ADAPTERS["codex"]["connect_timeout_key"]
        assert rows[0].value == config.MCP_CONNECT_TIMEOUT_SECONDS
        assert rows[0].unit == "seconds"
        assert rows[0].note is None

    def test_hermes_reports_its_connect_key(self) -> None:
        rows = mcp_doctor.agent_rows(("hermes",), _timeouts())
        assert rows[0].key == mcp_registration.ADAPTERS["hermes"]["connect_timeout_key"]
        assert rows[0].value == config.MCP_CONNECT_TIMEOUT_SECONDS

    def test_a_single_key_agent_reports_that_key_and_its_request_value(self) -> None:
        """pi declares no separate connect key, so its one ``timeout`` is the answer."""
        rows = mcp_doctor.agent_rows(("pi",), _timeouts())
        assert mcp_registration.ADAPTERS["pi"]["connect_timeout_key"] is None
        assert rows[0].key == mcp_registration.ADAPTERS["pi"]["timeout_key"]
        assert rows[0].value == config.MCP_REQUEST_TIMEOUT_SECONDS

    def test_gemini_reports_milliseconds_not_seconds(self) -> None:
        """The unit is the adapter's, so the row cannot imply a wrong magnitude."""
        rows = mcp_doctor.agent_rows(("gemini",), _timeouts())
        assert mcp_registration.ADAPTERS["gemini"]["timeout_unit"] == "milliseconds"
        assert rows[0].value == config.MCP_REQUEST_TIMEOUT_SECONDS * 1000
        assert rows[0].unit == "milliseconds"

    def test_opencode_reports_its_scalar_connect_budget(self) -> None:
        """#320: opencode stops being MCP-REG-05's example, so its row carries a value."""
        rows = mcp_doctor.agent_rows(("opencode",), _timeouts())
        assert rows[0].key == "timeout"
        assert rows[0].value == _timeouts().connect_seconds * 1000
        assert rows[0].unit == "milliseconds"
        assert rows[0].note is None

    def test_every_registered_agent_gets_a_row(self) -> None:
        rows = mcp_doctor.agent_rows(mcp_registration.AGENT_NAMES, _timeouts())
        assert [row.agent for row in rows] == list(mcp_registration.AGENT_NAMES)

    def test_the_row_value_matches_what_mcp_add_would_write(self) -> None:
        """Single-sourced from ``timeout_entry_keys``, not re-derived here."""
        timeouts = _timeouts()
        for row in mcp_doctor.agent_rows(mcp_registration.AGENT_NAMES, timeouts):
            written = mcp_registration.timeout_entry_keys(row.agent, timeouts)
            if row.key is None:
                assert written == {}
            else:
                assert written[row.key] == row.value


class TestReportVerdict:
    """Below the budget is a pass; above it is a pass that names what to raise."""

    def test_a_measurement_below_the_budget_does_not_exceed(self) -> None:
        report = _report(("pi",), elapsed_ms=1800)
        assert report.exceeds_budget is False
        assert report.guidance is None

    def test_a_measurement_above_the_budget_names_both_flags(self) -> None:
        report = _report(("pi",), elapsed_ms=config.MCP_CONNECT_TIMEOUT_SECONDS * 1000 + 5000)
        assert report.exceeds_budget is True
        assert report.guidance is not None
        assert "--connect-timeout" in report.guidance
        assert "--timeout" in report.guidance

    def test_a_failed_measurement_never_claims_to_exceed(self) -> None:
        report = mcp_doctor.build_report(
            ("pi",),
            measurement=mcp_doctor.Measurement(
                entry_point="sofer-mcp", elapsed_ms=0, ok=False, error="boom"
            ),
            timeouts=_timeouts(),
            budget_seconds=config.MCP_CONNECT_TIMEOUT_SECONDS,
        )
        assert report.exceeds_budget is False


class TestJsonPayload:
    """CLI-R10: machine-readable status is stable JSON with the documented keys."""

    def test_the_payload_carries_the_stable_keys(self) -> None:
        payload = mcp_doctor.to_payload(_report(("pi",)), exit_code=0)
        assert payload["ok"] is True
        assert payload["exit_code"] == 0

    def test_the_payload_carries_the_measurement_and_the_rows(self) -> None:
        payload = mcp_doctor.to_payload(_report(("pi", "opencode"), elapsed_ms=1874), exit_code=0)
        assert payload["measured_ms"] == 1874
        assert payload["entry_point"] == "sofer-mcp"
        assert payload["connect_timeout_seconds"] == config.MCP_CONNECT_TIMEOUT_SECONDS
        assert [row["agent"] for row in payload["agents"]] == ["pi", "opencode"]
        # Issue #320: opencode used to be the row carrying a note instead of a
        # value. It now carries its own scalar, in the adapter's unit.
        opencode_row = payload["agents"][1]
        assert opencode_row["note"] is None
        assert opencode_row["key"] == "timeout"
        assert opencode_row["value"] == config.MCP_CONNECT_TIMEOUT_SECONDS * 1000
        assert opencode_row["unit"] == "milliseconds"

    def test_the_serialized_payload_is_json_not_a_repr(self) -> None:
        text = mcp_doctor.render_json(_report(("pi",)), exit_code=0)
        assert json.loads(text)["ok"] is True
        assert "{'ok'" not in text

    def test_a_failed_measurement_reports_not_ok(self) -> None:
        report = mcp_doctor.build_report(
            ("pi",),
            measurement=mcp_doctor.Measurement(
                entry_point="sofer-mcp", elapsed_ms=0, ok=False, error="boom"
            ),
            timeouts=_timeouts(),
            budget_seconds=config.MCP_CONNECT_TIMEOUT_SECONDS,
        )
        assert mcp_doctor.to_payload(report, exit_code=1)["ok"] is False

    def test_the_payload_serializes_without_a_custom_encoder(self) -> None:
        """Nothing in the payload may be a dataclass or a Path."""
        text = mcp_doctor.render_json(_report(("pi", "gemini")), exit_code=0)
        json.dumps(json.loads(text))


class TestHumanReport:
    """The line a user reads: the measurement, the budget, and the key that receives it."""

    def test_the_report_names_the_measurement_and_the_budget(self) -> None:
        text = mcp_doctor.render_human(_report(("pi",), elapsed_ms=1874))
        assert "1874" in text
        assert str(config.MCP_CONNECT_TIMEOUT_SECONDS) in text

    def test_the_report_names_the_agent_key(self) -> None:
        text = mcp_doctor.render_human(_report(("codex",)))
        assert mcp_registration.ADAPTERS["codex"]["connect_timeout_key"] in text

    def test_the_report_repeats_opencodes_note(self) -> None:
        assert "opencode" in mcp_doctor.render_human(_report(("opencode",)))


class TestCommandHandler:
    """The handler's exit code, its budget source, and its stream discipline (D1)."""

    @pytest.fixture(autouse=True)
    def _isolate_registrations(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Never read the developer machine's real agent configs in handler tests."""
        monkeypatch.setattr(mcp_doctor, "check_registrations", lambda *a, **k: ())

    def _args(self, **overrides: Any) -> argparse.Namespace:
        base: dict[str, Any] = {"agent": None, "json": False, "scope": "user", "user_config": None}
        base.update(overrides)
        return argparse.Namespace(**base)

    def test_a_measurement_over_budget_still_exits_zero(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """D1: informational, exactly like ``dropped_timeout_note``. A slow machine
        is not a broken registration, and an exit code that said so would recreate
        the confusion the issue exists to remove."""
        monkeypatch.setattr(
            mcp_doctor,
            "measure",
            lambda *a, **k: _ok_measurement(config.MCP_CONNECT_TIMEOUT_SECONDS * 1000 + 5000),
        )
        assert cli._cmd_mcp_doctor(self._args()) == 0
        assert "--connect-timeout" in capsys.readouterr().out

    def test_nothing_measurable_exits_one_and_names_what_it_tried(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(
            mcp_doctor,
            "measure",
            lambda *a, **k: mcp_doctor.Measurement(
                entry_point="sofer-mcp", elapsed_ms=0, ok=False, error="boom"
            ),
        )
        assert cli._cmd_mcp_doctor(self._args()) == 1
        captured = capsys.readouterr()
        assert "sofer-mcp" in captured.err + captured.out

    def test_the_handler_uses_the_configured_connect_deadline(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """rule 1: the budget compared is the ``[tool.sofer]`` value, never a literal."""
        seen: list[Any] = []

        def _capture(*_args: Any, **kwargs: Any) -> mcp_doctor.Measurement:
            seen.append(kwargs.get("timeout_seconds"))
            return _ok_measurement()

        monkeypatch.setattr(mcp_doctor, "measure", _capture)
        cli._cmd_mcp_doctor(self._args())
        assert seen == [float(config.MCP_CONNECT_TIMEOUT_SECONDS)]

    def test_the_json_flag_emits_json_on_stdout(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(mcp_doctor, "measure", lambda *a, **k: _ok_measurement())
        assert cli._cmd_mcp_doctor(self._args(json=True)) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is True
        assert payload["measured_ms"] == 1800

    def test_the_agent_flag_restricts_the_rows(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(mcp_doctor, "measure", lambda *a, **k: _ok_measurement())
        assert cli._cmd_mcp_doctor(self._args(agent="codex", json=True)) == 0
        payload = json.loads(capsys.readouterr().out)
        assert [row["agent"] for row in payload["agents"]] == ["codex"]

    def test_the_all_agent_value_is_accepted(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(mcp_doctor, "measure", lambda *a, **k: _ok_measurement())
        assert cli._cmd_mcp_doctor(self._args(agent="all", json=True)) == 0
        payload = json.loads(capsys.readouterr().out)
        assert len(payload["agents"]) == len(mcp_registration.AGENT_NAMES)


class TestCliSurface:
    """Rule 14: ``cli.py`` is under a 100.00% line mandate, so its surface is hit
    through the real subprocess boundary the PB-02 helper provides."""

    def test_mcp_help_lists_doctor(self, tmp_path: Path) -> None:
        result = run_cli(["mcp", "--help"], cwd=tmp_path)
        assert result.returncode == 0
        assert "doctor" in result.stdout

    def test_doctor_help_lists_its_flags(self, tmp_path: Path) -> None:
        result = run_cli(["mcp", "doctor", "--help"], cwd=tmp_path)
        assert result.returncode == 0
        assert "--agent" in result.stdout
        assert "--json" in result.stdout

    def test_doctor_help_documents_what_is_measured(self, tmp_path: Path) -> None:
        result = run_cli(["mcp", "doctor", "--help"], cwd=tmp_path)
        assert "initialize" in result.stdout


class TestRealLaunch:
    """The one test that spawns the real server, so the injected transport is not
    the only thing ever exercised (issue #322: measure the *real* launch)."""

    def test_the_real_launch_is_measured_and_reported_as_json(self, tmp_path: Path) -> None:
        config_path = _write_json_config(tmp_path / "opencode.json", _opencode_entry(str(tmp_path)))
        result = run_cli(
            [
                "mcp",
                "doctor",
                "--agent",
                "opencode",
                "--user-config",
                str(config_path),
                "--json",
            ],
            cwd=tmp_path,
            timeout=PROCESS_TIMEOUT_SECONDS * 4,
        )
        assert result.returncode == 0, result.stderr
        payload = json.loads(result.stdout)
        assert payload["ok"] is True
        assert payload["measured_ms"] > 0
        assert payload["registrations"][0]["status"] == "ok"


class TestRegistrationChecks:
    """Read-only validation of the registered ``sofer`` entry (issue #432)."""

    def test_a_valid_entry_is_ok_and_writes_nothing(self, tmp_path: Path) -> None:
        config_path = _write_json_config(tmp_path / "opencode.json", _opencode_entry(str(tmp_path)))
        before = config_path.read_bytes()
        check = mcp_doctor.check_registration("opencode", config_path)
        assert check.status == "ok"
        assert check.ok is True
        assert check.broken is False
        assert check.findings == ()
        assert check.config_path == str(config_path)
        assert check.entry_path == "mcp.sofer"
        assert config_path.read_bytes() == before
        assert not Path(str(config_path) + ".bak").exists()

    def test_opencode_v2_nested_layout_is_accepted(self, tmp_path: Path) -> None:
        config_path = _write_json_config(
            tmp_path / "opencode.json", _opencode_entry(str(tmp_path)), nested=True
        )
        check = mcp_doctor.check_registration("opencode", config_path)
        assert check.status == "ok"
        assert check.entry_path == "mcp.servers.sofer"

    def test_opencode_v2_nested_layout_reports_a_broken_cwd(self, tmp_path: Path) -> None:
        missing = tmp_path / "moved"
        config_path = _write_json_config(
            tmp_path / "opencode.json",
            _opencode_entry(str(missing)),
            nested=True,
        )
        check = mcp_doctor.check_registration("opencode", config_path)
        assert check.status == "broken"
        assert check.entry_path == "mcp.servers.sofer"
        assert check.findings[0].code == "cwd_not_found"

    def test_missing_config_is_distinguished_from_a_broken_entry(self, tmp_path: Path) -> None:
        config_path = tmp_path / "opencode.json"
        check = mcp_doctor.check_registration("opencode", config_path)
        assert check.status == "not_registered"
        finding = check.findings[0]
        assert finding.code == "config_missing"
        assert finding.field == "config"
        assert str(config_path) in finding.message
        assert "sofer mcp add --agent opencode" in finding.remedy

    def test_malformed_config_is_unreadable(self, tmp_path: Path) -> None:
        config_path = tmp_path / "opencode.json"
        config_path.write_text("{ not json", encoding="utf-8")
        check = mcp_doctor.check_registration("opencode", config_path)
        assert check.status == "broken"
        finding = check.findings[0]
        assert finding.code == "config_unreadable"
        assert finding.field == "config"
        assert str(config_path) in finding.message

    def test_missing_entry_is_distinguished(self, tmp_path: Path) -> None:
        config_path = tmp_path / "opencode.json"
        config_path.write_text(json.dumps({"mcp": {"other": {"type": "local"}}}), encoding="utf-8")
        check = mcp_doctor.check_registration("opencode", config_path)
        assert check.status == "not_registered"
        finding = check.findings[0]
        assert finding.code == "entry_missing"
        assert finding.field == "mcp.sofer"
        assert str(config_path) in finding.message

    def test_non_mapping_entry_is_invalid(self, tmp_path: Path) -> None:
        config_path = _write_json_config(tmp_path / "opencode.json", "not-a-mapping")
        check = mcp_doctor.check_registration("opencode", config_path)
        assert check.status == "broken"
        assert check.findings[0].code == "entry_invalid"
        assert check.findings[0].field == "mcp.sofer"

    def test_opencode_missing_protocol_is_broken(self, tmp_path: Path) -> None:
        """Issue #436: opencode needs protocol=legacy for the initialize handshake."""
        entry = _opencode_entry(str(tmp_path))
        entry.pop("protocol")
        config_path = _write_json_config(tmp_path / "opencode.json", entry)
        check = mcp_doctor.check_registration("opencode", config_path)
        assert check.status == "broken"
        finding = next(f for f in check.findings if f.code == "protocol_missing")
        assert finding.field == "protocol"
        assert finding.path is None
        assert "legacy" in finding.message
        assert "sofer mcp add --agent opencode" in finding.remedy

    @pytest.mark.parametrize("protocol", ["2026-07-28", "auto"])
    def test_opencode_non_legacy_protocol_is_broken(self, tmp_path: Path, protocol: str) -> None:
        entry = _opencode_entry(str(tmp_path), extra={"protocol": protocol})
        config_path = _write_json_config(tmp_path / "opencode.json", entry)
        check = mcp_doctor.check_registration("opencode", config_path)
        assert check.status == "broken"
        finding = next(f for f in check.findings if f.code == "protocol_invalid")
        assert finding.field == "protocol"
        assert protocol in finding.message
        assert "legacy" in finding.message

    def test_missing_command_is_distinguished(self, tmp_path: Path) -> None:
        entry = _opencode_entry(str(tmp_path))
        entry.pop("command")
        config_path = _write_json_config(tmp_path / "opencode.json", entry)
        check = mcp_doctor.check_registration("opencode", config_path)
        assert check.status == "broken"
        finding = check.findings[0]
        assert finding.code == "command_missing"
        assert finding.field == "command"

    def test_unresolved_command_is_distinguished(self, tmp_path: Path) -> None:
        entry = _opencode_entry(str(tmp_path), command=["no-such-sofer-binary-xyz"])
        config_path = _write_json_config(tmp_path / "opencode.json", entry)
        check = mcp_doctor.check_registration("opencode", config_path, which=lambda _name: None)
        assert check.status == "broken"
        finding = check.findings[0]
        assert finding.code == "command_not_found"
        assert finding.field == "command"
        assert "no-such-sofer-binary-xyz" in finding.message
        assert "no-such-sofer-binary-xyz" in (finding.path or "")

    def test_missing_cwd_is_dynamic_and_valid(self, tmp_path: Path) -> None:
        entry = _opencode_entry(str(tmp_path))
        entry.pop("cwd")
        config_path = _write_json_config(tmp_path / "opencode.json", entry)
        check = mcp_doctor.check_registration("opencode", config_path)
        assert check.status == "ok"
        assert check.ok is True
        assert check.findings == ()

    def test_nonexistent_cwd_names_field_and_resolved_path(self, tmp_path: Path) -> None:
        missing = tmp_path / "moved-dir"
        config_path = _write_json_config(tmp_path / "opencode.json", _opencode_entry(str(missing)))
        check = mcp_doctor.check_registration("opencode", config_path)
        assert check.status == "broken"
        finding = check.findings[0]
        assert finding.code == "cwd_not_found"
        assert finding.field == "cwd"
        assert finding.path == str(missing.resolve())
        assert "does not exist" in finding.message
        assert "sofer mcp add --agent opencode" in finding.remedy

    def test_cwd_that_is_a_file_is_not_a_directory(self, tmp_path: Path) -> None:
        a_file = tmp_path / "not-a-dir.txt"
        a_file.write_text("x", encoding="utf-8")
        config_path = _write_json_config(tmp_path / "opencode.json", _opencode_entry(str(a_file)))
        check = mcp_doctor.check_registration("opencode", config_path)
        assert check.status == "broken"
        finding = check.findings[0]
        assert finding.code == "cwd_not_directory"
        assert finding.field == "cwd"
        assert finding.path == str(a_file.resolve())
        assert "not a directory" in finding.message

    def test_declared_root_in_command_args_is_validated(self, tmp_path: Path) -> None:
        missing = tmp_path / "missing-root"
        entry = _opencode_entry(str(tmp_path), command=[sys.executable, "--root", str(missing)])
        config_path = _write_json_config(tmp_path / "opencode.json", entry)
        check = mcp_doctor.check_registration("opencode", config_path)
        assert check.status == "broken"
        finding = next(f for f in check.findings if f.code == "root_not_found")
        assert finding.field == "command.--root"
        assert finding.path == str(missing.resolve())
        assert "sofer mcp add --agent opencode" in finding.remedy

    def test_declared_root_in_env_is_validated(self, tmp_path: Path) -> None:
        missing = tmp_path / "missing-env-root"
        entry = _opencode_entry(str(tmp_path), extra={"env": {"SOFER_MCP_ROOT": str(missing)}})
        config_path = _write_json_config(tmp_path / "opencode.json", entry)
        check = mcp_doctor.check_registration("opencode", config_path)
        assert check.status == "broken"
        finding = next(f for f in check.findings if f.code == "root_not_found")
        assert finding.field == "env.SOFER_MCP_ROOT"
        assert finding.path == str(missing.resolve())

    def test_declared_root_that_exists_is_ok(self, tmp_path: Path) -> None:
        root = tmp_path / "root"
        root.mkdir()
        entry = _opencode_entry(str(tmp_path), command=[sys.executable, f"--root={root}"])
        config_path = _write_json_config(tmp_path / "opencode.json", entry)
        check = mcp_doctor.check_registration("opencode", config_path)
        assert check.status == "ok"

    def test_sofer_mcp_root_variable_reference_is_not_a_literal_path(self, tmp_path: Path) -> None:
        entry = _opencode_entry(
            str(tmp_path), extra={"env": {"SOFER_MCP_ROOT": "${SOFER_MCP_ROOT}"}}
        )
        config_path = _write_json_config(tmp_path / "opencode.json", entry)
        check = mcp_doctor.check_registration("opencode", config_path)
        assert check.status == "ok"

    @pytest.mark.parametrize("agent", list(mcp_registration.AGENT_NAMES))
    def test_each_agent_format_and_location_validates(self, tmp_path: Path, agent: str) -> None:
        spec = mcp_registration.ADAPTERS[agent]
        config_path = _write_agent_config(
            agent,
            tmp_path / agent / spec["user_parts"][-1],
            mcp_registration.build_entry(agent, tmp_path, {}, None) | {"command": _cmd(agent)},
        )
        check = mcp_doctor.check_registration(
            agent, config_path, which=lambda name: f"/usr/bin/{name}"
        )
        assert check.status == "ok", check.findings
        assert check.entry_path == f"{spec['key']}.sofer"
        assert check.config_path == str(config_path)

    def test_project_scope_resolves_from_cwd(self, tmp_path: Path) -> None:
        config_path = _write_json_config(tmp_path / "opencode.json", _opencode_entry(str(tmp_path)))
        checks = mcp_doctor.check_registrations(["opencode"], scope="project", cwd=tmp_path)
        assert checks[0].config_path == str(config_path.resolve())
        assert checks[0].status == "ok"

    def test_user_config_wins_for_the_selected_agent(self, tmp_path: Path) -> None:
        config_path = _write_json_config(tmp_path / "custom.json", _opencode_entry(str(tmp_path)))
        checks = mcp_doctor.check_registrations(["opencode"], user_config=str(config_path))
        assert checks[0].config_path == str(config_path.resolve())
        assert checks[0].status == "ok"

    def test_default_user_locations_resolve_from_home_and_env_overrides(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
        for env_var in ("CODEX_HOME", "PI_CODING_AGENT_DIR", "HERMES_HOME"):
            monkeypatch.delenv(env_var, raising=False)
        opencode_path = _write_agent_config(
            "opencode",
            tmp_path / ".config" / "opencode" / "opencode.json",
            _opencode_entry(str(tmp_path)),
        )
        codex_home = tmp_path / "codex-home"
        codex_path = _write_agent_config(
            "codex",
            codex_home / "config.toml",
            {"command": sys.executable, "cwd": str(tmp_path)},
        )
        monkeypatch.setenv("CODEX_HOME", str(codex_home))
        checks = mcp_doctor.check_registrations(["opencode", "codex"], scope="user")
        assert checks[0].config_path == str(opencode_path)
        assert checks[0].status == "ok"
        assert checks[1].config_path == str(codex_path)
        assert checks[1].status == "ok"

    def test_configured_path_separators_are_preserved(self, tmp_path: Path) -> None:
        missing = tmp_path / "moved-dir"
        config_path = _write_json_config(
            tmp_path / "nested" / "opencode.json", _opencode_entry(str(missing))
        )
        check = mcp_doctor.check_registration("opencode", config_path)
        assert check.config_path == str(config_path)
        assert check.findings[0].path == str(missing.resolve())
        assert str(missing.resolve()) in check.findings[0].message


def _cmd(agent: str) -> Any:
    """A command form that always resolves without touching ``PATH``."""
    spec = mcp_registration.ADAPTERS[agent]
    return ["sofer-mcp"] if spec["command"] == "array" else "sofer-mcp"


class TestRegistrationReport:
    """Broken registrations are reported in JSON and human output (issue #432)."""

    def _broken_check(self, tmp_path: Path) -> mcp_doctor.RegistrationCheck:
        config_path = _write_json_config(
            tmp_path / "opencode.json",
            _opencode_entry(str(tmp_path / "moved-dir")),
        )
        return mcp_doctor.check_registration("opencode", config_path)

    def test_payload_carries_stable_registration_keys(self, tmp_path: Path) -> None:
        check = self._broken_check(tmp_path)
        payload = mcp_doctor.to_payload(_report(("opencode",), registrations=(check,)), exit_code=1)
        assert payload["ok"] is False
        assert payload["exit_code"] == 1
        registration = payload["registrations"][0]
        assert set(registration) == {
            "agent",
            "scope",
            "config_path",
            "status",
            "ok",
            "entry_path",
            "findings",
        }
        finding = registration["findings"][0]
        assert set(finding) == {"code", "field", "path", "message", "remedy"}

    def test_human_output_matches_the_json_findings(self, tmp_path: Path) -> None:
        check = self._broken_check(tmp_path)
        report = _report(("opencode",), registrations=(check,))
        human = mcp_doctor.render_human(report)
        payload = mcp_doctor.to_payload(report, exit_code=1)
        finding = payload["registrations"][0]["findings"][0]
        assert "opencode" in human
        assert check.config_path in human
        assert finding["field"] in human
        assert finding["path"] in human
        assert "does not exist" in human
        assert "sofer mcp add --agent opencode" in human

    def test_valid_registration_reports_ok_in_human_output(self, tmp_path: Path) -> None:
        config_path = _write_json_config(tmp_path / "opencode.json", _opencode_entry(str(tmp_path)))
        check = mcp_doctor.check_registration("opencode", config_path)
        human = mcp_doctor.render_human(_report(("opencode",), registrations=(check,)))
        assert "OK" in human
        assert check.config_path in human


class TestRegistrationHandler:
    """The doctor handler combines the measurement with registration checks."""

    @pytest.fixture(autouse=True)
    def _ok_measurement(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(mcp_doctor, "measure", lambda *a, **k: _ok_measurement())

    def _args(self, **overrides: Any) -> argparse.Namespace:
        base: dict[str, Any] = {
            "agent": "opencode",
            "json": False,
            "scope": "user",
            "user_config": None,
        }
        base.update(overrides)
        return argparse.Namespace(**base)

    def test_broken_registration_exits_one_and_names_the_repair(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        config_path = _write_json_config(
            tmp_path / "opencode.json",
            _opencode_entry(str(tmp_path / "moved-dir")),
        )
        code = cli._cmd_mcp_doctor(self._args(user_config=str(config_path), json=True))
        assert code == 1
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is False
        assert payload["registrations"][0]["status"] == "broken"
        finding = payload["registrations"][0]["findings"][0]
        assert finding["code"] == "cwd_not_found"
        assert "sofer mcp add --agent opencode" in finding["remedy"]

    def test_missing_opencode_protocol_exits_one_and_names_protocol(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        entry = _opencode_entry(str(tmp_path))
        entry.pop("protocol")
        config_path = _write_json_config(tmp_path / "opencode.json", entry)
        code = cli._cmd_mcp_doctor(self._args(user_config=str(config_path), json=True))
        assert code == 1
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is False
        finding = payload["registrations"][0]["findings"][0]
        assert finding["code"] == "protocol_missing"
        assert finding["field"] == "protocol"
        assert "sofer mcp add --agent opencode" in finding["remedy"]

    def test_valid_registration_exits_zero_and_reports_healthy(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        config_path = _write_json_config(tmp_path / "opencode.json", _opencode_entry(str(tmp_path)))
        code = cli._cmd_mcp_doctor(self._args(user_config=str(config_path), json=True))
        assert code == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is True
        assert payload["registrations"][0]["status"] == "ok"
        assert payload["measured_ms"] > 0

    def test_missing_registration_is_distinguished_without_exit_one(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        config_path = tmp_path / "missing.json"
        code = cli._cmd_mcp_doctor(self._args(user_config=str(config_path), json=True))
        assert code == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["registrations"][0]["status"] == "not_registered"
        assert payload["registrations"][0]["findings"][0]["code"] == "config_missing"

    def test_measurement_failure_still_exits_one(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        config_path = _write_json_config(tmp_path / "opencode.json", _opencode_entry(str(tmp_path)))
        monkeypatch.setattr(
            mcp_doctor,
            "measure",
            lambda *a, **k: mcp_doctor.Measurement(
                entry_point="sofer-mcp", elapsed_ms=0, ok=False, error="boom"
            ),
        )
        code = cli._cmd_mcp_doctor(self._args(user_config=str(config_path)))
        assert code == 1

    def test_user_config_is_rejected_with_agent_all(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code = cli._cmd_mcp_doctor(
            self._args(agent="all", user_config=str(tmp_path / "opencode.json"))
        )
        assert code == 1
        assert "--user-config" in capsys.readouterr().err

    def test_default_agent_checks_every_registered_agent(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        seen: list[Any] = []

        def _capture(agents: Any, **kwargs: Any) -> tuple[Any, ...]:
            seen.append((list(agents), kwargs))
            return tuple(
                mcp_doctor.RegistrationCheck(
                    agent=agent,
                    scope="user",
                    config_path=f"<{agent}>",
                    entry_path=None,
                    status="ok",
                    findings=(),
                )
                for agent in agents
            )

        monkeypatch.setattr(mcp_doctor, "check_registrations", _capture)
        assert cli._cmd_mcp_doctor(self._args(agent=None, json=True)) == 0
        assert seen[0][0] == list(mcp_registration.AGENT_NAMES)
        payload = json.loads(capsys.readouterr().out)
        assert len(payload["registrations"]) == len(mcp_registration.AGENT_NAMES)


class TestDoctorRegistrationCli:
    """CLI help and subprocess surface for the registration check."""

    def test_doctor_help_lists_registration_flags(self, tmp_path: Path) -> None:
        result = run_cli(["mcp", "doctor", "--help"], cwd=tmp_path)
        assert result.returncode == 0
        assert "--scope" in result.stdout
        assert "--user-config" in result.stdout
        assert "registration" in result.stdout.lower()

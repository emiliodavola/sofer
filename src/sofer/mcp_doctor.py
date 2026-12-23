"""Measure the real ``sofer-mcp`` cold start and compare it with the written deadline.

Issue #322. PR #311 writes each host's connect/startup deadline into the
registration entry from a value chosen against a *measurement* (the 16-32 s the
specs quote) rather than a measurement of **this** machine. On a slower host, a
cold container, or after a dependency lands in the import path, the written value
can be too small - and the failure is indistinguishable from a broken
registration, which is the symptom #287 exists to remove.

This module supplies the missing diagnostic: it spawns the real server, times the
stdio ``initialize`` round trip (import timing measures the wrong thing - the
host's deadline covers connect **and** handshake), and reports the measurement
beside the per-agent key and the value ``sofer mcp add`` would write there.

Three contracts this module keeps deliberately:

- **No MCP SDK import.** It must stay importable without the optional ``mcp``
  extra, because one of its most useful answers is "the server could not start":
  a doctor that refused to load without the very dependency it diagnoses would be
  useless in exactly the case that matters. The child needs the extra, not this
  module.
- **The measurement never changes an exit code by itself.** A slow machine is not
  a broken registration; the same informational contract as
  :func:`sofer.mcp_registration.dropped_timeout_note`. Only "nothing could be
  measured" is a failure, and the caller reads that from :attr:`Measurement.ok`.
- **The values are single-sourced.** Every key and value a row reports comes from
  :func:`sofer.mcp_registration.timeout_entry_keys`, so the doctor cannot disagree
  with what ``mcp add`` writes.

It also performs a read-only registration check (issue #432): for each selected
agent it validates the config file, entry presence, command resolution, the
adapter's required ``protocol`` value when it declares one (opencode requires
``"legacy"``; issue #436), an explicit ``cwd`` when present (absence is the
valid dynamic default), and any declared ``--root``/``SOFER_MCP_ROOT`` path,
reporting findings with the agent, config path, field, path and repair command
in both human and JSON output.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sofer import mcp_registration
from sofer._version import get_version

#: Console-script name declared by ``[project.scripts]`` in pyproject.toml.
CONSOLE_SCRIPT_NAME: str = "sofer-mcp"

#: Module entry point used when the console script is not on ``PATH``, so an
#: uninstalled checkout still measures (issue #322 §"Proposed solution" 3).
MODULE_ENTRY_POINT: tuple[str, ...] = ("-c", "from sofer.mcp_server import main; main()")

#: Label for the fallback entry point in reports and error messages.
MODULE_ENTRY_LABEL: str = "python -m sofer.mcp_server"

#: The MCP wire version this client asks for. The server negotiates and echoes
#: its own choice, so a mismatch surfaces as a protocol answer rather than a
#: silent misread.
PROTOCOL_VERSION: str = "2025-06-18"

#: Client name this module identifies itself with during ``initialize``.
_CLIENT_NAME: str = "sofer-mcp-doctor"

#: JSON-RPC id of the single request this module sends.
_INITIALIZE_REQUEST_ID: int = 1

#: How much of the child's stderr to quote when it fails to answer.
_STDERR_TAIL_CHARS: int = 400

#: How long to wait for a killed child to be reaped.
_REAP_TIMEOUT_SECONDS: float = 5.0

#: Registration check statuses (#432). ``not_registered`` is neutral (no config
#: or no ``sofer`` entry); ``broken`` is an entry that cannot launch correctly.
_REGISTRATION_OK: str = "ok"
_REGISTRATION_NOT_REGISTERED: str = "not_registered"
_REGISTRATION_BROKEN: str = "broken"

#: Finding codes that mean "there is nothing registered here", not "broken".
#: A broken entry changes the exit code; an unregistered agent does not.
_NOT_REGISTERED_CODES: frozenset[str] = frozenset({"config_missing", "entry_missing"})


@dataclass(frozen=True)
class EntryPoint:
    """One way to launch the server, in the order resolution prefers them.

    Attributes:
        label: Human-facing name, used in reports and error messages.
        command: argv prefix, ready to pass to ``subprocess.Popen``.
    """

    label: str
    command: tuple[str, ...]


@dataclass(frozen=True)
class Measurement:
    """The outcome of one real launch attempt.

    Attributes:
        entry_point: Label of the entry point that was attempted.
        elapsed_ms: Wall clock of the ``initialize`` round trip, in milliseconds.
        ok: Whether the round trip completed and its answer parsed.
        error: Why it did not, prefixed with the entry point tried; ``None`` on success.
    """

    entry_point: str
    elapsed_ms: int
    ok: bool
    error: str | None = None


@dataclass(frozen=True)
class RegistrationFinding:
    """One reason a registered entry is not usable (issue #432).

    Attributes:
        code: Stable machine key (``config_missing``, ``config_unreadable``,
            ``entry_missing``, ``entry_invalid``, ``command_missing``,
            ``command_not_found``, ``protocol_missing``, ``protocol_invalid``,
            ``cwd_missing``, ``cwd_not_found``, ``cwd_not_directory``,
            ``root_missing``, ``root_not_found`` or ``root_not_directory``).
        field: Broken entry field (``config``, ``cwd``, ``command``,
            ``protocol``, ``command.--root``, ``env.SOFER_MCP_ROOT``, ...).
        path: Resolved/configured path the finding concerns, when there is one.
        message: Human-readable explanation naming the path and the problem.
        remedy: Exact repair command, or the manual edit hint.
    """

    code: str
    field: str
    path: str | None
    message: str
    remedy: str


@dataclass(frozen=True)
class RegistrationCheck:
    """Read-only validation of one agent's registered ``sofer`` entry (#432).

    Attributes:
        agent: Registry agent name.
        scope: Config scope checked (``"user"`` or ``"project"``).
        config_path: Config file inspected.
        entry_path: Dotted path of the entry, or ``None`` when absent.
        status: ``"ok"``, ``"not_registered"`` or ``"broken"``.
        findings: Every problem found, in check order; empty when status is ok.
    """

    agent: str
    scope: str
    config_path: str
    entry_path: str | None
    status: str
    findings: tuple[RegistrationFinding, ...]

    @property
    def ok(self) -> bool:
        """Whether the entry is registered and valid."""
        return self.status == _REGISTRATION_OK

    @property
    def broken(self) -> bool:
        """Whether the entry exists but cannot launch as configured."""
        return self.status == _REGISTRATION_BROKEN


@dataclass(frozen=True)
class AgentRow:
    """What ``sofer mcp add`` writes for one agent's cold-start deadline.

    Attributes:
        agent: Registry agent name.
        key: The entry key carrying the cold-start deadline -
            ``connect_timeout_key or timeout_key`` - or ``None`` when the agent's
            schema accepts no timeout at all (no registered agent today: opencode
            was the example until issue #320 gave it the scalar its schema takes).
        value: The value written to :attr:`key`, in :attr:`unit`, or ``None``.
        unit: The adapter's unit for that key, or ``None`` when there is no key.
        note: MCP-REG-05's ``dropped_timeout_note`` when the agent has no key.
    """

    agent: str
    key: str | None
    value: int | None
    unit: str | None
    note: str | None


@dataclass(frozen=True)
class Report:
    """A measurement plus what each agent would be configured with.

    Attributes:
        measurement: The launch measurement.
        rows: One :class:`AgentRow` per requested agent, in the requested order.
        budget_seconds: The configured connect deadline the measurement is compared to.
        exceeds_budget: Whether the measurement is above that deadline.
        guidance: What to raise when it is, naming both flags; ``None`` otherwise.
        registrations: Read-only registration checks, in the requested order.
    """

    measurement: Measurement
    rows: tuple[AgentRow, ...]
    budget_seconds: int
    exceeds_budget: bool
    guidance: str | None
    registrations: tuple[RegistrationCheck, ...] = ()


def resolve_entry_point(which: Callable[[str], str | None] | None = None) -> EntryPoint:
    """Return the entry point to measure.

    Args:
        which: ``shutil.which``-compatible lookup, injected for tests.

    Returns:
        The console script when it is on ``PATH``, else the module entry point.
    """
    lookup = which or shutil.which
    found = lookup(CONSOLE_SCRIPT_NAME)
    if found:
        return EntryPoint(label=CONSOLE_SCRIPT_NAME, command=(found,))
    return EntryPoint(label=MODULE_ENTRY_LABEL, command=(sys.executable, *MODULE_ENTRY_POINT))


def measure(
    entry_point: EntryPoint,
    *,
    timeout_seconds: float,
    round_trip: Callable[[EntryPoint, float], float] | None = None,
) -> Measurement:
    """Time the ``initialize`` round trip of *entry_point*.

    Args:
        entry_point: What to spawn.
        timeout_seconds: The host deadline to reproduce; exceeding it is the finding.
        round_trip: Transport, injected for tests. Defaults to the real spawn.

    Returns:
        A :class:`Measurement`. A failure is always reported, never raised: a
        diagnostic that crashes instead of reporting is useless to the user who
        needs it.
    """
    transport = round_trip or _spawn_round_trip
    try:
        elapsed_seconds = transport(entry_point, timeout_seconds)
    except Exception as exc:
        return Measurement(
            entry_point=entry_point.label,
            elapsed_ms=0,
            ok=False,
            error=f"{entry_point.label}: {exc}",
        )
    return Measurement(
        entry_point=entry_point.label,
        elapsed_ms=round(elapsed_seconds * 1000),
        ok=True,
    )


def agent_rows(agents: Iterable[str], timeouts: mcp_registration.Timeouts) -> tuple[AgentRow, ...]:
    """Build one row per agent from the values ``mcp add`` would write.

    The cold-start key is ``connect_timeout_key or timeout_key``: pi, gemini and
    the single-key hosts declare one ``timeout`` that receives the request value,
    and only codex and hermes declare a separate startup key. The row therefore
    carries the adapter's own unit, so gemini's milliseconds cannot be read as
    seconds.

    Args:
        agents: Registry agent names, in the order to report.
        timeouts: The deadlines to read the values from.

    Returns:
        One :class:`AgentRow` per agent; an agent whose schema accepts no timeout
        carries its MCP-REG-05 note and no value.
    """
    rows: list[AgentRow] = []
    for agent in agents:
        spec = mcp_registration.ADAPTERS.get(agent)
        if spec is None:
            rows.append(AgentRow(agent, None, None, None, None))
            continue
        key = spec["connect_timeout_key"] or spec["timeout_key"]
        if key is None:
            rows.append(
                AgentRow(
                    agent,
                    None,
                    None,
                    None,
                    mcp_registration.dropped_timeout_note(agent, timeouts),
                )
            )
            continue
        written = mcp_registration.timeout_entry_keys(agent, timeouts)
        rows.append(AgentRow(agent, key, written[key], spec["timeout_unit"], None))
    return tuple(rows)


def check_registrations(
    agents: Iterable[str],
    *,
    scope: mcp_registration.Scope = "user",
    cwd: Path | None = None,
    user_config: str | None = None,
    which: Callable[[str], str | None] | None = None,
) -> tuple[RegistrationCheck, ...]:
    """Validate each selected agent's registered entry read-only (issue #432).

    Args:
        agents: Registry agent names, in the order to report.
        scope: Config scope to resolve for each agent.
        cwd: Project directory anchor for ``scope="project"``.
        user_config: Explicit user-scope config **file** (single-agent only).
        which: ``shutil.which``-compatible lookup, injected for tests.

    Returns:
        One :class:`RegistrationCheck` per agent, in the requested order.
    """
    return tuple(
        check_registration(
            agent,
            mcp_registration.resolve_config_path(agent, scope, cwd, user_config),
            scope=scope,
            which=which,
        )
        for agent in agents
    )


def check_registration(
    agent: str,
    config_path: Path,
    *,
    scope: mcp_registration.Scope = "user",
    which: Callable[[str], str | None] | None = None,
) -> RegistrationCheck:
    """Validate one agent's registered ``sofer`` entry without writing anything.

    Checks the config exists and parses, the ``sofer`` entry is present (both
    opencode layouts are accepted), the configured command resolves, the
    adapter's required ``protocol`` value is present (opencode: ``"legacy"``,
    issue #436), an explicit ``cwd`` (when present) is an existing directory —
    absence means the host launches in its session cwd — and every declared
    ``--root`` / ``SOFER_MCP_ROOT`` path is an existing directory. A missing
    config or missing entry is reported as ``not_registered``; an entry that is
    present but unusable is ``broken``.

    Args:
        agent: Registry agent name.
        config_path: Config file to inspect.
        scope: Config scope that produced *config_path* (used in the remedy).
        which: ``shutil.which``-compatible lookup, injected for tests.

    Returns:
        The :class:`RegistrationCheck` with every finding found.
    """
    remedy = _repair_command(agent, scope)
    config_text = str(config_path)
    if not config_path.exists():
        finding = RegistrationFinding(
            code="config_missing",
            field="config",
            path=config_text,
            message=f"config file does not exist: {config_text}",
            remedy=remedy,
        )
        return _check(agent, scope, config_text, None, (finding,))
    try:
        doc, _fmt = mcp_registration.read_config(config_path)
    except Exception as exc:
        finding = RegistrationFinding(
            code="config_unreadable",
            field="config",
            path=config_text,
            message=f"config file is unreadable or malformed: {config_text}: {exc}",
            remedy=remedy,
        )
        return _check(agent, scope, config_text, None, (finding,))
    value, entry_field, found = mcp_registration.locate_entry(agent, doc)
    if not found:
        finding = RegistrationFinding(
            code="entry_missing",
            field=entry_field,
            path=None,
            message=f"no 'sofer' entry at {entry_field} in {config_text}",
            remedy=remedy,
        )
        return _check(agent, scope, config_text, None, (finding,))
    if not isinstance(value, Mapping):
        finding = RegistrationFinding(
            code="entry_invalid",
            field=entry_field,
            path=None,
            message=f"'{entry_field}' is not a mapping in {config_text}",
            remedy=remedy,
        )
        return _check(agent, scope, config_text, entry_field, (finding,))
    entry: Mapping[str, object] = value
    findings: list[RegistrationFinding] = []
    findings.extend(_command_findings(entry, which, remedy))
    findings.extend(_protocol_findings(agent, entry, remedy))
    findings.extend(_cwd_findings(entry, remedy))
    findings.extend(_root_findings(entry, remedy))
    return _check(agent, scope, config_text, entry_field, tuple(findings))


def _check(
    agent: str,
    scope: str,
    config_path: str,
    entry_path: str | None,
    findings: tuple[RegistrationFinding, ...],
) -> RegistrationCheck:
    """Build a :class:`RegistrationCheck` and derive its status."""
    if not findings:
        status = _REGISTRATION_OK
    elif all(finding.code in _NOT_REGISTERED_CODES for finding in findings):
        status = _REGISTRATION_NOT_REGISTERED
    else:
        status = _REGISTRATION_BROKEN
    return RegistrationCheck(
        agent=agent,
        scope=scope,
        config_path=config_path,
        entry_path=entry_path,
        status=status,
        findings=findings,
    )


def _repair_command(agent: str, scope: str) -> str:
    """Return the exact ``sofer mcp add`` remedy for *agent* and *scope*.

    The default registration is dynamic (omits ``cwd``), so the remedy restores
    the host's session-cwd behavior instead of pinning another directory.
    """
    parts = ["sofer mcp add", f"--agent {agent}"]
    if scope == "project":
        parts.append("--scope project")
    return " ".join(parts)


def _command_tokens(value: object) -> list[str]:
    """Normalize an entry ``command`` to argv tokens (empty when absent)."""
    if isinstance(value, str):
        stripped = value.strip()
        return [stripped] if stripped else []
    if isinstance(value, list):
        return [str(item) for item in value]
    return []


def _command_resolves(token: str, which: Callable[[str], str | None] | None) -> bool:
    """Whether the command *token* resolves as a path or on ``PATH``."""
    lookup = which or shutil.which
    candidate = Path(token).expanduser()
    has_separator = any(sep and sep in token for sep in (os.sep, os.altsep))
    if candidate.is_absolute() or has_separator:
        return candidate.is_file()
    return lookup(token) is not None


def _command_findings(
    entry: Mapping[str, object],
    which: Callable[[str], str | None] | None,
    remedy: str,
) -> list[RegistrationFinding]:
    """Check that the configured command is present and resolves."""
    tokens = _command_tokens(entry.get("command"))
    if not tokens or not tokens[0].strip():
        return [
            RegistrationFinding(
                code="command_missing",
                field="command",
                path=None,
                message="command is missing from the entry",
                remedy=remedy,
            )
        ]
    token = tokens[0]
    if _command_resolves(token, which):
        return []
    return [
        RegistrationFinding(
            code="command_not_found",
            field="command",
            path=token,
            message=f"command '{token}' does not resolve on PATH",
            remedy=remedy,
        )
    ]


def _protocol_findings(
    agent: str,
    entry: Mapping[str, object],
    remedy: str,
) -> list[RegistrationFinding]:
    """Check the adapter's required ``protocol`` entry value (issue #436).

    Only adapters that declare a ``protocol`` value need one (opencode requires
    ``"legacy"``). A missing key or any other value keeps the host on its
    default probe-then-fallback sequence, which the MCP SDK latches to the
    2026-07-28 era and refuses the ``initialize`` handshake.
    """
    spec = mcp_registration.ADAPTERS.get(agent)
    required = spec["protocol"] if spec is not None else None
    if required is None:
        return []
    value = entry.get("protocol")
    if value is None:
        return [
            RegistrationFinding(
                code="protocol_missing",
                field="protocol",
                path=None,
                message=(
                    f"protocol is missing from the entry; set it to {required!r} so the "
                    "host skips the server/discover probe and uses the initialize handshake"
                ),
                remedy=remedy,
            )
        ]
    if value != required:
        return [
            RegistrationFinding(
                code="protocol_invalid",
                field="protocol",
                path=None,
                message=(
                    f"protocol is {value!r}; set it to {required!r} so the host skips "
                    "the server/discover probe and uses the initialize handshake"
                ),
                remedy=remedy,
            )
        ]
    return []


def _resolve_declared_path(value: str) -> Path:
    """Expand and resolve a path declared in an entry."""
    try:
        return Path(value).expanduser().resolve()
    except OSError:
        return Path(value).expanduser()


def _cwd_findings(
    entry: Mapping[str, object],
    remedy: str,
) -> list[RegistrationFinding]:
    """Check an explicit ``cwd`` when present; omission is dynamic and valid."""
    if "cwd" not in entry or entry.get("cwd") is None:
        return []
    value = entry.get("cwd")
    if not isinstance(value, str) or not value.strip():
        return [
            RegistrationFinding(
                code="cwd_missing",
                field="cwd",
                path=None,
                message="cwd must be omitted for dynamic resolution or be a non-empty path",
                remedy=remedy,
            )
        ]
    resolved = _resolve_declared_path(value)
    path_text = str(resolved)
    if not resolved.exists():
        return [
            RegistrationFinding(
                code="cwd_not_found",
                field="cwd",
                path=path_text,
                message=f"cwd '{path_text}' does not exist",
                remedy=remedy,
            )
        ]
    if not resolved.is_dir():
        return [
            RegistrationFinding(
                code="cwd_not_directory",
                field="cwd",
                path=path_text,
                message=f"cwd '{path_text}' is not a directory",
                remedy=remedy,
            )
        ]
    return []


def _is_variable_reference(value: str) -> bool:
    """Whether a declared value is a host-resolved env reference, not a path."""
    stripped = value.strip()
    return (
        stripped.startswith("$")
        or "${" in stripped
        or (stripped.startswith("%") and stripped.endswith("%"))
    )


def _scan_root_tokens(prefix: str, tokens: list[str]) -> list[tuple[str, str | None]]:
    """Extract ``--root PATH`` / ``--root=PATH`` declarations from argv tokens."""
    roots: list[tuple[str, str | None]] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "--root":
            if index + 1 < len(tokens):
                roots.append((f"{prefix}.--root", tokens[index + 1]))
                index += 2
                continue
            roots.append((f"{prefix}.--root", None))
            index += 1
            continue
        if token.startswith("--root="):
            roots.append((f"{prefix}.--root", token.split("=", 1)[1]))
        index += 1
    return roots


def _scan_root_string(prefix: str, value: str) -> list[tuple[str, str | None]]:
    """Extract a ``--root`` declaration embedded in a command/args string."""
    if "--root" not in value:
        return []
    match = re.search(r"--root(?:=|\s+)(?:\"([^\"]*)\"|'([^']*)'|(\S+))", value)
    if match is not None:
        raw = next(group for group in match.groups() if group is not None)
        return [(f"{prefix}.--root", raw)]
    if re.search(r"(?:^|\s)--root(?:\s|$)", value):
        return [(f"{prefix}.--root", None)]
    return []


def _declared_roots(entry: Mapping[str, object]) -> list[tuple[str, str | None]]:
    """Collect every ``--root`` / ``SOFER_MCP_ROOT`` path declared in *entry*."""
    roots: list[tuple[str, str | None]] = []
    command_tokens = _command_tokens(entry.get("command"))
    roots.extend(_scan_root_tokens("command", command_tokens[1:]))
    raw_command = entry.get("command")
    if isinstance(raw_command, str):
        roots.extend(_scan_root_string("command", raw_command))
    raw_args = entry.get("args")
    if isinstance(raw_args, list):
        roots.extend(_scan_root_tokens("args", [str(item) for item in raw_args]))
    elif isinstance(raw_args, str):
        roots.extend(_scan_root_string("args", raw_args))
    for prefix in ("env", "environment"):
        mapping = entry.get(prefix)
        if isinstance(mapping, Mapping) and "SOFER_MCP_ROOT" in mapping:
            raw = mapping["SOFER_MCP_ROOT"]
            roots.append(
                (
                    f"{prefix}.SOFER_MCP_ROOT",
                    raw if isinstance(raw, str) else None,
                )
            )
    return roots


def _root_findings(
    entry: Mapping[str, object],
    remedy: str,
) -> list[RegistrationFinding]:
    """Check every declared ``--root`` / ``SOFER_MCP_ROOT`` path."""
    findings: list[RegistrationFinding] = []
    for field, raw in _declared_roots(entry):
        if raw is None or not raw.strip():
            findings.append(
                RegistrationFinding(
                    code="root_missing",
                    field=field,
                    path=None,
                    message=f"declared root via {field} has no path",
                    remedy=remedy,
                )
            )
            continue
        if _is_variable_reference(raw):
            continue
        resolved = _resolve_declared_path(raw)
        path_text = str(resolved)
        if not resolved.exists():
            findings.append(
                RegistrationFinding(
                    code="root_not_found",
                    field=field,
                    path=path_text,
                    message=f"declared root '{path_text}' ({field}) does not exist",
                    remedy=remedy,
                )
            )
        elif not resolved.is_dir():
            findings.append(
                RegistrationFinding(
                    code="root_not_directory",
                    field=field,
                    path=path_text,
                    message=f"declared root '{path_text}' ({field}) is not a directory",
                    remedy=remedy,
                )
            )
    return findings


def build_report(
    agents: Iterable[str],
    *,
    measurement: Measurement,
    timeouts: mcp_registration.Timeouts,
    budget_seconds: int,
    registrations: tuple[RegistrationCheck, ...] = (),
) -> Report:
    """Collate a measurement and the per-agent rows into one report.

    Args:
        agents: Registry agent names to report.
        measurement: The launch measurement.
        timeouts: The deadlines the rows read their values from.
        budget_seconds: The configured connect deadline to compare against.

    Returns:
        A :class:`Report` with the verdict and, when the budget is exceeded, the
        guidance naming both flags. A failed measurement never reports a verdict.
    """
    exceeds = measurement.ok and measurement.elapsed_ms > budget_seconds * 1000
    guidance: str | None = None
    if exceeds:
        guidance = (
            f"the measured cold start ({measurement.elapsed_ms} ms) is above the configured "
            f"connect deadline ({budget_seconds} s). Raise it with "
            "`sofer mcp add --agent <agent> --connect-timeout <seconds>` (and "
            "`--timeout <seconds>` for the per-request deadline), or raise "
            "`[tool.sofer] mcp_connect_timeout_seconds`."
        )
    return Report(
        measurement=measurement,
        rows=agent_rows(agents, timeouts),
        budget_seconds=budget_seconds,
        exceeds_budget=exceeds,
        guidance=guidance,
        registrations=registrations,
    )


def to_payload(report: Report, *, exit_code: int) -> dict[str, Any]:
    """Return the CLI-R10 stable-key JSON object for *report*.

    Args:
        report: The report to serialize.
        exit_code: The exit code the command will return.

    Returns:
        A JSON-serializable dict of primitives only - the CLI-R10 keys (``ok``,
        ``exit_code``, ``message``) plus this command's own keys, so the line is
        never a Python ``repr``.
    """
    measurement = report.measurement
    return {
        "ok": measurement.ok and exit_code == 0,
        "exit_code": exit_code,
        "message": _summary(measurement, report.budget_seconds, report.registrations),
        "entry_point": measurement.entry_point,
        "measured_ms": measurement.elapsed_ms,
        "connect_timeout_seconds": report.budget_seconds,
        "exceeds_budget": report.exceeds_budget,
        "guidance": report.guidance,
        "error": measurement.error,
        "agents": [
            {
                "agent": row.agent,
                "key": row.key,
                "value": row.value,
                "unit": row.unit,
                "note": row.note,
            }
            for row in report.rows
        ],
        "registrations": [
            {
                "agent": check.agent,
                "scope": check.scope,
                "config_path": check.config_path,
                "status": check.status,
                "ok": check.ok,
                "entry_path": check.entry_path,
                "findings": [
                    {
                        "code": finding.code,
                        "field": finding.field,
                        "path": finding.path,
                        "message": finding.message,
                        "remedy": finding.remedy,
                    }
                    for finding in check.findings
                ],
            }
            for check in report.registrations
        ],
    }


def render_json(report: Report, *, exit_code: int) -> str:
    """Serialize :func:`to_payload` as one line of JSON.

    Args:
        report: The report to serialize.
        exit_code: The exit code the command will return.

    Returns:
        The JSON text, with no Python ``repr`` syntax.
    """
    return json.dumps(to_payload(report, exit_code=exit_code))


def render_human(report: Report) -> str:
    """Render the report for a human reading a terminal.

    Args:
        report: The report to render.

    Returns:
        The text to print, ending in a newline.
    """
    measurement = report.measurement
    lines = ["sofer mcp doctor — the real cold start of `sofer-mcp`", ""]
    if measurement.ok:
        lines.append(
            f"  measured      {measurement.elapsed_ms} ms   (stdio `initialize` round trip)"
        )
    else:
        lines.append(f"  measured      FAILED (0 ms) — {measurement.error}")
    lines.append(f"  entry point   {measurement.entry_point}")
    lines.append(
        f"  budget        {report.budget_seconds} s    ([tool.sofer] mcp_connect_timeout_seconds)"
    )
    lines.append("")
    lines.append("Per-agent cold-start deadline that `sofer mcp add` writes:")
    lines.append("")
    for row in report.rows:
        if row.key is None:
            lines.append(f"  {row.agent:<10} — {row.note or 'carries no timeout key'}")
        else:
            lines.append(f"  {row.agent:<10} {row.key} = {row.value} {row.unit}")
    if report.guidance:
        lines.append("")
        lines.append(f"  !  {report.guidance}")
    lines.append("")
    lines.append("Registered entries (read-only):")
    if not report.registrations:
        lines.append("  (not checked)")
    for check in report.registrations:
        label = {
            _REGISTRATION_OK: "OK",
            _REGISTRATION_NOT_REGISTERED: "NOT REGISTERED",
            _REGISTRATION_BROKEN: "BROKEN",
        }.get(check.status, check.status.upper())
        lines.append(f"  {check.agent:<10} {label:<14} {check.config_path}")
        if check.entry_path:
            lines.append(f"      entry: {check.entry_path}")
        for finding in check.findings:
            lines.append(f"      {finding.code}: {finding.message}")
            if finding.path is not None:
                lines.append(f"      field: {finding.field}  path: {finding.path}")
            else:
                lines.append(f"      field: {finding.field}")
            lines.append(f"      fix:   {finding.remedy}")
    return "\n".join(lines) + "\n"


def _summary(
    measurement: Measurement,
    budget_seconds: int,
    registrations: tuple[RegistrationCheck, ...] = (),
) -> str:
    """Return the one-line status message carried by the JSON payload.

    Args:
        measurement: The measurement to summarize.
        budget_seconds: The configured connect deadline.
        registrations: Registration checks to summarize.

    Returns:
        A single sentence, never empty.
    """
    if not measurement.ok:
        message = f"could not measure the cold start: {measurement.error}"
    else:
        message = (
            f"measured cold start {measurement.elapsed_ms} ms against a "
            f"{budget_seconds} s connect deadline"
        )
    broken = sum(1 for check in registrations if check.broken)
    if broken:
        return f"{message}; {broken} broken registration(s)"
    return message


def _initialize_request() -> dict[str, Any]:
    """Return the single ``initialize`` JSON-RPC request this module sends.

    Returns:
        The request object, with the client identity this module reports.
    """
    return {
        "jsonrpc": "2.0",
        "id": _INITIALIZE_REQUEST_ID,
        "method": "initialize",
        "params": {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": _CLIENT_NAME, "version": get_version()},
        },
    }


def _spawn_round_trip(entry_point: EntryPoint, timeout_seconds: float) -> float:
    """Spawn the server, perform one ``initialize`` round trip, return elapsed seconds.

    The MCP stdio transport frames one JSON-RPC message per line, verified
    against the real server (no ``Content-Length`` headers). A
    ``threading.Timer`` kills the child at the deadline, which makes the blocked
    read return empty and turns the deadline into a reported failure instead of a
    hang - portable, unlike a ``select``-based read.

    Args:
        entry_point: What to spawn.
        timeout_seconds: Budget for the answer.

    Returns:
        Elapsed wall clock in seconds.

    Raises:
        subprocess.TimeoutExpired: The child did not answer within the budget.
        OSError: The child could not be started.
        ValueError: The child answered with something that is not an ``initialize`` result.
    """
    proc = subprocess.Popen(
        list(entry_point.command),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    try:
        if proc.stdin is None or proc.stdout is None:
            raise OSError("the child was spawned without pipes")
        started = time.perf_counter()
        proc.stdin.write(json.dumps(_initialize_request()) + "\n")
        proc.stdin.flush()
        timer = threading.Timer(timeout_seconds, proc.kill)
        timer.start()
        try:
            answer = proc.stdout.readline()
        finally:
            timer.cancel()
        elapsed_seconds = time.perf_counter() - started
        if not answer.strip():
            _kill(proc)
            raise subprocess.TimeoutExpired(cmd=entry_point.label, timeout=timeout_seconds)
        try:
            payload = json.loads(answer)
        except json.JSONDecodeError as exc:
            _kill(proc)
            raise ValueError(
                f"the answer was not JSON ({exc}); stderr: {_stderr_tail(proc)}"
            ) from exc
        if not isinstance(payload.get("result"), dict):
            _kill(proc)
            raise ValueError(f"unexpected answer from the server; stderr: {_stderr_tail(proc)}")
        return elapsed_seconds
    finally:
        _kill(proc)


def _kill(proc: subprocess.Popen[str]) -> None:
    """Kill *proc* and reap it; a no-op when it already exited.

    Args:
        proc: The child to kill.
    """
    if proc.poll() is None:
        proc.kill()
    try:
        proc.wait(timeout=_REAP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        pass


def _stderr_tail(proc: subprocess.Popen[str]) -> str:
    """Return a bounded tail of the child's stderr, for a failure message.

    Only called after the child exited (or was killed), so the read cannot block.

    Args:
        proc: The child whose stderr to read.

    Returns:
        The tail of stderr, or an empty string when there is nothing to read.
    """
    stream = proc.stderr
    if stream is None:
        return ""
    try:
        text: str = stream.read()
    except (OSError, ValueError):
        return ""
    return text.strip()[-_STDERR_TAIL_CHARS:]

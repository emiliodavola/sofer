"""
MCP registration automation for opencode, codex, gemini, pi and hermes.

Provides per-agent adapters (path resolution, JSON/TOML/YAML I/O, merge,
backup, atomic write, delegation probe) and entry builders. The CLI
layer in ``sofer.cli`` orchestrates these helpers.

The supported agent set and every per-agent capability live in the single
:data:`ADAPTERS` registry: adding an agent is one entry there, and
:data:`AGENT_NAMES` (CLI ``choices`` / ``all`` expansion), path
resolution, entry building, merge/remove, native delegation and the
env-drop probe all derive from it (#235, #142).

Each agent has a distinct on-disk shape (entries omit ``cwd`` by default so the
host launches the server in its session working directory; an explicit
``--cwd`` adds the resolved absolute field):

- opencode: ``opencode.json`` JSON
  ``mcp.sofer={type:"local",command:["sofer-mcp"],protocol:"legacy"}``
- codex: ``config.toml`` TOML ``[mcp_servers.sofer] command,env_vars``
- gemini: ``settings.json`` JSON ``mcpServers.sofer={command:"sofer-mcp",env}``
- pi: ``mcp.json`` JSON ``mcpServers.sofer={command:"sofer-mcp",env}``
- hermes: ``config.yaml`` YAML ``mcp_servers.sofer={command:"sofer-mcp",env}``,
  written by the surgical :mod:`sofer._yaml` writer instead of a
  whole-document serialization.

All writes are idempotent, preserve unrelated keys, create a single
``.bak`` backup before the first mutation, and use an atomic
``tmp+os.replace`` commit. Codex ``env_vars`` and the ``env`` mappings of
Gemini/Pi/Hermes persist env NAMES only (an allow-list of keys present in the
environment) — secret values (``HF_TOKEN``, ``SOFER_MCP_APPROVAL_PHRASE``)
are never written to disk. Codex/Gemini use a bare ``$KEY`` reference; Pi's
``pi-mcp-adapter`` and Hermes only interpolate braced ``${KEY}`` references,
so Pi and Hermes entries use that form. ``command`` string/array variations
are normalized before comparison. Native delegation (``codex``/``gemini``) is
probed via ``shutil.which`` + ``--help`` with a timeout and falls back to
file-edit; opencode, pi and hermes always use file-edit.

Hermes reads a single config file with no distinct project-scope file
(``project_scope=False``), so project scope resolves to the same user file and
:func:`single_scope_note` names the substitution on stderr rather than
silently writing a file Hermes never reads.

Native delegation is **fidelity-gated** (#167, #232): it is used only when the
native CLI can express the same registration the file edit would write. When env
NAMES must be forwarded, or ``--scope project`` is requested, and the native CLI
cannot express that faithfully, the delegate declines and the caller edits the
file instead. The gate is :func:`native_delegation_decline_reasons`, driven by
the ``native_env`` / ``native_scope`` / ``native_timeout`` capabilities of
:data:`ADAPTERS`.

Host timeouts are part of the entry contract (issues #287, #296).
:func:`build_entry` writes the deadlines the host must allow into the entry,
using the per-agent key names and unit declared by the adapter
(``timeout_key`` / ``connect_timeout_key`` / ``timeout_unit``) — the same
single-source-of-truth rule as env forwarding. The keys are namespaced under
the ``sofer`` server name only, so no other server in the file changes.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, TypeAlias, TypedDict

from . import _atomic, _toml, _yaml

AgentName: TypeAlias = str
"""Registry key for one supported MCP agent — the domain of :data:`ADAPTERS`.

This is a plain ``str`` alias on purpose: :data:`ADAPTERS` is the single
source of truth for the agent set, and ``typing.Literal`` cannot be derived
from runtime data. Adding an agent means adding exactly one :data:`ADAPTERS`
entry (plus a new field only if the agent needs a shape no other agent has).
"""

Scope = Literal["user", "project"]

_ENV_KEYS: list[str] = ["HF_TOKEN", "SOFER_MCP_APPROVAL_PHRASE"]

_SOFER_ENTRY_NAME = "sofer"
"""Entry name every adapter's servers mapping keys this tool's server under."""

_YAML_SUFFIXES = (".yaml", ".yml")
"""File suffixes that select the ``yaml`` config format."""

_SINGLE_SCOPE_NOTE = (
    "  !  {agent} reads a single user-scope config; --scope project has no "
    "separate file, using {path}"
)
"""Stderr note naming the single-scope substitution (rule 1: one home)."""


class Adapter(TypedDict):
    """Single-source descriptor for one MCP agent.

    Every per-agent branch in this module reads this table — config path,
    entry shape, native delegation, env capability — so adding an agent is
    one entry here (#235).

    Attributes:
        fmt: Config serialization format consumed by ``cli.py`` atomic writes.
            ``"yaml"`` delegates to the surgical :mod:`sofer._yaml` writer,
            which preserves the pre-write document; ``"json"`` / ``"toml"``
            serialize the whole document.
        key: Config table that holds the servers mapping.
        user_parts: Path components under ``Path.home()``, also the fallback
            when ``user_env_dir`` is set but its variable is absent.
        project_parts: Path components under the project root.
        command: ``"array"`` for ``["sofer-mcp"]``, ``"string"`` for ``"sofer-mcp"``.
        adds_type_local: Whether the entry carries ``type="local"`` (opencode).
        protocol: Entry ``protocol`` value the host needs to use the
            ``initialize`` handshake, or ``None`` when the host needs no
            override. opencode requires ``"legacy"`` because its default
            ``protocol: auto`` probes ``server/discover`` with the 2026-07-28
            envelope, latching that protocol era and rejecting the initialize
            fallback (issue #436).
        env: ``"none"`` (dropped), ``"allow_list"`` (``env_vars``), ``"refs"``
            (``env`` ``$KEY`` references) or ``"refs_braced"`` (``env`` ``${KEY}``
            references, Pi's interpolation form).
        delegates: Whether a native ``<agent> mcp add/remove`` is attempted.
        native_env: Whether the native ``mcp add`` can forward env NAMES with
            the file edit's never-persist-values semantics. ``False`` for
            every current agent: the native env flags (``--env`` / ``-e``)
            take literal ``KEY=VALUE`` pairs, so forwarding would persist a
            value — the gate declines and the file edit (NAMES only) runs.
        native_scope: Whether the native ``mcp add``/``mcp remove`` accepts a
            ``--scope user|project`` selector. ``True`` for Gemini, whose CLI
            supports it (default is ``project``); ``False`` for Codex, whose
            native commands always act on the global ``$CODEX_HOME`` config.
        native_timeout: Whether the native ``mcp add`` can set the per-server
            timeout the file edit writes. ``False`` for every current agent:
            neither ``codex mcp add`` nor ``gemini mcp add`` takes a timeout
            flag, so a delegation that ran would drop the values the entry was
            written for (issues #287, #296).
        timeout_key: Entry key holding the per-request (tool call) deadline,
            or ``None`` when the host's schema does not accept one. ``timeout``
            for Pi/Hermes/Gemini, ``tool_timeout_sec`` for Codex, ``None`` for
            opencode, whose one ``timeout`` scalar carries the connect budget
            instead (issue #320; see ``connect_timeout_key``).
        connect_timeout_key: Entry key holding the initial-connection /
            cold-start deadline, or ``None`` when the host has no separate key
            (Pi connects in the background; Gemini's single ``timeout`` covers
            tool discovery). ``connect_timeout`` for Hermes,
            ``startup_timeout_sec`` for Codex, and ``timeout`` for opencode —
            whose single scalar is the documented budget for fetching the
            server's tools, which is the cold start, not the tool call.
        timeout_unit: Unit the host expresses those keys in. ``"milliseconds"``
            for Gemini only (its CLI compares against ``MCP_DEFAULT_TIMEOUT_MSEC``);
            every other host is ``"seconds"``.
        user_env_dir: Environment variable naming a directory that overrides
            the user-scope config directory (the file name is
            ``user_parts[-1]``); ``None`` for agents without such an override.
        project_scope: Whether the agent has a distinct project-scope config
            file. ``False`` for Hermes, which reads a single config resolved by
            ``user_parts`` / ``user_env_dir``; project scope therefore resolves
            to that same file and the CLI names the substitution via
            :func:`single_scope_note`.
    """

    fmt: Literal["json", "toml", "yaml"]
    key: str
    user_parts: tuple[str, ...]
    project_parts: tuple[str, ...]
    command: Literal["array", "string"]
    adds_type_local: bool
    protocol: str | None
    env: Literal["none", "allow_list", "refs", "refs_braced"]
    delegates: bool
    native_env: bool
    native_scope: bool
    native_timeout: bool
    timeout_key: str | None
    connect_timeout_key: str | None
    timeout_unit: Literal["seconds", "milliseconds"]
    user_env_dir: str | None
    project_scope: bool


ADAPTERS: dict[AgentName, Adapter] = {
    "opencode": {
        "fmt": "json",
        "key": "mcp",
        "user_parts": (".config", "opencode", "opencode.json"),
        "project_parts": ("opencode.json",),
        "command": "array",
        "adds_type_local": True,
        # opencode's default `protocol: auto` sends a server/discover probe with
        # the 2026-07-28 envelope; the MCP SDK latches the connection to that
        # era from the first frame and then refuses the initialize fallback
        # with -32022 (issue #436). "legacy" skips the probe and uses the
        # initialize handshake sofer supports; "2026-07-28" is rejected by
        # sofer with -32602 (missing probe envelope keys).
        "protocol": "legacy",
        "env": "none",
        "delegates": False,
        "native_env": False,
        "native_scope": False,
        "native_timeout": False,
        # opencode accepts `timeout` as a single scalar in MILLISECONDS (issue
        # #320). Verified against opencode's own sources: the stable zod
        # `ConfigMCP.Local` declares `z.number().int().positive()` and the stable
        # docs document the local-server option as a Number in ms for fetching
        # tools; the next-major tree declares a `{startup, request}` class (its
        # docs a `{startup, catalog, execution}` object) AND moves servers to
        # `mcp.servers.<name>` natively. The scalar is therefore the shape
        # belonging to the layout we DO write, and no sub-key name has to be
        # guessed.
        #
        # That layout is the V1 position, and it stays (issue #334):
        # `packages/core/src/config/normalize.ts` (`normalizeMcp`) decodes every
        # non-container `mcp.<name>` value as the V1 server schema, migrates it
        # and merges it into the `mcp.servers` mapping it emits in memory,
        # without rewriting the file — so one entry written at `mcp.sofer` is
        # read by both generations. Writing `mcp.servers.sofer` here instead
        # would put the entry where the stable schema (`ConfigMCP.Local`, server
        # name directly under `mcp`) does not look.
        #
        # That scalar governs establishing the server and listing its tools — the
        # cold start #287 is about — not the per-request deadline (opencode's own
        # execution default is 12 h). It is declared as the CONNECT key, so
        # `timeout_entry_keys` emits it from the connect budget with no new
        # capability and no wrong-magnitude mapping.
        "timeout_key": None,
        "connect_timeout_key": "timeout",
        "timeout_unit": "milliseconds",
        "user_env_dir": None,
        "project_scope": True,
    },
    "codex": {
        "fmt": "toml",
        "key": "mcp_servers",
        "user_parts": (".codex", "config.toml"),
        "project_parts": (".codex", "config.toml"),
        "command": "string",
        "adds_type_local": False,
        "protocol": None,
        "env": "allow_list",
        "delegates": True,
        "native_env": False,
        "native_scope": False,
        "native_timeout": False,
        # Codex Configuration Reference: `tool_timeout_sec` (default 60) is the
        # per-tool deadline and `startup_timeout_sec` (default 10) the startup
        # one. `codex mcp add` accepts neither.
        "timeout_key": "tool_timeout_sec",
        "connect_timeout_key": "startup_timeout_sec",
        "timeout_unit": "seconds",
        # `native_scope` above is False precisely because these native commands
        # act on the global `$CODEX_HOME` config (issue #325). Declaring the
        # variable here is what makes the file edit land on the same file the
        # native CLI would write; `user_parts` stays the home-relative fallback
        # for when it is unset, because `resolve_config_path` joins only its
        # last component onto the override.
        "user_env_dir": "CODEX_HOME",
        "project_scope": True,
    },
    "gemini": {
        "fmt": "json",
        "key": "mcpServers",
        "user_parts": (".config", "gemini", "settings.json"),
        "project_parts": (".gemini", "settings.json"),
        "command": "string",
        "adds_type_local": False,
        "protocol": None,
        "env": "refs",
        "delegates": True,
        "native_env": False,
        "native_scope": True,
        "native_timeout": False,
        # gemini-cli `packages/core/src/tools/mcp-client.ts` compares
        # `serverConfig.timeout` against `MCP_DEFAULT_TIMEOUT_MSEC` (10 min), so
        # the unit is milliseconds and one key bounds tool discovery AND calls
        # (its 10 min default already covers the cold start).
        "timeout_key": "timeout",
        "connect_timeout_key": None,
        "timeout_unit": "milliseconds",
        "user_env_dir": None,
        "project_scope": True,
    },
    "pi": {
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
        # Pi `docs/mcp.md`: a server entry supports `timeout` (seconds, default
        # 60) and progress notifications reset it; enabled servers connect in
        # the background, so there is no entry-level cold-start deadline.
        "timeout_key": "timeout",
        "connect_timeout_key": None,
        "timeout_unit": "seconds",
        "user_env_dir": "PI_CODING_AGENT_DIR",
        "project_scope": True,
    },
    # Hermes reads a single user-scope ``config.yaml`` and has no distinct
    # project-scope file. ``project_parts`` stays empty so the Adapter shape is
    # uniform; ``project_scope=False`` is the capability that is read.
    "hermes": {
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
        # and `connect_timeout` (initial connection, default 60 s), both in
        # seconds. This is the host #287 measured the 16-32 s cold start on.
        "timeout_key": "timeout",
        "connect_timeout_key": "connect_timeout",
        "timeout_unit": "seconds",
        "user_env_dir": "HERMES_HOME",
        "project_scope": False,
    },
}

AGENT_NAMES: tuple[AgentName, ...] = tuple(ADAPTERS)
"""The supported agent set, derived from :data:`ADAPTERS` (single source)."""


def _adapter(agent: AgentName) -> Adapter:
    """Return the adapter descriptor for *agent*.

    Args:
        agent: Registry agent key.

    Returns:
        The :class:`Adapter` registered for *agent*.

    Raises:
        ValueError: When *agent* is not a registered agent.
    """
    try:
        return ADAPTERS[agent]
    except KeyError:
        raise ValueError(f"unknown agent: {agent}") from None


def _delegates(agent: AgentName) -> bool:
    """Return whether native ``mcp add/remove`` is attempted for *agent*.

    Registered agents read their ``delegates`` capability. Unregistered
    names keep the pre-#235 fall-through (attempt native) so this refactor
    changes no callable's contract.

    Args:
        agent: Registry agent key.

    Returns:
        ``True`` when native delegation should be attempted.
    """
    spec = ADAPTERS.get(agent)
    return spec["delegates"] if spec is not None else True


def resolve_config_path(
    agent: AgentName,
    scope: Scope,
    cwd: Path | None = None,
    user_config: str | None = None,
) -> Path:
    """Resolve the config file path for *agent* and *scope*.

    User scope resolves by explicit declaration first, then the adapter's
    environment override, then the home directory (issue #274):

    1. ``user_config`` — the path the caller stated with ``--user-config``,
       returned as-is (it names the **file**, not a directory). A blank or
       whitespace-only value counts as unset.
    2. The adapter's ``user_env_dir`` when that variable is set to a non-empty
       value — the directory it names replaces the home prefix and the file
       name is ``user_parts[-1]`` (Pi's ``$PI_CODING_AGENT_DIR/mcp.json``).
    3. ``Path.home()`` joined with ``user_parts`` — the documented default.

    Project scope resolves under *cwd* (or ``Path.cwd()`` when ``None``) and
    ignores ``user_config``: the declared file is a *user*-scope concept. When
    the adapter declares ``project_scope=False`` (Hermes) there is no separate
    project file, so project scope falls back to the **user** resolution —
    ignoring ``user_config`` exactly as project scope already does — and the
    CLI names the substitution via :func:`single_scope_note`.

    Args:
        agent: Target agent name.
        scope: ``"user"`` or ``"project"``.
        cwd: Project directory anchor for ``project`` scope; ignored
            for ``user`` scope.
        user_config: Explicit config **file** path for ``user`` scope; wins
            over the adapter's ``user_env_dir`` and ``Path.home()``.

    Returns:
        Absolute path to the agent's config file.
    """
    spec = _adapter(agent)
    # A single-scope agent (``project_scope=False``) has no project file, so
    # project scope resolves like user scope. ``user_config`` stays a user-scope
    # concept, so it is honored only for an explicit ``scope="user"`` request.
    user_scope = scope == "user" or not spec["project_scope"]
    if scope == "user" and user_config is not None and user_config.strip():
        return Path(user_config).expanduser().resolve()
    if user_scope:
        env_dir = spec["user_env_dir"]
        override = os.environ.get(env_dir) if env_dir else None
        if override:
            return Path(override).joinpath(spec["user_parts"][-1])
        return Path.home().joinpath(*spec["user_parts"])
    base = Path(cwd).resolve() if cwd is not None else Path.cwd().resolve()
    return base.joinpath(*spec["project_parts"])


def single_scope_note(agent: AgentName, scope: Scope, path: Path) -> str | None:
    """Return the single-scope substitution note for *agent*, or ``None``.

    Hermes reads a single user-scope ``config.yaml`` (``project_scope=False``),
    so a ``--scope project`` request resolves to that same file; writing a
    project-local file Hermes never reads would be a silent no-op (issue #272).
    The note names the substitution and the resolved file so the caller can see
    it, mirroring :func:`home_mismatch_warning`'s informational style.

    Args:
        agent: Target agent name.
        scope: Requested ``"user"`` or ``"project"`` scope.
        path: The path :func:`resolve_config_path` returned.

    Returns:
        A stderr-ready message when *agent* is single-scope and *scope* is
        ``project``, otherwise ``None``.
    """
    spec = ADAPTERS.get(agent)
    project_scope = spec["project_scope"] if spec is not None else True
    if scope != "project" or project_scope:
        return None
    return _SINGLE_SCOPE_NOTE.format(agent=agent, path=path)


def _account_home() -> Path | None:
    """Return the account's home directory, or ``None`` when unavailable.

    ``Path.home()`` follows ``$HOME``; the passwd database does not. Agents such
    as opencode resolve their config from the **account** home, so the two can
    disagree — which is the reported defect (issue #274).

    Returns:
        The account home on POSIX, or ``None`` on platforms without a passwd
        database (Windows) or for a uid that has no entry.
    """
    if sys.platform == "win32":  # Windows has no passwd database
        return None
    import pwd

    try:
        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    except KeyError:  # a uid with no passwd entry
        return None


def home_mismatch_warning() -> str | None:
    """Return a warning when ``$HOME`` and the account home disagree.

    Informational only (issue #274). ``Path.home()`` follows ``$HOME`` while an
    agent may read its config from the account home, so when the two differ
    sofer can write an entry into a file the agent never reads **and report
    success** — the silent no-op this warning exists to surface.

    Returns:
        A stderr-ready message naming both homes, or ``None`` when they agree or
        no account home is available.
    """
    account = _account_home()
    if account is None:
        return None
    resolved_home = Path.home().resolve()
    resolved_account = account.resolve()
    if resolved_home == resolved_account:
        return None
    return (
        f"  !  HOME ({resolved_home}) differs from the account home "
        f"({resolved_account}); an agent may read its config from the latter. "
        "Pass --user-config PATH to state the file explicitly"
    )


def _infer_fmt(path: Path) -> str:
    """Return the config format implied by *path*'s suffix.

    ``.yaml`` / ``.yml`` -> ``"yaml"``; ``.toml`` -> ``"toml"``; anything
    else (including no suffix) -> ``"json"``.
    """
    suffix = path.suffix.lower()
    if suffix in _YAML_SUFFIXES:
        return "yaml"
    if suffix == ".toml":
        return "toml"
    return "json"


def locate_entry(agent: AgentName, doc: Mapping[str, object]) -> tuple[object | None, str, bool]:
    """Locate the ``sofer`` entry in *doc* for *agent* (read-only, #432).

    Most adapters keep the entry at ``<key>.sofer``. opencode has two layouts
    in the wild: the v1 flat ``mcp.sofer`` this package writes (and v2 still
    reads by normalizing in memory), and the v2-native ``mcp.servers.sofer``.
    Both are accepted in that order.

    Args:
        agent: Registry agent key.
        doc: Parsed configuration document.

    Returns:
        ``(value, field, found)`` where *field* is the dotted path searched or
        the one that matched, and *found* distinguishes an absent entry from
        one present with a falsey value (for example ``null``).
    """
    key = _adapter(agent)["key"]
    fields = [f"{key}.sofer"]
    if agent == "opencode":
        fields.append(f"{key}.servers.sofer")
    for field in fields:
        node: object = doc
        present = True
        for part in field.split("."):
            if not isinstance(node, Mapping) or part not in node:
                present = False
                break
            node = node[part]
        if present:
            return node, field, True
    return None, fields[0], False


def read_config(path: Path) -> tuple[dict[str, object], str]:
    """Read *path* and return ``(doc, fmt)``.

    When the file does not exist, returns ``({}, fmt)`` where *fmt* is
    inferred from the suffix. On malformed or unreadable content, the
    underlying exception propagates so the caller can exit 1 without
    creating a backup or writing.

    Args:
        path: Config file path.

    Returns:
        Tuple of document dict and format string ``"json"``, ``"toml"`` or
        ``"yaml"``.
    """
    fmt = _infer_fmt(path)
    if not path.exists():
        return {}, fmt
    if fmt == "json":
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
            if not isinstance(data, dict):
                raise ValueError(f"config {path} is not a JSON object")
            return data, fmt
    if fmt == "yaml":
        try:
            return _yaml.load(path.read_text(encoding="utf-8")), fmt
        except ValueError as exc:
            raise ValueError(f"config {path} is not a YAML mapping") from exc
    # toml (parser resolved once in `sofer._toml`, #192)
    with open(path, "rb") as fh:
        data = _toml.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"config {path} is not a TOML table")
    return data, fmt


@dataclass(frozen=True)
class Timeouts:
    """Host-side deadlines written into a registration entry (issues #287, #296).

    The values are seconds, whatever unit the host's key uses; the adapter's
    ``timeout_unit`` says how :func:`timeout_entry_keys` converts them.

    Attributes:
        request_seconds: Per-request (tool call) deadline.
        connect_seconds: Initial-connection / cold-start deadline.
    """

    request_seconds: int
    connect_seconds: int


def timeout_entry_keys(agent: AgentName, timeouts: Timeouts) -> dict[str, Any]:
    """Return the host-specific timeout keys for *agent*.

    Two deadlines fail against hosts' defaults and both surface as
    ``Connection failed`` / ``request timed out`` — indistinguishable from a
    broken registration (issues #287, #296): the cold start of ``sofer-mcp``
    (heavy imports before ``initialize`` can be answered) against a host's
    connect/startup deadline, and a long tool call against its per-request one.

    The key names and the unit come from the adapter, so this stays
    single-sourced like env forwarding: ``timeout_key`` holds the per-request
    deadline, ``connect_timeout_key`` the cold-start one, and ``timeout_unit``
    converts seconds to milliseconds where the host expects them. An agent
    declaring neither key gets an empty mapping — nothing is written, and the
    caller names it on stderr instead of inventing a deadline. No registered
    agent is in that state today (opencode was, until issue #320); the branch
    keeps its force for any future host whose schema accepts no timeout key
    (MCP-REG-05).

    Args:
        agent: Target agent.
        timeouts: Deadline values in seconds.

    Returns:
        ``{key: value}`` in adapter-declared order; ``{}`` when the host's
        entry schema accepts no timeout key.
    """
    spec = _adapter(agent)
    scale = 1000 if spec["timeout_unit"] == "milliseconds" else 1
    keys: dict[str, Any] = {}
    request_key = spec["timeout_key"]
    connect_key = spec["connect_timeout_key"]
    if request_key is not None:
        keys[request_key] = timeouts.request_seconds * scale
    if connect_key is not None:
        keys[connect_key] = timeouts.connect_seconds * scale
    return keys


def build_entry(
    agent: AgentName,
    cwd: Path | None,
    env: dict[str, str],
    timeouts: Timeouts | None = None,
) -> dict[str, Any]:
    """Build the desired ``sofer`` entry for *agent*.

    When *cwd* is ``None`` the entry omits the ``cwd`` field so the host
    launches the server in its session working directory (issue #432). A
    non-``None`` *cwd* is written as the resolved absolute path for callers that
    explicitly want a fixed location.

    Env forwarding rules:
    - codex: ``env_vars`` is the allow-list of known keys present in *env*
    - gemini: ``env`` is a mapping of known key -> ``$KEY`` reference (Gemini
      CLI expands host environment variables at runtime, so the secret values
      are never persisted to settings.json)
    - pi: ``env`` is a mapping of known key -> ``${KEY}`` reference — Pi's
      ``pi-mcp-adapter`` only interpolates the braced form, so the bare
      ``$KEY`` used by Gemini would be persisted literally
    - hermes: ``env`` is a mapping of known key -> ``${KEY}`` reference,
      the same braced form as Pi (Hermes interpolates it, the bare ``$KEY``
      would be persisted literally)
    - opencode: no env forwarding (returns minimal entry); the entry stays
      env-less and the selection-time warning when env would be dropped is
      the CLI's responsibility
    With no fixed cwd the entry omits ``cwd`` so the host launches the server
    in its session working directory (dynamic; issue #432). An adapter that
    declares a fixed ``protocol`` writes it into the entry (opencode writes
    ``protocol="legacy"`` so it skips the 2026-07-28 ``server/discover``
    probe; issue #436).

    Args:
        agent: Target agent.
        cwd: Explicit fixed working directory for the server, or ``None`` to
            omit it and let the host use the session cwd.
        env: Mapping of env keys to values (typically filtered
            ``os.environ``).
        timeouts: Host deadlines to write, or ``None`` to write none (the
            entry then matches the pre-change shape exactly, which is what
            ``--no-timeout`` and :func:`delegate_add` share).

    Returns:
        Entry dict ready to merge into the agent's config.
    """
    spec = _adapter(agent)
    entry: dict[str, Any] = {}
    if spec["adds_type_local"]:
        entry["type"] = "local"
    entry["command"] = ["sofer-mcp"] if spec["command"] == "array" else "sofer-mcp"
    if spec["protocol"] is not None:
        entry["protocol"] = spec["protocol"]
    if cwd is not None:
        entry["cwd"] = str(cwd.resolve())
    if timeouts is not None:
        entry.update(timeout_entry_keys(agent, timeouts))
    if spec["env"] == "allow_list":
        entry["env_vars"] = _present_env_keys(env)
    elif spec["env"] == "refs":
        entry["env"] = {k: f"${k}" for k in _present_env_keys(env)}
    elif spec["env"] == "refs_braced":
        entry["env"] = {k: f"${{{k}}}" for k in _present_env_keys(env)}
    return entry


def _normalize_command(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [str(x) for x in value]
    return []


def _timeout_keys_equal(agent: AgentName, a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Return True when *a* and *b* carry the same host timeout keys.

    The timeout keys sit beside the entry fields the env-specific comparison in
    :func:`_entries_equal` already covers, so they are compared generically here
    from the adapter's declared key names — one source of truth, no per-agent
    branch (issues #287, #296). Without this comparison a changed ``--timeout``
    alone would look like a no-op and the idempotency guard would refuse to
    rewrite the entry, leaving the host with the old deadline.

    Args:
        agent: Target agent.
        a: Existing entry.
        b: Desired entry.

    Returns:
        ``True`` when every key the adapter declares is equal in both (a key
        absent from both counts as equal); ``True`` for an unregistered agent,
        whose entries are compared structurally elsewhere.
    """
    spec = ADAPTERS.get(agent)
    if spec is None:
        return True
    return all(
        a.get(key) == b.get(key)
        for key in (spec["timeout_key"], spec["connect_timeout_key"])
        if key is not None
    )


def _entries_equal(agent: AgentName, a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Return True when *a* and *b* are the same entry for *agent*.

    The comparison follows the adapter's ``env`` capability, so it stays
    single-sourced: the ``allow_list`` agents (codex) normalize command
    string/array variations and compare sorted ``env_vars``; the ``refs`` /
    ``refs_braced`` agents (gemini, pi) compare raw command, ``cwd`` and the
    ``env`` mapping; the ``none`` agents (opencode) compare full structural
    equality. The adapter-declared timeout keys are compared alongside those
    fields (see :func:`_timeout_keys_equal`). Unregistered names also fall back
    to full equality.
    """
    spec = ADAPTERS.get(agent)
    env_kind = spec["env"] if spec is not None else None
    if env_kind == "allow_list":
        if _normalize_command(a.get("command")) != _normalize_command(b.get("command")):
            return False
        if a.get("cwd") != b.get("cwd"):
            return False
        if sorted(a.get("env_vars", [])) != sorted(b.get("env_vars", [])):
            return False
        return _timeout_keys_equal(agent, a, b)
    if env_kind in ("refs", "refs_braced"):
        if a.get("command") != b.get("command"):
            return False
        if a.get("cwd") != b.get("cwd"):
            return False
        return a.get("env") == b.get("env") and _timeout_keys_equal(agent, a, b)
    # opencode (env "none") and unregistered names: full structural equality.
    return a == b


def merge(
    agent: AgentName, existing: dict[str, Any], desired: dict[str, Any]
) -> tuple[dict[str, Any], bool]:
    """Merge *desired* entry into *existing* preserving other servers.

    Idempotent: when the existing entry already equals *desired* (with
    Codex command normalization), returns ``(existing, False)`` and the
    caller MUST NOT write or backup.

    Args:
        agent: Target agent.
        existing: Parsed config document (may be empty).
        desired: Entry dict from :func:`build_entry`.

    Returns:
        ``(new_doc, changed)`` where *changed* indicates a write is
        needed.
    """
    # Work on a shallow copy; nested dicts are copied where mutated
    new_doc = dict(existing)
    key = _adapter(agent)["key"]
    current_table = new_doc.get(key)
    servers = dict(current_table) if isinstance(current_table, dict) else {}
    current = servers.get("sofer")
    if isinstance(current, dict) and _entries_equal(agent, current, desired):
        return new_doc, False
    servers["sofer"] = desired
    new_doc[key] = servers
    return new_doc, True


def remove_entry(agent: AgentName, existing: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Remove ``sofer`` entry idempotently.

    Args:
        agent: Target agent.
        existing: Parsed config document.

    Returns:
        ``(new_doc, changed)``.
    """
    new_doc = dict(existing)
    key = _adapter(agent)["key"]
    servers = new_doc.get(key)
    if not isinstance(servers, dict) or "sofer" not in servers:
        return new_doc, False
    new_servers = dict(servers)
    new_servers.pop("sofer", None)
    if new_servers:
        new_doc[key] = new_servers
    else:
        new_doc.pop(key, None)
    return new_doc, True


def backup(path: Path) -> Path | None:
    """Create a single ``.bak`` backup before the first mutation.

    Overwrites any existing ``.bak`` (single backup per spec).

    Args:
        path: Config file to backup.

    Returns:
        Backup path, or ``None`` when *path* did not exist.
    """
    if not path.exists():
        return None
    bak = Path(str(path) + ".bak")
    # copy2 preserves metadata
    shutil.copy2(path, bak)
    return bak


def _yaml_config_key(pre_write: str, doc: dict[str, Any]) -> str | None:
    """Return the top-level YAML table that holds the ``sofer`` entry.

    The YAML writer must name the ``key`` table explicitly, but
    :func:`atomic_write` receives only the merged document. The table is
    recovered by looking for the servers mapping that contains the ``sofer``
    entry, first in the pre-write text (a removal that drops an emptied table
    leaves no entry in *doc*) and then in *doc* (a first-time add). ``None``
    when neither document names one.
    """
    for source in (_yaml.load(pre_write), doc):
        for key, value in source.items():
            if isinstance(value, dict) and _SOFER_ENTRY_NAME in value:
                return key
    return None


def atomic_write(path: Path, doc: dict[str, Any], fmt: str) -> None:
    """Atomically write *doc* to *path* through the shared staging primitive.

    Format-specific serialization stays here, and so does each format's
    pre-existing newline policy: the ``json`` and ``toml`` branches serialize
    *doc* wholesale (the ``json`` branch keeps the platform text-mode
    translation it has always had, the ``toml`` branch writes exactly the bytes
    ``tomli_w`` produces). The ``yaml`` branch instead splices *doc* into the
    **pre-write** text read back from *path* -- preserving the document's
    comments, key order, indentation and line-ending convention (LF or CRLF)
    outside the edited entry -- and therefore MUST be called while the file
    still holds the pre-write content, written with ``newline=""`` so that
    convention survives byte-for-byte. The caller reaches it after the single
    ``.bak`` backup, and nothing mutates the file in between; when *path* does
    not exist the merged document is rendered fresh.

    Args:
        path: Destination file.
        doc: Document to serialize.
        fmt: ``"json"``, ``"toml"`` or ``"yaml"``.

    Raises:
        RuntimeError: The ``toml`` branch runs without ``tomli-w`` installed.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    if fmt == "json":
        # Whole-document rewrite: text-mode newline translation is pre-existing,
        # declared JSON behavior and stays out of the YAML preservation scope.
        content = json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
        _atomic.atomic_write_text(path, content, encoding="utf-8", newline=None)
    elif fmt == "yaml":
        # newline="" disables universal-newline translation on both ends so the
        # pre-write LF/CRLF convention survives byte-for-byte. `open` is used
        # rather than `Path.read_text` because the latter only grew a `newline`
        # parameter in Python 3.13 and this package targets 3.11+.
        if path.exists():
            with open(path, encoding="utf-8", newline="") as fh:
                pre_write = fh.read()
        else:
            pre_write = _yaml.dump(doc)
        key = _yaml_config_key(pre_write, doc)
        if key is None:
            content = _yaml.dump(doc)
        else:
            content = _yaml.splice_entry(pre_write, key, _SOFER_ENTRY_NAME, doc)
        _atomic.atomic_write_text(path, content, encoding="utf-8")
    else:
        try:
            import tomli_w as _tomli_w
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError("tomli-w required for TOML writing") from exc
        _atomic.atomic_write_text(path, _tomli_w.dumps(doc), encoding="utf-8")


def native_delegation_decline_reasons(
    agent: AgentName,
    env_keys: list[str],
    scope: Scope,
    timeouts: Timeouts | None = None,
) -> list[str]:
    """Return why native delegation must decline, or ``[]`` when it may proceed.

    The single fidelity gate shared by ``add`` and ``remove`` (#167, #232):
    native delegation is faithful only when it can express the same
    registration the file-edit path would write. It reads the adapter's
    ``native_env`` / ``native_scope`` / ``native_timeout`` capabilities — one
    source of truth, no per-agent branch here.

    Args:
        agent: Target agent.
        env_keys: Env NAMES that must be forwarded (empty for ``remove``).
            Keys only, never values.
        scope: Requested ``"user"`` or ``"project"`` scope.
        timeouts: Deadlines the file edit would write, or ``None`` when none
            will be written (``remove``, or ``--no-timeout``). A non-``None``
            value declines for a host whose native CLI takes no timeout flag,
            because delegating would drop the values the entry exists for.

    Returns:
        Reasons the native path is unfaithful, in fixed order: ``"env
        forwarding"`` when *env_keys* is non-empty and the native CLI cannot
        forward NAME references; ``"project scope"`` when *scope* is
        ``"project"`` and the native CLI has no scope selector; ``"timeout"``
        when *timeouts* is not ``None`` and the native CLI cannot set them.
        ``[]`` (never ``None``) when delegation may proceed.
    """
    spec = ADAPTERS.get(agent)
    native_env = spec["native_env"] if spec is not None else False
    native_scope = spec["native_scope"] if spec is not None else False
    native_timeout = spec["native_timeout"] if spec is not None else False
    reasons: list[str] = []
    if env_keys and not native_env:
        reasons.append("env forwarding")
    if scope == "project" and not native_scope:
        reasons.append("project scope")
    if timeouts is not None and not native_timeout:
        reasons.append("timeout")
    return reasons


def probe_native(agent: AgentName, timeout: float = 3.0) -> bool:
    """Probe whether native ``agent mcp add`` delegation is available.

    opencode and pi always return ``False`` (file-edit only). For
    codex/gemini, checks ``shutil.which`` and runs ``<agent> mcp --help``
    with a timeout. Whether an agent delegates comes from :data:`ADAPTERS`.

    Args:
        agent: Agent to probe.
        timeout: Subprocess timeout in seconds.

    Returns:
        ``True`` when delegation should be attempted.
    """
    if not _delegates(agent):
        return False
    exe = shutil.which(agent)
    if not exe:
        return False
    try:
        result = subprocess.run(
            [exe, "mcp", "--help"],
            timeout=timeout,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return result.returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False
    except Exception:
        return False


def delegate_add(
    agent: AgentName,
    cwd: Path | None,
    env_keys: list[str],
    scope: Scope = "user",
    timeouts: Timeouts | None = None,
) -> bool:
    """Attempt native ``add`` delegation for *agent*.

    Only agents whose adapter declares ``delegates=True`` are delegated; the
    rest (opencode, pi, hermes) return ``False``. The call is fidelity-gated
    (#167, #232): when :func:`native_delegation_decline_reasons` is non-empty
    the function returns ``False`` without spawning, so the caller edits the
    file (which forwards env NAMES, honours the requested scope and writes the
    timeouts). When the adapter declares ``native_scope`` the argv carries
    ``--scope <scope>``. A non-zero exit falls back to the caller's file edit
    (no shape retry).

    Args:
        agent: Target agent.
        cwd: Explicit fixed cwd for the server, or ``None`` to omit ``--cwd``
            so the host uses its session working directory.
        env_keys: Env NAMES required by the registration. Non-empty declines
            for agents whose native CLI cannot forward NAME references.
        scope: Requested ``"user"`` or ``"project"`` scope; forwarded as
            ``--scope`` only when the adapter declares ``native_scope``.
        timeouts: Deadlines the file edit would write, or ``None`` when none
            will be written. Non-``None`` declines for codex and gemini, whose
            native ``mcp add`` accepts no timeout flag (issues #287, #296).

    Returns:
        ``True`` on success, ``False`` when delegation is unfaithful, the
        binary is absent, or the native command fails (caller should fall
        back to file-edit).
    """
    if not _delegates(agent):
        return False
    if native_delegation_decline_reasons(agent, env_keys, scope, timeouts):
        return False
    exe = shutil.which(agent)
    if not exe:
        return False
    spec = ADAPTERS.get(agent)
    cmd = [exe, "mcp", "add"]
    if spec is not None and spec["native_scope"]:
        cmd += ["--scope", scope]
    cmd += ["sofer", "--command", "sofer-mcp"]
    if cwd is not None:
        cmd += ["--cwd", str(cwd)]
    try:
        result = subprocess.run(cmd, timeout=3.0, capture_output=True)
    except (subprocess.TimeoutExpired, OSError):
        return False
    return result.returncode == 0


def delegate_remove(agent: AgentName, scope: Scope = "user") -> bool:
    """Attempt native ``remove`` delegation for *agent*.

    Only agents whose adapter declares ``delegates=True`` are delegated; the
    rest (opencode, pi) return ``False``. The call is fidelity-gated (#232):
    when the native CLI has no scope selector, a ``project`` request returns
    ``False`` without spawning so the caller removes via file edit (which
    targets the requested scope). When the adapter declares ``native_scope``
    the argv carries ``--scope <scope>``.

    Args:
        agent: Target agent.
        scope: Requested ``"user"`` or ``"project"`` scope; forwarded as
            ``--scope`` only when the adapter declares ``native_scope``.

    Returns:
        ``True`` on success, ``False`` when delegation is unfaithful, the
        binary is absent, or the native command fails.
    """
    if not _delegates(agent):
        return False
    if native_delegation_decline_reasons(agent, [], scope):
        return False
    exe = shutil.which(agent)
    if not exe:
        return False
    spec = ADAPTERS.get(agent)
    cmd = [exe, "mcp", "remove"]
    if spec is not None and spec["native_scope"]:
        cmd += ["--scope", scope]
    cmd += ["sofer"]
    try:
        result = subprocess.run(cmd, timeout=3.0, capture_output=True)
        return result.returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False
    except Exception:
        return False


def collect_env() -> dict[str, str]:
    """Collect ``HF_TOKEN`` and ``SOFER_MCP_APPROVAL_PHRASE`` from the environment.

    Returns:
        Dict with present keys only and non-empty values.
    """
    out: dict[str, str] = {}
    for k in _ENV_KEYS:
        v = os.environ.get(k)
        if v:
            out[k] = v
    return out


def _present_env_keys(env: Mapping[str, str]) -> list[str]:
    """Known env keys from ``_ENV_KEYS`` present (non-empty) in *env*.

    Single source for which of ``HF_TOKEN`` / ``SOFER_MCP_APPROVAL_PHRASE``
    are set in the environment. NAMES only — values are never returned.

    Args:
        env: Environment mapping to query (typically ``collect_env()``
            output or ``os.environ``). Keys only, never values.

    Returns:
        Allow-list of known keys present with non-empty values, in
        ``_ENV_KEYS`` order. Values are never returned.
    """
    return [k for k in _ENV_KEYS if env.get(k)]


def dropped_env_keys(agent: AgentName, env: Mapping[str, str]) -> list[str]:
    """Known env NAMES that would be dropped for *agent*.

    Agents whose adapter declares ``env="none"`` cannot carry env, so every
    present known key is dropped; agents that forward names (``env_vars``
    allow-list / ``env`` ``$KEY`` refs) drop nothing. Reads *env* keys only;
    returns NAMES never values. Returns ``[]`` (not ``None``) when nothing
    is dropped.

    Args:
        agent: Target agent name.
        env: Environment mapping to query. Keys only, never values.

    Returns:
        Names of known env keys that would be dropped for *agent*, in
        ``_ENV_KEYS`` order; ``[]`` (never ``None``) when nothing is dropped.
    """
    spec = ADAPTERS.get(agent)
    if spec is not None and spec["env"] == "none":
        return _present_env_keys(env)
    return []


def dropped_timeout_note(agent: AgentName, timeouts: Timeouts | None) -> str | None:
    """Return the stderr note for an agent whose entry accepts no timeout key.

    Informational, and the same contract as the env-drop warning: it never
    changes the exit code. The guard is "declares NEITHER key", which is what
    MCP-REG-05 actually says — checking only ``timeout_key`` would print "carries
    no timeout key" beside the key opencode now receives (issue #320).

    No registered agent declares neither key today (opencode was the example
    until #320 gave it the scalar its schema accepts); the note keeps its force
    for any future host whose entry schema accepts no timeout at all.

    Args:
        agent: Target agent.
        timeouts: The deadlines the file edit would write, or ``None`` when
            none were requested.

    Returns:
        A ready-to-print stderr line, or ``None`` when the agent needs no note.
    """
    if timeouts is None:
        return None
    spec = ADAPTERS.get(agent)
    if spec is None or spec["timeout_key"] is not None or spec["connect_timeout_key"] is not None:
        return None
    return (
        f"  !  {agent} registration carries no timeout key: its schema accepts none, "
        "so no deadline could be written. Configure one manually if the host "
        "offers it — see README."
    )


def validate_cwd(cwd: Path) -> bool:
    """Validate that *cwd* is usable as the server's working directory.

    The rule is **existence**, not containment (issue #274). The previous rule
    refused any cwd outside ``Path.home()`` or the process cwd; it was removed
    because, measured: it was undeclared in any spec; it was scope-blind (its
    ``user`` and ``project`` branches were the *same expression*, so the
    parameter lied); it was effectively untested (the only "rejection" test
    monkeypatched this function away); it protected no privilege boundary (the
    caller of ``sofer mcp add`` is the human, who can edit the agent config
    directly, and since #273 the server root is explicitly settable); it
    rejected legitimate trees (a dataset tree outside ``$HOME``, which is the
    reported container case); and it still *accepted* a nonexistent path under
    either root, so it failed to catch the mistake that actually matters.

    Args:
        cwd: Candidate cwd (already resolved or not).

    Returns:
        ``True`` when *cwd* is an existing directory, ``False`` otherwise.
    """
    try:
        return cwd.resolve().is_dir()
    except Exception:
        return False


def outside_root_warning(cwd: Path) -> str | None:
    """Return a warning when *cwd* lies outside the conventional roots.

    Informational only (issue #274): an explicit ``--cwd`` is the caller's own
    declaration, so an unusual tree is accepted and **named** rather than
    refused. That keeps the odd case visible without blocking a legitimate
    layout.

    Args:
        cwd: Candidate cwd (already resolved or not).

    Returns:
        A stderr-ready message naming the cwd and the roots it is outside of,
        or ``None`` when it is inside ``Path.home()`` or the process cwd.
    """
    try:
        resolved = cwd.resolve()
    except Exception:
        return None
    outside: list[str] = []
    for label, root in (("home", Path.home()), ("the process cwd", Path.cwd())):
        resolved_root = root.resolve()
        if resolved.is_relative_to(resolved_root):
            return None
        outside.append(f"{label} ({resolved_root})")
    return (
        f"  !  --cwd {resolved} is outside {' and '.join(outside)}; the server "
        "is rooted there, so paths outside it are refused"
    )

"""Central TOML-parser selection (issues #192, #344).

Single home for the ``tomli``/``tomllib`` fallback previously duplicated in
five modules (``cli.py``, ``config.py``, ``mcp_registration.py``,
``mcp_server.py``, ``model.py``). On Python 3.11+ the parser is stdlib
``tomllib``; below that it is the conditional ``tomli`` backport
(``pyproject.toml`` declares ``tomli>=2.0; python_version < '3.11'``).

Both arms stay reachable from tests on any interpreter -- the ``except``
branch is exercised by blocking ``tomllib`` via ``sys.modules`` -- so this
module measures 100% line+branch coverage wherever the suite runs, and the
two imports never share one name (no ``no-redef``).

Atomic file replacement does not live here: :mod:`sofer._atomic` owns the
staging and replace policy for every writer in the package (issue #371), so
the surgical TOML editors share it with scan and MCP registration.
"""

from __future__ import annotations

from typing import Any, BinaryIO


def _parser() -> Any:
    """Return the TOML parser module for this interpreter."""
    try:
        import tomllib as _stdlib_parser

        return _stdlib_parser
    except ImportError:  # Python < 3.11: the backport is a hard dependency there.
        import tomli as _backport_parser

        return _backport_parser


def load(fp: BinaryIO) -> dict[str, Any]:
    """Parse TOML from an open binary file object.

    Mirrors :func:`tomllib.load`; decode errors propagate to the caller.
    """
    data: dict[str, Any] = _parser().load(fp)
    return data


def loads(text: str) -> dict[str, Any]:
    """Parse TOML from a string.

    Mirrors :func:`tomllib.loads`. Added for the ``[meta]`` editor (issue #323),
    which re-parses document prefixes to decide where a table, an assignment and
    a value end — the same selection applies there as everywhere else, so the
    editor does not import ``tomllib`` directly and break on Python versions
    before 3.11, where only the ``tomli`` backport exists.

    Decode errors propagate to the caller. Both parsers raise a ``ValueError``
    subclass (``tomllib.TOMLDecodeError`` / ``tomli.TOMLDecodeError``), so a
    caller that only needs "this text is not TOML" can catch ``ValueError``.
    """
    data: dict[str, Any] = _parser().loads(text)
    return data

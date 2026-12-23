# CLI Specification

## Purpose

The `sofer` command-line surface: which commands are top-level, how `prepare`
and `publish` replace `upload`, and the accuracy of `--help` text. This domain
documents the CLI contract only — command behavior lives in the prepare,
publish, and other domain specs.

## Requirements

### Requirement: upload removed; prepare and publish are top-level (CLI-R01)

The `upload` subcommand SHALL be removed from the CLI. `prepare` and `publish`
SHALL be registered as top-level subcommands, each accepting the TOML config
path as their positional argument.

#### Scenario: upload is unrecognized

- GIVEN `sofer upload dataset.toml`
- WHEN the command executes
- THEN argparse SHALL reject it as an unrecognized command
- AND the exit code SHALL be 2

#### Scenario: prepare and publish appear in help

- GIVEN `sofer --help`
- WHEN the help is rendered
- THEN `upload` SHALL NOT appear
- AND `prepare` SHALL appear as a subcommand
- AND `publish` SHALL appear as a subcommand

#### Scenario: prepare dispatches correctly

- GIVEN `sofer prepare dataset.toml --force`
- WHEN the command executes
- THEN the prepare handler SHALL run with `force = True`

#### Scenario: publish dispatches correctly

- GIVEN `sofer publish dataset.toml --target local`
- WHEN the command executes
- THEN the publish handler SHALL run with `target = "local"`

---

### Requirement: Help text accurate for new commands (CLI-R02)

The parser's `help=` and `description=` strings for `prepare` and `publish`
SHALL document their exact flags: `prepare` — `--output`, `--all-files`,
`--no-checks`, `--force`, `--verify`; `publish` — `--target hf|local`,
`--output`, `--force`, `--keep-csv`, `--dry-run`. The parser description and
the `init` template SHALL NOT reference `upload`, and the README SHALL be
updated in the same change. Parser description and `init` template SHALL NOT reference stale `data/` hint; `init` template SHALL state `# Source files → raw/ (scan copies to cache/)` and description SHALL mention `raw/→cache/→build/`.

#### Scenario: prepare help lists all flags

- GIVEN `sofer prepare --help`
- WHEN the help is rendered
- THEN `--output`, `--all-files`, `--no-checks`, `--force`, and `--verify` SHALL be listed

#### Scenario: publish help lists all flags

- GIVEN `sofer publish --help`
- WHEN the help is rendered
- THEN `--target`, `--output`, `--force`, `--keep-csv`, and `--dry-run` SHALL be listed

#### Scenario: No stale upload

- GIVEN the parser description and the `init` template
- WHEN the CLI is built
- THEN neither SHALL mention `upload`
- AND the README SHALL document `prepare` and `publish` instead

#### Scenario: No stale upload and raw/ layout
- GIVEN parser + template
- WHEN built
- THEN neither mentions `upload`, README documents `prepare`/`publish` and `raw/` layout, and `init` template contains `raw/` guidance with no stale `data/` hint

---

### Requirement: profile and render are top-level subcommands (CLI-R03)

The system SHALL register `profile` and `render` as top-level subcommands, alongside `validate`, `prepare`, `publish`, `codebook`, `init`, and `scan`. Each SHALL accept `--output`, `--force`, `--all-files`, and `--config`. Positional is `dataset`/`package` for single-file; when `--all-files` is set the positional MUST be a TOML path containing `[[file]]` and the handler MUST iterate entries (PRF-05/RND-04); without `[[file]]` it MUST fail fast. Single-file without `--force` MUST guard existing dest (PRF-06/RND-05).

(Previously: only `dataset`/`package` + `--output`; no batch, no --force, no TOML contract.)

#### Scenario: profile and render appear in help

- GIVEN `sofer --help`
- WHEN the help is rendered
- THEN `profile` SHALL appear as a subcommand
- AND `render` SHALL appear as a subcommand

#### Scenario: profile dispatches correctly

- GIVEN `sofer profile dataset.csv`
- WHEN the command executes
- THEN the profile handler SHALL run with `dataset.csv` as its argument

#### Scenario: render dispatches correctly

- GIVEN `sofer render ./build/`
- WHEN the command executes
- THEN the render handler SHALL run with `./build/` as its argument

#### Scenario: profile --all-files dispatches batch

- GIVEN `sofer profile dataset.toml --all-files`
- WHEN the command executes
- THEN handler SHALL iterate `[[file]]` and write per-entry outputs

#### Scenario: render --all-files dispatches batch

- GIVEN `sofer render dataset.toml --all-files`
- WHEN the command executes
- THEN handler SHALL iterate `[[file]]` and write per-entry READMEs

#### Scenario: TOML without [[file]] errors

- GIVEN TOML with no `[[file]]`
- WHEN `--all-files` executes
- THEN exit code SHALL be non-zero mentioning `[[file]]`

#### Scenario: profile --all-files with unreadable inputs exits non-zero

- GIVEN `sofer profile dataset.toml --all-files` where every eligible input fails to read
- WHEN the command executes
- THEN exit code SHALL be 1 and stderr SHALL name the failing inputs and the count
- AND a batch with nothing eligible SHALL still exit 0 (issue #396)

### Requirement: Help text accurate for profile and render (CLI-R04)

The parser's `help=` and `description=` strings for `profile` and `render` SHALL accurately document each command, its flags `--output`, `--all-files`, `--force`, `--config`, the TOML `[[file]]` contract for `--all-files`, and the `use --force to overwrite` guard. The README SHALL be updated in the same change.

(Previously: only described profiling into metadata.yaml / rendering README.md.)

#### Scenario: profile help accurate

- GIVEN `sofer profile --help`
- WHEN the help is rendered
- THEN the help SHALL describe profiling a dataset into `metadata.yaml`
- AND SHALL list `--output`, `--all-files`, `--force`, `--config`

#### Scenario: render help accurate

- GIVEN `sofer render --help`
- WHEN the help is rendered
- THEN the help SHALL describe rendering `README.md` from `metadata.yaml`
- AND SHALL list `--output`, `--all-files`, `--force`, `--config`

---

### Requirement: --version reports the installed release version (CLI-R05)

> Added by change `installable-cli-pypi` (archived 2026-08-26).

`sofer --version` SHALL print `sofer v<version>` where `<version>` is resolved
at runtime from installed distribution metadata — never from a static constant.
The output SHALL be non-empty and PEP 440-valid, and SHALL work from an
installed console script without `uv run`.

#### Scenario: Released install reports the tag version

- GIVEN a non-editable install of a wheel built at tag `v0.3.0`
- WHEN `sofer --version` runs
- THEN stdout SHALL be `sofer v0.3.0` and the exit code SHALL be 0

#### Scenario: Dev install reports a derived version

- GIVEN a dev/editable install with no release tag at HEAD
- WHEN `sofer --version` runs
- THEN the printed version SHALL be non-empty and PEP 440-valid
- AND it SHALL NOT equal any hardcoded literal

#### Scenario: Standalone console script works

- GIVEN an installed (non-editable) console script
- WHEN `sofer --version` runs as a subprocess outside the repository
- THEN the exit code SHALL be 0 and stdout SHALL be non-empty

---

### Requirement: Document stamping uses the shared version resolver (CLI-R06)

> Added by change `installable-cli-pypi` (archived 2026-08-26).

The version stamped into generated documents (`generated.version` in
`metadata.yaml`) SHALL be produced by the SAME shared runtime resolver that
backs `--version`. The static `__version__` constant SHALL be removed; in
dev/editable contexts where installed metadata is unavailable, the resolver
SHALL fall back to a non-empty derived value.

#### Scenario: Stamped version equals the CLI version

- GIVEN a `profile` run in any install context
- WHEN the generated `metadata.yaml` is inspected
- THEN `generated.version` SHALL equal the value printed by `sofer --version`
- AND it SHALL be non-empty

#### Scenario: No static version constant remains

- GIVEN the package source
- WHEN searched for version definitions
- THEN no hardcoded `__version__` string literal SHALL exist
- AND installed-metadata lookup (with dev fallback) SHALL be the version source

---

### Requirement: init creates raw/ and --move-existing (CLI-R07)

> Modified by `fix-sofer-init-cwd-windows-todo` (archived 2026-08-31). Modified by `fix-dataset-identity-context` (archived 2026-09-04).

`sofer init <name> --user <user>` SHALL require an explicit `--user` (missing → argparse usage error, exit 2, no write). Identity SHALL be validated pre-write via the shared contract (INIT-05): missing/blank/placeholder (`YOUR_USER` or any `_PLACEHOLDERS` value)/unsafe/injection-shaped name or user SHALL be rejected with exit 1 BEFORE any write — no `<name>.toml`, no `raw/`; the generated TOML SHALL NEVER contain `YOUR_USER`. The success line SHALL print the canonical ABSOLUTE `config_path`. `init` MUST create `raw/` (`RAW_DIR`) via `mkdir -p` idempotently alongside `<name>.toml`. `--dry-run` SHALL perform NO writes in EITHER branch (plain init and `--move-existing` alike): no `<name>.toml`, no `raw/`, no moves — it SHALL print `DRY RUN  Would create <name>.toml` / `DRY RUN  Would scaffold <RAW_DIR>` (plus move preview lines under `--move-existing`) and exit 0, matching the MCP `sofer_init(dry_run=True)` no-mutation semantics. Template SHALL state `# Source files → raw/ (scan copies to cache/)` and `[[file]] local` MUST be Windows-safe `raw/example.csv` (no `:`, `ntpath.splitdrive` → `""`, valid NTFS). `--move-existing` SHALL move depth-1 supported files (`SUPPORTED_FORMATS`, direct children of cwd, excluding `cache`/`build`/`raw`/EXCLUSIONS) into `raw/` with: `check_flatten_collisions` before any move; collision with existing `raw/` content → fail naming sources; `--force` or non-interactive skip prompt, else prompt `[y/N]` and abort on `N`. Without flag, loose files stay.

(Previously: `--user` optional defaulting to the `YOUR_USER` placeholder; no identity validation; a relative filename was printed.)

#### Scenario: init creates raw/

- GIVEN no `raw/`
- WHEN `sofer init my-ds --user myuser`
- THEN `raw/` exists and `my-ds.toml` contains `raw/` comment

#### Scenario: Idempotent

- GIVEN `raw/` exists with files
- WHEN `sofer init other --user myuser`
- THEN succeeds, `raw/` unchanged

#### Scenario: Depth-1 only supported

- GIVEN `a.csv`, `subdir/b.csv`, `notes.txt`, `cache/c.csv`
- WHEN `sofer init my-ds --user myuser --move-existing --force`
- THEN only `a.csv` → `raw/a.csv`

#### Scenario: Collision guard

- GIVEN `raw/a.csv` exists and loose `a.csv` exists
- WHEN `--move-existing --force`
- THEN fail naming both, no move

#### Scenario: Dry-run preview

- GIVEN loose `a.csv`, `b.xlsx`
- WHEN `--move-existing --dry-run`
- THEN lists `a.csv → raw/a.csv`, no move, no TOML written, `raw/` not created if absent, exit 0

#### Scenario: Dry-run plain init no mutation

- GIVEN `sofer init my-ds --user myuser --dry-run` (no `--move-existing`)
- THEN exit 0 with `DRY RUN  Would create my-ds.toml` and `DRY RUN  Would scaffold raw` preview lines, and neither `my-ds.toml` nor `raw/` SHALL be created

#### Scenario: Non-interactive guard

- GIVEN loose `a.csv`, `not isatty`, no `--force`
- WHEN `--move-existing`
- THEN skip move, `raw/` still created, message hints `--force`

#### Scenario: Prompt N aborts

- GIVEN loose `a.csv`, tty
- WHEN `--move-existing` user `N`
- THEN no move, exit 0

#### Scenario: Template mentions raw/

- GIVEN `sofer init my-ds --user myuser` done
- WHEN `my-ds.toml` inspected
- THEN contains `raw/` guidance, no stale `data/` hint

#### Scenario: Windows-safe placeholder

- GIVEN `sofer init my-ds --user myuser`
- WHEN `my-ds.toml` inspected
- THEN `local="raw/example.csv"`, no `":"`

#### Scenario: ntpath drive

- GIVEN `raw/example.csv`
- WHEN `ntpath.splitdrive` win32
- THEN `("", "raw/example.csv")`

#### Scenario: scan xlsx after init

- GIVEN `my-ds.toml` + `DATA_GOT_ALL.xlsx`
- WHEN `sofer scan` then `validate`
- THEN `cache/DATA_GOT_ALL.xlsx` registered, validate pass

#### Scenario: --user required

- GIVEN `sofer init my-ds` with no `--user`
- WHEN the command executes
- THEN argparse SHALL exit 2 naming the missing `--user` and NO file SHALL be written

#### Scenario: Placeholder user rejected pre-write

- GIVEN `sofer init my-ds --user YOUR_USER`
- WHEN the command executes
- THEN exit 1 SHALL name the placeholder and neither `my-ds.toml` nor `raw/` SHALL be created

#### Scenario: Unsafe identity rejected pre-write

- GIVEN `sofer init "a/../b" --user myuser` (or a name/user with quotes, newline, drive, or separator)
- WHEN the command executes
- THEN exit 1 SHALL name the invalid component and NO file SHALL be written

#### Scenario: canonical config_path printed

- GIVEN `sofer init my-ds --user myuser` run from `<abs>/proj`
- WHEN the command succeeds
- THEN stdout SHALL print the absolute `config_path` `<abs>/proj/my-ds.toml`

### Requirement: Help for init --move-existing (CLI-R08)

`sofer init --help` SHALL document `raw/` creation and `--move-existing`/`--dry-run`/`--force` (depth 1, `SUPPORTED_FORMATS`, collision, non-interactive). Description SHALL mention `raw/→cache/→build/`.

#### Scenario: Help lists flags
- GIVEN `sofer init --help`
- WHEN rendered
- THEN `--move-existing`, `--dry-run`, `--force` SHALL appear

---

### Requirement: mcp add/remove help (CLI-R09)

> Added by change `feat-mcp-registration-automation` (archived 2026-09-09).
> Extended by change `2026-09-12-fix-mcp-opencode-env` (additive env-forwarding scenario).
> Extended by change `2026-09-25-feat-pi-mcp-agent` (#142) — `pi` added to the agent set.
> Extended by change `2026-09-25-fix-mcp-native-delegation` (#167/#232) — native
> delegation fidelity sentence.
> Extended by change `2026-10-09-feat-mcp-hermes-adapter` (#272) — `hermes` added to the agent set,
> with the YAML preservation and single-scope sentences.
> Extended by change `2026-10-16-feat-mcp-doctor` (issue #322) — `doctor` added to the child list, with
> its `--agent` / `--json` surface.
> Extended by ODD work unit `fix/432-mcp-doctor-registration` (issue #432) — `doctor` gains
> `--scope` / `--user-config` to select and validate the registered config.

`sofer` MUST expose `mcp` with `add`/`remove`/`doctor`. `add` MUST accept `--agent <opencode|codex|gemini|pi|hermes|all> [--scope user|project] [--cwd PATH] [--user-config PATH] [--dry-run]`; `remove` MUST accept `--agent <opencode|codex|gemini|pi|hermes|all> [--scope user|project] [--user-config PATH] [--dry-run]`; `doctor` MUST accept `--agent <opencode|codex|gemini|pi|hermes|all> [--scope user|project] [--user-config PATH]` and `--json`. Help for `sofer --help` and `sofer mcp*` MUST list these.

`add`, `remove` and `doctor` MUST also accept `--user-config PATH`: the explicit user-scope config **file**,
which wins over the adapter's env override and the home default, and which MUST be rejected with
`--agent all` because one path cannot name five different agent config files.

The `sofer mcp add` help text SHALL additionally document env-forwarding behavior: codex, gemini, pi and hermes receive env forwarding with names only (gemini as `$KEY` references, pi and hermes as `${KEY}` references), and opencode entries carry no environment, so a warning is emitted when `HF_TOKEN`/`SOFER_MCP_APPROVAL_PHRASE` are set and `--agent opencode` (or `all`) is chosen. The help text SHALL also document that a YAML config edit preserves the rest of the document while a TOML edit may strip comments, and that `hermes` reads a single user-scope config, so `--scope project` resolves to that same file and the substitution is named on stderr.

The `sofer mcp add` / `sofer mcp remove` help text SHALL also document native
delegation fidelity: native `codex`/`gemini` delegation is used only when the
native CLI can faithfully forward the same env NAMES and scope as the file edit,
and when it cannot the config file is edited instead with a warning on stderr.

(Previously: CLI-R09 documented only the flag surface and the env-forwarding
behavior; native delegation fidelity was not part of the help contract. #167/#232
add the fidelity sentence.)

#### Scenario: mcp in top help

- GIVEN `sofer --help` rendered
- WHEN inspected
- THEN `mcp` SHALL appear

#### Scenario: mcp lists children

- GIVEN `sofer mcp --help` rendered
- WHEN inspected
- THEN `add`, `remove` and `doctor` SHALL appear

**Evidence:** `test: tests/test_mcp_doctor.py::TestCliSurface::test_mcp_help_lists_doctor`

#### Scenario: add help

- GIVEN `sofer mcp add --help`
- WHEN rendered
- THEN `--agent`, `--scope`, `--cwd`, `--user-config`, `--dry-run` SHALL be listed
- AND the `--agent` choices SHALL include `opencode`, `codex`, `gemini`, `pi`, `hermes` and `all`

#### Scenario: remove help

- GIVEN `sofer mcp remove --help`
- WHEN rendered
- THEN `--agent`, `--scope`, `--user-config`, `--dry-run` SHALL be listed
- AND the `--agent` choices SHALL include `opencode`, `codex`, `gemini`, `pi`, `hermes` and `all`

#### Scenario: add help documents env forwarding

- GIVEN `sofer mcp add --help`
- WHEN rendered
- THEN the description SHALL state that codex, gemini, pi and hermes receive env forwarding (names only)
- AND the description SHALL state that opencode entries carry no environment and that a warning is emitted when `HF_TOKEN`/`SOFER_MCP_APPROVAL_PHRASE` are set with `--agent opencode` (or `all`)

#### Scenario: add help documents the YAML preservation and the single-scope note

- GIVEN `sofer mcp add --help`
- WHEN rendered
- THEN the description SHALL distinguish the YAML edit (preserves the rest of the document) from the TOML edit (may strip comments)
- AND the description SHALL state that `hermes` reads a single user-scope config and that `--scope project` resolves to it with a warning on stderr

#### Scenario: help documents native delegation fidelity

- GIVEN `sofer mcp add --help` (and `sofer mcp remove --help`)
- WHEN rendered
- THEN the description SHALL state that native delegation is used only when it can forward the same env NAMES and scope as the file edit
- AND the description SHALL state that when it cannot, the config file is edited with a warning on stderr

### Requirement: Machine-readable status as stable JSON (CLI-R10)

CLI status output that is machine-readable SHALL be stable JSON, not a Python dictionary `repr`. Where a command already emits a status/result line for tools or agents to consume, that line SHALL serialize to JSON with the same stable keys as the MCP envelope contract (`ok`, `exit_code`, `phase`, `requires`, `next`, `config_path`, `dataset_root`, `error_code`, `message`, `config_errors`) or a documented subset, keeping parity between CLI and MCP status.

(Previously: CLI status was human prose; machine-readable status, where present, was not contractually JSON.)

#### Scenario: CLI status line is parseable JSON

- GIVEN a CLI command that emits a machine-readable status line
- WHEN the line is parsed
- THEN it SHALL decode as JSON with the documented stable keys

#### Scenario: CLI status does not leak Python syntax

- GIVEN a command that emits status
- THEN `repr`-style Python literals (e.g. `{'ok': True}`) SHALL NOT appear; only JSON appears

### Requirement: Console output survives an unencodable character (CLI-R11)

> Added by change `2026-09-13-fix-cli-console-encoding` (archived 2026-09-13).

The CLI SHALL NOT abort a command because a character it emits cannot be represented in the active console output encoding. When `sys.stdout` / `sys.stderr` are encoded with a codec that cannot represent an emitted character — cp1252 cannot represent, for example, U+2192, U+2191, U+26A0, U+2713, U+2717, or U+2265 — that character SHALL be substituted in the emitted stream rather than raising `UnicodeEncodeError`, and the command SHALL keep its documented exit code and its remaining output. Substitution SHALL be visible (a placeholder or an escape sequence); silent character loss (an `ignore` error handler) SHALL NOT be used.

The invariant SHALL hold both for characters the CLI authors in its own literals and for characters that reach the console through interpolation: values read from the dataset TOML, resolved dataset/file paths, text from third-party exceptions, dataset-derived content echoed to the console, and argv that argparse echoes back in an error message. Help output (`--help` for every subcommand, including the nested `mcp add` / `mcp remove`) SHALL satisfy the same invariant, because argparse renders its help through the same streams. A stream that cannot be reconfigured in place (an in-memory capture object such as pytest's captured stdout or the MCP capture buffer) SHALL be left untouched rather than raising.

This requirement constrains *emitted* console text only. Text written to files by sofer's own writers (quality report, codebook markdown, Dataset Card) and the CLI's own help/documentation sources SHALL retain their explicit UTF-8 encoding and SHALL NOT be re-encoded by this contract.

#### Scenario: Runtime output with an unencodable character keeps the command's result

- GIVEN a command run with `PYTHONIOENCODING=cp1252` whose ordinary stdout carries a character outside cp1252 (e.g. `validate` reporting configuration errors, or `scan --dry-run` previewing a copy)
- WHEN the command completes
- THEN it SHALL keep its documented exit code and stdout SHALL strict-decode as cp1252
- AND the ASCII substring of the surrounding message SHALL still be present (`Configuration errors`, `DRY RUN`)
- AND no `UnicodeEncodeError` traceback SHALL appear on stderr

#### Scenario: ASCII literal with an unencodable interpolated value does not abort

- GIVEN a command whose own literal text is ASCII and whose interpolated value carries a character outside cp1252 (e.g. a `repo_id`, or a declared local path, whose name contains such a character), and `PYTHONIOENCODING=cp1252` in the environment
- WHEN the command reports that value
- THEN the command SHALL NOT raise `UnicodeEncodeError` and SHALL keep its documented exit code
- AND stdout SHALL strict-decode as cp1252 with the ASCII literal substring present

#### Scenario: Console warning path carrying a glyph degrades instead of aborting

- GIVEN `sofer codebook --all-files --config <toml>` whose TOML registers a file entry the codebook pass skips (an unsupported format, or a directory — both pass config validation, which only checks that the path exists), and `PYTHONIOENCODING=cp1252` in the environment
- WHEN the command runs
- THEN stderr SHALL strict-decode as cp1252 and the ASCII warning substring SHALL be present (`Unsupported format, skipping` or `Skipping directory`)
- AND the command SHALL exit 0, with the skipped entry's warning neither dropped nor aborted

### Requirement: Optional explicit CSV dialect flags (CLI-R12)

> Added by change `2026-09-25-csv-dialect-override` (GitHub #204).

`sofer codebook` and `sofer profile` SHALL accept optional `--delimiter` /
`--encoding` arguments on both their single-file and `--all-files` forms, defaulting
to `None` ("not supplied"). When supplied, the explicit value SHALL win over the
applicable configured value (single-file: the post-reload tool-wide
`config.CSV_DELIMITER` / `config.CSV_ENCODING`; `codebook --all-files`: the dataset
`[meta]`). When omitted, behaviour SHALL be byte-identical to the pre-change
command — no new line, no changed output.

When at least one explicit value is supplied, the command SHALL echo the supplied
override on **stderr** in a single informational line naming only the supplied
keys (e.g. `  i  Explicit dialect: delimiter=',' encoding='utf-8'`), so the
single-file codebook's stdout stays pure markdown. The `.tsv` format SHALL remain
tab-delimited; the explicit delimiter SHALL apply to `.csv` only.

The `codebook` and `profile` `help=` / `description=` strings SHALL document the new
flags and their "explicit wins over config" precedence.

#### Scenario: flags are listed in help

- GIVEN `sofer codebook --help`
- WHEN rendered
- THEN `--delimiter` and `--encoding` SHALL be listed
- AND the `profile` help SHALL likewise list both flags

#### Scenario: explicit value wins over config

- GIVEN `[tool.sofer] csv_delimiter = ";"` and a `.csv` using `,`
- WHEN `sofer codebook FILE --delimiter ,` runs
- THEN the codebook SHALL reflect the explicit `,`

#### Scenario: omitted flags preserve behaviour

- GIVEN the same invocation without `--delimiter` / `--encoding`
- WHEN it runs
- THEN the output SHALL be byte-identical to the pre-change command
- AND stderr SHALL carry no explicit-dialect line

#### Scenario: explicit dialect echoed on stderr

- GIVEN an explicit `--delimiter` and/or `--encoding` is supplied
- WHEN the command runs
- THEN stderr SHALL carry one line naming the supplied key(s)
- AND stdout SHALL NOT carry the echo

#### Scenario: both commands accept the flags

- GIVEN `sofer profile DATASET --delimiter , --encoding utf-8`
- WHEN it runs
- THEN both explicit values SHALL be applied to the CSV/TSV read

### Requirement: Assisted CLI failure reporting with consent and confidentiality (CLI-R13)

> Added by change `2026-09-25-feat-cli-failure-report` (issue #244).

When an uncaught exception escapes a CLI command, the CLI MUST print the original traceback
(preserving today's failure output) and, **only when `sys.stdin` is a TTY**, offer to open a
GitHub issue in the configured repository. Nothing SHALL be created without explicit consent:
the user MUST first confirm the offer, then review the complete issue body, then confirm the
send. Declining either prompt MUST create nothing and MUST NOT change the exit code (`1`).

The report context SHALL be a strict allowlist — the command and its arguments, the exception
type and message, the traceback, the `sofer` version, the Python version, and the platform. The
report MUST NEVER include dataset contents (no row, sample, cell value, or excerpt), MUST NEVER
include the value of any environment variable (at most a variable NAME when it has diagnostic
value, and this change includes none), and MUST anonymize local paths by replacing the user's
home directory with `~` in POSIX and Windows forms. The body printed for review MUST be
byte-identical to the body that is sent or persisted.

#### Scenario: Non-interactive failure never prompts and never creates

- GIVEN a command that raises an uncaught exception and `sys.stdin` is not a TTY
- WHEN the CLI runs
- THEN it SHALL print the traceback and exit `1`
- AND it SHALL NOT create a GitHub issue, persist a report file, or prompt

#### Scenario: Declining creates nothing

- GIVEN an interactive failure and the user answers `N` to the "report?" prompt
- WHEN the CLI runs
- THEN no issue SHALL be created and no report file SHALL be written
- AND the exit code SHALL remain `1`

#### Scenario: Accepting reviews the exact body before sending

- GIVEN an interactive failure and the user answers `y` to the "report?" prompt
- WHEN the review prompt is shown
- THEN the complete anonymized body SHALL be printed
- AND the issue SHALL be created (or persisted on failure) only after the user answers `y` to the second prompt
- AND the reviewed body SHALL equal the body sent/persisted

#### Scenario: Report excludes data, secrets, and identifying paths

- GIVEN a failure whose traceback and arguments embed a home-directory path and an environment variable value
- WHEN the report body is built
- THEN the home directory SHALL appear as `~` and the absolute home path SHALL be absent
- AND no environment-variable value SHALL appear (only the documented allowlisted facts)
- AND no dataset content SHALL appear

### Requirement: Persisted-report retry and offline fallback (CLI-R14)

> Added by change `2026-09-25-feat-cli-failure-report` (issue #244).

Filing a report depends on `gh` being present, authenticated, and the network being reachable.
When any of these fails, the flow MUST NOT lose the report. It SHALL persist **one** file per
failure under sofer's state directory (`_state_home() / failure_report_dir`), named with a UTC
timestamp and the process id, and MUST NOT overwrite an existing file. The persisted document
SHALL carry the repository, title, body, and creation timestamp.

When persisting, the CLI SHALL print the path, the retry command
`sofer report-failure "<path>"`, the manual fallback URL
`https://github.com/<repo>/issues/new` with the body pre-loadable for copy/paste, and the
permanent fix `gh auth login`.

The `sofer report-failure <file>` subcommand SHALL load a persisted report and re-run the send
path through `gh`; on success it SHALL print the created issue URL, and on failure it SHALL
re-emit the same recovery layers without losing the file.

#### Scenario: Missing auth or network persists and prints the triple safety net

- GIVEN an accepted report and `gh` missing, unauthenticated, or offline
- WHEN the CLI attempts to send
- THEN exactly one report file SHALL be written under the configured state directory with a timestamped name
- AND the output SHALL name the file path, the `sofer report-failure` retry command, the manual `github.com/<repo>/issues/new` URL, and `gh auth login`

#### Scenario: One file per failure, never overwritten

- GIVEN two failures in the same second
- WHEN both reports are persisted
- THEN two distinct files SHALL exist and neither SHALL be overwritten

#### Scenario: Retry sends a persisted report

- GIVEN a persisted report file and a working authenticated `gh`
- WHEN `sofer report-failure <file>` runs
- THEN the issue SHALL be created and its URL printed
- AND the command SHALL exit `0`

### Requirement: The measured cold start, and the deadline to configure (CLI-R15)

> Added by change `2026-10-16-feat-mcp-doctor` (issue #322).

`sofer mcp doctor [--agent <agent>] [--json]` SHALL measure the **real** launch: it SHALL spawn the
`sofer-mcp` console script when it is on `PATH`, else the module entry point, and SHALL time the stdio
`initialize` round trip — never import time, because the deadline the measured value is compared against
covers connect **and** handshake. It SHALL report the measured milliseconds beside the per-agent entry
key and the value `sofer mcp add` would write there, taking both from the registration module's own
adapter table and timeout mapping so the two surfaces cannot disagree. It SHALL compare the measurement
against `[tool.sofer] mcp_connect_timeout_seconds` — never a literal (AGENTS.md rule 1).

The command SHALL be informational for timing: a measurement above the budget SHALL NOT change the exit code — the
same contract as the timeout and env-drop notes (MCP-REG-03, MCP-REG-05). Only a launch that could not
be measured at all SHALL exit 1. An agent
whose entry schema accepts no timeout key SHALL be named by the same `dropped_timeout_note` the
registration path emits, never given an invented value. The row SHALL carry the adapter's own unit, so a
host expressing the deadline in milliseconds cannot be read as seconds.

The command SHALL also validate each selected agent's registered `sofer` entry read-only, reusing the
registration module's config path resolution and config reader: the config file exists and parses; the
`sofer` entry is present (opencode's `mcp.sofer` and `mcp.servers.sofer` layouts are both accepted); the
configured command resolves; an adapter-declared required `protocol` value is present (opencode requires
`"legacy"`; a missing key is `protocol_missing` and another value is `protocol_invalid`, both broken — issue
#436); an explicit `cwd`, when present, exists and is a directory (an absent `cwd`
is the valid dynamic session-cwd default); and any declared `--root` /
`SOFER_MCP_ROOT` path exists and is a directory. Each finding SHALL report the agent, config path,
broken field, resolved path and the `sofer mcp add --agent <agent>` repair
command (which omits `cwd`). A broken registration SHALL exit `1`; an unregistered agent (missing config or missing entry)
SHALL be distinguished as `not_registered` and SHALL NOT by itself change the exit code. The command
SHALL never write an agent config file.

`--json` SHALL emit the CLI-R10 stable-key object (`ok`, `exit_code`, `message`) extended with this
command's own keys, including a `registrations` array with stable keys (`agent`, `scope`,
`config_path`, `status`, `ok`, `entry_path`, `findings` where each finding carries `code`, `field`,
`path`, `message`, `remedy`), and SHALL never emit a Python `repr`. Human-readable output SHALL carry
the same findings.

#### Scenario: The cold start is measured through the real stdio handshake — issue #322

- GIVEN `sofer mcp doctor --json` on a machine where `sofer-mcp` can start
- WHEN the command completes
- THEN its exit code SHALL be 0
- AND the JSON SHALL carry `ok: true` and a positive `measured_ms`

**Evidence:** `test: tests/test_mcp_doctor.py::TestRealLaunch::test_the_real_launch_is_measured_and_reported_as_json`

#### Scenario: The entry point falls back to the module — issue #322 §"Proposed solution" 3

- GIVEN `sofer-mcp` is not on `PATH`
- WHEN the entry point is resolved
- THEN the module entry point SHALL be used, naming the module it runs

**Evidence:** `test: tests/test_mcp_doctor.py::TestEntryPointResolution::test_falls_back_to_the_module_entry_point`, `test: tests/test_mcp_doctor.py::TestEntryPointResolution::test_the_fallback_names_the_module_it_runs`

#### Scenario: Each agent's row is what mcp add would write — issue #322

- GIVEN the configured `[tool.sofer]` deadlines
- WHEN the per-agent rows are built
- THEN each row's key and value SHALL equal what `timeout_entry_keys` writes for that agent
- AND an agent whose schema accepts no key SHALL carry the MCP-REG-05 note and no value
- AND a host expressing the deadline in milliseconds SHALL report that unit

**Evidence:** `test: tests/test_mcp_doctor.py::TestAgentRows::test_the_row_value_matches_what_mcp_add_would_write`, `test: tests/test_mcp_doctor.py::TestAgentRows::test_opencode_reports_its_scalar_connect_budget`, `test: tests/test_mcp_doctor.py::TestAgentRows::test_gemini_reports_milliseconds_not_seconds`

#### Scenario: Exceeding the budget is reported, not failed — issue #322

- GIVEN a measurement above `mcp_connect_timeout_seconds`
- WHEN `sofer mcp doctor` reports it
- THEN the output SHALL name `--connect-timeout` and `--timeout`
- AND the exit code SHALL remain 0

**Evidence:** `test: tests/test_mcp_doctor.py::TestCommandHandler::test_a_measurement_over_budget_still_exits_zero`

#### Scenario: Nothing measurable fails, and names what it tried

- GIVEN a launch that cannot be measured
- WHEN `sofer mcp doctor` runs
- THEN the exit code SHALL be 1
- AND the output SHALL name the entry point that was attempted

**Evidence:** `test: tests/test_mcp_doctor.py::TestCommandHandler::test_nothing_measurable_exits_one_and_names_what_it_tried`

#### Scenario: The budget is configuration, not a literal — AGENTS.md rule 1

- GIVEN the command's handler runs
- WHEN it measures
- THEN the timeout it passes SHALL be the one read from `[tool.sofer]`

**Evidence:** `test: tests/test_mcp_doctor.py::TestCommandHandler::test_the_handler_uses_the_configured_connect_deadline`

#### Scenario: --json is stable JSON, not a repr — CLI-R10

- GIVEN `sofer mcp doctor --json`
- WHEN its stdout is parsed
- THEN it SHALL decode as JSON carrying `ok` and `exit_code`
- AND no `repr`-style Python literal SHALL appear

**Evidence:** `test: tests/test_mcp_doctor.py::TestJsonPayload::test_the_payload_carries_the_stable_keys`, `test: tests/test_mcp_doctor.py::TestJsonPayload::test_the_serialized_payload_is_json_not_a_repr`

#### Scenario: doctor help lists its flags and what is measured — CLI-R02

- GIVEN `sofer mcp doctor --help`
- WHEN rendered
- THEN `--agent`, `--scope`, `--user-config` and `--json` SHALL be listed
- AND the description SHALL name the `initialize` round trip and registration validation

**Evidence:** `test: tests/test_mcp_doctor.py::TestCliSurface::test_doctor_help_lists_its_flags`, `test: tests/test_mcp_doctor.py::TestCliSurface::test_doctor_help_documents_what_is_measured`, `test: tests/test_mcp_doctor.py::TestDoctorRegistrationCli::test_doctor_help_lists_registration_flags`

#### Scenario: A broken registration names the field, path and repair and exits 1 — issue #432

- GIVEN an opencode config whose `sofer` entry points at a missing directory
- WHEN `sofer mcp doctor --agent opencode` runs
- THEN the report SHALL name the agent, config path, `cwd` field, resolved path and
  `sofer mcp add --agent opencode`
- AND the exit code SHALL be 1

**Evidence:** `test: tests/test_mcp_doctor.py::TestRegistrationChecks::test_nonexistent_cwd_names_field_and_resolved_path`, `test: tests/test_mcp_doctor.py::TestRegistrationHandler::test_broken_registration_exits_one_and_names_the_repair`, `test: tests/test_mcp_doctor.py::TestRegistrationReport::test_human_output_matches_the_json_findings`

#### Scenario: A valid registration is reported OK and the config is not modified — issue #432

- GIVEN a valid registered `sofer` entry
- WHEN `sofer mcp doctor` validates it
- THEN the status SHALL be `ok`
- AND the config file SHALL be byte-identical with no `.bak` created
- AND the cold-start information SHALL still be reported

**Evidence:** `test: tests/test_mcp_doctor.py::TestRegistrationChecks::test_a_valid_entry_is_ok_and_writes_nothing`, `test: tests/test_mcp_doctor.py::TestRegistrationHandler::test_valid_registration_exits_zero_and_reports_healthy`, `test: tests/test_mcp_doctor.py::TestRegistrationReport::test_valid_registration_reports_ok_in_human_output`

#### Scenario: Missing config, malformed config, missing entry, missing command and bad explicit cwd are distinguished - issue #432

- GIVEN each failure mode (missing config, malformed config, missing entry, missing
  command, unresolved command, non-directory cwd, and a declared root path)
- WHEN the registration is checked
- THEN each SHALL carry its own stable finding `code`
- AND an absent `cwd` SHALL be valid (dynamic session cwd), while a missing config or
  missing entry SHALL be `not_registered` and the others `broken`

**Evidence:** `test: tests/test_mcp_doctor.py::TestRegistrationChecks::test_missing_config_is_distinguished_from_a_broken_entry`, `test: tests/test_mcp_doctor.py::TestRegistrationChecks::test_malformed_config_is_unreadable`, `test: tests/test_mcp_doctor.py::TestRegistrationChecks::test_missing_entry_is_distinguished`, `test: tests/test_mcp_doctor.py::TestRegistrationChecks::test_missing_command_is_distinguished`, `test: tests/test_mcp_doctor.py::TestRegistrationChecks::test_unresolved_command_is_distinguished`, `test: tests/test_mcp_doctor.py::TestRegistrationChecks::test_missing_cwd_is_dynamic_and_valid`, `test: tests/test_mcp_doctor.py::TestRegistrationChecks::test_cwd_that_is_a_file_is_not_a_directory`, `test: tests/test_mcp_doctor.py::TestRegistrationChecks::test_declared_root_in_command_args_is_validated`, `test: tests/test_mcp_doctor.py::TestRegistrationChecks::test_declared_root_in_env_is_validated`

#### Scenario: Both opencode layouts and every agent config format are handled — issue #432

- GIVEN an opencode config using `mcp.servers.sofer`, or any supported agent's format
- WHEN the registration is checked
- THEN the entry SHALL be found and validated in that layout

**Evidence:** `test: tests/test_mcp_doctor.py::TestRegistrationChecks::test_opencode_v2_nested_layout_is_accepted`, `test: tests/test_mcp_doctor.py::TestRegistrationChecks::test_each_agent_format_and_location_validates`, `test: tests/test_mcp_doctor.py::TestRegistrationChecks::test_project_scope_resolves_from_cwd`, `test: tests/test_mcp_doctor.py::TestRegistrationChecks::test_user_config_wins_for_the_selected_agent`

#### Scenario: An OpenCode entry missing or not using legacy protocol is broken — issue #436

- GIVEN an opencode config whose `sofer` entry omits `protocol` or sets it to `auto` / `2026-07-28`
- WHEN `sofer mcp doctor --agent opencode` validates it
- THEN the registration SHALL be `broken` with finding `protocol_missing` or `protocol_invalid`
  on field `protocol`, naming `legacy` and the `sofer mcp add --agent opencode` repair command
- AND the command SHALL exit `1`

**Evidence:** `test: tests/test_mcp_doctor.py::TestRegistrationChecks::test_opencode_missing_protocol_is_broken`, `test: tests/test_mcp_doctor.py::TestRegistrationChecks::test_opencode_non_legacy_protocol_is_broken`, `test: tests/test_mcp_doctor.py::TestRegistrationHandler::test_missing_opencode_protocol_exits_one_and_names_protocol`

#### Scenario: Registration JSON carries stable keys — issue #432

- GIVEN `sofer mcp doctor --json`
- WHEN its stdout is parsed
- THEN the payload SHALL carry `registrations` with stable keys and findings
- AND no Python `repr` SHALL appear

**Evidence:** `test: tests/test_mcp_doctor.py::TestRegistrationReport::test_payload_carries_stable_registration_keys`, `test: tests/test_mcp_doctor.py::TestRegistrationHandler::test_valid_registration_exits_zero_and_reports_healthy`

### Requirement: The metadata step has a CLI surface (CLI-R16)

> Added by the ODD-only work unit `odd/tasks/meta-tools.md` (issue #323).

`sofer` SHALL expose `meta` with `check` and `set`, so the CLI and the MCP tools
`sofer_meta_check` / `sofer_meta_set` stay in step (issue #323 §3).

`meta check CONFIG [--json]` SHALL print one line per `[meta]` field that is empty or still
begins with a `meta_placeholder_prefixes` value (`[tool.sofer]`, case-insensitive), plus one for
placeholder `tags`, reusing the validator's own implementation so the query and `sofer validate`
cannot disagree. It SHALL be informational: the exit code SHALL be 0 whatever it reports — the
same force as the warning it reports, which #288's decision D3 made non-fatal — and only an
unreadable config SHALL exit 1. It SHALL write nothing.

`meta set CONFIG --set KEY=VALUE [--dry-run] [--json]` SHALL write the given keys into the dataset
TOML's `[meta]` table and nothing else: every other key, comment, blank line and table SHALL
survive byte for byte. `--set` SHALL be repeatable, SHALL be required, and SHALL be the only
value-bearing flag — one rule for every settable key instead of a flag per key, with the value
read per the key's kind: text verbatim, a list as comma-separated items, a flag as `true` or
`false`. An argument without `=`, a blank key, an unknown key and an unreadable boolean SHALL
each exit 1 with nothing written. The write SHALL be atomic, and SHALL be refused with nothing
written when the edited document would not parse or would lose a requested value. Re-running with
the values the file already holds SHALL write nothing. A `build/` tree that predates the write
SHALL be named on stderr and SHALL NOT change the exit code.

Both children SHALL accept `--json`, emitting the CLI-R10 stable-key object (`ok`, `exit_code`,
`message`) extended with the command's own keys, and that JSON SHALL be the only stdout the command
writes. The help of `meta`, `meta check` and `meta set` SHALL document the flags, the kind-aware
value reading and the informational exit-code contract, and `sofer --help` SHALL list `meta`.

#### Scenario: help lists the metadata children and their flags

- GIVEN `sofer --help`, `sofer meta --help` and `sofer meta set --help`
- WHEN rendered
- THEN `meta` SHALL appear in the top-level help
- AND `check` and `set` SHALL appear in `sofer meta --help`
- AND `--set`, `--dry-run`, `--json`, `KEY=VALUE` and `[meta]` SHALL appear in `sofer meta set --help`

**Evidence:** `test: tests/test_cli.py::TestMetaHelpSurface::test_meta_is_listed_in_top_help`, `test: tests/test_cli.py::TestMetaHelpSurface::test_meta_lists_both_children_and_their_flags`

#### Scenario: check reports each placeholder and never fails the run

- GIVEN a dataset TOML whose `[meta]` values are the `sofer init` template's placeholders
- WHEN `sofer meta check` runs
- THEN it SHALL print one line per offending field and exit 0
- AND a config whose `[meta]` gate is satisfied SHALL print a single `OK` line and exit 0
- AND an unreadable config SHALL exit 1

**Evidence:** `test: tests/test_cli.py::TestMetaCommand::test_check_lists_each_placeholder_and_stays_informational`, `test: tests/test_cli.py::TestMetaCommand::test_check_reports_a_clean_config`, `test: tests/test_cli.py::TestMetaCommand::test_check_exits_1_when_the_config_cannot_be_read`

#### Scenario: set writes the keys and preserves the rest of the document

- GIVEN the `sofer init` template
- WHEN `sofer meta set config.toml --set description=Real --set tags=a,b` runs
- THEN `[meta]` SHALL carry the new values and the template's comment guidance SHALL survive
- AND `confidential=false`, `language=en,es` SHALL be read as a flag and a list

**Evidence:** `test: tests/test_cli.py::TestMetaCommand::test_set_writes_the_keys_it_was_given`, `test: tests/test_cli.py::TestMetaCommand::test_set_reads_each_kind_from_text`, `test: tests/test_meta_edit.py::TestApplyMetaEdit::test_only_the_meta_block_changes`

#### Scenario: set refuses malformed input without writing

- GIVEN a parseable dataset TOML
- WHEN `--set` carries no `=`, a blank key, an unknown key, or a non-boolean for a flag
- THEN the command SHALL exit 1 and name what it expected
- AND the file SHALL be byte-identical

**Evidence:** `test: tests/test_cli.py::TestMetaCommand::test_set_requires_key_equals_value`, `test: tests/test_cli.py::TestMetaCommand::test_set_refuses_a_blank_key`, `test: tests/test_cli.py::TestMetaCommand::test_set_refuses_an_unknown_key`, `test: tests/test_cli.py::TestMetaCommand::test_set_refuses_a_bad_boolean`

#### Scenario: set is idempotent, dry-run writes nothing, and a stale build is named

- GIVEN a dataset TOML already carrying the requested values, or a `build/` tree, or `--dry-run`
- WHEN `sofer meta set` runs
- THEN the second identical run SHALL write nothing and report the key as unchanged
- AND `--dry-run` SHALL report the plan and leave the file untouched
- AND a `build/` tree that predates the write SHALL be named on stderr with exit code 0

**Evidence:** `test: tests/test_cli.py::TestMetaCommand::test_set_is_idempotent_and_names_the_unchanged_keys`, `test: tests/test_cli.py::TestMetaCommand::test_set_dry_run_writes_nothing`, `test: tests/test_cli.py::TestMetaCommand::test_set_names_a_build_tree_that_predates_the_write`

#### Scenario: --json is the only stdout and carries the stable keys — CLI-R10

- GIVEN `sofer meta check --json` and `sofer meta set --json`
- WHEN stdout is parsed
- THEN it SHALL decode as one JSON document carrying `ok` and `exit_code`
- AND no Python `repr` SHALL appear

**Evidence:** `test: tests/test_cli.py::TestMetaCommand::test_check_json_is_the_stable_key_object`, `test: tests/test_cli.py::TestMetaCommand::test_set_json_reports_the_write`, `test: tests/test_cli.py::TestMetaCommand::test_set_json_reports_a_no_op`

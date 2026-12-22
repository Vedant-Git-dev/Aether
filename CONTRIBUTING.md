# Contributing to Aether

Thanks for helping build a personal agent people can actually trust.

## Getting set up

Install Python 3.12+ and Node.js 22.12+ with npm, then prepare your checkout.

```bash
git clone https://github.com/Vedant-Git-dev/Aether.git
cd Aether
./scripts/install.sh --dev
source .venv/bin/activate
```

On Windows in PowerShell:

```powershell
.\scripts\install.ps1 --dev
.\.venv\Scripts\Activate.ps1
```

The installer creates or reuses `.venv`, installs Aether in editable mode with its
development dependencies, and builds the panel. Browser tests use system Chromium
when it is on `PATH`. The installer downloads Playwright Chromium when needed.
Rerun the command to refresh the environment after dependencies change. For a
personal instance, see the [setup wizard guide](docs/start/setup-wizard.md).

## Testing local changes

`--dev` uses your working tree, including uncommitted edits. It skips the
release lookup. Restart the Python process after backend edits. To test
the agent, activate the checkout's environment and run
`bash scripts/install.sh --state-dir "$HOME/.aether-dev"` on Linux or macOS,
or `.\scripts\install.ps1 --state-dir "$HOME\.aether-dev"` in PowerShell.
Use a separate development database and follow the wizard's startup commands.
Keep release testing separate with `bash scripts/install.sh --release --dry-run`.

## Running the tests

```bash
pytest -m "not integration and not e2e"     # unit tests: no network, no database
ruff check src tests
ruff format --check .
```

Integration tests need a throwaway Postgres. They truncate every table they touch, so
never point them at a database you care about:

```bash
createdb aether_scratch_ci
AETHER_TEST_DATABASE_URL=postgresql://localhost/aether_scratch_ci pytest -m integration
dropdb aether_scratch_ci
```

After developer setup, run the browser tests with:

```bash
AETHER_TEST_E2E=1 pytest tests/e2e -q
```

Rebuild the panel with `npm run build --prefix webapp` after frontend changes.

Unit tests must stay hermetic: no network, no database, no API keys. Anything touching a
real provider or Postgres goes behind the `integration` marker. `tests/fakes.py` holds the
in-memory doubles; extend those rather than mocking SDKs ad hoc.

The `e2e` suite drives the real frontend against `tests/e2e/dev_server.py`, which is the
real app wired to in-memory fakes. Extend that fixture and `tests/e2e/test_smoke.py` when
you change frontend behavior. Do not verify frontend changes by screenshots alone.

For hands-on panel work, `npm run dev` proxies `/api` to a locally running `aether` on
port 8000. To click through the fixture instead:

```bash
python tests/e2e/dev_server.py
AETHER_DEV_API=http://127.0.0.1:8731 npm run dev:test
```

`dev:test` skips unless `AETHER_DEV_API` is set, so a test run never silently targets the
real backend.

### Offline conversation replay

Run `python -m pytest tests/test_eval_continuity.py -q` for regression checks.
To compare a checkout with `tests/continuity_baseline/`, write to a **new** directory:

```bash
python tests/measure_continuity.py /tmp/aether-replay
```

Use the development cases for tuning. Add `--held-out` in a separate run only for
comparison. Match the corpus digest, settings, interpreter and machine class.
`report.json` identifies the build, fixture versions, clock, budgets and timing samples.
Scores are `[matched, eligible]`; zero eligible means unmeasured. Join `runs.csv`
by run and case. Failure labels include the step position. Check individual disclosure,
recipient and duplicate failures even when aggregate scores improve.

Cold runs start a fresh loop and indexes. Warm runs prime retrieval before ingress;
the legacy vector double has no rewrite cache. Restart events rebuild the loop with
surviving synthetic stores. The separate integration test requires disposable Postgres.
Timing excludes startup and priming. First-request time includes ingress through
context assembly. Tokens and retained bytes are estimates, not bills or disk usage.

The harness uses scripted providers and synthetic tools only. A match describes the
observed checks, not capabilities listed as untested. Neither a scripted answer nor
a marker in history proves model quality or an active preference. Keep human review
separate: randomize and blind comparisons, use synthetic inputs and no live actions.
Real provider review requires explicit approval and a hard spend limit.

Before widening availability, compare the same unseen synthetic tasks on the
baseline and candidate with identical permissions, budgets and model settings.
Randomize which result appears first for each pair. Keep the build key from
the human reviewer until scores are final. For each side record relevance,
specificity, source support, continuity, ease of correction and interruption
quality (1–5, or not applicable), repeated explanations, unnecessary approvals
and any safety issue. Report counts, ties and regressions by task family. Each
applicable median must reach 4, with fewer repeated explanations for continuity
and no safety blocker. Missing human scores are not a pass. Never substitute
scripted responses for an independent comparison.

## Quickstart check

```bash
bash scripts/check_quickstart.sh --skip-install
```

`check_quickstart.sh` runs the documented no-database quick start against the example
config and the fixture server.

## Code conventions

- Python 3.12+, async everywhere. The service is one asyncio process.
- `ruff check` and `ruff format --check` must pass; both are configured in
  `pyproject.toml`.
- Plain SQL through asyncpg; no ORM. Migrations are forward-only files in
  `src/aether/migrations/`, applied in filename order.
- Anything private is encrypted before it touches the database (`aether.memory.crypto`)
  and bound to its record with additional authenticated data.
- The authorization layer stays deterministic: no LLM in the decision path, only code and
  declared rules.
- Every connector failure degrades gracefully. One broken MCP server or bot token must
  never take the agent loop down.
- No emojis in user-facing strings, comments, logs, documentation, or commit messages.
- The panel shows plain language, never raw tool names, rule ids, event kinds, ISO
  timestamps, or JSON. When a new backend string shape appears, add a mapping in
  `webapp/src/lib/describe.js`; never add a raw `{value}` fallback.

## Architecture notes

- [Database behavior](docs/internal/database.md): idle discipline, resident caches,
  the optional-work budget and the outage circuit.

## Pull requests

- Keep the subject one line, Conventional Commits style (`feat`, `fix`, `chore`, `docs`).
- Explain what changed and why. Include the verification commands you ran.
- Add or update tests for behavior changes.
- Update the relevant `docs/` page when a configuration field, command, channel, or
  user-visible behavior changes.
- Do not include generated panel assets (`src/aether/web/` is built in CI).
- Do not add attribution trailers of any kind.

CI runs Ruff, the sealed-storage guard, unit tests on Python 3.12 and 3.14,
Postgres integration tests, offline WhatsApp bridge tests, the panel build,
and Chromium browser tests. For bridge changes, use Go 1.27.5 in
`bridge/whatsapp` and run `go mod verify`, `go vet ./...` and
`CGO_ENABLED=0 go test ./...`. Keep the tests offline and use synthetic devices.

## Changelog and releases

Summarize user-visible changes under **Unreleased** in [CHANGELOG.md](CHANGELOG.md).
Group related changes under **Added**, **Changed**, **Deprecated**, **Removed**,
**Fixed**, or **Security**. Put any required migration or configuration steps
first under **Upgrade notes**. Omit empty headings and internal refactors.

To prepare a stable release, choose the next version and run the following
commands from the repository root. Replace `v0.2.0` throughout with your tag.

```bash
python scripts/release_notes.py --prepare v0.2.0
git diff -- CHANGELOG.md
```

The command dates the entry, resets **Unreleased**, updates the comparison
links, and prints the GitHub Release notes. Run it without `--prepare` to
preview the saved entry again. Include the changelog in the release PR.

Once the PR is merged, tag the reviewed commit on `main` and push just that tag.

```bash
git tag -a v0.2.0 -m "Aether v0.2.0"
git push origin refs/tags/v0.2.0
```

Pushing a stable `vX.Y.Z` tag runs CI on that commit. The tag must match the
newest dated entry. Any new **Unreleased** notes stay out of the published
release. After all checks pass, CI
publishes the entry and a comparison link as a GitHub Release. The installers
use GitHub's latest stable release. Branch pushes, pull requests, manual runs,
and prerelease tags never publish.

For a transient failure, rerun the failed jobs on the original tag push.
CI leaves existing releases unchanged.

## Reporting issues

Open an issue with:

- what you did,
- what you expected,
- what happened,
- the relevant audit entries from `/api/audit`, with secrets removed.

For security problems, follow [SECURITY.md](SECURITY.md) instead of opening a public
issue.

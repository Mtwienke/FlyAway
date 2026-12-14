# Working on FlyAway

Use the [synthetic demo](docs/demo.md) for reproduction. A bug report is most useful with the scenario, expected outcome, actual branch, component versions and the smallest reproducible profile. Use fictional addresses and generated responses. For sensitive issues see [SECURITY.md](SECURITY.md).

## Local checks

Run from the repository root with Python 3.13 and `uv`:

```sh
uv venv --python 3.13
uv pip sync requirements-browser.txt
FLYAWAY_LOG_LEVEL=WARNING .venv/bin/python -m unittest discover -s tests -q
uvx ruff@0.14.10 check flyaway analytics demo scripts tests
uvx ruff@0.14.10 format --check --line-length 120 demo scripts/check_demo.py scripts/demo.py \
  scripts/evaluation_summary.py scripts/monitor_workflows.py flyaway/batches.py \
  flyaway/diagnostics.py tests/test_configuration.py tests/test_evaluation_summary.py
python3 scripts/build_workflow.py --check
python3 scripts/build_workflow.py --demo --check
docker compose config -q
docker compose -f compose.analytics.yaml config -q
docker compose -f compose.demo.yaml config -q
```

The Python suite uses temporary databases, generated HTML/JSON and mocked providers. No Chrome session, Travelpayouts token or live SMTP server is required. The dashboard dependencies are installed separately by its [Dockerfile](analytics/Dockerfile).

For changes spanning the API, n8n or notifications, run [the end-to-end check](docs/demo.md#stop-reset-or-run-the-integration-check) against a fresh disposable stack. Expected failures are part of the test. [GitHub Actions](.github/workflows/ci.yml) also renders the dashboard and scans history with Gitleaks.

## Change the source of truth

- **Workflows:** edit [the generator](scripts/monitor_workflows.py) or [configuration entry point](scripts/build_workflow.py), then run both generation commands above without `--check`. Commit matching JSON. The `demo/` graphs must never reference a live credential or timer.
- **Providers:** implement the [provider contract](docs/multi-provider.md#extension-points). Describe permissions, expected request cost, supported searches, error semantics and data retention. Keep cached indications distinct from live results. Use the Aviasales Data API only for automated Aviasales discovery.
- **Storage:** add an ordered migration; never rewrite a released schema script. Test an upgrade on a copy, including foreign keys, original timestamps and row digests.
- **Scheduling:** test time boundaries and unavailable evidence. A proposed shadow selection must not spend a provider request or see its own future result.
- **Dashboard:** keep the exported file compatible with the reader and include date, currency, coverage and source context in comparisons.

Keep changes focused. Explain the behaviour you verified and any migration or workflow import steps. Do not include an operational database, captured provider body, n8n credential export, browser profile or private mail in a patch.

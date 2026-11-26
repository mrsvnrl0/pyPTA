# pyPTA

Local paper-trading dashboard (Flask). Python package: `adaptive_crypto/`. Entrypoint: `adaptive_crypto_dashboard.py` → `adaptive_crypto.cli:main`. Nothing here is a library for import — it's a single application.

## Environment & setup

- Python 3.12 (CPython). Windows venv: `py -3.12 -m venv .venv`, then `.\.venv\Scripts\python.exe -m pip install -r requirements-runtime-lock.txt`.
- `requirements.txt` is loose (Flask/requests/waitress only); `requirements-runtime-lock.txt` is the pinned install file. `requirements-neural.txt` / `requirements-linux.txt` for Ubuntu.
- Create `adaptive_crypto_settings.json` from `adaptive_crypto_settings.example.json` before running. Both settings and credentials are **not** committed (gitignored alongside `.dat`, `.sqlite3*`, `.log`, `backup/`, `release/`).
- AI + Telegram credentials are encrypted per-user (`ai-credentials.dat`, `telegram-credentials.dat`) via Windows credential protection — they cannot be copied between machines or users.

## Running

```
.\.venv\Scripts\python.exe -B adaptive_crypto_dashboard.py --host 127.0.0.1 --port 5000
```
- Open `http://127.0.0.1:5000`. Save Settings and apply to activate changes.
- **Dashboard restart control** reloads settings/state/monitoring in the same OS process (PID unchanged); it does **not** reload edited Python code. A full process restart is required for code changes.
- `--once` does one public-data scan with no AI/Telegram delivery (Ubuntu service path).

## Tests

No pytest, no `conftest.py`, no CI workflows, no lint/typecheck config. Tests are `unittest` in `tests/`.

```
# everything
python -m unittest discover -s tests -q

# one module
python -m unittest tests.test_settings_and_state -v

# one test
python -m unittest tests.test_settings_and_state.SettingsContractTests.test_only_parente_and_perky_fields_are_exposed
```

- Tests use shared fixtures: `tests/neural_fixtures.py`, `tests/currency_fixtures.py`; UI regression tests use `tests/ui_helpers.py`.
- Don't leave debug state in the repo: `dashboard.log`, `debug.log`, `market-brief-timing.json`, `dvol-settings.json` are all gitignored runtime artifacts.
- State lives in SQLite `adaptive_crypto_state.sqlite3` (WAL mode — expect `.sqlite3-wal`/`.shm` sidecars). Don't hand-edit it while the dashboard runs.

## Architecture (only what's not obvious from filenames)

- `adaptive_crypto/runtime.py` — the long-running process; `web.py` registers Flask routes; `cli.py` is `main()`.
- Paper trading: `smc_paper.py` (automatic entries), `manual_paper.py` (manual entries), `positions.py` (real holdings). Paper never touches actual accounts.
- AI commentary: `ai_providers.py` (OpenAI/Gemini/DeepSeek/custom), `market_brief_provider.py` (15-min web-researched brief with native search citations). Custom endpoints do signal commentary only; briefs require OpenAI/Gemini/DeepSeek native search.
- Neural: `neural.py` + `neural_models.py` (Parente 5/2, frozen scaler/weights), `perky_smc.py` (SMC strategy ported from Pine V5).

## Conventions / gotchas

- Pair symbol format: `BASE/QUOTE` (e.g. `BTC/USDC`). Parente NN maps to Binance `USDT` pairs internally — dashboard pair and NN pair can differ by quote currency.
- Settings edits only take effect after "Save and apply"; form help text is authoritative for valid values.
- Market data prefers Deribit first, Binance spot as fallback per pair; a stale/missing Deribit market stays unavailable — feeds never silently switch.
- No codegen, migrations, or build step for Python. Windows installers are built via `packaging/windows/` and `build_windows_installers.ps1` (separate, not part of dev loop).

## Docs

`docs/`: NEURAL_STRATEGY.md, perky_smc_port.md, SMC_PRICE_GUIDE.md, DERIBIT_DATA.md, SMC_REACHABILITY.md, SQLITE_PERSISTENCE.md, RELEASE_BASELINE.md, PROJECT_HISTORY.md, history/.

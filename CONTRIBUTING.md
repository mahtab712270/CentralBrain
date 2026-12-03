# Contributing

Thanks for your interest in CentralBrain.

## Development setup

1. Python 3.12 and Docker with Compose v2.
2. `python -m venv .venv`, activate it, then `pip install -r requirements.txt -e ".[dev]"`.
3. Start the disposable test database: `docker compose -f docker-compose.test.yml up -d --wait`.
4. Set `CENTRALBRAIN_TEST_DATABASE_URL` to the DSN in the header of `docker-compose.test.yml`.
5. Run the quality gate: `bash scripts/check.sh` (or `powershell -File scripts\check.ps1`), or just `pytest -q`.

Never point the tests at a production database. Fixtures do not read `.env` files.

## Pull requests

- Keep changes focused and add or update tests.
- Ruff, mypy and pytest must pass.
- Update `CHANGELOG.md` under `## Unreleased`; versioning rules are in [docs/releasing.md](docs/releasing.md).
- Never commit secrets, tokens, dumps or real customer data. Secret-looking content is rejected by the server and by the test fixtures; keep it that way.
- By contributing you agree that your contribution is licensed under the MIT license in [LICENSE](LICENSE).

## Contributors

- [pranta khandaker](https://github.com/prantakhandaker) (`@prantakhandaker`)

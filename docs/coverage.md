# Coverage

Line and branch coverage, `make test`. The organisation target is 98.5%; the
repository is below it, so what is enforced is that it does not go down.

## Floors (enforced by `make test` and `make coverage`)

| Scope | Floor |
|---|---|
| Total | 92.5% |
| `skills/interagents/bin/interagents.py` | 98.5% |
| `skills/interagents/bin/mcp_stdio.py` | 98.5% |

Nothing is excluded. What those two files do not report: the `return 2` after the
last subcommand (unreachable), and the `os.execv` into the runtime venv, which
is tested in a child process whose data is lost when the process is replaced.

Raise a floor when coverage goes up. Lowering one needs a written reason here.
`make test-fast` does not measure.

## Measurements

| Date | Python / SQLite | Total | `interagents.py` | `mcp_stdio.py` |
|---|---|---|---|---|
| 2026-12-04, before | 3.11.12 / 3.47.1 | 89.02% | 50.92% | 56.51% |
| 2026-12-04 | 3.11.12 / 3.47.1 | 92.93% | 99.27% | 99.51% |
| 2026-12-04 | 3.11.15 / 3.51.0 | 92.83% | 99.27% | 99.51% |

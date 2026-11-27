# HTTPX Hardening Lab — Baseline Report

- **Repository**: `https://github.com/encode/httpx` (`D:\oss-labs\httpx`)
- **Base Commit**: `e347fb5` (`Fix Python version in publish.yml (#3872)`, HTTPX `0.29.0`)
- **Lab Branch**: `ai-lab/httpx-hardening` (created cleanly from `master`; `master` untouched)
- **Environment**: Windows, CPython `3.12.14` (`venv\Scripts\python.exe`), `httpcore 1.0.9`, `anyio 4.16.0`, `trio 0.31.0`, `idna 3.20`, `pytest 8.4.1`, `mypy 1.17.1`, `ruff 0.12.11`, `coverage 7.10.6`, `click 8.5.1`
- **Recorded At**: 2026-11-27 12:33 (+08:00)

## 1. Static Checks & Formatting Baseline

| Check | Command | Exit Code | Result |
|---|---|---:|---|
| Ruff Format | `venv\Scripts\ruff.exe format httpx tests --diff` | `0` | 60 files already formatted |
| Ruff Lint | `venv\Scripts\ruff.exe check httpx tests` | `0` | All checks passed (1 upstream warning: invalid `# noqa: PIE-786` in `httpx/_transports/asgi.py:171`) |
| Mypy Strict | `venv\Scripts\mypy.exe httpx tests` | `0` | Success: no issues found in 60 source files (`strict = true`, existing `# type: ignore` debt catalogued below) |

## 2. Native Test Suite & Coverage Baseline

- **Command**: `venv\Scripts\coverage.exe run -m pytest -q` + `venv\Scripts\coverage.exe report --show-missing --skip-covered`
- **Test Summary**: **1414 passed, 3 failed, 1 skipped** in `47.36s`
  - Skipped (1): `tests/client/test_auth.py:273` (`netrc files without a password are valid from Python >= 3.11`).
- **Coverage**: `7681` statements, `15` missed (**99%** overall; 57/60 files at 100%).
- **Baseline Failures (Truthful Root-Cause Analysis)**:
  1. `tests/test_multipart.py::test_multipart_encode_files_raises_exception_with_text_mode_file` — **GENUINE UPSTREAM WINDOWS BUG** in `httpx/_multipart.py:162`: `tempfile.TemporaryFile(mode="w")` returns `_TemporaryFileWrapper` wrapping `io.TextIOWrapper` on Windows, which fails `isinstance(fileobj, io.TextIOBase)`. (Causes 1 missed line in `httpx/_multipart.py:163`.)
  2. `tests/test_main.py::test_download` — **Dependency Warning Interaction**: `click 8.5.1` (pulled by `click==8.*`) deprecated `CliRunner.isolated_filesystem()`, promoted to error by `pyproject.toml` `filterwarnings = ["error"]`. (Causes 10 missed lines in `httpx/_main.py` and 4 in `tests/test_main.py`.)
  3. `tests/test_timeouts.py::test_write_timeout[asyncio]` — **Windows ProactorEventLoop Loopback Timing**: `write=1e-6` against local uvicorn `/slow_response` did not raise `WriteTimeout` under Windows `asyncio` (`[trio]` passed).

## 3. Initial Micro-Benchmark Baseline

Measured with CPython 3.12.14 (`venv\Scripts\python.exe`), warmup + 5-round median:

| Benchmark | Baseline (`us/op`) | Baseline (`ops/s`) |
|---|---:|---:|
| `URL(simple)` | `37.168` | `26,905` |
| `URL(idna+escaped)` | `105.104` | `9,514` |
| `URL.copy_with(path)` | `38.079` | `26,261` |
| `Headers.__init__(dict)` | `4.827` | `207,189` |
| `Headers.__contains__` | `1.896` | `527,532` |
| `Headers.__getitem__` | `1.381` | `724,233` |
| `Headers.get_list` | `1.325` | `754,708` |
| `Headers.update` | `12.635` | `79,143` |
| `MultipartStream(256KB)` | `60.988` | `16,397` |
| `ByteChunker(100KB, 4KB)` | `89.642` | `11,156` |
| `LineDecoder(300 lines)` | `15.758` | `63,461` |

## 4. Existing `# type: ignore` Debt Snapshot (`httpx/`)

Known baseline suppressions in `httpx/` to target during typing strictness passes:
- `httpx/_models.py`: lines 274 (`Headers.update`), 1108 (`CookieJar.extract_cookies`), 1140 (`Cookie(**kwargs)`), 1143 (`Cookies.get`), 1205 (`Cookies.update`)
- `httpx/_multipart.py`: line 143 (4-tuple unpack in `FileField.__init__`)
- `httpx/_content.py`: line 127 (`IteratorByteStream(content)`)
- `httpx/_decoders.py`: line 33 (`zstandard = None`)

<div align="center">

<img src="logo.png" alt="logwatch logo" width="110" />

<h1>logwatch</h1>

<p>A zero-dependency, rotation-aware logfile watcher that matches regex patterns and fires webhooks, commands, or desktop alerts.</p>

<p>
  <a href="https://github.com/Hinikaa/logwatch/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/Hinikaa/logwatch/ci.yml?branch=main&style=flat-square&label=CI" alt="CI" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-e0af68?style=flat-square" alt="License: MIT" /></a>
  <img src="https://img.shields.io/badge/python-3.10%2B-7aa2f7?style=flat-square" alt="Python 3.10+" />
  <img src="https://img.shields.io/badge/platform-Linux%20%7C%20macOS-9ece6a?style=flat-square" alt="Linux | macOS" />
</p>

<img src="demo.gif" alt="logwatch demo" />

</div>

## What is logwatch?

A plain `tail` or Python `open()`/`readline()` loop silently stops seeing new lines the moment `logrotate` renames a file or truncates it in place. `logwatch` watches a logfile using only the Python 3 standard library, reopens or rewinds automatically on rotation and truncation, filters lines with repeatable include/exclude regular expressions, rate-limits noisy bursts with `--cooldown`, and triggers HTTP webhooks, shell hooks, or desktop notifications on hit.

## Install

Run directly with Python 3.10+ (no external packages required):

```bash
git clone https://github.com/Hinikaa/logwatch.git
cd logwatch
python3 logwatch.py --help
```

Or install the `logwatch` CLI entrypoint via `pyproject.toml`:

```bash
pip install .
logwatch --version
```

## Quick tour

Match multiple patterns while filtering out noisy healthcheck lines (`--from-start --once` replays existing content and exits cleanly):

```console
$ python3 logwatch.py --from-start --once --pattern ERROR --pattern WARN --exclude healthcheck /tmp/app.log
2026-11-28T11:10:03Z WARN  cache hit ratio dropped to 68%
2026-11-28T11:10:08Z ERROR upstream 502 from billing-api
2026-11-28T11:10:12Z ERROR disk quota at 96% on /var/data
```

Emit newline-delimited JSON with `--cooldown` alert rate limiting (`alerted: false` marks matches suppressed during the cooldown window):

```console
$ python3 logwatch.py --from-start --once --pattern ERROR --cooldown 30 --json /tmp/app.log
{"timestamp": "2026-11-28T11:15:11Z", "file": "/tmp/app.log", "pattern": "ERROR", "line": "2026-11-28T11:10:08Z ERROR upstream 502 from billing-api", "alerted": true}
{"timestamp": "2026-11-28T11:15:11Z", "file": "/tmp/app.log", "pattern": "ERROR", "line": "2026-11-28T11:10:12Z ERROR disk quota at 96% on /var/data", "alerted": false}
```

Tail a live logfile with webhook delivery, desktop notification fallback, and a shell hook:

```bash
python3 logwatch.py /var/log/nginx/error.log '\[error\]' \
  --exclude 'favicon\.ico' \
  --cooldown 60 \
  --webhook https://hooks.example.com/alert \
  --notify \
  --exec "logger -t logwatch '{line}'"
```

Pipe from `stdin` using `-`:

```bash
journalctl -u api -f | logwatch - --pattern ERROR --pattern PANIC --json
```

## Options & reference

```text
usage: logwatch [-h] [-p REGEX] [-x REGEX] [--exec CMD] [--notify]
                [--webhook URL] [--cooldown SEC] [--from-start] [--once]
                [--poll-interval SEC] [--json] [--no-color] [--color] [-V]
                path [pattern]
```

| Option | Description |
| :--- | :--- |
| `path` | Path to logfile, or `-` to read from `stdin`. |
| `pattern` | Optional positional regex (preserved for backward compatibility). |
| `-p`, `--pattern REGEX` | Regex pattern to match. Repeatable; matches if any pattern hits. |
| `-x`, `--exclude REGEX` | Regex pattern to ignore. Repeatable; overrides include matches. |
| `--exec CMD` | Shell command run on alert. `{line}` is substituted; `LOGWATCH_LINE`, `LOGWATCH_FILE`, and `LOGWATCH_PATTERN` are exported. |
| `--notify` | Send a desktop notification (`notify-send` on Linux, `osascript` on macOS, `[notify]` stderr fallback). |
| `--webhook URL` | `POST` a JSON payload (`source`, `file`, `pattern`, `line`, `text`, `timestamp`) to an `http`/`https` URL; falls back to desktop notification if delivery fails. |
| `--cooldown SEC` | Minimum seconds between external alerts (`--exec`, `--notify`, `--webhook`). Default: `0`. |
| `--from-start` | Start reading from byte `0` instead of seeking to `EOF`. |
| `--once` | Read all currently available lines and exit cleanly (`0`) without polling. |
| `--poll-interval SEC` | Poll delay while waiting for appended bytes or rotation. Default: `1.0`. |
| `--json` | Emit one JSON object per match to `stdout`. |
| `--no-color` | Disable ANSI match highlighting (also honors `NO_COLOR`). |
| `--color` | Force ANSI match highlighting unless `--no-color` or `NO_COLOR` is set. |
| `-V`, `--version` | Print version and exit. |

## What logwatch doesn't do

- **No central log shipping or indexing** — it watches one stream per process and triggers local or webhook alerts.
- **No multi-line stacktrace assembly** — matching operates line by line.
- **No persistent offset state across restarts** — restarts begin at `EOF` unless `--from-start` is passed.
- **No kernel `inotify`/`kqueue` dependency** — uses portable `stat()` polling (`--poll-interval`) so it runs identically on Linux and macOS without C extensions.

## How it compares

| Feature | `logwatch` | `tail -F \| grep` | `swatchdog` | `vector` / `promtail` |
| :--- | :---: | :---: | :---: | :---: |
| Dependencies | Python stdlib only | POSIX coreutils | Perl + CPAN modules | Compiled daemon + YAML |
| Rotation & truncation aware | Yes (inode + size) | `tail -F` only | Config-dependent | Yes |
| Include + exclude regex | Repeatable flags | Chained pipes | Config file | Pipeline transforms |
| Alert cooldown rate limit | `--cooldown SEC` | Manual scripting | Threshold config | External Alertmanager |
| Webhook + desktop fallback | Built-in | `xargs` / `curl` | External exec | Sink plugins |
| Structured `--json` stream | Built-in | No | No | Built-in |

## Under the hood

- **Rotation & truncation loop (`follow`)**: tracks the open file descriptor's `st_ino` via `os.fstat()`. When `readline()` hits `EOF`, it polls `os.stat(path)` after `--poll-interval` seconds. If the path is momentarily absent during rotation, it keeps polling; if `st_ino` changed, it reopens from byte `0`; if `st_size < f.tell()`, it seeks back to `0` to handle `copytruncate`.
- **Cooldown rate limiter (`CooldownLimiter`)**: uses `time.monotonic()` so wall-clock adjustments cannot stall or prematurely expire alert windows. Matched lines still stream to `stdout` (with `"alerted": false` in `--json` mode), while external hooks (`--exec`, `--notify`, `--webhook`) fire at most once per window.
- **Zero-dependency HTTP & notifications**: webhooks use `urllib.request` with a 5-second timeout and non-fatal warning on failure, automatically falling back to `desktop_notify()` (`notify-send` -> `osascript` -> `stderr`).

## License

MIT — see [LICENSE](LICENSE).

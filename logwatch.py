#!/usr/bin/env python3
"""Tail a logfile, match regex patterns, and trigger alerts on hit.

Handles log rotation (inode replacement) and in-place truncation (size shrink)
by reopening or rewinding the file descriptor when needed. Stdlib-only.
"""

import argparse
from datetime import datetime, timezone
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

__version__ = "0.2.0"

_ERROR_HINT_RE = re.compile(r"(err|fail|crit|fatal|panic|emerg|alert|exception)", re.IGNORECASE)

ANSI_RESET = "\x1b[0m"
ANSI_DIM = "\x1b[90m"
ANSI_AMBER_BOLD = "\x1b[1;33m"
ANSI_AMBER = "\x1b[33m"
ANSI_RED_BOLD = "\x1b[1;31m"


class CooldownLimiter:
    """Rate-limits alert actions to at most once per cooldown window."""

    def __init__(self, cooldown_sec: float) -> None:
        self.cooldown_sec = cooldown_sec
        self._last_alert: float | None = None
        self.suppressed_count: int = 0

    def allow(self, now: float | None = None) -> bool:
        """Return True if an alert should fire now, otherwise count it as suppressed."""
        if self.cooldown_sec <= 0:
            return True
        current = time.monotonic() if now is None else now
        if self._last_alert is None or (current - self._last_alert) >= self.cooldown_sec:
            self._last_alert = current
            return True
        self.suppressed_count += 1
        return False


def should_use_color(no_color: bool, force_color: bool = False) -> bool:
    """Determine whether ANSI colors should be emitted to stdout."""
    if no_color or os.environ.get("NO_COLOR", "") != "":
        return False
    if force_color or os.environ.get("FORCE_COLOR", "") != "":
        return True
    return sys.stdout.isatty()


def _merge_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not spans:
        return []
    ordered = sorted(spans)
    merged = [ordered[0]]
    for start, end in ordered[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return merged


def format_colored_line(line: str, include_res: list[re.Pattern]) -> str:
    """Render a matched log line with ANSI highlighting on matched spans."""
    spans: list[tuple[int, int]] = []
    is_error = False
    for regex in include_res:
        for match in regex.finditer(line):
            if match.start() < match.end():
                spans.append((match.start(), match.end()))
            if _ERROR_HINT_RE.search(match.group(0)) or _ERROR_HINT_RE.search(regex.pattern):
                is_error = True

    highlight = ANSI_RED_BOLD if is_error else ANSI_AMBER_BOLD
    bullet = f"{highlight}▸{ANSI_RESET}"

    merged = _merge_spans(spans)
    if not merged:
        return f"{bullet} {line}"

    parts = [f"{bullet} "]
    cursor = 0
    for start, end in merged:
        if start > cursor:
            parts.append(line[cursor:start])
        parts.append(f"{highlight}{line[start:end]}{ANSI_RESET}")
        cursor = end
    if cursor < len(line):
        parts.append(line[cursor:])
    return "".join(parts)


def desktop_notify(title: str, message: str) -> bool:
    """Send a desktop notification via notify-send/osascript, or fall back to stderr."""
    if shutil.which("notify-send"):
        res = subprocess.run(["notify-send", title, message], check=False)
        if res.returncode == 0:
            return True
    elif sys.platform == "darwin" and shutil.which("osascript"):
        escaped_msg = message.replace("\\", "\\\\").replace('"', '\\"')
        escaped_title = title.replace("\\", "\\\\").replace('"', '\\"')
        script = f'display notification "{escaped_msg}" with title "{escaped_title}"'
        res = subprocess.run(["osascript", "-e", script], check=False)
        if res.returncode == 0:
            return True

    print(f"[notify] {title}: {message}", file=sys.stderr, flush=True)
    return False


def run_exec(command: str | None, line: str, path: str = "", pattern: str = "") -> None:
    """Run a shell hook command with {line} substituted and metadata in env."""
    if not command:
        return
    env = os.environ.copy()
    env["LOGWATCH_LINE"] = line
    env["LOGWATCH_FILE"] = path
    env["LOGWATCH_PATTERN"] = pattern
    subprocess.run(command.replace("{line}", line), shell=True, check=False, env=env)


def send_webhook(url: str, payload: dict, timeout: float = 5.0) -> bool:
    """POST a JSON alert payload to an HTTP(S) webhook endpoint."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        print(
            f"warning: unsupported webhook scheme '{parsed.scheme}'",
            file=sys.stderr,
            flush=True,
        )
        return False

    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "User-Agent": f"logwatch/{__version__}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except (urllib.error.URLError, OSError, ValueError) as exc:
        print(f"warning: webhook failed: {exc}", file=sys.stderr, flush=True)
        return False


def match_line(
    line: str,
    include_res: list[re.Pattern],
    exclude_res: list[re.Pattern],
) -> re.Pattern | None:
    """Return the first matching include pattern unless excluded, else None."""
    for regex in exclude_res:
        if regex.search(line):
            return None
    for regex in include_res:
        if regex.search(line):
            return regex
    return None


def follow(
    path: str,
    poll_interval: float,
    from_start: bool = False,
    once: bool = False,
):
    """Yield lines from a logfile, handling rotation (inode change) and truncation."""
    if path == "-":
        for raw in sys.stdin:
            yield raw.rstrip("\r\n")
        return

    f = open(path, encoding="utf-8", errors="replace")
    try:
        if not from_start:
            f.seek(0, os.SEEK_END)
        inode = os.fstat(f.fileno()).st_ino

        while True:
            line = f.readline()
            if line:
                yield line.rstrip("\r\n")
                continue

            if once:
                break

            time.sleep(poll_interval)

            try:
                st = os.stat(path)
            except FileNotFoundError:
                continue  # File momentarily missing during rotation; keep polling.

            if st.st_ino != inode:
                try:
                    new_f = open(path, encoding="utf-8", errors="replace")
                except FileNotFoundError:
                    continue
                f.close()
                f = new_f
                inode = os.fstat(f.fileno()).st_ino
                continue

            if st.st_size < f.tell():
                f.seek(0)  # Truncated in place.
    finally:
        f.close()


def build_parser() -> argparse.ArgumentParser:
    """Construct the CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="logwatch",
        description="Tail a logfile, match regex patterns, and trigger alerts on hit.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  logwatch /var/log/nginx/error.log '\\[error\\]' --notify\n"
            "  logwatch app.log --pattern ERROR --pattern WARN --exclude healthcheck\n"
            "  logwatch app.log --from-start --once --pattern ERROR --json\n"
            "  logwatch app.log ERROR --cooldown 30 --webhook https://hooks.example.com/alert"
        ),
    )
    parser.add_argument("path", help="path to logfile, or '-' for stdin")
    parser.add_argument(
        "pattern",
        nargs="?",
        default=None,
        help="positional regex pattern (backward-compatible with --pattern)",
    )
    parser.add_argument(
        "-p",
        "--pattern",
        dest="patterns",
        action="append",
        default=[],
        metavar="REGEX",
        help="regex pattern to match (repeatable)",
    )
    parser.add_argument(
        "-x",
        "--exclude",
        dest="excludes",
        action="append",
        default=[],
        metavar="REGEX",
        help="regex pattern to exclude from matches (repeatable)",
    )
    parser.add_argument(
        "--exec",
        dest="exec_command",
        metavar="CMD",
        help="shell command to run on match; {line} is substituted",
    )
    parser.add_argument(
        "--notify",
        action="store_true",
        help="fire a desktop notification on alert (falls back to stderr if unavailable)",
    )
    parser.add_argument(
        "--webhook",
        metavar="URL",
        help="POST JSON alert payload to URL on alert (falls back to desktop notification on failure)",
    )
    parser.add_argument(
        "--cooldown",
        type=float,
        default=0.0,
        metavar="SEC",
        help="minimum seconds between external alerts (default: 0)",
    )
    parser.add_argument(
        "--from-start",
        action="store_true",
        help="start reading from the beginning of the file instead of EOF",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="read available lines and exit cleanly instead of polling",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=1.0,
        metavar="SEC",
        help="polling interval in seconds while waiting for new lines (default: 1.0)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="emit matches as newline-delimited JSON objects",
    )
    parser.add_argument(
        "--no-color",
        action="store_true",
        help="disable ANSI colors in output (also respects NO_COLOR)",
    )
    parser.add_argument(
        "--color",
        action="store_true",
        help="force ANSI colors in output unless NO_COLOR or --no-color is set",
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return parser


def _compile_patterns(raw_patterns: list[str], label: str) -> list[re.Pattern]:
    compiled = []
    for raw in raw_patterns:
        try:
            compiled.append(re.compile(raw))
        except re.error as exc:
            raise ValueError(f"invalid {label} regex '{raw}': {exc}") from exc
    return compiled


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = build_parser()
    args = parser.parse_args(argv)

    raw_patterns: list[str] = []
    if args.pattern is not None:
        raw_patterns.append(args.pattern)
    raw_patterns.extend(args.patterns)

    if not raw_patterns:
        parser.error("at least one pattern is required (positional pattern or --pattern REGEX)")

    if args.poll_interval < 0:
        parser.error("--poll-interval must be >= 0")
    if args.cooldown < 0:
        parser.error("--cooldown must be >= 0")

    if args.path != "-" and not os.path.exists(args.path):
        print(f"error: '{args.path}' does not exist", file=sys.stderr)
        return 1

    try:
        include_res = _compile_patterns(raw_patterns, "pattern")
        exclude_res = _compile_patterns(args.excludes, "exclude")
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    use_color = should_use_color(args.no_color, args.color)
    limiter = CooldownLimiter(args.cooldown)
    source_name = "stdin" if args.path == "-" else os.path.basename(args.path)

    # Ensure SIGTERM exits cleanly (e.g. in subprocess runs) when on the main thread.
    def _handle_sigterm(_signum, _frame):
        raise KeyboardInterrupt

    prev_sigterm = None
    try:
        prev_sigterm = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, _handle_sigterm)
    except ValueError:
        prev_sigterm = None

    try:
        for line in follow(
            args.path,
            args.poll_interval,
            from_start=args.from_start,
            once=args.once,
        ):
            matched = match_line(line, include_res, exclude_res)
            if matched is None:
                continue

            alerted = limiter.allow()
            timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

            if args.json:
                event = {
                    "timestamp": timestamp,
                    "file": args.path,
                    "pattern": matched.pattern,
                    "line": line,
                    "alerted": alerted,
                }
                print(json.dumps(event), flush=True)
            elif use_color:
                print(format_colored_line(line, include_res), flush=True)
            else:
                print(line, flush=True)

            if not alerted:
                continue

            title = f"logwatch: {source_name}"
            if args.notify:
                desktop_notify(title, line)

            if args.webhook:
                payload = {
                    "source": "logwatch",
                    "file": args.path,
                    "pattern": matched.pattern,
                    "line": line,
                    "text": f"[{title}] {line}",
                    "timestamp": timestamp,
                }
                ok = send_webhook(args.webhook, payload)
                if not ok and not args.notify:
                    desktop_notify(f"{title} (webhook fallback)", line)

            run_exec(args.exec_command, line, path=args.path, pattern=matched.pattern)
    except KeyboardInterrupt:
        pass
    finally:
        if prev_sigterm is not None:
            signal.signal(signal.SIGTERM, prev_sigterm)

    return 0


if __name__ == "__main__":
    sys.exit(main())

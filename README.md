# logwatch

Tail a logfile, match a regex, run a command and/or fire a desktop
notification on hit.

## Overview

Handles log rotation properly: if the file is truncated in place or
replaced (the `rename old, create new` pattern `logrotate` uses), a plain
`open()`/`readline()` loop silently stops seeing new lines the moment that
happens. This detects both cases (inode change, size shrink) and reopens.

## Usage

```
python3 logwatch.py <path> <regex> [--exec 'command with {line}'] [--notify]
```

## Example

```
python3 logwatch.py /var/log/nginx/error.log '\[error\]' \
  --exec "curl -X POST https://hooks.example.com/alert -d '{line}'" \
  --notify
```

`{line}` in `--exec` is substituted with the full matched line before the
command runs through the shell.

## Notes

- Starts reading from the end of the file (like `tail -f`), not from the
  beginning -- it watches for new lines, it doesn't replay history.
- Polling-based (default 1s, `--poll-interval` to change it), not
  `inotify`-based. Simpler, portable, and a 1-second delay is fine for log
  alerting; add an `inotify` backend if you need sub-second reaction time.

## License

MIT, see `LICENSE`.

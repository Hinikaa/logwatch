#!/usr/bin/env python3
"""Tail a logfile, match a regex, run a command and/or desktop-notify on hit.

Handles log rotation (truncation or file replacement) by re-opening the
file when its size shrinks or its inode changes -- a plain `open()` and
`readline()` loop silently stops seeing new lines the moment logrotate
does its job.
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
import time


def desktop_notify(title, message):
    if not shutil.which("notify-send"):
        return
    subprocess.run(["notify-send", title, message], check=False)


def run_exec(command, line):
    if not command:
        return
    subprocess.run(command.format(line=line), shell=True, check=False)


def follow(path, poll_interval):
    """Yields new lines as they're appended, handling truncation/rotation."""
    f = open(path)
    f.seek(0, os.SEEK_END)
    inode = os.fstat(f.fileno()).st_ino

    while True:
        line = f.readline()
        if line:
            yield line.rstrip("\n")
            continue

        time.sleep(poll_interval)

        try:
            current_inode = os.stat(path).st_ino
            current_size = os.stat(path).st_size
        except FileNotFoundError:
            continue  # file momentarily missing during rotation, keep polling

        if current_inode != inode:
            f.close()
            f = open(path)
            inode = current_inode
            continue

        if current_size < f.tell():
            f.seek(0)  # truncated in place


def main(argv=None):
    parser = argparse.ArgumentParser(description="Tail a logfile and act on lines matching a regex.")
    parser.add_argument("path")
    parser.add_argument("pattern")
    parser.add_argument("--exec", dest="exec_command", help="shell command to run on match, {line} is substituted")
    parser.add_argument("--notify", action="store_true", help="fire a desktop notification on match")
    parser.add_argument("--poll-interval", type=float, default=1.0)
    args = parser.parse_args(argv)

    if not os.path.exists(args.path):
        print(f"error: '{args.path}' does not exist", file=sys.stderr)
        return 1

    regex = re.compile(args.pattern)

    try:
        for line in follow(args.path, args.poll_interval):
            if regex.search(line):
                print(line)
                if args.notify:
                    desktop_notify(f"logwatch: {os.path.basename(args.path)}", line)
                run_exec(args.exec_command, line)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())

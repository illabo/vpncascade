"""Archive Beryl's network events and saved kernel oops over pinned SSH."""
from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import subprocess
import sys


# Include a short backlog after an interruption. Original router timestamps
# distinguish replayed lines from the Pi's local receipt time.
REMOTE = """
echo "BOOT $(cat /proc/sys/kernel/random/boot_id) $(cut -d' ' -f1 /proc/uptime)"
# Dropbear starts before S99gl_crash_log has finished extracting pstore.
while [ ! -s /var/log/crash_log ] && [ "$(cut -d. -f1 /proc/uptime)" -lt 90 ]; do
    sleep 2
done
if [ -s /var/log/crash_log ]; then
    echo "SAVED $(sha256sum /var/log/crash_log | cut -d' ' -f1)"
    head -c 65536 /var/log/crash_log
    echo
fi
echo STREAM
exec logread -f -l 256
"""
EVENT = re.compile(
    r"kernel: .*?(?:sta0:|mt7\d|SYN_FLOOD|Oops|BUG:|WARNING:|Call trace:|"
    r"panic|watchdog|out of memory|oom-kill|segfault|rcu_|hung task|NETDEV)"
    r"|wpa_supplicant\[\d+\]: sta0: CTRL-EVENT-(?:CONNECTED|DISCONNECTED|BEACON-LOSS)"
    r"|netifd: .*?(?:sta0|wwan).*?(?:link|is now|connectivity|lease of)"
    r"|gl-repeater\[\d+\]: .*?(?:disconnected|connected to|recover)"
    r"|firewall: Reloading firewall|fleet-(?:watch|uplink|log-test): "
)
SENSITIVE = re.compile(r"password|passwd|secret|token|private.key|psk|://|authorization|key=", re.I)


def sanitize(line: str) -> str:
    if SENSITIVE.search(line):
        return ""
    line = re.sub(r"\b(?:MAC|DST|SPT)=[^ ]+", "", line)
    line = re.sub(r"(?:[a-fA-F0-9]{2}:){5}[a-fA-F0-9]{2}", "[mac]", line)
    return "".join(ch for ch in line if ch.isprintable())[:2048]


def writer(path: Path, size: int, backups: int) -> logging.Logger:
    logger = logging.Logger(path.name)
    handler = RotatingFileHandler(path, maxBytes=size, backupCount=backups, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%dT%H:%M:%S%z"))
    logger.addHandler(handler)
    return logger


def collect(lines, directory: Path) -> None:
    events = writer(directory / "events.log", 4 * 1024**2, 4)
    crashes = writer(directory / "crashes.log", 256 * 1024, 3)
    stamp = directory / "last-crash"
    digest = None
    crash = []
    streaming = False
    try:
        for raw in lines:
            line = raw.rstrip()
            if streaming:
                if EVENT.search(line) and (clean := sanitize(line)):
                    events.info(clean)
            elif line == "STREAM":
                if digest and (not stamp.exists() or stamp.read_text() != digest):
                    crashes.info("Saved router crash %s\n%s", digest, "\n".join(crash))
                    stamp.write_text(digest)
                streaming = True
            elif re.fullmatch(r"SAVED [0-9a-f]{64}", line):
                digest = line.split()[1]
            elif digest:
                if clean := sanitize(line):
                    crash.append(clean)
            elif re.fullmatch(r"BOOT [0-9a-f-]{36} [0-9.]+", line):
                events.info("SSH connected %s", line)
    finally:
        for logger in (events, crashes):
            for handler in logger.handlers:
                handler.close()


if __name__ == "__main__":
    os.umask(0o077)
    with subprocess.Popen(
        ["ssh", "-nT", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes",
         "-oConnectTimeout=8", "-oServerAliveInterval=15", "-oServerAliveCountMax=3",
         sys.argv[1], REMOTE], stdout=subprocess.PIPE, text=True, errors="replace"
    ) as connection:
        try:
            collect(connection.stdout, Path(os.environ["LOGS_DIRECTORY"]))
        finally:
            connection.terminate()

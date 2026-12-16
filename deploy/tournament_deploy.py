#!/usr/bin/python3 -I
"""Root-owned forced deployment command. Never import or execute the uploaded file here."""
import fcntl
import hashlib
import http.client
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

APP = Path("/opt/vk-cup-test/app/server.py")
BACKUPS = Path("/opt/vk-cup-test/backend-releases")
UNIT = "vk-cup-test.service"
LIMIT = 256 * 1024


def receive(stream):
    head = re.fullmatch(rb"([0-9a-f]{40}) ([0-9a-f]{64})\n", stream.readline(108))
    if not head:
        raise ValueError("Invalid deployment header")
    data = stream.read(LIMIT + 1)
    if not 0 < len(data) <= LIMIT or hashlib.sha256(data).hexdigest().encode() != head[2]:
        raise ValueError("Invalid server size or checksum")
    return head[1].decode(), data


def replace(path, data, mode):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(data)
        tmp.flush()
        os.fsync(tmp.fileno())
        os.fchmod(tmp.fileno(), mode)
    os.replace(tmp.name, path)


def service_pid():
    pid = int(subprocess.check_output(
        ["/usr/bin/systemctl", "show", "-p", "MainPID", "--value", UNIT]
    ))
    if pid <= 0:
        raise RuntimeError("Tournament service is not running")
    return pid


def verify():
    pid = None
    for _ in range(3):
        time.sleep(1)
        current = service_pid()
        if pid and current != pid:
            raise RuntimeError("Unstable tournament process")
        pid = current
        for path, status in [("/health", 200), ("/state", 403)]:
            conn = http.client.HTTPConnection("127.0.0.1", 18764, timeout=3)
            try:
                conn.request("GET", path)
                res = conn.getresponse()
                if res.status != status or (status == 200 and
                        json.loads(res.read(256)) != {"ready": True}):
                    raise RuntimeError("Tournament smoke check failed")
            finally:
                conn.close()


def restart():
    subprocess.run(["/usr/bin/systemctl", "restart", UNIT], check=True, timeout=45)
    verify()


def deploy(sha, data):
    previous = APP.read_bytes()
    backup = Path(tempfile.mkdtemp(dir=BACKUPS, prefix=sha[:12] + "-"))
    (backup / "server.py").write_bytes(previous)
    # Access SQLite only under the service identity. Do not copy a live DB file.
    with (backup / "cup.sqlite").open("xb") as out:
        # DynamicUser exposes StateDirectory only inside this mount namespace.
        subprocess.run(["/usr/bin/nsenter", "-t", str(service_pid()), "-m", "--",
                        "/usr/sbin/runuser", "-u", "vk-cup-test", "--",
                        "/usr/bin/python3", "-I", "-c", """
import sqlite3, sys
source = sqlite3.connect('file:/var/lib/vk-cup-test/cup.sqlite?mode=ro', uri=True)
copy = sqlite3.connect(':memory:')
source.backup(copy)
if copy.execute('pragma integrity_check').fetchone() != ('ok',):
    raise RuntimeError('Database backup failed')
sys.stdout.buffer.write(copy.serialize())
"""], check=True, stdout=out, timeout=30)
    if not (backup / "cup.sqlite").stat().st_size:
        raise RuntimeError("Empty backup")
    try:
        replace(APP, data, 0o644)
        restart()
        if APP.read_bytes() != data:
            raise RuntimeError("Unexpected server checksum")
        replace(BACKUPS / "current", (sha + "\n").encode(), 0o600)
    except BaseException:
        replace(APP, previous, 0o644)
        restart()
        raise
    print("Verified tournament backend", sha, hashlib.sha256(data).hexdigest())


if __name__ == "__main__":
    os.umask(0o077)
    signal.alarm(40)
    release = receive(sys.stdin.buffer)
    signal.alarm(0)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    with (BACKUPS / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        deploy(*release)

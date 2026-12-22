"""Upload of the data to wedevplay.com/data over SFTP, shared by the weather and the spot price job.

Settings come from env: SFTP_USER, SFTP_PASS or SFTP_KEY (private key as text), optional SFTP_HOST, SFTP_PORT
and SFTP_DIR. The host moved to the VEDOS platform in December 2026; the old FTP still accepts uploads, but to
a server nobody visits. So every run also checks with verify_live() that the public site really got the data.
"""
from __future__ import annotations

import base64
import io
import os
import posixpath
import stat
import sys
import time
import urllib.request
from pathlib import Path

import paramiko

HOST = "sftp.vedos.hosting"
HOST_KEY = "AAAAC3NzaC1lZDI1NTE5AAAAIJ2gP22QWdAvtCzhQKjUCZqq0PCFU/8gly82I4DxosoB"  # ssh-ed25519
PUBLIC_URL = "https://wedevplay.com/data/"
# seconds before each next attempt to connect: the host sometimes does not answer for a while
CONNECT_WAITS = (10, 20, 30, 45)
# an account limited to the data folder starts in it, any other one in its home
DIRS = (".", "www/domains/wedevplay.com/data", "domains/wedevplay.com/data")


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


class Remote:
    def __init__(self):
        self.base = os.environ.get("SFTP_DIR") or None
        self._dirs: set[str] = set()
        self.ssh = None
        self.connect()

    def connect(self):
        """(Re)open the connection. The host drops idle connections (minutes of processing between uploads)."""
        self.close()
        for wait in (*CONNECT_WAITS, None):
            try:
                self._open()
                break
            except (paramiko.BadHostKeyException, paramiko.AuthenticationException):
                raise  # a foreign server or a wrong key: another attempt cannot help
            except (OSError, EOFError, paramiko.SSHException) as e:
                self.close()
                if wait is None:
                    raise
                log(f"sftp connect failed ({type(e).__name__}: {e}), next attempt in {wait} s")
                time.sleep(wait)
        if self.base is None:
            self.base = next((d for d in DIRS if self._exists(f"{d}/manifest.json")), None)
            if self.base is None:
                raise SystemExit("SFTP: the data folder (with manifest.json) was not found, set SFTP_DIR")
            log("sftp data folder:", self.base, "(account limited to it)" if self.base == "." else "(account reaches more than the data!)")

    def _open(self):
        host, port = os.environ.get("SFTP_HOST") or HOST, int(os.environ.get("SFTP_PORT") or 22)
        ssh = paramiko.SSHClient()
        name = host if port == 22 else f"[{host}]:{port}"
        key = os.environ.get("SFTP_HOST_KEY") or HOST_KEY
        ssh.get_host_keys().add(name, "ssh-ed25519", paramiko.Ed25519Key(data=base64.b64decode(key)))  # any other key is refused
        login = {"password": os.environ.get("SFTP_PASS") or None}
        if os.environ.get("SFTP_KEY"):
            login = {"pkey": paramiko.Ed25519Key.from_private_key(io.StringIO(os.environ["SFTP_KEY"].strip() + "\n"))}
        self.ssh = ssh  # closed by connect() when anything below fails
        ssh.connect(host, port, os.environ["SFTP_USER"], look_for_keys=False, allow_agent=False, timeout=20, banner_timeout=30, auth_timeout=30, **login)
        ssh.get_transport().set_keepalive(30)
        self.sftp = ssh.open_sftp()
        self.sftp.get_channel().settimeout(120)

    def _exists(self, path: str) -> bool:
        try:
            self.sftp.stat(path)
            return True
        except FileNotFoundError:
            return False

    def _path(self, rel: str) -> str:
        return posixpath.join(self.base, rel)

    def ensure(self):
        """Reconnect when the server has closed the idle connection."""
        try:
            self.sftp.stat(self.base)
        except Exception:  # noqa: BLE001
            log("sftp reconnect")
            self.connect()

    def read(self, rel: str) -> bytes | None:
        """None only when the file does not exist: a failed read must not look like an empty server."""
        try:
            with self.sftp.open(self._path(rel), "rb") as f:
                return f.read()
        except FileNotFoundError:
            return None

    def _mkdirs(self, rel_dir: str):
        path = self.base
        for part in [p for p in rel_dir.split("/") if p]:
            path += "/" + part
            if path not in self._dirs:
                if not self._exists(path):
                    self.sftp.mkdir(path)
                self._dirs.add(path)

    def put(self, local: Path, rel: str):
        self.put_bytes(Path(local).read_bytes(), rel)

    def put_bytes(self, body: bytes, rel: str):
        for attempt in range(3):
            try:
                self._put(body, rel)
                return
            except Exception as e:  # noqa: BLE001
                if attempt == 2:
                    raise
                log("sftp retry", rel, type(e).__name__)
                time.sleep(3)
                self.connect()

    def _put(self, body: bytes, rel: str):
        self._mkdirs(posixpath.dirname(rel))
        path, tmp = self._path(rel), self._path(rel) + ".part"
        self.sftp.putfo(io.BytesIO(body), tmp, file_size=len(body))  # checks the size afterwards
        # rename over the old file, so the app never sees a moment without manifest.json;
        # only when the host refuses to overwrite, delete and rename (short gap, the app retries)
        try:
            self.sftp.posix_rename(tmp, path)
        except OSError:
            self.delete(rel)
            self.sftp.rename(tmp, path)

    def listdir(self, rel: str) -> list[str]:
        try:
            return self.sftp.listdir(self._path(rel))
        except OSError:
            return []

    def rmtree(self, rel: str):
        try:
            for a in self.sftp.listdir_attr(self._path(rel)):
                child = f"{rel}/{a.filename}"
                if stat.S_ISDIR(a.st_mode):
                    self.rmtree(child)
                else:
                    self.delete(child)
            self.sftp.rmdir(self._path(rel))
        except OSError:
            pass

    def delete(self, rel: str):
        try:
            self.sftp.remove(self._path(rel))
        except OSError:
            pass

    def close(self):
        if self.ssh:
            self.ssh.close()
            self.ssh = None


def verify_live(rel: str, body: bytes, tries: int = 6, wait: int = 10):
    """Fails the job when the public address does not serve what was uploaded (a wrong server, a stuck cache)."""
    url = (os.environ.get("PUBLIC_URL") or PUBLIC_URL) + rel
    seen = ""
    for i in range(tries):
        if i:
            time.sleep(wait)
        try:
            req = urllib.request.Request(f"{url}?v={int(time.time())}", headers={"User-Agent": "weathermap-data", "Cache-Control": "no-cache"})
            with urllib.request.urlopen(req, timeout=30) as r:
                if r.read() == body:
                    log("live site checked:", rel)
                    return
            seen = "different content"
        except Exception as e:  # noqa: BLE001
            seen = f"{type(e).__name__}: {e}"
    sys.exit(f"UPLOADED, BUT NOT LIVE: {url} ({seen})")

"""Private, origin-specific POSIX storage shared by CLI invocations."""

import fcntl
import hashlib
import json
import os
import tempfile
from contextlib import contextmanager
from http.cookiejar import LWPCookieJar


@contextmanager
def origin_state(directory, origin):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink() or directory.stat().st_mode & 0o077:
        raise PermissionError("private directory required")
    prefix = hashlib.sha256(origin.encode()).hexdigest()
    with (directory / (prefix + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield OriginState(directory, prefix)


class OriginState:
    def __init__(self, directory, prefix):
        self.path = directory / (prefix + ".json")
        self.jar = LWPCookieJar(str(directory / (prefix + ".cookies")))
        self.values = json.loads(self.path.read_text()) if self.path.exists() else {}

    @contextmanager
    def atomic(self, destination):
        fd, name = tempfile.mkstemp(dir=self.path.parent)
        os.close(fd)
        try:
            yield name
            os.replace(name, destination)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def update(self, **values):
        self.values.update(values)
        with self.atomic(self.path) as temp, open(temp, "w") as out:
            json.dump(self.values, out)

    def load_cookies(self, names, host):
        if os.path.exists(self.jar.filename):
            self.jar.load(ignore_discard=True)
        self.filter_cookies(names, host)

    def filter_cookies(self, names, host):
        for cookie in list(self.jar):
            if (
                cookie.name not in names
                or cookie.name.lower().startswith(("cf_", "__cf"))
                or cookie.domain_specified
                or cookie.domain != host
                or cookie.is_expired()
            ):
                self.jar.clear(cookie.domain, cookie.path, cookie.name)

    def save_cookies(self):
        with self.atomic(self.jar.filename) as temp:
            self.jar.save(temp, ignore_discard=True)

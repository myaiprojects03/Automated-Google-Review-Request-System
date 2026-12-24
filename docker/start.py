"""Container start: make /data writable, drop root, run the web server.

Hosts often attach persistent storage owned by root, which an unprivileged user
cannot write to. So this starts as root only long enough to hand /data over.
"""

import os
import pwd

USER = "appuser"
DATA = "/data"


def drop_root() -> None:
    account = pwd.getpwnam(USER)
    for folder, _subfolders, files in os.walk(DATA):
        os.chown(folder, account.pw_uid, account.pw_gid)
        for name in files:
            os.chown(os.path.join(folder, name), account.pw_uid, account.pw_gid, follow_symlinks=False)
    os.initgroups(USER, account.pw_gid)
    os.setgid(account.pw_gid)
    os.setuid(account.pw_uid)
    os.environ["HOME"] = account.pw_dir


if os.getuid() == 0:
    drop_root()

os.execvp(
    "uvicorn",
    [
        "uvicorn",
        "app.main:app",
        "--host", "0.0.0.0",
        "--port", os.environ.get("PORT", "8000"),
        # The app reads the visitor's address itself (TRUSTED_PROXY_HOPS).
        "--no-proxy-headers",
    ],
)

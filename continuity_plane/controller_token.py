"""Controller lease credentials at the CLI boundary."""

import argparse
import os
from pathlib import Path
import stat
import sys


TOKEN_ENV = "CONTINUITY_CONTROLLER_TOKEN"
REEXEC_ENV = "CONTINUITY_QUEUE_REEXEC"
NOTICE = f"Controller tokens in process arguments are unsafe; use --controller-token-file PATH or {TOKEN_ENV}."


def add_controller_token(parser, legacy="--controller-token"):
    parser.add_argument(legacy, help=argparse.SUPPRESS)
    parser.add_argument(
        "--controller-token-file", metavar="PATH",
        help=f"Private lease token file (owner only, chmod 600); overrides {TOKEN_ENV}",
    )


def read_token_file(path, *, project_default=False):
    if not path:
        raise ValueError("controller token file path is empty")
    try:
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
        if not project_default:
            flags |= getattr(os, "O_NOFOLLOW", 0)
        if not stat.S_ISREG(os.stat(path, follow_symlinks=project_default).st_mode):
            raise ValueError("controller token file must be a regular file, not a symlink")
        with os.fdopen(os.open(path, flags), "r", encoding="utf-8") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or (
                hasattr(os, "getuid") and info.st_uid != os.getuid()
            ):
                raise ValueError("controller token file has unsafe permissions or owner; use your own regular file (chmod 600)")
            contents = stream.read(1025)
    except FileNotFoundError:
        if project_default:
            return None
        raise ValueError("controller token file not found") from None
    except (OSError, UnicodeError):
        raise ValueError("controller token file is unreadable") from None
    token = contents.strip()
    if project_default and not token:
        return None
    if not token or len(contents) > 1024 or "\x00" in token:
        raise ValueError("controller token file is empty or invalid")
    return token


def _restart_queue(token):
    if os.environ.get(REEXEC_ENV) or not token:
        raise ValueError(NOTICE)
    words = iter(sys.argv[1:])
    clean = [sys.executable, "-P", "-m", "continuity_plane.cli"]
    for word in words:
        if word == "--controller-token":
            next(words)
        elif not word.startswith("--controller-token="):
            clean.append(word)
    # -P and our own package first: never import from the directory the queue was started in.
    root = str(Path(__file__).resolve().parent.parent)
    rest = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p and p != root]
    os.execve(sys.executable, clean, {
        **os.environ, "PYTHONPATH": os.pathsep.join([root, *rest]), TOKEN_ENV: token, REEXEC_ENV: "1",
    })


def resolve_cli_token(args, supplied=None, *, process_cli=False):
    if not hasattr(args, "controller_token_file"):
        return None
    dest = "controller_token" if hasattr(args, "controller_token") else "token"
    legacy = getattr(args, dest)
    if legacy is not None and sys.stderr.isatty():
        print(NOTICE, file=sys.stderr)
    path = args.controller_token_file
    token = read_token_file(path) if path is not None else legacy or supplied
    if token is None and getattr(args, "controller_action", None) != "acquire":
        token = os.getenv(TOKEN_ENV) or None
    if process_cli and getattr(args, "queue_action", None) == "run" and args.watch:
        if legacy is not None:
            _restart_queue(token)
        os.environ.pop(REEXEC_ENV, None)
    setattr(args, dest, token)
    return token

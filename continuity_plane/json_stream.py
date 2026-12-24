"""Bounded-memory readers for JSON object and array documents."""

from __future__ import annotations

import json
import mmap
import os
import tempfile
from pathlib import Path


class JSONStream:
    def __init__(self, path, *, chunk_size=65536):
        self.path = Path(path)
        self.stream = self.path.open("r", encoding="utf-8")
        self.chunk_size = chunk_size
        self.buffer = ""
        self.position = 0
        self.eof = False
        self.decoder = json.JSONDecoder()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.stream.close()

    def _fill(self):
        tail = self.buffer[self.position :]
        chunk = self.stream.read(self.chunk_size)
        self.buffer = tail + chunk
        self.position = 0
        if not chunk:
            self.eof = True
        return bool(chunk)

    def _space(self):
        while True:
            while self.position < len(self.buffer) and self.buffer[self.position].isspace():
                self.position += 1
            if self.position < len(self.buffer) or self.eof:
                return
            self._fill()

    def _peek(self):
        self._space()
        return self.buffer[self.position] if self.position < len(self.buffer) else ""

    def _take(self, expected=None):
        value = self._peek()
        if not value or (expected is not None and value != expected):
            raise ValueError(f"invalid JSON in {self.path}")
        self.position += 1
        return value

    def is_blank(self) -> bool:
        """True when nothing but whitespace is left to read."""
        return not self._peek()

    def read_value(self):
        self._space()
        while True:
            try:
                value, end = self.decoder.raw_decode(self.buffer, self.position)
            except json.JSONDecodeError as exc:
                if not self._fill():
                    raise ValueError(f"invalid JSON in {self.path}") from exc
            else:
                # A number may go on in the next chunk: "1" or "1." of 1.5.
                if (
                    not self.eof
                    and self.buffer[self.position] in "-0123456789"
                    and not self.buffer[end:].strip("0123456789.eE+-")
                ):
                    self._fill()
                    continue
                self.position = end
                return value

    def skip_value(self):
        value = self._peek()
        if value == "{":
            for _ in self.object_keys():
                self.skip_value()
            return
        if value == "[":
            self._take("[")
            if self._peek() == "]":
                self._take("]")
                return
            while True:
                self.skip_value()
                separator = self._take()
                if separator == "]":
                    return
                if separator != ",":
                    raise ValueError(f"invalid JSON in {self.path}")
            return
        self.read_value()

    def object_keys(self):
        self._take("{")
        if self._peek() == "}":
            self._take("}")
            return
        while True:
            key = self.read_value()
            if not isinstance(key, str):
                raise ValueError(f"invalid JSON object key in {self.path}")
            self._take(":")
            yield key
            separator = self._take()
            if separator == "}":
                return
            if separator != ",":
                raise ValueError(f"invalid JSON in {self.path}")

    def array_values(self):
        self._take("[")
        if self._peek() == "]":
            self._take("]")
            return
        while True:
            yield self.read_value()
            separator = self._take()
            if separator == "]":
                return
            if separator != ",":
                raise ValueError(f"invalid JSON in {self.path}")

    def finish(self):
        self._space()
        if self.position < len(self.buffer) or not self.eof:
            raise ValueError(f"trailing data in {self.path}")


def object_member(path, member):
    path = Path(path)
    try:
        with path.open("rb") as stream:
            if os.fstat(stream.fileno()).st_size:
                with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as mapped:
                    pattern = b"\n  " + json.dumps(member, ensure_ascii=False).encode("utf-8") + b":"
                    position = mapped.find(pattern)
                    if position >= 0:
                        start = position + len(pattern)
                        while start < len(mapped) and mapped[start] in b" \t\r\n":
                            start += 1
                        end = _json_value_end(mapped, start)
                        if end >= 0:
                            return json.loads(mapped[start:end])
                    elif _uses_two_space_object_indentation(mapped):
                        return None
    except (OSError, ValueError, UnicodeError):
        pass
    with JSONStream(path) as document:
        found = None
        for key in document.object_keys():
            if key == member:
                found = document.read_value()
            else:
                document.skip_value()
        document.finish()
    return found


def object_rows(path):
    """Yield each member of a top-level object without holding the others."""
    with JSONStream(path) as document:
        for key in document.object_keys():
            yield key, document.read_value()
        document.finish()


def latest_object_with_member(path, member, value, rank_fields):
    """Find the latest matching object row without decoding unrelated rows."""
    path = Path(path)
    try:
        with path.open("rb") as stream:
            if not os.fstat(stream.fileno()).st_size:
                return True, None
            with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as mapped:
                if not _uses_two_space_object_indentation(mapped):
                    return False, None
                needle = (
                    json.dumps(member, ensure_ascii=False).encode("utf-8")
                    + b": "
                    + json.dumps(value, ensure_ascii=False).encode("utf-8")
                )
                latest = None
                latest_rank = ""
                position = 0
                while True:
                    match = mapped.find(needle, position)
                    if match < 0:
                        return True, latest
                    key_start = mapped.rfind(b'\n  "', 0, match)
                    if key_start < 0:
                        return False, None
                    colon = mapped.find(b":", key_start, match)
                    if colon < 0:
                        return False, None
                    record_start = colon + 1
                    while record_start < match and mapped[record_start] in b" \t\r\n":
                        record_start += 1
                    if record_start >= match or mapped[record_start] != 123:
                        return False, None
                    record_end = _json_value_end(mapped, record_start)
                    if record_end < 0:
                        return False, None
                    try:
                        row = json.loads(mapped[record_start:record_end])
                    except (ValueError, UnicodeError):
                        return False, None
                    if isinstance(row, dict) and row.get(member) == value:
                        rank = str(
                            next(
                                (row.get(field) for field in rank_fields if row.get(field)),
                                "",
                            )
                            or ""
                        )
                        if latest is None or rank >= latest_rank:
                            latest = row
                            latest_rank = rank
                    position = match + len(needle)
    except (OSError, ValueError, UnicodeError):
        return False, None


def replace_object_member(path, member, value):
    path = Path(path)
    try:
        with path.open("rb") as stream:
            if not os.fstat(stream.fileno()).st_size:
                return False
            with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as mapped:
                pattern = b"\n  " + json.dumps(member, ensure_ascii=False).encode("utf-8") + b":"
                start = mapped.find(pattern)
                if start < 0 or mapped.find(pattern, start + len(pattern)) >= 0:
                    return False
                start += len(pattern)
                while start < len(mapped) and mapped[start] in b" \t\r\n":
                    start += 1
                end = _json_value_end(mapped, start)
                if end < 0:
                    return False
                encoded = json.dumps(value, ensure_ascii=False, indent=2)
                replacement = encoded.replace("\n", "\n  ").encode("utf-8")
                descriptor, temporary = tempfile.mkstemp(
                    prefix=f".{path.name}.", dir=path.parent
                )
                try:
                    with os.fdopen(descriptor, "wb") as output:
                        position = 0
                        while position < start:
                            length = min(65536, start - position)
                            output.write(mapped[position : position + length])
                            position += length
                        output.write(replacement)
                        position = end
                        while position < len(mapped):
                            length = min(65536, len(mapped) - position)
                            output.write(mapped[position : position + length])
                            position += length
                        output.flush()
                        os.fsync(output.fileno())
                    json.loads(mapped[start:end])
                    mapped.close()
                    stream.close()
                    from .collaboration_registry import _replace

                    _replace(temporary, path)
                    from .persistent_storage import sync_directory

                    sync_directory(path.parent)
                finally:
                    try:
                        os.unlink(temporary)
                    except FileNotFoundError:
                        pass
                return True
    except (OSError, ValueError, UnicodeError):
        return False


def trim_process_memory():
    import ctypes
    import gc

    gc.collect()
    try:
        trim = ctypes.CDLL(None).malloc_trim
    except (AttributeError, OSError):
        return False
    trim.argtypes = [ctypes.c_size_t]
    trim.restype = ctypes.c_int
    return bool(trim(0))


def _uses_two_space_object_indentation(mapped):
    position = 0
    while position < len(mapped) and mapped[position] in b" \t\r\n":
        position += 1
    return mapped[position : position + 5] == b"{\n  \""


def _matching_object_end(mapped, start):
    depth = 0
    in_string = False
    escaped = False
    for position in range(start, len(mapped)):
        value = mapped[position]
        if in_string:
            if escaped:
                escaped = False
            elif value == 92:
                escaped = True
            elif value == 34:
                in_string = False
        elif value == 34:
            in_string = True
        elif value == 123:
            depth += 1
        elif value == 125:
            depth -= 1
            if depth == 0:
                return position + 1
    return -1


def _json_value_end(mapped, start):
    if start >= len(mapped):
        return -1
    if mapped[start] == 123:
        return _matching_object_end(mapped, start)
    if mapped[start] == 91:
        depth = 0
        in_string = False
        escaped = False
        for position in range(start, len(mapped)):
            value = mapped[position]
            if in_string:
                if escaped:
                    escaped = False
                elif value == 92:
                    escaped = True
                elif value == 34:
                    in_string = False
            elif value == 34:
                in_string = True
            elif value == 91:
                depth += 1
            elif value == 93:
                depth -= 1
                if depth == 0:
                    return position + 1
        return -1
    if mapped[start] == 34:
        in_string = True
        escaped = False
        for position in range(start + 1, len(mapped)):
            value = mapped[position]
            if escaped:
                escaped = False
            elif value == 92:
                escaped = True
            elif value == 34:
                return position + 1
        return -1
    end = start
    while end < len(mapped) and mapped[end] not in b",}] \t\r\n":
        end += 1
    return end if end > start else -1

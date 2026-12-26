"""
src/analysis/stream_json.py
File use: Incremental streaming JSON reader for batched Paper Analysis extraction.
- IncrementalFieldReader: Feeds arbitrary text chunks and emits completed top-level (key, value_obj) pairs as soon as each field's JSON object closes.
- Handles leading prose, markdown code fences, escaped quotes/backslashes, braces inside strings, and nested objects inside field values.
"""

import json
from typing import Any, List, Optional, Tuple


class IncrementalFieldReader:
    """
    Incremental parser for a top-level JSON object mapping field keys to JSON objects:
      {"objective": {"summary": "...", "detail": "..."}, ...}
    Emits (key, parsed_value_dict) the moment each field's closing brace is received.
    Never emits a half-parsed field.
    """

    def __init__(self, expected_keys: Optional[set[str]] = None) -> None:
        self._expected_keys = expected_keys
        self._buf = ""
        self._pos = 0
        self._state = "seek_root"  # seek_root | seek_key | read_key | seek_colon | seek_value | read_value | after_value | done
        self._in_string = False
        self._escape = False
        self._current_key_buf: List[str] = []
        self._current_key: str = ""
        self._value_buf: List[str] = []
        self._value_depth = 0
        self._value_is_object = False
        self._emitted_keys: set[str] = set()

    def feed(self, chunk: str) -> List[Tuple[str, Any]]:
        """Append a text chunk and return any newly completed (key, value) pairs."""
        if not chunk or self._state == "done":
            return []
        self._buf += chunk
        emitted: List[Tuple[str, Any]] = []
        n = len(self._buf)

        while self._pos < n and self._state != "done":
            ch = self._buf[self._pos]
            self._pos += 1

            if self._state == "seek_root":
                if ch == "{":
                    self._state = "seek_key"
                continue

            if self._state == "seek_key":
                if ch.isspace() or ch == ",":
                    continue
                if ch == "}":
                    self._state = "done"
                    break
                if ch == '"':
                    self._current_key_buf = []
                    self._escape = False
                    self._state = "read_key"
                else:
                    # False-positive '{' in leading prose (e.g. "Note {see below}: {...}")
                    self._state = "seek_root"
                continue

            if self._state == "read_key":
                if self._escape:
                    self._current_key_buf.append(ch)
                    self._escape = False
                    continue
                if ch == "\\":
                    self._current_key_buf.append(ch)
                    self._escape = True
                    continue
                if ch == '"':
                    raw_key = '"' + "".join(self._current_key_buf) + '"'
                    try:
                        self._current_key = json.loads(raw_key)
                    except json.JSONDecodeError:
                        self._current_key = "".join(self._current_key_buf)
                    self._state = "seek_colon"
                    continue
                self._current_key_buf.append(ch)
                continue

            if self._state == "seek_colon":
                if ch.isspace():
                    continue
                if ch == ":":
                    self._state = "seek_value"
                else:
                    # Not a valid JSON object — keep scanning for real root
                    self._state = "seek_root"
                continue

            if self._state == "seek_value":
                if ch.isspace():
                    continue
                self._value_buf = [ch]
                self._in_string = False
                self._escape = False
                if ch == "{":
                    self._value_depth = 1
                    self._value_is_object = True
                    self._state = "read_value"
                elif ch == "[":
                    self._value_depth = 1
                    self._value_is_object = False
                    self._state = "read_value"
                elif ch == '"':
                    self._value_depth = 0
                    self._value_is_object = False
                    self._in_string = True
                    self._state = "read_value"
                else:
                    self._value_depth = 0
                    self._value_is_object = False
                    self._state = "read_value"
                continue

            if self._state == "read_value":
                if self._in_string:
                    self._value_buf.append(ch)
                    if self._escape:
                        self._escape = False
                    elif ch == "\\":
                        self._escape = True
                    elif ch == '"':
                        self._in_string = False
                        if self._value_depth == 0:
                            self._maybe_emit(emitted)
                            self._state = "after_value"
                    continue

                if self._value_depth > 0:
                    self._value_buf.append(ch)
                    if ch == '"':
                        self._in_string = True
                        self._escape = False
                    elif ch in "{[":
                        self._value_depth += 1
                    elif ch in "}]":
                        self._value_depth -= 1
                        if self._value_depth == 0:
                            self._maybe_emit(emitted)
                            self._state = "after_value"
                    continue

                # Primitive value (number, bool, null)
                if ch in ",}":
                    self._maybe_emit(emitted)
                    if ch == "}":
                        self._state = "done"
                    else:
                        self._state = "seek_key"
                else:
                    self._value_buf.append(ch)
                continue

            if self._state == "after_value":
                if ch.isspace():
                    continue
                if ch == ",":
                    self._state = "seek_key"
                elif ch == "}":
                    self._state = "done"
                else:
                    self._state = "seek_key"
                continue

        # Trim consumed prefix to keep memory O(current field)
        if self._pos > 0:
            self._buf = self._buf[self._pos:]
            self._pos = 0

        return emitted

    def _maybe_emit(self, emitted: List[Tuple[str, Any]]) -> None:
        key = self._current_key
        raw_val = "".join(self._value_buf).strip()
        self._value_buf = []
        if not key or key in self._emitted_keys:
            return
        if self._expected_keys is not None and key not in self._expected_keys:
            return
        if not self._value_is_object:
            self._emitted_keys.add(key)
            emitted.append((key, None))
            return
        try:
            parsed = json.loads(raw_val)
        except json.JSONDecodeError:
            parsed = None
        self._emitted_keys.add(key)
        emitted.append((key, parsed))

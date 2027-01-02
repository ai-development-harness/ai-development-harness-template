#!/usr/bin/env python3
"""stdio wrapper для versioned typed Control API."""
from __future__ import annotations

import json
import sys

from control_api import _error, invoke


MAX_REQUEST_BYTES = 1024 * 1024


def main() -> int:
    raw = sys.stdin.buffer.read(MAX_REQUEST_BYTES + 1)
    if len(raw) > MAX_REQUEST_BYTES:
        result = _error(None, "REQUEST_TOO_LARGE", f"request exceeds {MAX_REQUEST_BYTES} bytes")
    else:
        try:
            request = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError) as exc:
            result = _error(None, "INVALID_JSON", f"invalid request JSON: {exc}")
        else:
            result = invoke(request)
    encoded = (json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    sys.stdout.buffer.write(encoded)
    sys.stdout.buffer.flush()
    return 1 if result.get("status") == "BLOCKED" else 0


if __name__ == "__main__":
    raise SystemExit(main())

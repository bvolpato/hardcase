"""Hardcase host tool shim client.

Runs inside harness sandboxes with only the standard library. It forwards argv,
the current directory, and the tool's own environment variables to the run's
host tool broker, then replays the tool's output and exit code.
"""

import base64
import json
import os
import re
import sys
import urllib.error
import urllib.request

LOCALE_ENV = {"LANG", "LC_ALL", "LC_CTYPE"}


def main() -> int:
    name, args = sys.argv[1], sys.argv[2:]
    url = os.environ.get("HARDCASE_HOST_TOOL_URL")
    capability = os.environ.get("HARDCASE_HOST_TOOL_CAPABILITY")
    if not url or not capability:
        print(f"hardcase: {name} is a host tool shim without a configured broker", file=sys.stderr)
        return 127
    prefix = re.sub(r"[^A-Z0-9]", "_", name.upper()) + "_"
    env = {
        key: value
        for key, value in os.environ.items()
        if key.startswith(prefix) or key in LOCALE_ENV
    }
    request = urllib.request.Request(
        url + "/run",
        data=json.dumps({"tool": name, "args": args, "cwd": os.getcwd(), "env": env}).encode(),
        headers={"Authorization": f"Bearer {capability}", "Content-Type": "application/json"},
        method="POST",
    )
    # Sandboxes set HTTP proxies; the broker is on loopback and must be reached directly.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        response = opener.open(request)
    except urllib.error.HTTPError as error:
        detail = error.read(8192).decode("utf-8", errors="replace")
        print(f"hardcase: host tool {name} was rejected: {detail}", file=sys.stderr)
        return 126
    except OSError as error:
        print(f"hardcase: host tool broker for {name} is unreachable: {error}", file=sys.stderr)
        return 127
    exit_code = 1
    with response:
        for line in response:
            message = json.loads(line)
            if "data" in message:
                target = sys.stdout.buffer if message["stream"] == "out" else sys.stderr.buffer
                target.write(base64.b64decode(message["data"]))
                target.flush()
            elif "exit" in message:
                exit_code = message["exit"]
                if message.get("error"):
                    print(f"hardcase: {message['error']}", file=sys.stderr)
    if not isinstance(exit_code, int):
        return 1
    return 128 - exit_code if exit_code < 0 else min(exit_code, 255)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)

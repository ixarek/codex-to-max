import socket
import sys
import time


def wait_for_proxy(port=17890, timeout=40):
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=min(1, remaining)):
                return True
        except OSError:
            time.sleep(min(0.5, max(0, deadline - time.monotonic())))


if __name__ == "__main__" and not wait_for_proxy():
    print("Xray proxy on 127.0.0.1:17890 did not start in time.", file=sys.stderr)
    raise SystemExit(1)

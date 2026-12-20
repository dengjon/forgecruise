"""This source runs inside the networkless container with python -I -c."""

import base64
import http.server
import json
import os
import subprocess
import sys
import threading

LOCK = threading.Lock()


def frame(kind, data):
    with LOCK:
        print(json.dumps([kind, data]), flush=True)


class Relay(http.server.BaseHTTPRequestHandler):
    """Serialize CLI POSTs onto stdio. The controller decides destination and auth."""

    def do_POST(self):
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 < size <= 8 * 1024**2:
            return self.send_error(413)
        frame("post", [self.path, base64.b64encode(self.rfile.read(size)).decode()])
        code, mime = json.loads(sys.stdin.buffer.readline())
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.end_headers()
        for line in sys.stdin.buffer:
            if line == b"\n":
                break
            self.wfile.write(base64.b64decode(line))

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    server = http.server.HTTPServer(("127.0.0.1", 8787), Relay)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    os.environ["OPENAI_API_KEY"] = "relay"
    child = subprocess.Popen(
        sys.argv[1:], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    )
    for item in child.stdout:
        frame("event", item.decode("utf8", "replace"))
    sys.exit(child.wait())

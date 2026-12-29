"""A stand-in for a model server: no model runs. It counts requests and can hold its answer until told to go on."""

import http.server
import json
import threading


class GatedModel:
    def __init__(self, answer: str = "an answer", completion_tokens: int = 2):
        self.calls = self.peak = self.active = 0  # `active`: accepted, not answered yet; `peak`: most at once
        self.arrived = threading.Semaphore(0)  # one for each request
        self.entered, self._release = threading.Event(), threading.Event()
        self._release.set()
        outer, count = self, threading.Lock()
        reply = json.dumps({
            "choices": [{"message": {"content": answer}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": completion_tokens},
        }).encode()

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["content-length"]))
                with count:
                    outer.calls += 1
                    outer.active += 1
                    outer.peak = max(outer.peak, outer.active)
                outer.entered.set()
                outer.arrived.release()
                outer._release.wait()
                with count:
                    outer.active -= 1
                try:
                    self.send_response(200)
                    self.send_header("content-length", str(len(reply)))
                    self.end_headers()
                    self.wfile.write(reply)
                except OSError:
                    pass  # the provider was killed meanwhile

            def log_message(self, *_):
                pass

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_port
        self.url = f"http://127.0.0.1:{self.port}/v1"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def hold(self) -> None:
        """From now on requests are accepted (`entered` is set) but not answered."""
        self.entered.clear()
        self._release.clear()

    def release(self) -> None:
        self._release.set()

    def close(self) -> None:
        self.release()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()

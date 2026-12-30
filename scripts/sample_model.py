"""A stand-in for a model server that always gives the same answer, cut into pieces in a way that you choose.

  python scripts/sample_model.py --port 8099 --sample mixed --pieces codepoints

NO MODEL RUNS. It speaks as much of the OpenAI protocol as the seller's `backend = "openai"` needs: /v1/chat/completions on
127.0.0.1, streamed or not. The texts are in tests/data/samples.json. The number of tokens it reports is made up, and
always another one than the number of characters: nobody may take the one for the other.

--pieces
  whole       everything in one event
  codepoints  one event for each Unicode character
  graphemes   one event for each character as a reader sees it, for example a whole flag
  bytes       one event, but the network brings it byte by byte, so characters are cut in the middle on the way
  odd:SEED    events of 1 to 7 characters and pieces of the network of 1 to 5 bytes, by this number always the same
Two ways of a broken server, which cuts inside a character and starts a new event there:
  halves      JSON with one half of an emoji (UTF-16) in each event
  torn        one byte of UTF-8 in each event
"""

import argparse
import http.server
import json
import os
import random
import sys
import threading
import time
from pathlib import Path

SAMPLES = Path(__file__).parents[1] / "tests" / "data" / "samples.json"
MODES = ("whole", "codepoints", "graphemes", "bytes", "odd:SEED", "halves", "torn")
FIRST = "SAMPLE MODEL SERVER: fixed text, no model runs, made-up token numbers"


def samples() -> dict:
    return json.loads(SAMPLES.read_text(encoding="utf-8"))["samples"]


def event(content: bytes) -> bytes:
    """`content` is what stands between the quotes. As a real server it does not escape what JSON allows as it is."""
    return b'data: {"object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {"content": "' + content + b'"}}]}\n\n'


def inside(text: str) -> bytes:
    return json.dumps(text, ensure_ascii=False)[1:-1].encode("utf-8")


def cut(clusters: list[str], mode: str) -> tuple[list[bytes], list[int]]:
    """The events, and the sizes in which their bytes go into the network, over and over (empty: event by event)."""
    text = "".join(clusters)
    if mode == "whole":
        return [event(inside(text))], []
    if mode == "codepoints":
        return [event(inside(c)) for c in text], []
    if mode == "graphemes":
        return [event(inside(c)) for c in clusters], []
    if mode == "bytes":
        return [event(inside(text))], [1]
    if mode == "halves":
        whole = text.encode("utf-16-be", "surrogatepass")
        return [event(b"\\u" + whole[n:n + 2].hex().encode()) for n in range(0, len(whole), 2)], []
    if mode == "torn":
        return [event(inside(c) if len(c.encode()) == 1 else bytes([b])) for c in text for b in c.encode()], []
    name, _, seed = mode.partition(":")
    if name != "odd" or not seed.isdecimal():
        raise ValueError(f"--pieces is one of {', '.join(MODES)}")
    dice, found, at = random.Random(int(seed)), [], 0
    while at < len(text):
        size = dice.randint(1, 7)
        found.append(event(inside(text[at:at + size])))
        at += size
    return found, [dice.randint(1, 5) for _ in range(97)]


class SampleModel:
    def __init__(self, sample: str, pieces: str, port: int = 0, repeat: int = 1, pause: float = 0, record: Path | None = None):
        clusters = samples()[sample]["clusters"] * repeat
        self.text, self.calls = "".join(clusters), 0
        self.events, self.sizes = cut(clusters, pieces)
        # Never equal to the characters, and no multiple that could pass for them.
        self.usage = {"prompt_tokens": 1_000_003, "completion_tokens": 3 * len(self.text) + 1}
        self.usage["total_tokens"] = sum(self.usage.values())
        outer, count = self, threading.Lock()

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                asked = json.loads(self.rfile.read(int(self.headers["content-length"])))
                if self.path != "/v1/chat/completions":
                    return self.send_error(404)
                with count:
                    outer.calls += 1
                try:
                    if asked.get("stream"):
                        sent = self.in_pieces()
                    else:
                        sent = [len(outer.text.encode())]
                        self.at_once()
                except OSError:  # nobody listens any more
                    return
                if record:
                    with count:
                        write_private(record, {"written": outer.text, "pieces": sent, "tokens_said": outer.usage["completion_tokens"]})

            def at_once(self):
                reply = json.dumps({"choices": [{"message": {"role": "assistant", "content": outer.text}}], "usage": outer.usage},
                                   ensure_ascii=False).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)

            def in_pieces(self) -> list[int]:
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.send_header("transfer-encoding", "chunked")
                self.end_headers()
                end = b"data: " + json.dumps({"choices": [], "usage": outer.usage}).encode() + b"\n\ndata: [DONE]\n\n"
                sent = []
                for block in (*outer.events, end):
                    at = 0
                    while at < len(block):
                        size = outer.sizes[len(sent) % len(outer.sizes)] if outer.sizes else len(block)
                        part = block[at:at + size]
                        # A chunk of its own, so that the reader gets these pieces whatever the network joins.
                        self.wfile.write(b"%x\r\n%s\r\n" % (len(part), part))
                        self.wfile.flush()
                        sent.append(len(part))
                        at += size
                    time.sleep(pause)
                self.wfile.write(b"0\r\n\r\n")
                return sent

            def log_message(self, *_):
                pass

        class Server(http.server.ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, *_):  # a reader that goes away is no news; everything else is
                if not isinstance(sys.exc_info()[1], OSError):
                    super().handle_error(*_)

        self.server = Server(("127.0.0.1", port), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1"

    def __enter__(self):
        self._thread = threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_):
        self.server.shutdown()
        self.server.server_close()
        self._thread.join()


def write_private(path: Path, said: dict) -> None:
    """For this user only, and never half of it."""
    new = path.with_name(path.name + ".new")
    new.unlink(missing_ok=True)
    with os.fdopen(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as file:
        json.dump(said, file)
    os.replace(new, path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=0, help="0: any free one, see the second line of the output")
    parser.add_argument("--sample", choices=sorted(samples()), default="mixed")
    parser.add_argument("--pieces", default="whole", metavar="MODE")
    parser.add_argument("--repeat", type=int, default=1, help="the text so many times, for a longer answer")
    parser.add_argument("--pause", type=float, default=0, help="seconds after each event")
    parser.add_argument("--record", type=Path, metavar="FILE",
                        help="after each answer write {written, pieces, tokens_said} there, for this user only")
    options = parser.parse_args()
    try:
        model = SampleModel(options.sample, options.pieces, options.port, options.repeat, options.pause, options.record)
    except (ValueError, OSError) as error:
        parser.error(str(error))
    print(f"{FIRST}\n{model.url}", flush=True)
    try:
        model.server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        model.server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

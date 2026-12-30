"""Inference backends. This project never runs a model itself; it calls one that is already serving."""

import ipaddress
import json
import time
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlsplit

import httpx


class BackendError(RuntimeError):
    pass


@dataclass(frozen=True)
class Generation:
    output: str
    prompt_tokens: int
    completion_tokens: int


class Backend(Protocol):
    def generate(self, prompt: str, max_tokens: int, temperature: float, seed: int) -> Generation: ...

    def stream(self, prompt: str, max_tokens: int, temperature: float, seed: int) -> Iterator[str]: ...


def is_loopback(host: str | None) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host or "").is_loopback
    except ValueError:
        return False


class SimulatedBackend:
    """No model at all. Its output says so, and the signed terms carry backend="simulated"."""

    def generate(self, prompt: str, max_tokens: int, temperature: float, seed: int) -> Generation:
        words = f"[SIMULATED, no model ran] received {len(prompt)} characters, seed {seed}".split()
        words = words[:max_tokens]
        return Generation(" ".join(words), len(prompt.split()), len(words))

    pause, sentences = 0.15, 40  # to have something to look at

    def stream(self, prompt: str, max_tokens: int, temperature: float, seed: int) -> Iterator[str]:
        yield f"[SIMULATED, no model ran] 收到 {len(prompt)} 个字符，种子 {seed}。"
        for number in range(1, self.sentences + 1):
            time.sleep(self.pause)
            yield f"这是第 {number} 句模拟文字。"


def _lines(response: httpx.Response) -> Iterator[str]:
    """Lines end with CR or LF only. `iter_lines` also ends them at U+2028 or U+0085, which may stand inside JSON, and
    makes each byte that is not UTF-8 a character of its own, which the buyer would have to pay."""
    rest = b""
    for chunk in response.iter_bytes():
        *lines, rest = (rest + chunk).replace(b"\r", b"\n").split(b"\n")
        for line in lines:
            yield line.decode("utf-8")
    yield rest.decode("utf-8")


class OpenAIBackend:
    """llama.cpp server, Ollama or anything else with /v1/chat/completions, on this machine only."""

    def __init__(self, base_url: str, model: str, timeout: float):
        parts = urlsplit(base_url)
        if parts.scheme not in ("http", "https") or not is_loopback(parts.hostname):
            raise ValueError("backend url must point at this machine")
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.model = model
        self.client = httpx.Client(timeout=timeout, follow_redirects=False, trust_env=False)

    def generate(self, prompt: str, max_tokens: int, temperature: float, seed: int) -> Generation:
        body = {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens,
            "temperature": temperature,
            "seed": seed,
            "stream": False,
        }
        try:
            response = self.client.post(self.url, json=body)
            response.raise_for_status()
            data = response.json()
            output, usage = data["choices"][0]["message"]["content"], data["usage"]
            result = Generation(output, int(usage["prompt_tokens"]), int(usage["completion_tokens"]))
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as error:
            # The class name only: messages may quote the prompt.
            raise BackendError(f"model server failed: {type(error).__name__}") from None
        if not isinstance(output, str) or not output.strip():
            raise BackendError("model server returned no text")
        return result

    def stream(self, prompt: str, max_tokens: int, temperature: float, seed: int) -> Iterator[str]:
        body = {"model": self.model, "messages": [{"role": "user", "content": prompt}], "max_tokens": max_tokens,
                "temperature": temperature, "seed": seed, "stream": True}
        try:
            with self.client.stream("POST", self.url, json=body) as response:
                response.raise_for_status()
                half = ""
                for line in _lines(response):
                    if not line.startswith("data:"):
                        continue
                    if (said := line[5:].strip()) == "[DONE]":
                        half.encode("utf-8")  # an error if there is one
                        return
                    choices = json.loads(said)["choices"]
                    if choices and (piece := choices[0]["delta"].get("content")):
                        if not isinstance(piece, str):
                            raise TypeError
                        # Some servers send an emoji in two halves (UTF-16), one in each piece. It is one character.
                        piece = (half + piece).encode("utf-16", "surrogatepass").decode("utf-16", "surrogatepass")
                        half = piece[-1] if "\ud800" <= piece[-1] <= "\udbff" else ""
                        piece = piece[:-1] if half else piece
                        piece.encode("utf-8")
                        if piece:
                            yield piece
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, AttributeError) as error:
            raise BackendError(f"model server failed: {type(error).__name__}") from None
        raise BackendError("model server stopped before the end")

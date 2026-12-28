"""Inference backends. This project never runs a model itself; it calls one that is already serving."""

import ipaddress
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

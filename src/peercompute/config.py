"""Provider configuration (TOML)."""

import hashlib
import tomllib
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .backends import Backend, OpenAIBackend, SimulatedBackend
from .protocol import Terms


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ServerConfig(Strict):
    # Both listeners are always on 127.0.0.1. Publish the public port through an HTTPS tunnel you control.
    public_port: int = Field(8700, ge=0, le=65535)
    admin_port: int = Field(8701, ge=0, le=65535)
    requests_per_minute: int = Field(60, ge=1)
    publish_load: bool = False


class OfferConfig(Strict):
    price: int = Field(gt=0, description="base units of mUSD per request")
    quote_ttl: int = Field(120, ge=10, le=3600)
    delivery_window: int = Field(300, ge=30, le=86400)
    review_window: int = Field(600, ge=30, le=604800)
    result_ttl: int = Field(3600, ge=60)
    max_open_orders: int = Field(1000, ge=1, le=100_000, description="unpaid quotes included")
    # What this provider waits for. A model server may go on after a timeout and needs a limit of its own.
    max_concurrency: int = Field(1, ge=1, le=64)
    inference_timeout: int = Field(120, ge=1, le=3600)
    # How long a slot is kept for a buyer who is about to pay. Long enough for two transactions and the request.
    reservation_ttl: int = Field(60, ge=20, le=300)

    @model_validator(mode="after")
    def _windows(self):
        if self.delivery_window < self.inference_timeout + 15:
            raise ValueError("delivery_window must exceed inference_timeout by at least 15 seconds")
        if self.result_ttl < self.review_window:
            raise ValueError("result_ttl must cover the review window")
        return self


class BackendConfig(Strict):
    url: str = "http://127.0.0.1:8080/v1"
    model: str = ""
    weights_file: Path | None = None


class NodeConfig(Strict):
    """Declared by the owner and published; nobody verifies it. Never put serial numbers or names of people here."""

    # `id` and `pool` are kept for good, like an account number: with another `id` this is a new node.
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,31}$")
    pool: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,31}$", description="the hardware; nodes may share it")
    gpu: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9 ._+-]{0,59}$")
    gpu_count: int = Field(ge=0, le=1024)
    vram_gb: int = Field(ge=0, le=100_000, description="of all cards together")
    engine: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9 ._+-]{0,59}$")
    pool_concurrency: int = Field(1, ge=1, le=64, description="for all nodes that share the pool")
    pool_folder: Path | None = Field(None, description="the same private folder for all of them; not published")


class ProviderConfig(Strict):
    server: ServerConfig = ServerConfig()
    offer: OfferConfig
    terms: Terms
    backend: BackendConfig = BackendConfig()
    node: NodeConfig | None = None

    @model_validator(mode="after")
    def _fits_the_pool(self):
        if self.node and self.offer.max_concurrency > self.node.pool_concurrency:
            raise ValueError("max_concurrency must not exceed pool_concurrency")
        return self

    @classmethod
    def load(cls, path: Path) -> "ProviderConfig":
        return cls.model_validate(tomllib.loads(Path(path).read_text(encoding="utf-8-sig")))

    def build_backend(self) -> Backend:
        if self.backend.weights_file:
            if sha256_file(self.backend.weights_file) != self.terms.weights_sha256:
                raise ValueError("weights_file does not match terms.weights_sha256")
        if self.terms.backend == "simulated":
            return SimulatedBackend()
        return OpenAIBackend(self.backend.url, self.backend.model, self.offer.inference_timeout)


def sha256_file(path: Path) -> str:
    with open(path, "rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()

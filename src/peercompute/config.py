"""Provider configuration (TOML)."""

import hashlib
import tomllib
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

from .backends import Backend, OpenAIBackend, SimulatedBackend
from .pricing import GuardedRule, PriceRule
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
    # The total for one request, fixed until the file is changed. Left out if [pricing] says how prices move.
    price: int | None = Field(None, gt=0, description="base units of the simulated USDC per request")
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
    # 1: the payment is in the latest block, enough for a local chain that never takes a block back.
    payment_blocks: int = Field(1, ge=1, le=64, description="blocks from the payment on, before the model starts")

    @model_validator(mode="after")
    def _windows(self):
        if self.delivery_window < self.inference_timeout + 15:
            raise ValueError("delivery_window must exceed inference_timeout by at least 15 seconds")
        if self.result_ttl < self.review_window:
            raise ValueError("result_ttl must cover the review window")
        return self


class PricingConfig(Strict):
    """A price that moves by a public rule, see `pricing`. All of it but `negotiate_bps` is published."""

    guarded: bool = Field(False, description="stricter limits against a market that a few could move (rule 2), for `market`")
    mode: Literal["market", "anchor"]
    anchor: int | None = Field(None, gt=0, description="your own number, for the mode `anchor`")
    fallback: int | None = Field(None, gt=0, description="with `guarded`: your own price while the market makes none; without it nothing is sold then")
    up_bps: int = Field(0, ge=0, le=10_000)
    down_bps: int = Field(0, ge=0, le=10_000)
    floor: int = Field(gt=0, description="never less in total, whatever the market does")
    cap: int = Field(gt=0, description="never more in total")
    # How far below the price of the hour this provider may go by itself when a buyer asks. 0: not at all.
    negotiate_bps: int = Field(0, ge=0, le=10_000)

    @model_validator(mode="after")
    def _complete(self):
        self.rule()
        return self

    def rule(self) -> PriceRule:
        said = {**self.model_dump(exclude={"negotiate_bps", "guarded"}), "negotiable": self.negotiate_bps > 0}
        if self.guarded:
            return GuardedRule(rule=2, **said)
        if said.pop("fallback") is not None:
            raise ValueError("a fallback needs guarded = true")
        return PriceRule(**said)


class IdleConfig(Strict):
    """Selling only while the owner does not need this computer, see `idle`. Nothing of this is published."""

    enabled: bool = False
    signals_file: Path = Field(description="SIMULATED state of this computer; nothing real is read")
    signal_timeout: int = Field(5, ge=2, le=60, description="seconds; an older signal counts as none")
    listing: str = Field("idle", pattern=r"^[a-z0-9][a-z0-9-]{0,39}$")
    min_idle_seconds: int = Field(600, ge=0, le=86400)
    min_vram_gb: float = Field(gt=0)
    max_power_w: float = Field(gt=0)
    max_temperature_c: float = Field(gt=0, le=110)
    margin_percent: int = Field(10, ge=0, le=50, description="how far below the two limits before it opens again")
    hours: list[Annotated[str, Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d-([01]\d|2[0-3]):[0-5]\d$")]] = Field(
        [], max_length=10, description="by the clock of this computer; empty: always")
    settle_seconds: int = Field(60, ge=0, le=86400, description="how long all must be well before it opens")
    listing_lifetime: int = Field(6 * 3600, ge=300, le=7 * 86400)
    withdraw_after: int = Field(1800, ge=0, le=86400, description="seconds closed before the listing is withdrawn")
    min_change_interval: int = Field(900, ge=0, le=86400, description="seconds between transactions for the listing")
    max_changes_per_day: int = Field(12, ge=1, le=100)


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


class FleetConfig(Strict):
    """One pool of seats behind several machines, see `fleet`. SIMULATED: all of them are inside this program."""

    simulated: Literal[True]
    seats: int = Field(1, ge=1, le=64, description="for all machines together")
    machines: int = Field(3, ge=1, le=15)
    here: int = Field(2, ge=1, le=15, description="machines that this one still reaches after a simulated cut")

    @model_validator(mode="after")
    def _fits(self):
        if self.here > self.machines:
            raise ValueError("`here` must not exceed `machines`")
        return self


class CardConfig(Strict):
    """One graphics card for several models, each sold by a program of its own, see `card`. SIMULATED: the memory and
    the time for loading a model are numbers from this file, no device is looked at."""

    simulated: Literal[True]
    folder: Path = Field(description="the same private folder for all models of this card; not published")
    memory_gb: float = Field(gt=0, le=100_000, description="of the card, as far as it may be used for models")
    seats: int = Field(1, ge=1, le=64, description="answers at the same time, all models together")
    model_gb: float = Field(gt=0, le=100_000, description="what this model needs on the card")
    load_seconds: float = Field(ge=0, le=600, description="time to load this model")
    stay_seconds: int = Field(30, ge=0, le=3600, description="how long a model stays once loaded, against constant changing")

    @model_validator(mode="after")
    def _fits(self):
        if self.model_gb > self.memory_gb:
            raise ValueError("the model does not fit on the card")
        return self


class MeteredConfig(Strict):
    """Streaming answers paid by use, next to the fixed price, see `streaming`. The unit is one Unicode character."""

    input_price: int = Field(ge=0, lt=2**64, description="base units of the simulated USDC per 1000 characters of the question")
    output_price: int = Field(gt=0, lt=2**64, description="the same for the answer")
    max_output_chars: int = Field(4000, ge=1, le=1_000_000)
    quote_ttl: int = Field(60, ge=20, le=300, description="the slot is kept for so long, too")
    # For buyers whose program confirms while it reads. Earlier programs cannot, and are served by the earlier rule.
    step_chars: int = Field(200, ge=1, le=1_000_000, description="most characters beyond the last confirmation")
    confirm_wait: int = Field(30, ge=1, le=600, description="seconds to wait for a confirmation before the answer ends")
    earlier_rule: bool = Field(True, description="also sell to programs that cannot confirm; there half of all is at stake")


class LimitsConfig(Strict):
    """What this seller accepts to lose at most with one order because of what its buyer says, see `exposure`. Not published.

    Checked before a quote is signed and before a slot is kept. An order that is paid is always carried out."""

    max_loss: int | None = Field(None, ge=0, lt=10**31, strict=True, description="base units, before the fee; 0: only orders without a loss")


class ProviderConfig(Strict):
    server: ServerConfig = ServerConfig()
    offer: OfferConfig
    terms: Terms
    backend: BackendConfig = BackendConfig()
    node: NodeConfig | None = None
    pricing: PricingConfig | None = None
    idle: IdleConfig | None = None
    fleet: FleetConfig | None = None
    metered: MeteredConfig | None = None
    card: CardConfig | None = None
    limits: LimitsConfig | None = None

    @model_serializer(mode="wrap")
    def _as_before(self, write):
        """Without the section it looks as it did to earlier versions, so a consent that covers all settings (see `idle`) holds."""
        said = write(self)
        if said.get("limits", self) is None:
            del said["limits"]
        return said

    @model_validator(mode="after")
    def _one_card(self):
        if self.card is None:
            return self
        if self.terms.backend != "simulated":
            raise ValueError("[card] is simulated and works with the simulated backend only")
        if self.fleet or self.node and self.node.pool_folder:
            raise ValueError("[card] already says which hardware is shared: leave out [fleet] and node.pool_folder")
        if self.offer.max_concurrency > self.card.seats:
            raise ValueError("max_concurrency must not exceed the seats of the card")
        if self.idle and self.idle.min_vram_gb < self.card.model_gb:
            raise ValueError("min_vram_gb of [idle] must be at least model_gb of [card]")
        if 2 * self.card.load_seconds > self.offer.inference_timeout:
            raise ValueError("load_seconds must not exceed half of inference_timeout")
        if self.offer.delivery_window < self.offer.inference_timeout + self.card.load_seconds + 15:
            raise ValueError("delivery_window must exceed inference_timeout and load_seconds by at least 15 seconds")
        return self

    @model_validator(mode="after")
    def _one_price(self):
        if (self.offer.price is None) == (self.pricing is None):
            raise ValueError("give either offer.price for a fixed price, or [pricing] for one that moves, not both")
        return self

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

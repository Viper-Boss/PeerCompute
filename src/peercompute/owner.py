"""What the owner of a running provider can look at and change, through the admin port only.

The configuration file stays the one place that says what is offered: a change is written there first, comments and
all, so that a restart and the command line see the same. Quotes that were signed before stay as they are.
"""

import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import threading
import time
import tomllib
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from web3.exceptions import ContractLogicError

from . import casefile, disputes, exposure, idle, market, settlement
from .chain import UNREACHABLE, ChainError, StagedOrder, Unsure
from .config import ProviderConfig
from .income import Income
from .protocol import NOWHERE, Delivery, Quote, fee_on
from .provider import ProviderService, Refused
from .webui import Yes

log = logging.getLogger("peercompute.owner")
Units = Annotated[str, Field(pattern=r"^[1-9][0-9]{0,30}$")]
Points = Annotated[int, Field(ge=0, le=10_000)]
MONEY = ("anchor", "fallback", "floor", "cap")


class Wanted(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Moving(Wanted):
    guarded: bool | None = None  # None: as it was
    mode: Literal["market", "anchor"]
    anchor: Units | None = None
    fallback: Units | None = None
    up_bps: Points
    down_bps: Points
    floor: Units
    cap: Units
    negotiate_bps: Points


class PriceWanted(Wanted):
    version: str  # of the settings the owner was looking at
    price: Units | None = None
    pricing: Moving | None = None


class LimitsWanted(Wanted):
    version: str
    max_loss: str | None = Field(pattern=r"^(0|[1-9][0-9]{0,30})$")  # null: no limit any more


class IdleWanted(Wanted):
    version: str
    enabled: bool
    min_idle_seconds: int
    min_vram_gb: float
    max_power_w: float
    max_temperature_c: float
    settle_seconds: int
    hours: list[str] = Field(max_length=10)


class Cut(Wanted):
    cut: bool


class Agreed(Wanted):
    version: str
    agreed: Yes


class Listed(Wanted):
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,39}$")
    lifetime: int = Field(86400, ge=300, le=30 * 86400)
    revision: int | None = Field(None, ge=0)  # that the page showed, 0 for none: of two windows only one gets its way


class AppealWanted(Wanted):
    order: str = Field(pattern=r"^0x[0-9a-f]{64}$")
    entry: Literal["appeal", "appeal-withdrawal"]
    text: str = Field(min_length=1, max_length=disputes.MAX_TEXT)
    with_answer: bool = False  # keep the delivered answer next to the text, to show both to a reviewer
    agreed: Yes


class CaseWanted(Wanted):
    order: str = Field(pattern=r"^0x[0-9a-f]{64}$")
    with_answer: bool = False


class CaseFiles(Wanted):
    order: str = Field(pattern=r"^0x[0-9a-f]{64}$")
    files: list[dict] = Field(min_length=1, max_length=casefile.MAX_FILES)


class Named(Wanted):
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,39}$")


def edit(text: str, section: str, changes: dict) -> str:
    """Set (or with None remove) plain values in one section, leaving every other character alone. ValueError if the
    result would not say exactly what was wanted, for example because a value goes over several lines."""
    wanted = tomllib.loads(text)
    if section not in wanted:
        raise ValueError(f"no section [{section}]")
    for key, value in changes.items():
        wanted[section].pop(key, None)
        if value is not None:
            wanted[section][key] = value
    lines = text.splitlines(keepends=True)
    start = next((i for i, line in enumerate(lines) if re.match(rf"\s*\[\s*{section}\s*\]\s*(#.*)?$", line)), None)
    if start is None:
        raise ValueError("the section is written in another way")
    end = next((i for i in range(start + 1, len(lines)) if re.match(r"\s*\[", lines[i])), len(lines))
    ending = "\r\n" if lines[start].endswith("\r\n") else "\n"
    if not lines[start].endswith("\n"):
        lines[start] += ending
    for key, value in changes.items():
        at = next((i for i in range(start + 1, end) if re.match(rf"\s*{key}\s*=", lines[i])), None)
        if value is None:
            if at is not None:
                del lines[at]
                end -= 1
            continue
        said = json.dumps(value, ensure_ascii=False)  # numbers, true/false, plain strings and lists look the same
        if at is None:
            lines.insert(start + 1, f"{key} = {said}{ending}")
            end += 1
            continue
        parts = re.fullmatch(r"""(\s*\w+\s*=\s*)((?:"[^"]*"|'[^']*'|[^#"'\r\n])*?)(\s*(?:#[^\r\n]*)?)(\r?\n)?""", lines[at])
        if parts is None:
            raise ValueError("a value is written in a way this program does not change")
        lines[at] = parts[1] + said + parts[3] + (parts[4] or "")
    result = "".join(lines)
    try:
        good = tomllib.loads(result) == wanted
    except tomllib.TOMLDecodeError:
        good = False
    if not good:
        raise ValueError("a value is written in a way this program does not change")
    return result


def _replace(path: Path, data: bytes) -> None:
    """At once or not at all, with the same permissions."""
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(4)}")
    try:
        with open(temporary, "xb") as file:
            shutil.copymode(path, temporary)
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _fixed_part(config: ProviderConfig) -> dict:
    said = config.model_dump(mode="json", exclude={"pricing", "idle", "limits"})
    said["offer"].pop("price")
    return said


@contextmanager
def _words():
    """Refusals about a dispute with the codes that the console has words for."""
    try:
        yield
    except disputes.DisputeError as error:
        raise Refused(409, "dispute_" + error.code, str(error)) from None


class Owner:
    def __init__(self, service: ProviderService, path: Path, home: Path):
        self.service, self.path, self.home = service, Path(path).resolve(), home
        self._lock = threading.Lock()
        self._income = Income(service.chain, service.address)

    # -- looking ------------------------------------------------------------------------------------
    def _read(self) -> tuple[bytes, str]:
        try:
            data = self.path.read_bytes()
        except OSError:
            raise Refused(409, "restart_needed", "the configuration file cannot be read") from None
        return data, hashlib.sha256(data).hexdigest()[:16]

    def view(self) -> dict:
        """No question, no answer, no key and no file name."""
        service, config = self.service, self.service.config
        rules, permitted = config.idle, False
        if rules:
            permitted = idle.allowed(self.home, config, service.address)
        try:
            sending = service.chain.sending()  # before the rest: what ends meanwhile must not look as if it never happened
        except UNREACHABLE:
            sending = None
        try:
            listings = self._listings()
        except (ChainError, *UNREACHABLE):
            listings = None
        try:
            income = self._income.view()
        except (ChainError, *UNREACHABLE):
            income = None
        said = config.pricing and config.pricing.model_dump()
        return {
            "version": self._read()[1], "market": service.chain.fee_bps > 0, "model": config.terms.model,
            "price": config.offer.price and str(config.offer.price),
            "pricing": said and {k: str(v) if k in MONEY and v is not None else v
                                 for k, v in said.items()},
            "idle": rules and {**{k: getattr(rules, k) for k in IdleWanted.model_fields if k != "version"},
                               "allowed": permitted, "listing": rules.listing},
            "limits": self._limits(config),
            "orders": self.orders(), "listings": listings, "income": income,
            "sending": sending,  # a transaction is under way, so what is not seen yet may still come
        }

    def _limits(self, config: ProviderConfig) -> dict:
        """The most this owner accepts to lose with one order, next to the largest one of each kind that is offered now."""
        most, service = config.limits and config.limits.max_loss, self.service

        def compared(quote) -> dict:
            try:
                loss = exposure.of(quote).seller()
            except exposure.Unknown:
                return {"seller": None, "fits": most is None}
            return {"seller": str(loss), "fits": most is None or loss <= most}

        price, nobody = config.pricing.cap if config.pricing else config.offer.price, service.address
        now = {"fixed": compared(Quote(
            buyer=nobody, seller=nobody, token=service.chain.deployment.token, amount=price, termsHash=NOWHERE, expiresAt=0,
            deliveryWindow=config.offer.delivery_window, reviewWindow=config.offer.review_window, nonce=NOWHERE))}
        for kind in service.by_use:
            if kind.announce():
                largest = kind.draft(nobody, config.terms.max_prompt_chars, kind.rules.max_output_chars, 0)
                least = min(kind.rules.max_output_chars, -(-1000 // kind.rules.output_price))  # one for nothing is no order
                now[kind.name] = {**compared(largest), "smallest_fits": compared(kind.draft(nobody, 1, least, 0))["fits"]}
        return {"max_loss": None if most is None else str(most), "now": now}

    def orders(self) -> list[dict]:
        """Those not finished yet, with what they would bring. Buyers appear by the start of their address only."""
        now, bps, found = int(time.time()), self.service.chain.fee_bps, []
        held = {row["order_id"]: row["until"] for row in self.service.store.held(now)}
        for row in self.service.store.open_rows():
            quote = json.loads(row["offer"])["quote"]
            amount = int(quote["amount"])
            state = row["state"]
            if state == "quoted":
                state = "paid" if row["deliver_by"] else "reserved" if row["id"] in held else "quoted"
            until = row["deliver_by"] or (held.get(row["id"]) if state == "reserved" else row["pay_by"])
            found.append({"order": row["id"], "state": state, "buyer": str(quote["buyer"])[:8], "amount": str(amount),
                          "fee": str(fee_on(amount, bps)), "net": str(amount - fee_on(amount, bps)), "until": until})
        return found

    def _own(self) -> list[market.Entry]:
        chain, here = self.service.chain, f"http://127.0.0.1:{self.service.config.server.public_port}"
        if not chain.fee_bps:
            return []
        return [e for e in market.read_board(chain)[0] if e.seller == self.service.address and e.listing
                and (e.listing.market, e.listing.url) == (chain.deployment.escrow, here)]

    def _listings(self) -> list[dict]:
        found = []
        for entry in self._own():
            try:
                same = market.listing_from(self.service.config, entry.listing.name, self.service.chain) == entry.listing
            except (ChainError, market.BuyerError):
                same = False
            found.append({"name": entry.listing.name, "state": entry.state, "revision": entry.revision,
                          "expires_at": entry.expires_at, "up_to_date": same})
        return found

    # -- appeals ------------------------------------------------------------------------------------
    def cases(self) -> dict:
        """Rejected orders of this seller and what stands about them on the chain. No buyer, no text."""
        chain = self.service.chain
        if not chain.deployment.disputes:
            return {"orders": None, "total": 0, "running": self._running()}
        block = chain.height()
        known, orders = disputes.all_cases(chain, block), disputes.rejected(chain, self.service.address, block)
        now, found = chain.w3.eth.get_block(block)["timestamp"], []
        for order in orders[:50]:
            case = known.get(order) or disputes.Case(order, now)
            made = next(o for c in [*chain.contracts(), *chain.staged_contracts()] if (o := c.order(order)).state != "None")
            by_use = isinstance(made, StagedOrder)
            found.append({"order": order, "amount": str(made.amount), "by_use": {
                "reported": made.output_units, "confirmed": made.confirmed_output} if by_use else None, "status": case.status(),
                          "entries": [{"entry": e.kind, "at": e.at} for e in case.entries], "review_by": case.review_by})
        return {"orders": found, "total": len(orders), "running": self._running()}

    def _running(self) -> list[dict]:
        missing = {order for kind in self.service.by_use for order in kind.missing}
        return casefile.running(self.service.chain, self.service.address, missing)

    def case(self, wanted: CaseWanted) -> dict:
        """The same view of one order as the buyer has, from this side."""
        with _words():
            return casefile.view(self.service.chain, wanted.order, "seller", self.service.address,
                                 casefile.of_seller(self.service, wanted.order), self.home)

    def case_evidence(self, wanted: CaseWanted) -> dict:
        return casefile.evidence(self.service.chain, wanted.order, casefile.of_seller(self.service, wanted.order), self.home, wanted.with_answer)

    def case_check(self, wanted: CaseFiles) -> dict:
        with _words():
            return casefile.check(self.service.chain, wanted.order, wanted.files)

    def appeal(self, wanted: AppealWanted) -> dict:
        output = None
        if wanted.with_answer:
            staged, row = self.service.staged, self.service.store.get(wanted.order)
            if row is not None and row["delivery"] is not None:
                made = Delivery.model_validate_json(row["delivery"])
                output = made.output, made.output_salt
            elif (output := staged and staged.answer(wanted.order)) is None:
                raise Refused(409, "erased", "the answer is no longer kept here")
        with _words():
            return disputes.submit(self.service.chain, self.home, wanted.entry, wanted.order, wanted.text,
                                   **({"output": output} if "with_answer" in wanted.model_fields_set else {}))

    def collect(self, _wanted: Wanted) -> dict:
        """Payments to this seller that failed when an order ended. They go to its own address, and cost only gas."""
        try:
            return {"collected": settlement.collect(self.service.chain)}
        except ChainError as error:
            if any(word in str(error) for word in ("paused", "blacklisted")):  # the chain answered; it is the coin that refuses
                raise Refused(409, "still_blocked", "the coin still refuses this payment") from None
            if isinstance(error.__cause__, ContractLogicError):  # certainly nothing was moved
                raise Refused(409, "still_kept", "the coin refuses the payment, or somebody else collected it") from None
            raise

    # -- changing -----------------------------------------------------------------------------------
    def _change(self, version: str, section: str, changes: dict) -> None:
        data, current = self._read()
        if version != current:
            raise Refused(409, "settings_changed", "the settings were changed meanwhile")
        text = data.decode("utf-8-sig")
        try:
            if ProviderConfig.model_validate(tomllib.loads(text)) != self.service.config:
                raise Refused(409, "restart_needed", "the file was edited since the start")
            if section == "limits" and self.service.config.limits is None:  # files made before there was this section
                ending = "\r\n" if "\r\n" in text else "\n"
                text += ("" if text.endswith("\n") else ending) + f"{ending}[limits]{ending}"
            new_text = edit(text, section, changes)
            config = ProviderConfig.model_validate(tomllib.loads(new_text))
        except ValidationError:
            raise Refused(422, "bad_settings", "these settings do not fit together") from None
        except (ValueError, UnicodeDecodeError):
            raise Refused(409, "edit_by_hand", "the file cannot be changed safely from here") from None
        chain, rule = self.service.chain, config.pricing and config.pricing.rule()
        if chain.fee_bps and (rule.cap if rule else config.offer.price) > chain.max_amount():
            raise Refused(422, "bad_settings", "more than the market accepts for one order")
        if config.idle and config.idle.enabled and not chain.fee_bps:
            raise Refused(409, "needs_market", "selling while idle needs --market")
        assert _fixed_part(config) == _fixed_part(self.service.config)
        idle.revoke(self.home)  # consent was given for something else; it does not come back by changing back
        _replace(self.path, (b"\xef\xbb\xbf" if data.startswith(b"\xef\xbb\xbf") else b"") + new_text.encode())
        self.service.adopt(config)
        if config.idle and config.idle.enabled:
            idle.IdleGuard(self.service, config, self.home)
        elif self.service.guard is not None:
            self.service.close_for_owner()
            self.service.guard = None
        log.info("settings changed: %s", section)

    def change_price(self, wanted: PriceWanted) -> dict:
        moving = self.service.config.pricing is not None
        if (wanted.price is None) == (wanted.pricing is None) or moving != (wanted.pricing is not None):
            raise Refused(409, "other_mode", "changing between a fixed and a moving price needs the file and a restart")
        with self._lock:
            if moving:
                said = wanted.pricing.model_dump()
                if said["guarded"] is None:
                    del said["guarded"], said["fallback"]
                self._change(wanted.version, "pricing", {
                    k: int(v) if k in MONEY and v is not None else v for k, v in said.items()})
            else:
                self._change(wanted.version, "offer", {"price": int(wanted.price)})
            return {"saved": True, "listings": self._relist()}

    def change_limits(self, wanted: LimitsWanted) -> dict:
        """For quotes and reservations from now on. What is paid is carried out, whatever the limit is by then."""
        with self._lock:
            if wanted.max_loss is None and self.service.config.limits is None and wanted.version == self._read()[1]:
                return {"saved": True}  # there is nothing to take out of the file
            self._change(wanted.version, "limits", {"max_loss": None if wanted.max_loss is None else int(wanted.max_loss)})
        return {"saved": True}

    def change_idle(self, wanted: IdleWanted) -> dict:
        if self.service.config.idle is None:
            raise Refused(409, "no_idle_section", "the file has no [idle]")
        with self._lock:
            self._change(wanted.version, "idle", wanted.model_dump(exclude={"version"}))
        return {"saved": True}

    def cut_fleet(self, wanted: Cut) -> dict:
        """SIMULATED: some of the machines, all of which are inside this program, stop hearing each other."""
        fleet = self.service.fleet
        if fleet is None:
            raise Refused(409, "no_fleet", "the file has no [fleet]")
        fleet.wires.cut = wanted.cut
        fleet.tidy()  # tells machines that are back what they missed
        return fleet.view()

    def allow_idle(self, wanted: Agreed) -> dict:
        with self._lock:
            if wanted.version != self._read()[1]:
                raise Refused(409, "settings_changed", "the settings were changed meanwhile")
            if self.service.guard is None:
                raise Refused(409, "idle_off", "selling while idle is off")
            idle.allow(self.home, self.service.config, self.service.address)
        return {"allowed": True}

    def revoke_idle(self) -> dict:
        idle.revoke(self.home)
        if self.service.guard is not None:
            self.service.guard.ready()  # closes at once
        return {"allowed": False}

    def _relist(self) -> list[dict]:
        """Listings that still say the old price get the new one, until the same moment as before. The one of the idle
        guard is left to it, which counts its changes."""
        done, guarded = [], self.service.guard and self.service.config.idle.listing
        try:
            entries = [e for e in self._own() if e.state == "active" and e.listing.name != guarded]
        except (ChainError, *UNREACHABLE):
            return [{"name": None, "updated": False}]
        for entry in entries:
            try:
                chain = self.service.chain
                listing = market.listing_from(self.service.config, entry.listing.name, chain)
                if listing != entry.listing:
                    market.publish(chain, listing, entry.expires_at - chain.block_time())
                done.append({"name": entry.listing.name, "updated": True})
            except Unsure:
                done.append({"name": entry.listing.name, "updated": None})
            except (ChainError, market.BuyerError, *UNREACHABLE) as error:
                log.warning("listing not changed: %s", type(error).__name__)
                done.append({"name": entry.listing.name, "updated": False})
        self.service.announcer.look_again()
        return done

    def publish(self, wanted: Listed) -> dict:
        if not self.service.chain.fee_bps:
            raise Refused(409, "needs_market", "listings need --market")
        with self._lock:
            if wanted.revision is not None and wanted.revision != next(
                    (e.revision for e in self._own() if e.listing.name == wanted.name), 0):
                raise Refused(409, "listing_moved", "the listing was changed meanwhile")
            listing = market.listing_from(self.service.config, wanted.name, self.service.chain)
            done = market.publish(self.service.chain, listing, wanted.lifetime)
        self.service.announcer.look_again()
        return done

    def withdraw(self, wanted: Named) -> dict:
        with self._lock:
            entry = next((e for e in self._own() if e.listing.name == wanted.name and e.state == "active"), None)
            if entry is None:
                raise Refused(409, "not_listed", "no active listing of this name")
            self.service.chain.withdraw(entry.service, entry.revision + 1)
        self.service.announcer.look_again()
        return {"withdrawn": wanted.name}

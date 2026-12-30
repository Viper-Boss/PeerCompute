"""Counts again what buyer and seller say they counted, and says who was wrong and by how much.
独立复核：不采信买卖双方，按报价约定的单位重新数一遍，说明谁数错、错多少。

  python scripts/recount.py FOLDER [--json]

FOLDER holds one folder for each order, with order.json (what was signed and counted; may be shown) and private.json (the
question and the answer). This program shares no code with PeerCompute: it imports nothing of it, has rules of its own for
counting, prices and signatures, and does not ask the chain.

The unit of an order is one Unicode code point of the question and of the answer. That is neither a byte nor what a reader
sees as one character, so all three are given next to each other. Tokens are not counted here: how many there are depends
on the model's own tokenizer, so a number of tokens is only what somebody said.

A right count proves nothing about which model wrote the text, nor that any model did. 数对了，也不能证明是哪个模型写的。

private.json may also hold "output_salt", "prompt_salt" and "request" (what the buyer signed for the question). Without them
it cannot be checked which text the receipt or a confirmation means, and the report says so. In order.json a salt is a leak:
with the digest next to it anybody can try out what a short question or answer was.
Exit code: 0 if every order could be judged and nothing was found but what its file calls a lie, and no leak; 1 otherwise.
"""

import argparse
import json
import sys
import unicodedata
from pathlib import Path

import regex
from eth_abi import encode
from eth_keys import keys
from eth_utils import keccak, to_checksum_address

UNIT = "0x" + keccak(text="PeerCompute unit 1: Unicode code points of the prompt and of the answer").hex()
THOUSAND = 1000  # prices are for so many units
TOKENS = "not verified, only what somebody said"
NO_PROOF = "A right count does not prove which model wrote the text, nor that any model did."

QUOTE = ("address buyer,address seller,address token,bytes32 unit,uint64 inputPrice,uint64 outputPrice,uint64 maxInput,"
         "uint64 maxOutput,{}bytes32 termsHash,uint64 expiresAt,uint64 deliveryWindow,uint64 reviewWindow,bytes32 nonce")
TYPES = {
    "metered": f"MeteredQuote({QUOTE.format('')})",
    "staged": f"StagedQuote({QUOTE.format('uint64 step,uint64 patience,bytes32 node,')})",
    "progress": "Progress(bytes32 orderId,uint64 inputUnits,uint64 outputUnits,bytes32 textDigest)",
    "receipt": "UsageReceipt(bytes32 orderId,bytes32 requestDigest,bytes32 termsHash,bytes32 outputDigest,uint64 inputUnits,"
               "uint64 outputUnits,uint64 finish,uint64 completedAt)",
    "request": "StreamRequest(bytes32 orderId,bytes32 promptDigest,uint64 temperatureMilli,uint64 seed)",
}


# -- the rules, written down once more ----------------------------------------------------------------------
def sizes(text: str) -> dict:
    """UTF-32 has four bytes for each code point, so this does not lean on what the language takes for a length."""
    return {"characters": len(text.encode("utf-32-le")) // 4, "utf8_bytes": len(text.encode("utf-8")), "as_seen": len(regex.findall(r"\X", text))}


def count(text: str) -> int:
    return sizes(text)["characters"]


def price(quote: dict, question: int, answer: int) -> int:
    """Both parts together, then rounded down, once."""
    whole, _ = divmod(question * quote["inputPrice"] + answer * quote["outputPrice"], THOUSAND)
    return whole


def typed(kind: str, fields: dict, chain_id: int, escrow: str) -> bytes:
    """What is signed (EIP-712)."""
    names = [part.split() for part in TYPES[kind].split("(")[1].rstrip(")").split(",")]
    values = [bytes.fromhex(fields[name][2:]) if type_ == "bytes32" else fields[name] for type_, name in names]
    body = keccak(encode(["bytes32", *(type_ for type_, _ in names)], [keccak(text=TYPES[kind]), *values]))
    domain = keccak(encode(["bytes32", "bytes32", "bytes32", "uint256", "address"], [
        keccak(text="EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)"),
        keccak(text="PeerCompute"), keccak(text="0.1"), chain_id, escrow]))
    return keccak(b"\x19\x01" + domain + body)


def signer(digest: bytes, signature: str) -> str | None:
    raw = bytes.fromhex(signature[2:])
    try:
        return keys.Signature(raw[:64] + bytes([raw[64] - 27])).recover_public_key_from_msg_hash(digest).to_checksum_address()
    except Exception:
        return None  # nobody's


def text_digest(salt: str, text: str) -> str:
    return "0x" + keccak(bytes.fromhex(salt[2:]) + text.encode("utf-8")).hex()


def length_of(digest: str, salt: str, text: str, said: int) -> int | None:
    """How much of `text`, from its start, the digest stands for."""
    for length in (said, *range(len(text), -1, -1)):
        if length <= len(text) and text_digest(salt, text[:length]) == digest:
            return length
    return None


def leaks(shown: object, private: dict | None) -> list[str]:
    """Salts in what may be shown, by their name or, under any other name, by their value."""
    names = {"output_salt": "the salt of the answer", "prompt_salt": "the salt of the question"}
    secret = {private[name].lower(): what for name, what in names.items() if private and private.get(name)}
    found, left = set(), [shown]
    while left:
        item = left.pop()
        if isinstance(item, dict):
            found |= {what for name, what in names.items() if item.get(name)}
            left += [*item, *item.values()]
        elif isinstance(item, list):
            left += item
        elif isinstance(item, str):
            found |= {what for salt, what in secret.items() if salt.removeprefix("0x") in item.lower()}
    return sorted(found)


# -- one order ----------------------------------------------------------------------------------------------
class Judge:
    def __init__(self, order: dict, private: dict | None):
        self.order, self.private = order, private
        self.wrong, self.broken, self.unknown, self.notes = [], [], [], []
        self.quote, self.unconfirmed, self.last = order["offer"]["quote"], None, 0

    def digest(self, kind: str, fields: dict) -> str:
        return "0x" + typed(kind, fields, self.order["chain_id"], self.order["escrow"]).hex()

    def signed(self, kind: str, fields: dict, signature: str, by: str) -> bool:
        return signer(bytes.fromhex(self.digest(kind, fields)[2:]), signature) == to_checksum_address(self.quote[by])

    def need(self, fine: bool, problem: str) -> None:
        if not fine and problem not in self.broken:
            self.broken.append(problem)

    def compare(self, by: str, where: str, said: int, right: int) -> None:
        if said != right:
            self.wrong.append({"by": by, "where": where, "said": said, "right": right, "off": said - right})

    def other_text(self, by: str, where: str, digest: str, salt: str, texts: list[str], said: int) -> None:
        """It may still be the same to a reader."""
        def one_of(changed: set[str]) -> bool:
            return any(length_of(digest, salt, text, said) is not None for text in changed)

        what = "another text"
        if one_of({unicodedata.normalize(form, text) for form in ("NFC", "NFD", "NFKC", "NFKD") for text in texts}):
            what = "the same signs in another normal form (NFC, NFD), which is another text"
        elif one_of({text.replace("\r\n", "\n") for text in texts}):
            what = "other ends of lines, which is another text"
        self.wrong.append({"by": by, "where": where, "said": what, "right": None, "off": None})

    def judge(self) -> dict:
        order, quote, staged = self.order, self.quote, self.order["rule"] == "staged"
        self.need(quote["unit"] == UNIT, "the quote counts in another unit")
        self.need(self.digest(order["rule"], quote) == order["order"], "the quote is of another order")
        self.need(self.signed(order["rule"], quote, order["offer"]["signature"], "seller"), "the quote is not signed by the seller")
        end = order.get("receipt")
        receipt, salt = (end or {}).get("receipt"), (self.private or {}).get("output_salt")
        seller, buyer = (order["counted"].get(who) for who in ("seller", "buyer"))
        said = [("seller", "the count on the chain", seller)] if seller else []
        if receipt:
            self.need(receipt["orderId"] == order["order"] and receipt["termsHash"] == quote["termsHash"], "the receipt is of another order")
            self.need(self.signed("receipt", receipt, end["signature"], "seller"), "the receipt is not signed by the seller")
            said.append(("seller", "the receipt", {"input": receipt["inputUnits"], "output": receipt["outputUnits"]}))
        if buyer:
            said.append(("buyer", "its own count", buyer))
        for *_, both in said:
            self.need(0 <= both["input"] <= quote["maxInput"] and 0 <= both["output"] <= quote["maxOutput"], "more was counted than agreed")
        steps = self.confirmations(staged)
        texts = self.private and self.texts(said, receipt, salt, steps)
        return self.report(seller or (said and receipt and said[0][2]) or None, buyer, texts, staged)

    def confirmations(self, staged: bool) -> list[dict]:
        steps = []
        for item in self.order["progress"]:
            step = item["progress"]
            self.need(staged, "this rule has no confirmations")
            self.need(step["orderId"] == self.order["order"], "a confirmation is of another order")
            self.need(self.signed("progress", step, item["signature"], "buyer"), "a confirmation is not signed by the buyer")
            self.need(step["outputUnits"] >= self.last, "a confirmation takes back an earlier one")
            self.last = max(self.last, step["outputUnits"])
            if step not in steps:  # the same one is often sent again
                steps.append(step)
        return steps

    def texts(self, said: list, receipt: dict | None, salt: str | None, steps: list[dict]) -> dict:
        prompt, arrived, written = (self.private[name] for name in ("prompt", "arrived", "written"))
        question, got = count(prompt), count(arrived)
        self.need(written.startswith(arrived), "the buyer received something else than the model server wrote")
        # The seller may stop before the end of what the server writes. Which text it means is in its receipt.
        answer = got
        if receipt and salt:
            found = next((n for text in (arrived, written) if (n := length_of(receipt["outputDigest"], salt, text, receipt["outputUnits"])) is not None), None)
            if found is None:
                self.other_text("seller", "the receipt", receipt["outputDigest"], salt, [arrived, written], receipt["outputUnits"])
            else:
                answer = found
        elif receipt:
            self.unknown.append("which answer the receipt means: its salt is missing")
        if answer > got:
            self.notes.append(f"{answer - got} characters were written but did not arrive")
        for by, where, both in said:
            self.compare(by, where + ", question", both["input"], question)
            self.compare(by, where + ", answer", both["output"], answer if by == "seller" else got)
        if receipt:
            self.request(receipt, prompt)
        own_salt = self.private.get("prompt_salt")
        if steps and not own_salt:
            self.unknown.append("which text the confirmations mean: the salt of the question is missing")
        for number, step in enumerate(steps, 1):
            where = f"confirmation {number}"
            self.compare("buyer", where + ", question", step["inputUnits"], question)
            if own_salt:
                length = length_of(step["textDigest"], own_salt, arrived, step["outputUnits"])
                if length is None:
                    self.other_text("buyer", where, step["textDigest"], own_salt, [arrived], step["outputUnits"])
                else:
                    self.compare("buyer", where + ", answer", step["outputUnits"], length)
            elif step["outputUnits"] > got:
                self.compare("buyer", where + ", answer", step["outputUnits"], got)
        if self.order["rule"] == "staged" and got > self.last:
            self.unconfirmed = got - self.last
        self.right = question, answer
        return {"question": sizes(prompt), "answer_written": sizes(written), "answer_arrived": sizes(arrived)}

    def request(self, receipt: dict, prompt: str) -> None:
        request, salt = self.private.get("request"), self.private.get("prompt_salt")
        if not request or not salt:
            self.unknown.append("which question the receipt means: what the buyer signed for it is missing")
            return
        self.need(request["promptDigest"] == text_digest(salt, prompt), "the buyer signed another question")
        if self.digest("request", request) != receipt["requestDigest"]:
            self.wrong.append({"by": "seller", "where": "the receipt", "said": "another question", "right": None, "off": None})

    def report(self, seller: dict | None, buyer: dict | None, texts: dict | None, staged: bool) -> dict:
        quote, by = self.quote, sorted({w["by"] for w in self.wrong})
        judged = texts is not None and not self.broken
        pay = lambda both: price(quote, both["input"], both["output"])
        money = {"locked": price(quote, quote["maxInput"], quote["maxOutput"]), "for_the_right_count": price(quote, *self.right) if texts else None}
        if seller:
            whole = pay(seller)
            # The buyer pays what is agreed on and half of the rest, whose odd unit it keeps. A confirmation cannot be taken back.
            def halfway(base: int) -> int:
                return base + (whole - base) // 2

            confirmed = price(quote, seller["input"], self.last) if self.last else 0
            money |= {"for_the_sellers_count": whole, "if_rejected": halfway(confirmed)}
            if buyer:
                own = {"input": min(buyer["input"], seller["input"]), "output": min(max(buyer["output"], self.last), seller["output"])}
                money |= {"for_the_buyers_count": pay(buyer), "if_the_buyer_objects": halfway(pay(own))}
        if judged and not self.wrong:
            verdict = "both counted right" if seller and buyer else "counted right"
        elif judged:
            verdict = " and ".join(by) + " wrong"
        else:
            verdict = "cannot be judged"
        return {
            "scenario": self.order["scenario"], "verdict": verdict, "leaks": leaks(self.order, self.private), "wrong": self.wrong, "broken_evidence": self.broken,
            "not_checked": self.unknown if texts else ["any count: there is no text"], "notes": self.notes,
            "arrived_but_not_confirmed": self.unconfirmed, "as_told": self.as_told(set(by)) if judged else None,
            "sizes": texts, "money": money, "tokens": TOKENS}

    def as_told(self, by: set) -> bool:
        """Only now does it look at what the scenario calls a lie. It has to be there, by that much, and no other."""
        lie = self.order.get("lie")
        if not lie:
            return not by
        size = {abs(w["off"]) for w in self.wrong if w["by"] == lie["by"] and w["off"]}
        size |= {self.unconfirmed} if lie["by"] == "buyer" and self.unconfirmed else set()
        size |= {0} if any(w["by"] == lie["by"] and w["off"] is None for w in self.wrong) else set()
        return by <= {lie["by"]} and abs(lie["characters"] or 0) in size


def judge(folder: Path) -> dict:
    order = None
    try:
        order = json.loads((folder / "order.json").read_text(encoding="utf-8"))
        private = folder / "private.json"
        return Judge(order, json.loads(private.read_text(encoding="utf-8")) if private.exists() else None).judge()
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError) as error:  # its words could quote the text
        return {"scenario": folder.name, "verdict": "cannot be judged", "leaks": leaks(order, None), "broken_evidence": [f"unreadable: {type(error).__name__}"], "as_told": None}


def table(report: dict) -> str:
    lines = [f"RECOUNT, simulated orders. {report['no_proof']}", "Unit: one Unicode code point. Tokens: " + TOKENS + ".", "",
             f"{'order':44} {'answer: characters':>18} {'bytes':>6} {'as seen':>8}  verdict"]
    for name, one in report["orders"].items():
        size = (one.get("sizes") or {}).get("answer_arrived") or dict.fromkeys(("characters", "utf8_bytes", "as_seen"), "?")
        lines.append(f"{name[:44]:44} {size['characters']:>18} {size['utf8_bytes']:>6} {size['as_seen']:>8}  {one['verdict']}")
        for w in one.get("wrong", []):
            lines.append(f"    {w['by']}, {w['where']}: " + (w["said"] if w["off"] is None else f"{w['said']} instead of {w['right']} ({w['off']:+})"))
        if one.get("arrived_but_not_confirmed"):
            lines.append(f"    {one['arrived_but_not_confirmed']} characters arrived that the buyer never confirmed")
        lines += [f"    LEAK: {p} is in order.json, which may be shown" for p in one["leaks"]]
        lines += [f"    evidence: {p}" for p in one["broken_evidence"]] + [f"    not checked: {p}" for p in one.get("not_checked", [])]
        lines += [f"    {p}" for p in one.get("notes", [])]
        if one["as_told"] is False:
            lines.append("    NOT what the scenario says about who lies and by how much")
    return "\n".join([*lines, "", "passed" if report["passed"] else "NOT PASSED"])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--json", action="store_true", help="the report as JSON, without any text of a question or an answer")
    options = parser.parse_args()
    found = {path.parent.name: judge(path.parent) for path in sorted(options.folder.glob("*/order.json"))}
    if not found:
        parser.error("there is no order in this folder")
    report = {"unit": "one Unicode code point", "no_proof": NO_PROOF, "tokens": TOKENS, "orders": found,
              "passed": all(one["as_told"] is True and not one["leaks"] for one in found.values())}
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(report, indent=2) if options.json else table(report))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())

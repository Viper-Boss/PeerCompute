"""A buyer who has read a part, loses the connection, comes back and whose confirmation arrives late.

At each of these moments the local address for programs (test_api.Desk) and the order page of another program of the same
owner (test_api.Page) are asked about the same order, the page's own scripts turn it into words, and both are compared
with the contract. What single tests show already is not repeated here: see test_staged.py, test_api.py, test_preview.py.
"""

import json
import re
import shutil
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from importlib.resources import files

import httpx
import pytest
from metered_world import STEP, Writer, make_world
from test_api import Desk, Page, publish
from test_staged import PIECES, SIZE, TEXT, confirmation, price, state, until

from peercompute import devchain
from peercompute.chain import ChainError
from peercompute.metered import StagedBuyer
from peercompute.protocol import fee_on, units

KEY = "0123456789abcdef-cross"
# What differs between two programs without being a statement about the order: clocks, and what only the one that reads has seen.
OWN = {"review_in", "deliver_in", "first_ms", "chars_per_s", "reconnects", "writing", "trouble"}
CLOSING = ("confirm", "reject", "claim")

# The real scripts of the page, with as much of a browser as they need to write their words.
BROWSER = """
const fs = require("node:fs"), vm = require("node:vm"), given = JSON.parse(fs.readFileSync(0, "utf8")), known = {};
class Node {
  constructor(tag) { Object.assign(this, {tag, kids: [], own: "", style: {}, dataset: {}, hidden: false, value: "", className: ""}); this.classList = {add() {}, toggle() {}, contains: name => this.className.split(" ").includes(name)}; }
  get childElementCount() { return this.kids.length; }
  get children() { return this.kids; }
  get firstElementChild() { return this.kids[0]; }
  get lastElementChild() { return this.kids[this.kids.length - 1]; }
  get lastChild() { return this.kids[this.kids.length - 1]; }
  get textContent() { return this.own + this.kids.map(k => k.textContent ?? k).join(" "); }
  set textContent(text) { this.own = String(text); this.kids = []; }
  get seen() { return this.hidden ? "" : [this.own, ...this.kids.map(k => k.seen ?? k)].filter(Boolean).join(" | "); }
  append(...more) { this.kids.push(...more); }
  prepend(...more) { this.kids.unshift(...more); }
  replaceChildren() { this.kids = []; }
  setAttribute() {} addEventListener(name, act) { this[name] = act; } scrollIntoView() {} contains() { return false; }
  querySelector() { return null; } querySelectorAll() { return []; }
}
const find = (node, own) => node.own === own ? node : node.kids?.map(k => find(k, own)).find(Boolean);
const $ = id => known[id] ||= new Node(id);
const context = {Node, find, URLSearchParams, console, location: {hash: "", pathname: "/"}, history: {}, sessionStorage: {getItem: () => ""},
  setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0, clearInterval() {}, fetch: () => new Promise(() => {}),
  document: {getElementById: $, createElement: tag => new Node(tag), querySelector: $, querySelectorAll: () => [], body: new Node("body"), activeElement: null}};
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[2], "utf8") + `
;globalThis.words = async given => {
  api = async path => path.endsWith("/continue") ? {...given.live.view, heard: given.heard} : given.live;
  loadStreamList = loadState = async () => {};
  showStreamList({offered: true, used: {spent: "0", held: "0"}, orders: given.orders});
  const list = $("s-list").kids.slice(1).map(k => k.seen);
  if (given.live) { watching = "key"; $("streams").hidden = false; await watch("key"); }
  if (given.heard != null) await find($("s-live"), "看过了，继续").click();
  return {toast: $("toast").own, list, steps: given.orders.map(v => streamSteps(v).map(s => s.name + " " + s.state)), live: $("s-live").seen};
};`, context);
context.words(given).then(said => process.stdout.write(JSON.stringify(said)));
"""


@pytest.fixture(scope="module")
def words(tmp_path_factory):
    """What the page writes about these views: the cards of the list, their steps, and the answer that is being read."""
    folder, web = tmp_path_factory.mktemp("page"), files("peercompute") / "web"
    names = re.findall(r'src="/static/(\w+\.js)"', (web / "hall.html").read_text(encoding="utf-8"))
    (folder / "page.js").write_text("\n".join((web / n).read_text(encoding="utf-8") for n in names), encoding="utf-8")
    (folder / "browser.js").write_text(BROWSER, encoding="utf-8")

    def ask(orders, live=None, heard=None):
        done = subprocess.run([shutil.which("node"), folder / "browser.js", folder / "page.js"], capture_output=True, encoding="utf-8",
                              input=json.dumps({"orders": orders, "live": live, "heard": heard}), timeout=30)
        assert done.returncode == 0, done.stderr[-800:]
        return json.loads(done.stdout)

    return ask


class Line(httpx.HTTPTransport):
    """The connection to the seller. While it is down nothing gets through, and an answer that is being read breaks off.
    Confirmations are written down, and those in `hold` get lost on the way: they are the ones that arrive late."""

    def __init__(self):
        super().__init__()
        self.down, self.hold, self.sent = threading.Event(), False, []

    def handle_request(self, request):
        confirms = request.url.path == "/v0/staged/confirm"
        if confirms:
            self.sent.append((str(request.url), request.read()))
        if self.down.is_set() or confirms and self.hold:
            raise httpx.ConnectError("lost")
        response = super().handle_request(request)
        if request.url.path == "/v0/staged/read":
            response.stream = _Breaking(response.stream, self.down)
        return response

    def again(self):
        """Everything that was ever sent arrives, once more or for the first time, the oldest last."""
        with httpx.Client(trust_env=False) as http:
            return [http.post(url, content=body, headers={"content-type": "application/json"}).json() for url, body in self.sent[::-1]]


class _Breaking(httpx.SyncByteStream):
    def __init__(self, inner, down):
        self.inner, self.down = inner, down

    def __iter__(self):
        for chunk in self.inner:
            if self.down.is_set():
                raise httpx.ReadError("lost")
            yield chunk

    def close(self):
        self.inner.close()


class Both:
    """A seller, and two programs of one buyer over one folder: one that programs ask, and the page."""

    def __init__(self, w, words):
        self.w, self.words, self.line = w, words, Line()
        publish(w)
        self.api = Desk(w)
        self.page = Page(w)
        self.connect()

    def connect(self):
        for requests in (self.api.requests, self.page.hall.streams):
            requests.client = httpx.Client(transport=self.line)
            for buyer in requests.buyers.values():
                buyer._base.http = requests.client

    @contextmanager
    def asking(self, work, *args, **more):
        """A request that goes on beside the test. If a check fails, it is let go instead of waited for."""
        pool = ThreadPoolExecutor(1)
        try:
            yield pool.submit(work, *args, **more)
        finally:
            self.line.hold = False
            self.line.down.clear()
            self.w.backend.go.set()
            pool.shutdown(wait=False)

    def restart(self):
        """Both programs end and are started again. Whatever they knew is what is in their files."""
        self.api.close()
        self.page.hall.close()
        self.api.open()
        self.page = Page(self.w)
        self.connect()

    def close(self):
        self.line.down.set()
        self.api.close()
        self.page.hall.close()

    @property
    def chain(self):
        return self.w.streams.chain

    @property
    def order(self):
        [found] = self.w.streams._rows("SELECT id FROM staged")
        return found["id"]

    def stream(self):
        """The buyer's record as it is in the file, which the page reads."""
        return self.page.hall.streams.buyers["staged"].record(self.order)

    def ask(self, **more):
        return self.api.ask(KEY, **more).json()

    def look(self):
        """What both say about the order now, after making sure that it is the same, and what the page makes of it."""
        def same():
            [mine], [shown] = self.api.http.get("/v1/orders").json()["orders"], self.page.said("GET", "streams")["orders"]
            return said_of_it(mine) == said_of_it(shown) and shown
        shown = until(same, 5)
        live = self.api.requests.progress(KEY) if self.api.requests._named(KEY) in self.api.requests.jobs else None
        said = self.words([shown], live)
        return shown, said["list"][0], dict(s.rsplit(" ", 1) for s in said["steps"][0]), said["live"]

    def events(self):
        """Everything that the contract of these orders ever said, and how often the model was run."""
        found = self.chain.w3.eth.get_logs({"address": self.w.streams.escrow, "fromBlock": 0})
        return [(e["transactionHash"], e["logIndex"]) for e in found], self.w.backend.calls

    def closed(self):
        [found] = self.w.closed()
        [paid] = self.chain.escrow.events.FeePaid.get_logs(from_block=0)
        return found["toBuyer"], found["toSeller"], paid["args"]["fee"]


@pytest.fixture
def both(rpc, tmp_path, words):
    made = []

    def new(**more):
        w = make_world(rpc, tmp_path, devchain.deploy(rpc), **{"backend": Writer(*PIECES), "staged": True, "delivery_window": 120, **more})
        made.append((w, b := Both(w, words)))
        return b

    yield new
    for w, b in made:
        b.close()
        w.close()


def said_of_it(view):
    paid = {k: v for k, v in view["payment"].items() if k not in ("next", "until", "code")}  # as above: only one of them reads
    return {k: v for k, v in view.items() if k not in OWN} | {"payment": paid}


def patience(seconds):
    return {**STEP, "confirm_wait": seconds}


@contextmanager
def lost_after(b, characters):
    """An answer is asked for, read and confirmed up to here, and there the connection is lost."""
    b.w.backend.gate_at = characters // 5
    with b.asking(b.ask) as asked:
        until(lambda: (j := next(iter(b.api.requests.jobs.values()), None)) and j.stream and j.stream.confirmed == characters)
        b.line.down.set()
        yield asked


def unfinished(view, card, steps):
    assert (view["state"], view["answer"], view["finish"]) == ("Funded", None, None) and view["reported"] is None
    assert steps == {"锁款": "done", "边写边收": "now", "你来决定": "ahead"}
    assert not re.search("已写完|已收完|提前结束|已交付", card)


# -- the same words at each moment -----------------------------------------------------------------------
def test_back_in_time_is_whole_for_both(both):
    """Lost and back while the seller still waits. What was confirmed twice or late counts once."""
    b = both(metered=patience(20))
    with lost_after(b, 10) as asked:
        view, card, steps, live = b.look()
        unfinished(view, card, steps)
        assert "正在接收" in live and "已收完" not in live and not asked.done()
        assert TEXT[:10] in live and view["confirmed"]["output"] == 10
        b.w.backend.go.set()
        until(lambda: b.w.streams.live[b.order].wanted == 16)  # no further than one step beyond the last confirmation
        unfinished(*b.look()[:3])
        b.line.hold = True  # back, but what it says gets lost
        b.line.down.clear()
        until(lambda: len({body for _, body in b.line.sent}) > 2 and b.api.requests.of(b.order).signed == 16)
        view, card, steps, _ = b.look()
        unfinished(view, card, steps)
        assert view["confirmed"]["output"] == 10, "said, but not heard"
        assert int(view["if_ended_now"]["most"]) == price(b.stream(), 16 + SIZE), "the seller may have it all the same"
        b.line.hold = False
        said = asked.result(30)
    assert said["choices"][0] == {"index": 0, "message": {"role": "assistant", "content": TEXT}, "finish_reason": "stop"}
    view, card, steps, live = b.look()
    assert (view["state"], view["answer"], view["finish"], view["confirmed"]["output"]) == ("Delivered", "ready", "complete", 40)
    assert "已写完" in card and "已收完" in live and steps["边写边收"] == "done" and steps["你来决定"] == "now"
    before = b.events()
    assert all(a == {"confirmed": 40, "over": True} for a in b.line.again() + b.line.again()), "nothing is taken back or added"
    assert said_of_it(b.look()[0]) == said_of_it(view) and b.events() == before and b.w.backend.calls == 1


@pytest.mark.parametrize("end", CLOSING)
def test_back_too_late_is_cut_for_both_and_only_the_confirmed_part_is_certain(both, end):
    """The seller waited in vain and has delivered what there was. Then the buyer returns, and its confirmation, too."""
    b = both(metered=patience(3))
    with lost_after(b, 10) as asked:
        b.w.backend.go.set()
        until(lambda: b.chain.order(b.order).state == "Delivered")
        view, card, steps, live = b.look()
        # Delivered by the seller, but not received here: neither may call it finished.
        assert (view["state"], view["answer"], view["finish"], view["count_differs"]) == ("Delivered", None, None, None)
        assert (view["reported"]["output"], view["confirmed"]["output"]) == (16, 10)
        assert "没有收完" in card and steps["边写边收"] == "now" and "正在接收" in live
        b.line.down.clear()
        said = asked.result(30)
    assert said["choices"][0]["message"]["content"] == TEXT[:16] and said["choices"][0]["finish_reason"] == "length"
    view, card, steps, live = b.look()
    assert (view["state"], view["answer"], view["finish"]) == ("Delivered", "ready", "unconfirmed")
    assert "等不到确认，提前结束" in card and "没有收完" not in card and steps["边写边收"] == "done" and "提前结束，可能不完整" in live
    # The late word changes nothing, whoever has it.
    stream, before = b.stream(), b.events()
    late = confirmation(b.w, b.api.requests.buyers["staged"], stream, 16)
    assert b.w.streams.confirm(late) == {"confirmed": 10, "over": True} and {a["confirmed"] for a in b.line.again()} == {10}
    with pytest.raises(ChainError):
        b.chain.deliver_use(b.order, stream.end.receipt.outputDigest, 5, 16, late)
    order = b.chain.order(b.order)
    assert (order.confirmed_output, order.output_units, b.events()) == (10, 16, before)
    # What each end gives, by the signed terms: all that was confirmed, and half or all of the one step beyond.
    due, whole = price(stream, 10), price(stream, 16)
    gross = due + (whole - due) // 2 if end == "reject" else whole
    if end == "claim":
        with pytest.raises(ChainError):
            b.chain.close("claim", b.order)
        b.w.advance(65)
        b.w.service.sweep()
    elif end == "confirm":
        assert b.api.http.post(f"/v1/orders/{b.order}/confirm").json()["state"] == "Settled"
    else:
        assert view["if"]["reject"]["back"] == str(stream.offer.cap - gross)
        assert b.page.said("POST", f"streams/{b.order}/reject", {"agreed": True})["state"] == "Rejected"
    fee = fee_on(gross, 100)
    assert b.closed() == (stream.offer.cap - gross, gross - fee, fee)
    view, card, steps, _ = b.look()
    assert (view["cost"], view["back"], view["fee"]) == (str(gross), str(stream.offer.cap - gross), str(fee))
    assert (view["confirmed"]["output"], view["finish"], view["actions"]) == (10, "unconfirmed", [])
    case = b.page.said("GET", f"orders/{b.order}/case")
    assert case["final"]["back"] == view["back"] and [e["characters"] for e in case["timeline"] if e["what"] == "confirmed"] == [[5, 10]]
    # And once more, after the end: the same order, the same answer, no further run, payment or event.
    after = b.events()
    assert b.w.streams.confirm(late)["confirmed"] == 10
    b.restart()
    again = b.ask()
    assert again["choices"] == said["choices"] and again["peercompute"]["state"] == view["state"] and b.events() == after
    assert b.look()[0]["cost"] == str(gross)


# -- lost for longer ----------------------------------------------------------------------------------------
def test_settled_while_away_can_still_be_read_to_the_end(both, monkeypatch):
    """Nobody came back during the review time, so it is paid. Both say that a part is missing here, and both can get it."""
    b = both(metered=patience(3))
    run = StagedBuyer.run
    monkeypatch.setattr(StagedBuyer, "run", lambda self, stream, on_text=None, wait=600: run(self, stream, on_text, min(wait, 5)))
    with lost_after(b, 10) as asked:
        b.w.backend.go.set()
        said = asked.result(30)
        assert said["error"]["code"] == "unreachable", "no answer that looks like a whole one"
    until(lambda: b.chain.order(b.order).state == "Delivered")
    _, card, _, live = b.look()
    assert "没有完成" in live and "没有收完" in card
    b.restart()
    b.w.advance(65)
    b.w.service.sweep()
    view, card, steps, _ = b.look()
    assert (view["state"], view["answer"], view["finish"], view["cost"]) == ("Settled", None, None, str(price(b.stream(), 16)))
    assert "没有收完" in card and "接着读取" in card and steps["边写边收"] == "now" and "退给你" in card
    b.line.down.clear()
    before = b.events()
    b.page.said("POST", f"streams/{b.order}/fetch", {"agreed": True})
    until(lambda: b.page.said("GET", "streams")["orders"][0]["answer"] == "ready")
    assert b.page.said("GET", f"streams/{b.order}/text")["text"] == TEXT[:16]
    view, card, steps, _ = b.look()
    assert (view["finish"], view["actions"]) == ("unconfirmed", []) and "没有收完" not in card and steps["边写边收"] == "done"
    b.page.hall.close()  # one program at a time may read on for a folder
    assert b.ask()["choices"][0] == {"index": 0, "message": {"role": "assistant", "content": TEXT[:16]}, "finish_reason": "length"}
    assert b.events() == before and b.chain.order(b.order).confirmed_output == 10


def test_confirmation_between_the_end_and_the_delivery(both, monkeypatch):
    """The answer has ended, but its delivery cannot be sent yet. A word that comes now is too late, and neither side counts it."""
    b = both(metered=patience(1))
    deliver, broken = b.chain.deliver_use, threading.Event()
    broken.set()

    def maybe(*args):
        if broken.is_set():
            raise ConnectionError
        return deliver(*args)
    monkeypatch.setattr(b.chain, "deliver_use", maybe)
    with lost_after(b, 10) as asked:
        b.w.backend.go.set()
        until(lambda: state(b.w, b.order) == "done" and b.order not in b.w.streams.live)
        b.line.down.clear()
        until(lambda: units(b.api.requests.of(b.order).text) == 16 and b.api.requests.of(b.order).signed == 16)
        view, card, steps, live = b.look()
        unfinished(view, card, steps)
        assert view["confirmed"]["output"] == 10 and "正在接收" in live
        assert int(view["if_ended_now"]["most"]) >= price(b.stream(), 16)
        broken.clear()
        b.w.service.sweep()
        said = asked.result(30)
    assert said["choices"][0]["finish_reason"] == "length" and said["peercompute"]["confirmed"]["output"] == 10
    view, _, _, live = b.look()
    assert (view["confirmed"]["output"], view["reported"]["output"], view["finish"]) == (10, 16, "unconfirmed") and "可能不完整" in live
    assert b.chain.order(b.order).confirmed_output == 10 and b.w.backend.calls == 1


# -- the late word "go on" ------------------------------------------------------------------------------------
def test_go_on_that_nobody_heard_is_not_called_done(both):
    """The first step was read and the connection is lost. Whoever says "go on" now is not told that it goes on."""
    b = both(metered=patience(5))
    with b.asking(b.api.stream, KEY, peercompute={"preview": True}) as asked:
        until(lambda: (j := next(iter(b.api.requests.jobs.values()), None)) and j.stream and j.stream.asked_at)
        b.line.down.set()
        now = b.api.requests.progress(KEY)
        said = b.api.http.post(f"/v1/orders/{b.order}/continue").json()
        assert "看过了，继续" in b.words([now["view"]], now)["live"]
        assert said["heard"] is False and said["confirmed"]["output"] == 0
        assert "还没有收到" in b.words([now["view"]], now, False)["toast"] and "已继续" in b.words([now["view"]], now, True)["toast"]
        until(lambda: b.chain.order(b.order).state == "Delivered")
        b.line.down.clear()
        heard, last = asked.result(30)
    assert heard == TEXT[:SIZE] and last["choices"][0]["finish_reason"] == "length" and last["peercompute"]["confirmed"]["output"] == 0
    assert b.look()[0]["finish"] == "unconfirmed" and b.chain.order(b.order).confirmed_output == 0 and b.w.backend.calls == 1

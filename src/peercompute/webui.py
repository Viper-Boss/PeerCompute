"""What the two local web pages share: who may call them, and how trouble is told in Chinese.

They listen on 127.0.0.1 only. That alone does not keep other programs, other users of this computer or web pages
out, so every request to /api needs a key that is new with each start. It stands in the part of the address that a
browser never sends (after #), the page keeps it for its own tab, and there is no cookie another port could receive.
"""

import hmac
import json
import secrets
import threading
import unicodedata
from contextlib import suppress
from importlib.resources import files
from typing import Annotated

import uvicorn
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from pydantic import AfterValidator, Field

from .buyer import BuyerError, LossUnknown, OverLossLimit, ProviderRefused, UnusableRecord
from .chain import UNREACHABLE, ChainError, Conflict, NodeSaid, NotSigned, Unsure
from .disputes import DisputeError
from .failover import Blocked
from .local import LockedError
from .protocol import ProtocolError
from .provider import BodyLimit
from .relay import NotConfirmed

def _really(said: bool) -> bool:
    if not said:
        raise ValueError("not agreed")
    return said


Yes = Annotated[bool, Field(strict=True), AfterValidator(_really)]  # `Literal[True]` would take a 1 as well
KEY_HEADER = "x-peercompute-key"
HEADERS = {
    "content-security-policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                               "base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "x-content-type-options": "nosniff", "x-frame-options": "DENY", "referrer-policy": "no-referrer",
    "cache-control": "no-store", "cross-origin-resource-policy": "same-origin",
}


class Problem(Exception):
    """Something to tell the user. `message` is written here, never taken from a seller."""

    def __init__(self, code: str, message: str, status: int = 409, retry_after: int | None = None, unsure: bool = False,
                 order: str | None = None):
        super().__init__(message)
        self.code, self.message, self.status, self.retry_after = code, message, status, retry_after
        self.order = order  # another one, which has to be looked at first
        self.unsure = unsure  # it may have happened or not: the page has to look before anybody tries again


# Codes of the seller's program. Only these words are shown, whatever else a seller sends.
REFUSALS = {
    "unconfirmed": "卖家的多台机器暂时联系不上，无法确认空位，所以不接新单。请稍后再试。", "no_seat": "卖家没有为这一单保留跨机名额，没有付款。",
    "no_fleet": "这个卖家程序没有开启跨机容量。", "paused": "卖家已暂停接单。", "busy": "卖家现在没有空位。", "full": "卖家的订单已满。",
    "expired": "报价已过期，请重新获取报价。", "reservation_over": "这份报价的预留已结束，请重新获取报价。",
    "too_many_reservations": "你最近有未付款的预留，卖家要求稍后再试。",
    "insufficient_balance": "你的测试币余额不足。", "no_price": "市场成交不足或行情已过期，卖家暂时无法自动报价。没有付款。",
    "rate_limited": "请求太频繁，请稍后再试。", "running": "卖家还在推理，请稍后再取。",
    "not_started": "卖家还没有开始处理，请稍后再取。", "refunded": "卖家无法完成这一单，正在退款。",
    "inference_failed": "卖家推理失败，正在退款。", "erased": "卖家已删除这份结果，无法再次取回。",
    "not_funded": "测试链上还没有这一单的付款。", "chain_unavailable": "卖家暂时连不上测试链。",
    "order_used": "这份报价已经付过款。", "price_changed": "价格刚刚更新，请重新获取报价。",
    "bad_settings": "设置无效。请检查：底价 ≤ 锚价 ≤ 封顶，浮幅为 0 到 10000 的整数，时段格式如 22:00-08:00。",
    "settings_changed": "设置刚刚在别处改过，请刷新后重试。", "no_idle_section": "配置文件里没有 [idle] 段，请先加上。",
    "restart_needed": "配置文件在启动后被改过。请先重启卖家程序，再从这里修改。",
    "edit_by_hand": "配置文件的写法较特殊，无法安全地自动修改。请手动修改后重启。",
    "other_mode": "固定价与浮动价之间的切换，需要修改配置文件并重启。",
    "idle_off": "闲时出售没有开启。", "still_paused": "暂时无法核对测试链上的订单，仍保持暂停。请稍后再试。",
    "not_metered": "这个卖家不提供按量计费。", "cancelled": "这一单已经取消。如果付过款，会全额退回。", "bad_request": "超过卖家允许的长度或金额，没有付款。",
    "stale": "两台电脑的时间相差太大，请校准时间后再试。", "bad_prompt": "问题与签名不符，或超过约定的长度。", "too_late": "剩余时间不够，卖家正在全额退款。", "unknown_order": "卖家不认识这一单。",
    "still_kept": "这次领取没有生效。款项可能已在别处领取，也可能暂时转不出来，仍由合约替你留着。请刷新核对。",
    "listing_moved": "这个挂牌刚刚在别处更新过，没有重复操作。请刷新后再看。",
    "needs_market": "这项功能需要用 --market 启动卖家程序。", "not_listed": "没有这个名称的有效挂牌。",
    "seller_loss_limit": "这一单在争议中可能让卖家损失太多，超过卖家自己设的每单损失限额，所以卖家不接。没有付款。可以换一个卖家。",
    "still_blocked": "现在还领不了，没有生效：币仍被暂停，或你的账户仍被冻结。款项继续由合约替你留着，恢复后再领。",
}
# About appeals, see disputes.py. None of these touches the money.
DISPUTES = {
    "no_register": "这条测试链没有争议登记合约，不能登记申诉。原有订单不受影响。", "bad_file": "本机的争议正文文件已损坏，程序没有改动它。",
    "no_order": "测试链上找不到这一单。", "bad_text": "请填写 1 到 4000 字的说明。", "bad_position": "没有这种复核意见。",
    "already_entered": "这一单已经登记过，原记录保持不变，不能改写。", "in_progress": "上一次登记可能还在处理，请稍后刷新查看。",
    "not_rejected": "只有已拒收的订单才能登记争议。", "not_allowed": "你不是这一单的当事方，或不能做这项登记。",
    "no_appeal": "卖家还没有对这次拒收提出申诉。", "no_review": "你没有可以更正的复核。", "no_change": "你的复核意见没有变化。",
    "earlier_rule": "这一单按旧的按量规则结算，不支持争议登记。",
    "case_closed": "这个争议已经结束，不再接受登记。", "too_late": "已超过登记期限。",
}
REFUSALS |= {"dispute_" + code: words for code, words in DISPUTES.items()}
# Names in the answers of the node, the contracts and the coin. Nothing else of what they say is looked at: "price" or "the limit" can be
# about anything there.
NODE_PHRASES = (
    ("WrongState", "state_changed", "订单状态已变化，请刷新后再看。"),
    ("BelowConfirmed", "confirmed", "已经确认收到的部分不能再争议。"), ("NotLess", "same_count", "双方计数相同，不需要按本机计数结算。"),
    ("TooLate", "too_late", "已超过期限，不能再这样操作。"), ("TooEarly", "too_early", "还没到允许操作的时间。"),
    ("InsufficientBalance", "insufficient_balance", "测试币余额不足。"),
    ("account is blacklisted", "coin_blocked", "有账户被模拟 USDC 的发行方冻结，这次转账没有发生，没有扣款。"),
    ("Pausable: paused", "coin_paused", "模拟 USDC 的发行方已暂停转账。没有扣款，请稍后再试。"),
    ("insufficient funds", "no_gas", "测试 ETH 不足，无法支付手续费。请先用 dev faucet 领取。"),
)
# Words of this program itself, looked for in this order.
PHRASES = (
    ("missing among the events", "incomplete", "测试链节点漏掉了部分事件，暂不显示账目。请稍后再试。"),
    ("have no record here", "older_records", "这个钱包在链上有付过款的订单，但这个文件夹里没有记录：可能恢复了旧备份，"
     "也可能是另一个文件夹或程序在用同一个钱包。为避免重复付款，先不下新单，这次没有付款。请运行 buyer reconcile 查看是哪些订单；"
     "看过之后，先关闭使用这个文件夹的程序，再运行 buyer reconcile --accept，就可以继续下单。"),
    ("not connected and checked", "read_only", "现在是离线只读，没有签名，没有发送交易，也没有付款。请先重新连接并核对。"),
    ("begun before the connection was checked", "interrupted", "这一步是测试链断开前开始的，已经停止，重连后不会自动继续。它没有签名，没有发送交易，也没有付款。"
     "请先在账单或订单里核对，需要时再重新操作。"),
    ("refused in the wallet", "wallet_refused", "你在模拟钱包里拒绝了签名。没有发送交易，没有付款。"),
    ("nobody answered in the wallet", "wallet_silent", "模拟钱包里一直没有人确认，请求已作废。没有发送交易，没有付款。"),
    ("switched to another account", "wallet_account", "模拟钱包切换到了另一个账户，没有签名。请换回原来的账户，再重新核对。"),
    ("switched to another chain", "wallet_chain", "模拟钱包切换到了另一条链，没有签名。请换回本机测试链，再重新核对。"),
    ("shows something else now", "wallet_changed", "要签的内容已经变化，没有签名。请重新核对钱包里的内容。"),
    ("no longer asks this", "wallet_over", "这个签名请求已经结束或作废。"),
    ("nobody agreed to this payment", "wallet_not_agreed", "模拟钱包里没有人同意这笔付款，或同意之后账户、链变更过。没有付款，请重新下单。"),
    ("the wallet is gone", "wallet_gone", "模拟钱包已经退出，没有签名。请重新启动本程序。"),
    ("paid already", "state_changed", "这一单已经付过款，不会再付第二次。"),
    ("promise of a seat", "no_seat", "卖家的跨机占位证明没有通过核对，没有付款。"),
    ("machines promised", "no_seat", "卖家的跨机占位证明没有通过核对，没有付款。"),
    ("more than was agreed", "too_much", "卖家发来的内容超过约定，已停止接收。"),
    ("has other limits", "bad_quote", "卖家的报价与请求不一致，没有付款。"),
    ("is above the limit", "over_budget", "价格超过你的预算，没有付款。"),
    ("the limit", "over_budget", "价格超过你的预算，没有付款。"),
    ("token approval succeeded", "approved_only", "最后一次检查没有通过，没有付款。测试币授权可能仍然保留。"),
    ("expired", "expired", "报价或挂牌已过期，没有付款。请重新获取报价。"),
    ("reservation is over", "reservation_over", "预留已结束，没有付款。请重新获取报价。"),
    ("half of a character", "bad_text", "问题里有不完整的字符，请检查后重新输入。没有付款。"),
    ("budget is below the price", "budget_too_small", "“花到多少就停”低于问题加第一段的价格，无法保证不超支。没有付款。"),
    ("budget below the maximum", "no_steps", "这个卖家用旧规则，不能设“花到多少就停”。没有付款。"),
    ("preview needs", "no_steps", "这个卖家用旧规则，不能先看一段再决定。没有付款。"),
    ("what the seller announced", "other_terms", "卖家签名的报价和公布的单价或条件不同，没有付款。请重新核对。"),
    ("insufficient balance", "insufficient_balance", "测试币余额不足，没有付款。"),
    ("listing changed", "listing_changed", "卖家刚刚修改了挂牌，没有付款。请重新查看。"),
    ("no common version", "other_version", "双方没有共同支持的版本，没有付款，也没有改用别的计费方式。"),
    ("another protocol", "other_version", "卖家使用另一种协议，没有付款。"),
    ("capabilities", "other_version", "卖家的能力声明无法识别或自相矛盾，没有付款。"),
    ("terms for paying by use", "other_version", "卖家的按量计费条款无法使用，或属于另一个市场。没有付款，也没有改用固定价。"),
    ("another market", "other_chain", "这笔订单属于另一个市场或测试链，请用对应的部署文件打开。"),
    ("differ", "listing_changed", "卖家给出的内容与挂牌不一致，没有付款。"),
    ("provider is", "seller_changed", "卖家的状态已变化，没有付款。"),
    ("this listing is", "listing_gone", "这个挂牌已下架或失效。"),
    ("no such listing", "listing_gone", "找不到这个挂牌。"),
    ("cannot reserve", "old_seller", "卖家的程序版本太旧，不能预留名额，没有付款。"),
    ("different request", "other_request", "这份报价已用于另一个问题，请重新获取报价。"),
    ("price", "bad_price", "卖家的报价没有通过价格核对，没有付款。"),
    *NODE_PHRASES,
    ("was exchanged since", "other_chain", "测试链已经换过，与启动时核对的不是同一条。没有发送交易，请重新启动本程序。"),
)


# Why a question may not go to a seller now, see failover.py. Always about another order, which the page names.
BLOCKED = {
    "unreachable": "连不上测试链，无法核对原来的订单。没有付款，问题没有发出。请稍后再查原单。",
    "maybe_paid": "有一单的付款结果还不确定。在它确定之前不能付新的款。没有付款，问题没有发出。",
    "unreadable": "有一单的本机记录已损坏，无法确认是否付过款。没有付款，问题没有发出。",
    "in_progress": "另一个程序正在处理订单，请稍后再查。",
    "not_delivered": "原单已锁款，卖家仍可能交付。请先取回结果，或等交付期限过后退款。",
    "refund_due": "原单已逾期，但款项还锁着。请先全额退款，再换卖家。",
    "undecided": "原单已经交付。请先验收或拒收，再决定是否换卖家。",
    "other_market": "同一个问题在另一个市场的订单还没有结束。没有付款，问题没有发给新的卖家。请用那个市场的部署文件先处理原单。",
    "same_question": "同一个问题的上一单还没有结束。没有付款，问题没有发给新的卖家。请先处理原单。",
    "already_switched": "这一单已经换过卖家，不会再付第二次。请查看替换后的订单。",
    "same_seller": "这就是原单的卖家，请选择其他卖家。",
    "no_record": "本机没有这笔原单的记录，无法切换。",
    "records_unread": "本机的订单文件夹现在读不了，不能确认以前的订单有没有付过款，所以不能下新的单。没有付款，问题没有发出。请先恢复这个文件夹，再重新下单。",
}


# Why a new order is not placed, see relay.py. Orders already paid are not touched by any of these.
NOT_CONFIRMED = {
    "cut off": "模拟断网：联系不上这个卖家所在的网段，不能确认报价和空位。没有付款。旧订单仍可查询和结算。",
    "unreachable": "连不上卖家，不能确认报价和空位。没有付款。", "no statement": "还没有收到这个挂牌的有效声明，不能确认空位。没有付款，请稍后刷新。",
    "old": "挂牌声明超过 15 秒没有更新，不能确认空位。没有付款，请刷新。", "expired": "挂牌声明已过期，不能确认空位。没有付款，请刷新。",
    "withdrawn": "卖家已声明撤下这个挂牌。没有付款。", "not listed": "声明与测试链上的挂牌不一致，可能刚刚改过价。没有付款，请刷新。",
    "unconfirmed": "卖家自己也无法确认空位，暂不接新单。没有付款。", "contradictory": "卖家的声明互相矛盾，两份都不采信。没有付款。",
}


# Two programs used one wallet at the same moment, see chain.Conflict. This is about any transaction, also one that ends an order that is paid.
CONFLICTS = {
    "number_taken": "另一个程序同时在用同一个钱包，先用掉了这个交易序号，所以测试链没有接受这次交易。这次操作没有生效，与价格无关，程序也不会自动重发。",
    "displaced": "另一个程序用同一个钱包发出的交易占用了同一个序号，并已经入块。这次操作没有生效，以后也不会生效，与价格无关，程序也不会自动重发。",
    "wallet_busy": "另一个程序正在使用同一个钱包，或刚刚改动了它的授权。为避免冲突，这次操作没有继续，没有生效，与价格无关。请稍后再试。",
}
# The same about the payment of an order.
NOT_PAID = {
    "number_taken": "这一单没有付款。另一个程序同时在用同一个钱包，先用掉了这个交易序号，所以测试链没有接受这笔交易。卖家的报价没有问题。要继续，请重新下单。",
    "displaced": "这一单没有付款，以后也不会扣款。另一个程序用同一个钱包发出的交易占用了同一个序号，并已经入块。卖家的报价没有问题。要继续，请重新下单。",
    "wallet_busy": "这一单没有付款。另一个程序正在使用同一个钱包，或刚刚改动了它的授权。卖家的报价没有问题。要继续，请稍后重新下单。",
}

UNSURE = "测试链没有回应，这次操作可能已经生效，也可能还没有。待核实：请稍后刷新，按原来的订单或挂牌核对，先不要重复操作。"
MAYBE_PAID = "待核实：测试链上还没有看到付款。报价到期前仍可能入账，请勿重复购买。"
ALLOWING = "待核实：授权测试币的交易已经发出，还没有结果。这一单还没有付款，请先不要重复操作。"
NEVER_PAID = "没有付款，报价已过期。这一单不会再扣款。"
STOPPED = "没有付款。这一单在付款之前就停下了。"
UNREACHED = "连不上测试链，暂时不知道订单状态。"
UNDER_WAY = "待核实：这一单有一笔交易已经发出，还没有入块。有结果之前不要重复操作，稍后会自动更新。"


def _own_limit(error: BuyerError, authorised: bool) -> Problem:
    left = "测试币授权可能仍然保留。" if authorised else ""
    if isinstance(error, OverLossLimit):
        return Problem("over_loss_limit", f"这一单在争议中最多可能让你损失 {plain(error.loss)} 模拟 USDC，超过你在本机设的每单损失限额 "
                       f"{plain(error.limit)}。没有付款，也没有运行。{left}", 402)
    return Problem("loss_limit_unreadable", "本机设了每单损失限额，但限额文件无法读取，或这一单可能的损失无法算出，所以不下新单。"
                   f"没有付款。请重新设置限额。{left}", 409)


def unpaid(trouble: Problem) -> Problem:
    """What stopped the payment of an order, said about the order."""
    return Problem(trouble.code, NOT_PAID[trouble.code], trouble.status) if trouble.code in NOT_PAID else trouble


def of_payment(payment: dict, trouble: Problem | None) -> tuple[str | None, str | None]:
    """Words and code for how a payment stands. What a job heard while it was unknown does not count once it is certain."""
    if payment["state"] == "unknown":
        return (trouble.message if trouble else {"payment": MAYBE_PAID, "authorisation": ALLOWING}.get(payment["about"])), (
            trouble.code if trouble else "maybe_paid")
    if trouble and (trouble.unsure or trouble.code in NOT_PAID and payment["state"] == "confirmed"):  # a block may be replaced by another
        trouble = None
    if trouble and trouble.code in NOT_PAID:
        return NOT_PAID[trouble.code], trouble.code
    if payment["code"] == "expired" and trouble is None:
        return NEVER_PAID, "expired"
    if trouble is None and payment["state"] in ("not_authorised", "authorised_unpaid") and payment["next"] != "wait":
        return STOPPED, None
    return trouble and trouble.message, trouble and trouble.code


def plain(units_of_coin: int) -> str:
    """1700 -> 0.0017"""
    whole, rest = divmod(units_of_coin, 1_000_000)
    return f"{whole}.{rest:06}".rstrip("0").rstrip(".")


def explain(error: BaseException) -> Problem:
    """Chinese words for whatever went wrong. Unknown errors are not quoted: they may contain what a seller wrote."""
    if isinstance(error, Problem):
        return error
    for one, authorised in ((error, False), (error.__cause__, True)):  # the cause, if it came after the allowance
        if isinstance(one, (OverLossLimit, LossUnknown)):
            return _own_limit(one, authorised)
    if isinstance(error, ProviderRefused):
        return Problem(error.code if error.code in REFUSALS else "refused",
                       REFUSALS.get(error.code, "卖家拒绝了这次请求。"), 409, error.retry_after)
    if isinstance(error, Unsure):
        return Problem("unsure", UNSURE, 503, unsure=True)
    if isinstance(error, Conflict):
        return Problem(error.code, CONFLICTS[error.code])
    if isinstance(error, NodeSaid):
        for phrase, code, words in NODE_PHRASES:
            if phrase in str(error):
                return Problem(code, words)
        return Problem("chain_refused", "测试链拒绝了这次交易，它没有生效。这不表示报价有问题。请刷新后查看订单状态。")
    if isinstance(error, DisputeError):
        return Problem("dispute_" + error.code, DISPUTES[error.code])
    if isinstance(error, Blocked):
        return Problem(error.code, BLOCKED[error.code], retry_after=error.wait, order=error.order)
    if isinstance(error, NotConfirmed):
        return Problem("not_confirmed", NOT_CONFIRMED[error.code])
    if isinstance(error, UnusableRecord):
        return Problem("bad_record", "本机的订单记录已损坏或属于别的买家，程序没有改动它。")
    if isinstance(error, LockedError):
        return Problem("locked", "另一个程序正在处理订单，请稍后再试。")
    if isinstance(error, (BuyerError, ProtocolError, ChainError)):
        quoted = isinstance(error.__cause__, (NodeSaid, *UNREACHABLE)) and "token approval succeeded" in str(error)
        for phrase, code, words in PHRASES:
            if code == "approved_only" if quoted else phrase in str(error):
                return Problem(code, words)
        if isinstance(error, NotSigned):
            return Problem("wallet", "模拟钱包没有通过核对，拒绝签名。没有发送交易。")
        if isinstance(error, ChainError):
            return Problem("chain", "测试链没有接受这次操作，或暂时连不上。请刷新后查看订单状态。", 503)
        return Problem("check_failed", "没有通过安全核对，操作已停止。")
    if isinstance(error, UNREACHABLE):  # a ConnectionError to the seller is one of them
        return Problem("unreachable", "连不上卖家或测试链。请刷新后查看状态。", 503)
    return Problem("internal", "程序遇到意外错误，请查看终端并刷新状态。", 500)


def label(text) -> str:
    """Words of a stranger: one line, no control or direction characters, not too long. The page shows them as text."""
    return " ".join("".join(c if unicodedata.category(c)[0] != "C" else " " for c in str(text)).split())[:200]


class Gate:
    """In front of everything. Refuses other host names (DNS rebinding), other origins and callers without the key."""

    def __init__(self, app, key: str, port: int | None):
        self.app, self.key = app, key.encode()
        self.hosts = {f"{name}:{port}".encode() for name in ("127.0.0.1", "localhost")}

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            if scope["type"] == "lifespan":
                await self.app(scope, receive, send)
            return
        sent = dict(scope["headers"])
        host, origin = sent.get(b"host", b""), sent.get(b"origin")
        refused = None
        if host not in self.hosts or origin is not None and origin != b"http://" + host:
            refused = JSONResponse({"error": "wrong_address", "message": "请从终端显示的地址打开。"}, 403)
        elif scope["path"].startswith("/api/") and not hmac.compare_digest(sent.get(KEY_HEADER.encode(), b""), self.key):
            refused = JSONResponse({"error": "no_key", "message": "请从终端显示的完整地址打开这个页面。"}, 401)

        async def guarded(message):
            if message["type"] == "http.response.start":
                own = {name.encode() for name in HEADERS}
                message = {**message, "headers": [h for h in message.get("headers", ()) if h[0].lower() not in own]
                           + [(k.encode(), v.encode()) for k, v in HEADERS.items()]}
            await send(message)

        await (refused or self.app)(scope, receive, guarded)


class Exact(JSONResponse):
    """Refuses numbers a browser would round: amounts travel as text."""

    def render(self, content) -> bytes:
        def check(value):
            if type(value) is int and abs(value) >= 2**53:
                raise ValueError("a number too large for a browser")
            for inner in value.values() if isinstance(value, dict) else value if isinstance(value, (list, tuple)) else ():
                check(inner)

        check(content)
        return json.dumps(content, ensure_ascii=False, allow_nan=False).encode("utf-8")


TYPES = {"html": "text/html; charset=utf-8", "js": "text/javascript; charset=utf-8", "css": "text/css; charset=utf-8"}


def new_app(pages: dict[str, str]) -> FastAPI:
    """`pages`: address -> file in the folder `web`. Nothing else is ever read from the disk."""
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, default_response_class=Exact)

    def serve(address: str, name: str) -> None:
        body = files("peercompute").joinpath("web", name).read_bytes()
        app.add_api_route(address, lambda: Response(body, media_type=TYPES[name.rsplit(".")[-1]]), methods=["GET"])

    for address, name in pages.items():
        serve(address, name)

    def trouble(_, error: Exception):
        problem = explain(error)
        said = {"error": problem.code, "message": problem.message, "retry_after_s": problem.retry_after,
                **({"order": problem.order} if problem.order else {})}
        return JSONResponse(said | {"unsure": True} if problem.unsure else said, problem.status)

    for kind in (Problem, BuyerError, ProtocolError, ChainError, LockedError, *UNREACHABLE):
        app.add_exception_handler(kind, trouble)

    @app.exception_handler(RequestValidationError)
    def invalid(_, error):  # the default echoes the input, which may contain the prompt
        return JSONResponse({"error": "invalid", "message": "填写的内容不完整或格式不对。"}, 422)

    return app


def protect(app: FastAPI, port: int, key: str | None = None, limit: int = 1_000_000) -> tuple[Gate, str]:
    key = key or secrets.token_urlsafe(32)
    return Gate(BodyLimit(app, limit), key, port), key


def serve(app: Gate, port: int, stop: threading.Event | None = None) -> None:
    """On this computer only, until Ctrl+C. No access log."""
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, access_log=False, log_level="warning"))
    with suppress(KeyboardInterrupt):
        server.run()
    if stop:
        stop.set()

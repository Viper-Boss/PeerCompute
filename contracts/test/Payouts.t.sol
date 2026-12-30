// SPDX-License-Identifier: AGPL-3.0-only
pragma solidity 0.8.30;

import {Payouts} from "../src/Payouts.sol";
import {PeerComputeEscrow as Escrow} from "../src/PeerComputeEscrow.sol";
import {PeerComputeMarket as Market} from "../src/PeerComputeMarket.sol";
import {PeerComputeMetered as Metered} from "../src/PeerComputeMetered.sol";
import {PeerComputeStaged as Staged} from "../src/PeerComputeStaged.sol";
import {SimulatedUSDC} from "../src/SimulatedUSDC.sol";
import {Vm} from "./Staged.t.sol";

/// Six contracts, one coin whose issuer blocks and pauses, and books kept here by the written rules alone.
contract PayoutsTest {
    Vm constant vm = Vm(address(uint160(uint256(keccak256("hevm cheat code")))));
    uint256 constant SELLER_KEY = 0xA11CE;
    uint256 constant BUYER_KEY = 0xB0B;
    uint256 constant START = 1_000_000_000;
    uint256 constant CAP = 10_000_000;
    address constant MAINTENANCE = address(0xFEE);
    address constant STRANGER = address(0x5757);
    uint64 constant IN_PRICE = 100_333;
    uint64 constant OUT_PRICE = 400_777;
    address buyer;
    address seller;
    SimulatedUSDC usd;
    address[6] on; // escrow, market, metered direct, metered market, staged direct, staged market

    struct Item {
        uint8 where;
        bytes32 id;
        uint256 amount;
        uint8 state; // 1 funded, 2 delivered, 3 over
        uint256 charge; // reported, for those paid by use
        uint256 confirmed;
        uint64 used;
        uint64 made;
        uint64 seen;
        uint64 deadline;
    }

    Item[] items;
    uint256 nonce;
    uint256[6] open;
    int256 buyerGain;
    uint256 sellerGain;
    uint256 fees;
    uint256[5] happened; // paid, delivered, ended, ended with a debt, collected

    function setUp() public {
        vm.warp(1_800_000_000);
        (buyer, seller) = (vm.addr(BUYER_KEY), vm.addr(SELLER_KEY));
        usd = new SimulatedUSDC();
        on = [
            address(new Escrow(usd, CAP)), address(new Market(usd, CAP, MAINTENANCE)),
            address(new Metered(usd, CAP, address(0))), address(new Metered(usd, CAP, MAINTENANCE)),
            address(new Staged(usd, CAP, address(0))), address(new Staged(usd, CAP, MAINTENANCE))
        ];
        usd.mint(buyer, START);
        for (uint256 i; i < 6; i++) {
            vm.prank(buyer);
            usd.approve(on[i], type(uint256).max);
        }
    }

    // -- one order in any of the six ----------------------------------------------------------------
    function _by(uint256 key, bytes32 digest) internal pure returns (bytes memory) {
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(key, digest);
        return abi.encodePacked(r, s, v);
    }

    /// The call that pays a new order, its id and its amount. `size`: base units, or characters.
    function _paying(uint256 where, uint256 size) internal returns (bytes memory call, bytes32 id, uint256 amount) {
        uint64 until = uint64(block.timestamp + 60);
        bytes32 n = bytes32(++nonce);
        if (where < 2) {
            Escrow.Quote memory q = Escrow.Quote(buyer, seller, address(usd), size, "t", until, 120, 300, n);
            id = Escrow(on[where]).orderIdOf(q);
            return (abi.encodeCall(Escrow.fund, (q, _by(SELLER_KEY, id))), id, size);
        }
        bytes32 unit = Metered(on[2]).UNIT();
        amount = (uint256(IN_PRICE) * 50 + uint256(OUT_PRICE) * size) / 1000;
        if (where < 4) {
            Metered.Quote memory q =
                Metered.Quote(buyer, seller, address(usd), unit, IN_PRICE, OUT_PRICE, 50, uint64(size), "t", until, 120, 300, n);
            id = Metered(on[where]).orderIdOf(q);
            call = abi.encodeCall(Metered.fund, (q, _by(SELLER_KEY, id)));
        } else {
            Staged.Quote memory q = Staged.Quote(
                buyer, seller, address(usd), unit, IN_PRICE, OUT_PRICE, 50, uint64(size), 10, 30, bytes32(0), "t", until, 120, 300, n
            );
            id = Staged(on[where]).orderIdOf(q);
            call = abi.encodeCall(Staged.fund, (q, _by(SELLER_KEY, id)));
        }
    }

    function _call(address who, uint256 where, bytes memory data) internal returns (bool ok) {
        vm.prank(who);
        (ok,) = on[where].call(data);
    }

    function _fund(uint256 where, uint256 size) internal returns (bool ok) {
        (bytes memory call, bytes32 id, uint256 amount) = _paying(where, size);
        ok = _call(buyer, where, call);
        if (!ok) return false;
        items.push(Item(uint8(where), id, amount, 1, amount, 0, 50, uint64(size), 0, uint64(block.timestamp + 120)));
        open[where] += amount;
        buyerGain -= int256(amount);
        require(!_call(buyer, where, call), "the same payment twice");
    }

    function _charge(uint256 used, uint256 made) internal pure returns (uint256) {
        return (IN_PRICE * used + OUT_PRICE * made) / 1000;
    }

    function _deliver(Item storage o, uint64 made, uint64 seen) internal returns (bool ok) {
        bytes memory call;
        if (o.where < 2) {
            call = abi.encodeCall(Escrow.deliver, (o.id, keccak256("out")));
        } else if (o.where < 4) {
            call = abi.encodeCall(Metered.deliver, (o.id, keccak256("out"), 50, made));
        } else {
            seen = made > 10 + seen ? made - 10 : seen > made ? made : seen;
            Staged.Progress memory p = Staged.Progress(seen == 0 ? 0 : 50, seen, "x");
            bytes memory said = seen == 0 ? bytes("") : _by(BUYER_KEY, Staged(on[o.where]).progressHash(o.id, p));
            call = abi.encodeCall(Staged.deliver, (o.id, keccak256("out"), 50, made, p, said));
        }
        ok = _call(seller, o.where, call);
        if (!ok) return false;
        o.state = 2;
        o.deadline = uint64(block.timestamp + 300);
        if (o.where >= 2) {
            (o.made, o.charge) = (made, _charge(50, made));
            if (o.where >= 4 && seen > 0) (o.seen, o.confirmed) = (seen, _charge(50, seen));
        }
        require(!_call(seller, o.where, call), "the same delivery twice");
    }

    /// `way`: 0 confirm, 1 claim, 2 reject, or dispute where only that exists, 3 refund.
    function _end(Item storage o, uint256 way, address who) internal returns (bool ok) {
        bytes memory call;
        uint256 gross;
        if (way < 2) {
            call = way == 0 ? abi.encodeCall(Escrow.confirm, (o.id)) : abi.encodeCall(Escrow.claim, (o.id));
            gross = o.charge;
        } else if (way == 3) {
            call = abi.encodeCall(Escrow.refund, (o.id));
        } else if (o.where < 2) {
            call = abi.encodeCall(Escrow.reject, (o.id));
            gross = o.amount / 2;
        } else if (o.where < 4) {
            call = abi.encodeCall(Metered.dispute, (o.id, 50, o.made / 2));
            uint256 agreed = _charge(50, o.made / 2);
            gross = agreed + (o.charge - agreed) / 2;
        } else {
            call = abi.encodeCall(Staged.reject, (o.id));
            gross = o.confirmed + (o.charge - o.confirmed) / 2;
        }
        uint256 owedBefore = Payouts(on[o.where]).totalOwed();
        ok = _call(who, o.where, call);
        if (!ok) return false;
        uint256 fee = o.where % 2 == 1 ? gross / 100 : 0;
        o.state = 3;
        open[o.where] -= o.amount;
        buyerGain += int256(o.amount - gross);
        sellerGain += gross - fee;
        fees += fee;
        if (Payouts(on[o.where]).totalOwed() > owedBefore) happened[3]++;
        require(!_call(who, o.where, call), "the same end twice");
    }

    // -- what must always hold ----------------------------------------------------------------------
    function _has(address who) internal view returns (uint256 sum) {
        sum = usd.balanceOf(who);
        for (uint256 i; i < 6; i++) sum += Payouts(on[i]).owed(who);
    }

    function _check() internal view {
        uint256 all = usd.balanceOf(buyer) + usd.balanceOf(seller) + usd.balanceOf(MAINTENANCE);
        for (uint256 i; i < 6; i++) {
            Payouts p = Payouts(on[i]);
            uint256 held = usd.balanceOf(on[i]);
            require(p.totalOwed() == p.owed(buyer) + p.owed(seller) + p.owed(MAINTENANCE), "debts");
            require(held == open[i] + p.totalOwed(), "a contract holds exactly its open orders and its debts");
            require(i % 2 == 1 || p.owed(MAINTENANCE) == 0, "direct orders are free");
            all += held;
        }
        require(all == START, "coins appeared or vanished");
        require(int256(_has(buyer)) == int256(START) + buyerGain, "buyer");
        require(_has(seller) == sellerGain && _has(MAINTENANCE) == fees, "seller and fee");
    }

    // -- tests --------------------------------------------------------------------------------------
    /// Forty steps in any order, with blocked accounts, pauses and time passing. The books are compared after each.
    function testFuzz_books_always_agree(uint256 seed) public {
        address[3] memory parties = [buyer, seller, MAINTENANCE];
        for (uint256 step; step < 40; step++) {
            seed = uint256(keccak256(abi.encode(seed)));
            uint256 what = seed % 16;
            uint256 pick = seed >> 32;
            if (what < 4 || items.length == 0) {
                uint256 where = pick % 6;
                if (_fund(where, where < 2 ? 1 + (pick >> 8) % 5_000 : 1 + (pick >> 8) % 60)) happened[0]++;
            } else if (what < 11) {
                Item storage o = items[pick % items.length];
                if (o.state == 1 && what < 9) {
                    if (_deliver(o, uint64((pick >> 16) % (uint256(o.made) + 1)), uint64((pick >> 32) % 50))) happened[1]++;
                } else if (_end(o, (pick >> 16) % 4, (pick >> 24) % 4 == 0 ? STRANGER : (pick >> 24) % 4 == 1 ? seller : buyer)) {
                    happened[2]++;
                }
            } else if (what == 11) {
                usd.blacklist(parties[pick % 3]);
            } else if (what == 12) {
                if (pick % 3 == 0) usd.pause();
            } else if (what == 13) {
                vm.warp(block.timestamp + pick % 200);
            } else if (what == 14) {
                if (usd.paused()) usd.unpause();
                for (uint256 k; k < 3; k++) if (usd.isBlacklisted(parties[k])) usd.unBlacklist(parties[k]);
            } else {
                address who = parties[pick % 3];
                uint256 where = (pick >> 8) % 6;
                for (uint256 k; k < 18 && pick % 5 > 0 && Payouts(on[where]).owed(who) == 0; k++) {
                    (who, where) = (parties[k % 3], (where + (k % 3 == 2 ? 1 : 0)) % 6); // mostly where there is something
                }
                uint256 due = Payouts(on[where]).owed(who);
                uint256 had = usd.balanceOf(who);
                bool ok = _call(STRANGER, where, abi.encodeCall(Payouts.withdraw, (who)));
                require(ok == (due > 0 && !usd.isBlacklisted(who) && !usd.paused()), "withdrawal");
                require(usd.balanceOf(who) == had + (ok ? due : 0), "goes to its owner only");
                if (ok) happened[4]++;
            }
            _check();
        }
        _settle(parties);
    }

    /// Whatever happened, everybody can get everything in the end.
    function _settle(address[3] memory parties) internal {
        if (usd.paused()) usd.unpause();
        for (uint256 k; k < 3; k++) if (usd.isBlacklisted(parties[k])) usd.unBlacklist(parties[k]);
        vm.warp(block.timestamp + 1000);
        for (uint256 i; i < items.length; i++) {
            if (items[i].state < 3) require(_end(items[i], items[i].state == 1 ? 3 : 1, STRANGER), "stuck");
        }
        for (uint256 i; i < 6; i++) {
            for (uint256 k; k < 3; k++) {
                if (Payouts(on[i]).owed(parties[k]) > 0) Payouts(on[i]).withdraw(parties[k]);
            }
            require(usd.balanceOf(on[i]) == 0, "something is left");
        }
        _check();
    }

    /// Each contract, each end, each party blocked: the others are paid at once.
    function test_a_blocked_account_holds_up_nobody_else() public {
        address[3] memory parties = [buyer, seller, MAINTENANCE];
        for (uint256 where; where < 6; where++) {
            for (uint256 way; way < 4; way++) {
                for (uint256 k; k < 3; k++) {
                    require(_fund(where, where < 2 ? 1_001 : 47), "fund");
                    Item storage o = items[items.length - 1];
                    if (way < 3) require(_deliver(o, 45, 40), "deliver");
                    vm.warp(block.timestamp + (way == 1 ? 301 : way == 3 ? 121 : 0));
                    usd.blacklist(parties[k]);
                    require(_end(o, way, way == 1 || way == 3 ? STRANGER : buyer), "the end is not held up");
                    for (uint256 other; other < 3; other++) {
                        if (other != k) require(Payouts(on[where]).owed(parties[other]) == 0, "paid at once");
                    }
                    _check();
                    uint256 due = Payouts(on[where]).owed(parties[k]);
                    if (due > 0) {
                        require(!_call(parties[k], where, abi.encodeCall(Payouts.withdraw, (parties[k]))), "still blocked");
                    }
                    usd.unBlacklist(parties[k]);
                    if (due > 0) require(Payouts(on[where]).withdraw(parties[k]) == due, "collected");
                    vm.expectRevert(Payouts.NothingOwed.selector);
                    Payouts(on[where]).withdraw(parties[k]);
                    _check();
                }
            }
        }
    }

    /// While everything is paused no deadline runs out against a side that could not act.
    function test_orders_end_during_a_pause() public {
        for (uint256 where; where < 6; where++) {
            require(_fund(where, where < 2 ? 1_001 : 47), "fund");
            Item storage o = items[items.length - 1];
            require(_deliver(o, 45, 40), "deliver");
            usd.pause();
            require(!_fund(where, 5), "nothing new is paid");
            require(_end(o, 2, buyer), "the buyer can still object in time");
            _check();
            require(usd.balanceOf(on[where]) == o.amount && Payouts(on[where]).totalOwed() == o.amount, "all is kept");
            usd.unpause();
            Payouts(on[where]).withdraw(buyer);
            Payouts(on[where]).withdraw(seller);
            if (where % 2 == 1) Payouts(on[where]).withdraw(MAINTENANCE);
            require(usd.balanceOf(on[where]) == 0, "all is collected");
        }
    }

    /// Too little gas must not turn a payment that would have worked into a debt.
    function testFuzz_little_gas_makes_no_debt(uint256 gas_, uint8 where_) public {
        uint256 where = where_ % 6;
        require(_fund(where, where < 2 ? 1_001 : 47), "fund");
        Item storage o = items[items.length - 1];
        require(_deliver(o, 45, 40), "deliver");
        vm.prank(buyer);
        (bool ok,) = on[where].call{gas: 20_000 + gas_ % 250_000}(abi.encodeCall(Escrow.confirm, (o.id)));
        require(Payouts(on[where]).totalOwed() == 0, "a debt without a reason");
        require(ok == (usd.balanceOf(on[where]) == 0), "all or nothing");
    }

    /// 1% of what was earned, rounded down, whatever was locked. Nothing without a market.
    function testFuzz_fee_only_on_what_is_earned(uint256 amount, bool rejected) public {
        amount = 1 + amount % CAP;
        for (uint256 where; where < 2; where++) {
            uint256 had = usd.balanceOf(MAINTENANCE);
            require(_fund(where, amount), "fund");
            Item storage o = items[items.length - 1];
            require(_deliver(o, 0, 0) && _end(o, rejected ? 2 : 0, buyer), "end");
            uint256 earned = rejected ? amount / 2 : amount;
            require(usd.balanceOf(MAINTENANCE) - had == (where == 1 ? earned / 100 : 0), "fee");
        }
        _check();
    }

    function test_the_random_steps_reach_everything() public {
        for (uint256 i; i < 60; i++) {
            testFuzz_books_always_agree(uint256(keccak256(abi.encode("reach", i))));
            delete items;
        }
        require(happened[0] > 300 && happened[1] > 150 && happened[2] > 60, "too few orders");
        require(happened[3] > 20 && happened[4] > 5, "too few debts");
    }
}

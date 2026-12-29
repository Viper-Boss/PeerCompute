// SPDX-License-Identifier: AGPL-3.0-only
pragma solidity 0.8.30;

import {PeerComputeDisputes as Disputes} from "../src/PeerComputeDisputes.sol";
import {PeerComputeStaged as Staged} from "../src/PeerComputeStaged.sol";
import {PickyUSD} from "./Market.t.sol";

interface Vm {
    function addr(uint256 key) external pure returns (address);
    function sign(uint256 key, bytes32 digest) external pure returns (uint8 v, bytes32 r, bytes32 s);
    function prank(address sender) external;
    function startPrank(address sender) external;
    function stopPrank() external;
    function warp(uint256 timestamp) external;
    function expectRevert(bytes calldata data) external;
    function expectRevert(bytes4 selector) external;
}

contract StagedTest {
    Vm constant vm = Vm(address(uint160(uint256(keccak256("hevm cheat code")))));
    uint256 constant SELLER_KEY = 0xA11CE;
    uint256 constant BUYER_KEY = 0xB0B;
    uint256 constant START = 100_000_000;
    address constant MAINTENANCE = address(0xFEE);
    address seller;
    address buyer;
    PickyUSD usd;
    Staged market;
    Staged direct;
    uint256 nonce;

    function setUp() public {
        vm.warp(1_800_000_000);
        (seller, buyer) = (vm.addr(SELLER_KEY), vm.addr(BUYER_KEY));
        usd = new PickyUSD();
        market = new Staged(usd, 10_000_000, MAINTENANCE);
        direct = new Staged(usd, 10_000_000, address(0));
        usd.mint(buyer, START);
        vm.startPrank(buyer);
        usd.approve(address(market), type(uint256).max);
        usd.approve(address(direct), type(uint256).max);
        vm.stopPrank();
    }

    function _quote(uint64 inPrice, uint64 outPrice, uint64 maxIn, uint64 maxOut, uint64 step)
        internal
        returns (Staged.Quote memory)
    {
        return Staged.Quote(
            buyer, seller, address(usd), market.UNIT(), inPrice, outPrice, maxIn, maxOut, step, 30, bytes32(0),
            keccak256("terms"), uint64(block.timestamp + 60), 120, 300, bytes32(++nonce)
        );
    }

    function _fund(Staged on, Staged.Quote memory q) internal returns (bytes32 id) {
        bytes memory signature = _by(SELLER_KEY, on.orderIdOf(q));
        vm.prank(buyer);
        id = on.fund(q, signature);
    }

    function _by(uint256 key, bytes32 digest) internal pure returns (bytes memory) {
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(key, digest);
        return abi.encodePacked(r, s, v);
    }

    function _confirmed(uint64 used, uint64 made) internal pure returns (Staged.Progress memory) {
        return Staged.Progress(used, made, keccak256("text"));
    }

    /// `seen` zero: nothing was confirmed.
    function _deliver(Staged on, bytes32 id, uint64 used, uint64 made, uint64 seen) internal {
        Staged.Progress memory p = _confirmed(used, seen);
        bytes memory signature = seen == 0 ? bytes("") : _by(BUYER_KEY, on.progressHash(id, p));
        vm.prank(seller);
        on.deliver(id, keccak256("out"), used, made, p, signature);
    }

    function _held(address who) internal view returns (uint256) {
        return usd.balanceOf(who);
    }

    function testRejectingAfterReadingAllSavesHalfAStepAtMost() public {
        bytes32 id = _fund(market, _quote(100_000, 400_000, 1000, 1000, 100)); // 5 + 603: 241700
        _deliver(market, id, 5, 603, 550);
        vm.prank(buyer);
        market.reject(id); // confirmed: 500 + 220000, the rest 21200 is split
        uint256 gross = 220_500 + 10_600;
        require(_held(seller) == gross - gross / 100 && _held(MAINTENANCE) == gross / 100, "seller and fee");
        require(_held(buyer) == START - gross && _held(address(market)) == 0, "buyer");
    }

    function testConfirmedToTheEndNothingIsLeftToDispute() public {
        bytes32 id = _fund(direct, _quote(0, 1000, 1, 1000, 10));
        _deliver(direct, id, 1, 900, 900);
        vm.startPrank(buyer);
        vm.expectRevert(Staged.BelowConfirmed.selector);
        direct.dispute(id, 1, 899);
        direct.reject(id); // stays on record, and costs the seller nothing
        vm.stopPrank();
        require(direct.getOrder(id).state == Staged.State.Rejected && _held(seller) == 900, "paid in full");
        require(_held(MAINTENANCE) == 0, "direct is free");
    }

    function testNoReportBeyondOneStep() public {
        bytes32 id = _fund(market, _quote(0, 1000, 1, 1000, 10));
        Staged.Progress memory p = _confirmed(1, 100);
        bytes memory signature = _by(BUYER_KEY, market.progressHash(id, p));
        vm.startPrank(seller);
        vm.expectRevert(Staged.BeyondStep.selector);
        market.deliver(id, keccak256("out"), 1, 111, p, signature);
        vm.expectRevert(Staged.BeyondStep.selector);
        market.deliver(id, keccak256("out"), 1, 11, p, "");
        vm.expectRevert(Staged.OverLimit.selector);
        market.deliver(id, keccak256("out"), 1, 1001, p, signature);
        market.deliver(id, keccak256("out"), 1, 110, p, signature);
        vm.expectRevert(abi.encodeWithSelector(Staged.WrongState.selector, Staged.State.Delivered));
        market.deliver(id, keccak256("out"), 1, 110, p, signature);
        vm.stopPrank();
    }

    function testOnlyAFittingConfirmationOfTheBuyerCounts() public {
        bytes32 id = _fund(market, _quote(1000, 1000, 10, 1000, 10));
        bytes32 other = _fund(market, _quote(1000, 1000, 10, 1000, 10));
        Staged.Progress memory p = _confirmed(5, 100);
        bytes memory own = _by(SELLER_KEY, market.progressHash(id, p));
        bytes memory ofOther = _by(BUYER_KEY, market.progressHash(other, p));
        bytes memory elsewhere = _by(BUYER_KEY, direct.progressHash(id, p));
        bytes memory good = _by(BUYER_KEY, market.progressHash(id, p));
        vm.startPrank(seller);
        vm.expectRevert(Staged.BadConfirmation.selector);
        market.deliver(id, keccak256("out"), 5, 105, p, own);
        vm.expectRevert(Staged.BadConfirmation.selector);
        market.deliver(id, keccak256("out"), 5, 105, p, ofOther);
        vm.expectRevert(Staged.BadConfirmation.selector);
        market.deliver(id, keccak256("out"), 5, 105, p, elsewhere);
        vm.expectRevert(Staged.BadConfirmation.selector);
        market.deliver(id, keccak256("out"), 6, 105, p, good); // another question length
        vm.expectRevert(Staged.BadConfirmation.selector);
        market.deliver(id, keccak256("out"), 5, 99, p, good); // less than was confirmed
        p.outputUnits = 101;
        vm.expectRevert(Staged.BadConfirmation.selector);
        market.deliver(id, keccak256("out"), 5, 105, p, good);
        vm.stopPrank();
    }

    function testEverythingEndsOnce() public {
        bytes32 id = _fund(market, _quote(0, 1000, 1, 1000, 10));
        vm.prank(seller);
        market.refund(id);
        vm.expectRevert(abi.encodeWithSelector(Staged.WrongState.selector, Staged.State.Refunded));
        market.refund(id);
        require(_held(buyer) == START, "all back, once");
        id = _fund(market, _quote(0, 1000, 1, 1000, 10));
        _deliver(market, id, 1, 10, 0);
        uint64 reviewBy = market.getOrder(id).reviewBy;
        vm.expectRevert(Staged.NotAllowed.selector);
        market.reject(id);
        vm.warp(reviewBy + 1);
        vm.prank(buyer);
        vm.expectRevert(abi.encodeWithSelector(Staged.TooLate.selector, reviewBy));
        market.reject(id);
        market.claim(id);
        vm.expectRevert(abi.encodeWithSelector(Staged.WrongState.selector, Staged.State.Settled));
        market.claim(id);
        vm.prank(buyer);
        vm.expectRevert(abi.encodeWithSelector(Staged.WrongState.selector, Staged.State.Settled));
        market.reject(id);
        require(_held(buyer) == START - 10 && _held(address(market)) == 0, "paid once");
    }

    function testStepAndPatienceMustMakeSense() public {
        Staged.Quote memory q = _quote(0, 1000, 1, 1000, 0);
        bytes memory signature = _by(SELLER_KEY, market.orderIdOf(q));
        vm.startPrank(buyer);
        vm.expectRevert(abi.encodeWithSelector(Staged.InvalidQuote.selector, "step"));
        market.fund(q, signature);
        q.step = 1;
        q.patience = q.deliveryWindow;
        vm.expectRevert(abi.encodeWithSelector(Staged.InvalidQuote.selector, "step"));
        market.fund(q, signature);
        vm.stopPrank();
    }

    /// The register of appeals was written for the other contracts. The part of an order that it reads is the same here.
    function testTheRegisterUnderstandsTheseOrders() public {
        address[] memory known = new address[](1);
        known[0] = address(market);
        Disputes register = new Disputes(known);
        bytes32 id = _fund(market, _quote(0, 1000, 1, 1000, 10));
        _deliver(market, id, 1, 10, 0);
        vm.prank(seller);
        vm.expectRevert(Disputes.NotRejected.selector);
        register.appeal(address(market), id, keccak256("why"));
        vm.prank(buyer);
        market.reject(id);
        vm.expectRevert(Disputes.NotAllowed.selector);
        register.appeal(address(market), id, keccak256("why"));
        uint256 before = _held(seller);
        vm.prank(seller);
        register.appeal(address(market), id, keccak256("why"));
        vm.prank(buyer);
        register.withdrawRejection(address(market), id, keccak256("mistake"));
        require(register.getCase(id).rejectionWithdrawn && _held(seller) == before, "entered, no money moved");
    }

    /// Whatever is reported, confirmed and disputed: the loss of either side stays within what both signed.
    function testFuzzLossIsLimited(uint64 inPrice, uint64 outPrice, uint16 used, uint16 made, uint16 seen, uint16 step, uint16 mine)
        public
    {
        inPrice %= 50_000;
        outPrice = outPrice % 50_000 + 1000;
        if (step == 0) step = 1;
        if (seen > made) seen = made;
        if (made - seen > step) seen = made - step;
        bytes32 id = _fund(market, _quote(inPrice, outPrice, type(uint16).max, type(uint16).max, step));
        _deliver(market, id, used, made, seen);
        uint256 charge = market.chargeFor(inPrice, outPrice, used, made);
        uint256 risk = market.chargeFor(0, outPrice, 0, step) + 1;
        if (seen == 0) risk += market.chargeFor(inPrice, 0, used, 0) + 1;
        uint256 gross;
        vm.startPrank(buyer);
        if (mine >= seen && mine < made) {
            market.dispute(id, used, mine);
            uint256 common = market.chargeFor(inPrice, outPrice, used, mine);
            gross = common + (charge - common) / 2;
        } else {
            market.reject(id);
            uint256 common = seen == 0 ? 0 : market.chargeFor(inPrice, outPrice, used, seen);
            gross = common + (charge - common) / 2;
        }
        vm.stopPrank();
        require(charge - gross <= risk / 2 + 1, "more than half of what was open");
        require(_held(buyer) == START - gross && _held(address(market)) == 0, "buyer");
        require(_held(MAINTENANCE) == gross / 100 && _held(seller) == gross - gross / 100, "seller and fee");
    }
}

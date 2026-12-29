// SPDX-License-Identifier: AGPL-3.0-only
pragma solidity 0.8.30;

import {PeerComputeMetered as Metered} from "../src/PeerComputeMetered.sol";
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

contract MeteredTest {
    Vm constant vm = Vm(address(uint160(uint256(keccak256("hevm cheat code")))));
    uint256 constant SELLER_KEY = 0xA11CE;
    uint256 constant START = 100_000_000;
    address constant BUYER = address(0xB0B);
    address constant MAINTENANCE = address(0xFEE);
    address seller;
    PickyUSD usd;
    Metered market;
    Metered direct;
    uint256 nonce;

    function setUp() public {
        vm.warp(1_800_000_000);
        seller = vm.addr(SELLER_KEY);
        usd = new PickyUSD();
        market = new Metered(usd, 10_000_000, MAINTENANCE);
        direct = new Metered(usd, 10_000_000, address(0));
        usd.mint(BUYER, START);
        vm.prank(BUYER);
        usd.approve(address(market), type(uint256).max);
        vm.prank(BUYER);
        usd.approve(address(direct), type(uint256).max);
    }

    function _quote(uint64 inPrice, uint64 outPrice, uint64 maxIn, uint64 maxOut) internal returns (Metered.Quote memory) {
        return Metered.Quote(
            BUYER, seller, address(usd), market.UNIT(), inPrice, outPrice, maxIn, maxOut, keccak256("terms"),
            uint64(block.timestamp + 60), 120, 300, bytes32(++nonce)
        );
    }

    function _signed(Metered on, Metered.Quote memory q) internal view returns (bytes memory) {
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(SELLER_KEY, on.orderIdOf(q));
        return abi.encodePacked(r, s, v);
    }

    function _fund(Metered on, Metered.Quote memory q) internal returns (bytes32 id) {
        bytes memory signature = _signed(on, q);
        vm.prank(BUYER);
        id = on.fund(q, signature);
    }

    function _deliver(Metered on, bytes32 id, uint64 used, uint64 made) internal {
        vm.prank(seller);
        on.deliver(id, keccak256("out"), used, made);
    }

    function _held(address who) internal view returns (uint256) {
        return usd.balanceOf(who);
    }

    function testPaysForWhatWasUsedAndReturnsTheRest() public {
        bytes32 id = _fund(market, _quote(100_000, 400_000, 1000, 1000)); // locks 500000
        require(_held(address(market)) == 500_000, "locked");
        _deliver(market, id, 5, 603); // 500 + 241200 = 241700
        vm.prank(BUYER);
        market.confirm(id);
        require(_held(seller) == 241_700 - 2_417 && _held(MAINTENANCE) == 2_417, "seller and fee");
        require(_held(BUYER) == START - 241_700 && _held(address(market)) == 0, "buyer");
    }

    function testDirectOrdersHaveNoFee() public {
        bytes32 id = _fund(direct, _quote(100_000, 400_000, 1000, 1000));
        _deliver(direct, id, 5, 603);
        vm.warp(block.timestamp + 301);
        direct.claim(id);
        require(_held(seller) == 241_700 && _held(MAINTENANCE) == 0 && _held(BUYER) == START - 241_700, "no fee");
    }

    function testDisputePaysTheCommonPartAndSplitsTheRest() public {
        bytes32 id = _fund(market, _quote(0, 1000, 1, 1000));
        _deliver(market, id, 1, 901);
        vm.prank(BUYER);
        market.dispute(id, 1, 600); // both agree on 600, 301 are split: 150 to the seller, 151 stay with the buyer
        require(_held(seller) == 750 - 7 && _held(MAINTENANCE) == 7 && _held(BUYER) == START - 750, "split");
    }

    function testCountOfZeroIsTheRuleForRejection() public {
        bytes32 id = _fund(market, _quote(0, 250_001_000, 1, 1));
        _deliver(market, id, 0, 1);
        vm.prank(BUYER);
        market.dispute(id, 0, 0);
        require(_held(seller) == 123_750 && _held(MAINTENANCE) == 1_250 && _held(BUYER) == START - 125_000, "as before");
    }

    function testNoCountAboveTheLimit() public {
        bytes32 id = _fund(market, _quote(1000, 1000, 10, 100));
        vm.prank(seller);
        vm.expectRevert(Metered.OverLimit.selector);
        market.deliver(id, keccak256("out"), 10, 101);
        vm.prank(seller);
        vm.expectRevert(Metered.OverLimit.selector);
        market.deliver(id, keccak256("out"), 11, 100);
        _deliver(market, id, 10, 100);
        vm.prank(seller);
        vm.expectRevert(abi.encodeWithSelector(Metered.WrongState.selector, Metered.State.Delivered));
        market.deliver(id, keccak256("out"), 10, 100);
    }

    function testDisputeOnlyByTheBuyerInTimeAndWithLess() public {
        bytes32 id = _fund(market, _quote(1000, 1000, 10, 100));
        _deliver(market, id, 5, 50);
        uint64 reviewBy = market.getOrder(id).reviewBy;
        vm.expectRevert(Metered.NotAllowed.selector);
        market.dispute(id, 5, 49);
        vm.startPrank(BUYER);
        vm.expectRevert(Metered.NotLess.selector);
        market.dispute(id, 5, 50);
        vm.expectRevert(Metered.NotLess.selector);
        market.dispute(id, 6, 1);
        vm.expectRevert(Metered.NotLess.selector);
        market.dispute(id, 1, 51);
        vm.warp(reviewBy + 1);
        vm.expectRevert(abi.encodeWithSelector(Metered.TooLate.selector, reviewBy));
        market.dispute(id, 5, 49);
        vm.stopPrank();
    }

    function testRefundIsCompleteAndEndsTheOrder() public {
        Metered.Quote memory q = _quote(1000, 1000, 10, 1000);
        bytes32 id = _fund(market, q);
        uint64 deliverBy = market.getOrder(id).deliverBy;
        vm.expectRevert(abi.encodeWithSelector(Metered.TooEarly.selector, deliverBy));
        market.refund(id);
        vm.prank(seller);
        market.refund(id);
        require(_held(BUYER) == START && _held(MAINTENANCE) == 0, "all of it");
        bytes memory signature = _signed(market, q);
        vm.prank(BUYER);
        vm.expectRevert(abi.encodeWithSelector(Metered.WrongState.selector, Metered.State.Refunded));
        market.fund(q, signature);
        vm.prank(seller);
        vm.expectRevert(abi.encodeWithSelector(Metered.WrongState.selector, Metered.State.Refunded));
        market.deliver(id, keccak256("out"), 1, 1);
    }

    function testQuoteIsForOneContractOneUnitAndOneBuyer() public {
        Metered.Quote memory q = _quote(1000, 1000, 10, 1000);
        bytes memory signature = _signed(market, q);
        vm.expectRevert(Metered.NotAllowed.selector);
        market.fund(q, signature);
        vm.startPrank(BUYER);
        vm.expectRevert(abi.encodeWithSelector(Metered.InvalidQuote.selector, "signature"));
        direct.fund(q, signature);
        q.outputPrice = 999;
        vm.expectRevert(abi.encodeWithSelector(Metered.InvalidQuote.selector, "signature"));
        market.fund(q, signature);
        q.unit = keccak256("tokens");
        vm.expectRevert(abi.encodeWithSelector(Metered.InvalidQuote.selector, "unit"));
        market.fund(q, signature);
        vm.stopPrank();
    }

    /// Whatever is reported and disputed: nobody pays more than was locked, and nothing is left over.
    function testFuzzSplit(uint64 inPrice, uint64 outPrice, uint16 used, uint16 made, uint16 mineIn, uint16 mineOut) public {
        inPrice %= 50_000;
        outPrice = outPrice % 50_000 + 1000;
        bytes32 id = _fund(market, _quote(inPrice, outPrice, type(uint16).max, type(uint16).max));
        uint256 locked = _held(address(market));
        _deliver(market, id, used, made);
        uint256 charge = market.chargeFor(inPrice, outPrice, used, made);
        uint256 gross = charge;
        vm.prank(BUYER);
        if (mineIn <= used && mineOut <= made && (mineIn < used || mineOut < made)) {
            market.dispute(id, mineIn, mineOut);
            uint256 common = market.chargeFor(inPrice, outPrice, mineIn, mineOut);
            gross = common + (charge - common) / 2;
            require(gross >= common && gross <= charge, "between both counts");
        } else {
            market.confirm(id);
        }
        require(gross <= locked && _held(BUYER) == START - gross, "buyer");
        require(_held(MAINTENANCE) == gross / 100 && _held(seller) == gross - gross / 100, "seller and fee");
        require(_held(address(market)) == 0, "nothing left");
    }
}

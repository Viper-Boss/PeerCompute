// SPDX-License-Identifier: AGPL-3.0-only
pragma solidity 0.8.30;

import {MockUSD} from "../src/MockUSD.sol";
import {PeerComputeEscrow as Escrow} from "../src/PeerComputeEscrow.sol";

interface Vm {
    function addr(uint256 key) external pure returns (address);
    function sign(uint256 key, bytes32 digest) external pure returns (uint8 v, bytes32 r, bytes32 s);
    function prank(address sender) external;
    function warp(uint256 timestamp) external;
    function chainId(uint256 id) external;
    function expectRevert(bytes calldata data) external;
    function expectRevert() external;
}

contract EscrowTest {
    Vm constant vm = Vm(address(uint160(uint256(keccak256("hevm cheat code")))));
    uint256 constant SELLER_KEY = 0xA11CE;
    uint256 constant CAP = 10_000_000;
    address constant BUYER = address(0xB0B);
    address constant STRANGER = address(0x5757);
    address seller;
    MockUSD usd;
    Escrow escrow;

    function setUp() public {
        vm.warp(1_800_000_000);
        seller = vm.addr(SELLER_KEY);
        usd = new MockUSD();
        escrow = new Escrow(usd, CAP);
        usd.mint(BUYER, 100_000_000);
        vm.prank(BUYER);
        usd.approve(address(escrow), type(uint256).max);
    }

    function _quote(uint256 amount) internal view returns (Escrow.Quote memory) {
        return Escrow.Quote(
            BUYER, seller, address(usd), amount, keccak256("terms"), uint64(block.timestamp + 60), 120, 300, keccak256("n")
        );
    }

    function _sign(uint256 key, Escrow.Quote memory q) internal view returns (bytes memory) {
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(key, escrow.orderIdOf(q));
        return abi.encodePacked(r, s, v);
    }

    function _fund(uint256 amount) internal returns (bytes32 id) {
        Escrow.Quote memory q = _quote(amount);
        bytes memory sig = _sign(SELLER_KEY, q);
        vm.prank(BUYER);
        id = escrow.fund(q, sig);
    }

    function _delivered(uint256 amount) internal returns (bytes32 id) {
        id = _fund(amount);
        vm.prank(seller);
        escrow.deliver(id, keccak256("out"));
    }

    function _wrong(Escrow.State s) internal pure returns (bytes memory) {
        return abi.encodeWithSelector(Escrow.WrongState.selector, s);
    }

    function _assertPaid(uint256 toSeller, uint256 escrowed) internal view {
        require(usd.balanceOf(seller) == toSeller, "seller balance");
        require(usd.balanceOf(address(escrow)) == escrowed, "escrow balance");
        require(usd.balanceOf(BUYER) == 100_000_000 - toSeller - escrowed, "buyer balance");
    }

    function _expectFundRevert(Escrow.Quote memory q, bytes memory sig, string memory reason) internal {
        vm.prank(BUYER);
        vm.expectRevert(abi.encodeWithSelector(Escrow.InvalidQuote.selector, reason));
        escrow.fund(q, sig);
    }

    function testConfirmSettlesExactlyOnce() public {
        bytes32 id = _delivered(1_000);
        _assertPaid(0, 1_000);
        vm.prank(BUYER);
        escrow.confirm(id);
        _assertPaid(1_000, 0);
        vm.warp(block.timestamp + 30 days);
        vm.expectRevert(_wrong(Escrow.State.Settled));
        escrow.claim(id);
        vm.expectRevert(_wrong(Escrow.State.Settled));
        escrow.refund(id);
        vm.prank(BUYER);
        vm.expectRevert(_wrong(Escrow.State.Settled));
        escrow.confirm(id);
        vm.prank(BUYER);
        vm.expectRevert(_wrong(Escrow.State.Settled));
        escrow.reject(id);
        _assertPaid(1_000, 0);
    }

    function testSameQuoteCannotBeFundedTwice() public {
        _fund(1_000);
        Escrow.Quote memory q = _quote(1_000);
        bytes memory sig = _sign(SELLER_KEY, q);
        vm.prank(BUYER);
        vm.expectRevert(_wrong(Escrow.State.Funded));
        escrow.fund(q, sig);
        _assertPaid(0, 1_000);
    }

    function testSilentBuyerStillPays() public {
        bytes32 id = _delivered(1_000);
        uint64 reviewBy = escrow.getOrder(id).reviewBy;
        vm.warp(reviewBy);
        vm.expectRevert(abi.encodeWithSelector(Escrow.TooEarly.selector, reviewBy));
        escrow.claim(id);
        vm.warp(reviewBy + 1);
        vm.prank(STRANGER);
        escrow.claim(id);
        _assertPaid(1_000, 0);
    }

    function testUndeliveredOrderIsRefundedAfterDeadline() public {
        bytes32 id = _fund(1_000);
        uint64 deliverBy = escrow.getOrder(id).deliverBy;
        vm.warp(deliverBy);
        vm.prank(BUYER);
        vm.expectRevert(abi.encodeWithSelector(Escrow.TooEarly.selector, deliverBy));
        escrow.refund(id);
        vm.warp(deliverBy + 1);
        vm.prank(seller);
        vm.expectRevert(abi.encodeWithSelector(Escrow.TooLate.selector, deliverBy));
        escrow.deliver(id, keccak256("late"));
        vm.prank(STRANGER);
        escrow.refund(id);
        _assertPaid(0, 0);
    }

    function testDeliveredOrderCannotBeRefunded() public {
        bytes32 id = _delivered(1_000);
        vm.warp(block.timestamp + 30 days);
        vm.expectRevert(_wrong(Escrow.State.Delivered));
        escrow.refund(id);
    }

    function testSellerCanRefundEarly() public {
        bytes32 id = _fund(1_000);
        vm.prank(seller);
        escrow.refund(id);
        _assertPaid(0, 0);
    }

    function testRejectSplitsAndOnlyInsideReviewWindow() public {
        bytes32 id = _delivered(1_001);
        uint64 reviewBy = escrow.getOrder(id).reviewBy;
        vm.warp(reviewBy + 1);
        vm.prank(BUYER);
        vm.expectRevert(abi.encodeWithSelector(Escrow.TooLate.selector, reviewBy));
        escrow.reject(id);
        vm.warp(reviewBy);
        vm.prank(BUYER);
        escrow.reject(id);
        _assertPaid(500, 0);
    }

    function testRolesAreEnforced() public {
        bytes memory denied = abi.encodeWithSelector(Escrow.NotAllowed.selector);
        Escrow.Quote memory q = _quote(1_000);
        bytes memory sig = _sign(SELLER_KEY, q);
        vm.prank(STRANGER);
        vm.expectRevert(denied);
        escrow.fund(q, sig);
        bytes32 id = _fund(1_000);
        vm.prank(BUYER);
        vm.expectRevert(denied);
        escrow.deliver(id, bytes32(0));
        vm.prank(seller);
        escrow.deliver(id, bytes32(0));
        vm.prank(seller);
        vm.expectRevert(denied);
        escrow.confirm(id);
        vm.prank(seller);
        vm.expectRevert(denied);
        escrow.reject(id);
    }

    function testBadQuotesAreRefused() public {
        Escrow.Quote memory q = _quote(1_000);
        bytes memory sig = _sign(SELLER_KEY, q);
        q.amount = 999;
        _expectFundRevert(q, sig, "signature");
        q = _quote(1_000);
        _expectFundRevert(q, _sign(0xBAD, q), "signature");
        vm.warp(q.expiresAt + 1);
        _expectFundRevert(q, sig, "expired");
        q = _quote(CAP + 1);
        _expectFundRevert(q, _sign(SELLER_KEY, q), "amount");
        q = _quote(0);
        _expectFundRevert(q, _sign(SELLER_KEY, q), "amount");
        q = _quote(1_000);
        q.token = address(0xDEAD);
        _expectFundRevert(q, _sign(SELLER_KEY, q), "token");
        q = _quote(1_000);
        q.reviewWindow = 1;
        _expectFundRevert(q, _sign(SELLER_KEY, q), "window");
    }

    function testInsufficientBalanceLeavesNoOrder() public {
        uint256 held = usd.balanceOf(BUYER);
        vm.prank(BUYER);
        usd.transfer(STRANGER, held);
        Escrow.Quote memory q = _quote(1_000);
        bytes memory sig = _sign(SELLER_KEY, q);
        vm.prank(BUYER);
        vm.expectRevert();
        escrow.fund(q, sig);
        require(escrow.getOrder(escrow.orderIdOf(q)).state == Escrow.State.None, "order exists");
    }

    function testOtherChainsAreRefused() public {
        vm.chainId(1);
        vm.expectRevert(bytes("local test chain only"));
        new Escrow(usd, CAP);
        vm.expectRevert(bytes("local test chain only"));
        new MockUSD();
    }

    function testFuzzEveryUnitIsPaidOutOnce(uint256 amount, uint8 path) public {
        amount = 1 + amount % CAP;
        path = path % 4;
        bytes32 id = _fund(amount);
        uint256 toSeller;
        if (path == 0) {
            vm.warp(block.timestamp + 121);
            escrow.refund(id);
        } else {
            vm.prank(seller);
            escrow.deliver(id, keccak256("out"));
            if (path == 1) {
                vm.warp(block.timestamp + 301);
                escrow.claim(id);
                toSeller = amount;
            } else {
                vm.prank(BUYER);
                if (path == 2) escrow.confirm(id);
                else escrow.reject(id);
                toSeller = path == 2 ? amount : amount / 2;
            }
        }
        _assertPaid(toSeller, 0);
    }
}

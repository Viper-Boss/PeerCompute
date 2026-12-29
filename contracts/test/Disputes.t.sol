// SPDX-License-Identifier: AGPL-3.0-only
pragma solidity 0.8.30;

import {MockUSD} from "../src/MockUSD.sol";
import {PeerComputeDisputes as Disputes} from "../src/PeerComputeDisputes.sol";
import {PeerComputeEscrow as Escrow} from "../src/PeerComputeEscrow.sol";
import {Vm} from "./Escrow.t.sol";

contract DisputesTest {
    Vm constant vm = Vm(address(uint160(uint256(keccak256("hevm cheat code")))));
    uint256 constant SELLER_KEY = 0xA11CE;
    address constant BUYER = address(0xB0B);
    address constant REVIEWER = address(0x5E5E);
    bytes32 constant D = keccak256("salted text");
    address seller;
    MockUSD usd;
    Escrow escrow;
    Disputes disputes;
    uint256 nonce;

    function setUp() public {
        vm.warp(1_800_000_000);
        seller = vm.addr(SELLER_KEY);
        usd = new MockUSD();
        escrow = new Escrow(usd, 10_000_000);
        address[] memory known = new address[](1);
        known[0] = address(escrow);
        disputes = new Disputes(known);
        usd.mint(BUYER, 100_000_000);
        vm.prank(BUYER);
        usd.approve(address(escrow), type(uint256).max);
    }

    function _delivered() internal returns (bytes32 id) {
        Escrow.Quote memory q = Escrow.Quote(
            BUYER, seller, address(usd), 250_001, keccak256("terms"), uint64(block.timestamp + 60), 120, 300, bytes32(++nonce)
        );
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(SELLER_KEY, escrow.orderIdOf(q));
        vm.prank(BUYER);
        id = escrow.fund(q, abi.encodePacked(r, s, v));
        vm.prank(seller);
        escrow.deliver(id, keccak256("out"));
    }

    function _rejected() internal returns (bytes32 id) {
        id = _delivered();
        vm.prank(BUYER);
        escrow.reject(id);
    }

    function _appealed() internal returns (bytes32 id) {
        id = _rejected();
        vm.prank(seller);
        disputes.appeal(address(escrow), id, D);
    }

    function test_the_whole_way_moves_no_money_and_changes_no_order() public {
        bytes32 id = _rejected();
        bytes32 before = keccak256(abi.encode(escrow.getOrder(id), usd.balanceOf(BUYER), usd.balanceOf(seller)));
        vm.prank(seller);
        disputes.appeal(address(escrow), id, D);
        vm.prank(BUYER);
        disputes.answer(id, D);
        vm.prank(REVIEWER);
        disputes.review(id, Disputes.Position.AgainstRejection, D);
        vm.prank(REVIEWER);
        disputes.correctReview(id, Disputes.Position.Unclear, D);
        vm.prank(BUYER);
        disputes.withdrawRejection(address(escrow), id, D);
        vm.prank(seller);
        disputes.withdrawAppeal(id, D);
        require(before == keccak256(abi.encode(escrow.getOrder(id), usd.balanceOf(BUYER), usd.balanceOf(seller))), "changed");
        require(usd.balanceOf(address(disputes)) == 0, "holds money");
        require(disputes.positionOf(id, REVIEWER) == Disputes.Position.Unclear, "position");
    }

    function test_only_the_right_side_and_only_for_a_rejected_order() public {
        bytes32 id = _delivered();
        vm.prank(seller);
        vm.expectRevert(abi.encodeWithSelector(Disputes.NotRejected.selector));
        disputes.appeal(address(escrow), id, D);
        vm.prank(BUYER);
        vm.expectRevert(abi.encodeWithSelector(Disputes.NotRejected.selector));
        disputes.withdrawRejection(address(escrow), id, D);
        vm.prank(BUYER);
        escrow.reject(id);
        address[2] memory others = [BUYER, REVIEWER];
        for (uint256 i = 0; i < 2; i++) {
            vm.prank(others[i]);
            vm.expectRevert(abi.encodeWithSelector(Disputes.NotAllowed.selector));
            disputes.appeal(address(escrow), id, D);
        }
        vm.prank(REVIEWER);
        vm.expectRevert(abi.encodeWithSelector(Disputes.NoAppeal.selector));
        disputes.review(id, Disputes.Position.ForRejection, D);
        vm.prank(seller);
        disputes.appeal(address(escrow), id, D);
        vm.prank(seller);
        vm.expectRevert(abi.encodeWithSelector(Disputes.NotAllowed.selector));
        disputes.answer(id, D);
        others = [BUYER, seller];
        for (uint256 i = 0; i < 2; i++) {
            vm.prank(others[i]);
            vm.expectRevert(abi.encodeWithSelector(Disputes.NotAllowed.selector));
            disputes.review(id, Disputes.Position.ForRejection, D);
        }
        vm.prank(BUYER);
        vm.expectRevert(abi.encodeWithSelector(Disputes.NotAllowed.selector));
        disputes.withdrawAppeal(id, D);
        vm.prank(seller);
        vm.expectRevert(abi.encodeWithSelector(Disputes.NotAllowed.selector));
        disputes.withdrawRejection(address(escrow), id, D);
        vm.prank(REVIEWER);
        vm.expectRevert(abi.encodeWithSelector(Disputes.NoReview.selector));
        disputes.correctReview(id, Disputes.Position.Unclear, D);
    }

    function test_a_contract_nobody_named_cannot_make_up_an_order() public {
        FakeEscrow fake = new FakeEscrow(address(this));
        vm.expectRevert(abi.encodeWithSelector(Disputes.NotAllowed.selector));
        disputes.appeal(address(fake), D, D);
        vm.expectRevert(abi.encodeWithSelector(Disputes.NotAllowed.selector));
        disputes.withdrawRejection(address(fake), D, D);
    }

    function test_everything_counts_once() public {
        bytes32 id = _appealed();
        bytes memory again = abi.encodeWithSelector(Disputes.AlreadyDone.selector);
        vm.prank(seller);
        vm.expectRevert(again);
        disputes.appeal(address(escrow), id, D);
        vm.prank(BUYER);
        disputes.answer(id, D);
        vm.prank(BUYER);
        vm.expectRevert(again);
        disputes.answer(id, D);
        vm.prank(REVIEWER);
        disputes.review(id, Disputes.Position.ForRejection, D);
        vm.prank(REVIEWER);
        vm.expectRevert(again);
        disputes.review(id, Disputes.Position.AgainstRejection, D);
        vm.prank(REVIEWER);
        vm.expectRevert(again);
        disputes.correctReview(id, Disputes.Position.ForRejection, D);
        vm.prank(seller);
        disputes.withdrawAppeal(id, D);
        vm.prank(seller);
        vm.expectRevert(again);
        disputes.withdrawAppeal(id, D);
        vm.prank(seller);
        vm.expectRevert(again);
        disputes.appeal(address(escrow), id, D);
        vm.prank(BUYER);
        disputes.withdrawRejection(address(escrow), id, D);
        vm.prank(BUYER);
        vm.expectRevert(again);
        disputes.withdrawRejection(address(escrow), id, D);
    }

    function test_deadlines_to_the_second() public {
        bytes32 id = _rejected();
        uint64 last = escrow.getOrder(id).reviewBy + 7 days;
        vm.warp(last + 1);
        vm.prank(seller);
        vm.expectRevert(abi.encodeWithSelector(Disputes.TooLate.selector, last));
        disputes.appeal(address(escrow), id, D);
        vm.warp(last);
        vm.prank(seller);
        disputes.appeal(address(escrow), id, D);
        uint64 end = disputes.getCase(id).reviewBy;
        require(end == last + 7 days, "review window");
        vm.warp(end);
        vm.prank(REVIEWER);
        disputes.review(id, Disputes.Position.AgainstRejection, D);
        vm.warp(end + 1);
        vm.prank(BUYER);
        vm.expectRevert(abi.encodeWithSelector(Disputes.TooLate.selector, end));
        disputes.answer(id, D);
        vm.prank(address(0x77));
        vm.expectRevert(abi.encodeWithSelector(Disputes.TooLate.selector, end));
        disputes.review(id, Disputes.Position.ForRejection, D);
        // A mistake can be put right at any time.
        vm.prank(REVIEWER);
        disputes.correctReview(id, Disputes.Position.None, D);
        vm.prank(BUYER);
        disputes.withdrawRejection(address(escrow), id, D);
    }

    function test_a_closed_case_takes_no_more() public {
        bytes memory closed = abi.encodeWithSelector(Disputes.CaseClosed.selector);
        bytes32 first = _appealed();
        vm.prank(seller);
        disputes.withdrawAppeal(first, D);
        vm.prank(BUYER);
        vm.expectRevert(closed);
        disputes.answer(first, D);
        bytes32 second = _rejected();
        vm.prank(BUYER);
        disputes.withdrawRejection(address(escrow), second, D);
        vm.prank(seller);
        vm.expectRevert(closed);
        disputes.appeal(address(escrow), second, D);
        bytes32 third = _appealed();
        vm.prank(BUYER);
        disputes.withdrawRejection(address(escrow), third, D);
        vm.prank(REVIEWER);
        vm.expectRevert(closed);
        disputes.review(third, Disputes.Position.ForRejection, D);
    }

    function test_empty_entries() public {
        bytes memory invalid = abi.encodeWithSelector(Disputes.InvalidEntry.selector);
        bytes32 id = _rejected();
        vm.prank(seller);
        vm.expectRevert(invalid);
        disputes.appeal(address(escrow), id, 0);
        vm.prank(seller);
        disputes.appeal(address(escrow), id, D);
        vm.prank(BUYER);
        vm.expectRevert(invalid);
        disputes.answer(id, 0);
        vm.prank(REVIEWER);
        vm.expectRevert(invalid);
        disputes.review(id, Disputes.Position.None, D);
        vm.prank(REVIEWER);
        vm.expectRevert(invalid);
        disputes.review(id, Disputes.Position.Unclear, 0);
    }

    function test_other_chains_are_refused() public {
        vm.chainId(1);
        vm.expectRevert("local test chain only");
        new Disputes(new address[](0));
    }
}

contract FakeEscrow {
    address immutable me;

    constructor(address me_) {
        me = me_;
    }

    function getOrder(bytes32) external view returns (Escrow.Order memory o) {
        o.buyer = o.seller = me;
        o.state = Escrow.State.Rejected;
        o.reviewBy = uint64(block.timestamp);
    }
}

// SPDX-License-Identifier: AGPL-3.0-only
pragma solidity 0.8.30;

import {MockUSD} from "../src/MockUSD.sol";
import {PeerComputeAttestations as Attestations} from "../src/PeerComputeAttestations.sol";
import {PeerComputeEscrow as Escrow} from "../src/PeerComputeEscrow.sol";
import {PeerComputeNodeMarket as NodeMarket} from "../src/PeerComputeNodeMarket.sol";
import {PeerComputeNodes as Nodes} from "../src/PeerComputeNodes.sol";
import {Vm} from "./Escrow.t.sol";

contract NodesTest {
    Vm constant vm = Vm(address(uint160(uint256(keccak256("hevm cheat code")))));
    uint256 constant SELLER_KEY = 0xA11CE;
    uint256 constant OTHER_KEY = 0xBEEF;
    address constant BUYER = address(0xB0B);
    address constant MAINTENANCE = address(0xFEE);
    bytes32 constant TERMS = keccak256("terms");
    address seller;
    address other;
    MockUSD usd;
    Nodes nodes;
    NodeMarket market;
    bytes32 node;

    function setUp() public {
        vm.warp(1_800_000_000);
        (seller, other) = (vm.addr(SELLER_KEY), vm.addr(OTHER_KEY));
        usd = new MockUSD();
        nodes = new Nodes();
        market = new NodeMarket(usd, 10_000_000, MAINTENANCE, nodes);
        usd.mint(BUYER, 1_000_000);
        vm.prank(BUYER);
        usd.approve(address(market), type(uint256).max);
        node = _configure(seller, "one", "rig", 1);
    }

    function _configure(address who, bytes32 name, bytes32 pool, uint64 version) internal returns (bytes32) {
        vm.prank(who);
        nodes.configure(name, pool, version, "x");
        return nodes.nodeId(who, name);
    }

    function _bound(bytes32 id, uint64 version) internal view returns (bytes32) {
        return keccak256(abi.encode(market.BINDING_TYPEHASH(), TERMS, id, version));
    }

    function _quote(bytes32 termsHash) internal view returns (Escrow.Quote memory q, bytes memory signature) {
        q = Escrow.Quote(
            BUYER, seller, address(usd), 250_001, termsHash, uint64(block.timestamp + 60), 120, 300, bytes32(0)
        );
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(SELLER_KEY, market.orderIdOf(q));
        signature = abi.encodePacked(r, s, v);
    }

    function _refused(string memory reason, bytes32 signed, bytes32 id, uint64 version) internal {
        (Escrow.Quote memory q, bytes memory signature) = _quote(signed);
        vm.prank(BUYER);
        vm.expectRevert(abi.encodeWithSelector(Escrow.InvalidQuote.selector, reason));
        market.fundBound(q, signature, TERMS, id, version);
        require(usd.balanceOf(BUYER) == 1_000_000, "nothing paid");
    }

    function testVersionsAndOwnership() public {
        vm.prank(seller);
        vm.expectRevert(abi.encodeWithSelector(Nodes.WrongVersion.selector, 2));
        nodes.configure("one", "rig", 1, "x");
        vm.warp(block.timestamp + 5);
        _configure(seller, "one", "rig", 2);
        bytes32 second = _configure(seller, "two", "rig", 1);
        bytes32 foreign = _configure(other, "one", "rig", 1);
        require(foreign != node, "the same name of another seller is another node");
        require(nodes.getNode(node).version == 2 && nodes.getNode(node).since == block.timestamp, "current");
        require(nodes.getNode(node).pool == nodes.getNode(second).pool, "shared pool");
        require(nodes.getNode(node).pool != nodes.getNode(foreign).pool, "pools of others are separate");
    }

    function testBoundOrderSettlesWithTheSameFee() public {
        (Escrow.Quote memory q, bytes memory signature) = _quote(_bound(node, 1));
        vm.prank(BUYER);
        bytes32 id = market.fundBound(q, signature, TERMS, node, 1);
        _configure(seller, "one", "rig", 2); // a later change does not touch the order
        vm.prank(seller);
        market.deliver(id, keccak256("out"));
        vm.prank(BUYER);
        market.confirm(id);
        require(usd.balanceOf(seller) == 247_501 && usd.balanceOf(MAINTENANCE) == 2_500, "fee");
        vm.prank(BUYER);
        vm.expectRevert(abi.encodeWithSelector(Escrow.InvalidQuote.selector, "node version"));
        market.fundBound(q, signature, TERMS, node, 1);
    }

    function testForgedOrOutdatedBindingsAreRefused() public {
        bytes32 foreign = _configure(other, "one", "rig", 1);
        bytes32 second = _configure(seller, "two", "rig", 1);
        _refused("node", _bound(foreign, 1), foreign, 1);
        _refused("node", _bound(bytes32(0), 1), bytes32(0), 1);
        _refused("binding", _bound(node, 1), second, 1); // the buyer names another node than the seller signed
        _refused("binding", TERMS, node, 1);
        _refused("node version", _bound(node, 0), node, 0);
        _refused("node version", _bound(node, 2), node, 2);
        _configure(seller, "one", "rig", 2);
        _refused("node version", _bound(node, 1), node, 1);
        (Escrow.Quote memory q, bytes memory signature) = _quote(TERMS);
        vm.prank(BUYER);
        vm.expectRevert(abi.encodeWithSelector(Escrow.InvalidQuote.selector, "node missing"));
        market.fund(q, signature);
    }

    function testAttestationsNeedAKnownNodeOfSomebodyElse() public {
        Attestations board = new Attestations(nodes);
        uint64 later = uint64(block.timestamp + 60);
        board.attest(node, Attestations.Environment.Test, later);
        board.revoke(node);
        vm.expectRevert(abi.encodeWithSelector(Attestations.InvalidAttestation.selector, "unknown node"));
        board.attest(keccak256("?"), Attestations.Environment.Test, later);
        vm.expectRevert(abi.encodeWithSelector(Attestations.InvalidAttestation.selector, "environment"));
        board.attest(node, Attestations.Environment.None, later);
        vm.expectRevert(abi.encodeWithSelector(Attestations.InvalidAttestation.selector, "expiry"));
        board.attest(node, Attestations.Environment.Test, uint64(block.timestamp));
        vm.prank(seller);
        vm.expectRevert(abi.encodeWithSelector(Attestations.InvalidAttestation.selector, "own node"));
        board.attest(node, Attestations.Environment.Test, later);
    }
}

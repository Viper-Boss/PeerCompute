// SPDX-License-Identifier: AGPL-3.0-only
pragma solidity 0.8.30;

import {ERC20} from "@openzeppelin/contracts/token/ERC20/ERC20.sol";
import {PeerComputeEscrow as Escrow} from "../src/PeerComputeEscrow.sol";
import {PeerComputeListings as Listings} from "../src/PeerComputeListings.sol";
import {PeerComputeMarket as Market} from "../src/PeerComputeMarket.sol";
import {Vm} from "./Escrow.t.sol";

/// Refuses payments to one address while told to.
contract PickyUSD is ERC20("Picky", "PCK") {
    address public refused;

    function mint(address to, uint256 amount) external {
        _mint(to, amount);
    }

    function refuse(address to) external {
        refused = to;
    }

    function _update(address from, address to, uint256 amount) internal override {
        require(to != refused || to == address(0), "refused");
        super._update(from, to, amount);
    }
}

contract MarketTest {
    Vm constant vm = Vm(address(uint160(uint256(keccak256("hevm cheat code")))));
    uint256 constant SELLER_KEY = 0xA11CE;
    uint256 constant CAP = 10_000_000;
    uint256 constant START = 100_000_000;
    address constant BUYER = address(0xB0B);
    address constant MAINTENANCE = address(0xFEE);
    address seller;
    PickyUSD usd;
    Market market;
    uint256 nonce;

    function setUp() public {
        vm.warp(1_800_000_000);
        seller = vm.addr(SELLER_KEY);
        usd = new PickyUSD();
        market = new Market(usd, CAP, MAINTENANCE);
        usd.mint(BUYER, START);
        vm.prank(BUYER);
        usd.approve(address(market), type(uint256).max);
    }

    function _fund(uint256 amount) internal returns (bytes32 id) {
        Escrow.Quote memory q = Escrow.Quote(
            BUYER, seller, address(usd), amount, keccak256("terms"), uint64(block.timestamp + 60), 120, 300, bytes32(++nonce)
        );
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(SELLER_KEY, market.orderIdOf(q));
        vm.prank(BUYER);
        id = market.fund(q, abi.encodePacked(r, s, v));
    }

    function _delivered(uint256 amount) internal returns (bytes32 id) {
        id = _fund(amount);
        vm.prank(seller);
        market.deliver(id, keccak256("out"));
    }

    function _confirm(bytes32 id) internal {
        vm.prank(BUYER);
        market.confirm(id);
    }

    function _reject(bytes32 id) internal {
        vm.prank(BUYER);
        market.reject(id);
    }

    /// The four parties together always hold exactly what the buyer started with.
    function _assert(uint256 back, uint256 toSeller, uint256 fee, uint256 paid) internal view {
        require(usd.balanceOf(BUYER) == START - paid + back, "buyer");
        require(usd.balanceOf(seller) == toSeller, "seller");
        require(usd.balanceOf(MAINTENANCE) == fee, "maintenance");
        require(usd.balanceOf(address(market)) == paid - back - toSeller - fee, "escrow");
    }

    function testExamplesFromTheSpecification() public {
        _confirm(_delivered(250_001));
        _assert(0, 247_501, 2_500, 250_001);
        _reject(_delivered(250_001));
        _assert(125_001, 247_501 + 123_750, 2_500 + 1_250, 500_002);
        bytes32 id = _fund(250_001);
        vm.prank(seller);
        market.refund(id);
        _assert(125_001 + 250_001, 371_251, 3_750, 750_003);
    }

    function testSmallAndLargeAmounts() public {
        uint256[8] memory amounts = [uint256(1), 2, 99, 100, 101, 199, 200, CAP];
        uint256[8] memory settledFee = [uint256(0), 0, 0, 1, 1, 1, 2, 100_000];
        uint256[8] memory rejectedFee = [uint256(0), 0, 0, 0, 0, 0, 1, 50_000];
        uint256 back;
        uint256 net;
        uint256 fees;
        uint256 paid;
        for (uint256 i; i < amounts.length; i++) {
            uint256 amount = amounts[i];
            _confirm(_delivered(amount));
            (paid, fees, net) = (paid + amount, fees + settledFee[i], net + amount - settledFee[i]);
            _assert(back, net, fees, paid);
            _reject(_delivered(amount));
            (paid, fees, back) = (paid + amount, fees + rejectedFee[i], back + amount - amount / 2);
            net += amount / 2 - rejectedFee[i];
            _assert(back, net, fees, paid);
        }
    }

    function testFuzzNothingIsLostOrMade(uint256 amount, uint8 ending) public {
        amount = 1 + amount % CAP;
        if (ending % 4 == 0) {
            _confirm(_delivered(amount));
            _assert(0, amount - amount / 100, amount / 100, amount);
        } else if (ending % 4 == 1) {
            bytes32 id = _delivered(amount);
            vm.warp(block.timestamp + 301);
            market.claim(id);
            _assert(0, amount - amount / 100, amount / 100, amount);
        } else if (ending % 4 == 2) {
            _reject(_delivered(amount));
            uint256 gross = amount / 2;
            _assert(amount - gross, gross - gross / 100, gross / 100, amount);
        } else {
            bytes32 id = _fund(amount);
            vm.warp(block.timestamp + 121);
            market.refund(id);
            _assert(amount, 0, 0, amount);
        }
        require(usd.balanceOf(address(market)) == 0, "nothing may stay behind");
    }

    function testFeeIsTakenOnce() public {
        bytes32 id = _delivered(250_001);
        _assert(0, 0, 0, 250_001); // no fee while the money is only locked
        _confirm(id);
        vm.warp(block.timestamp + 30 days);
        bytes memory settled = abi.encodeWithSelector(Escrow.WrongState.selector, Escrow.State.Settled);
        vm.expectRevert(settled);
        market.claim(id);
        vm.expectRevert(settled);
        market.refund(id);
        vm.prank(BUYER);
        vm.expectRevert(settled);
        market.confirm(id);
        vm.prank(BUYER);
        vm.expectRevert(settled);
        market.reject(id);
        _assert(0, 247_501, 2_500, 250_001);
    }

    function testOrdersAreIndependent() public {
        bytes32 open = _delivered(1_000);
        bytes32 waiting = _fund(3_000);
        _confirm(_delivered(500));
        _reject(_delivered(400));
        _assert(200, 495 + 198, 5 + 2, 4_900);
        _confirm(open);
        vm.prank(seller);
        market.refund(waiting);
        _assert(3_200, 1_683, 17, 4_900);
    }

    /// A payment that fails is kept for its owner. The others get theirs, and the order is over.
    function testPaymentThatFailsIsKeptForItsOwner() public {
        address[3] memory parties = [BUYER, seller, MAINTENANCE];
        uint256[3] memory due = [uint256(501), 495, 5];
        for (uint256 i; i < 3; i++) {
            bytes32 id = _delivered(1_001);
            uint256[3] memory had;
            for (uint256 k; k < 3; k++) had[k] = usd.balanceOf(parties[k]);
            usd.refuse(parties[i]);
            _reject(id);
            require(market.getOrder(id).state == Escrow.State.Rejected, "over");
            for (uint256 k; k < 3; k++) {
                require(usd.balanceOf(parties[k]) - had[k] == (k == i ? 0 : due[k]), "paid");
                require(market.owed(parties[k]) == (k == i ? due[k] : 0), "kept");
            }
            usd.refuse(address(0));
            require(market.withdraw(parties[i]) == due[i] && usd.balanceOf(parties[i]) == had[i] + due[i], "collected");
        }
        require(market.totalOwed() == 0 && usd.balanceOf(address(market)) == 0, "nothing left");
    }

    function testMaintenanceAddressIsRequired() public {
        address[2] memory wrong = [address(0), address(usd)];
        for (uint256 i; i < 2; i++) {
            vm.expectRevert(bytes("maintenance address"));
            new Market(usd, CAP, wrong[i]);
        }
        require(market.maintenance() == MAINTENANCE && market.FEE_BPS() == 100, "rules");
    }

    function testQuoteOfTheEscrowWithoutFeeIsUseless() public {
        Escrow direct = new Escrow(usd, CAP);
        Escrow.Quote memory q = Escrow.Quote(
            BUYER, seller, address(usd), 1_000, keccak256("terms"), uint64(block.timestamp + 60), 120, 300, bytes32(0)
        );
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(SELLER_KEY, direct.orderIdOf(q));
        vm.prank(BUYER);
        vm.expectRevert(abi.encodeWithSelector(Escrow.InvalidQuote.selector, "signature"));
        market.fund(q, abi.encodePacked(r, s, v));
    }
}

contract ListingsTest {
    Vm constant vm = Vm(address(uint160(uint256(keccak256("hevm cheat code")))));
    address constant ALICE = address(0xA);
    address constant BOB = address(0xB);
    bytes32 constant ID = keccak256("chat");
    Listings board;

    function setUp() public {
        vm.warp(1_800_000_000);
        board = new Listings();
    }

    function _publish(address who, uint64 revision, uint64 expiresAt, bytes memory data) internal {
        vm.prank(who);
        board.publish(ID, revision, expiresAt, data);
    }

    function _refused(bytes memory reason, uint64 revision, uint64 expiresAt, bytes memory data) internal {
        vm.prank(ALICE);
        vm.expectRevert(reason);
        board.publish(ID, revision, expiresAt, data);
    }

    function testRevisionsCountUpPerSeller() public {
        uint64 later = uint64(block.timestamp + 60);
        _publish(ALICE, 1, later, "a");
        _refused(abi.encodeWithSelector(Listings.WrongRevision.selector, 2), 1, later, "again");
        _refused(abi.encodeWithSelector(Listings.WrongRevision.selector, 2), 3, later, "skipped");
        _publish(BOB, 1, later, "b");
        vm.prank(ALICE);
        board.withdraw(ID, 2);
        require(board.revisionOf(ALICE, ID) == 2 && board.revisionOf(BOB, ID) == 1, "separate");
        _publish(ALICE, 3, later, "back");
    }

    function testLimits() public {
        uint64 time = uint64(block.timestamp);
        bytes memory expiry = abi.encodeWithSelector(Listings.InvalidListing.selector, "expiry");
        bytes memory data = abi.encodeWithSelector(Listings.InvalidListing.selector, "data");
        _refused(expiry, 1, time, "a");
        _refused(expiry, 1, time + 30 days + 1, "a");
        _refused(data, 1, time + 60, "");
        _refused(data, 1, time + 60, new bytes(2049));
        vm.prank(ALICE);
        vm.expectRevert(abi.encodeWithSelector(Listings.InvalidListing.selector, "never listed"));
        board.withdraw(ID, 1);
        _publish(ALICE, 1, time + 30 days, new bytes(2048));
    }
}

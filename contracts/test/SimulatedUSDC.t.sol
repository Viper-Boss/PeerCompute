// SPDX-License-Identifier: AGPL-3.0-only
pragma solidity 0.8.30;

import {SimulatedUSDC} from "../src/SimulatedUSDC.sol";
import {Vm} from "./Escrow.t.sol";

contract SimulatedUSDCTest {
    Vm constant vm = Vm(address(uint160(uint256(keccak256("hevm cheat code")))));
    address constant ALICE = address(0xA);
    address constant BOB = address(0xB);
    address constant SPENDER = address(0xC);
    SimulatedUSDC usd;

    function setUp() public {
        usd = new SimulatedUSDC();
        usd.mint(ALICE, 100);
        vm.prank(ALICE);
        usd.approve(SPENDER, 50);
    }

    function test_says_that_it_is_simulated() public view {
        assert(usd.decimals() == 6);
        assert(keccak256(bytes(usd.symbol())) == keccak256("simUSDC"));
        assert(keccak256(bytes(usd.name())) == keccak256("Simulated USDC (no value)"));
    }

    function test_blocked_accounts_neither_send_nor_receive_nor_spend() public {
        address[3] memory each = [ALICE, BOB, SPENDER];
        for (uint256 i = 0; i < 3; i++) {
            usd.blacklist(each[i]);
            vm.prank(SPENDER);
            vm.expectRevert(bytes("Blacklistable: account is blacklisted"));
            usd.transferFrom(ALICE, BOB, 1);
            usd.unBlacklist(each[i]);
        }
        usd.blacklist(BOB);
        vm.prank(ALICE);
        vm.expectRevert(bytes("Blacklistable: account is blacklisted"));
        usd.transfer(BOB, 1);
        vm.prank(ALICE);
        vm.expectRevert(bytes("Blacklistable: account is blacklisted"));
        usd.approve(BOB, 1);
        usd.unBlacklist(BOB);
        vm.prank(ALICE);
        assert(usd.transfer(BOB, 1));
        assert(usd.balanceOf(BOB) == 1);
    }

    function test_nothing_moves_while_it_is_paused() public {
        usd.pause();
        vm.prank(ALICE);
        vm.expectRevert(bytes("Pausable: paused"));
        usd.transfer(BOB, 1);
        vm.prank(SPENDER);
        vm.expectRevert(bytes("Pausable: paused"));
        usd.transferFrom(ALICE, BOB, 1);
        vm.prank(ALICE);
        vm.expectRevert(bytes("Pausable: paused"));
        usd.approve(BOB, 1);
        usd.unpause();
        vm.prank(SPENDER);
        assert(usd.transferFrom(ALICE, BOB, 1));
        assert(usd.allowance(ALICE, SPENDER) == 49);
    }

    function test_only_the_issuer_pauses_and_blocks() public {
        for (uint256 i = 0; i < 4; i++) {
            vm.prank(ALICE);
            vm.expectRevert(bytes("caller is not the issuer"));
            if (i == 0) usd.pause();
            else if (i == 1) usd.unpause();
            else if (i == 2) usd.blacklist(BOB);
            else usd.unBlacklist(BOB);
        }
    }

    function test_exists_on_the_local_test_chain_only() public {
        vm.chainId(1);
        vm.expectRevert(bytes("local test chain only"));
        new SimulatedUSDC();
    }
}

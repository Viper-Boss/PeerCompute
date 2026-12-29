// SPDX-License-Identifier: AGPL-3.0-only
pragma solidity 0.8.30;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import {ReentrancyGuard} from "@openzeppelin/contracts/utils/ReentrancyGuard.sol";

/// @title How the settlement contracts pay out, so that nobody can hold up the money of the others.
/// @notice An order ends with up to three payments. The issuer of the coin can block an account or pause every transfer.
///         If one payment fails, it is written down here for its owner instead of undoing the whole end of the order.
///         It can be collected later, by anybody, but goes only to that owner. So a block of the issuer is not evaded.
abstract contract Payouts is ReentrancyGuard {
    using SafeERC20 for IERC20;

    uint256 public constant PAYOUTS_VERSION = 1;
    IERC20 public immutable token;

    /// @notice Kept here for this account because a payment to it failed.
    mapping(address account => uint256) public owed;
    uint256 public totalOwed;

    event Owed(bytes32 indexed orderId, address indexed account, uint256 amount);
    event Withdrawn(address indexed account, uint256 amount);

    error NothingOwed();

    constructor(IERC20 token_) {
        token = token_;
    }

    /// @notice Sends an account what is kept for it. Fails as a whole while the coin still refuses the payment.
    function withdraw(address account) external nonReentrant returns (uint256 amount) {
        amount = owed[account];
        if (amount == 0) revert NothingOwed();
        owed[account] = 0;
        totalOwed -= amount;
        emit Withdrawn(account, amount);
        token.safeTransfer(account, amount);
    }

    /// Too little gas cannot turn a good payment into a debt: what is left after it ran out does not pay for writing one.
    function _payOut(bytes32 orderId, address account, uint256 amount) internal {
        if (amount == 0 || token.trySafeTransfer(account, amount)) return;
        owed[account] += amount;
        totalOwed += amount;
        emit Owed(orderId, account, amount);
    }
}

// SPDX-License-Identifier: AGPL-3.0-only
pragma solidity 0.8.30;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import {PeerComputeEscrow} from "./PeerComputeEscrow.sol";

/// @title The escrow for orders made through the market: 1% of what a seller earns goes to maintenance.
/// @notice Test chain only. Same rules and the same limits of trust as the escrow without a fee.
///
///         The rate is a constant and the recipient is fixed at deployment. A signed quote names this very
///         contract, so its order can be settled nowhere else and under no other fee. There is no owner.
///         The buyer never pays more than the quoted amount, and a refund is always complete.
contract PeerComputeMarket is PeerComputeEscrow {
    using SafeERC20 for IERC20;

    uint256 public constant MARKET_VERSION = 1;
    uint256 public constant FEE_BPS = 100;
    address public immutable maintenance;

    /// @notice Once for every order of which the seller gets a part, in the transaction that ends the order.
    ///         `Closed` of the same order reports what the seller received: `gross - fee`.
    event FeePaid(bytes32 indexed orderId, address indexed maintenance, uint256 gross, uint256 fee);

    constructor(IERC20 token_, uint256 maxOrderAmount_, address maintenance_) PeerComputeEscrow(token_, maxOrderAmount_) {
        require(
            maintenance_ != address(0) && maintenance_ != address(this) && maintenance_ != address(token_),
            "maintenance address"
        );
        maintenance = maintenance_;
    }

    /// @notice Rounded down, so nothing is taken from less than 100 base units.
    function feeOn(uint256 gross) public pure returns (uint256) {
        return gross * FEE_BPS / 10_000;
    }

    function _close(bytes32 orderId, Order storage o, State state, uint256 toBuyer) internal override {
        uint256 gross = o.amount - toBuyer;
        uint256 fee = feeOn(gross);
        o.state = state;
        emit Closed(orderId, state, toBuyer, gross - fee);
        if (gross > 0) emit FeePaid(orderId, maintenance, gross, fee);
        if (toBuyer > 0) token.safeTransfer(o.buyer, toBuyer);
        if (gross > 0) token.safeTransfer(o.seller, gross - fee);
        if (fee > 0) token.safeTransfer(maintenance, fee);
    }
}

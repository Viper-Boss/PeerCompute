// SPDX-License-Identifier: AGPL-3.0-only
pragma solidity 0.8.30;

import {ERC20} from "@openzeppelin/contracts/token/ERC20/ERC20.sol";

/// @notice Worthless 6-decimal token for local tests. Anyone can mint. Never deploy it anywhere real.
contract MockUSD is ERC20 {
    constructor() ERC20("PeerCompute Mock USD", "mUSD") {
        require(block.chainid == 31337, "local test chain only");
    }

    function decimals() public pure override returns (uint8) {
        return 6;
    }

    function mint(address to, uint256 amount) external {
        _mint(to, amount);
    }
}

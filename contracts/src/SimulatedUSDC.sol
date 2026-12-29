// SPDX-License-Identifier: AGPL-3.0-only
pragma solidity 0.8.30;

import {ERC20} from "@openzeppelin/contracts/token/ERC20/ERC20.sol";

/// @notice SIMULATION of USDC for the local test chain. It is not USDC, not issued by Circle and worth nothing.
///         It has what matters for an escrow: six decimals, an issuer who can pause every transfer or block single
///         accounts, and the same checks before each approval and transfer. Unlike the real one it cannot be
///         upgraded, and anyone can mint.
contract SimulatedUSDC is ERC20 {
    string public constant version = "simulated-1";
    address public issuer; // not immutable, so that the code of every instance is the same and can be recognised
    bool public paused;
    mapping(address account => bool) public isBlacklisted;

    event Pause();
    event Unpause();
    event Blacklisted(address indexed account);
    event UnBlacklisted(address indexed account);

    constructor() ERC20("Simulated USDC (no value)", "simUSDC") {
        require(block.chainid == 31337, "local test chain only");
        issuer = msg.sender;
    }

    modifier onlyIssuer() {
        require(msg.sender == issuer, "caller is not the issuer");
        _;
    }

    modifier allowed(address account) {
        require(!isBlacklisted[account], "Blacklistable: account is blacklisted");
        _;
    }

    modifier running() {
        require(!paused, "Pausable: paused");
        _;
    }

    function decimals() public pure override returns (uint8) {
        return 6;
    }

    function mint(address to, uint256 amount) external running allowed(to) {
        _mint(to, amount);
    }

    function pause() external onlyIssuer {
        paused = true;
        emit Pause();
    }

    function unpause() external onlyIssuer {
        paused = false;
        emit Unpause();
    }

    function blacklist(address account) external onlyIssuer {
        isBlacklisted[account] = true;
        emit Blacklisted(account);
    }

    function unBlacklist(address account) external onlyIssuer {
        isBlacklisted[account] = false;
        emit UnBlacklisted(account);
    }

    function approve(address spender, uint256 value) public override running allowed(msg.sender) allowed(spender) returns (bool) {
        return super.approve(spender, value);
    }

    function transfer(address to, uint256 value) public override running allowed(msg.sender) allowed(to) returns (bool) {
        return super.transfer(to, value);
    }

    function transferFrom(address from, address to, uint256 value)
        public
        override
        running
        allowed(msg.sender)
        allowed(from)
        allowed(to)
        returns (bool)
    {
        return super.transferFrom(from, to, value);
    }
}

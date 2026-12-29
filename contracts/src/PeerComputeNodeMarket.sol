// SPDX-License-Identifier: AGPL-3.0-only
pragma solidity 0.8.30;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {PeerComputeMarket} from "./PeerComputeMarket.sol";
import {PeerComputeNodes} from "./PeerComputeNodes.sol";

/// @title The market with orders tied to a node. Fee, deadlines and refunds are those of PeerComputeMarket.
/// @notice The seller signs `termsHash`, which here contains node and configuration version. Both must be
///         current when the order is paid, and are reported in the same transaction. An order without them is
///         refused. This shows which declared configuration was sold, not which hardware did the work.
contract PeerComputeNodeMarket is PeerComputeMarket {
    bytes32 public constant BINDING_TYPEHASH = keccak256("BoundTerms(bytes32 terms,bytes32 node,uint64 version)");
    PeerComputeNodes public immutable nodes;

    event Bound(bytes32 indexed orderId, bytes32 indexed node, bytes32 indexed pool, uint64 version);

    constructor(IERC20 token_, uint256 maxOrderAmount_, address maintenance_, PeerComputeNodes nodes_)
        PeerComputeMarket(token_, maxOrderAmount_, maintenance_)
    {
        require(address(nodes_).code.length > 0, "nodes");
        nodes = nodes_;
    }

    function fund(Quote calldata, bytes calldata) public pure override returns (bytes32) {
        revert InvalidQuote("node missing");
    }

    function fundBound(Quote calldata q, bytes calldata sellerSignature, bytes32 terms, bytes32 node, uint64 version)
        external
        returns (bytes32 orderId)
    {
        PeerComputeNodes.Node memory current = nodes.getNode(node);
        if (current.seller != q.seller) revert InvalidQuote("node");
        if (version == 0 || current.version != version) revert InvalidQuote("node version");
        if (q.termsHash != keccak256(abi.encode(BINDING_TYPEHASH, terms, node, version))) revert InvalidQuote("binding");
        orderId = super.fund(q, sellerSignature);
        emit Bound(orderId, node, current.pool, version);
    }
}

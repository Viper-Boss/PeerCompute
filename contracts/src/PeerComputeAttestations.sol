// SPDX-License-Identifier: AGPL-3.0-only
pragma solidity 0.8.30;

import {PeerComputeNodes} from "./PeerComputeNodes.sol";

/// @title Statements of verifiers: "the operator of this node passed an identity check".
/// @notice Test chain only. Anyone can call themselves a verifier here. A statement is worth exactly as much as
///         the reader trusts the address that made it, and readers choose those addresses themselves.
///         No proof, no identifier of a person and no other personal data belongs in here.
contract PeerComputeAttestations {
    enum Environment {
        None,
        Test, // made up on this computer; no person was checked
        Staging,
        Sandbox,
        Production
    }

    uint64 public constant MAX_LIFETIME = 366 days;
    PeerComputeNodes public immutable nodes;

    event Attested(address indexed verifier, bytes32 indexed node, Environment environment, uint64 expiresAt);
    event Revoked(address indexed verifier, bytes32 indexed node);

    error InvalidAttestation(string reason);

    constructor(PeerComputeNodes nodes_) {
        require(block.chainid == 31337, "local test chain only");
        nodes = nodes_;
    }

    /// @notice Replaces the verifier's earlier statement about this node.
    function attest(bytes32 node, Environment environment, uint64 expiresAt) external {
        address seller = nodes.getNode(node).seller;
        if (seller == address(0)) revert InvalidAttestation("unknown node");
        if (seller == msg.sender) revert InvalidAttestation("own node");
        if (environment == Environment.None) revert InvalidAttestation("environment");
        if (expiresAt <= block.timestamp || expiresAt > block.timestamp + MAX_LIFETIME) revert InvalidAttestation("expiry");
        emit Attested(msg.sender, node, environment, expiresAt);
    }

    function revoke(bytes32 node) external {
        emit Revoked(msg.sender, node);
    }
}

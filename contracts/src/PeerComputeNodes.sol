// SPDX-License-Identifier: AGPL-3.0-only
pragma solidity 0.8.30;

/// @title Lasting names for the nodes of sellers, and what hardware each claims to have, version by version.
/// @notice Test chain only. A declaration is the seller's own claim; nothing here verifies hardware.
///         An id contains the seller's address, so nobody can register, change or imitate the node of another.
///         A version is valid from `since` until the next one. Nothing can be removed.
contract PeerComputeNodes {
    uint256 public constant MAX_DATA = 1024;

    struct Node {
        address seller;
        uint64 version;
        uint64 since;
        bytes32 pool;
    }

    mapping(bytes32 node => Node) private _nodes;

    /// @param pool The hardware that does the work. Nodes of one seller may share it, and then its capacity, too.
    event Configured(
        address indexed seller, bytes32 indexed node, uint64 version, bytes32 pool, uint64 since, bytes data
    );

    error WrongVersion(uint64 expected);
    error InvalidNode(string reason);

    constructor() {
        require(block.chainid == 31337, "local test chain only");
    }

    function nodeId(address seller, bytes32 name) public pure returns (bytes32) {
        return keccak256(abi.encode("PeerCompute node", seller, name));
    }

    function poolId(address seller, bytes32 name) public pure returns (bytes32) {
        return keccak256(abi.encode("PeerCompute pool", seller, name));
    }

    function getNode(bytes32 node) external view returns (Node memory) {
        return _nodes[node];
    }

    function configure(bytes32 name, bytes32 poolName, uint64 version, bytes calldata data) external {
        if (data.length == 0 || data.length > MAX_DATA) revert InvalidNode("data");
        bytes32 node = nodeId(msg.sender, name);
        uint64 expected = _nodes[node].version + 1;
        if (version != expected) revert WrongVersion(expected);
        bytes32 pool = poolId(msg.sender, poolName);
        _nodes[node] = Node(msg.sender, version, uint64(block.timestamp), pool);
        emit Configured(msg.sender, node, version, pool, uint64(block.timestamp), data);
    }
}

// SPDX-License-Identifier: AGPL-3.0-only
pragma solidity 0.8.30;

/// @title A public notice board where sellers list what they offer.
/// @notice Test chain only. It holds no money and decides nothing: every node builds its own list from the
///         events. The publisher is whoever sent the transaction, so nobody can list for somebody else.
///         What a listing says is the publisher's own claim, and anyone can publish anything.
contract PeerComputeListings {
    uint256 public constant MAX_DATA = 2048;
    uint64 public constant MAX_LIFETIME = 30 days;

    /// @notice The last revision used, also after a withdrawal. Revisions count up from 1.
    mapping(address seller => mapping(bytes32 serviceId => uint64)) public revisionOf;

    event Listed(
        address indexed seller, bytes32 indexed serviceId, uint64 revision, uint64 expiresAt, bytes data
    );
    event Withdrawn(address indexed seller, bytes32 indexed serviceId, uint64 revision);

    error WrongRevision(uint64 expected);
    error InvalidListing(string reason);

    constructor() {
        require(block.chainid == 31337, "local test chain only");
    }

    /// @notice `data` is bytes, not a string: readers must cope with anything, invalid text included.
    ///         Creates, changes or renews a listing. Naming the revision keeps two changes from crossing.
    function publish(bytes32 serviceId, uint64 revision, uint64 expiresAt, bytes calldata data) external {
        if (expiresAt <= block.timestamp || expiresAt > block.timestamp + MAX_LIFETIME) revert InvalidListing("expiry");
        if (data.length == 0 || data.length > MAX_DATA) revert InvalidListing("data");
        _next(serviceId, revision);
        emit Listed(msg.sender, serviceId, revision, expiresAt, data);
    }

    function withdraw(bytes32 serviceId, uint64 revision) external {
        if (revisionOf[msg.sender][serviceId] == 0) revert InvalidListing("never listed");
        _next(serviceId, revision);
        emit Withdrawn(msg.sender, serviceId, revision);
    }

    function _next(bytes32 serviceId, uint64 revision) private {
        uint64 expected = revisionOf[msg.sender][serviceId] + 1;
        if (revision != expected) revert WrongRevision(expected);
        revisionOf[msg.sender][serviceId] = revision;
    }
}

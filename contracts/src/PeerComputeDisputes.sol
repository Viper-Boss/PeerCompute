// SPDX-License-Identifier: AGPL-3.0-only
pragma solidity 0.8.30;

import {PeerComputeEscrow} from "./PeerComputeEscrow.sol";

/// @title Public index of appeals against rejected orders. An exercise, not arbitration.
/// @notice Test chain only. It holds no token, moves none and cannot change an order: what a rejection paid out
///         stays paid out. It decides nothing about who is right. Entries are added, never altered.
///         Only digests are kept here. The wording, prompts and answers stay with the two sides.
///
///         Anyone but the two sides can review. As with verifiers, a review is worth what the reader thinks of the
///         address that made it, and readers name those addresses themselves.
contract PeerComputeDisputes {
    enum Position {
        None, // of a corrected review: taken back
        AgainstRejection,
        ForRejection,
        Unclear
    }

    struct Case {
        address escrow; // zero without an appeal
        uint64 reviewBy;
        bool answered;
        bool appealWithdrawn;
        bool rejectionWithdrawn;
    }

    uint64 public constant APPEAL_WINDOW = 7 days; // after the last moment in which the order could be rejected
    uint64 public constant REVIEW_WINDOW = 7 days; // after the appeal

    mapping(address escrow => bool) public isEscrow;
    mapping(bytes32 orderId => Case) private _cases;
    mapping(bytes32 orderId => mapping(address reviewer => bool)) private _hasReviewed;
    mapping(bytes32 orderId => mapping(address reviewer => Position)) public positionOf;

    event Appealed(bytes32 indexed orderId, address indexed seller, address escrow, bytes32 digest, uint64 reviewBy);
    event Answered(bytes32 indexed orderId, address indexed buyer, bytes32 digest);
    event Reviewed(bytes32 indexed orderId, address indexed reviewer, Position position, bytes32 digest);
    event ReviewCorrected(bytes32 indexed orderId, address indexed reviewer, Position position, bytes32 digest);
    event AppealWithdrawn(bytes32 indexed orderId, address indexed seller, bytes32 digest);
    event RejectionWithdrawn(bytes32 indexed orderId, address indexed buyer, address escrow, bytes32 digest);

    error NotAllowed();
    error NotRejected();
    error AlreadyDone();
    error CaseClosed();
    error NoAppeal();
    error NoReview();
    error InvalidEntry();
    error TooLate(uint64 deadline);

    constructor(address[] memory escrows) {
        require(block.chainid == 31337, "local test chain only");
        for (uint256 i = 0; i < escrows.length; i++) {
            isEscrow[escrows[i]] = true;
        }
    }

    function getCase(bytes32 orderId) external view returns (Case memory) {
        return _cases[orderId];
    }

    /// @notice The seller of a rejected order disagrees. Once for each order.
    function appeal(address escrow, bytes32 orderId, bytes32 digest) external {
        PeerComputeEscrow.Order memory o = _rejected(escrow, orderId);
        Case storage c = _cases[orderId];
        if (msg.sender != o.seller) revert NotAllowed();
        if (c.rejectionWithdrawn) revert CaseClosed();
        if (c.escrow != address(0)) revert AlreadyDone();
        if (block.timestamp > o.reviewBy + APPEAL_WINDOW) revert TooLate(o.reviewBy + APPEAL_WINDOW);
        _checkDigest(digest);
        c.escrow = escrow;
        c.reviewBy = uint64(block.timestamp) + REVIEW_WINDOW;
        emit Appealed(orderId, msg.sender, escrow, digest, c.reviewBy);
    }

    /// @notice The buyer's side of it. Once, and voluntary: silence is not an admission.
    function answer(bytes32 orderId, bytes32 digest) external {
        Case storage c = _open(orderId);
        if (msg.sender != _order(c.escrow, orderId).buyer) revert NotAllowed();
        if (c.answered) revert AlreadyDone();
        _checkDigest(digest);
        c.answered = true;
        emit Answered(orderId, msg.sender, digest);
    }

    /// @notice What somebody else found who was shown the texts. Changes no order and pays nobody.
    function review(bytes32 orderId, Position position, bytes32 digest) external {
        Case storage c = _open(orderId);
        PeerComputeEscrow.Order memory o = _order(c.escrow, orderId);
        if (msg.sender == o.buyer || msg.sender == o.seller) revert NotAllowed();
        if (_hasReviewed[orderId][msg.sender]) revert AlreadyDone();
        if (position == Position.None) revert InvalidEntry();
        _checkDigest(digest);
        _hasReviewed[orderId][msg.sender] = true;
        positionOf[orderId][msg.sender] = position;
        emit Reviewed(orderId, msg.sender, position, digest);
    }

    /// @notice A reviewer puts right an earlier review, at any time. The earlier entry stays in the history.
    function correctReview(bytes32 orderId, Position position, bytes32 digest) external {
        if (!_hasReviewed[orderId][msg.sender]) revert NoReview();
        if (positionOf[orderId][msg.sender] == position) revert AlreadyDone();
        _checkDigest(digest);
        positionOf[orderId][msg.sender] = position;
        emit ReviewCorrected(orderId, msg.sender, position, digest);
    }

    function withdrawAppeal(bytes32 orderId, bytes32 digest) external {
        Case storage c = _cases[orderId];
        if (c.escrow == address(0)) revert NoAppeal();
        if (msg.sender != _order(c.escrow, orderId).seller) revert NotAllowed();
        if (c.appealWithdrawn) revert AlreadyDone();
        _checkDigest(digest);
        c.appealWithdrawn = true;
        emit AppealWithdrawn(orderId, msg.sender, digest);
    }

    /// @notice The buyer says that the rejection was a mistake, with or without an appeal. The money stays as it is.
    function withdrawRejection(address escrow, bytes32 orderId, bytes32 digest) external {
        PeerComputeEscrow.Order memory o = _rejected(escrow, orderId);
        Case storage c = _cases[orderId];
        if (msg.sender != o.buyer) revert NotAllowed();
        if (c.rejectionWithdrawn) revert AlreadyDone();
        _checkDigest(digest);
        c.rejectionWithdrawn = true;
        emit RejectionWithdrawn(orderId, msg.sender, escrow, digest);
    }

    /// An appeal that can still be answered and reviewed.
    function _open(bytes32 orderId) private view returns (Case storage c) {
        c = _cases[orderId];
        if (c.escrow == address(0)) revert NoAppeal();
        if (c.appealWithdrawn || c.rejectionWithdrawn) revert CaseClosed();
        if (block.timestamp > c.reviewBy) revert TooLate(c.reviewBy);
    }

    function _order(address escrow, bytes32 orderId) private view returns (PeerComputeEscrow.Order memory) {
        return PeerComputeEscrow(escrow).getOrder(orderId);
    }

    function _rejected(address escrow, bytes32 orderId) private view returns (PeerComputeEscrow.Order memory o) {
        if (!isEscrow[escrow]) revert NotAllowed();
        o = _order(escrow, orderId);
        if (o.state != PeerComputeEscrow.State.Rejected) revert NotRejected();
    }

    function _checkDigest(bytes32 digest) private pure {
        if (digest == bytes32(0)) revert InvalidEntry();
    }
}

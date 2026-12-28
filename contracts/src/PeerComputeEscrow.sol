// SPDX-License-Identifier: AGPL-3.0-only
pragma solidity 0.8.30;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import {ECDSA} from "@openzeppelin/contracts/utils/cryptography/ECDSA.sol";
import {EIP712} from "@openzeppelin/contracts/utils/cryptography/EIP712.sol";
import {ReentrancyGuard} from "@openzeppelin/contracts/utils/ReentrancyGuard.sol";

/// @title Single-order escrow for a buyer and a seller of one inference request.
/// @notice Test chain only. It does NOT prove which model ran, nor that a delivered result is any good.
///         There is no owner, no fee and no upgrade path.
///
///         Funded    -> Delivered  seller commits to a salted output digest before `deliverBy`
///         Funded    -> Refunded   anyone after `deliverBy`; the seller at any time (e.g. inference failed)
///         Delivered -> Settled    buyer confirms, or anyone after `reviewBy`
///         Delivered -> Rejected   buyer, until `reviewBy`; the amount is split in half
contract PeerComputeEscrow is EIP712, ReentrancyGuard {
    using SafeERC20 for IERC20;

    enum State {
        None,
        Funded,
        Delivered,
        Settled,
        Refunded,
        Rejected
    }

    struct Quote {
        address buyer;
        address seller;
        address token;
        uint256 amount;
        bytes32 termsHash;
        uint64 expiresAt;
        uint64 deliveryWindow;
        uint64 reviewWindow;
        bytes32 nonce;
    }

    struct Order {
        address buyer;
        address seller;
        uint256 amount;
        uint64 deliverBy;
        uint64 reviewWindow;
        uint64 reviewBy;
        State state;
        bytes32 outputDigest;
    }

    bytes32 public constant QUOTE_TYPEHASH = keccak256(
        "Quote(address buyer,address seller,address token,uint256 amount,bytes32 termsHash,uint64 expiresAt,uint64 deliveryWindow,uint64 reviewWindow,bytes32 nonce)"
    );
    uint64 public constant MIN_WINDOW = 10 seconds;
    uint64 public constant MAX_WINDOW = 7 days;

    IERC20 public immutable token;
    uint256 public immutable maxOrderAmount;

    mapping(bytes32 orderId => Order) private _orders;

    event Funded(bytes32 indexed orderId, address indexed buyer, address indexed seller, uint256 amount, uint64 deliverBy);
    event Delivered(bytes32 indexed orderId, bytes32 outputDigest, uint64 reviewBy);
    event Closed(bytes32 indexed orderId, State state, uint256 toBuyer, uint256 toSeller);

    error WrongState(State actual);
    error NotAllowed();
    error InvalidQuote(string reason);
    error TooEarly(uint64 availableAfter);
    error TooLate(uint64 deadline);

    constructor(IERC20 token_, uint256 maxOrderAmount_) EIP712("PeerCompute", "0.1") {
        require(block.chainid == 31337, "local test chain only");
        token = token_;
        maxOrderAmount = maxOrderAmount_;
    }

    /// @notice The EIP-712 digest the seller signs. It doubles as the order id, so an id commits to every
    ///         quote field, this chain and this contract, and one quote can be funded only once.
    function orderIdOf(Quote calldata q) public view returns (bytes32) {
        return _hashTypedDataV4(
            keccak256(
                abi.encode(
                    QUOTE_TYPEHASH,
                    q.buyer,
                    q.seller,
                    q.token,
                    q.amount,
                    q.termsHash,
                    q.expiresAt,
                    q.deliveryWindow,
                    q.reviewWindow,
                    q.nonce
                )
            )
        );
    }

    function getOrder(bytes32 orderId) external view returns (Order memory) {
        return _orders[orderId];
    }

    function fund(Quote calldata q, bytes calldata sellerSignature) public virtual nonReentrant returns (bytes32 orderId) {
        if (msg.sender != q.buyer) revert NotAllowed();
        if (q.buyer == q.seller) revert InvalidQuote("buyer is seller");
        if (q.token != address(token)) revert InvalidQuote("token");
        if (q.amount == 0 || q.amount > maxOrderAmount) revert InvalidQuote("amount");
        if (block.timestamp > q.expiresAt) revert InvalidQuote("expired");
        _checkWindow(q.deliveryWindow);
        _checkWindow(q.reviewWindow);

        orderId = orderIdOf(q);
        if (_orders[orderId].state != State.None) revert WrongState(_orders[orderId].state);
        if (ECDSA.recover(orderId, sellerSignature) != q.seller) revert InvalidQuote("signature");

        uint64 deliverBy = uint64(block.timestamp) + q.deliveryWindow;
        _orders[orderId] = Order({
            buyer: q.buyer,
            seller: q.seller,
            amount: q.amount,
            deliverBy: deliverBy,
            reviewWindow: q.reviewWindow,
            reviewBy: 0,
            state: State.Funded,
            outputDigest: bytes32(0)
        });
        emit Funded(orderId, q.buyer, q.seller, q.amount, deliverBy);
        token.safeTransferFrom(q.buyer, address(this), q.amount);
    }

    function deliver(bytes32 orderId, bytes32 outputDigest) external {
        Order storage o = _expect(orderId, State.Funded);
        if (msg.sender != o.seller) revert NotAllowed();
        if (block.timestamp > o.deliverBy) revert TooLate(o.deliverBy);
        o.state = State.Delivered;
        o.outputDigest = outputDigest;
        o.reviewBy = uint64(block.timestamp) + o.reviewWindow;
        emit Delivered(orderId, outputDigest, o.reviewBy);
    }

    function confirm(bytes32 orderId) external nonReentrant {
        Order storage o = _expect(orderId, State.Delivered);
        if (msg.sender != o.buyer) revert NotAllowed();
        _close(orderId, o, State.Settled, 0);
    }

    /// @notice Pays the seller when the buyer stayed silent for the whole review window.
    function claim(bytes32 orderId) external nonReentrant {
        Order storage o = _expect(orderId, State.Delivered);
        if (block.timestamp <= o.reviewBy) revert TooEarly(o.reviewBy);
        _close(orderId, o, State.Settled, 0);
    }

    /// @notice Demo rule, not arbitration: each side gets half, and an odd unit goes to the buyer.
    function reject(bytes32 orderId) external nonReentrant {
        Order storage o = _expect(orderId, State.Delivered);
        if (msg.sender != o.buyer) revert NotAllowed();
        if (block.timestamp > o.reviewBy) revert TooLate(o.reviewBy);
        _close(orderId, o, State.Rejected, o.amount - o.amount / 2);
    }

    function refund(bytes32 orderId) external nonReentrant {
        Order storage o = _expect(orderId, State.Funded);
        if (msg.sender != o.seller && block.timestamp <= o.deliverBy) revert TooEarly(o.deliverBy);
        _close(orderId, o, State.Refunded, o.amount);
    }

    function _expect(bytes32 orderId, State wanted) private view returns (Order storage o) {
        o = _orders[orderId];
        if (o.state != wanted) revert WrongState(o.state);
    }

    function _checkWindow(uint64 window) private pure {
        if (window < MIN_WINDOW || window > MAX_WINDOW) revert InvalidQuote("window");
    }

    function _close(bytes32 orderId, Order storage o, State state, uint256 toBuyer) internal virtual {
        uint256 toSeller = o.amount - toBuyer;
        o.state = state;
        emit Closed(orderId, state, toBuyer, toSeller);
        if (toBuyer > 0) token.safeTransfer(o.buyer, toBuyer);
        if (toSeller > 0) token.safeTransfer(o.seller, toSeller);
    }
}

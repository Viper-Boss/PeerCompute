// SPDX-License-Identifier: AGPL-3.0-only
pragma solidity 0.8.30;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import {ECDSA} from "@openzeppelin/contracts/utils/cryptography/ECDSA.sol";
import {EIP712} from "@openzeppelin/contracts/utils/cryptography/EIP712.sol";
import {ReentrancyGuard} from "@openzeppelin/contracts/utils/ReentrancyGuard.sol";

/// @title Escrow for one answer that is paid by use, up to a limit both sides signed before.
/// @notice Test chain only. It counts nothing itself and does NOT prove a count, nor which model ran.
///
///         The buyer locks the price of the largest allowed use. The seller reports the use together with the digest
///         of the answer; more than the limit is refused, so no answer can cost more than what was locked.
///         If the buyer counted less, the part both agree on is paid and the rest is split in half.
///         Orders with one fixed price are settled by the other contracts, which this one does not touch.
contract PeerComputeMetered is EIP712, ReentrancyGuard {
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
        bytes32 unit;
        uint64 inputPrice;
        uint64 outputPrice;
        uint64 maxInput;
        uint64 maxOutput;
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
        uint64 inputPrice;
        uint64 outputPrice;
        uint64 maxInput;
        uint64 maxOutput;
        uint64 inputUnits;
        uint64 outputUnits;
    }

    uint256 public constant METERED_VERSION = 1;
    uint256 public constant PRICED_UNITS = 1000;
    bytes32 public constant UNIT =
        keccak256("PeerCompute unit 1: Unicode code points of the prompt and of the answer");
    bytes32 public constant QUOTE_TYPEHASH = keccak256(
        "MeteredQuote(address buyer,address seller,address token,bytes32 unit,uint64 inputPrice,uint64 outputPrice,uint64 maxInput,uint64 maxOutput,bytes32 termsHash,uint64 expiresAt,uint64 deliveryWindow,uint64 reviewWindow,bytes32 nonce)"
    );
    uint64 public constant MIN_WINDOW = 10 seconds;
    uint64 public constant MAX_WINDOW = 7 days;

    IERC20 public immutable token;
    uint256 public immutable maxOrderAmount;
    uint256 public immutable FEE_BPS;
    address public immutable maintenance;

    mapping(bytes32 orderId => Order) private _orders;

    event Funded(bytes32 indexed orderId, address indexed buyer, address indexed seller, uint256 amount, uint64 deliverBy);
    event Delivered(bytes32 indexed orderId, bytes32 outputDigest, uint64 reviewBy);
    event Used(bytes32 indexed orderId, uint64 inputUnits, uint64 outputUnits, uint256 charge);
    event Disputed(bytes32 indexed orderId, uint64 inputUnits, uint64 outputUnits, uint256 undisputed);
    event Closed(bytes32 indexed orderId, State state, uint256 toBuyer, uint256 toSeller);
    event FeePaid(bytes32 indexed orderId, address indexed maintenance, uint256 gross, uint256 fee);

    error WrongState(State actual);
    error NotAllowed();
    error InvalidQuote(string reason);
    error TooEarly(uint64 availableAfter);
    error TooLate(uint64 deadline);
    error OverLimit();
    error NotLess();

    /// @param maintenance_ Gets 1% of what sellers earn. The zero address means direct orders without any fee.
    constructor(IERC20 token_, uint256 maxOrderAmount_, address maintenance_) EIP712("PeerCompute", "0.1") {
        require(block.chainid == 31337, "local test chain only");
        require(maintenance_ != address(this) && maintenance_ != address(token_), "maintenance address");
        token = token_;
        maxOrderAmount = maxOrderAmount_;
        maintenance = maintenance_;
        FEE_BPS = maintenance_ == address(0) ? 0 : 100;
    }

    function orderIdOf(Quote calldata q) public view returns (bytes32) {
        // A struct of static values is encoded like the list of its fields.
        return _hashTypedDataV4(keccak256(abi.encode(QUOTE_TYPEHASH, q)));
    }

    function getOrder(bytes32 orderId) external view returns (Order memory) {
        return _orders[orderId];
    }

    /// @notice Rounded down once, for the sum of both parts.
    function chargeFor(uint64 inputPrice, uint64 outputPrice, uint64 inputUnits, uint64 outputUnits)
        public
        pure
        returns (uint256)
    {
        return (uint256(inputPrice) * inputUnits + uint256(outputPrice) * outputUnits) / PRICED_UNITS;
    }

    function feeOn(uint256 gross) public view returns (uint256) {
        return gross * FEE_BPS / 10_000;
    }

    function fund(Quote calldata q, bytes calldata sellerSignature) external nonReentrant returns (bytes32 orderId) {
        if (msg.sender != q.buyer) revert NotAllowed();
        if (q.buyer == q.seller) revert InvalidQuote("buyer is seller");
        if (q.token != address(token)) revert InvalidQuote("token");
        if (q.unit != UNIT) revert InvalidQuote("unit");
        uint256 amount = chargeFor(q.inputPrice, q.outputPrice, q.maxInput, q.maxOutput);
        if (amount == 0 || amount > maxOrderAmount) revert InvalidQuote("amount");
        if (block.timestamp > q.expiresAt) revert InvalidQuote("expired");
        _checkWindow(q.deliveryWindow);
        _checkWindow(q.reviewWindow);

        orderId = orderIdOf(q);
        if (_orders[orderId].state != State.None) revert WrongState(_orders[orderId].state);
        if (ECDSA.recover(orderId, sellerSignature) != q.seller) revert InvalidQuote("signature");

        Order storage o = _orders[orderId];
        o.buyer = q.buyer;
        o.seller = q.seller;
        o.amount = amount;
        o.deliverBy = uint64(block.timestamp) + q.deliveryWindow;
        o.reviewWindow = q.reviewWindow;
        o.state = State.Funded;
        o.inputPrice = q.inputPrice;
        o.outputPrice = q.outputPrice;
        o.maxInput = q.maxInput;
        o.maxOutput = q.maxOutput;
        emit Funded(orderId, q.buyer, q.seller, amount, o.deliverBy);
        token.safeTransferFrom(q.buyer, address(this), amount);
    }

    /// @notice The seller's own count. It can never exceed what the buyer agreed to.
    function deliver(bytes32 orderId, bytes32 outputDigest, uint64 inputUnits, uint64 outputUnits) external {
        Order storage o = _expect(orderId, State.Funded);
        if (msg.sender != o.seller) revert NotAllowed();
        if (block.timestamp > o.deliverBy) revert TooLate(o.deliverBy);
        if (inputUnits > o.maxInput || outputUnits > o.maxOutput) revert OverLimit();
        o.state = State.Delivered;
        o.outputDigest = outputDigest;
        o.inputUnits = inputUnits;
        o.outputUnits = outputUnits;
        o.reviewBy = uint64(block.timestamp) + o.reviewWindow;
        emit Delivered(orderId, outputDigest, o.reviewBy);
        emit Used(orderId, inputUnits, outputUnits, _charge(o));
    }

    function confirm(bytes32 orderId) external nonReentrant {
        Order storage o = _expect(orderId, State.Delivered);
        if (msg.sender != o.buyer) revert NotAllowed();
        _close(orderId, o, State.Settled, _charge(o));
    }

    /// @notice Pays the seller's count when the buyer stayed silent for the whole review window.
    function claim(bytes32 orderId) external nonReentrant {
        Order storage o = _expect(orderId, State.Delivered);
        if (block.timestamp <= o.reviewBy) revert TooEarly(o.reviewBy);
        _close(orderId, o, State.Settled, _charge(o));
    }

    /// @notice The buyer counted less. Demo rule, not arbitration: what both agree on is paid, the difference is
    ///         split in half, and an odd unit goes to the buyer. A count of zero rejects the whole answer.
    function dispute(bytes32 orderId, uint64 inputUnits, uint64 outputUnits) external nonReentrant {
        Order storage o = _expect(orderId, State.Delivered);
        if (msg.sender != o.buyer) revert NotAllowed();
        if (block.timestamp > o.reviewBy) revert TooLate(o.reviewBy);
        if (inputUnits > o.inputUnits || outputUnits > o.outputUnits) revert NotLess();
        if (inputUnits == o.inputUnits && outputUnits == o.outputUnits) revert NotLess();
        uint256 undisputed = chargeFor(o.inputPrice, o.outputPrice, inputUnits, outputUnits);
        emit Disputed(orderId, inputUnits, outputUnits, undisputed);
        _close(orderId, o, State.Rejected, undisputed + (_charge(o) - undisputed) / 2);
    }

    function refund(bytes32 orderId) external nonReentrant {
        Order storage o = _expect(orderId, State.Funded);
        if (msg.sender != o.seller && block.timestamp <= o.deliverBy) revert TooEarly(o.deliverBy);
        _close(orderId, o, State.Refunded, 0);
    }

    function _charge(Order storage o) private view returns (uint256) {
        return chargeFor(o.inputPrice, o.outputPrice, o.inputUnits, o.outputUnits);
    }

    function _expect(bytes32 orderId, State wanted) private view returns (Order storage o) {
        o = _orders[orderId];
        if (o.state != wanted) revert WrongState(o.state);
    }

    function _checkWindow(uint64 window) private pure {
        if (window < MIN_WINDOW || window > MAX_WINDOW) revert InvalidQuote("window");
    }

    /// `gross` never exceeds `amount`: the units are limited, and the charge grows with them.
    function _close(bytes32 orderId, Order storage o, State state, uint256 gross) private {
        uint256 toBuyer = o.amount - gross;
        uint256 fee = feeOn(gross);
        o.state = state;
        emit Closed(orderId, state, toBuyer, gross - fee);
        if (FEE_BPS > 0 && gross > 0) emit FeePaid(orderId, maintenance, gross, fee);
        if (toBuyer > 0) token.safeTransfer(o.buyer, toBuyer);
        if (gross > 0) token.safeTransfer(o.seller, gross - fee);
        if (fee > 0) token.safeTransfer(maintenance, fee);
    }
}

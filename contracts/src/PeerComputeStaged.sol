// SPDX-License-Identifier: AGPL-3.0-only
pragma solidity 0.8.30;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import {ECDSA} from "@openzeppelin/contracts/utils/cryptography/ECDSA.sol";
import {EIP712} from "@openzeppelin/contracts/utils/cryptography/EIP712.sol";
import {ReentrancyGuard} from "@openzeppelin/contracts/utils/ReentrancyGuard.sol";

/// @title Escrow for one answer that is paid by use and confirmed in steps while it is read.
/// @notice Test chain only. It counts nothing itself and does NOT prove a count, nor which model ran.
///
///         As with PeerComputeMetered the buyer locks the price of the largest allowed use, and no answer can cost more.
///         New is what both sides sign before: the buyer confirms what has arrived, and the seller hands out at most
///         `step` characters beyond the last confirmation. With the delivery the seller shows that confirmation.
///         What was confirmed is owed whatever happens afterwards; only what lies beyond it can still be disputed,
///         and the contract refuses a report that goes further than one step beyond it. So neither side can lose more
///         in a dispute than half the price of what was not confirmed. A confirmation says that characters
///         have arrived. It says nothing about how good they are.
contract PeerComputeStaged is EIP712, ReentrancyGuard {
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
        uint64 step; // most characters of the answer beyond the last confirmation
        uint64 patience; // seconds the seller waits for a confirmation before the answer ends there
        bytes32 node; // of the seller's hardware, or zero; read by others, not checked here
        bytes32 termsHash;
        uint64 expiresAt;
        uint64 deliveryWindow;
        uint64 reviewWindow;
        bytes32 nonce;
    }

    /// Signed by the buyer. Each one replaces those before; the salted digest is of the answer up to `outputUnits`.
    struct Progress {
        uint64 inputUnits;
        uint64 outputUnits;
        bytes32 textDigest;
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
        uint64 step;
        uint64 confirmedInput;
        uint64 confirmedOutput;
    }

    uint256 public constant METERED_VERSION = 2;
    uint256 public constant PRICED_UNITS = 1000;
    bytes32 public constant UNIT =
        keccak256("PeerCompute unit 1: Unicode code points of the prompt and of the answer");
    bytes32 public constant QUOTE_TYPEHASH = keccak256(
        "StagedQuote(address buyer,address seller,address token,bytes32 unit,uint64 inputPrice,uint64 outputPrice,uint64 maxInput,uint64 maxOutput,uint64 step,uint64 patience,bytes32 node,bytes32 termsHash,uint64 expiresAt,uint64 deliveryWindow,uint64 reviewWindow,bytes32 nonce)"
    );
    bytes32 public constant PROGRESS_TYPEHASH =
        keccak256("Progress(bytes32 orderId,uint64 inputUnits,uint64 outputUnits,bytes32 textDigest)");
    uint64 public constant MIN_WINDOW = 10 seconds;
    uint64 public constant MAX_WINDOW = 7 days;

    IERC20 public immutable token;
    uint256 public immutable maxOrderAmount;
    uint256 public immutable FEE_BPS;
    address public immutable maintenance;

    mapping(bytes32 orderId => Order) private _orders;

    event Funded(bytes32 indexed orderId, address indexed buyer, address indexed seller, uint256 amount, uint64 deliverBy);
    event Placed(bytes32 indexed orderId, bytes32 indexed node, uint64 step);
    event Delivered(bytes32 indexed orderId, bytes32 outputDigest, uint64 reviewBy);
    event Used(bytes32 indexed orderId, uint64 inputUnits, uint64 outputUnits, uint256 charge);
    event Confirmed(bytes32 indexed orderId, uint64 inputUnits, uint64 outputUnits);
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
    error BadConfirmation();
    error BeyondStep();
    error BelowConfirmed();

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
        if (q.step == 0 || q.patience == 0 || q.patience >= q.deliveryWindow) revert InvalidQuote("step");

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
        o.step = q.step;
        emit Funded(orderId, q.buyer, q.seller, amount, o.deliverBy);
        emit Placed(orderId, q.node, q.step);
        token.safeTransferFrom(q.buyer, address(this), amount);
    }

    /// @notice What the buyer signs while reading.
    function progressHash(bytes32 orderId, Progress calldata p) public view returns (bytes32) {
        return _hashTypedDataV4(keccak256(abi.encode(PROGRESS_TYPEHASH, orderId, p)));
    }

    /// @notice The seller's own count with the buyer's last confirmation, or with an empty signature if there is none.
    ///         It can exceed neither what the buyer agreed to nor what was confirmed by more than one step.
    function deliver(
        bytes32 orderId,
        bytes32 outputDigest,
        uint64 inputUnits,
        uint64 outputUnits,
        Progress calldata p,
        bytes calldata buyerSignature
    ) external {
        Order storage o = _expect(orderId, State.Funded);
        if (msg.sender != o.seller) revert NotAllowed();
        if (block.timestamp > o.deliverBy) revert TooLate(o.deliverBy);
        if (inputUnits > o.maxInput || outputUnits > o.maxOutput) revert OverLimit();
        uint64 confirmed = 0;
        if (buyerSignature.length > 0) {
            if (ECDSA.recover(progressHash(orderId, p), buyerSignature) != o.buyer) revert BadConfirmation();
            if (p.inputUnits != inputUnits || p.outputUnits > outputUnits) revert BadConfirmation();
            confirmed = p.outputUnits;
            o.confirmedInput = inputUnits;
            o.confirmedOutput = confirmed;
        }
        if (outputUnits - confirmed > o.step) revert BeyondStep();
        o.state = State.Delivered;
        o.outputDigest = outputDigest;
        o.inputUnits = inputUnits;
        o.outputUnits = outputUnits;
        o.reviewBy = uint64(block.timestamp) + o.reviewWindow;
        emit Delivered(orderId, outputDigest, o.reviewBy);
        emit Used(orderId, inputUnits, outputUnits, _charge(o));
        if (buyerSignature.length > 0) emit Confirmed(orderId, inputUnits, confirmed);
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
    ///         split in half, and an odd unit goes to the buyer. Nothing that was confirmed can be taken back.
    function dispute(bytes32 orderId, uint64 inputUnits, uint64 outputUnits) external nonReentrant {
        Order storage o = _reviewing(orderId);
        if (inputUnits > o.inputUnits || outputUnits > o.outputUnits) revert NotLess();
        if (inputUnits == o.inputUnits && outputUnits == o.outputUnits) revert NotLess();
        if (inputUnits < o.confirmedInput || outputUnits < o.confirmedOutput) revert BelowConfirmed();
        _reject(orderId, o, inputUnits, outputUnits);
    }

    /// @notice The buyer does not accept the answer. Pays what was confirmed and half of the rest, which may be nothing:
    ///         then the whole price is due, and only the rejection stays on record.
    function reject(bytes32 orderId) external nonReentrant {
        Order storage o = _reviewing(orderId);
        _reject(orderId, o, o.confirmedInput, o.confirmedOutput);
    }

    function refund(bytes32 orderId) external nonReentrant {
        Order storage o = _expect(orderId, State.Funded);
        if (msg.sender != o.seller && block.timestamp <= o.deliverBy) revert TooEarly(o.deliverBy);
        _close(orderId, o, State.Refunded, 0);
    }

    function _reviewing(bytes32 orderId) private view returns (Order storage o) {
        o = _expect(orderId, State.Delivered);
        if (msg.sender != o.buyer) revert NotAllowed();
        if (block.timestamp > o.reviewBy) revert TooLate(o.reviewBy);
    }

    function _reject(bytes32 orderId, Order storage o, uint64 inputUnits, uint64 outputUnits) private {
        uint256 undisputed = chargeFor(o.inputPrice, o.outputPrice, inputUnits, outputUnits);
        emit Disputed(orderId, inputUnits, outputUnits, undisputed);
        _close(orderId, o, State.Rejected, undisputed + (_charge(o) - undisputed) / 2);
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

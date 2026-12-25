// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

interface Token {
    function balanceOf(address account) external view returns (uint256);
    function transfer(address to, uint256 amount) external returns (bool);
}

contract Invoice {
    address private immutable factory = msg.sender;
    address payable private immutable treasury;

    constructor(address payable destination) {
        treasury = destination;
    }

    receive() external payable {}

    function sweep(address asset) external returns (uint256 amount) {
        require(msg.sender == factory);
        if (asset == address(0)) {
            amount = address(this).balance;
            require(amount != 0);
            (bool sent,) = treasury.call{value: amount}("");
            require(sent);
        } else {
            amount = Token(asset).balanceOf(address(this));
            require(amount != 0);
            uint256 beforeBalance = Token(asset).balanceOf(treasury);
            (bool sent, bytes memory result) = asset.call(
                abi.encodeCall(Token.transfer, (treasury, amount))
            );
            require(sent && (result.length == 0 || abi.decode(result, (bool))));
            require(Token(asset).balanceOf(treasury) == beforeBalance + amount);
        }
    }
}

contract InvoiceFactory {
    address payable public immutable treasury;
    address public admin;
    address public nominee;
    mapping(address => bool) public allowed;
    bool private busy;

    event Permission(address indexed asset, bool enabled);
    event Nominated(address indexed next);
    event Accepted(address indexed next);
    event Collected(bytes32 indexed order, address indexed invoice, address indexed asset, uint256 amount);

    constructor(address payable destination, address owner) {
        require(destination != address(0) && destination != address(this) && owner != address(0));
        treasury = destination;
        admin = owner;
    }

    function nominate(address next) external {
        require(msg.sender == admin);
        nominee = next;
        emit Nominated(next);
    }

    function accept() external {
        require(msg.sender == nominee);
        admin = msg.sender;
        nominee = address(0);
        emit Accepted(admin);
    }

    function permitAsset(address asset, bool enabled) external {
        require(msg.sender == admin);
        require(!enabled || asset == address(0) || asset.code.length != 0);
        allowed[asset] = enabled;
        emit Permission(asset, enabled);
    }

    function salt(bytes32 order) private view returns (bytes32) {
        require(order != bytes32(0));
        return keccak256(abi.encode(block.chainid, order));
    }

    function predict(bytes32 order) public view returns (address) {
        bytes32 init = keccak256(abi.encodePacked(type(Invoice).creationCode, abi.encode(treasury)));
        return address(uint160(uint256(keccak256(abi.encodePacked(
            hex"ff", address(this), salt(order), init
        )))));
    }

    function collect(bytes32 order, address asset) external {
        require(!busy && allowed[asset]);
        busy = true;
        address account = predict(order);
        if (account.code.length == 0) {
            require(address(new Invoice{salt: salt(order)}(treasury)) == account);
        }
        uint256 amount = Invoice(payable(account)).sweep(asset);
        emit Collected(order, account, asset, amount);
        busy = false;
    }
}

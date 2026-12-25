const assert = require("node:assert/strict");
const solc = require("solc");
const {BrowserProvider, ContractFactory, ZeroAddress, id} = require("ethers");
const input = {
  language: 'Solidity',
  sources: {
    'InvoiceFactory.sol': {content:require('node:fs').readFileSync('InvoiceFactory.sol','utf8')},
    'Test.sol': {content:`// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;
contract Test {
  mapping(address=>uint) public balanceOf;
  function mint(address a) external { balanceOf[a] += 10; }
  function transfer(address to,uint n) external returns(bool) {
    balanceOf[msg.sender]-=n;
    balanceOf[to]+=n;
    return true;
  }
}`}
  },
  settings:{evmVersion:'paris', outputSelection:{'*':{'*':['abi','evm.bytecode.object']}}}
};
const out=JSON.parse(solc.compile(JSON.stringify(input)));
assert.deepEqual(out.errors||[],[]);
async function run() {
  const chain=require('ganache').provider({logging:{quiet:true}});
  const rpc=new BrowserProvider(chain);
  rpc.pollingInterval=20;
  const [owner,recipient,caller]=await Promise.all([0,1,2].map(n=>rpc.getSigner(n)));
  async function mock(name,...args){
    const obj=out.contracts[name+'.sol'][name];
    return (await new ContractFactory(obj.abi,obj.evm.bytecode.object,owner).deploy(...args)).waitForDeployment();
  }
  const factory=await mock('InvoiceFactory',recipient.address,owner.address);
  const token=await mock('Test');
  const order=id('invoice-1');
  const address=await factory.predict(order);
  assert.notEqual(address,await factory.predict(id('invoice-2')));
  assert.equal(address,await factory.predict(order));
  const send=async tx=>(await tx).wait();
  await send(token.mint(address));
  await assert.rejects(factory.collect.staticCall(order,token.target));
  await assert.rejects(factory.connect(caller).permitAsset.staticCall(token.target,true));
  await send(factory.permitAsset(token.target,true));
  for(let i=1;i<=2;i++){
    if(i===2) await send(token.mint(address));
    await send(factory.connect(caller).collect(order,token.target));
    assert.equal(await token.balanceOf(recipient.address),BigInt(10*i));
    assert.equal(await token.balanceOf(address),0n);
  }
  await assert.rejects(factory.collect.staticCall(order,token.target));
  await send(factory.nominate(caller.address));
  await assert.rejects(factory.connect(recipient).accept.staticCall());
  await send(factory.connect(caller).accept());
  await assert.rejects(factory.permitAsset.staticCall(ZeroAddress,true));
  await send(factory.connect(caller).permitAsset(ZeroAddress,true));
  await send(owner.sendTransaction({to:address,value:5n}));
  const before=await rpc.send('eth_getBalance',[recipient.address,'latest']);
  await send(factory.collect(order,ZeroAddress));
  assert.equal(BigInt(await rpc.send('eth_getBalance',[recipient.address,'latest'])),BigInt(before)+5n);
  await chain.disconnect();
  console.log('OK: prediction, allowlist, fixed destination, repeat collection, two-step admin, native');
}
run().catch(e=>{console.error(e.message);process.exitCode=1});

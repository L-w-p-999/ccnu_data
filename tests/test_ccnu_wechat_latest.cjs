const {test}=require('node:test');
const assert=require('node:assert/strict');
const {discoverLatest}=require('../tools/ccnu_wechat/platform.cjs');
const biz='ABC=';
const account={fakeid:biz,nickname:'学校体育'};
const ok=data=>({base_resp:{ret:0},...data});
const article=(n,extra={})=>({title:`文章${n}`,link:`https://mp.weixin.qq.com/s?__biz=ABC%3D&mid=${n}&idx=1&sn=x`,create_time:1700000000+n,...extra});
function transport(pages,accounts=[account]) {
 const calls=[];
 return {calls,request:async(path,params)=>{
  calls.push({path,params});
  return path.includes('searchbiz')?ok({list:accounts,total:accounts.length}):pages.shift();
 }};
}
const options={account:'学校体育',biz_id:biz,limit:3};

test('collects paginated article entries with title date and identity, deduplicating overlaps',async()=>{
 const t=transport([ok({app_msg_cnt:4,app_msg_list:[article(4),article(3)]}),ok({app_msg_cnt:4,app_msg_list:[article(3),article(2)]})]);
 const r=await discoverLatest(options,t.request);
 assert.equal(r.status,'ok');assert.equal(r.latest_verified,true);
 assert.deepEqual(r.articles.map(a=>a.title),['文章4','文章3','文章2']);
 assert.equal(t.calls[2].params.begin,2);
 assert.equal(r.articles[0].biz_id,biz);
 assert.match(r.articles[0].published,/^2023-/);
});
test('frequency restriction stops immediately and keeps incomplete status',async()=>{
 const t=transport([{base_resp:{ret:200013,err_msg:'freq control'}}]);
 const r=await discoverLatest(options,t.request);
 assert.equal(r.status,'rate_limited');assert.equal(r.latest_verified,false);
 assert.equal(t.calls.length,2);assert.deepEqual(r.articles,[]);
});
test('partial pages survive a restriction without claiming latest coverage',async()=>{
 const t=transport([ok({app_msg_cnt:8,app_msg_list:[article(8),article(7)]}),{base_resp:{ret:200013}}]);
 const r=await discoverLatest(options,t.request);
 assert.equal(r.status,'rate_limited');assert.equal(r.articles.length,2);assert.equal(r.latest_verified,false);
});
test('same display name does not override supplied biz identity',async()=>{
 const t=transport([], [{fakeid:'OTHER',nickname:'学校体育'}]);
 const r=await discoverLatest(options,t.request);
 assert.equal(r.status,'account_not_found');assert.equal(t.calls.length,1);
});
test('ambiguous display names require a stable identity',async()=>{
 const t=transport([], [account,{...account,fakeid:'OTHER'}]);
 const r=await discoverLatest({...options,biz_id:''},t.request);
 assert.equal(r.status,'ambiguous_account');assert.equal(t.calls.length,1);
});
test('foreign links and unobserved response shapes fail closed',async()=>{
 for(const page of [ok({app_msg_list:[article(1,{link:'https://evil.example/a'})],app_msg_cnt:1}),ok({publish_page:'{}'}),ok({app_msg_list:[article(1,{create_time:undefined})],app_msg_cnt:1}),ok({app_msg_list:[article(1,{link:'https://mp.weixin.qq.com/s?__biz=OTHER&mid=1&idx=1'})],app_msg_cnt:1})]){
  const t=transport([page]);const r=await discoverLatest(options,t.request);
  assert.equal(r.status,'schema_changed');assert.equal(r.latest_verified,false);
 }
});
test('an unordered list or short listing cannot be called latest twenty',async()=>{
 const t=transport([ok({app_msg_list:[article(1),article(2)],app_msg_cnt:2})]);
 assert.equal((await discoverLatest(options,t.request)).status,'ordering_unverified');
 const short=transport([ok({app_msg_list:[article(2),article(1)],app_msg_cnt:2})]);
 const r=await discoverLatest(options,short.request);
 assert.equal(r.status,'insufficient_articles');assert.equal(r.latest_verified,false);
});
test('an empty or repeating page is bounded and cannot imply success',async()=>{
 const t=transport([ok({app_msg_list:[],app_msg_cnt:40})]);
 assert.equal((await discoverLatest(options,t.request)).status,'incomplete');
 const repeated=transport(Array.from({length:20},()=>ok({app_msg_list:[article(2)],app_msg_cnt:100})));
 const r=await discoverLatest(options,repeated.request);
 assert.equal(r.status,'incomplete');assert.ok(repeated.calls.length<=21);
});
test('invalid limits never request the platform',async()=>{
 for(const limit of [0,101,1.5])await assert.rejects(discoverLatest({...options,limit},async()=>{throw Error('must not request');}),/limit/);
});
test('each article in a group remains separate and tracking aliases deduplicate',async()=>{
 const first=article(5,{link:'https://mp.weixin.qq.com/s?__biz=ABC%3D&mid=5&idx=1&scene=1'});
 const second=article(5,{title:'第二篇',link:'https://mp.weixin.qq.com/s?__biz=ABC%3D&mid=5&idx=2&sn=x'});
 const alias={...first,link:first.link.replace('scene=1','scene=2')};
 const t=transport([ok({app_msg_cnt:4,app_msg_list:[second,first,alias,article(4)]})]);
 const r=await discoverLatest(options,t.request);
 assert.equal(r.status,'ok');assert.deepEqual(r.articles.map(a=>a.idx),[1,2,1]);
 assert.equal(r.articles.some(a=>a.url.includes('scene=')),false);
});
test('expired login fails without treating an empty payload as an empty account',async()=>{
 const r=await discoverLatest(options,async()=>({base_resp:{ret:200003}}));
 assert.equal(r.status,'needs_login');assert.equal(r.latest_verified,false);
});

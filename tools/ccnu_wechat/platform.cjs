// 微信后台正常登录会话。接口及参数来自 2026-11-30 实际加载的官方编辑器脚本。
// 搜索账号已在线验证；文章列表本次返回 200013，成功响应仍需后续在线验证。
const fs=require('node:fs/promises');
const path=require('node:path');
function failure(data) {
 const ret=data?.base_resp?.ret;
 if(ret===0)return null;
 return {status:ret===200013?'rate_limited':[200003,200004,40001].includes(ret)?'needs_login':'platform_error',code:ret??null,
  detail:ret===200013?'微信返回频率限制，停止请求；请稍后人工确认再恢复。':'平台会话失效或请求失败，请在专用窗口检查。'};
}
function parseArticle(item,biz) {
 const u=new URL(item.link);
 if(u.protocol!=='https:'||u.hostname!=='mp.weixin.qq.com'||u.username||u.password||u.port||!/^\/s(?:\/[A-Za-z0-9_-]+)?$/.test(u.pathname))throw Error('invalid article URL');
 const q=u.searchParams;
 if(q.has('__biz')&&q.get('__biz')!==biz)throw Error('foreign account');
 if(u.pathname==='/s'&&!['__biz','mid','idx'].every(k=>q.get(k)))throw Error('missing article identity');
 if(typeof item.title!=='string'||!item.title.trim()||!Number.isSafeInteger(item.create_time)||item.create_time<=0)throw Error('missing article fields');
 const identity=u.pathname==='/s'?[biz,q.get('mid'),q.get('idx')].join('|'):u.pathname;
 if(u.pathname==='/s'){for(const k of [...q.keys()])if(!['__biz','mid','idx','sn'].includes(k))q.delete(k);}else u.search='';
 u.hash='';
 return {title:item.title,url:u.href,biz_id:biz,identity,create_time:item.create_time,
  published:new Date(item.create_time*1000).toISOString(),idx:Number(q.get('idx')||1)};
}
async function discoverLatest(options,request) {
 const limit=options.limit??20;
 if(!Number.isInteger(limit)||limit<1||limit>100)throw Error('limit must be 1..100');
 if(!options.account?.trim())throw Error('account is required');
 const result={status:'incomplete',latest_verified:false,requested:limit,account:options.account,biz_id:options.biz_id||'',
  acquisition:'wechat_platform_session',checked_at:new Date().toISOString(),requests:0,articles:[]};
 const get=async(p,q)=>{result.requests++;return request(p,q);};
 const search=await get('/cgi-bin/searchbiz',{action:'search_biz',query:options.account,begin:0,count:5});
 const searchError=failure(search);if(searchError)return {...result,...searchError};
 if(!Array.isArray(search.list))return {...result,status:'schema_changed'};
 const matches=search.list.filter(a=>options.biz_id?a.fakeid===options.biz_id:a.nickname===options.account);
 if(matches.length!==1)return {...result,status:matches.length?'ambiguous_account':'account_not_found'};
 const account=matches[0];result.account=account.nickname;result.biz_id=account.fakeid;
 const seen=new Set();let begin=0,lastTime=Infinity;
 for(let page=0;page<20;page++){
  const data=await get('/cgi-bin/appmsg',{action:'list_ex',fakeid:account.fakeid,query:'',begin,count:5,type:9,need_author_name:1});
  const error=failure(data);if(error)return {...result,...error};
  if(!Array.isArray(data.app_msg_list)||!Number.isInteger(data.app_msg_cnt)||data.app_msg_cnt<0)return {...result,status:'schema_changed'};
  const items=data.app_msg_list;if(!items.length)return {...result,status:'incomplete'};
  const before=seen.size;
  for(const item of items){
   let article;try{article=parseArticle(item,account.fakeid);}catch{return {...result,status:'schema_changed'};}
   if(seen.has(article.identity))continue;
   if(article.create_time>lastTime)return {...result,status:'ordering_unverified'};
   lastTime=article.create_time;seen.add(article.identity);result.articles.push(article);
  }
  begin+=items.length;
  if(result.articles.length>=limit){
   // 同次群发按 idx 排序；不把条数不足或乱序列表当作成功。
   result.articles.sort((a,b)=>b.create_time-a.create_time||a.idx-b.idx);
   result.articles=result.articles.slice(0,limit);
   return {...result,status:'ok',latest_verified:true};
  }
  if(begin>=data.app_msg_cnt)return {...result,status:'insufficient_articles'};
  if(seen.size===before)return {...result,status:'incomplete'};
 }
 return result;
}
async function collect(options){
 const {chromium}=require('playwright');
 await fs.mkdir(options.profile,{recursive:true,mode:0o700});
 const context=await chromium.launchPersistentContext(path.resolve(options.profile),{channel:options.channel||'chrome',
  headless:Boolean(options.headless),serviceWorkers:'block',acceptDownloads:false,viewport:{width:1200,height:900}});
 try{
  const page=context.pages()[0]||await context.newPage();
  await page.goto('https://mp.weixin.qq.com/',{waitUntil:'domcontentloaded',timeout:45000});
  const deadline=Date.now()+(options.verify_wait_seconds||0)*1000;
  while(!await page.evaluate(()=>location.pathname==='/cgi-bin/home'&&!!new URL(location.href).searchParams.get('token'))){
   if(Date.now()>=deadline)return {status:'needs_login',latest_verified:false,articles:[],detail:'请在专用 Chrome 窗口扫码，选择自己的公众号后台账号。'};
   await page.waitForTimeout(500);
  }
  let last=0;
  return await discoverLatest(options,async(endpoint,params)=>{
   const delay=last+5000-Date.now();if(delay>0)await page.waitForTimeout(delay);last=Date.now();
   return page.evaluate(async({endpoint,params})=>{
    const u=new URL(endpoint,location.origin);
    for(const [k,v]of Object.entries(params))u.searchParams.set(k,String(v));
    u.searchParams.set('token',new URL(location.href).searchParams.get('token'));
    u.searchParams.set('lang','zh_CN');u.searchParams.set('f','json');u.searchParams.set('ajax','1');
    const r=await fetch(u,{credentials:'same-origin',signal:AbortSignal.timeout(20000)});
    if(r.status===429||r.status===403)return {base_resp:{ret:200013}};
    if(!r.ok)throw Error('平台 HTTP '+r.status);
    return r.json();
   },{endpoint,params});
  });
 }finally{await context.close();}
}
if(require.main===module)(async()=>{
 const options=JSON.parse(require('node:fs').readFileSync(0,'utf8'));
 process.stdout.write(JSON.stringify(await collect(options)));
})().catch(()=>{process.stderr.write('公众号列表读取失败；请检查专用浏览器会话或网络。\n');process.exitCode=1;});
module.exports={discoverLatest,parseArticle,collect};

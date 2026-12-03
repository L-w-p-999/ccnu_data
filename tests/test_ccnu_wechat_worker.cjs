const {test}=require('node:test');
const assert=require('node:assert/strict');
const {chromium}=require('../tools/ccnu_pilot/node_modules/playwright');
const worker=require('../tools/ccnu_wechat/browser_worker.cjs');

test('worker reuses one context, reads two pages and blocks image requests',async()=>{
 assert.equal(typeof worker.createWorker,'function');
 const browser=await chromium.launch({channel:'chrome',headless:true});
 try{
  const context=await browser.newContext();let images=0;
  await context.route('**/*',route=>{
   if(route.request().resourceType()==='image'){images++;return route.fulfill({contentType:'image/png',body:Buffer.from('not requested')});}
   const n=route.request().url().endsWith('/two')?'二':'一';
   return route.fulfill({contentType:'text/html; charset=utf-8',body:`<h1 id="activity-name">通知${n}</h1><div id="js_content">完整正文${n}<img src="https://mmbiz.qpic.cn/test.png"></div>`});
  });
  const run=await worker.createWorker({},context);
  const first=await run.fetch('https://mp.weixin.qq.com/s/one');
  const second=await run.fetch('https://mp.weixin.qq.com/s/two');
  assert.equal(first.status,'ok');assert.ok(first.html.includes('完整正文一'));
  assert.equal(second.status,'ok');assert.ok(second.html.includes('完整正文二'));
  assert.equal(context.pages().length,1);
  assert.equal(images,0);
  assert.deepEqual(second.images,[]);
  await run.close();
 }finally{await browser.close();}
});

test('worker detects restriction before treating response as article',async()=>{
 const browser=await chromium.launch({channel:'chrome',headless:true});
 try{
  const context=await browser.newContext();
  await context.route('**/*',route=>route.fulfill({status:429,contentType:'text/html',body:'rate limited'}));
  const run=await worker.createWorker({},context);
  const result=await run.fetch('https://mp.weixin.qq.com/s/limited');
  assert.equal(result.status,'restricted');assert.equal(result.http_status,429);
  await run.close();
 }finally{await browser.close();}
});

test('worker recognizes deleted and image-only pages and retains original HTML',async()=>{
 const browser=await chromium.launch({channel:'chrome',headless:true});
 try{
  const context=await browser.newContext();
  await context.route('**/*',route=>route.fulfill({contentType:'text/html; charset=utf-8',body:route.request().url().endsWith('/deleted')?
   '<html><body>该内容已被发布者删除</body></html>':
   '<h1 id="activity-name">图片通知</h1><div id="js_content"><img data-src="https://mmbiz.qpic.cn/a.png"></div>'}));
  const run=await worker.createWorker({},context);
  const deleted=await run.fetch('https://mp.weixin.qq.com/s/deleted');
  assert.equal(deleted.status,'deleted');assert.ok(deleted.html.includes('该内容已被发布者删除'));
  const media=await run.fetch('https://mp.weixin.qq.com/s/images');
  assert.equal(media.status,'media_only');assert.ok(media.html.includes('data-src='));
  await run.close();
 }finally{await browser.close();}
});

test('article quoting a removal notice is still readable content',async()=>{
 const browser=await chromium.launch({channel:'chrome',headless:true});
 try{
  const context=await browser.newContext();
  await context.route('**/*',route=>route.fulfill({contentType:'text/html; charset=utf-8',body:'<h1 id="activity-name">操作说明</h1><div id="js_content">看到“该内容已被发布者删除”提示时，请联系发布单位确认。</div>'}));
  const run=await worker.createWorker({},context);
  const result=await run.fetch('https://mp.weixin.qq.com/s/guide');
  assert.equal(result.status,'ok');
  await run.close();
 }finally{await browser.close();}
});

test('manual verification may load its own image while article images stay blocked',async()=>{
 const browser=await chromium.launch({channel:'chrome',headless:true});
 try{
  const context=await browser.newContext();let verificationImages=0,articleImages=0;
  await context.route('**/*',route=>{
   const u=new URL(route.request().url());
   if(route.request().resourceType()==='image'){
    if(u.pathname==='/mp/verify-image')verificationImages++;
    else articleImages++;
    return route.fulfill({contentType:'image/png',body:Buffer.from('test-image')});
   }
   return route.fulfill({contentType:'text/html; charset=utf-8',body:'<title>安全验证</title><p>请完成验证</p><img src="/mp/verify-image"><img src="https://mmbiz.qpic.cn/article-image">'});
  });
  const run=await worker.createWorker({verify_wait_seconds:1},context);
  const result=await run.fetch('https://mp.weixin.qq.com/s/verify-flow');
  assert.equal(result.status,'needs_verification');
  assert.equal(verificationImages,1);
  assert.equal(articleImages,0);
  await run.close();
 }finally{await browser.close();}
});

test('manual verification loads Tencent captcha bootstrap only on the verification page',async()=>{
 const browser=await chromium.launch({channel:'chrome',headless:true});
 try{
  const context=await browser.newContext();let captchaLoads=0;
  await context.route('**/*',route=>{
   const u=new URL(route.request().url());
   if(u.hostname==='captcha.gtimg.com'){
    captchaLoads++;
    return route.fulfill({contentType:'application/javascript',body:'window.captchaBootstrapLoaded=true;'});
   }
   if(u.pathname==='/mp/wappoc_appmsgcaptcha')return route.fulfill({contentType:'text/html; charset=utf-8',body:'<title>安全验证</title><p>请完成验证</p><script src="https://captcha.gtimg.com/TCaptcha.js"></script>'});
   if(u.pathname==='/s/challenge')return route.fulfill({contentType:'text/html',body:'<script>location.replace("/mp/wappoc_appmsgcaptcha")</script>'});
   return route.fulfill({contentType:'text/html; charset=utf-8',body:'<h1 id="activity-name">普通文章</h1><div id="js_content">正文</div><script src="https://captcha.gtimg.com/TCaptcha.js"></script>'});
  });
  const run=await worker.createWorker({verify_wait_seconds:1},context);
  const challenge=await run.fetch('https://mp.weixin.qq.com/s/challenge');
  assert.equal(challenge.status,'needs_verification');
  assert.equal(await context.pages()[0].evaluate(()=>window.captchaBootstrapLoaded),true);
  assert.equal(captchaLoads,1);
  const article=await run.fetch('https://mp.weixin.qq.com/s/article');
  assert.equal(article.status,'ok');
  assert.equal(captchaLoads,1);
  await run.close();
 }finally{await browser.close();}
});

test('Tencent verification can load its frame scripts and challenge images without opening ordinary article resources',async()=>{
 const browser=await chromium.launch({channel:'chrome',headless:true});
 try{
  const context=await browser.newContext();const loaded=[];
  await context.route('**/*',route=>{
   const u=new URL(route.request().url());
   if(u.hostname==='captcha.gtimg.com')return route.fulfill({contentType:'application/javascript',body:'window.componentReady=true;'});
   if(u.hostname==='t.captcha.qq.com'){
    loaded.push(u.pathname);
    if(u.pathname==='/frame')return route.fulfill({contentType:'text/html',body:'<img src="https://t.captcha.qq.com/challenge.png">'});
    return route.fulfill({contentType:'image/png',body:Buffer.from('challenge')});
   }
   if(u.pathname==='/s/challenge')return route.fulfill({contentType:'text/html',body:'<script>location.replace("/mp/wappoc_appmsgcaptcha")</script>'});
   if(u.pathname==='/mp/wappoc_appmsgcaptcha')return route.fulfill({contentType:'text/html; charset=utf-8',body:'<title>安全验证</title><script src="https://captcha.gtimg.com/static/tcaptcha-frame.27858ccb.js"></script><iframe src="https://t.captcha.qq.com/frame"></iframe>'});
   return route.fulfill({contentType:'text/html; charset=utf-8',body:'<h1 id="activity-name">通知</h1><div id="js_content">正文</div><img src="https://t.captcha.qq.com/ordinary.png">'});
  });
  const run=await worker.createWorker({verify_wait_seconds:1},context);
  try{
   assert.equal((await run.fetch('https://mp.weixin.qq.com/s/challenge')).status,'needs_verification');
   assert.equal(await context.pages()[0].evaluate(()=>window.componentReady),true);
   assert.deepEqual(loaded.sort(),['/challenge.png','/frame']);
   assert.equal((await run.fetch('https://mp.weixin.qq.com/s/article')).status,'ok');
   assert.ok(!loaded.includes('/ordinary.png'));
  }finally{await run.close();}
 }finally{await browser.close();}
});

test('repeated verification redirects pause a single article before the manual wait expires',{timeout:10000},async()=>{
 const browser=await chromium.launch({channel:'chrome',headless:true});
 try{
  const context=await browser.newContext();let challenges=0;
  await context.route('**/*',route=>{
   const challenge=new URL(route.request().url()).pathname==='/mp/wappoc_appmsgcaptcha';
   if(challenge)challenges++;
   const target=challenge?'/s/loop':'/mp/wappoc_appmsgcaptcha';
   return route.fulfill({contentType:'text/html; charset=utf-8',body:`<title>${challenge?'安全验证':'跳转'}</title><script>setTimeout(()=>location.replace('${target}'),100)</script>`});
  });
  const run=await worker.createWorker({verify_wait_seconds:60},context);
  try{
   const start=Date.now();
   const result=await run.fetch('https://mp.weixin.qq.com/s/loop');
   assert.equal(result.status,'needs_verification');
   assert.match(result.detail,/循环/);
   assert.ok(Date.now()-start<5000);
   assert.ok(challenges>=3 && challenges<=6,`challenge visits: ${challenges}`);
  }finally{await run.close();}
 }finally{await browser.close();}
});

test('captcha attempts exhausted in a Tencent frame immediately pauses as rate limited',{timeout:10000},async()=>{
 const browser=await chromium.launch({channel:'chrome',headless:true});
 try{
  const context=await browser.newContext();
  await context.route('**/*',route=>{
   const u=new URL(route.request().url());
   if(u.hostname==='captcha.gtimg.com')return route.fulfill({contentType:'text/html; charset=utf-8',body:'<p>尝试太多了</p><p>2s后自动为您刷新验证码</p>'});
   if(u.pathname==='/mp/wappoc_appmsgcaptcha')return route.fulfill({contentType:'text/html; charset=utf-8',body:'<title>环境异常</title><iframe src="https://captcha.gtimg.com/static/template/drag.html"></iframe>'});
   return route.fulfill({contentType:'text/html',body:'<script>location.replace("/mp/wappoc_appmsgcaptcha")</script>'});
  });
  const run=await worker.createWorker({verify_wait_seconds:1},context);
  try{
   const result=await run.fetch('https://mp.weixin.qq.com/s/rate');
   assert.equal(result.status,'rate_limited');
   assert.match(result.detail,/频繁|太多/);
  }finally{await run.close();}
 }finally{await browser.close();}
});

test('explicit manual verification keeps waiting despite a repeated challenge',{timeout:10000},async()=>{
 const browser=await chromium.launch({channel:'chrome',headless:true});
 try{
  const context=await browser.newContext();
  await context.route('**/*',route=>{
   const challenge=new URL(route.request().url()).pathname==='/mp/wappoc_appmsgcaptcha';
   return route.fulfill({contentType:'text/html; charset=utf-8',body:challenge?
    '<title>安全验证</title><p>尝试太多了</p>':
    '<script>location.replace("/mp/wappoc_appmsgcaptcha")</script>'});
  });
  const run=await worker.createWorker({verify_wait_seconds:1,keep_verification_open:true},context);
  try{
   const start=Date.now();const result=await run.fetch('https://mp.weixin.qq.com/s/manual');
   assert.equal(result.status,'needs_verification');
   assert.ok(Date.now()-start>=1000);
  }finally{await run.close();}
 }finally{await browser.close();}
});

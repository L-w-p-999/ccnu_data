const {test} = require('node:test');
const assert = require('node:assert/strict');
const {chromium} = require('../tools/ccnu_pilot/node_modules/playwright');
const {readArticle,validArticle} = require('../tools/ccnu_wechat/browser.cjs');

test('article content can be captured while a deferred resource never finishes', async()=>{
  assert.equal(typeof readArticle,'function','browser navigation/content reader missing');
  const browser=await chromium.launch({channel:'chrome',headless:true});
  try {
    const context=await browser.newContext();
    await context.route('**/*',route=>{
      if(route.request().url().endsWith('/slow.js'))return new Promise(()=>{});
      return route.fulfill({contentType:'text/html; charset=utf-8',body:'<h1 id="activity-name">公开通知</h1><div id="js_content">完整可读正文</div><script defer src="/slow.js"></script>'});
    });
    const page=await context.newPage();
    const result=await readArticle(page,{url:'https://mp.weixin.qq.com/s/test',verify_wait_seconds:0});
    assert.equal(result.status,'ok');
    assert.ok(result.html.includes('完整可读正文'));
    await context.close();
  } finally {await browser.close();}
});

test('article URL validation rejects other domains and credentials',()=>{
 assert.equal(validArticle('https://evil.example/s/one'),false);
 assert.equal(validArticle('https://user@mp.weixin.qq.com/s/one'),false);
 assert.equal(validArticle('https://mp.weixin.qq.com/s/one'),true);
});

test('server HTML remains readable when a synchronous script blocks DOM parsing',async()=>{
 const browser=await chromium.launch({channel:'chrome',headless:true});
 try{
  const context=await browser.newContext();
  await context.route('**/*',route=>route.request().url().endsWith('/blocking.js')?
    new Promise(()=>{}):route.fulfill({contentType:'text/html; charset=utf-8',body:'<html><head><script src="/blocking.js"></script></head><body><h1 id="activity-name">学校通知</h1><div id="js_content"><p>服务器已经返回完整正文。</p></div></body></html>'}));
  const page=await context.newPage();
  const result=await Promise.race([readArticle(page,{url:'https://mp.weixin.qq.com/s/test'}),new Promise(resolve=>setTimeout(()=>resolve({status:'test_timeout'}),3000))]);
  assert.equal(result.status,'ok');assert.equal(result.html_source,'response');
  assert.ok(result.html.includes('服务器已经返回完整正文'));
  await context.close();
 }finally{await browser.close();}
});

test('reader survives execution context replacement during navigation',async()=>{
 const browser=await chromium.launch({channel:'chrome',headless:true});
 try{
  const context=await browser.newContext();
  await context.route('**/*',route=>route.fulfill({contentType:'text/html; charset=utf-8',body:'<h1 id="activity-name">通知</h1><div id="js_content">正常正文</div>'}));
  const page=await context.newPage();const evaluate=page.evaluate.bind(page);let first=true;
  page.evaluate=async(...args)=>{if(first){first=false;throw new Error('Execution context was destroyed, most likely because of a navigation');}return evaluate(...args);};
  const result=await readArticle(page,{url:'https://mp.weixin.qq.com/s/nav',verify_wait_seconds:0});
  assert.equal(result.status,'ok');assert.ok(result.html.includes('正常正文'));
  await context.close();
 }finally{await browser.close();}
});

test('article timeout skips a page that never produces text',async()=>{
 const browser=await chromium.launch({channel:'chrome',headless:true});
 try{
  const context=await browser.newContext();
  await context.route('**/*',route=>route.fulfill({contentType:'text/html; charset=utf-8',
    body:'<html><body><div id="js_content"></div></body></html>'}));
  const page=await context.newPage();
  const started=Date.now();
  const result=await readArticle(page,{url:'https://mp.weixin.qq.com/s/video',verify_wait_seconds:0,
    article_timeout_seconds:1});
  assert.equal(result.status,'timeout');
  assert.ok(Date.now()-started<5000,'timeout should fire quickly');
  await context.close();
 }finally{await browser.close();}
});

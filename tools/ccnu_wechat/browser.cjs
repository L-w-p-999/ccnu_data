// 专用在线阅读会话：普通 Chrome，无隐身伪装，不读取用户现有浏览器配置。
const {chromium} = require('playwright');
const fs = require('node:fs/promises');
const {readFileSync} = require('node:fs');
const path = require('node:path');
const allowed = new Set(['mp.weixin.qq.com','res.wx.qq.com','res2.wx.qq.com','mmbiz.qpic.cn','mmbiz.qlogo.cn','wx.qlogo.cn']);
const imageHosts = new Set(['mmbiz.qpic.cn','mmbiz.qlogo.cn']);
function validArticle(value) {
  try { const u = new URL(value); return u.protocol==='https:' && u.hostname==='mp.weixin.qq.com' && !u.username && !u.password && (!u.port || u.port==='443') && /^\/s(?:\/[A-Za-z0-9_-]+)?$/.test(u.pathname); } catch { return false; }
}

// 模拟真人阅读：分段滚动、偶发回滚、鼠标移动、随机停留。仅用于正常文章页。
async function humanRead(page, options={}){
  if (options.human_read === false) return;
  const rnd=(a,b)=>a+Math.random()*(b-a);
  try{
    const vp=page.viewportSize()||{width:1200,height:900};
    const steps=2+Math.floor(Math.random()*5); // 2-6 段
    for(let i=0;i<steps;i++){
      const dy=Math.round(rnd(220,900));
      await page.mouse.move(Math.round(rnd(80,vp.width-80)), Math.round(rnd(80,vp.height-80)), {steps:6+Math.floor(Math.random()*14)});
      await page.mouse.wheel(0, dy);
      await page.waitForTimeout(Math.round(rnd(350,1800)));
      if(Math.random()<0.12) await page.mouse.wheel(0,-Math.round(rnd(120,380)));
      if(Math.random()<0.08) await page.waitForTimeout(Math.round(rnd(2000,6000)));
    }
    if(Math.random()<0.25){
      await page.mouse.move(Math.round(rnd(100,vp.width-100)), Math.round(rnd(100,vp.height-100)), {steps:10+Math.floor(Math.random()*20)});
      await page.waitForTimeout(Math.round(rnd(300,900)));
    }
    await page.waitForTimeout(Math.round(rnd(400,1600)));
  }catch{}
}

async function readArticle(page,options) {
    let verificationVisits=0;
    let loopUrl='';
    const startedAt=Date.now();
    const articleTimeoutMs=Math.max(0,Number(options.article_timeout_seconds)||0)*1000;
    const onNavigation=frame=>{
      if(frame!==page.mainFrame())return;
      try{
        const u=new URL(frame.url());
        if(u.hostname==='mp.weixin.qq.com' && u.pathname==='/mp/wappoc_appmsgcaptcha'){
          verificationVisits++;
          if(verificationVisits>=3)loopUrl=frame.url();
        }
      }catch{}
    };
    page.on('framenavigated',onNavigation);
    try{
    const response=await page.goto(options.url,{waitUntil:'commit',
      timeout:articleTimeoutMs?Math.min(45000,articleTimeoutMs):45000});
    if([401,403,429].includes(response?.status()))return {status:'restricted',url:page.url(),http_status:response.status(),detail:`HTTP ${response.status()}`};
    // 同步外部脚本可能阻塞DOM解析，实际导航响应却已包含完整公开正文。
    let responseHtml='';
    const rawTask=(async()=>{
      if(response?.status()!==200)return;
      const declared=Number(response.headers()['content-length']||0);
      if(declared>32*1024*1024)return;
      const raw=await response.body();
      if(raw.length<=32*1024*1024)responseHtml=raw.toString('utf8');
    })().catch(()=>{});
    await Promise.race([rawTask,new Promise(resolve=>setTimeout(resolve,300))]);
    // 验证页只给 5-8 秒随机等待，避免固定 12 秒形成节奏特征。
    const verifyWaitMs=(options.verify_wait_seconds||0)>0?(5000+Math.random()*3000):0;
    const deadline=Date.now()+verifyWaitMs;
    while(true) {
      if(loopUrl && !options.keep_verification_open)return {status:'needs_verification',url:loopUrl,http_status:response?.status(),
        detail:'同一文章与微信验证页循环跳转，已停止本次抓取；请排查验证资源或稍后人工重试'};
      let state;
      try{state=await page.evaluate(()=>({
        url:location.href,title:document.title,
        body:document.querySelector('#js_content')?.innerText||'',
        heading:document.querySelector('#activity-name')?.textContent?.trim()||'',
        visible:document.body?.innerText?.slice(0,5000)||'',
      }));}catch(error){
        if(/Execution context was destroyed|Cannot find context with specified id/.test(String(error.message)) && Date.now()<deadline+45000){await page.waitForTimeout(150);continue;}
        throw error;
      }
      const challenge=/wappoc_appmsgcaptcha|\/verify|\/login/.test(state.url) ||
        (!state.body && /环境异常|完成验证|安全验证|人机验证|请输入验证码/.test(state.visible+' '+state.title));
      if(challenge){
        const notices=[state.visible];
        for(const frame of page.frames()){
          if(frame===page.mainFrame())continue;
          try{
            const u=new URL(frame.url());
            if(u.protocol==='https:' && ['captcha.gtimg.com','t.captcha.qq.com'].includes(u.hostname))
              notices.push(await frame.evaluate(()=>document.body?.innerText?.slice(0,5000)||''));
          }catch{} // 验证子框架可能在自动刷新，下一轮再观察。
        }
        if(!options.keep_verification_open && /尝试太多了|操作过于频繁|操作频繁|验证过于频繁|请求过于频繁/.test(notices.join('\n')))
          return {status:'rate_limited',url:state.url,http_status:response?.status(),
            detail:'微信验证提示尝试太多或操作频繁，已停止抓取；请停止重复验证，等待平台限制解除后再人工重试'};
      }
      if(options.allow_media && !state.heading && !state.body && !challenge && /该内容已被发布者删除|此内容因违规无法查看|此内容暂时无法查看|此内容已被发布者删除/.test(state.visible))return {status:'deleted',url:page.url(),http_status:response?.status(),html:await page.content(),detail:'文章存在明确删除提示'};
      if(state.heading && state.body && !challenge){await humanRead(page,options);return {status:'ok',url:page.url(),http_status:response?.status(),html:await page.content()};}
      if(!challenge && responseHtml && validArticle(state.url)){
        const parsed=await page.evaluate(html=>{
          const doc=new DOMParser().parseFromString(html,'text/html');
          return {heading:doc.querySelector('#activity-name')?.textContent?.trim(),body:doc.querySelector('#js_content')?.textContent?.trim(),media:Boolean(doc.querySelector('#js_content img, #js_content video, #js_content audio, #js_content iframe, #js_content mp-common-videosnap, #js_content mpvoice'))};
        },responseHtml);
        if(parsed.heading && parsed.body){await humanRead(page,options);return {status:'ok',url:page.url(),http_status:response.status(),html:responseHtml,html_source:'response'};}
        if(options.allow_media && parsed.heading && parsed.media)return {status:'media_only',url:page.url(),http_status:response.status(),html:responseHtml,html_source:'response',detail:'文章只有图片或媒体，尚无可读正文'};
      }
      // 单篇硬上限：非验证页超过 article_timeout_seconds 仍无正文，直接返回并切下一篇。
      // 验证页仍按 verify_wait_seconds 给人工处理时间，不受此上限影响。
      if(articleTimeoutMs && !challenge && Date.now()-startedAt>=articleTimeoutMs)
        return {status:'timeout',url:state.url,http_status:response?.status(),
          detail:`单篇超过${articleTimeoutMs/1000}秒未取得正文，已跳过`};
      if(challenge && Date.now()>=deadline) return {status:'needs_verification',url:state.url,http_status:response?.status(),detail:'请在专用 Chrome 窗口完成微信验证，再重试；程序不自动解验证码'};
      if(!challenge && Date.now()>=deadline+45000) return {status:'unavailable',url:state.url,http_status:response?.status(),detail:state.visible.slice(0,400)||'未取得正文'};
      await page.waitForTimeout(500);
    }
    }finally{page.off('framenavigated',onNavigation);}
}

async function collect(options) {
  if (!validArticle(options.url)) throw new Error('只接受微信公开文章链接');
  const profile = path.resolve(options.profile);
  await fs.mkdir(profile,{recursive:true, mode:0o700});
  const context = await chromium.launchPersistentContext(profile, {
    channel: options.channel || 'chrome', headless: Boolean(options.headless),
    serviceWorkers:'block', acceptDownloads:false, timeout:30000,
    viewport:{width:1200,height:900},
  });
  const images = new Map(); let total = 0;
  await context.route('**/*', route => {
    const u = new URL(route.request().url());
    if (u.protocol==='https:' && allowed.has(u.hostname) && !u.username && !u.password &&
        !['media','font'].includes(route.request().resourceType())) return route.continue();
    return route.abort();
  });
  const page = context.pages()[0] || await context.newPage();
  const inflight = new Set();
  page.on('response', response => {
    const task = (async()=>{
      const u = new URL(response.url());
      const mime=(response.headers()['content-type']||'').split(';')[0];
      if (!imageHosts.has(u.hostname) || !mime.startsWith('image/') || response.status()!==200 || total>=200*1024*1024) return;
      const size=Number(response.headers()['content-length']||0);
      if (size>20*1024*1024) return;
      const body=await response.body();
      if(body.length>20*1024*1024 || total+body.length>200*1024*1024)return;
      total+=body.length;
      images.set(response.url(),{url:response.url(),mime,data:body.toString('base64')});
    })().catch(()=>{});
    inflight.add(task);task.finally(()=>inflight.delete(task));
  });
  try {
    const article=await readArticle(page,options);
    if(article.status!=='ok')return article;
    if(article.html_source==='response')return {...article,images:[]};
    // 正常滚动触发正文图片懒加载，不点击推荐、登录或验证码。
    for(let i=0;i<30;i++) {
      const dy=Math.round(380+Math.random()*520);
      const end=await page.evaluate(d=>{window.scrollBy(0,d);return window.scrollY+innerHeight>=document.documentElement.scrollHeight;},dy);
      await page.waitForTimeout(Math.round(150+Math.random()*550));
      if(end)break;
    }
    await page.waitForTimeout(Math.round(400+Math.random()*900));
    await Promise.allSettled([...inflight]);
    const html=await page.content();
    if(Buffer.byteLength(html)>32*1024*1024)throw new Error('渲染 HTML 超出 32 MiB');
    return {status:'ok',url:page.url(),http_status:article.http_status,html,images:[...images.values()]};
  } finally {await context.close();}
}
async function main(){
  const options=JSON.parse(readFileSync(0,'utf8'));
  process.stdout.write(JSON.stringify(await collect(options)));
}
if(require.main===module)main().catch(e=>{process.stderr.write(e.message+'\n');process.exitCode=1;});
module.exports={collect,validArticle,readArticle};

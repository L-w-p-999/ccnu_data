// JSONL常驻工作进程：一次初始化一个专用context，逐篇只读取HTML正文。
const {chromium}=require('playwright');
const fs=require('node:fs/promises');
const path=require('node:path');
const readline=require('node:readline');
const {readArticle,validArticle}=require('./browser.cjs');
const allowed=new Set(['mp.weixin.qq.com','res.wx.qq.com','res2.wx.qq.com','mmbiz.qpic.cn','mmbiz.qlogo.cn','wx.qlogo.cn']);
const verificationHosts=new Set(['captcha.gtimg.com','t.captcha.qq.com']);

async function createWorker(options,providedContext){
 let context=providedContext;
 if(!context){
  const profile=path.resolve(options.profile);
  await fs.mkdir(profile,{recursive:true,mode:0o700});
  const launchOptions={
   channel:options.channel||'chrome',headless:Boolean(options.headless),serviceWorkers:'block',
   acceptDownloads:false,timeout:30000,viewport:options.viewport&&Array.isArray(options.viewport)&&options.viewport.length===2
    ?{width:options.viewport[0],height:options.viewport[1]}:{width:1200,height:900},
  };
  if(options.fingerprint&&typeof options.fingerprint==='object'){
   // 每次新建浏览器使用调度器分配的指纹：视口/像素比/配色/语言/时区。
   const f=options.fingerprint;
   if(Array.isArray(f.viewport)&&f.viewport.length===2&&f.viewport.every(v=>Number.isInteger(v)))
    launchOptions.viewport={width:f.viewport[0],height:f.viewport[1]};
   if(typeof f.device_scale_factor==='number')launchOptions.deviceScaleFactor=f.device_scale_factor;
   if(typeof f.locale==='string')launchOptions.locale=f.locale;
   if(typeof f.timezone==='string')launchOptions.timezoneId=f.timezone;
   if(typeof f.color_scheme==='string')launchOptions.colorScheme=f.color_scheme;
  }
  const fp=options.fingerprint&&typeof options.fingerprint==='object'?options.fingerprint:null;
  const ua=(fp&&typeof fp.user_agent==='string'&&fp.user_agent)||(typeof options.user_agent==='string'?options.user_agent:'');
  if(ua)launchOptions.userAgent=ua;
  const headers={...(launchOptions.extraHTTPHeaders||{})};
  const al=(fp&&typeof fp.accept_language==='string'&&fp.accept_language)||options.accept_language;
  if(typeof al==='string'&&al)headers['Accept-Language']=al;
  if(fp&&fp.dnt)headers['DNT']='1';
  if(fp&&fp.ua_version){
   const v=String(fp.ua_version);
   headers['sec-ch-ua']=`"Chromium";v="${v}", "Google Chrome";v="${v}", "Not-A.Brand";v="99"`;
   headers['sec-ch-ua-mobile']='?0';
   const plat=fp.platform==='MacIntel'?'macOS':(fp.platform==='Win32'?'Windows':String(fp.platform||''));
   headers['sec-ch-ua-platform']=`"${plat}"`;
  }
  if(Object.keys(headers).length)launchOptions.extraHTTPHeaders=headers;
  if(options.proxy&&typeof options.proxy==='object'&&typeof options.proxy.server==='string'&&options.proxy.server){
   // Playwright 默认不跟随系统代理，需要显式传入出口。
   launchOptions.proxy={server:options.proxy.server};
   if(options.proxy.username)launchOptions.proxy.username=String(options.proxy.username);
   if(options.proxy.password)launchOptions.proxy.password=String(options.proxy.password);
  }
  if(options.blink_automation_off===true){
   // 仅对照试验：去除 navigator.webdriver 自动化标记；其余指纹（新profile会话/视口差异）由调度器保证。
   launchOptions.args=['--disable-blink-features=AutomationControlled'];
  }
  context=await chromium.launchPersistentContext(profile,launchOptions);
  if(fp&&(fp.hardware_concurrency||fp.device_memory||fp.screen_width||fp.color_depth||fp.webgl_vendor)){
   await context.addInitScript((f)=>{
    const def=(obj,key,value)=>{try{Object.defineProperty(obj,key,{get:()=>value,configurable:true});}catch(e){}};
    if(f.platform)def(navigator,'platform',String(f.platform));
    if(f.hardware_concurrency)def(navigator,'hardwareConcurrency',Number(f.hardware_concurrency));
    if(f.device_memory)def(navigator,'deviceMemory',Number(f.device_memory));
    if(f.screen_width)def(screen,'width',Number(f.screen_width));
    if(f.screen_height)def(screen,'height',Number(f.screen_height));
    if(f.screen_width)def(screen,'availWidth',Number(f.screen_width));
    if(f.screen_height)def(screen,'availHeight',Number(f.screen_height)-40);
    if(f.color_depth)def(screen,'colorDepth',Number(f.color_depth));
    if(f.color_depth)def(screen,'pixelDepth',Number(f.color_depth));
    if(f.webgl_vendor||f.webgl_renderer){
     const patch=(proto)=>{
      if(!proto||!proto.getParameter)return;
      const orig=proto.getParameter;
      proto.getParameter=function(p){
       if(p===37445&&f.webgl_vendor)return String(f.webgl_vendor);
       if(p===37446&&f.webgl_renderer)return String(f.webgl_renderer);
       return orig.call(this,p);
      };
     };
     patch(window.WebGLRenderingContext&&WebGLRenderingContext.prototype);
     patch(window.WebGL2RenderingContext&&WebGL2RenderingContext.prototype);
    }
   }, fp);
  }
 }
 await context.route('**/*',route=>{
  const request=route.request();let u;
  try{u=new URL(request.url());}catch{return route.abort();}
  // 实测验证码需要引导、子框架与图片；仅官方验证页及其子框架放行这两个精确域。
  let verificationResource=false;
  if(options.verify_wait_seconds>0 && u.protocol==='https:' && verificationHosts.has(u.hostname) &&
    !u.username && !u.password && (!u.port || u.port==='443') && !['media','font'].includes(request.resourceType())){
   try{let rootFrame=request.frame();
    while(rootFrame.parentFrame())rootFrame=rootFrame.parentFrame();
    const frameUrl=new URL(rootFrame.url());
    verificationResource=frameUrl.protocol==='https:' && frameUrl.hostname==='mp.weixin.qq.com' && frameUrl.pathname==='/mp/wappoc_appmsgcaptcha';
   }catch{}
  }
  if(verificationResource)return route.fallback();
  let verificationImage=false;
  if(request.resourceType()==='image' && options.verify_wait_seconds>0 && u.hostname==='mp.weixin.qq.com'){
   verificationImage=/wappoc_appmsgcaptcha|\/verify/.test(u.pathname);
   try{verificationImage=verificationImage || /wappoc_appmsgcaptcha|\/verify/.test(request.frame().url()+' '+(request.headers()['referer']||''));}catch{}
  }
  if(u.protocol==='https:' && allowed.has(u.hostname) && !u.username && !u.password &&
    (!['image','media','font'].includes(request.resourceType()) || verificationImage))return route.fallback();
  return route.abort();
 });
 const page=context.pages()[0]||await context.newPage();
 page.setDefaultTimeout(15000);
 return {
  async fetch(url){
   if(!validArticle(url))throw new Error('只接受微信公开文章链接');
   try{
    const result=await readArticle(page,{url,verify_wait_seconds:options.verify_wait_seconds||0,allow_media:true,
     keep_verification_open:options.keep_verification_open===true,
     article_timeout_seconds:options.article_timeout_seconds||0});
    if(result.html && Buffer.byteLength(result.html)>32*1024*1024)throw new Error('文章HTML超过32MiB');
    return {...result,images:[]};
   }catch(error){
    return {status:error.name==='TimeoutError'?'timeout':'browser_error',url,
     detail:error.name==='TimeoutError'?'浏览器读取文章超时':('浏览器读取文章失败：'+error.name+': '+String(error.message).slice(0,500))};
   }
  },
  async close(){await context.close();},
 };
}

async function main(){
 let worker=null;
 const input=readline.createInterface({input:process.stdin,crlfDelay:Infinity});
 try{
  for await(const line of input){
   if(Buffer.byteLength(line)>16384)throw new Error('工作进程请求过大');
   const message=JSON.parse(line);
   if(message.action==='close')break;
   if(message.action==='init' && !worker){worker=await createWorker(message);process.stdout.write(JSON.stringify({status:'ready'})+'\n');continue;}
   if(message.action!=='fetch'||!worker)throw new Error('工作进程协议错误');
   process.stdout.write(JSON.stringify(await worker.fetch(message.url))+'\n');
  }
 }finally{if(worker)await worker.close();}
}
if(require.main===module)main().catch(()=>{process.stderr.write('Chrome工作进程失败\n');process.exitCode=1;});
module.exports={createWorker};

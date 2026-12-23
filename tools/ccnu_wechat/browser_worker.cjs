// JSONL常驻工作进程：一次初始化一个专用context，逐篇只读取HTML正文。
const {chromium}=require('playwright');
const fs=require('node:fs/promises');
const path=require('node:path');
const readline=require('node:readline');
const {readArticle,validArticle}=require('./browser.cjs');
const allowed=new Set(['mp.weixin.qq.com','res.wx.qq.com','res2.wx.qq.com','mmbiz.qpic.cn','mmbiz.qlogo.cn','wx.qlogo.cn']);
const verificationHosts=new Set(['captcha.gtimg.com','t.captcha.qq.com']);

async function resetProfileState(profile){
 // 上次进程被 SIGKILL 时 Chrome 会把该 profile 记为异常退出，下次启动就弹「恢复页面」并重开旧标签；
 // 启动前把退出标记改成正常并清掉会话文件，既去掉提示也不再恢复旧的验证页。
 const prefs=path.join(profile,'Default','Preferences');
 try{
  const data=JSON.parse(await fs.readFile(prefs,'utf8'));
  data.profile={...(data.profile||{}),exit_type:'Normal',exited_cleanly:true};
  await fs.writeFile(prefs,JSON.stringify(data));
 }catch(e){}
 for(const name of ['Current Session','Current Tabs','Last Session','Last Tabs']){
  await fs.rm(path.join(profile,'Default',name),{force:true}).catch(()=>{});
 }
 await fs.rm(path.join(profile,'Default','Sessions'),{recursive:true,force:true}).catch(()=>{});
}

async function createWorker(options,providedContext){
 let context=providedContext;
 if(!context){
  const profile=path.resolve(options.profile);
  await fs.mkdir(profile,{recursive:true,mode:0o700});
  await resetProfileState(profile);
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
  // 关闭崩溃恢复气泡：进程被强杀后 Chrome 会在下次启动弹「恢复页面」并重开旧标签。
  // 关闭崩溃恢复气泡；同时禁止 WebRTC 绕过代理直连（否则页面能通过 STUN 拿到本机真实公网 IP）。
  launchOptions.args=['--disable-session-crashed-bubble','--hide-crash-restore-bubble',
                       '--force-webrtc-ip-handling-policy=disable_non_proxied_udp'];
  if(options.blink_automation_off===true){
   // 仅对照试验：去除 navigator.webdriver 自动化标记；其余指纹（新profile会话/视口差异）由调度器保证。
   launchOptions.args.push('--disable-blink-features=AutomationControlled');
  }
  context=await chromium.launchPersistentContext(profile,launchOptions);
  // 设备指纹噪声：canvas / audio / WebGL 都由真实硬件算出，同机多开时完全一致，
  // 容易被关联成同一台设备。这里按会话种子加"确定性"噪声——同一画布/音频多次读取
  // 结果一致（不一致本身就是机器人特征），不同会话之间不同；WebGL 厂商串也按会话随机。
  const noiseSeed = Math.floor(Math.random() * 0x7fffffff);
  await context.addInitScript((seed) => {
   const hash32 = (data) => {
    let h = 2166136261 >>> 0;
    for (let i = 0; i < data.length; i += 997) { h ^= data[i]; h = Math.imul(h, 16777619) >>> 0; }
    return h >>> 0;
   };
   const noisify = (img) => {
    try {
     let h = (hash32(img.data) ^ seed) >>> 0;
     const pixels = img.data.length >> 2;
     for (let k = 0; k < 8 && pixels; k++) {
      h = (Math.imul(h, 1664525) + 1013904223) >>> 0;
      const idx = (h % pixels) * 4;
      img.data[idx] = (img.data[idx] + ((h >>> 9) & 1 ? 1 : -1)) & 255;
     }
    } catch (e) {}
    return img;
   };
   try {
    const origToDataURL = HTMLCanvasElement.prototype.toDataURL;
    HTMLCanvasElement.prototype.toDataURL = function (...args) {
     try {
      const ctx = this.getContext('2d');
      if (ctx && this.width && this.height) {
       const tmp = document.createElement('canvas');
       tmp.width = this.width; tmp.height = this.height;
       const tctx = tmp.getContext('2d');
       tctx.drawImage(this, 0, 0);
       tctx.putImageData(noisify(tctx.getImageData(0, 0, tmp.width, tmp.height)), 0, 0);
       return origToDataURL.apply(tmp, args);
      }
     } catch (e) {}
     return origToDataURL.apply(this, args);
    };
    const origGetImageData = CanvasRenderingContext2D.prototype.getImageData;
    CanvasRenderingContext2D.prototype.getImageData = function (...args) {
     return noisify(origGetImageData.apply(this, args));
    };
   } catch (e) {}
   try {
    const gpus = [
     ['Google Inc. (Apple)', 'ANGLE (Apple, ANGLE Metal Renderer: Apple M1, Unspecified Version)'],
     ['Google Inc. (Apple)', 'ANGLE (Apple, ANGLE Metal Renderer: Apple M1 Pro, Unspecified Version)'],
     ['Google Inc. (Apple)', 'ANGLE (Apple, ANGLE Metal Renderer: Apple M2, Unspecified Version)'],
     ['Google Inc. (Apple)', 'ANGLE (Apple, ANGLE Metal Renderer: Apple M2 Pro, Unspecified Version)'],
     ['Google Inc. (Apple)', 'ANGLE (Apple, ANGLE Metal Renderer: Apple M3, Unspecified Version)'],
    ];
    let h0 = (Math.imul(seed >>> 0, 2654435761) >>> 0) >>> 8;
    const pick = gpus[h0 % gpus.length];
    for (const name of ['WebGLRenderingContext', 'WebGL2RenderingContext']) {
     const gl = window[name] && window[name].prototype;
     if (!gl || !gl.getParameter) continue;
     const orig = gl.getParameter;
     gl.getParameter = function (p) {
      try {
       if (p === 37445) return pick[0];
       if (p === 37446) return pick[1];
      } catch (e) {}
      return orig.call(this, p);
     };
    }
   } catch (e) {}
   try {
    let hs = seed >>> 0;
    const step = () => { hs = (Math.imul(hs, 1664525) + 1013904223) >>> 0; return (hs / 4294967296 - 0.5) * 2e-6; };
    const orig = AudioBuffer.prototype.getChannelData;
    AudioBuffer.prototype.getChannelData = function (...args) {
     const data = orig.apply(this, args);
     try {
      let s2 = seed >>> 0;
      for (let i = 0; i < data.length; i += 37) {
       s2 = (Math.imul(s2, 1664525) + 1013904223) >>> 0;
       data[i] = data[i] + (s2 / 4294967296 - 0.5) * 2e-6;
      }
     } catch (e) {}
     return data;
    };
   } catch (e) {}
  }, noiseSeed);

  // 页面可通过 WebRTC/STUN 绕过代理拿到本机真实公网 IP（HTTP 代理不承载 UDP，
  // 上面那个 policy 开关在这里不起作用）。这里在页面脚本执行前关掉 STUN 服务器
  // 并过滤 srflx 候选，只保留 mDNS 形式的本机候选，行为等同于隐私设置下的普通浏览器。
  await context.addInitScript(()=>{
   try{
    const Native=window.RTCPeerConnection||window.webkitRTCPeerConnection;
    if(!Native||Native.__ccnuPatched)return;
    const isSrflx=(c)=>typeof c==='string'&&/ typ srflx( |$)/.test(c);
    const clean=(cfg)=>{
     if(!cfg||typeof cfg!=='object')return cfg;
     const servers=Array.isArray(cfg.iceServers)?cfg.iceServers:[];
     const kept=servers.filter((s)=>{
      const urls=Array.isArray(s&&s.urls)?s.urls:[s&&s.urls];
      return urls.every((u)=>typeof u==='string'&&!/(^|:)(stuns?|turns?):/i.test(u));
     });
     if(kept.length===servers.length)return cfg;
     return {...cfg,iceServers:kept};
    };
    const Patched=function(config,...rest){
     const pc=new Native(clean(config),...rest);
     const origAdd=pc.addEventListener.bind(pc);
     pc.addEventListener=function(type,listener,opts){
      if(type!=='icecandidate'||typeof listener!=='function')return origAdd(type,listener,opts);
      return origAdd(type,(ev)=>{ if(ev&&ev.candidate&&isSrflx(ev.candidate.candidate))return; return listener.call(pc,ev); },opts);
     };
     const desc=Object.getOwnPropertyDescriptor(Native.prototype,'onicecandidate');
     if(desc&&desc.set){
      let handler=null;
      Object.defineProperty(pc,'onicecandidate',{configurable:true,
       get(){return handler;},
       set(fn){handler=fn;desc.set.call(pc,fn?(ev)=>{ if(ev&&ev.candidate&&isSrflx(ev.candidate.candidate))return; return fn.call(pc,ev); }:null);}});
     }
     return pc;
    };
    Patched.prototype=Native.prototype;
    try{Object.defineProperty(Patched,'name',{value:'RTCPeerConnection'});}catch(e){}
    Patched.toString=Native.toString.bind(Native);
    window.RTCPeerConnection=Patched;
    if(window.webkitRTCPeerConnection)window.webkitRTCPeerConnection=Patched;
    try{Object.defineProperty(Native,'__ccnuPatched',{value:true});}catch(e){}
   }catch(e){}
  });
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

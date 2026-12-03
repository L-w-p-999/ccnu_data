"""已核实的DataX GET接口；调用前持久幂等键，认证信息不落盘。"""
from __future__ import annotations
import hashlib
import json
import time
import uuid
from decimal import Decimal, InvalidOperation
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from .datax_state import initialize,dumps

ENDPOINTS={'wechat.accounts.search':{'query','cursor','view','fields'},
           'wechat_mp.accounts.articles.list':{'id','tab','cursor','view','fields'}}

class DataXError(RuntimeError):
    def __init__(self,code,request_id=''):
        self.code=code;self.request_id=request_id
        super().__init__('DataX: '+code)

class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):return None

def send_get(url,headers,timeout):
    request=Request(url,headers=headers,method='GET')
    try:
        response=build_opener(_NoRedirect()).open(request,timeout=timeout)
    except HTTPError as exc:response=exc
    with response:
        raw=response.read(16*1024*1024+1)
        if len(raw)>16*1024*1024:raise DataXError('response_too_large')
        try:payload=json.loads(raw)
        except (ValueError,UnicodeError):raise DataXError('invalid_json') from None
        return response.code,payload

class DataXClient:
    def __init__(self,db,api_key,*,send=None,max_calls=100,max_spend='2.00',interval=1,timeout=60,max_price='0.02'):
        if not isinstance(api_key,str) or not api_key.strip() or any(c in api_key for c in '\r\n'):
            raise ValueError('请配置 DATAXAPI_API_KEY')
        if type(max_calls)is not int or max_calls<1 or interval<0 or timeout<=0:raise ValueError('非法DataX调用预算或超时')
        try:self.max_spend=Decimal(str(max_spend));self.max_price=Decimal(str(max_price))
        except InvalidOperation:raise ValueError('非法费用预算') from None
        if not self.max_spend.is_finite() or not self.max_price.is_finite() or self.max_price<=0 or self.max_spend<0:raise ValueError('非法费用预算')
        self.db=db;initialize(db);self._key=api_key.strip();self.send=send or send_get
        self.stop_code=None;self.max_calls=max_calls;self.calls=0;self.reserved=Decimal(0);self.interval=interval;self.timeout=timeout

    def _safe(self,payload):
        # 响应或外部异常可能回显凭据，持久化前统一移除。
        return json.loads(dumps(payload).replace(self._key,'[REDACTED]'))

    def call(self,endpoint,params,*,scope='default'):
        if endpoint not in ENDPOINTS or set(params)-ENDPOINTS[endpoint]:raise ValueError('未知DataX接口或参数')
        required='query' if endpoint=='wechat.accounts.search' else 'id'
        if not isinstance(params.get(required),str) or not params[required]:raise ValueError('缺少DataX必填参数 '+required)
        if any(not isinstance(v,str) for v in params.values()):raise ValueError('DataX参数必须为字符串')
        serialized=dumps(params)
        ck=hashlib.sha256(dumps([scope,endpoint,params]).encode()).hexdigest()
        row=self.db.execute('SELECT * FROM wx_dx_calls WHERE call_key=?',(ck,)).fetchone()
        if row and row['status']=='ok':return json.loads(row['response'])
        if row and row['status']=='terminal':raise DataXError(row['error'])
        if self.stop_code:raise DataXError(self.stop_code)
        now=time.time()
        if row and row['attempted'] and now-row['created']>=24*3600:raise DataXError('idempotency_expired')
        if self.calls>=self.max_calls or self.reserved+self.max_price>self.max_spend:raise DataXError('budget_exhausted')
        if not row:
            with self.db:
                self.db.execute('INSERT INTO wx_dx_calls(call_key,endpoint,params,idempotency_key,created) VALUES(?,?,?,?,?)',
                    (ck,endpoint,serialized,str(uuid.uuid4()),now))
            row=self.db.execute('SELECT * FROM wx_dx_calls WHERE call_key=?',(ck,)).fetchone()
        previous=self.db.execute('SELECT MAX(attempted) FROM wx_dx_calls').fetchone()[0] or 0
        delay=previous+self.interval-time.time()
        if delay>0:time.sleep(delay)
        with self.db:self.db.execute('UPDATE wx_dx_calls SET attempted=?,attempts=attempts+1 WHERE call_key=?',(time.time(),ck))
        self.calls+=1;self.reserved+=self.max_price
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO wx_dx_settings VALUES('last_execution',?)",(dumps({
                'max_calls':self.max_calls,'calls':self.calls,'calls_remaining':self.max_calls-self.calls,
                'max_spend_usd':str(self.max_spend),'reserved_usd':str(self.reserved),
                'remaining_usd':str(self.max_spend-self.reserved)}),))
        url='https://api.dataxapi.com/v1/'+endpoint.replace('.','/')+'?'+urlencode(params)
        headers={'Authorization':'Bearer '+self._key,'Idempotency-Key':row['idempotency_key'],'X-Max-Price':str(self.max_price),'Accept':'application/json'}
        try:
            status,payload=self.send(url,headers,self.timeout)
        except (OSError,TimeoutError,URLError,DataXError,ValueError) as exc:
            code=exc.code if isinstance(exc,DataXError) else 'transport_error'
            with self.db:self.db.execute("UPDATE wx_dx_calls SET error=? WHERE call_key=?",(code,ck))
            raise DataXError(code) from None
        if not isinstance(payload,dict):raise DataXError('invalid_response')
        payload=self._safe(payload)
        code=payload.get('code')
        success=status==200 and code=='ok'
        retryable=status>=500 or status==429 or (isinstance(code,str) and code in {'call_in_progress','settlement_unknown'})
        safe_code=code if isinstance(code,str) and code.replace('_','').isalnum() else 'invalid_response'
        with self.db:
            self.db.execute('UPDATE wx_dx_calls SET status=?,http_status=?,response=?,error=? WHERE call_key=?',
                ('ok' if success else 'pending' if retryable else 'terminal',status,dumps(payload),'' if success else safe_code,ck))
        if not success:
            if status in {401,402,403,429} or safe_code=='settlement_unknown':self.stop_code=safe_code
            raise DataXError(safe_code,payload.get('request_id',''))
        return payload

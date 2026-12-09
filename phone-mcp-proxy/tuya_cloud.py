import os,re,time,hashlib,hmac,json,urllib.request
def _env():
    d={}
    for l in open(os.path.expanduser('$SECRETS_DIR/<secret-file>')):
        m=re.match(r'^([A-Z_0-9]+)=(.*)$',l.strip())
        if m:d[m[1]]=m[2]
    return d
E=_env()
def _sign(method,path,body,tok=''):
    t=str(int(time.time()*1000)); ch=hashlib.sha256(body.encode()).hexdigest()
    s=E['TUYA_ACCESS_ID']+tok+t+'\n'.join([method,ch,'',path])
    return t,hmac.new(E['TUYA_ACCESS_SECRET'].encode(),s.encode(),hashlib.sha256).hexdigest().upper()
def req(method,path,body=None,tok=''):
    b=json.dumps(body) if body else ''
    t,sg=_sign(method,path,b,tok)
    h={'client_id':E['TUYA_ACCESS_ID'],'sign':sg,'t':t,'sign_method':'HMAC-SHA256','Content-Type':'application/json'}
    if tok:h['access_token']=tok
    r=urllib.request.Request(E['TUYA_ENDPOINT']+path,data=b.encode() if b else None,method=method,headers=h)
    return json.load(urllib.request.urlopen(r,timeout=20))
def token():
    return req('GET','/v1.0/token?grant_type=1')['result']['access_token']

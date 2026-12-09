import os,re,json,urllib.request
def load(f):
    d={}
    for l in open(os.path.expanduser('$SECRETS_DIR/'+f)):
        m=re.match(r'^([A-Z_]+)=(.*)$',l.strip())
        if m:d[m[1]]=m[2].strip('"\'')
    return d
ini=load('cloudflare.ini');ACC=load('cloudflare_account.env')['CLOUDFLARE_ACCOUNT_ID']
H={'X-Auth-Email':ini['CF_EMAIL'],'X-Auth-Key':ini['CF_API_KEY'],'Content-Type':'application/json'}
def api(method,path,body=None):
    req=urllib.request.Request('https://api.cloudflare.com/client/v4'+path,method=method,headers=H,data=json.dumps(body).encode() if body is not None else None)
    try: return json.load(urllib.request.urlopen(req))
    except urllib.error.HTTPError as e: return json.load(e)

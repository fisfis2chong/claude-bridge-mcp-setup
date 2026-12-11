"""MCP merging proxy: transparent passthrough to the phone MCP + server-side tools.
Runs on OWNER behind a CF tunnel for app.example.com. Phone traffic is forwarded unchanged (streaming)."""
import os, sys, json, time, hashlib, logging, asyncio
import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse, JSONResponse
from starlette.routing import Route
import uvicorn

HERE = os.path.dirname(os.path.abspath(__file__))
UPSTREAM = os.environ.get('UPSTREAM', 'https://app.example.com')
KILL = os.path.join(HERE, 'KILL')            # touch to disable all server tools (phone tools keep working)
AUDIT = os.path.join(HERE, 'audit.log')
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s')
for _n in ("httpx","httpcore","mcp"): logging.getLogger(_n).setLevel(logging.WARNING)
log = logging.getLogger('proxy')

sys.path.insert(0, HERE)
import tools_server  # server-side tools registry (tools_server.py)

client = httpx.AsyncClient(timeout=httpx.Timeout(None, connect=10), follow_redirects=False,
                           limits=httpx.Limits(max_connections=100))
HOP = {'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization', 'te', 'trailers',
       'transfer-encoding', 'upgrade', 'content-length', 'host'}
_auth_ok = {}   # sha256(auth header) -> expiry

def fwd_headers(req: Request):
    h = {k: v for k, v in req.headers.items() if k.lower() not in HOP}
    return h

def audit(**kw):
    kw['ts'] = time.strftime('%Y-%m-%dT%H:%M:%S%z')
    with open(AUDIT, 'a') as f:
        f.write(json.dumps(kw, ensure_ascii=False) + '\n')

async def passthrough(req: Request, body: bytes | None = None):
    url = UPSTREAM + req.url.path + (('?' + req.url.query) if req.url.query else '')
    data = body if body is not None else req.stream()
    up = client.build_request(req.method, url, headers=fwd_headers(req), content=data)
    try:
        r = await client.send(up, stream=True)
    except Exception as e:
        return Response('upstream unavailable', status_code=502)
    hdr = {k: v for k, v in r.headers.items() if k.lower() not in HOP and k.lower() != 'content-encoding'}
    async def gen():
        try:
            async for c in r.aiter_raw():
                yield c
        finally:
            await r.aclose()
    # aiter_raw keeps bytes as sent; keep content-encoding if present
    if 'content-encoding' in r.headers: hdr['content-encoding'] = r.headers['content-encoding']
    return StreamingResponse(gen(), status_code=r.status_code, headers=hdr)

def parse_body(raw: bytes, ctype: str):
    """Return (rpc_json or None, was_sse)."""
    t = raw.decode('utf-8', 'replace').lstrip('\ufeff \r\n\t')
    if 'text/event-stream' in ctype or t.startswith(('event:', 'data:', ':')):
        for line in t.splitlines():
            if line.startswith('data:') and line[5:].strip().startswith('{'):
                try: return json.loads(line[5:].strip()), True
                except Exception: pass
        return None, True
    try: return json.loads(t), False
    except Exception: return None, False

async def valid_auth(req: Request) -> bool:
    a = req.headers.get('authorization', '')
    if not a: return False
    k = hashlib.sha256(a.encode()).hexdigest()
    if _auth_ok.get(k, 0) > time.time(): return True
    # validate bearer against the phone app: a cheap ping
    h = fwd_headers(req); h['content-type'] = 'application/json'; h['accept'] = 'application/json, text/event-stream'
    try:
        r = await client.post(UPSTREAM + '/mcp', headers=h, content=json.dumps({'jsonrpc': '2.0', 'id': 'v', 'method': 'ping'}), timeout=15)
    except Exception:
        return False
    if r.status_code in (401, 403): return False
    _auth_ok[k] = time.time() + 120
    return True

async def mcp(req: Request):
    if req.method != 'POST':
        return await passthrough(req)
    raw = await req.body()
    try: msg = json.loads(raw)
    except Exception: return await passthrough(req, raw)
    if isinstance(msg, dict):
        method = msg.get('method')
        log.info('mcp %s %s sid=%s auth=%s', method, (msg.get('params') or {}).get('name', ''), 'y' if req.headers.get('mcp-session-id') else 'n', 'y' if req.headers.get('authorization') else 'n')
        killed = os.path.exists(KILL)
        if method == 'tools/call' and not killed:
            name = (msg.get('params') or {}).get('name')
            if name in tools_server.TOOLS:
                if not await valid_auth(req):
                    return Response('unauthorized', status_code=401, headers={'www-authenticate': 'Bearer resource_metadata="https://app.example.com/.well-known/oauth-protected-resource"'})
                args = (msg.get('params') or {}).get('arguments') or {}
                t0 = time.time()
                try:
                    res = await asyncio.wait_for(asyncio.to_thread(tools_server.call, name, args), tools_server.TOOLS[name].get('timeout', 60))
                    text, err = res, False
                except tools_server.RateLimited as e:
                    text, err = str(e), True
                except (ValueError, RuntimeError) as e:
                    text, err = tools_server.scrub(str(e))[:600], True
                except Exception as e:
                    text, err = f'tool error: {type(e).__name__}', True
                audit(tool=name, args=tools_server.summarize(name, args), error=err, ms=int((time.time()-t0)*1000))
                content = [{'type': 'text', 'text': text if isinstance(text, str) else json.dumps(text, ensure_ascii=False)}]
                if isinstance(res, dict) and '_image' in res and not err:
                    content = [{'type': 'text', 'text': res.get('text', 'image')},
                               {'type': 'image', 'data': res['_image']['b64'], 'mimeType': res['_image']['mime']}]
                out = {'jsonrpc': '2.0', 'id': msg.get('id'), 'result': {'content': content, 'isError': err}}
                return JSONResponse(out)
        if method == 'tools/list' and not killed:
            h = {k: v for k, v in fwd_headers(req).items() if k.lower() != 'accept-encoding'}
            h['accept-encoding'] = 'identity'
            try:
                r = await client.post(UPSTREAM + '/mcp', headers=h, content=raw, timeout=30)
            except Exception:
                return Response('upstream unavailable', status_code=502)
            rpc, sse = parse_body(r.content, r.headers.get('content-type', ''))
            if r.status_code == 200 and rpc and 'result' in rpc and 'tools' in rpc['result']:
                have = {t['name'] for t in rpc['result']['tools']}
                rpc['result']['tools'] += [t for t in tools_server.listing() if t['name'] not in have]
                log.info('tools/list merged: phone=%d total=%d sse=%s cursor=%s', len(have), len(rpc['result']['tools']), sse, rpc['result'].get('nextCursor'))
                body = json.dumps(rpc)
                if sse: body = f'event: message\ndata: {body}\n\n'
                hdr = {k: v for k, v in r.headers.items() if k.lower() not in HOP and k.lower() not in ('content-encoding','content-length','transfer-encoding')}
                return Response(body, status_code=200, headers=hdr)
            log.info('tools/list NOT merged: status=%s ctype=%s parsed=%s len=%d head=%r req=%r', r.status_code, r.headers.get('content-type'), bool(rpc), len(r.content), r.content[:300], raw[:200])
            hdr = {k: v for k, v in r.headers.items() if k.lower() not in HOP and k.lower() not in ('content-encoding','content-length','transfer-encoding')}
            return Response(r.content, status_code=r.status_code, headers=hdr)
    return await passthrough(req, raw)

async def health(req):
    return JSONResponse({'ok': True, 'server_tools': not os.path.exists(KILL)})

async def other(req: Request):
    return await passthrough(req)

app = Starlette(routes=[Route('/_proxy_health', health), Route('/mcp', mcp, methods=['GET', 'POST', 'DELETE', 'OPTIONS']),
                        Route('/{p:path}', other, methods=['GET', 'POST', 'PUT', 'DELETE', 'OPTIONS', 'HEAD', 'PATCH'])])

if __name__ == '__main__':
    uvicorn.run(app, host='127.0.0.1', port=int(os.environ.get('PORT', 8797)), log_level='warning', proxy_headers=False)

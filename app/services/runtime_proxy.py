"""Bounded proxy extraction and fixed-target diagnostics; never return credentials."""
import asyncio
from datetime import datetime,timezone
import ipaddress
import json
import socket
import time
from urllib.parse import parse_qsl,quote,unquote,urlencode,urlsplit,urlunsplit
import httpx
from app.utils.proxy import mask_proxy_url


def normalize_extraction_url(value):
    value=str(value or '').strip().replace('\\&','&').replace('\\r\\n','%0D%0A').replace('\r','%0D').replace('\n','%0A')
    parsed=urlsplit(value)
    if parsed.scheme not in {'http','https'} or not parsed.hostname or parsed.username or parsed.password or parsed.fragment or any(c.isspace() for c in value):
        raise ValueError('动态代理提取地址格式不正确')
    return urlunsplit(parsed._replace(query=urlencode(parse_qsl(parsed.query,keep_blank_values=True))))


def parse_proxy(value):
    if isinstance(value,dict):
        host=value.get('host') or value.get('ip') or value.get('server')
        if not host or not value.get('port'):
            raise ValueError('代理记录缺少主机或端口')
        auth=''
        if value.get('username') or value.get('user'):
            auth=quote(str(value.get('username') or value.get('user')),safe='')+':'+quote(str(value.get('password') or value.get('pass') or ''),safe='')+'@'
        value=f"{value.get('protocol') or 'http'}://{auth}{host}:{value['port']}"
    if not isinstance(value,str):
        raise ValueError('代理记录格式不正确')
    value=value.strip()
    if '://' not in value:
        if '@' not in value and value.count(':')>=3 and not value.startswith('['):
            host,port,username,password=value.split(':',3)
            value=f"{quote(username,safe='')}:{quote(password,safe='')}@{host}:{port}"
        value='http://'+value
    parsed=urlsplit(value)
    try:
        valid=parsed.scheme in {'http','https','socks5','socks5h'} and parsed.hostname and parsed.port and 0<parsed.port<=65535
    except ValueError:
        valid=False
    if not valid or parsed.path not in {'','/'} or parsed.query or parsed.fragment or any(c.isspace() for c in value):
        raise ValueError('提取接口没有返回有效代理；支持 URL、主机:端口 或 主机:端口:用户名:密码')
    return value


def proxy_candidates(raw):
    try:
        data=json.loads(raw)
    except (ValueError,TypeError):
        data=[line for line in str(raw).splitlines() if line.strip()]
    if isinstance(data,dict):
        if data.get('success') is False or data.get('code') in (401,403):
            raise ValueError('代理平台拒绝提取，请检查授权、余额或 IP 白名单')
        data=data.get('data',data.get('proxies',data.get('list',data)))
    if isinstance(data,dict) and not (data.get('host') or data.get('ip')):
        data=data.get('list',data.get('proxies',[]))
    if isinstance(data,str):data=data.splitlines()
    if isinstance(data,dict):data=[data]
    if not isinstance(data,list) or not 1<=len(data)<=100:
        raise ValueError('代理提取结果为空或超过 100 条')
    return [parse_proxy(item) for item in data]


async def public_host(host,port):
    if host=='localhost' or host.endswith(('.localhost','.local')):
        raise ValueError('代理测试不允许访问本机或内网地址')
    try:
        rows=await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(host,port,type=socket.SOCK_STREAM),timeout=5)
        if not rows or any(not ipaddress.ip_address(row[4][0]).is_global for row in rows):
            raise ValueError('代理测试不允许访问本机或内网地址')
    except (OSError,asyncio.TimeoutError):
        raise ValueError('代理服务域名解析失败或超时') from None


async def extract_proxy(url):
    from app.services.sms_catalog import _private_request,_protect_vendor_logs
    url=normalize_extraction_url(url)
    parts=urlsplit(url)
    await public_host(parts.hostname,parts.port or (443 if parts.scheme=='https' else 80))
    params=parse_qsl(parts.query,keep_blank_values=True)
    # The supplied generator supports count; each task/test requests only its own lease.
    params=[(key,'1' if key=='count' else value) for key,value in params]
    target=urlunsplit(parts._replace(query=urlencode(params)))
    _protect_vendor_logs();token=_private_request.set(True)
    started=time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=15,follow_redirects=False,trust_env=False) as client:
            async with client.stream('GET',target) as response:
                if response.status_code!=200:raise ValueError(f'代理提取接口返回 HTTP {response.status_code}')
                content=bytearray()
                async for chunk in response.aiter_bytes():
                    content.extend(chunk)
                    if len(content)>65536:raise ValueError('代理提取结果超过 64 KB')
        candidates=proxy_candidates(content.decode('utf-8-sig'))
        selected=candidates[0]
        proxy=urlsplit(selected)
        await public_host(proxy.hostname,proxy.port)
        return selected,{'endpoint':mask_proxy_url(selected),'count':len(candidates),'extraction_ms':round((time.monotonic()-started)*1000),
            'credentials_present':bool(proxy.username),'requested_region':dict(params).get('region'),
            'transport_secure':parts.scheme=='https','checked_at':datetime.now(timezone.utc).isoformat()}
    except (httpx.HTTPError,UnicodeError):
        raise ValueError('动态代理提取失败或超时，请检查平台地址和访问授权') from None
    finally:_private_request.reset(token)


async def resolve_proxy(config,email,event=None):
    from app.register.config import select_proxy
    if config.proxy_mode!='dynamic':return select_proxy(config,email)
    emit=event or (lambda message:None)
    emit('提取本任务动态代理（仅提取 1 条）')
    address,info=await extract_proxy(config.dynamic_proxy_url)
    emit(f"动态代理已取得，提取耗时 {info['extraction_ms']} ms；本次浏览器会话固定使用，不中途轮换")
    return address


async def test_connection(config,action):
    from app.services.sms_catalog import _private_request,_protect_vendor_logs
    from app.register.config import select_proxy
    if config.proxy_mode=='dynamic':
        address,result=await extract_proxy(config.dynamic_proxy_url)
    else:
        address=select_proxy(config,'connection-test')
        result={'endpoint':mask_proxy_url(address) if address else '直连','count':1 if address else 0,'extraction_ms':0,
                'checked_at':datetime.now(timezone.utc).isoformat()}
    if action=='extract':return result
    if address:
        parts=urlsplit(address);await public_host(parts.hostname,parts.port)
    _protect_vendor_logs();token=_private_request.set(True);started=time.monotonic()
    try:
        async with httpx.AsyncClient(proxy=address,timeout=15,follow_redirects=False,trust_env=False) as client:
            response=await client.get('https://api.ipify.org',params={'format':'json'})
            response.raise_for_status()
            ip=str(ipaddress.ip_address(response.json()['ip']))
            if not ipaddress.ip_address(ip).is_global:raise ValueError('出口地址不是公网 IP')
        result.update(exit_ip=ip,connect_ms=round((time.monotonic()-started)*1000),reachable=True)
        try:
            async with httpx.AsyncClient(timeout=5,trust_env=False,follow_redirects=False) as client:
                geo=await client.get('https://ipwho.is/'+ip)
                data=geo.json()
                if data.get('success') is True:result.update(country=data.get('country'),country_code=data.get('country_code'),city=data.get('city'))
        except (httpx.HTTPError,ValueError):pass
        return result
    except (httpx.HTTPError,ValueError,KeyError,ImportError):
        raise ValueError('代理已提取，但 HTTPS 连接测试失败；请检查账号密码、有效期和平台白名单') from None
    finally:_private_request.reset(token)


def browser_proxy(address):
    parsed=urlsplit(address)
    host=f'[{parsed.hostname}]' if ':' in parsed.hostname else parsed.hostname
    result={'server':f'{parsed.scheme}://{host}'+(f':{parsed.port}' if parsed.port else '')}
    if parsed.username is not None:result['username']=unquote(parsed.username)
    if parsed.password is not None:result['password']=unquote(parsed.password)
    return result

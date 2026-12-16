import unittest
from unittest.mock import AsyncMock,patch
from urllib.parse import parse_qs,urlsplit
from app.services.runtime_proxy import normalize_extraction_url,parse_proxy,proxy_candidates,resolve_proxy,browser_proxy,public_host
from app.services.production_config import ProductionConfig
from app.register.config import sms_config_dict

class RuntimeProxyTests(unittest.IsolatedAsyncioTestCase):
    def test_extraction_url_preserves_separator_and_other_parameters(self):
        url=normalize_extraction_url('http://proxy.example.test/gen?count=100&split=\\r\\n&region=JP')
        params=parse_qs(urlsplit(url).query,keep_blank_values=True)
        self.assertEqual(params['split'],['\r\n']);self.assertEqual(params['count'],['100'])
        self.assertEqual(normalize_extraction_url(url),url)

    def test_proxy_formats_and_separate_browser_authentication(self):
        self.assertEqual(parse_proxy('8.8.8.8:8080'),'http://8.8.8.8:8080')
        proxy=parse_proxy('8.8.8.8:8080:user:pass:with:colon')
        self.assertEqual(browser_proxy(proxy),{'server':'http://8.8.8.8:8080','username':'user','password':'pass:with:colon'})
        self.assertEqual(proxy_candidates('{"data":[{"ip":"8.8.8.8","port":8080}]}'),['http://8.8.8.8:8080'])
        for value in ('http://host/gen?key=secret','javascript:bad','garbage'):
            with self.assertRaises(ValueError):parse_proxy(value)

    async def test_private_resolution_is_rejected(self):
        with self.assertRaises(ValueError):await public_host('127.0.0.1',80)
        with self.assertRaises(ValueError):await public_host('localhost',80)

    async def test_task_extracts_one_proxy_and_sms_uses_same_lease(self):
        cfg=ProductionConfig(proxy_mode='dynamic',dynamic_proxy_url='http://proxy.example.test/gen?count=100',sms_platform='smsbower',sms_api_key='fixture-key',sms_service='dr',sms_country='4',sms_max_price=.1)
        mocked=AsyncMock(return_value=('http://8.8.8.8:8080',{'extraction_ms':50}))
        with patch('app.services.runtime_proxy.extract_proxy',mocked):
            proxy=await resolve_proxy(cfg,'fixture@example.test')
        mocked.assert_awaited_once()
        self.assertEqual(sms_config_dict(cfg,proxy=proxy)['sms_proxy'],proxy)
        self.assertEqual(cfg.proxy_mode,'dynamic')
        self.assertIn('count=100',cfg.dynamic_proxy_url)

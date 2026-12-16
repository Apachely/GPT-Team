import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import requests
from pydantic import ValidationError
from sqlalchemy import select

import test_workbench as fixtures
from app.models import ProvisioningBatch, ProvisioningJob
from app.routes import admin_sms_catalog
from app.services import sms_catalog, customer_confirmation
from app.services.encryption import encryption_service
from app.services.production_config import ProductionConfig, load_config, public_config
from app.register.config import sms_config_dict
from app.register.sms_provider import create_sms_provider


PRICES = {'52': {'dr': {'12': {'provider_id': 12, 'price': .12, 'count': 100}}}, '31': {'dr': {'13': {'provider_id': 13, 'price': .09, 'count': 50}}}}
OFFERS = [{'country': '52', 'provider_id': '12', 'max_price': .12}, {'country': '31', 'provider_id': '13', 'max_price': .09}]


class SmsOfferTests(unittest.TestCase):
    def config(self, **changes):
        return ProductionConfig(**{'sms_platform': 'smsbower', 'sms_api_key': 'fixture-key', 'sms_service': 'dr', 'sms_country': '52', 'sms_max_price': .12, 'sms_offers': OFFERS, **changes})

    def test_vendor_currency_is_explicit_not_inferred_from_number(self):
        self.assertEqual(sms_catalog.PROVIDER_INFO['smsbower']['currency'], 'USD')
        self.assertIn('transition-to-usd', sms_catalog.PROVIDER_INFO['smsbower']['currency_source'])
        self.assertIsNone(sms_catalog.PROVIDER_INFO['herosms']['currency'])

    def test_supplier_quotes_validate_id_price_and_stock(self):
        rows = sms_catalog.supplier_prices(PRICES)
        self.assertEqual(rows[0], {'country':'52', 'service':'dr', 'price':'0.12', 'stock':100, 'provider_id':'12', 'tier':'unknown'})
        for change in ({'provider_id': 99}, {'price': 'nan'}, {'count': 1.5}, {'count': -1}):
            with self.assertRaises(sms_catalog.CatalogError):
                sms_catalog.supplier_prices({'52': {'dr': {'12': {**PRICES['52']['dr']['12'], **change}}}})

    def test_gold_is_bound_to_country_supplier_and_unambiguous_mapping(self):
        data = {'united-states': {'12': {'price': .12, 'count': 10}}, 'unknown': {'13': {'price': .1, 'count': 5}}}
        ranks = sms_catalog.gold_ranks(data, {'187': {'id': '187', 'eng': 'United States'}})
        self.assertEqual(ranks, {('187', '12'): [1, 1]})
        self.assertEqual(sms_catalog.gold_ranks(data, [{'id':187, 'eng':'United States'}, {'id':12, 'eng':'United States'}]), {})

    def test_config_rejects_duplicate_mismatched_and_unverified_supplier(self):
        self.assertEqual(self.config().sms_budget, 0)
        for values in ({'sms_offers': OFFERS + OFFERS[:1]}, {'sms_max_price': .01}, {'sms_country':'31'}, {'sms_platform':'herosms'}):
            with self.assertRaises(ValidationError):
                self.config(**values)

    def provider(self):
        provider = create_sms_provider('smsbower', sms_config_dict(self.config()))
        provider._retry_pending_cancel = Mock()
        provider._save_cache = Mock()
        provider._load_cache = Mock(return_value=None)
        return provider

    def test_selected_offer_reaches_number_request_and_no_unselected_country(self):
        provider = self.provider()
        provider._request = Mock(side_effect=[SimpleNamespace(text='NO_NUMBERS', status_code=200, json=lambda: None), SimpleNamespace(text='success', status_code=200, json=lambda: {'activationId':'fake-id', 'phoneNumber':'123456789', 'activationCost':.09})])
        activation = provider.get_number(service='dr', country='999', country_candidates=['999'])
        self.assertEqual(activation.country, '31')
        self.assertEqual(provider._request.call_count, 2)
        self.assertEqual(provider._request.call_args_list[0].args[0], {'action':'getNumberV2','service':'dr','country':'52','maxPrice':.12,'providerIds':'12'})
        self.assertEqual(provider._request.call_args_list[1].args[0]['providerIds'], '13')
        self.assertEqual(provider._request.call_args_list[1].args[0]['maxPrice'], .09)
        self.assertEqual(activation.metadata['provider_id'], '13')

    def test_ambiguous_network_failure_never_rents_next_offer(self):
        provider = self.provider()
        provider._request = Mock(side_effect=requests.Timeout('fixture timeout'))
        with self.assertRaisesRegex(RuntimeError, '停止尝试其他报价'):
            provider.get_number(service='dr')
        self.assertEqual(provider._request.call_count, 1)

    def test_reuse_identity_is_bound_to_platform_supplier_and_limit(self):
        provider = self.provider()
        provider._active_offer = OFFERS[0]
        first = provider._cache_identity('dr','52')
        provider._active_offer = {**OFFERS[0], 'provider_id':'999'}
        self.assertNotEqual(first, provider._cache_identity('dr','52'))
        provider._active_offer = OFFERS[0]
        provider.base_url = 'https://hero-sms.com/stubs/handler_api.php'
        self.assertNotEqual(first, provider._cache_identity('dr','52'))

    def test_public_notices_are_consistent_and_confirmation_is_versioned(self):
        root = Path(__file__).resolve().parents[1]
        notice = customer_confirmation.WARRANTY_NOTICE
        self.assertIn('仅标注有质保', notice)
        for phrase in ('Free 账号封禁', '有效期到期', 'Team 母号异常'):
            self.assertIn(phrase, notice)
        self.assertIn(notice, customer_confirmation.notice({'action':'redeem_json'}))
        self.assertIn(notice, customer_confirmation.notice({'action':'json_download'}))
        self.assertEqual(customer_confirmation.VERSION, '2026-09-07-v2')
        html = (root / 'app/templates/user/redeem.html').read_text(encoding='utf-8')
        self.assertIn('{{ warranty_notice }}', html)
        self.assertNotIn('质保仅限账号封禁或 Team 异常', html)
        self.assertIn('仅处理本订单已交付的 JSON 账号', (root / 'app/templates/user/_repair_tool.html').read_text(encoding='utf-8'))
        js = (root / 'app/static/js/redeem.js').read_text(encoding='utf-8')
        self.assertIn('输入原兑换码，核对账号的质保状态与有效期。', js)
        self.assertIn('输入原订单卡密，核对账号并确认后刷新、提取 JSON。', js)
        self.assertNotIn("subtitle.hidden=tabName!=='redeem'", js)


class SmsOfferApiTests(unittest.IsolatedAsyncioTestCase):
    config = fixtures.WorkbenchTests.config
    mailboxes = fixtures.WorkbenchTests.mailboxes
    batch = fixtures.WorkbenchTests.batch
    asyncTearDown = fixtures.WorkbenchTests.asyncTearDown

    async def asyncSetUp(self):
        await fixtures.WorkbenchTests.asyncSetUp(self)
        self.app.include_router(admin_sms_catalog.router)

    async def body(self):
        async with self.Session() as db:
            _, raw = await sms_catalog.load_config(db, 'smsbower')
            profile = await sms_catalog.save_config(db, 'smsbower', {'revision':sms_catalog.revision(raw), 'api_key':'fixture-key', 'service':'dr'})
            runtime, raw = await load_config(db)
        return {'runtime_revision':public_config(runtime,raw)['revision'], 'catalog_revision':profile['revision'], 'service':'dr', 'country':'52', 'max_price':.12, 'offers':OFFERS, 'timeout':90}

    async def test_apply_persists_offers_without_budget_field_and_protects_revision(self):
        body = await self.body()
        with patch.object(sms_catalog, 'vendor_request', AsyncMock(return_value=PRICES)):
            response = await self.client.post('/console-api/sms/smsbower/apply', json=body)
            self.assertEqual(response.status_code, 200, response.text)
            stale = await self.client.post('/console-api/sms/smsbower/apply', json=body)
        self.assertEqual(stale.status_code, 422)
        self.assertNotIn('fixture-key', response.text)
        runtime = response.json()['runtime']['config']
        self.assertEqual(runtime['sms_offers'], OFFERS)
        self.assertEqual(runtime['sms_budget'], 0)
        reopened = await self.client.get('/console-api/sms/config')
        self.assertEqual(reopened.json()['runtime']['config']['sms_offers'], OFFERS)

    async def test_apply_rejects_stale_price_duplicates_and_empty_selection(self):
        body = await self.body()
        for offers in ([], OFFERS + OFFERS[:1], [{**OFFERS[0], 'max_price':.01}], [{**OFFERS[0], 'provider_id':'999'}]):
            with patch.object(sms_catalog, 'vendor_request', AsyncMock(return_value=PRICES)):
                result = await self.client.post('/console-api/sms/smsbower/apply', json={**body, 'offers':offers})
            self.assertEqual(result.status_code, 422, result.text)
            self.assertNotIn('fixture-key', result.text)

    async def test_auto_budget_uses_rounded_price_quantity_attempts_and_snapshot(self):
        await self.config(sms_platform='smsbower', sms_api_key='fixture-key', sms_service='dr', sms_country='52', sms_max_price=.12001, sms_offers=OFFERS, sms_budget=0)
        await self.mailboxes(2)
        bid, _ = await self.batch(2, max_attempts=3)
        async with self.Session() as db:
            self.assertEqual((await db.get(ProvisioningBatch,bid)).sms_budget_units, 1201 * 6)
            job = await db.scalar(select(ProvisioningJob).where(ProvisioningJob.execution_batch_id==bid))
            cfg = ProductionConfig.model_validate_json(encryption_service.decrypt_token(job.runtime_config_encrypted))
            self.assertEqual(cfg.sms_budget, .7206)
            self.assertEqual([offer.model_dump() for offer in cfg.sms_offers], OFFERS)

    async def test_price_catalog_does_not_invent_silver_or_ignore_partial_failure(self):
        async def vendor(provider, key, action, **kwargs):
            if action == 'getPricesV3': return PRICES
            if action == 'getCountries': return {'52':{'id':'52', 'eng':'Thailand'}}
            if action == 'getTopCountriesByService': return {'thailand':{'12':{'price':.12,'count':100}}}
            raise AssertionError(action)
        with patch.object(sms_catalog, 'vendor_request', vendor):
            result = await sms_catalog.quote_catalogue('smsbower','fixture-key','dr')
        self.assertEqual([r['tier'] for r in result['rows']], ['gold','unknown'])
        self.assertEqual(result['currency'], 'USD')
        self.assertFalse(result['warnings'])


class WarrantyExecutionTests(unittest.IsolatedAsyncioTestCase):
    async def test_legacy_warranty_active_with_history_cannot_bypass_email_policy(self):
        import test_redeem_flow as flow_fixtures
        from app.models import Team, RedemptionCode, RedemptionRecord
        from app.services.redeem_flow import RedeemFlowService
        from app.services.warranty import WarrantyService
        from app.utils.time_utils import get_now
        from datetime import timedelta
        await flow_fixtures.RedeemFlowServiceTests.asyncSetUp(self)
        try:
            await flow_fixtures.RedeemFlowServiceTests._seed_warranty_routing_data(self)
            async with self.session_factory() as db:
                code=await db.scalar(select(RedemptionCode).where(RedemptionCode.code=='WARRANTY-CODE-0001'))
                code.status='warranty_active'
                code.used_at=None
                code.warranty_expires_at=get_now()+timedelta(days=20)
                db.add(Team(id=99,email='old@example.test',access_token_encrypted='fixture',account_id='old',status='banned',pool_type='normal'))
                db.add(RedemptionRecord(email='buyer@example.com',code=code.code,team_id=99,account_id='old',status='active'))
                await db.commit()
                service=RedeemFlowService()
                service.redemption_service=flow_fixtures.StubRedemptionService(has_warranty=True)
                service.team_service=flow_fixtures.StubTeamService()
                service.warranty_service=WarrantyService()
                result=await service.redeem_and_join_team('buyer@example.com',code.code,11,db)
                self.assertFalse(result['success'],result)
                self.assertEqual(result['error_code'], 'email_already_used')
                self.assertIn('10天',result['error'])
                self.assertEqual((await db.get(Team,11)).current_members,1)
        finally:
            await self.engine.dispose()

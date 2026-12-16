import base64,json,re,unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock,patch

from itsdangerous import TimestampSigner
from sqlalchemy import select,func,update
import test_workbench as fixtures
from app.config import settings
from app.models import Account,Setting
from app.routes import admin,agent_auth,console
from app.services.account_auth import account_session_payload
from app.services.settings import settings_service


class AgentRegistrationSwitchTests(unittest.IsolatedAsyncioTestCase):
    config=fixtures.WorkbenchTests.config

    async def asyncSetUp(self):
        await fixtures.WorkbenchTests.asyncSetUp(self)
        settings_service.clear_cache()
        self.app.include_router(admin.router)
        self.app.include_router(agent_auth.router)
        self.app.include_router(console.router)
        self.env=patch.object(settings,'agent_registration_enabled',False);self.env.start()
        async with self.Session() as db:
            db.add_all([Account(id=1,username='switch-admin',email='admin@example.com',role='super_admin',status='active',password_hash='unused',session_version=1),
                Account(id=2,username='existing-agent',email='existing@example.com',role='agent',status='active',password_hash='unused',session_version=1)])
            await db.commit()
        await self.login(1)

    async def asyncTearDown(self):
        self.env.stop();settings_service.clear_cache()
        await fixtures.WorkbenchTests.asyncTearDown(self)

    async def login(self,account_id):
        async with self.Session() as db:
            account=await db.get(Account,account_id)
            data=base64.b64encode(json.dumps({'user':account_session_payload(account,'password')}).encode())
        cookie=TimestampSigner('workbench-offline-tests').sign(data).decode()
        self.client.cookies.set('session',cookie)

    async def toggle(self,enabled):
        response=await self.client.post('/admin/settings/agent-registration',json={'enabled':enabled})
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(response.json()['enabled'],enabled)
        return response

    async def test_environment_default_remains_until_admin_saves_an_override(self):
        self.assertFalse((await self.client.get('/admin/settings/agent-registration')).json()['enabled'])
        with patch.object(settings,'agent_registration_enabled',True):
            self.assertTrue((await self.client.get('/admin/settings/agent-registration')).json()['enabled'])
            await self.toggle(False)
            self.assertFalse((await self.client.get('/admin/settings/agent-registration')).json()['enabled'])
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(Setting.value).where(Setting.key=='agent_registration_enabled')),'false')

    async def test_saved_switch_is_persistent_and_idempotent(self):
        await self.toggle(True);await self.toggle(True)
        settings_service.clear_cache()
        self.assertTrue((await self.client.get('/admin/settings/agent-registration')).json()['enabled'])
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(Setting).where(Setting.key=='agent_registration_enabled')),1)
            self.assertTrue(await type(settings_service)().is_agent_registration_enabled(db))

    async def test_gate_ignores_stale_worker_cache(self):
        await self.toggle(True)
        async with self.Session() as db:
            await db.execute(update(Setting).where(Setting.key=='agent_registration_enabled').values(value='false'));await db.commit()
        settings_service._cache['agent_registration_enabled']='true'
        self.assertFalse((await self.client.get('/console-api/login-config')).json()['agent_registration_enabled'])
        self.assertEqual((await self.client.get('/agent/register')).status_code,503)

    async def test_closed_gate_blocks_all_three_registration_entry_points(self):
        await self.toggle(False)
        send=AsyncMock();verify=AsyncMock();reserve=AsyncMock()
        with patch.object(agent_auth.email_verification_service,'send',send),patch.object(agent_auth.email_verification_service,'verify',verify),patch.object(agent_auth.agent_registration_service,'reserve_and_create_application',reserve):
            responses=[await self.client.get('/agent/register'),
                await self.client.post('/agent/auth/send-code',json={'invite_code':'INVITE','email':'new@example.com'}),
                await self.client.post('/agent/auth/register',json={'invite_code':'INVITE','username':'new-agent','email':'new@example.com','code':'ABC234','contact_type':'qq','contact_value':'12345678','password':'Password123!','confirm':'Password123!'})]
        self.assertEqual([r.status_code for r in responses],[503,503,503])
        send.assert_not_awaited();verify.assert_not_awaited();reserve.assert_not_awaited()

    async def test_reopened_classic_form_keeps_invite_escaping(self):
        await self.toggle(True)
        response=await self.client.get('/agent/register',params={'ref':'\"><script>alert(1)</script>'})
        self.assertEqual(response.status_code,200)
        self.assertIn('data-auth-light-rays',response.text)
        self.assertNotIn('data-agent-auth-scene="ether"',response.text)
        self.assertIn('name="invite_code"',response.text)
        self.assertNotIn('<script>alert(1)</script>',response.text)
        self.assertIn('&lt;script&gt;',response.text)

    async def test_classic_auth_does_not_load_workbench_presentation(self):
        await self.toggle(True)
        for path in ('/agent/login','/agent/forgot-password','/agent/register'):
            response=await self.client.get(path)
            self.assertIn('/static/css/agent-auth-animated.css',response.text,path)
            self.assertIn('/static/js/public-light-rays.js',response.text,path)
            self.assertIn('/static/js/agent-auth-background.js',response.text,path)
            self.assertIn('/static/js/agent-auth-motion.js',response.text,path)
            self.assertNotIn('/static/js/liquid-ether.js',response.text,path)
            self.assertNotIn('/static/css/agent-workbench.css',response.text,path)
            self.assertNotIn('/static/js/agent-ui.js',response.text,path)
            self.assertIn('/static/js/csrf.js',response.text,path)
            self.assertIn('/static/js/agent.js',response.text,path)

    async def test_reset_page_still_requires_a_session_grant(self):
        response=await self.client.get('/agent/reset-password?email=other@example.com')
        self.assertEqual(response.status_code,303)
        self.assertEqual(response.headers['location'],'/agent/forgot-password')

    async def test_open_gate_restores_form_and_existing_invite_checks(self):
        await self.toggle(True)
        page=await self.client.get('/agent/register')
        self.assertEqual(page.status_code,200,page.text)
        self.assertIn('action="/agent/auth/register"',page.text)
        validate=AsyncMock(return_value=SimpleNamespace(id=1));send=AsyncMock()
        with patch.object(agent_auth.agent_registration_service,'validate_invite',validate),patch.object(agent_auth.email_verification_service,'send',send):
            token = re.search(r'name="invite_context" value="([^"]+)"', page.text)[1]
            response=await self.client.post('/agent/auth/send-code',json={'invite_code':'INVITE','email':'new@example.com','invite_context':token})
        self.assertEqual(response.status_code,200,response.text)
        validate.assert_awaited_once();send.assert_awaited_once()

    async def test_link_invite_is_locked_escaped_and_keeps_independent_tabs(self):
        await self.toggle(True)
        agent_auth._rate_attempts.clear()
        tabs = []
        for code in ("INVITE-A", "INVITE-B"):
            page = await self.client.get("/agent/register", params={"invite_code": code, "ref": "IGNORE"})
            self.assertEqual(page.status_code, 200, page.text)
            self.assertIn(f'value="{code}"', page.text)
            self.assertIn('readonly aria-readonly="true"', page.text)
            self.assertNotIn('value="IGNORE"', page.text)
            self.assertIn("no-store", page.headers["cache-control"])
            tabs.append(re.search(r'name="invite_context" value="([^"]+)"', page.text)[1])
        send = AsyncMock()
        with patch.object(agent_auth.agent_registration_service, "validate_invite", AsyncMock()), \
             patch.object(agent_auth.email_verification_service, "send", send):
            for index, code in enumerate(("INVITE-A", "INVITE-B")):
                response = await self.client.post("/agent/auth/send-code", json={
                    "invite_code": code, "email": f"tab{index}@example.com", "invite_context": tabs[index]})
                self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(send.await_count, 2)

    async def test_tampered_removed_or_cross_tab_context_cannot_send_mail_or_register(self):
        await self.toggle(True)
        agent_auth._rate_attempts.clear()
        page = await self.client.get("/agent/register?invite_code=INVITE-A")
        token = re.search(r'name="invite_context" value="([^"]+)"', page.text)[1]
        payload = {"invite_code": "INVITE-A", "invite_context": token, "email": "new@example.com",
            "username": "new-agent", "code": "ABC234", "contact_type": "qq", "contact_value": "12345678",
            "password": "Password123!", "confirm": "Password123!"}
        with patch.object(agent_auth.email_verification_service, "send", AsyncMock()) as send, \
             patch.object(agent_auth.email_verification_service, "verify", AsyncMock()) as verify, \
             patch.object(agent_auth.agent_registration_service, "reserve_and_create_application", AsyncMock()) as reserve:
            for changes in ({"invite_code": "INVITE-B"}, {"invite_context": None}, {"invite_context": token + "x"}):
                for path in ("send-code", "register"):
                    response = await self.client.post("/agent/auth/" + path, json={**payload, **changes})
                    self.assertEqual(response.status_code, 400, response.text)
        send.assert_not_awaited(); verify.assert_not_awaited(); reserve.assert_not_awaited()

    async def test_expired_context_and_disabled_invite_fail_before_mail(self):
        await self.toggle(True)
        agent_auth._rate_attempts.clear()
        with patch("itsdangerous.timed.TimestampSigner.get_timestamp", return_value=1):
            page = await self.client.get("/agent/register?invite_code=INVITE-A")
        token = re.search(r'name="invite_context" value="([^"]+)"', page.text)[1]
        with patch.object(agent_auth.email_verification_service, "send", AsyncMock()) as send:
            response = await self.client.post("/agent/auth/send-code", json={
                "invite_code": "INVITE-A", "invite_context": token, "email": "expired@example.com"})
            self.assertEqual(response.status_code, 400)
            page = await self.client.get("/agent/register?invite_code=INVITE-A")
            token = re.search(r'name="invite_context" value="([^"]+)"', page.text)[1]
            with patch.object(agent_auth.agent_registration_service, "validate_invite",
                              AsyncMock(side_effect=agent_auth.InviteError("邀请码无效或已停用"))):
                response = await self.client.post("/agent/auth/send-code", json={
                    "invite_code": "INVITE-A", "invite_context": token, "email": "disabled@example.com"})
            self.assertEqual(response.status_code, 400)
        send.assert_not_awaited()

    async def test_login_link_and_public_config_follow_the_same_gate(self):
        for enabled in (False,True,False):
            await self.toggle(enabled)
            page=await self.client.get('/agent/login')
            self.assertEqual(page.status_code,200)
            self.assertEqual('href="/agent/register"' in page.text,enabled)
            config=(await self.client.get('/console-api/login-config')).json()
            self.assertEqual(config['agent_registration_enabled'],enabled)

    async def test_closed_registration_does_not_block_existing_agent_login_code(self):
        await self.toggle(False)
        self.assertEqual((await self.client.get('/agent/login')).status_code,200)
        self.assertEqual((await self.client.get('/agent/forgot-password')).status_code,200)
        send=AsyncMock()
        with patch.object(agent_auth.email_verification_service,'send',send):
            response=await self.client.post('/agent/auth/login-code',json={'email':'existing@example.com'})
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(send.await_args.kwargs['purpose'],'login')

    async def test_only_admin_session_can_read_or_change_the_switch(self):
        self.client.cookies.clear()
        self.assertEqual((await self.client.get('/admin/settings/agent-registration')).status_code,401)
        self.assertEqual((await self.client.post('/admin/settings/agent-registration',json={'enabled':True})).status_code,401)
        await self.login(2)
        self.assertEqual((await self.client.post('/admin/settings/agent-registration',json={'enabled':True})).status_code,403)
        self.assertFalse((await self.client.get('/console-api/login-config')).json()['agent_registration_enabled'])

    async def test_invalid_values_cannot_change_the_flag(self):
        for value in ({},{'enabled':'true'},{'enabled':1},{'enabled':True,'role':'super_admin'}):
            response=await self.client.post('/admin/settings/agent-registration',json=value)
            self.assertEqual(response.status_code,422,response.text)
        self.assertFalse((await self.client.get('/admin/settings/agent-registration')).json()['enabled'])

    async def test_admin_page_projection_exposes_the_boolean(self):
        await self.toggle(True)
        response=await self.client.get('/admin/settings',headers={'X-Workspace-Data':'1'})
        self.assertEqual(response.status_code,200,response.text)
        self.assertIs(response.json()['agent_registration_enabled'],True)

    async def test_failed_save_does_not_report_success(self):
        with patch.object(settings_service,'update_setting',AsyncMock(return_value=False)):
            response=await self.client.post('/admin/settings/agent-registration',json={'enabled':True})
        self.assertEqual(response.status_code,500)
        self.assertFalse((await self.client.get('/admin/settings/agent-registration')).json()['enabled'])

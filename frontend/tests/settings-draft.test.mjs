import { test } from 'node:test';
import assert from 'node:assert/strict';
import { initialSettingsModel, settingsPayload } from '../src/core/settingsDraft.mjs';
import { publicErrorText } from '../src/core/format.mjs';

test('editing ordinary settings does not resend stored or masked secrets', () => {
  const group = { fields: [{ key: 'host' }, { key: 'secret', type: 'password' }, { key: 'clear_secret', type: 'switch' }],
    values: { host: 'smtp.example.test', secret: '********', clear_secret: false } };
  const draft = initialSettingsModel(group);
  assert.equal(draft.secret, '');
  draft.host = 'mail.example.test';
  assert.deepEqual(settingsPayload(group, draft), { host: 'mail.example.test', clear_secret: false });
  draft.secret = 'new-authorization-code';
  assert.equal(settingsPayload(group, draft).secret, 'new-authorization-code');
  draft.secret = '';
  draft.clear_secret = true;
  assert.deepEqual(settingsPayload(group, draft), { host: 'mail.example.test', clear_secret: true });
});

test('hidden settings are excluded while zero and disabled values survive', () => {
  const group = { fields: [{ key: 'enabled', type: 'switch' }, { key: 'margin', type: 'number' },
    { key: 'address', visible: value => value.enabled }, { key: 'optional', type: 'number' }],
    values: { enabled: false, margin: 0, address: 'old-address' } };
  const draft = initialSettingsModel(group);
  assert.deepEqual(settingsPayload(group, draft), { enabled: false, margin: 0 });
  assert.deepEqual(settingsPayload({ ...group, includeHidden: true }, draft), { enabled: false, margin: 0, address: 'old-address' });
});

test('payment settings preserve saved switches without sending read-only fields or stored keys', () => {
  const group = { fields: [{ key: 'enabled', type: 'switch' }, { key: 'gateway_url' }, { key: 'pid' },
    { key: 'merchant_secret', type: 'password' }, { key: 'alipay_enabled', type: 'switch' },
    { key: 'wxpay_enabled', type: 'switch' }],
    values: { enabled: true, gateway_url: 'https://pay.example.test/', pid: '1001',
      key_configured: true, alipay_enabled: true, wxpay_enabled: false,
      notify_url: 'https://shop.example.test/pay/epay/notify', return_url: 'https://shop.example.test/pay/epay/return' } };
  const draft = initialSettingsModel(group);
  assert.equal(draft.merchant_secret, '');
  assert.deepEqual(settingsPayload(group, draft), { enabled: true, gateway_url: 'https://pay.example.test/',
    pid: '1001', alipay_enabled: true, wxpay_enabled: false });
});

test('payment HTTPS validation stays actionable without exposing sensitive errors', () => {
  const message = '支付接口或回调地址必须使用有效的 HTTPS 地址（本机测试除外）';
  assert.equal(publicErrorText(message, '提交内容无效，请检查填写项。'), message);
  for (const detail of [`${message} secret=private`, `${message}\ntraceback`, `${message} <script>`]) {
    assert.equal(publicErrorText(detail, 'safe'), 'safe');
  }
});

test('HTTP gateway compatibility is explicit and omitted when gateway returns to HTTPS', () => {
  const group = { fields: [{ key: 'gateway_url' },
    { key: 'allow_http_gateway', type: 'switch', visible: value => /^http:\/\//i.test(value.gateway_url) }],
    values: { gateway_url: 'http://pay.example.test/', allow_http_gateway: false } };
  const draft = initialSettingsModel(group);
  assert.equal(settingsPayload(group, draft).allow_http_gateway, false);
  draft.allow_http_gateway = true;
  assert.equal(settingsPayload(group, draft).allow_http_gateway, true);
  draft.gateway_url = 'https://pay.example.test/';
  assert.deepEqual(settingsPayload(group, draft), { gateway_url: 'https://pay.example.test/' });
});

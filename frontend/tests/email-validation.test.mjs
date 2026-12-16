import test from 'node:test';
import assert from 'node:assert/strict';
import { inviteEmailError } from '../../app/static/js/email-validation.mjs';
import { bindingStatus, warrantySelection } from '../../app/static/js/warranty-state.mjs';

const invalid = ['', 'not-an-email', '123456', 'a@localhost', 'a@@example.com', '@example.com',
  '.a@example.com', 'a.@example.com', 'a..b@example.com', 'a b@example.com',
  'a@example..com', 'a@-example.com', 'a@example-.com', 'a@example.com.',
  'a@127.0.0.1', 'a@[127.0.0.1]', 'a@example_com', 'Name <a@example.com>',
  '"a b"@example.com', 'a@example.com,b@example.com', 'a@example.com;b@example.com',
  'a@example.com\n', 'a@example.com\0', 'a\u200b@example.com', 'a＠example.com',
  'a'.repeat(65) + '@example.com'];

test('ordinary and warranty input validation blocks malformed mailboxes', () => {
  const card = { max_redemptions: 5, max_bindings: 2, used_redemptions: 0,
    warranty_start_mode: 'first_success', warranty_duration_hours: 24, can_redeem: true };
  for (const email of invalid) {
    assert.match(inviteEmailError(email), /邮箱格式/, email);
    assert.match(warrantySelection(card, email).error, /邮箱格式/, email);
  }
});

test('custom suffixes and normal plus-addressing remain available', () => {
  for (const email of ['name@gmail.com', 'name@icloud.com', '123@qq.com', 'name@outlook.com',
    'first.last+tag@sub.example.com', 'name_1-2@custom.technology', 'person@example.xyz']) {
    assert.equal(inviteEmailError(' ' + email.toUpperCase() + ' '), '', email);
  }
});

test('verified missing invitation is not displayed as still awaiting acceptance', () => {
  assert.equal(bindingStatus('invite_missing'), '官方已无该邀请，需重新发送');
  assert.equal(bindingStatus('invited'), '邀请已发送，待接受');
});

import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import vm from 'node:vm'
import test from 'node:test'

const read = path => readFileSync(new URL(`../../${path}`, import.meta.url), 'utf8')
const script = read('app/static/js/verification-cooldown.js')

function fixture(storage = new Map(), denied = false) {
  let now = 1000000
  const events = new Map()
  const timers = new Map()
  let nextTimer = 0
  const listen = (name, fn) => events.set(name, [...(events.get(name) || []), fn])
  const window = {
    localStorage: {
      getItem: key => { if (denied) throw Error('blocked'); return storage.get(key) ?? null },
      setItem: (key, value) => { if (denied) throw Error('blocked'); storage.set(key, value) },
    },
    setTimeout: fn => { timers.set(++nextTimer, fn); return nextTimer },
    clearTimeout: id => timers.delete(id),
    addEventListener: listen,
    document: { addEventListener: listen, querySelectorAll: () => [] },
  }
  const context = vm.createContext({ window, Date: { now: () => now } })
  vm.runInContext(script, context)
  const button = { innerHTML: '发送验证码', textContent: '发送验证码', disabled: false }
  return {
    window, button, context, storage, timers,
    attach: (scope = 'member-login', btn = button) => window.VerificationCooldown.attach(btn, scope),
    advance: ms => { now += ms; for (const [id, callback] of [...timers]) { timers.delete(id); callback() } },
    event: (name, value = {}) => { for (const fn of events.get(name) || []) fn(value) },
  }
}

test('successful sending locks for exactly 60 seconds, then restores the button', () => {
  const f = fixture(), cooldown = f.attach()
  assert.equal(f.button.disabled, false)
  cooldown.start()
  assert.equal(f.button.textContent, '60 秒后重发')
  assert.equal(f.button.disabled, true)
  f.advance(1000)
  assert.equal(f.button.textContent, '59 秒后重发')
  f.advance(58999)
  assert.equal(cooldown.remaining(), 1)
  f.advance(1)
  assert.equal(cooldown.remaining(), 0)
  assert.equal(f.button.disabled, false)
  assert.equal(f.button.innerHTML, '发送验证码')
  assert.equal(f.timers.size, 0)
})

test('refresh does not start a countdown on unsuccessful sending', () => {
  const f = fixture(), cooldown = f.attach()
  cooldown.refresh()
  assert.equal(cooldown.remaining(), 0)
  assert.equal(f.button.disabled, false)
  assert.equal(f.storage.size, 0)
})

test('reload and a second tab recover the same deadline without storing email or OTP', () => {
  const first = fixture(), second = fixture(first.storage)
  first.attach().start()
  second.advance(17000)
  assert.equal(second.attach().remaining(), 43)
  assert.equal(second.button.disabled, true)
  assert.deepEqual([...first.storage], [['verification-resend:v1:member-login', '1060000']])
})

test('cross-tab storage changes update an already open button', () => {
  const first = fixture(), second = fixture(first.storage)
  second.attach()
  first.attach().start()
  second.event('storage', { key: 'verification-resend:v1:member-login' })
  assert.equal(second.button.textContent, '60 秒后重发')
  assert.equal(second.button.disabled, true)
})

test('background timers and bfcache use the absolute deadline', () => {
  const f = fixture(), cooldown = f.attach()
  cooldown.start()
  f.event('pagehide')
  assert.equal(f.timers.size, 0)
  f.advance(10000)
  f.event('pageshow')
  assert.equal(f.button.textContent, '50 秒后重发')
  f.advance(61000)
  f.event('visibilitychange')
  assert.equal(f.button.disabled, false)
})

test('storage disabled still allows sending and a full in-page countdown', () => {
  const f = fixture(new Map(), true), cooldown = f.attach()
  cooldown.start()
  f.advance(59000)
  assert.equal(cooldown.remaining(), 1)
  f.advance(1000)
  assert.equal(f.button.disabled, false)
})

test('invalid persisted values cannot permanently disable the button', () => {
  for (const value of ['NaN', 'Infinity', '-1', '0', '999999999999999']) {
    const f = fixture(new Map([['verification-resend:v1:member-login', value]]))
    assert.equal(f.attach().remaining(), 0)
    assert.equal(f.button.disabled, false)
  }
})

test('scopes are independent, attachment is idempotent, and Retry-After is respected', () => {
  const f = fixture(), cooldown = f.attach()
  assert.equal(f.attach(), cooldown)
  cooldown.start(120)
  cooldown.start(30)
  assert.equal(cooldown.remaining(), 120)
  const other = { innerHTML: '发送验证码', disabled: false }
  assert.equal(f.attach('member-reset', other).remaining(), 0)
  assert.equal(other.disabled, false)
  assert.equal(f.timers.size, 1)
})

async function sendFixture(response) {
  const f = fixture()
  let calls = 0
  let finish
  f.button.dataset = { verificationScope: 'member-reset', emailField: 'email', url: '/agent/auth/forgot' }
  f.button.closest = () => null
  Object.assign(f.context, {
    byId: () => ({ value: 'synthetic@example.test' }),
    turnstileTokenFor: () => '',
    setLoading: (button, value) => { button.disabled = value; button.innerHTML = '发送验证码' },
    showToast: () => {}, resetTurnstile: () => {},
    registerErrorTarget: () => null, setRegisterFieldError: () => {},
    request: async () => { calls++; return new Promise((resolve, reject) => {
      finish = () => response instanceof Error ? reject(response) : resolve(response)
    }) },
  })
  const agent = read('app/static/js/agent.js')
  const code = agent.slice(agent.indexOf('    async function sendVerificationCode'), agent.indexOf('    function closeConfirm'))
  vm.runInContext(code, f.context)
  return { ...f, send: () => f.context.sendVerificationCode(f.button), calls: () => calls, finish: () => finish() }
}

test('shared register/recovery handler prevents duplicate requests and starts on success', async () => {
  const f = await sendFixture({ data: { success: true } })
  const pending = f.send()
  await f.send()
  assert.equal(f.calls(), 1)
  f.finish()
  await pending
  assert.equal(f.button.disabled, true)
  assert.equal(f.button.textContent, '60 秒后重发')
  await f.send()
  assert.equal(f.calls(), 1)
})

test('network errors, HTTP failures and unsuccessful payloads do not start 60 seconds', async () => {
  for (const result of [Error('network'), Object.assign(Error('HTTP500'), { status: 500 }), { data: { success: false } }, { data: {} }]) {
    const f = await sendFixture(result)
    const pending = f.send()
    f.finish()
    await pending
    assert.equal(f.button.disabled, false)
    assert.equal(f.attach('member-reset').remaining(), 0)
  }
})

test('server throttling restores Retry-After after the loading state ends', async () => {
  const f = await sendFixture(Object.assign(Error('throttled'), { status: 429, retryAfter: 45 }))
  const pending = f.send()
  f.finish()
  await pending
  assert.equal(f.button.disabled, true)
  assert.equal(f.button.textContent, '45 秒后重发')
})

test('every OTP page includes the shared guard before its inline handlers', () => {
  const base = read('app/templates/agent/agent_base.html')
  assert.ok(base.indexOf('verification-cooldown.js') < base.indexOf('{% block extra_js %}'))
  for (const [page, scope] of [['login', 'member-login'], ['register', 'member-register'], ['forgot_password', 'member-reset']]) {
    assert.match(read(`app/templates/agent/${page}.html`), new RegExp(`data-verification-scope="${scope}"`))
  }
  for (const page of ['agent/login', 'auth/forgot_password']) {
    const content = read(`app/templates/${page}.html`)
    assert.match(content, /Cooldown\.attach/)
    assert.match(content, /Cooldown\.remaining\(\) > 0/)
    assert.match(content, /data\.success !== true/)
    assert.match(content, /Cooldown\.start\(\)/)
    assert.match(content, /Cooldown\.refresh\(\)/)
    assert.match(content, /Retry-After/)
  }
})

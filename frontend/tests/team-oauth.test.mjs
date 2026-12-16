import assert from 'node:assert/strict'
import test from 'node:test'
import { readFileSync } from 'node:fs'
import { runInNewContext } from 'node:vm'
import ts from 'typescript'
import { authorizationDraft, callbackRequest, importCredentials } from '../src/core/teamOAuth.mjs'

const redirect = 'http://localhost:1455/auth/callback'
const raw = {
  authorize_url: 'https://auth.openai.com/oauth/authorize?' + new URLSearchParams({
    state: 'synthetic-state', client_id: 'fixture-client', redirect_uri: redirect,
  }),
  state: 'synthetic-state', code_verifier: 'fixture-verifier', client_id: 'fixture-client', redirect_uri: redirect,
}
const returned = redirect + '?code=synthetic-code&state=synthetic-state'
const bundle = { access_token: 'fixture-access', refresh_token: 'fixture-refresh', id_token: 'fixture-id',
  client_id: raw.client_id, email: 'owner@example.test', raw: { do_not_import: true } }

test('one generated authorization preserves the exact parameters without manual entry', () => {
  const draft = authorizationDraft(raw)
  const body = callbackRequest('  ' + returned + '\n', draft)
  assert.equal(body.expected_state, raw.state)
  assert.equal(body.code_verifier, raw.code_verifier)
  assert.equal(body.client_id, raw.client_id)
  assert.equal(body.redirect_uri, redirect)
  assert.equal(body.callback_text, returned)
  assert.equal(authorizationDraft({ ...raw, redirect_uri: undefined }).redirect_uri, redirect)
  for (const data of [{}, { ...raw, state: 'other' }, { ...raw, code_verifier: '' },
    { ...raw, redirect_uri: 'https://other.test/callback' },
    { ...raw, authorize_url: raw.authorize_url.replace('auth.openai.com', 'untrusted.test') },
    { ...raw, authorize_url: 'javascript:alert(1)' }]) assert.throws(() => authorizationDraft(data))
})
test('only a single matching code callback is accepted, not old, cancelled or ambiguous callbacks', () => {
  const draft = authorizationDraft(raw)
  for (const text of [
    'synthetic-code', raw.authorize_url, returned.replace('1455', '1456'),
    returned.replace('localhost', 'untrusted.test'), returned.replace('/auth/callback', '/other'),
    returned.replace('state=synthetic-state', 'state=old'), returned.replace('&state=synthetic-state', ''),
    returned + '&state=synthetic-state', returned + '&state=', returned + '&code=other',
    returned + '#state=synthetic-state', returned + '&error=access_denied',
    returned.replace('code=synthetic-code', 'code='), returned + '&access_token=injected',
    returned + '&client_id=other', returned.replace('localhost', 'user@localhost'),
  ]) assert.throws(() => callbackRequest(text, draft), text)
  assert.throws(() => callbackRequest(returned, null))
})
test('import receives only the exchanged credential bundle and never the code, state or raw response', () => {
  assert.deepEqual(importCredentials(bundle, raw), {
    import_type: 'single', access_token: bundle.access_token, refresh_token: bundle.refresh_token,
    id_token: bundle.id_token, client_id: raw.client_id,
  })
  assert.throws(() => importCredentials({}, raw))
  assert.throws(() => importCredentials({ ...bundle, client_id: 'other' }, raw))
})

function dialog(overrides = {}) {
  const source = readFileSync(new URL('../src/components/TeamOAuthDialog.vue', import.meta.url), 'utf8')
  const script = source.split('<script setup lang="ts">')[1].split('</script>')[0].replace(/^import .+$/gm, '')
  const calls = [], events = [], mounts = [], stops = []
  let accept = true
  const result = runInNewContext(ts.transpile(script, { target: ts.ScriptTarget.ES2022 }) +
    '\n({generate,complete,save,close,pasteCallback,changedCallback,draft,credentials,callback,email,busy,error,clientId,redirectUri})', {
    ref: value => ({ value }), onMounted: callback => mounts.push(callback), onBeforeUnmount: callback => stops.push(callback),
    defineEmits: () => (...event) => events.push(event), AbortController,
    ElMessage: { success() {}, warning() {} },
    ElMessageBox: { confirm: async () => { if (!accept) throw new Error('cancel') } },
    authorizationDraft, callbackRequest, importCredentials,
    post: async (url, body, options) => {
      calls.push({ url, body, options })
      if (url.endsWith('/authorize')) return { data: raw }
      if (url.endsWith('/parse-callback')) return { data: bundle }
      return { success: true, team_id: 1 }
    },
    ...overrides,
  })
  return { ...result, calls, events, start: () => mounts[0](), stop: () => stops[0](), reject: () => { accept = false } }
}
test('opening prepares a link, valid paste automatically parses, and import still requires confirmation', async () => {
  const ui = dialog()
  await ui.start()
  assert.equal(ui.calls.length, 1)
  assert.equal(JSON.stringify(ui.calls[0].body), '{}')
  assert.equal(ui.draft.value.state, raw.state)
  let prevented = false
  await ui.pasteCallback({ clipboardData: { getData: () => returned }, preventDefault() { prevented = true } })
  assert.equal(prevented, true)
  assert.equal(ui.calls[1].url, '/admin/oauth/openai/parse-callback')
  assert.equal(ui.calls[1].body.code_verifier, raw.code_verifier)
  assert.equal(ui.credentials.value.refresh_token, bundle.refresh_token)
  assert.equal(ui.draft.value, null)
  assert.equal(ui.callback.value, '')
  assert.equal(ui.email.value, bundle.email)
  assert.equal(ui.calls.length, 2)
  await ui.complete()
  assert.equal(ui.calls.length, 2, 'Never exchange an already consumed code')
  await ui.save()
  assert.equal(ui.calls[2].url, '/admin/teams/import')
  assert.equal(ui.calls[2].body.refresh_token, bundle.refresh_token)
  assert.equal(ui.credentials.value, null)
  assert.deepEqual(ui.events.map(row => row[0]), ['saved', 'close'])
  ui.stop()
})
test('wrong callbacks do not reach the server or discard the current authorization', async () => {
  const ui = dialog(); await ui.start()
  ui.callback.value = returned.replace('state=synthetic-state', 'state=old')
  await ui.complete()
  assert.equal(ui.calls.length, 1)
  assert.match(ui.error.value, /不属于本次授权/)
  assert.equal(ui.draft.value.state, raw.state)
  assert.equal(ui.credentials.value, null)
  ui.stop()
})
test('changing advanced settings cannot change the parameters of a previously generated link', async () => {
  const ui = dialog(); await ui.start()
  ui.clientId.value = 'other-client'; ui.redirectUri.value = 'https://other.test/'
  ui.callback.value = returned
  await ui.complete()
  assert.equal(ui.calls[1].body.client_id, raw.client_id)
  assert.equal(ui.calls[1].body.redirect_uri, redirect)
  ui.stop()
})
test('import failure retains credentials so retry does not repeat the authorization code exchange', async () => {
  let imports = 0, exchanges = 0
  const ui = dialog({ post: async url => {
    if (url.endsWith('/authorize')) return { data: raw }
    if (url.endsWith('/parse-callback')) { exchanges++; return { data: bundle } }
    if (++imports === 1) throw new Error('temporary import error')
    return { success: true }
  } })
  await ui.start(); ui.callback.value = returned; await ui.complete()
  await ui.save()
  assert.equal(ui.credentials.value.refresh_token, bundle.refresh_token)
  assert.match(ui.error.value, /temporary import error/)
  await ui.save()
  assert.equal(imports, 2); assert.equal(exchanges, 1)
  assert.equal(ui.credentials.value, null)
  ui.stop()
})
test('busy calls do not duplicate imports and closed dialogs cannot be populated by late responses', async () => {
  let resolve, calls = 0
  const ui = dialog({ post: () => { calls++; return new Promise(done => { resolve = done }) } })
  const pending = ui.start()
  await ui.generate(); await ui.complete(); await ui.close()
  assert.equal(calls, 1)
  ui.stop(); resolve({ data: raw }); await pending
  assert.equal(ui.draft.value, null)
  const other = dialog({ post: () => { calls++; return new Promise(done => { resolve = done }) } })
  other.credentials.value = importCredentials(bundle, raw)
  const saving = other.save()
  await other.save(); await other.close()
  assert.equal(calls, 2)
  other.stop(); resolve({ success: true }); await saving
  assert.equal(other.events.length, 0)
  assert.equal(other.credentials.value, null)
})
test('closing or regenerating requires confirmation and clears sensitive state only when accepted', async () => {
  const ui = dialog(); await ui.start(); ui.reject()
  await ui.generate(); await ui.close()
  assert.equal(ui.calls.length, 1)
  assert.equal(ui.events.length, 0)
  assert.equal(ui.draft.value.state, raw.state)
  ui.stop()
  assert.equal(ui.draft.value, null)
  const closing = dialog(); await closing.start()
  await closing.close()
  assert.equal(closing.draft.value, null)
  assert.equal(closing.events[0][0], 'close')
  closing.stop()
})
test('the workbench no longer exposes raw verifier fields or JSON results for OAuth', () => {
  const teams = readFileSync(new URL('../src/views/Teams.vue', import.meta.url), 'utf8')
  const dialog = readFileSync(new URL('../src/components/TeamOAuthDialog.vue', import.meta.url), 'utf8')
  assert.match(teams, /<TeamOAuthDialog v-if="oauthOpen"/)
  assert.doesNotMatch(teams, /PKCE Code Verifier|text\('expected_state'|parse-callback/)
  assert.doesNotMatch(dialog, /localStorage|sessionStorage|JSON\.stringify|console\.log/)
  assert.match(dialog, /@paste="pasteCallback"/)
  assert.match(dialog, /rel="noopener noreferrer"/)
  assert.match(dialog, /onBeforeUnmount/)
})

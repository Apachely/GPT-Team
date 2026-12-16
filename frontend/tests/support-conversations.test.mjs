import assert from 'node:assert/strict'
import test from 'node:test'
import { readFileSync } from 'node:fs'
import { runInNewContext } from 'node:vm'
import ts from 'typescript'

const source = readFileSync(new URL('../src/views/SupportConversations.vue', import.meta.url), 'utf8')
function workspace() {
  const script = source.split('<script setup lang="ts">')[1].split('</script>')[0].replace(/^import .+$/gm, '')
  const calls = [], released = [], notices = []
  let key = 0, fail = false, creation = { ticket_id: 1 }, current = { id: 1, can_reply: true, revision: 'one' }
  const ui = runInNewContext(ts.transpile(script, { target: ts.ScriptTarget.ES2022 }) + `
    ;({selectTicket,draft,replyImages,intakeImages,form,create,send,sendError,newOpen,addFiles,
      removeImage,createError,pasteImages,resetNewForm,moveNewDraftToTicket})`, {
    defineProps: () => ({ member: true }),
    ref: value => ({ value }), reactive: value => value,
    computed: value => typeof value === 'function' ? { get value() { return value() } } : {
      get value() { return value.get() }, set value(next) { value.set(next) },
    },
    onMounted() {}, onBeforeUnmount() {}, nextTick: async () => {},
    stableIdempotencyKey: () => `request-${++key}`, queryString: () => '',
    request: async path => path.includes('/conversation') ? {
      ticket: { ...current, id: Number(path.split('/')[3]) }, messages: [], has_more: false,
    } : { items: [], counts: {}, total: 0, page: 1 },
    post: async (path, body) => {
      calls.push({ path, body })
      if (fail) throw Object.assign(new Error('network failure'), { status: 0 })
      return path === '/agent/support' ? creation : { success: true }
    },
    FileReader: class {
      readAsDataURL(file) { this.result = `data:image/png;base64,${file.data || 'AAAA'}`; this.onload() }
    },
    URL: { createObjectURL: () => `blob:${++key}`, revokeObjectURL: value => released.push(value) },
    ElMessage: { warning: text => notices.push(text), success: text => notices.push(text) },
    ElMessageBox: { confirm: async () => {} }, AbortController, setTimeout, clearTimeout,
  })
  return { ...ui, calls, released, notices, fail: value => { fail = value },
    creation: value => { creation = value }, current: value => { current = value } }
}
const file = (name = 'image.png', extra = {}) => ({ name, type: 'image/png', size: 10, lastModified: 1, ...extra })

test('reply images and text remain scoped to the selected ticket', async () => {
  const ui = workspace()
  await ui.selectTicket(1); ui.draft.value = 'one'; ui.addFiles([file()], 'reply')
  const first = ui.replyImages.value[0]
  await ui.selectTicket(2)
  assert.equal(ui.draft.value, '')
  assert.equal(ui.replyImages.value.length, 0)
  ui.draft.value = 'two'; ui.addFiles([file('second.png')], 'reply')
  await ui.selectTicket(1)
  assert.equal(ui.draft.value, 'one')
  assert.equal(ui.replyImages.value[0], first)
})
test('image-only replies keep empty body and reuse request key after network failure', async () => {
  const ui = workspace(); await ui.selectTicket(1); ui.addFiles([file()], 'reply'); ui.fail(true)
  await ui.send()
  assert.equal(ui.calls[0].body.body, '')
  assert.equal(ui.calls[0].body.images.length, 1)
  assert.equal(ui.replyImages.value.length, 1)
  assert.ok(ui.sendError.value)
  ui.draft.value = 'temporary edit'; await ui.send()
  ui.draft.value = ''; ui.fail(false); await ui.send()
  assert.equal(ui.calls[0].body.client_key, ui.calls[2].body.client_key)
  assert.notEqual(ui.calls[0].body.client_key, ui.calls[1].body.client_key)
  assert.equal(ui.replyImages.value.length, 0)
  assert.equal(ui.sendError.value, '')
  assert.equal(ui.released.length, 1)
})
test('initial submission retries are stable and a confirmed replay clears the form', async () => {
  const ui = workspace(); ui.form.order_id = 1; ui.form.reason = 'initial'; ui.addFiles([file()], 'intake')
  ui.fail(true); await ui.create(); await ui.create()
  assert.equal(ui.calls[0].body.client_key, ui.calls[1].body.client_key)
  assert.equal(ui.intakeImages.value.length, 1)
  ui.fail(false); ui.creation({ ticket_id: 1, existing: true, idempotent: true })
  await ui.create()
  assert.equal(ui.form.reason, '')
  assert.equal(ui.intakeImages.value.length, 0)
  assert.equal(ui.replyImages.value.length, 0)
})
test('duplicate open ticket merges drafts without sending or overwriting existing text', async () => {
  const ui = workspace(); await ui.selectTicket(1); ui.draft.value = 'old draft'
  ui.form.order_id = 1; ui.form.reason = 'new draft'; ui.addFiles([file()], 'intake')
  ui.creation({ ticket_id: 1, existing: true }); await ui.create()
  assert.equal(ui.calls.length, 1)
  assert.equal(ui.draft.value, 'old draft\n\nnew draft')
  assert.equal(ui.replyImages.value.length, 1)
  assert.equal(ui.intakeImages.value.length, 0)
})
test('duplicate draft overflow preserves both original and new attachment sets', async () => {
  const ui = workspace(); await ui.selectTicket(1); ui.draft.value = 'old'
  ui.addFiles([file(), file(), file()], 'reply')
  ui.form.order_id = 1; ui.form.reason = 'new'; ui.newOpen.value = true; ui.addFiles([file()], 'intake')
  ui.creation({ ticket_id: 1, existing: true }); await ui.create()
  assert.equal(ui.draft.value, 'old')
  assert.equal(ui.replyImages.value.length, 3)
  assert.equal(ui.intakeImages.value.length, 1)
  assert.equal(ui.form.reason, 'new')
  assert.equal(ui.newOpen.value, true)
  assert.ok(ui.createError.value)
})
test('picker validates type, size and count and paste remains attachment-only', async () => {
  const ui = workspace(); await ui.selectTicket(1)
  ui.addFiles([file('bad.svg', { type: 'image/svg+xml' }), file('large.png', { size: 4 * 1024 * 1024 })], 'reply')
  assert.equal(ui.replyImages.value.length, 0)
  let prevented = false
  ui.pasteImages({ clipboardData: { files: [file()] }, preventDefault: () => { prevented = true } }, 'reply')
  assert.equal(prevented, true)
  ui.addFiles([file(), file(), file()], 'reply')
  assert.equal(ui.replyImages.value.length, 3)
  ui.removeImage(0, 'reply')
  assert.equal(ui.replyImages.value.length, 2)
  assert.equal(ui.released.length, 1)
})
test('intake is in the scrollable history, deduplicated, and images use private previews', () => {
  assert.ok(source.indexOf('ref="thread"') < source.indexOf('aria-label="工单申请资料"'))
  assert.match(source, /messages.value.filter\(message => message.id !== intakeId\)/)
  assert.match(source, /\/images\/\$\{imageId\}/)
  assert.match(source, /preview-teleported/)
  assert.doesNotMatch(source, /\/static\/.*support|v-html/)
})

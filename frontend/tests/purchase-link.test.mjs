import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { parse } from 'vue/compiler-sfc'
import { purchaseLinkUrl } from '../src/core/purchaseLink.mjs'

const source = path => readFileSync(new URL(`../src/${path}`, import.meta.url), 'utf8')

test('purchase link permits explicit HTTP and HTTPS links, not script or credential URLs', () => {
  assert.equal(purchaseLinkUrl(' https://shop.example.test/cards '), 'https://shop.example.test/cards')
  assert.equal(purchaseLinkUrl('http://shop.example.test/cards'), 'http://shop.example.test/cards')
  for (const value of [undefined, null, {}, '', '   ', '//shop.example.test', '/cards', 'javascript:alert(1)',
    'data:text/html,test', 'https://user:secret@shop.example.test', 'http://a\\b', 'https://a\nb', 'https://']) {
    assert.equal(purchaseLinkUrl(value), '')
  }
})

test('catalog and CDK expose the platform purchase link independently of online payment', () => {
  assert.match(source('views/ResourceView.vue'), /:purchase-url="data\.purchase_url"/)
  assert.match(source('components/ProductCatalog.vue'), /<PurchaseLink :url="purchaseUrl"/)
  const recharge = source('views/AgentRecharge.vue')
  assert.match(recharge, /\/agent\/profile\/channel/)
  assert.match(recharge, /<PurchaseLink :url="purchaseUrl"/)
  assert.match(recharge, /computed\(\(\) => purchaseLinkUrl\(data\.value\.purchase_url\)\)/)
  const component = source('components/PurchaseLink.vue')
  assert.match(component, /rel="noopener noreferrer"/)
  assert.match(component, /purchaseLinkUrl/)
})

test('recharge purchase entry stays inside the CDK tab with a configured safe URL', () => {
  const { descriptor, errors } = parse(source('views/AgentRecharge.vue'))
  assert.deepEqual(errors, [])
  const links = []
  function visit(node, ancestors = []) {
    if (node.tag === 'PurchaseLink') links.push(ancestors)
    for (const child of node.children || []) visit(child, [...ancestors, node])
  }
  visit(descriptor.template.ast)
  assert.equal(links.length, 1)
  const ancestors = links[0]
  const panel = ancestors.find(node => node.tag === 'el-tab-pane')
  assert.ok(panel)
  assert.ok(panel.props.some(prop => prop.name === 'name' && prop.value?.content === 'cdk'))
  assert.ok(ancestors.some(node => node.props?.some(prop =>
    prop.type === 7 && prop.name === 'if' && prop.exp?.content === 'purchaseUrl')))
})

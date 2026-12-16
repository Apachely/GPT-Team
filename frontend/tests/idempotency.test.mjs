import test from 'node:test'
import assert from 'node:assert/strict'
import { webcrypto } from 'node:crypto'
import { idempotencyForPayload, stableIdempotencyKey } from '../src/core/format.mjs'

test('UUID fallback works without secure-context randomUUID', () => {
  const descriptor = Object.getOwnPropertyDescriptor(globalThis, 'crypto')
  Object.defineProperty(globalThis, 'crypto', { configurable: true, value: { getRandomValues: values => webcrypto.getRandomValues(values) } })
  try {
    const first = stableIdempotencyKey()
    assert.match(first, /^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$/)
    assert.notEqual(first, stableIdempotencyKey())
    const key = idempotencyForPayload()
    assert.equal(key({ a: 1, b: 2 }), key({ b: 2, a: 1 }))
    assert.notEqual(key({ a: 1 }), key({ a: 2 }))
  } finally {
    if (descriptor) Object.defineProperty(globalThis, 'crypto', descriptor)
    else delete globalThis.crypto
  }
})

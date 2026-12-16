import test from 'node:test'
import assert from 'node:assert/strict'
import { getEventListeners } from 'node:events'
import { watchTaskStream } from '../../app/static/js/task-stream.js'

test('SSE parses UTF-8 split across chunks, skips comments and stops on done', async()=>{
  const original=globalThis.fetch, encoder=new TextEncoder(),bytes=encoder.encode(': heartbeat\n\nid: v1\nevent: snapshot\ndata: {"message":"正在授权"}\n\nevent: done\ndata: {}\n\n')
  const rows=[]
  globalThis.fetch=async(url,options)=>{
    assert.equal(url,'/stream');assert.equal(options.headers['X-Repair-Token'],'private-proof');
    return new Response(new ReadableStream({start(controller){for(let i=0;i<bytes.length;i+=3) controller.enqueue(bytes.slice(i,i+3));controller.close()}}),{headers:{'Content-Type':'text/event-stream'}})
  }
  try {
    await new Promise((resolve,reject)=>watchTaskStream('/stream',{headers:{'X-Repair-Token':'private-proof'},onSnapshot:v=>rows.push(v),onDone:resolve,onError:reject}))
    assert.deepEqual(rows,[{message:'正在授权'}])
  } finally {globalThis.fetch=original}
})

test('authentication errors stop the stream without an endless retry',async()=>{
  const original=globalThis.fetch;let calls=0
  globalThis.fetch=async()=>{calls++;return new Response('',{status:403})}
  try {
    await new Promise(resolve=>watchTaskStream('/stream',{onError:resolve}))
    assert.equal(calls,1)
  } finally {globalThis.fetch=original}
})

test('hidden tabs defer streams and closing removes visibility handlers',async()=>{
  const originalFetch=globalThis.fetch,originalDocument=globalThis.document
  const doc=new EventTarget();doc.hidden=true;globalThis.document=doc
  let calls=0
  globalThis.fetch=async()=>{calls++;return new Response('',{status:403})}
  try {
    const close=watchTaskStream('/stream')
    await new Promise(setImmediate)
    assert.equal(calls,0)
    assert.equal(getEventListeners(doc,'visibilitychange').length,1)
    close();doc.hidden=false;doc.dispatchEvent(new Event('visibilitychange'))
    await new Promise(setImmediate)
    assert.equal(calls,0)
    assert.equal(getEventListeners(doc,'visibilitychange').length,0)
  } finally {globalThis.fetch=originalFetch;globalThis.document=originalDocument}
})

test('backgrounding aborts the connection and returning resumes with its cursor',async()=>{
  const originalFetch=globalThis.fetch,originalDocument=globalThis.document
  const doc=new EventTarget();doc.hidden=false;globalThis.document=doc
  const requests=[],rows=[],connections=[],encoder=new TextEncoder()
  let finish
  const completed=new Promise(resolve=>{finish=resolve})
  globalThis.fetch=async(url,options)=>{
    requests.push(options)
    if(requests.length===1) return new Response(new ReadableStream({start(c){
      c.enqueue(encoder.encode('id: first\nevent: snapshot\ndata: {"step":1}\n\n'))
      options.signal.addEventListener('abort',()=>c.error(new DOMException('Aborted','AbortError')),{once:true})
    }}),{headers:{'Content-Type':'text/event-stream'}})
    return new Response('id: second\nevent: snapshot\ndata: {"step":2}\n\nevent: done\ndata: {}\n\n',{headers:{'Content-Type':'text/event-stream'}})
  }
  let close
  try {
    close=watchTaskStream('/stream',{onSnapshot:v=>rows.push(v),onConnection:v=>connections.push(v),onDone:finish})
    await new Promise(setImmediate)
    doc.hidden=true;doc.dispatchEvent(new Event('visibilitychange'))
    await new Promise(setImmediate)
    assert.equal(requests[0].signal.aborted,true)
    assert.equal(requests.length,1)
    doc.hidden=false;doc.dispatchEvent(new Event('visibilitychange'))
    await completed
    assert.equal(requests[1].headers['Last-Event-ID'],'first')
    assert.deepEqual(rows,[{step:1},{step:2}])
    assert.ok(connections.includes('paused'))
    await new Promise(setImmediate)
    assert.equal(getEventListeners(doc,'visibilitychange').length,0)
  } finally {close?.();globalThis.fetch=originalFetch;globalThis.document=originalDocument}
})

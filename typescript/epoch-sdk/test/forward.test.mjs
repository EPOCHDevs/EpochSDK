import assert from 'node:assert/strict'
import { test } from 'node:test'
import { ForwardSessionClient, ForwardSessionHTTPError } from '../forward.js'

const monitor = 'a'.repeat(32)
const options = { mode: 'alert', approval: { level: 'new_trades' }, starting_cash: 100000, period: { kind: 'expanding', start: '2024-01-02' } }
const request = { operation_id: 'forward-1', options }
const result = { id: 'b'.repeat(32), monitor_id: monitor, operation_id: request.operation_id, options, state: 'active', created_at: 1,
  last_refresh: 2, last_run: 'run-2', last_processed_bar_ns: '1704672000000000000', book_sha256: 'c'.repeat(64) }

test('forward routes use an owner token, generated wire types, and correct HTTP methods', async () => {
  const calls = []
  const client = new ForwardSessionClient({ baseUrl: 'https://api.test.epoch.trade', token: async () => 'test-token', fetch: async (url, init) => {
    calls.push([url.pathname, init.method, init.body && JSON.parse(init.body)])
    assert.equal(init.headers.Authorization,'Bearer test-token'); assert.equal(init.redirect,'error')
    return new Response(JSON.stringify(result), { status: 200 })
  } })
  assert.deepEqual(await client.create(monitor,request),result)
  assert.equal((await client.read(monitor)).last_processed_bar_ns,result.last_processed_bar_ns)
  await client.changeApproval(monitor,{ level:'every_order' }); await client.pause(monitor); await client.resume(monitor); await client.stop(monitor)
  assert.deepEqual(calls.map(([url, method])=>[url.slice(url.indexOf('/forward-session')),method]),[
    ['/forward-session','POST'],['/forward-session','GET'],['/forward-session','PATCH'],['/forward-session/pause','POST'],['/forward-session/resume','POST'],['/forward-session/stop','POST']])
  assert.throws(()=>client.create(monitor,{...request,options:{...options,mode:'paper'}}),/Invalid Platform CreateForwardSession/)
  await assert.rejects(client.read('../secret'),/Invalid monitor ID/)
  const wrong = new ForwardSessionClient({baseUrl:'https://api.test.epoch.trade',token:'test-token',fetch:async()=>new Response(JSON.stringify({...result,monitor_id:'d'.repeat(32)}))})
  await assert.rejects(wrong.read(monitor),/another monitor/)
  const denied = new ForwardSessionClient({baseUrl:'https://api.test.epoch.trade',token:'test-token',fetch:async()=>new Response('{}',{status:403})})
  await assert.rejects(denied.read(monitor),{name:ForwardSessionHTTPError.name,status:403})
})

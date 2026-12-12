import assert from 'node:assert/strict'
import test from 'node:test'
import { apply, awaitGpuRecovery } from './index.js'

const generating = { gpu_lock: 'busy', stale: true, handoff: { target: 'comfyui', phase: 'generating', stale: true } }
const finished = {
  gpu_lock: 'free', stale: false, switching: false, mode: 'qwen', qwen_loaded: true, comfy_state: 'offline',
  handoff: { target: 'comfyui', phase: 'finished', outcome: 'complete', failure: null },
}
const recalling = { gpu_lock: 'busy', handoff: { target: 'qwen', phase: 'recalling' } }
const recalled = { ...finished, handoff: { ...finished.handoff, target: 'qwen' } }
const model = 'qwen4-uncensored:latest'
const resident = { models: [{ name: model, size_vram: 42 }] }

function fixture(statuses, models = resident) {
  let clock = 0
  let index = 0
  return {
    probe: async url => url.endsWith('/api/ps') ? models : statuses[Math.min(index++, statuses.length - 1)],
    wait: async ms => { clock += ms },
    now: () => clock,
    intervalMs: 1,
    maxWaitMs: 5,
    model,
  }
}
const run = (statuses, models) => awaitGpuRecovery(new AbortController().signal, fixture(statuses, models))

test('automatic render keeps the comfyui handoff target after verified recall', async () => {
  assert.equal(await run([generating, generating, { ...finished, stale: true }, finished]), true)
})

test('manual recall also restores the Qwen route', async () => {
  assert.equal(await run([recalling, recalled]), true)
})

test('missing, failed, abandoned and expired handoffs cannot authorize retry', async () => {
  for (const statuses of [
    [null], [finished], [{ ...generating, gpu_lock: 'free' }], [generating, null], [generating],
    [generating, { ...finished, handoff: { phase: 'failed', outcome: 'recall_failed' } }],
    [generating, { ...finished, handoff: { phase: 'unknown' } }],
    [generating, { ...finished, stale: true }],
  ]) assert.equal(await run(statuses), false)
})

test('retry requires the correct resident model and a final scheduler check', async () => {
  for (const models of [null, { models: [] }, { models: [{ name: model, size_vram: 0 }] },
    { models: [{ name: 'other', size_vram: 42 }] }, { models: [...resident.models, ...resident.models] }]) {
    assert.equal(await run([generating, finished], models), false)
  }
  assert.equal(await run([generating, finished, generating]), false)
})

function register(dependencies) {
  let handler, dispose
  apply({
    on(event, callback, options) {
      assert.equal(event, 'agent/request-error')
      assert.equal(options.prepend, true)
      handler = callback
    },
    effect(setup) { dispose = setup() },
  }, {}, dependencies)
  return { handler, dispose }
}
const payload = {
  agent: {}, turn: 1, step: 1, provider: 'qwen-local',
  failure: { code: 'TRANSPORT', message: 'Connection error' }, signal: new AbortController().signal,
}

test('retries the same step once and delegates other failures unchanged', async () => {
  const { handler } = register(fixture([generating, finished]))
  const next = () => 'downstream'
  assert.equal(await handler({ ...payload, provider: 'aiself' }, next), 'downstream')
  assert.equal(await handler({ ...payload, failure: { code: 'AUTH' } }, next), 'downstream')
  assert.deepEqual(await handler(payload, next), { kind: 'retry' })
  assert.equal(await handler(payload, next), 'downstream')
})

test('turn cancellation and plugin disposal stop recovery during polling', async () => {
  for (const cancelTurn of [true, false]) {
    const controller = new AbortController()
    const { handler, dispose } = register({
      ...fixture([generating, finished]),
      wait: async (_ms, signal) => {
        if (cancelTurn) controller.abort()
        else dispose()
        assert.equal(signal.aborted, true)
        throw signal.reason
      },
    })
    assert.equal(await handler({ ...payload, signal: controller.signal }, () => assert.fail('downstream')), undefined)
  }
})

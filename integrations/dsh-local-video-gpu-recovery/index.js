import { setTimeout as delay } from 'node:timers/promises'

const statusUrl = 'http://127.0.0.1:8199/api/status'
const modelsUrl = 'http://127.0.0.1:11434/api/ps'
const activePhases = new Set(['releasing', 'starting', 'preparing', 'generating', 'terminal', 'between_stages', 'recalling'])

async function readJson(url, signal, remainingMs) {
  const requestSignal = AbortSignal.any([signal, AbortSignal.timeout(Math.ceil(Math.min(2000, remainingMs)))])
  try {
    const response = await fetch(url, { signal: requestSignal, redirect: 'error', cache: 'no-store' })
    return response.ok ? await response.json() : null
  } catch {
    return null
  }
}

function activeHandoff(status) {
  const { handoff, gpu_lock: lock } = status ?? {}
  return lock === 'busy' && activePhases.has(handoff?.phase) && (
    handoff.target === 'comfyui' || (handoff.target === 'qwen' && handoff.phase === 'recalling')
  )
}

function readyForQwen(status) {
  const { handoff } = status
  return status.stale === false && status.switching === false && status.gpu_lock === 'free'
    && status.mode === 'qwen' && status.qwen_loaded === true && status.comfy_state === 'offline'
    && (handoff.target === 'comfyui' || handoff.target === 'qwen')
    && handoff.phase === 'finished' && handoff.outcome === 'complete' && handoff.failure === null
}

export async function awaitGpuRecovery(signal, {
  probe = readJson,
  wait = (ms, signal) => delay(ms, undefined, { signal }),
  now = () => performance.now(),
  maxWaitMs = 30 * 60_000,
  intervalMs = 1000,
  model = process.env.OLLAMA_MODEL || 'qwen4-uncensored:latest',
} = {}) {
  const deadline = now() + maxWaitMs
  const poll = url => probe(url, signal, Math.max(0, deadline - now()))
  const withinBudget = () => !signal.aborted && now() < deadline
  if (!withinBudget() || !activeHandoff(await poll(statusUrl))) return false

  try {
    while (withinBudget()) {
      await wait(Math.min(intervalMs, deadline - now()), signal)
      if (!withinBudget()) return false
      const status = await poll(statusUrl)
      if (!withinBudget() || !status?.handoff || ['failed', 'unknown'].includes(status.handoff.phase)) return false
      if (readyForQwen(status)) {
        const loaded = await poll(modelsUrl)
        if (!withinBudget()) return false
        if (Array.isArray(loaded?.models) && loaded.models.length === 1
          && (loaded.models[0]?.name ?? loaded.models[0]?.model) === model
          && loaded.models[0]?.size_vram > 0) {
          const confirmed = await poll(statusUrl)
          return withinBudget() && !!confirmed?.handoff && readyForQwen(confirmed)
        }
      }
      if (!activeHandoff(status) && status.handoff.phase !== 'finished') return false
    }
  } catch (error) {
    if (!signal.aborted) throw error
  }
  return false
}

export function apply(ctx, _config, dependencies) {
  const lifetime = new AbortController()
  const attempted = new WeakMap()
  ctx.effect(() => () => lifetime.abort(), 'cancel GPU recovery waits')
  ctx.on('agent/request-error', async ({ agent, turn, step, provider, failure, signal }, next) => {
    if (provider !== 'qwen-local' || !['TRANSPORT', 'TIMEOUT'].includes(failure?.code)) return next()
    const fused = AbortSignal.any([signal, lifetime.signal])
    if (fused.aborted) return
    const key = `${turn}:${step}`
    if (attempted.get(agent) === key) return next()
    // Consume the one recovery opportunity only when granting a retry. Ordinary
    // retries may precede the first observable handoff.
    const recovered = await awaitGpuRecovery(fused, dependencies)
    if (fused.aborted) return
    if (!recovered || attempted.get(agent) === key) return next()
    attempted.set(agent, key)
    return { kind: 'retry' }
  }, { prepend: true })
}

export const name = '@local/dsh-qpose-autopen'
export const inject = ['sessionProjections']

const PROJECTION_KEY = 'qposeAutopen'
const SKILL_NAME = 'local-video-workflow'
const viewSchema = { parse(value) {
  if (value === null || typeof value !== 'object' || !Number.isSafeInteger(value.count) || value.count < 0
    || (value.count === 0 && (value.seq !== -1 || value.invocationId !== null))
    || (value.count > 0 && (!Number.isSafeInteger(value.seq) || value.seq < 0 || typeof value.invocationId !== 'string'))) {
    throw new TypeError('Invalid QPose autopen projection view')
  }
  return value
} }
const stateSchema = { parse(value) {
  if (value === null || typeof value !== 'object'
    || !Number.isSafeInteger(value.count) || value.count < 0
    || !Number.isSafeInteger(value.lastSeq) || value.lastSeq < -1
    || (value.count === 0 && (value.lastSeq !== -1 || value.invocationId !== null))
    || (value.count > 0 && (value.lastSeq < 0 || typeof value.invocationId !== 'string'))) {
    throw new TypeError('Invalid QPose autopen projection state')
  }
  return value
} }

export function apply(ctx) {
  const definition = {
    key: PROJECTION_KEY,
    stateVersion: 4,
    stateSchema,
    init: () => ({ count: 0, lastSeq: -1, invocationId: null }),
    apply(state, event) {
      if (event.type !== 'user/message') return state
      const message = event.data
      const source = message?.source
      if (source?.kind !== 'skill-invocation' || source.name !== SKILL_NAME || typeof message.id !== 'string') return state
      return { count: state.count + 1, lastSeq: event.seq, invocationId: message.id }
    },
    wire: {
      viewSchema,
      view: state => ({ count: state.count, seq: state.lastSeq, invocationId: state.invocationId }),
    },
  }

  const registration = ctx.sessionProjections.register(definition)
  ctx.effect(() => async () => {
    const handle = await registration
    await handle.dispose()
  }, 'qpose-autopen.projection')
}

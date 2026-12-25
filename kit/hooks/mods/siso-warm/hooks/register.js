// Claude forgets a chat 5 minutes after its last request, and the next request then pays 12.5 times the read price
// (1.25x cache write vs 0.10x cache read) to rebuild it. While a chat waits, this asks it for one word just before
// that happens. SISO_WARM=0 turns it off, SISO_WARM=log says so in the chat's stream each time.
const MIN = 60_000
export const PING_AFTER = 4.4 * MIN // the last safe moment, with room for a slow request
export const GONE_AFTER = 4.9 * MIN // later the cache is lost, and a ping would pay the very price it is meant to save
export const SMALL = 30_000 // tokens: below this, reading it all again costs next to nothing
export const KEEP = { tool: 60 * MIN, job: 30 * MIN, person: 10 * MIN } // where a ping still paid for itself, 48 h to 24 Dec 2026
const JOB = /background_wait|delegate_task|watch_pull_request|^(Agent|Task|Monitor|ScheduleWakeup)$/

const s = { lastRequest: 0, quietSince: 0, tokens: 0, steps: 0, tools: 0, job: false, failed: false } // of the main chat; helpers' requests are not in it
let ticking = false, pinging = false, log = false

// Why to ping now ('tool', 'job' or 'person'), or null. Not while the first command of a turn still runs: tried live on 24 Dec
// 2026, that ping re-read only the start of the chat (4 of 4), cost money and kept nothing. From the second on it works (5 of 5, 12 s or more after the request).
export function decide(s, now) {
  const age = now - s.lastRequest
  if (s.failed || (s.tools > 0 && s.steps < 2) || !s.lastRequest || s.tokens < SMALL || age < PING_AFTER || age > GONE_AFTER) return null
  const why = s.tools > 0 ? 'tool' : s.job ? 'job' : 'person'
  return now - s.quietSince <= KEEP[why] ? why : null
}

async function beat($) {
  const now = await $.clock.now()
  const why = pinging ? null : decide(s, now)
  if (!why) return
  pinging = true
  try {
    const r = await $.model.fork({ prompt: 'Cache check, not a task. Without thinking it over, reply with the one word: ok' })
    const read = r.usage?.cache_read_input_tokens ?? 0
    const wrote = r.usage?.cache_creation_input_tokens ?? 0
    const coldMiss = read === 0 && wrote > 0
    if (r.reason === 'api-error' || coldMiss) s.failed = true // full plan, dead login, or cold-prefix miss: stop pinging until the main chat gets through
    else if (s.lastRequest < now) s.lastRequest = now
    if (log) $.ui.log(`kept warm (${why}${coldMiss ? ', cold-miss stop' : ''}): read ${read}, wrote ${wrote}`)
  } catch {
    s.failed = true
  } finally {
    pinging = false
  }
}

export function register(on) {
  on('session.start', async ($, e, next) => {
    const mode = await $.env.get('SISO_WARM')
    log = mode === 'log'
    if (mode !== '0' && !ticking) {
      ticking = true
      $.clock.every(10_000, () => beat($))
    }
    return next(e)
  })
  on('turn.start', ($, e, next) => {
    if (e.agentId === undefined) Object.assign(s, { job: false, steps: 0 })
    return next(e)
  })
  on('turn.step', async function* ($, e, next) {
    const now = await $.clock.now()
    const r = yield* next(e)
    if (e.agentId === undefined && r?.usage) {
      const u = r.usage
      const tokens = (u.input_tokens ?? 0) + (u.cache_read_input_tokens ?? 0) + (u.cache_creation_input_tokens ?? 0)
      Object.assign(s, { lastRequest: now, quietSince: now, tokens, steps: s.steps + 1, failed: false })
    }
    return r
  })
  on('tool.call', async ($, e, next) => {
    if (e.agentId !== undefined) return next(e)
    if (e.run_in_background === true || JOB.test(e.tool)) s.job = true
    s.tools++
    try {
      return await next(e)
    } finally {
      s.tools--
    }
  })
}

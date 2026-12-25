import test from 'node:test'
import assert from 'node:assert/strict'
import { decide, KEEP } from '../mods/siso-warm/hooks/register.js'

const MIN = 60_000
let copies = 0

// A chat with a clock of its own: the mod sees the same calls Claude Code makes
async function chat({ mode, fork } = {}) {
  const { register } = await import(`../mods/siso-warm/hooks/register.js?${++copies}`)
  const hooks = {}, ticks = [], pings = [], lines = []
  let now = 1_000 * MIN
  const $ = {
    clock: { now: async () => now, every: (_ms, fn) => ticks.push(fn) },
    env: { get: async () => mode },
    ui: { log: (line) => lines.push(line) },
    model: { fork: async () => (pings.push(now), fork ? fork() : { isAnswered: true, usage: { cache_read_input_tokens: 190_000 } }) },
  }
  register((event, fn) => { hooks[event] = fn })
  await hooks['session.start']($, {}, (e) => e)
  const wait = async (minutes) => {
    for (const end = now + minutes * MIN; now < end;) {
      now += 10_000
      for (const tick of ticks) await tick()
    }
  }
  const step = async (tokens = 190_000, agentId) => {
    const it = hooks['turn.step']($, { agentId }, async function* () { return { usage: { input_tokens: 4, cache_read_input_tokens: tokens } } })
    while (!(await it.next()).done);
  }
  const tool = (e, during) => hooks['tool.call']($, e, during)
  return { $, hooks, ticks, pings, lines, wait, step, tool }
}

test('a chat that waits on a person is kept for ten minutes, then let go', async () => {
  const c = await chat()
  await c.step()
  await c.wait(4.3)
  assert.equal(c.pings.length, 0)
  await c.wait(60)
  assert.equal(c.pings.length, 2)
})

test('its own job keeps it for half an hour', async () => {
  const c = await chat()
  await c.tool({ tool: 'Bash', run_in_background: true }, async () => 'started')
  await c.step()
  await c.wait(120)
  assert.equal(c.pings.length, 6)
  await c.hooks['turn.start'](c.$, {}, (e) => e) // the job is done and a new turn has begun
  await c.step()
  await c.wait(120)
  assert.equal(c.pings.length, 8)
})

test('a command that runs keeps it for an hour, but not the first one of a turn: that ping keeps nothing', async () => {
  const c = await chat()
  const long = () => c.tool({ tool: 'Bash' }, () => c.wait(120))
  for (const turn of [1, 2]) {
    await c.hooks['turn.start'](c.$, {}, (e) => e)
    await c.step()
    await long()
    assert.equal(c.pings.length, 13 * (turn - 1))
    await c.step()
    await long()
    assert.equal(c.pings.length, 13 * turn)
  }
  await c.step()
  await c.wait(5)
  assert.equal(c.pings.length, 27, 'the command is done, so the chat waits on a person')
})

test('it never pays the full price: not late, not for a small chat, not for a helper', async () => {
  const s = { lastRequest: 1, quietSince: 1, tokens: 190_000, steps: 1, tools: 0, job: false, failed: false }
  assert.equal(decide(s, 1 + 4.5 * MIN), 'person')
  assert.equal(decide(s, 1 + 5 * MIN), null, 'the laptop slept: the cache is gone')
  assert.equal(decide({ ...s, lastRequest: 0 }, 4.5 * MIN), null, 'nothing was sent yet')
  assert.ok(KEEP.tool >= KEEP.job && KEEP.job >= KEEP.person)
  const small = await chat()
  await small.step(20_000)
  await small.wait(20)
  const helper = await chat()
  await helper.step(190_000, 'helper-1')
  await helper.wait(20)
  assert.equal(small.pings.length + helper.pings.length, 0)
})

test('a refused ping stops it until the chat itself gets through', async () => {
  for (const fork of [() => ({ isAnswered: false, reason: 'api-error' }), () => { throw new Error('gone') }]) {
    const c = await chat({ fork })
    await c.step()
    await c.wait(9)
    assert.equal(c.pings.length, 1)
    await c.step()
    await c.wait(4.5)
    assert.equal(c.pings.length, 2)
  }
})

test('a cold-miss fork stops pinging until the main chat resumes, while a partial write keeps going', async () => {
  const cold = await chat({
    mode: 'log',
    fork: () => ({ isAnswered: true, usage: { cache_read_input_tokens: 0, cache_creation_input_tokens: 190_000 } }),
  })
  await cold.step()
  await cold.wait(10)
  assert.equal(cold.pings.length, 1, 'stops after a cold-miss fork instead of paying full cache writes repeatedly')
  assert.deepEqual(cold.lines, ['kept warm (person, cold-miss stop): read 0, wrote 190000'])
  await cold.step()
  await cold.wait(4.5)
  assert.equal(cold.pings.length, 2, 'resumes after the main chat completes a real turn')

  const partial = await chat({
    fork: () => ({ isAnswered: true, usage: { cache_read_input_tokens: 185_000, cache_creation_input_tokens: 5_000 } }),
  })
  await partial.step()
  await partial.wait(10)
  assert.equal(partial.pings.length, 2, 'partial tail writes with a cache hit still keep warming')
})

test('SISO_WARM turns it off or makes it speak, and a second start adds no second timer', async () => {
  const off = await chat({ mode: '0' })
  assert.equal(off.ticks.length, 0)
  const loud = await chat({ mode: 'log' })
  await loud.hooks['session.start'](loud.$, {}, (e) => e)
  assert.equal(loud.ticks.length, 1)
  await loud.step()
  await loud.wait(5)
  assert.deepEqual(loud.lines, ['kept warm (person): read 190000, wrote 0'])
})

#!/usr/bin/env node
/**
 * Integration test for server/channel.mjs.
 *
 * Spawns the server the way Claude Code does (stdio subprocess), performs the
 * MCP initialize handshake, drops job files into the watched directory, and
 * asserts that exactly the right notifications/claude/channel events come out.
 * Run directly: node tests/test_channel_server.mjs
 */
import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import readline from 'node:readline'
import { fileURLToPath } from 'node:url'

const SERVER = path.join(path.dirname(fileURLToPath(import.meta.url)), '..', 'server', 'channel.mjs')

const stateDir = fs.mkdtempSync(path.join(os.tmpdir(), 'autolimit-server-test-'))
const jobsDir = path.join(stateDir, 'jobs')
const projectDir = fs.mkdtempSync(path.join(os.tmpdir(), 'autolimit-project-'))
fs.mkdirSync(jobsDir, { recursive: true })
fs.writeFileSync(path.join(stateDir, 'message.txt'), 'resume-now-please\n')

const child = spawn(process.execPath, [SERVER], {
  env: {
    ...process.env,
    AUTOLIMIT_CHANNEL_STATE_DIR: stateDir,
    AUTOLIMIT_CHANNEL_POLL_SECONDS: '1',
    AUTOLIMIT_CHANNEL_GRACE_SECONDS: '0',
    CLAUDE_PROJECT_DIR: projectDir,
    AUTOLIMIT_CHANNEL_MESSAGE: '',
  },
  stdio: ['pipe', 'pipe', 'pipe'],
})

const stderrLines = []
readline.createInterface({ input: child.stderr }).on('line', l => stderrLines.push(l))

const pending = []
const waiters = []
readline.createInterface({ input: child.stdout }).on('line', line => {
  if (!line.trim()) return
  const msg = JSON.parse(line)
  const waiter = waiters.shift()
  if (waiter) waiter.resolve(msg)
  else pending.push(msg)
})

function nextMessage(timeoutMs = 5000, label = 'message') {
  if (pending.length > 0) return Promise.resolve(pending.shift())
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error(`timed out waiting for ${label}`)), timeoutMs)
    waiters.push({ resolve: msg => { clearTimeout(timer); resolve(msg) } })
  })
}

function send(msg) {
  child.stdin.write(JSON.stringify(msg) + '\n')
}

function writeJob(name, job) {
  const file = path.join(jobsDir, name)
  fs.writeFileSync(file, JSON.stringify(job, null, 2))
  return file
}

const sleep = ms => new Promise(r => setTimeout(r, ms))
const nowSec = () => Math.floor(Date.now() / 1000)

async function main() {
  // 1. initialize handshake declares the claude/channel capability.
  send({ jsonrpc: '2.0', id: 1, method: 'initialize', params: { protocolVersion: '2025-06-18', capabilities: {}, clientInfo: { name: 'test', version: '0' } } })
  const init = await nextMessage(5000, 'initialize response')
  assert.equal(init.id, 1)
  assert.equal(init.result.protocolVersion, '2025-06-18')
  assert.deepEqual(init.result.capabilities.experimental['claude/channel'], {})
  assert.equal(init.result.serverInfo.name, 'autolimit')
  assert.ok(init.result.instructions.includes('limit'), 'instructions should mention the limit')
  console.log('ok  initialize declares claude/channel capability')

  send({ jsonrpc: '2.0', method: 'notifications/initialized' })

  // 2. ping keeps working.
  send({ jsonrpc: '2.0', id: 2, method: 'ping' })
  const pong = await nextMessage(5000, 'ping response')
  assert.equal(pong.id, 2)
  console.log('ok  ping answered')

  // 3. a due job for this project injects one channel notification.
  const jobFile = writeJob('session-a.json', {
    version: 1,
    session_id: 'session-a',
    project_dir: projectDir,
    reset_at: nowSec() - 5,
    reset_at_iso: new Date().toISOString(),
    detected_at: nowSec() - 3600,
    source: 'error_message:epoch',
    error_type: 'rate_limit',
    fired: [],
  })
  const notif = await nextMessage(8000, 'channel notification')
  assert.equal(notif.method, 'notifications/claude/channel')
  assert.equal(notif.params.content, 'resume-now-please', 'content should come from state-dir message.txt')
  assert.equal(notif.params.meta.kind, 'limit_reset')
  assert.equal(notif.params.meta.session_id, 'session-a')
  console.log('ok  due job injected notifications/claude/channel with configured message')

  // 4. the job file is marked fired so it is not re-injected.
  await sleep(1500)
  const updated = JSON.parse(fs.readFileSync(jobFile, 'utf8'))
  assert.equal(updated.fired.length, 1)
  assert.equal(updated.fired[0].pid, child.pid)
  assert.equal(pending.length, 0, `no duplicate notifications expected, got ${JSON.stringify(pending)}`)
  console.log('ok  job marked fired exactly once, no duplicates')

  // 5. a job for a different project is ignored.
  writeJob('session-b.json', {
    version: 1,
    session_id: 'session-b',
    project_dir: '/somewhere/else/entirely',
    reset_at: nowSec() - 5,
    detected_at: nowSec(),
    source: 'test',
    fired: [],
  })
  // 6. a future job is not fired early.
  writeJob('session-c.json', {
    version: 1,
    session_id: 'session-c',
    project_dir: projectDir,
    reset_at: nowSec() + 3600,
    detected_at: nowSec(),
    source: 'test',
    fired: [],
  })
  await sleep(2500)
  assert.equal(pending.length, 0, `other-project and future jobs must not fire, got ${JSON.stringify(pending)}`)
  console.log('ok  other-project job and future job not injected')

  // 7. stale fired jobs get cleaned up once past the linger window.
  writeJob('session-old.json', {
    version: 1,
    session_id: 'session-old',
    project_dir: projectDir,
    reset_at: nowSec() - 3 * 3600,
    detected_at: nowSec() - 4 * 3600,
    source: 'test',
    fired: [{ pid: 1, at: nowSec() - 3 * 3600 }],
  })
  await sleep(2000)
  assert.ok(!fs.existsSync(path.join(jobsDir, 'session-old.json')), 'stale fired job should be deleted')
  assert.equal(pending.length, 0)
  console.log('ok  stale fired job cleaned up without re-injection')

  // 8. unknown requests get a JSON-RPC error, not a crash.
  send({ jsonrpc: '2.0', id: 3, method: 'resources/list' })
  const err = await nextMessage(5000, 'error response')
  assert.equal(err.id, 3)
  assert.equal(err.error.code, -32601)
  console.log('ok  unknown method answered with -32601')

  child.kill()
  console.log('PASS test_channel_server')
}

main()
  .then(() => process.exit(0))
  .catch(err => {
    console.error('FAIL', err.message)
    console.error('server stderr:\n  ' + stderrLines.join('\n  '))
    child.kill()
    process.exit(1)
  })

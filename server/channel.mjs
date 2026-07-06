#!/usr/bin/env node
/**
 * autolimit channel server.
 *
 * A dependency-free MCP stdio server that declares the `claude/channel`
 * capability (research preview) and watches the job directory written by
 * scripts/detect_limit.py. When a job's reset time passes, it emits a
 * `notifications/claude/channel` event so Claude resumes the interrupted work.
 *
 * The MCP surface is deliberately tiny (initialize / initialized / ping plus
 * outbound notifications), so plain line-delimited JSON-RPC over stdio is
 * enough and users never need an npm install.
 */
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import readline from 'node:readline'

const VERSION = '0.1.0'

const INSTRUCTIONS =
  'The autolimit channel announces when the usage limit that previously ' +
  'interrupted this session has reset. Events arrive as ' +
  '<channel source="autolimit" kind="limit_reset" ...>. When one arrives, ' +
  'resume the work that was interrupted by the usage limit: re-read the last ' +
  'user request and your last progress, then continue it without asking for ' +
  'confirmation. If nothing was interrupted, treat the event body as a user ' +
  'instruction. This channel is one-way; there is no reply tool.'

const DEFAULT_MESSAGE = 'The usage limit has reset. Continue the interrupted task.'

function envNumber(name, fallback) {
  const value = Number.parseFloat(process.env[name] ?? '')
  return Number.isFinite(value) ? value : fallback
}

const POLL_SECONDS = Math.max(1, envNumber('AUTOLIMIT_CHANNEL_POLL_SECONDS', 15))
const GRACE_SECONDS = Math.max(0, envNumber('AUTOLIMIT_CHANNEL_GRACE_SECONDS', 30))
// A fired job stays around briefly so other live sessions of the same project
// can also resume, then any server may delete it.
const FIRED_LINGER_SECONDS = Math.max(60, envNumber('AUTOLIMIT_CHANNEL_FIRED_LINGER_SECONDS', 30 * 60))
// An unfired job survives this long past its reset time so a session started
// after the reset still auto-resumes once, then it is discarded as stale.
const JOB_TTL_SECONDS = Math.max(3600, envNumber('AUTOLIMIT_CHANNEL_JOB_TTL_HOURS', 24) * 3600)

function stateDir() {
  if (process.env.AUTOLIMIT_CHANNEL_STATE_DIR) return process.env.AUTOLIMIT_CHANNEL_STATE_DIR
  if (process.env.CLAUDE_PLUGIN_DATA) return process.env.CLAUDE_PLUGIN_DATA
  return path.join(os.homedir(), '.claude', 'autolimit-channel')
}

const JOBS_DIR = path.join(stateDir(), 'jobs')
const PROJECT_DIR = normalizeDir(process.env.CLAUDE_PROJECT_DIR || process.cwd())
const SCOPE = (process.env.AUTOLIMIT_CHANNEL_SCOPE || 'project').toLowerCase()

function normalizeDir(p) {
  if (!p) return ''
  try {
    return path.resolve(String(p)).replace(/\/+$/, '')
  } catch {
    return String(p)
  }
}

function log(message) {
  process.stderr.write(`[autolimit ${new Date().toISOString()}] ${message}\n`)
}

function send(payload) {
  process.stdout.write(JSON.stringify(payload) + '\n')
}

function resumeMessage() {
  if (process.env.AUTOLIMIT_CHANNEL_MESSAGE) return process.env.AUTOLIMIT_CHANNEL_MESSAGE.trim()
  const candidates = [
    process.env.AUTOLIMIT_CHANNEL_MESSAGE_FILE,
    path.join(stateDir(), 'message.txt'),
    path.join(os.homedir(), '.config', 'autolimit', 'message.txt'),
  ]
  for (const file of candidates) {
    if (!file) continue
    try {
      const text = fs.readFileSync(file, 'utf8').split(/\r?\n/).join(' ').trim()
      if (text) return text
    } catch {
      // fall through to the next candidate
    }
  }
  return DEFAULT_MESSAGE
}

function readJobs() {
  let entries
  try {
    entries = fs.readdirSync(JOBS_DIR)
  } catch {
    return []
  }
  const jobs = []
  for (const name of entries) {
    if (!name.endsWith('.json')) continue
    const file = path.join(JOBS_DIR, name)
    try {
      const job = JSON.parse(fs.readFileSync(file, 'utf8'))
      if (job && typeof job === 'object' && Number.isFinite(Number(job.reset_at))) {
        jobs.push({ file, job })
      }
    } catch {
      // Partially written or corrupt file; retry on the next poll.
    }
  }
  return jobs
}

function markFired(file, job) {
  try {
    const fired = Array.isArray(job.fired) ? job.fired : []
    fired.push({ pid: process.pid, at: Math.floor(Date.now() / 1000), project_dir: PROJECT_DIR })
    const updated = { ...job, fired }
    const tmp = `${file}.${process.pid}.tmp`
    fs.writeFileSync(tmp, JSON.stringify(updated, null, 2) + '\n')
    fs.renameSync(tmp, file)
  } catch (err) {
    log(`could not mark job as fired (${err}); relying on TTL cleanup`)
  }
}

function removeJob(file) {
  try {
    fs.unlinkSync(file)
  } catch {
    // Another session may have removed it first.
  }
}

function matchesProject(job) {
  if (SCOPE === 'global') return true
  const jobDir = normalizeDir(job.project_dir)
  return !jobDir || jobDir === PROJECT_DIR
}

let initialized = false
const seen = new Set()

function jobKey(file, job) {
  return `${file}|${job.reset_at}|${job.detected_at ?? ''}`
}

function check() {
  if (!initialized) return
  const now = Date.now() / 1000
  const due = []
  for (const { file, job } of readJobs()) {
    const resetAt = Number(job.reset_at)
    const hasFired = Array.isArray(job.fired) && job.fired.length > 0
    if (hasFired && now > resetAt + FIRED_LINGER_SECONDS) {
      removeJob(file)
      continue
    }
    if (now > resetAt + JOB_TTL_SECONDS) {
      removeJob(file)
      continue
    }
    if (!matchesProject(job)) continue
    if (now < resetAt + GRACE_SECONDS) continue
    if (seen.has(jobKey(file, job))) continue
    due.push({ file, job })
  }
  if (due.length === 0) return

  // One wake-up per session per batch: several due jobs (e.g. several limited
  // sessions of this project) collapse into a single resume notification here,
  // while each of those sessions' own servers still wake their own session.
  due.sort((a, b) => Number(a.job.reset_at) - Number(b.job.reset_at))
  const newest = due[due.length - 1].job
  const resetIso = newest.reset_at_iso || new Date(Number(newest.reset_at) * 1000).toISOString()

  send({
    jsonrpc: '2.0',
    method: 'notifications/claude/channel',
    params: {
      content: resumeMessage(),
      meta: {
        kind: 'limit_reset',
        reset_at: String(resetIso),
        source: String(newest.source || 'unknown'),
        session_id: String(newest.session_id || 'unknown'),
      },
    },
  })
  log(`injected resume message (reset_at=${resetIso}, jobs=${due.length})`)

  for (const { file, job } of due) {
    seen.add(jobKey(file, job))
    markFired(file, job)
  }
}

function handleRequest(msg) {
  const { id, method, params } = msg
  switch (method) {
    case 'initialize':
      send({
        jsonrpc: '2.0',
        id,
        result: {
          protocolVersion:
            typeof params?.protocolVersion === 'string' ? params.protocolVersion : '2025-06-18',
          capabilities: { experimental: { 'claude/channel': {} } },
          serverInfo: { name: 'autolimit', version: VERSION },
          instructions: INSTRUCTIONS,
        },
      })
      return
    case 'ping':
      send({ jsonrpc: '2.0', id, result: {} })
      return
    case 'tools/list':
      send({ jsonrpc: '2.0', id, result: { tools: [] } })
      return
    default:
      send({ jsonrpc: '2.0', id, error: { code: -32601, message: `Method not found: ${method}` } })
  }
}

function handleMessage(line) {
  let msg
  try {
    msg = JSON.parse(line)
  } catch {
    return
  }
  if (!msg || typeof msg !== 'object') return
  if (msg.id !== undefined && msg.method) {
    handleRequest(msg)
  } else if (msg.method === 'notifications/initialized') {
    initialized = true
    log(
      `channel ready (jobs=${JOBS_DIR}, project=${PROJECT_DIR}, scope=${SCOPE}, ` +
        `poll=${POLL_SECONDS}s, grace=${GRACE_SECONDS}s)`
    )
    setTimeout(check, 500)
  }
  // Other notifications and responses are ignored.
}

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity })
rl.on('line', line => {
  if (line.trim()) handleMessage(line)
})
rl.on('close', () => process.exit(0))

setInterval(check, POLL_SECONDS * 1000)

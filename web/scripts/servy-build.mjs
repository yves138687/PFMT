import { createHash } from 'node:crypto'
import { spawnSync } from 'node:child_process'
import { appendFileSync, existsSync, readFileSync, readdirSync, renameSync, rmSync, writeFileSync } from 'node:fs'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { createWebEnvironment } from './run-web.mjs'

const web = resolve(dirname(fileURLToPath(import.meta.url)), '..')
process.chdir(web)
const env = createWebEnvironment(process.env)
const nodeDir = dirname(process.execPath)
const npm = join(nodeDir, 'node_modules/npm/bin/npm-cli.js')
const statePath = 'node_modules/.pfmt-servy.json'
const logPath = '.pfmt-servy.log'
function log(message) {
  const line = new Date().toISOString() + ' ' + message + '\n'
  console.log(line.trim())
  appendFileSync(logPath, line)
}
function readJson(path) {
  try { return JSON.parse(readFileSync(path, 'utf8')) } catch { return {} }
}
function hash(paths, extra = {}) {
  const digest = createHash('sha256').update(JSON.stringify(extra))
  function add(path) {
    digest.update('\0' + path + '\0')
    if (!existsSync(path)) return digest.update('missing')
    digest.update(createHash('sha256').update(readFileSync(path)).digest())
  }
  function walk(path) {
    for (const item of readdirSync(path, { withFileTypes: true })) {
      const name = join(path, item.name)
      if (item.isDirectory()) walk(name)
      else if (item.isFile()) add(name)
    }
  }
  for (const path of paths) {
    if (path.endsWith('/') && existsSync(path)) walk(path)
    else add(path)
  }
  return digest.digest('hex')
}
function dependencies() {
  const { dependencies, devDependencies, optionalDependencies, overrides, engines, packageManager } = readJson('package.json')
  return hash(['package-lock.json', 'pnpm-lock.yaml', 'pnpm-workspace.yaml', '.npmrc', npm], {
    dependencies, devDependencies, optionalDependencies, overrides, engines, packageManager, node: process.version
  })
}
function sources() {
  const settings = Object.fromEntries(Object.entries(env).filter(([k]) => /^(VITE_|PFMT_WEB_|NODE_ENV$)/.test(k)).sort())
  return hash(['src/', 'public/', 'scripts/', 'tests/', 'package.json', 'index.html', 'vite.config.ts',
    'tsconfig.json', '../scripts/dev/web-environment.json', '.env', '.env.local', '.env.production', '.env.production.local'], settings)
}
function run(args) {
  log('npm ' + args.join(' '))
  const result = spawnSync(process.execPath, [npm, ...args], {
    env, windowsHide: true, encoding: 'utf8', timeout: 480000, maxBuffer: 8 * 1024 * 1024
  })
  if (result.error) throw result.error
  if (result.status !== 0) {
    log((result.stdout + result.stderr).slice(-4000))
    throw new Error('npm failed, exit ' + result.status)
  }
}
function main() {
  const old = readJson(statePath)
  const pkg = readJson('package.json')
  const required = Object.keys({ ...pkg.dependencies, ...pkg.devDependencies })
  const install = old.deps !== dependencies() || !existsSync('node_modules/.package-lock.json') ||
    required.some(name => !existsSync(join('node_modules', name, 'package.json')))
  if (install) run(['install', '--include=dev', '--ignore-scripts', '--no-audit', '--no-fund'])
  else log('Dependencies unchanged; skipped install')
  const deps = dependencies()
  const src = sources()
  if (!install && old.src === src && existsSync('dist/index.html') && old.dist === hash(['dist/'])) {
    log('Source and dist unchanged; skipped build')
    return
  }
  // Only replace the published directory after type checking and the full Vite build succeed.
  const stage = '.pfmt-stage-' + process.pid
  const backup = '.pfmt-old-' + process.pid
  if (existsSync(stage) || existsSync(backup)) throw new Error('Staging path already exists')
  try {
    run(['run', 'build', '--', '--outDir', stage])
    if (!existsSync(join(stage, 'index.html')) || src !== sources() || deps !== dependencies()) {
      throw new Error('Missing build output or inputs changed during build')
    }
    const previous = existsSync('dist')
    if (previous) renameSync('dist', backup)
    try { renameSync(stage, 'dist') }
    catch (error) {
      if (previous) renameSync(backup, 'dist')
      throw error
    }
    if (previous) rmSync(backup, { recursive: true })
    writeFileSync(statePath, JSON.stringify({ deps, src, dist: hash(['dist/']) }))
    log('Published web/dist')
  } finally {
    if (existsSync(stage)) rmSync(stage, { recursive: true })
  }
}
try { main() }
catch (error) {
  log('FAILED: ' + error.message)
  process.exitCode = 1
}

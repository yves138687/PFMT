import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { spawnSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'
import test from 'node:test'
import { createWebEnvironment } from './run-web.mjs'

test('root dotenv and inherited credentials cannot reach a frontend child', () => {
  const directory = mkdtempSync(join(tmpdir(), 'pfmt-web-env-'))
  try {
    const envPath = join(directory, '.env')
    writeFileSync(envPath, 'PFMT_JWT_SECRET_KEY=fixture-secret\nUNKNOWN_TOKEN=fixture-token\nVITE_API_BASE_URL="/fixture-api"\nPFMT_WEB_PORT=5179\n')
    const original = { ...process.env, PFMT_JWT_SECRET_KEY: 'inherited-secret', CODING_PLAN_KEY: 'fixture-key', AWS_ACCESS_KEY_ID: 'fixture-aws', lowercase_token: 'fixture-token', VITE_UNKNOWN_SECRET: 'fixture-secret', NODE_OPTIONS: '--inspect', VITE_DISABLE_HMR: 'true' }
    const environment = createWebEnvironment(original, envPath)
    const child = spawnSync(process.execPath, ['-e', 'console.log(JSON.stringify(process.env))'], { env: environment, encoding: 'utf8' })
    assert.equal(child.status, 0)
    const actual = JSON.parse(child.stdout)
    for (const name of ['PFMT_JWT_SECRET_KEY', 'UNKNOWN_TOKEN', 'CODING_PLAN_KEY', 'AWS_ACCESS_KEY_ID', 'lowercase_token', 'VITE_UNKNOWN_SECRET', 'NODE_OPTIONS']) assert.equal(actual[name], undefined, name)
    assert.equal(actual.VITE_API_BASE_URL, '/fixture-api')
    assert.equal(actual.PFMT_WEB_PORT, '5179')
    assert.equal(actual.VITE_DISABLE_HMR, 'true')
    assert.equal(original.PFMT_JWT_SECRET_KEY, 'inherited-secret')
  } finally { rmSync(directory, { recursive: true, force: true }) }
})

test('npm launcher loads real Vite with a sanitized environment', () => {
  const directory = mkdtempSync(join(tmpdir(), 'pfmt-vite-env-'))
  try {
    const config = join(directory, 'vite.config.mjs')
    writeFileSync(config, `export default { plugins: [{ name: 'check-env', configResolved() {
      for (const name of ['PFMT_JWT_SECRET_KEY', 'CODING_PLAN_KEY', 'AWS_SECRET_ACCESS_KEY']) {
        if (process.env[name] !== undefined) throw new Error('Credential reached Vite: ' + name)
      }
      if (!process.env.PATH && !process.env.Path) throw new Error('Missing system PATH')
      console.log('PFMT_ENV_ISOLATION_PASS'); process.exit(0)
    }}] }`)
    const child = spawnSync(process.execPath, [fileURLToPath(new URL('./run-web.mjs', import.meta.url)), 'dev', '--config', config], {
      env: { ...process.env, PFMT_JWT_SECRET_KEY: 'fixture-secret', CODING_PLAN_KEY: 'fixture-key', AWS_SECRET_ACCESS_KEY: 'fixture-aws' },
      encoding: 'utf8', timeout: 20000
    })
    assert.equal(child.status, 0, child.stderr)
    assert.match(child.stdout, /PFMT_ENV_ISOLATION_PASS/)
  } finally { rmSync(directory, { recursive: true, force: true }) }
})

test('frontend defaults work without a root dotenv file', () => {
  const environment = createWebEnvironment({ PATH: 'fixture-path', PFMT_JWT_SECRET_KEY: 'fixture-secret', VITE_API_BASE_URL: '/api' }, join(tmpdir(), 'pfmt-nonexistent-env-file'))
  assert.deepEqual(environment, { PATH: 'fixture-path', VITE_API_BASE_URL: '/api' })
})

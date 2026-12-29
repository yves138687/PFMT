import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { dirname, resolve } from 'node:path'
import { spawnSync } from 'node:child_process'
import { fileURLToPath, pathToFileURL } from 'node:url'

const root = fileURLToPath(new URL('../../', import.meta.url))
const webRoot = resolve(root, 'web')
const policy = JSON.parse(readFileSync(resolve(root, 'scripts/dev/web-environment.json'), 'utf8'))
const require = createRequire(import.meta.url)

export function createWebEnvironment(source, envPath = resolve(root, '.env')) {
  const result = {}
  for (const [name, value] of Object.entries(source)) {
    if (policy.system.includes(name.toUpperCase()) || policy.public.includes(name)) result[name] = value
  }
  // Keep the existing root .env front-end settings, without exporting backend settings.
  let contents
  try { contents = readFileSync(envPath, 'utf8') } catch (error) {
    if (error.code !== 'ENOENT') throw error
    return result
  }
  for (const line of contents.split(/\r?\n/)) {
    const match = line.trim().match(/^([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$/)
    if (!match || !policy.public.includes(match[1])) continue
    let value = match[2].trim()
    if ((value.startsWith('"') && value.endsWith('"')) || (value.startsWith("'") && value.endsWith("'"))) {
      value = value.slice(1, -1)
    }
    result[match[1]] = value
  }
  return result
}

function run(tool, args, environment) {
  const entry = {
    vite: ['vite', 'bin/vite.js'],
    'vue-tsc': ['vue-tsc', 'bin/vue-tsc.js'],
    vitest: ['vitest', 'vitest.mjs']
  }[tool]
  const script = resolve(dirname(require.resolve(`${entry[0]}/package.json`)), entry[1])
  const child = spawnSync(process.execPath, [script, ...args], {
    cwd: webRoot, env: environment, stdio: 'inherit'
  })
  if (child.error) throw child.error
  if (child.status !== 0) process.exit(child.status ?? 1)
}

if (process.argv[1] && pathToFileURL(resolve(process.argv[1])).href === import.meta.url) {
  const [command, ...args] = process.argv.slice(2)
  const environment = createWebEnvironment(process.env)
  switch (command) {
    case 'dev': run('vite', ['--host', '0.0.0.0', ...args], environment); break
    case 'build':
      run('vue-tsc', ['--noEmit'], environment)
      run('vite', ['build', ...args], environment)
      break
    case 'typecheck': run('vue-tsc', ['--noEmit', ...args], environment); break
    case 'test': run('vitest', ['run', ...args], environment); break
    case 'test:watch': run('vitest', args, environment); break
    default: throw new Error(`Unknown web command: ${command}`)
  }
}

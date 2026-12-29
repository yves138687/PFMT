import { createApp } from 'vue'
import { expect, it, vi } from 'vitest'

import { installElementPlus } from '../src/elementPlus'

vi.unmock('element-plus')

it('registers every Element Plus component used in Vue templates', () => {
  const app = createApp({})
  installElementPlus(app)
  const templates = import.meta.glob('../src/**/*.vue', { query: '?raw', import: 'default', eager: true })
  const tags = new Set(Object.values(templates).flatMap(source => String(source).match(/<el-[\w-]+/g) ?? []))
  expect(tags.size).toBeGreaterThan(0)
  for (const tag of tags) {
    const name = tag.slice(1).replace(/(^|-)(\w)/g, (_, _prefix, letter) => letter.toUpperCase())
    expect(app.component(name), tag).toBeDefined()
  }
  expect(app.directive('loading')).toBeDefined()
})

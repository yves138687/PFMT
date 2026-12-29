import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, expect, it, vi } from 'vitest'
import { filesApi } from '@/api/files'
import { useSettingsStore } from '@/stores/settingsStore'
import AlbumView from '@/views/AlbumView.vue'

vi.mock('@/api/files', () => ({ filesApi: { uploadFile: vi.fn(), albumStorage: vi.fn(), cleanupImages: vi.fn(), albums: vi.fn(), changeAlbum: vi.fn(), getPreviewBlob: vi.fn() } }))

const data = {
  images: ['A', 'B'].map(id => ({ id, name: id + '.png', path_id: 'folder' })),
  documents: [{ id: 'doc', name: '测试.md', path_id: 'root', images: ['B', 'A'] }]
}
function render() {
  return mount(AlbumView, { global: {
    directives: { loading: {} },
    stubs: {
      'el-dialog': { template: '<div><slot /><slot name="footer" /></div>' },
      'el-button': { template: '<button><slot /></button>' }, 'el-input': { template: '<input @input="$emit(\'update:modelValue\', $event.target.value)" />' }, 'el-pagination': true, 'el-empty': true,
      RouterLink: { props: ['to'], template: '<a><slot /></a>' },
      DocumentImagePreview: { props: ['title'], template: '<div class="preview">{{ title }}<slot /></div>' }
    }
  } })
}
beforeEach(() => {
  setActivePinia(createPinia())
  vi.stubGlobal('URL', { createObjectURL: vi.fn(() => 'blob:test'), revokeObjectURL: vi.fn() })
  vi.mocked(filesApi.albums).mockResolvedValue(data)
  vi.mocked(filesApi.getPreviewBlob).mockResolvedValue(new Blob(['test']))
})

it('uses the first visible image as cover, follows document order and closes preview on hide', async () => {
  const settings = useSettingsStore()
  settings.showHiddenContent = true
  const view = render()
  await flushPromises()
  expect(view.findAll('.tile')).toHaveLength(2)
  await view.findAll('nav button')[1].trigger('click')
  await flushPromises()
  expect(view.text()).toContain('测试.md')
  expect(filesApi.getPreviewBlob).toHaveBeenLastCalledWith('B')
  await view.get('.tile').trigger('click')
  await flushPromises()
  expect(view.findAll('strong').map(item => item.text())).toEqual(['B.png', 'A.png'])
  await view.get('.tile').trigger('click')
  expect(view.get('.preview').text()).toContain('B.png')
  window.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight' }))
  await flushPromises()
  expect(view.get('.preview').text()).toContain('A.png')
  vi.mocked(filesApi.albums).mockResolvedValue({ images: [], documents: [] })
  settings.showHiddenContent = false
  await flushPromises()
  expect(view.find('.preview').exists()).toBe(false)
  expect(view.text()).not.toContain('测试.md')
  expect(URL.revokeObjectURL).toHaveBeenCalled()
  view.unmount()
})

it('discards a late response from a previously enabled hidden session', async () => {
  const settings = useSettingsStore()
  settings.showHiddenContent = true
  let finish!: (result: typeof data) => void
  vi.mocked(filesApi.albums).mockResolvedValue({ images: [], documents: [] })
    .mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
  const view = render()
  settings.showHiddenContent = false
  await flushPromises()
  finish(data)
  await flushPromises()
  expect(view.findAll('.tile')).toHaveLength(0)
  expect(filesApi.getPreviewBlob).not.toHaveBeenCalled()
  view.unmount()
})


it('stars a photo and displays it in favorites without downloading it again', async () => {
  vi.mocked(filesApi.changeAlbum).mockResolvedValue({ ...data, favorites: ['A'] })
  const view = render()
  await flushPromises()
  await view.get('.star').trigger('click')
  await flushPromises()
  expect(filesApi.changeAlbum).toHaveBeenCalledWith({ action: 'favorite', image_ids: ['A'] })
  expect(filesApi.getPreviewBlob).toHaveBeenCalledTimes(2)
  await view.findAll('nav button')[2].trigger('click')
  expect(view.findAll('.tile')).toHaveLength(1)
  expect(view.get('.star').attributes('aria-pressed')).toBe('true')
  view.unmount()
})

it('uses a custom cover without changing member order and handles empty albums', async () => {
  vi.mocked(filesApi.albums).mockResolvedValue({ ...data, custom: [
    { id: 'one', name: '旅行', images: ['A', 'B'], cover: 'B' },
    { id: 'two', name: '空相册', images: [] }
  ] })
  const view = render()
  await flushPromises()
  await view.findAll('nav button')[3].trigger('click')
  await flushPromises()
  expect(view.text()).toContain('暂无图片')
  expect(filesApi.getPreviewBlob).not.toHaveBeenCalledWith('')
  await view.get('.tile').trigger('click')
  expect(view.findAll('strong').map(item => item.text())).toEqual(['A.png', 'B.png'])
  expect(view.text()).toContain('恢复自动封面')
  expect(view.text()).not.toContain('阅读原文')
  view.unmount()
})


it('requires review before cleanup and clears the report on session change', async () => {
  const settings = useSettingsStore()
  settings.showHiddenContent = true
  vi.mocked(filesApi.albumStorage).mockResolvedValue({
    complete: true, names: { A: 'A.png', B: 'B.png' }, folders: { A: '/', B: '/' },
    sizes: { A: 4, B: 4 }, total_bytes: 8, unused: ['A', 'B'], eligible: ['A'],
    unused_bytes: 8, eligible_bytes: 4, duplicates: [['A', 'B']], duplicate_bytes: 4
  })
  const view = render()
  await flushPromises()
  await view.get('[aria-label="存储管理"]').trigger('click')
  await flushPromises()
  const click = (text: string) => view.findAll('button').find(b => b.text().includes(text))!.trigger('click')
  await click('重复图片')
  expect(view.find('.storage input').exists()).toBe(false)
  await click('无引用图片')
  expect(view.findAll('.storage input')).toHaveLength(1)
  await view.get('.storage input').setValue(true)
  await click('核对清理')
  expect(view.text()).toContain('确认永久删除')
  expect(filesApi.cleanupImages).not.toHaveBeenCalled()
  settings.showHiddenContent = false
  await flushPromises()
  expect(view.find('.storage').exists()).toBe(false)
  view.unmount()
})


it('opens a newly created empty album and uploads its first photo', async () => {
  const empty = { images: [], documents: [], custom: [{ id: 'x', name: 'Trip', images: [] }] }
  vi.mocked(filesApi.albums).mockResolvedValue({ images: [], documents: [] })
  vi.mocked(filesApi.changeAlbum).mockResolvedValueOnce(empty)
    .mockResolvedValueOnce({ ...data, custom: [{ ...empty.custom[0], images: ['A'] }] })
  vi.mocked(filesApi.uploadFile).mockResolvedValue({ file_id: 'A' } as Awaited<ReturnType<typeof filesApi.uploadFile>>)
  const view = render()
  await flushPromises()
  const click = (text: string) => view.findAll('button').find(b => b.text() === text)!.trigger('click')
  expect(view.text()).toContain('上传图片')
  await click('新建相册')
  await view.get('input[maxlength]').setValue('Trip')
  await click('确认')
  await flushPromises()
  expect(view.get('h1').text()).toBe('Trip')
  const input = view.get('input[type=file]')
  Object.defineProperty(input.element, 'files', { value: [new File(['a'], 'A.png', { type: 'image/png' })] })
  await input.trigger('change')
  await flushPromises()
  expect(filesApi.changeAlbum).toHaveBeenLastCalledWith({ action: 'add', album_id: 'x', image_ids: ['A'] })
  expect(view.get('.tile').text()).toContain('A.png')
  view.unmount()
})

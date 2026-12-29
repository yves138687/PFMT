// @vitest-environment node
import { File as NodeFile } from 'node:buffer'
import { BlobWriter, TextReader, ZipWriter } from '@zip.js/zip.js'
import { beforeEach, expect, it, vi } from 'vitest'
import { filesApi } from '@/api/files'
import { importMarkdownZip } from '@/utils/importMarkdownZip'

vi.mock('@/api/files', () => ({ filesApi: { uploadFile: vi.fn(), deleteFile: vi.fn() } }))
vi.mock('@/utils/documentAttachments', () => ({ ensureAttachmentFolder: async () => 'attachments' }))
const upload = vi.mocked(filesApi.uploadFile)

beforeEach(() => {
  vi.stubGlobal('localStorage', { clear: vi.fn() })
  vi.stubGlobal('File', NodeFile)
  vi.resetAllMocks()
  upload.mockResolvedValue({ file_id: 'img123' } as Awaited<ReturnType<typeof upload>>)
})

async function archive(entries: Record<string, string>) {
  const zip = new ZipWriter(new BlobWriter(), { useWebWorkers: false, level: 0 })
  for (const [name, value] of Object.entries(entries)) await zip.add(name, new TextReader(value))
  return new File([await zip.close()], 'test.zip')
}

it('resolves image references relative to the document and preserves examples', async () => {
  const file = await archive({
    'book/docs/文章.md': '![图](../img/a%20b.jpg "说明")\n\n![同图][ref]\n\n[ref]: <../img/a b.jpg>\n\n~~~\n![](missing.jpg)\n~~~\n\n![](https://example.org/a.jpg)',
    'book/img/a b.jpg': 'image',
    'unused.jpg': 'unused'
  })
  await importMarkdownZip(file, 'root', true)
  expect(upload).toHaveBeenCalledTimes(2)
  const [image, doc] = upload.mock.calls.map(([payload]) => payload)
  expect(image).toMatchObject({ pathId: 'attachments', encryptionEnabled: true, conflictStrategy: 'rename' })
  expect(image.file.name).toBe('a b.jpg')
  expect(doc.pathId).toBe('root')
  expect(doc.file.name).toBe('文章.md')
  const source = await doc.file.text()
  expect(source).toContain('![图](/api/files/img123/stream "说明")')
  expect(source).toContain('![同图](/api/files/img123/stream)')
  expect(source).toContain('![](missing.jpg)')
  expect(source).toContain('![](https://example.org/a.jpg)')
})

it.each(['missing.jpg', '../a.jpg', '%2e%2e/a.jpg', '/a.jpg'])('rejects %s before uploading', async path => {
  const file = await archive({ 'a.md': '![](a.jpg)\n![](' + path + ')', 'a.jpg': 'image' })
  await expect(importMarkdownZip(file, 'root', false)).rejects.toThrow()
  expect(upload).not.toHaveBeenCalled()
})

it('imports multiple documents in one archive', async () => {
  const file = await archive({ 'a.md': 'a', 'b.md': 'b' })
  await importMarkdownZip(file, 'root', false)
  expect(upload.mock.calls.map(([p]) => p.file.name)).toEqual(['a.md', 'b.md'])
})

it('removes newly uploaded attachments when document upload fails', async () => {
  const file = await archive({ 'a.md': '![](a.jpg)', 'a.jpg': 'image' })
  upload.mockResolvedValueOnce({ file_id: 'new' } as Awaited<ReturnType<typeof upload>>).mockRejectedValueOnce(new Error('失败'))
  await expect(importMarkdownZip(file, 'root', false)).rejects.toThrow('失败')
  expect(filesApi.deleteFile).toHaveBeenCalledWith('new')
})

it('keeps repeated images and document-local numbering in a mixed export', async () => {
  const { JSDOM } = await import('jsdom' as string)
  const dom = new JSDOM('')
  vi.stubGlobal('document', dom.window.document)
  const file = await archive({
    '001-测试/images/001.png': 'second',
    '001-测试/images/002.png': 'first',
    '001-测试/测试.md': '开头![图](images/001.png)中间![图](images/002.png)结尾![图](images/001.png)',
    '002-测试/images/001.png': 'first',
    '002-测试/测试.html': '<p>前<img src="images/001.png">后</p>'
  })
  let n = 0
  upload.mockImplementation(async () => ({ file_id: 'id' + (++n) } as Awaited<ReturnType<typeof upload>>))
  await importMarkdownZip(file, 'root', true)
  const content = await Promise.all(upload.mock.calls.map(([item]) => item.file.text()))
  expect(content).toEqual(['second', 'first', 'first',
    '开头![图](/api/files/id1/stream)中间![图](/api/files/id2/stream)结尾![图](/api/files/id1/stream)',
    '<p>前<img src="/api/files/id3/stream">后</p>'])
  dom.window.close()
})

it('imports an image-only archive into the selected folder', async () => {
  await importMarkdownZip(await archive({ '001.jpg': 'a', '002.png': 'b' }), 'root', true)
  expect(upload.mock.calls.map(([p]) => p.pathId)).toEqual(['root', 'root'])
})

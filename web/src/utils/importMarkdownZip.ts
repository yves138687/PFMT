import { BlobReader, Uint8ArrayWriter, ZipReader, type FileEntry } from '@zip.js/zip.js'
import { fromMarkdown } from 'mdast-util-from-markdown'
import type { Nodes, Definition } from 'mdast'
import { filesApi } from '@/api/files'
import { ensureAttachmentFolder } from './documentAttachments'

const MB = 1024 * 1024
const formats = new Set(['jpeg', 'jpg', 'png', 'gif', 'webp', 'avif', 'bmp', 'apng', 'heic', 'tiff', 'tif'])

function localPath(base: string, url: string) {
  const raw = decodeURIComponent(url.split(/[?#]/)[0]).replace(/\\/g, '/')
  if (!raw || /^\/|^[a-z]+:/i.test(raw)) throw new Error('需要包内相对路径：' + url)
  const parts = base.split('/').slice(0, -1)
  for (const part of raw.split('/')) {
    if (!part || part === '.') continue
    if (part === '..') {
      if (!parts.pop()) throw new Error('图片路径超出压缩包：' + url)
    } else parts.push(part)
  }
  return parts.join('/').normalize('NFC')
}

// 只改图片语法节点，保留代码块、普通链接和其余 Markdown 的原始排版。
function references(source: string, base: string) {
  const tree = fromMarkdown(source)
  const definitions = new Map<string, Definition>()
  const edits: { start: number; end: number; path: string; alt: string; title: string }[] = []
  function visit(node: Nodes, action: (node: Nodes) => void) {
    action(node)
    if ('children' in node) for (const child of node.children) visit(child, action)
  }
  visit(tree, node => {
    if (node.type === 'definition' && !definitions.has(node.identifier)) definitions.set(node.identifier, node)
  })
  visit(tree, node => {
    if (node.type !== 'image' && node.type !== 'imageReference') return
    const target = node.type === 'image' ? node : definitions.get(node.identifier)
    if (!target || /^(?:https?:|data:|\/\/)/i.test(target.url)) return
    const path = localPath(base, target.url)
    const alt = (node.alt || '').replace(/[\\[\]]/g, '\\$&')
    const title = target.title ? ' "' + target.title.replace(/["\\]/g, '\\$&') + '"' : ''
    edits.push({ start: node.position!.start.offset!, end: node.position!.end.offset!, path, alt, title })
  })
  return edits
}

async function unpack(file: File) {
  if (file.size > 200 * MB) throw new Error('ZIP 超过 200 MB')
  const reader = new ZipReader(new BlobReader(file), { useWebWorkers: false, checkSignature: true })
  try {
    const entries = new Map<string, FileEntry>()
    let count = 0
    let size = 0
    for await (const entry of reader.getEntriesGenerator()) {
      if (++count > 1000 || (size += entry.uncompressedSize) > 200 * MB) {
        throw new Error('压缩包最多 1000 项，解压后不超过 200 MB')
      }
      if (entry.directory) continue
      const path = entry.filename.replace(/\\/g, '/').replace(/^(\.\/)+/, '').normalize('NFC')
      if (/(^|\/)(__MACOSX|\._[^/]*)(\/|$)/.test(path)) continue
      if (entry.encrypted || /[:\x00-\x1f]|(^|\/)\.{0,2}(\/|$)/.test(path) || entries.has(path)) {
        throw new Error('ZIP 包含加密、重复或无效路径：' + path)
      }
      entries.set(path, entry)
    }
    const docs = [...entries.keys()].filter(path => /\.(md|markdown|html?)$/i.test(path))
    const documents: { name: string; type: string; render: (links: Map<string, string>) => string }[] = []
    const paths = new Set<string>()
    const extras: File[] = []
    for (const path of docs) {
      const entry = entries.get(path)!
      if (entry.uncompressedSize > 5 * MB) throw new Error('单篇正文超过 5 MB')
      const source = new TextDecoder('utf-8', { fatal: true }).decode(await entry.getData(new Uint8ArrayWriter()))
      const name = path.split('/').pop()!
      if (/\.html?$/i.test(path)) {
        // template 的内容不挂载到页面，不执行脚本或请求远程图片。
        const template = document.createElement('template')
        template.innerHTML = source
        const targets = new Map<Element, string>()
        for (const image of template.content.querySelectorAll('img[src]')) {
          const src = image.getAttribute('src')!
          if (!src || /^(https?:|data:|\/\/)/i.test(src)) continue
          const key = localPath(path, src)
          paths.add(key)
          targets.set(image, key)
        }
        documents.push({ name, type: 'text/html', render(links) {
          for (const [image, key] of targets) image.setAttribute('src', links.get(key)!)
          return template.innerHTML
        } })
      } else {
        const edits = references(source, path)
        for (const edit of edits) paths.add(edit.path)
        documents.push({ name, type: 'text/markdown', render(links) {
          let offset = 0
          let result = ''
          for (const edit of edits) {
            result += source.slice(offset, edit.start) + '![' + edit.alt + '](' + links.get(edit.path) + edit.title + ')'
            offset = edit.end
          }
          return result + source.slice(offset)
        } })
      }
    }
    const images = new Map<string, File>()
    const photosOnly = !docs.length && entries.size > 0 && [...entries.keys()].every(key => formats.has(key.split('.').pop()!.toLowerCase()))
    if (photosOnly) for (const key of entries.keys()) paths.add(key)
    if (!docs.length && !photosOnly) throw new Error('ZIP 需要包含 Markdown、HTML 文档或纯图片')
    for (const path of paths) {
      const entry = entries.get(path)
      if (!entry) throw new Error('ZIP 缺少图片：' + path)
      const ext = path.split('.').pop()!.toLowerCase()
      if (!formats.has(ext) || !entry.uncompressedSize || entry.uncompressedSize > 32 * MB) {
        throw new Error('图片格式不支持、为空或超过 32 MB：' + path)
      }
      const mime = ext === 'jpg' ? 'jpeg' : ext === 'tif' ? 'tiff' : ext
      const data = await entry.getData(new Uint8ArrayWriter())
      const image = new File([data], path.split('/').pop()!, { type: 'image/' + mime })
      if (photosOnly) extras.push(image)
      else images.set(path, image)
    }
    for (const [path, entry] of entries) {
      if (!/^files\/[^/]+$/.test(path) || paths.has(path) || docs.includes(path) || photosOnly) continue
      const name = path.split('/').pop()!
      const ext = name.split('.').pop()!.toLowerCase()
      const type = formats.has(ext) ? 'image/' + (ext === 'jpg' ? 'jpeg' : ext)
        : ext === 'pdf' ? 'application/pdf' : 'application/octet-stream'
      extras.push(new File([await entry.getData(new Uint8ArrayWriter())], name, { type }))
    }
    return { documents, images, extras }
  } finally {
    await reader.close()
  }
}

export async function importMarkdownZip(file: File, pathId: string, encryptionEnabled: boolean) {
  const { documents, images, extras } = await unpack(file)
  const links = new Map<string, string>()
  const created: string[] = []
  const options = { encryptionEnabled, conflictStrategy: 'rename' as const }
  try {
    if (images.size) {
      const folder = await ensureAttachmentFolder(pathId)
      for (const [path, image] of images) {
        const result = await filesApi.uploadFile({ ...options, pathId: folder, file: image, documentAttachment: true })
        created.push(result.file_id)
        links.set(path, '/api/files/' + result.file_id + '/stream')
      }
    }
    let last
    for (const doc of documents) {
      const output = new File([doc.render(links)], doc.name, { type: doc.type })
      last = await filesApi.uploadFile({ ...options, pathId, file: output })
      created.push(last.file_id)
    }
    for (const extra of extras) {
      last = await filesApi.uploadFile({ ...options, pathId, file: extra })
      created.push(last.file_id)
    }
    return last!
  } catch (error) {
    let failed = false
    for (const id of created.reverse()) {
      try { await filesApi.deleteFile(id) } catch { failed = true }
    }
    if (failed) throw new Error('导入失败，部分新增文件未能清理，请检查目标目录')
    throw error
  }
}
